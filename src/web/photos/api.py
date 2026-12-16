"""JSON and image routes over the photo library on the backup drive. 503 when the drive is not mounted."""

from __future__ import annotations

import mimetypes
from pathlib import Path

from flask import Blueprint
from flask import abort
from flask import current_app
from flask import jsonify
from flask import request
from flask import send_file
from flask.typing import ResponseReturnValue

from src.photos import library
from src.photos import queries
from src.web.photos.jobs import pruning
from src.web.photos.schemas import parse_filters
from src.web.photos.schemas import parse_mark_payload
from src.web.photos.thumbnails import SIZES
from src.web.photos.thumbnails import VIDEO_SUFFIXES
from src.web.photos.thumbnails import UnrenderableAsset
from src.web.photos.thumbnails import thumbnail

bp = Blueprint("photos_api", __name__, url_prefix="/api/photos")

_A_YEAR_SECONDS = 365 * 24 * 60 * 60


@bp.before_request
def _refuse_cross_site_writes() -> None:
    """A plain cross-site POST needs no preflight, so any page could otherwise start a prune."""
    if request.method != "GET" and request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
        abort(403, description="Photo writes are accepted only from the gallery itself.")


def _drive() -> Path:
    """The backup drive, aborting 503 when it is not mounted."""
    directory: Path = current_app.config["PHOTOS_DIR"]
    if not library.exists(directory):
        abort(503, description=f"No photo library at {directory}. Is the backup drive mounted?")
    return directory


@bp.get("/assets")
def list_assets() -> ResponseReturnValue:
    """One page of the gallery under the query string's filters."""
    filters = parse_filters()
    offset = max(request.args.get("offset", default=0, type=int), 0)
    with library.reading(_drive()) as conn:
        page = queries.search(conn, filters, offset=offset)
    for row in page.rows:
        row["playable"] = _playable(row)
    return jsonify(
        {
            "assets": page.rows,
            "total": page.total,
            "total_bytes": page.total_bytes,
            "next_offset": page.next_offset,
        }
    )


@bp.get("/facets")
def get_facets() -> ResponseReturnValue:
    """The filter values this library actually holds, plus its headline totals."""
    with library.reading(_drive()) as conn:
        return jsonify({"facets": queries.facets(conn), "totals": queries.totals(conn)})


@bp.get("/marks")
def list_marks() -> ResponseReturnValue:
    """Every decision still waiting on a prune, oldest first, unpaged."""
    with library.reading(_drive()) as conn:
        return jsonify({"marks": queries.pending_marks(conn)})


@bp.get("/assets/<asset_id>")
def get_asset(asset_id: str) -> ResponseReturnValue:
    with library.reading(_drive()) as conn:
        asset = queries.get_asset(conn, asset_id)
    if asset is None:
        abort(404, description=f"No asset {asset_id}.")
    asset["playable"] = _playable(asset)
    return jsonify(asset)


@bp.put("/assets/<asset_id>/mark")
def put_mark(asset_id: str) -> ResponseReturnValue:
    """Flag an asset for deletion, or clear the flag. `POST /prune` carries it out."""
    mark = parse_mark_payload()
    if pruning.is_running():
        abort(409, description="A prune is running; change marks once it finishes.")
    with library.library(_drive()) as conn:
        if not queries.set_mark(conn, asset_id, mark):
            abort(404, description=f"No asset {asset_id}.")
    return jsonify({"id": asset_id, "mark": mark})


@bp.get("/prune")
def get_prune() -> ResponseReturnValue:
    """How the running -- or last -- prune went."""
    return jsonify(pruning.state())


@bp.post("/prune")
def post_prune() -> ResponseReturnValue:
    """Delete what is marked, in the background, deciding which marks pass inside the run."""
    if not pruning.start(_drive()):
        abort(409, description="A prune is already running.")
    return jsonify(pruning.state()), 202


@bp.get("/assets/<asset_id>/image")
def get_image(asset_id: str) -> ResponseReturnValue:
    """A browser-renderable JPEG of the asset at `size=grid` or `size=detail`; a movie's is a poster frame."""
    size = request.args.get("size", default="grid")
    if size not in SIZES:
        abort(400, description=f"Unknown size {size!r}; expected one of {sorted(SIZES)}.")

    with library.reading(_drive()) as conn:
        relative_path = queries.original_path(conn, asset_id)
    if relative_path is None:
        abort(404, description=f"No backed-up original for {asset_id}.")

    try:
        rendered = thumbnail(_safe_original(relative_path), size)
    except FileNotFoundError:
        abort(404, description="The library claims a file the drive does not have.")
    except UnrenderableAsset:
        abort(415, description="That original is not an image this can render.")
    response = send_file(rendered, mimetype="image/jpeg", max_age=_A_YEAR_SECONDS)
    response.headers["Cache-Control"] += ", immutable"
    return response


@bp.get("/assets/<asset_id>/video")
def get_video(asset_id: str) -> ResponseReturnValue:
    """The movie's own bytes, straight off the drive, with Range support so Safari can play it."""
    with library.reading(_drive()) as conn:
        relative_path = queries.original_path(conn, asset_id)
    if relative_path is None:
        abort(404, description=f"No backed-up original for {asset_id}.")
    if Path(relative_path).suffix.lower() not in VIDEO_SUFFIXES:
        abort(415, description=f"{Path(relative_path).name} is not a movie this can play.")

    original = _safe_original(relative_path)
    if not original.exists():
        abort(404, description="The library claims a file the drive does not have.")
    mimetype = mimetypes.guess_type(original.name)[0] or "application/octet-stream"
    response = send_file(original, mimetype=mimetype, conditional=True, max_age=_A_YEAR_SECONDS)
    response.headers["Cache-Control"] += ", immutable"
    return response


def _playable(asset: dict[str, object]) -> bool:
    """Whether a `<video>` can play this asset, by suffix: Apple files animated stills as movies too."""
    return Path(str(asset["filename"])).suffix.lower() in VIDEO_SUFFIXES


def _safe_original(relative_path: str) -> Path:
    """Resolve a library path against the drive, refusing anything outside it."""
    directory = _drive()
    resolved = (directory / relative_path).resolve()
    if not resolved.is_relative_to(directory.resolve()):
        abort(404, description="That path is not on the backup drive.")
    return resolved
