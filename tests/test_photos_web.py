"""The photo routes: what they serve, what they refuse, and the prune they start.

The library sits on a removable drive, so an unmounted drive must read as a
503, not a 500. The image route runs against real bytes, because a browser
cannot open the originals.
"""

import io
import threading
from collections.abc import Callable
from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from flask.testing import FlaskClient
from PIL import Image

import src.core.db as core_db
from src.core.errors import InteractiveAuthRequiredError
from src.photos import library
from src.photos import queries
from src.web.app import create_app
from src.web.photos import api as photos_api
from src.web.photos import jobs as photos_jobs
from src.web.photos import thumbnails
from tests.icloud_factories import FakeICloud
from tests.icloud_factories import make_photo
from tests.icloud_factories import record_backup


@pytest.fixture
def drive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A backup drive holding one real JPEG, plus a movie, an unbacked 2023 asset, a GIF Apple files
    as a movie, and one asset in Recently Deleted."""
    directory = tmp_path / "drive"
    (directory / "2024").mkdir(parents=True)
    original = directory / "2024" / "IMG_1~still.HEIC"
    Image.new("RGB", (1200, 900), "teal").save(original, "JPEG")

    with library.writing(directory) as conn:
        library.replace_assets(
            conn,
            [
                make_photo("still", "IMG_1.HEIC", size=original.stat().st_size),
                make_photo("clip", "IMG_2.MOV", item_type="movie"),
                make_photo("unbacked", "IMG_3.HEIC", captured_at=datetime(2023, 1, 1, tzinfo=UTC)),
                make_photo("looping", "IMG_8.GIF", item_type="movie"),
                make_photo("binned", "IMG_9.HEIC", album="Recently Deleted"),
            ],
        )
        record_backup(conn, directory, "still", original)

    monkeypatch.setattr(thumbnails, "CACHE_DIR", tmp_path / "thumbs")
    return directory


@pytest.fixture
def client(drive: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FlaskClient]:
    monkeypatch.setattr(core_db, "DB_PATH", tmp_path / "findmy.db")
    with create_app(start_poller=False, photos_dir=drive).test_client() as test_client:
        yield test_client


def _back_up_the_clip(drive: Path, contents: bytes = b"a movie") -> Path:
    movie = drive / "2024" / "IMG_2~clip.MOV"
    movie.write_bytes(contents)
    with library.writing(drive) as conn:
        record_backup(conn, drive, "clip", movie)
    return movie


def _pending_marks(drive: Path) -> list[tuple[str, str]]:
    with library.reading(drive) as conn:
        return [(row["asset_id"], row["mark"]) for row in queries.pending_marks(conn)]


# ------------------------------------------------------------------- Reads ----


@pytest.mark.parametrize(
    ("query", "total"),
    [
        ("", 4),
        ("type=movie", 2),
        ("min_bytes=1001", 1),
        ("year=2023", 1),
        ("mark=any", 0),
        ("album=Recently+Deleted", 1),
    ],
)
def test_filters_reach_the_query_layer_from_the_query_string(
    client: FlaskClient, query: str, total: int
) -> None:
    assert client.get(f"/api/photos/assets?{query}").get_json()["total"] == total


def test_the_detail_says_whether_it_is_a_movie_a_browser_can_play(client: FlaskClient) -> None:
    """Apple files animated GIFs as movies, and those are stills to a browser."""
    playable = {
        asset_id: client.get(f"/api/photos/assets/{asset_id}").get_json()["playable"]
        for asset_id in ("still", "clip", "looping")
    }

    assert playable == {"still": False, "clip": True, "looping": False}


def test_an_original_is_served_as_a_jpeg_the_browser_can_show(client: FlaskClient) -> None:
    response = client.get("/api/photos/assets/still/image?size=grid")

    assert response.status_code == 200
    assert response.mimetype == "image/jpeg"
    assert max(Image.open(io.BytesIO(response.data)).size) == thumbnails.SIZES["grid"]


def test_a_movie_serves_a_byte_range_so_a_player_can_seek(client: FlaskClient, drive: Path) -> None:
    """Safari will not start a movie without a 206 to its range request."""
    _back_up_the_clip(drive, b"0123456789")

    response = client.get("/api/photos/assets/clip/video", headers={"Range": "bytes=2-5"})

    assert response.status_code == 206
    assert response.mimetype == "video/quicktime"
    assert response.data == b"2345"


@pytest.mark.parametrize(
    ("url", "status"),
    [
        ("/api/photos/assets?sort=; DROP TABLE assets", 400),
        ("/api/photos/assets?mark=burn", 400),
        ("/api/photos/assets?year=abc", 400),
        ("/api/photos/assets/never-existed", 404),
        ("/api/photos/assets/unbacked/image", 404),
        ("/api/photos/assets/still/image?size=enormous", 400),
        ("/api/photos/assets/still/video", 415),
        ("/api/photos/assets/clip/video", 404),
    ],
    ids=[
        "unknown_sort",
        "unknown_mark_filter",
        "year_not_a_number",
        "unknown_asset",
        "image_not_on_drive",
        "unknown_size",
        "photo_through_video_route",
        "movie_not_on_drive",
    ],
)
def test_a_read_that_cannot_be_answered_is_refused(client: FlaskClient, url: str, status: int) -> None:
    assert client.get(url).status_code == status


def test_a_record_whose_file_has_vanished_reads_as_missing(client: FlaskClient, drive: Path) -> None:
    (drive / "2024" / "IMG_1~still.HEIC").unlink()

    assert client.get("/api/photos/assets/still/image").status_code == 404


def test_a_file_recorded_outside_the_drive_is_never_served(client: FlaskClient, drive: Path) -> None:
    with library.writing(drive) as conn:
        conn.execute("UPDATE files SET relative_path = '../../etc/hosts' WHERE asset_id = 'still'")
        conn.commit()

    assert client.get("/api/photos/assets/still/image").status_code == 404


def test_a_movie_with_no_ffmpeg_to_read_it_is_a_415(
    client: FlaskClient, drive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _back_up_the_clip(drive)
    monkeypatch.setattr(thumbnails.shutil, "which", lambda _name: None)

    assert client.get("/api/photos/assets/clip/image?size=grid").status_code == 415


@pytest.mark.parametrize(
    ("method", "url"),
    [("get", "/api/photos/assets"), ("get", "/api/photos/facets"), ("post", "/api/photos/prune")],
)
def test_an_unmounted_drive_reads_as_unavailable_rather_than_broken(
    client: FlaskClient, tmp_path: Path, method: str, url: str
) -> None:
    client.application.config["PHOTOS_DIR"] = tmp_path / "not-mounted"

    assert getattr(client, method)(url).status_code == 503


def test_the_page_renders_its_gallery(client: FlaskClient) -> None:
    page = client.get("/photos")

    assert page.status_code == 200
    assert b"gallery.js" in page.data


# ------------------------------------------------------------------- Marks ----


def test_a_mark_is_recorded_cleared_and_answered_with_fresh_totals(client: FlaskClient, drive: Path) -> None:
    marked = client.put("/api/photos/assets/still/mark", json={"mark": "icloud"}).get_json()

    assert (marked["mark"], marked["totals"]["marked"]) == ("icloud", 1)
    assert _pending_marks(drive) == [("still", "icloud")]

    cleared = client.put("/api/photos/assets/still/mark", json={"mark": None}).get_json()

    assert cleared["totals"]["marked"] == 0
    assert _pending_marks(drive) == []


@pytest.mark.parametrize(
    ("asset", "body", "status"),
    [
        ("still", {"mark": "burn"}, 400),
        ("still", {}, 400),
        ("still", [], 400),
        ("never-existed", {"mark": "icloud"}, 404),
    ],
    ids=["unknown_mark", "no_mark_key", "not_an_object", "unknown_asset"],
)
def test_a_mark_that_cannot_be_recorded_is_refused(
    client: FlaskClient, drive: Path, asset: str, body: object, status: int
) -> None:
    assert client.put(f"/api/photos/assets/{asset}/mark", json=body).status_code == status
    assert _pending_marks(drive) == []


# ------------------------------------------------------------------- Prune ----


class _InlineThread:
    """Runs the worker on the calling thread, so a request returns once the prune has finished."""

    def __init__(self, target: Callable[..., None], args: tuple[Any, ...], **_: object) -> None:
        self._target = target
        self._args = args

    def start(self) -> None:
        self._target(*self._args)


@pytest.fixture
def job(monkeypatch: pytest.MonkeyPatch) -> photos_jobs.PruneJob:
    """A prune of this test's own, run inline against a faked iCloud session."""
    fresh = photos_jobs.PruneJob()
    monkeypatch.setattr(photos_api, "pruning", fresh)
    monkeypatch.setattr(photos_jobs, "authenticate", lambda: "session")
    monkeypatch.setattr(photos_jobs, "threading", SimpleNamespace(Thread=_InlineThread, Lock=threading.Lock))
    return fresh


def test_a_prune_deletes_what_is_marked_and_says_what_it_took(
    client: FlaskClient, job: photos_jobs.PruneJob, drive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    icloud = FakeICloud().install(monkeypatch)
    client.put("/api/photos/assets/still/mark", json={"mark": "everywhere"})

    started = client.post("/api/photos/prune")

    assert started.status_code == 202
    assert client.get("/api/photos/prune").get_json() == {
        "status": "done",
        "phase": "",
        "message": "Deleted 1 asset from iCloud. Removed 1 asset from the drive.",
    }
    assert icloud.deleted == ["still"]
    assert not (drive / "2024" / "IMG_1~still.HEIC").exists()
    assert _pending_marks(drive) == []


def test_a_prune_drops_the_thumbnails_of_what_it_removed_from_the_drive(
    client: FlaskClient, job: photos_jobs.PruneJob, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise the cache keeps every deleted asset's pictures for good."""
    FakeICloud().install(monkeypatch)
    client.get("/api/photos/assets/still/image?size=grid")
    assert list((tmp_path / "thumbs").rglob("*.jpg"))
    client.put("/api/photos/assets/still/mark", json={"mark": "everywhere"})

    client.post("/api/photos/prune")

    assert job.state()["status"] == "done"
    assert list((tmp_path / "thumbs").rglob("*.jpg")) == []


def test_a_prune_that_needs_a_fresh_sign_in_says_how_to_get_one(
    client: FlaskClient, job: photos_jobs.PruneJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    def needs_2fa() -> None:
        raise InteractiveAuthRequiredError("Apple wants a 2FA code.")

    monkeypatch.setattr(photos_jobs, "authenticate", needs_2fa)
    client.post("/api/photos/prune")

    assert job.state() == {"status": "error", "phase": "", "message": "Apple wants a 2FA code."}


def test_a_cross_site_post_cannot_start_a_prune(
    client: FlaskClient, job: photos_jobs.PruneJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain POST from another page needs no preflight, so the browser would send it."""
    icloud = FakeICloud().install(monkeypatch)
    client.put("/api/photos/assets/still/mark", json={"mark": "everywhere"})

    response = client.post("/api/photos/prune", headers={"Sec-Fetch-Site": "cross-site"})

    assert response.status_code == 403
    assert job.state()["status"] == "idle"
    assert icloud.deleted == []


@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        ("post", "/api/photos/prune", None),
        ("put", "/api/photos/assets/unbacked/mark", {"mark": "everywhere"}),
    ],
    ids=["second_prune", "mark_change"],
)
def test_a_running_prune_refuses_another_prune_and_any_mark_change(
    client: FlaskClient,
    drive: Path,
    job: photos_jobs.PruneJob,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    url: str,
    body: object,
) -> None:
    """The prune decides from the marks as it read them; changing them mid-run would act on stale ones."""
    FakeICloud().install(monkeypatch)
    client.put("/api/photos/assets/unbacked/mark", json={"mark": "icloud"})
    signing_in = threading.Event()
    release = threading.Event()
    workers: list[threading.Thread] = []

    def held_sign_in() -> str:
        signing_in.set()
        release.wait(timeout=5)
        return "session"

    def tracked_thread(**kwargs: Any) -> threading.Thread:
        workers.append(threading.Thread(**kwargs))
        return workers[-1]

    monkeypatch.setattr(photos_jobs, "authenticate", held_sign_in)
    monkeypatch.setattr(photos_jobs, "threading", SimpleNamespace(Thread=tracked_thread, Lock=threading.Lock))
    client.post("/api/photos/prune")
    assert signing_in.wait(timeout=5)

    refused = getattr(client, method)(url, json=body)
    release.set()
    workers[0].join(timeout=5)

    assert refused.status_code == 409
    assert job.state()["status"] == "done"
    assert _pending_marks(drive) == [("unbacked", "icloud")]
