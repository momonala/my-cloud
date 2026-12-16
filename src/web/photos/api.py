"""JSON and image routes over the photo library on the backup drive.

Writes are the mark, the refresh and the prune; the prune is the only route that deletes.
Every route answers 503 rather than 500 when the drive is not mounted.
"""

from __future__ import annotations

import mimetypes
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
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
from src.web.auth import require_write_token
from src.web.photos.pruning import pruning
from src.web.photos.schemas import parse_filters
from src.web.photos.schemas import parse_mark_payload
from src.web.photos.schemas import parse_prune_payload
from src.web.photos.sync import refresh
from src.web.photos.thumbnails import SIZES
from src.web.photos.thumbnails import VIDEO_SUFFIXES
from src.web.photos.thumbnails import UnrenderableAsset
from src.web.photos.thumbnails import thumbnail

bp = Blueprint("photos_api", __name__, url_prefix="/api/photos")

_MAX_PAGE = 240
_A_YEAR_SECONDS = 365 * 24 * 60 * 60


def _drive() -> Path:
    """The backup drive, aborting 503 when it is not mounted."""
    directory: Path = current_app.config["PHOTOS_DIR"]
    if not library.exists(directory):
        abort(503, description=f"No photo library at {directory}. Is the backup drive mounted?")
    return directory


@contextmanager
def _reading() -> Iterator[sqlite3.Connection]:
    with library.reading(_drive()) as conn:
        yield conn


@bp.get("/assets")
def list_assets() -> ResponseReturnValue:
    """One page of the gallery under the query string's filters."""
    filters = parse_filters()
    limit = min(max(request.args.get("limit", default=queries.DEFAULT_PAGE_SIZE, type=int), 1), _MAX_PAGE)
    offset = max(request.args.get("offset", default=0, type=int), 0)
    with _reading() as conn:
        page = queries.search(conn, filters, limit=limit, offset=offset)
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
    with _reading() as conn:
        return jsonify({"facets": queries.facets(conn), "totals": queries.totals(conn)})


@bp.get("/marks")
def list_marks() -> ResponseReturnValue:
    """Every decision still waiting on a prune, oldest first, unpaged."""
    with _reading() as conn:
        return jsonify({"marks": queries.pending_marks(conn)})


@bp.get("/assets/<asset_id>")
def get_asset(asset_id: str) -> ResponseReturnValue:
    with _reading() as conn:
        asset = queries.get_asset(conn, asset_id)
    if asset is None:
        abort(404, description=f"No asset {asset_id}.")
    asset["playable"] = _playable(asset)
    return jsonify(asset)


@bp.put("/assets/<asset_id>/mark")
def put_mark(asset_id: str) -> ResponseReturnValue:
    """Flag an asset for deletion, or clear the flag. `POST /prune` carries it out."""
    require_write_token()
    mark = parse_mark_payload()
    with library.library(_drive()) as conn:
        if not queries.set_mark(conn, asset_id, mark):
            abort(404, description=f"No asset {asset_id}.")
    return jsonify({"id": asset_id, "mark": mark})


@bp.get("/refresh")
def get_refresh() -> ResponseReturnValue:
    """How the running -- or last -- sync is going."""
    return jsonify(refresh.state())


@bp.post("/refresh")
def post_refresh() -> ResponseReturnValue:
    """Pull what iCloud has that the drive does not, in the background; GET reports progress."""
    require_write_token()
    if not refresh.start(_drive()):
        abort(409, description="A refresh or prune is already running.")
    return jsonify(refresh.state()), 202


@bp.get("/prune")
def get_prune() -> ResponseReturnValue:
    """How the running -- or last -- prune went."""
    return jsonify(pruning.state())


@bp.post("/prune")
def post_prune() -> ResponseReturnValue:
    """Delete what is marked, in the background, deciding which marks pass inside the run."""
    require_write_token()
    mark = parse_prune_payload()
    if not pruning.start(_drive(), mark):
        abort(409, description="A refresh or prune is already running.")
    return jsonify(pruning.state()), 202


@bp.get("/assets/<asset_id>/image")
def get_image(asset_id: str) -> ResponseReturnValue:
    """A browser-renderable JPEG of the asset at `size=grid` or `size=detail`; a movie's is a poster frame."""
    size = request.args.get("size", default="grid")
    if size not in SIZES:
        abort(400, description=f"Unknown size {size!r}; expected one of {sorted(SIZES)}.")

    with _reading() as conn:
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
    with _reading() as conn:
        asset = queries.get_asset(conn, asset_id)
    if asset is None:
        abort(404, description=f"No asset {asset_id}.")
    if not _playable(asset):
        abort(415, description=f"{asset['filename']} is not a movie this can play.")
    if asset["relative_path"] is None:
        abort(404, description=f"No backed-up original for {asset_id}.")

    original = _safe_original(asset["relative_path"])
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
    directory: Path = current_app.config["PHOTOS_DIR"]
    resolved = (directory / relative_path).resolve()
    if not resolved.is_relative_to(directory.resolve()):
        abort(404, description="That path is not on the backup drive.")
    return resolved
