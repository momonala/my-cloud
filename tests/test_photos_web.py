"""The photo routes: what they serve, what they refuse, and the prune they start.

The library sits on a removable drive, so an unmounted drive must read as a
503, not a 500. The image route runs against real bytes, because a browser
cannot open the originals.
"""

import io
import threading
from collections.abc import Callable
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from flask.testing import FlaskClient
from PIL import Image

from src.core.errors import InteractiveAuthRequiredError
from src.photos import library
from src.photos import prune as photos_prune
from src.photos.models import PhotoMetadata
from src.web.app import create_app
from src.web.photos import api as photos_api
from src.web.photos import jobs as photos_jobs
from src.web.photos import thumbnails
from tests.icloud_factories import FakeICloud
from tests.icloud_factories import make_photo
from tests.icloud_factories import record_backup


def _library_assets(drive: Path) -> list[PhotoMetadata]:
    """What iCloud holds in the fixture: a backed-up still, a movie, and a gap."""
    return [
        make_photo("still", "IMG_1.HEIC", size=(drive / "2024" / "IMG_1~still.HEIC").stat().st_size),
        make_photo("clip", "IMG_2.MOV", item_type="movie"),
        make_photo("unbacked", "IMG_3.HEIC"),
    ]


def _alongside(drive: Path, photo: PhotoMetadata) -> None:
    """Add one asset the way a full pull does, so the fixture's three stay in iCloud."""
    with library.library(drive) as conn:
        library.replace_assets(conn, [*_library_assets(drive), photo])


@pytest.fixture
def drive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A backup drive holding one real JPEG, one movie not yet backed up, and one unbacked asset."""
    directory = tmp_path / "drive"
    (directory / "2024").mkdir(parents=True)
    original = directory / "2024" / "IMG_1~still.HEIC"
    Image.new("RGB", (1200, 900), "teal").save(original, "JPEG")

    with library.library(directory) as conn:
        library.replace_assets(conn, _library_assets(directory))
        record_backup(conn, directory, "still", original)

    monkeypatch.setattr(thumbnails, "CACHE_DIR", tmp_path / "thumbs")
    return directory


@pytest.fixture
def client(drive: Path) -> Iterator[FlaskClient]:
    with create_app(start_poller=False, photos_dir=drive).test_client() as test_client:
        yield test_client


def _back_up_the_clip(drive: Path, contents: bytes = b"a movie") -> Path:
    movie = drive / "2024" / "IMG_2~clip.MOV"
    movie.write_bytes(contents)
    with library.library(drive) as conn:
        record_backup(conn, drive, "clip", movie)
    return movie


def _pending_marks(client: FlaskClient) -> list[tuple[str, str]]:
    return [(row["asset_id"], row["mark"]) for row in client.get("/api/photos/marks").get_json()["marks"]]


# ------------------------------------------------------------------- Reads ----


def test_the_gallery_lists_every_asset_with_what_a_card_needs(client: FlaskClient) -> None:
    body = client.get("/api/photos/assets").get_json()

    assert body["total"] == 3
    assert {asset["filename"] for asset in body["assets"]} == {"IMG_1.HEIC", "IMG_2.MOV", "IMG_3.HEIC"}
    assert body["next_offset"] is None


@pytest.mark.parametrize(
    ("query", "total"),
    [("type=movie", 1), ("min_bytes=1001", 1), ("year=2024", 3), ("mark=any", 0)],
)
def test_filters_reach_the_query_layer_from_the_query_string(
    client: FlaskClient, query: str, total: int
) -> None:
    assert client.get(f"/api/photos/assets?{query}").get_json()["total"] == total


def test_the_gallery_leaves_apples_trash_out_until_it_is_asked_for(client: FlaskClient, drive: Path) -> None:
    _alongside(drive, make_photo("binned", "IMG_9.HEIC", album="Recently Deleted"))

    assert client.get("/api/photos/assets").get_json()["total"] == 3
    assert client.get("/api/photos/assets?album=Recently+Deleted").get_json()["total"] == 1


def test_a_card_says_whether_it_is_a_movie_a_browser_can_play(client: FlaskClient, drive: Path) -> None:
    """Apple files animated GIFs as movies, and those are stills to a browser."""
    _alongside(drive, make_photo("looping", "IMG_8.GIF", item_type="movie"))

    playable = {
        asset["id"]: asset["playable"] for asset in client.get("/api/photos/assets").get_json()["assets"]
    }

    assert playable == {"still": False, "clip": True, "unbacked": False, "looping": False}
    assert client.get("/api/photos/assets/clip").get_json()["playable"] is True


def test_an_original_is_served_as_a_jpeg_the_browser_can_show(client: FlaskClient) -> None:
    response = client.get("/api/photos/assets/still/image?size=grid")

    assert response.status_code == 200
    assert response.mimetype == "image/jpeg"
    assert max(Image.open(io.BytesIO(response.data)).size) == thumbnails.SIZES["grid"]


def test_a_movie_gets_a_frame_rather_than_a_placeholder(
    client: FlaskClient, drive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _back_up_the_clip(drive, b"not really a movie, ffmpeg is faked")
    frame = drive / "frame.jpg"
    Image.new("RGB", (1920, 1080), "purple").save(frame, "JPEG")
    monkeypatch.setattr(thumbnails, "_poster_frame", lambda _video: frame)

    response = client.get("/api/photos/assets/clip/image?size=grid")

    assert response.status_code == 200
    with Image.open(io.BytesIO(response.data)) as built:
        assert max(built.size) == thumbnails.SIZES["grid"]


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
        ("/api/photos/assets?min_duration=long", 400),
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
        "duration_not_a_number",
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


def test_the_queue_lists_what_is_waiting_on_a_prune(client: FlaskClient) -> None:
    client.put("/api/photos/assets/clip/mark", json={"mark": "everywhere"})
    client.put("/api/photos/assets/still/mark", json={"mark": "icloud"})

    marks = client.get("/api/photos/marks").get_json()["marks"]
    assert [(row["asset_id"], row["mark"], row["filename"]) for row in marks] == [
        ("clip", "everywhere", "IMG_2.MOV"),
        ("still", "icloud", "IMG_1.HEIC"),
    ]

    client.put("/api/photos/assets/clip/mark", json={"mark": None})

    assert _pending_marks(client) == [("still", "icloud")]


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
    client: FlaskClient, asset: str, body: object, status: int
) -> None:
    assert client.put(f"/api/photos/assets/{asset}/mark", json=body).status_code == status
    assert _pending_marks(client) == []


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
    assert _pending_marks(client) == []


def test_a_prune_drops_the_thumbnails_of_what_it_removed_from_the_drive(
    client: FlaskClient, job: photos_jobs.PruneJob, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise the cache keeps every deleted asset's pictures for good."""
    FakeICloud().install(monkeypatch)
    client.get("/api/photos/assets/still/image?size=grid")
    assert list((tmp_path / "thumbs").rglob("*.jpg"))
    client.put("/api/photos/assets/still/mark", json={"mark": "drive"})

    client.post("/api/photos/prune")

    assert job.state()["status"] == "done"
    assert list((tmp_path / "thumbs").rglob("*.jpg")) == []


def test_a_prune_will_not_free_icloud_for_an_asset_the_drive_never_held(
    client: FlaskClient, job: photos_jobs.PruneJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    icloud = FakeICloud().install(monkeypatch)
    client.put("/api/photos/assets/unbacked/mark", json={"mark": "icloud"})

    client.post("/api/photos/prune")

    assert job.state()["message"] == (
        "Nothing was deleted. 1 asset left marked "
        "(IMG_3.HEIC: not backed up: the drive holds no copy to fall back on)."
    )
    assert icloud.deleted == []
    assert _pending_marks(client) == [("unbacked", "icloud")]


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
    job: photos_jobs.PruneJob,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    url: str,
    body: object,
) -> None:
    """The prune decides from the marks as it read them; changing them mid-run would act on stale ones."""
    FakeICloud().install(monkeypatch)
    client.put("/api/photos/assets/unbacked/mark", json={"mark": "icloud"})
    planning = threading.Event()
    release = threading.Event()
    workers: list[threading.Thread] = []
    real_build_plan = photos_prune.build_plan

    def held_build_plan(*args: object, **kwargs: object) -> photos_prune.PrunePlan:
        planning.set()
        release.wait(timeout=5)
        return real_build_plan(*args, **kwargs)

    def tracked_thread(**kwargs: Any) -> threading.Thread:
        workers.append(threading.Thread(**kwargs))
        return workers[-1]

    monkeypatch.setattr(photos_prune, "build_plan", held_build_plan)
    monkeypatch.setattr(photos_jobs, "threading", SimpleNamespace(Thread=tracked_thread, Lock=threading.Lock))
    client.post("/api/photos/prune")
    assert planning.wait(timeout=5)

    refused = getattr(client, method)(url, json=body)
    release.set()
    workers[0].join(timeout=5)

    assert refused.status_code == 409
    assert job.state()["status"] == "done"
    assert _pending_marks(client) == [("unbacked", "icloud")]
