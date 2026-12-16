"""The backup: what a survey plans, what applying it puts on the drive, and the two commands.

iCloud is faked at the pyicloud adapter (album pages, lookups by id, downloads); the
library, the planning and the filesystem are real.
"""

import hashlib
import sqlite3
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from src.photos import backup
from src.photos import cli
from src.photos import library
from src.photos.backup import apply
from src.photos.backup import survey
from src.photos.icloud_source import AssetNotFound
from src.photos.icloud_source import PageFetchError
from tests.icloud_factories import make_photo
from tests.icloud_factories import record_backup
from tests.icloud_factories import serve_pages

TAKEN_2023 = datetime(2023, 3, 4, 5, 6, tzinfo=UTC)


@dataclass
class FakeDownloads:
    """Stands in for looking assets up by id and streaming their files."""

    payloads: dict[tuple[str, str], bytes] = field(default_factory=dict)
    missing: set[str] = field(default_factory=set)
    lookups: list[str] = field(default_factory=list)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> "FakeDownloads":
        monkeypatch.setattr(backup, "fetch_asset", self.fetch)
        monkeypatch.setattr(backup, "download_resource", self.download)
        return self

    def fetch(self, api: object, asset_id: str) -> str:
        self.lookups.append(asset_id)
        if asset_id in self.missing:
            raise AssetNotFound(asset_id)
        return asset_id

    def download(self, api: object, asset: str, destination: Path, *, version: str) -> int:
        body = self.payloads[(asset, version)]
        destination.write_bytes(body)
        return len(body)


def write(path: Path, body: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


def test_a_survey_plans_every_eligible_asset_without_an_intact_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, library_conn: sqlite3.Connection
) -> None:
    kept = make_photo("kept", "KEPT.HEIC", 5)
    broken = make_photo("broken", "BROKEN.HEIC", 5)
    clipless = make_photo("clip", "CLIP.HEIC", 5, live_size=4)
    new = make_photo("new", "NEW.HEIC", 7, live_size=3, captured_at=TAKEN_2023)
    hidden = make_photo("hidden", "H.HEIC", album="Hidden")
    binned = make_photo("binned", "B.HEIC", album="Recently Deleted")
    library.replace_assets(library_conn, [kept, broken, clipless])
    record_backup(library_conn, tmp_path, "kept", write(tmp_path / "2024/KEPT~kept.HEIC", b"12345"))
    record_backup(library_conn, tmp_path, "broken", write(tmp_path / "2024/BROKEN~broken.HEIC", b"12345"))
    (tmp_path / "2024/BROKEN~broken.HEIC").write_bytes(b"123")
    record_backup(
        library_conn,
        tmp_path,
        "clip",
        write(tmp_path / "2024/CLIP~clip.HEIC", b"12345"),
        write(tmp_path / "2024/CLIP~clip.MOV", b"1234"),
    )
    (tmp_path / "2024/CLIP~clip.MOV").unlink()
    serve_pages(monkeypatch, [kept, broken, clipless, new], [hidden, binned])

    found = survey(library_conn, tmp_path, api=object())

    planned = {
        download.asset_id: [str(item.destination.relative_to(tmp_path)) for item in download.files]
        for download in found.downloads
    }
    assert planned == {
        "broken": ["2024/BROKEN~broken.HEIC"],
        "clip": ["2024/CLIP~clip.HEIC", "2024/CLIP~clip.MOV"],
        "new": ["2023/NEW~new.HEIC", "2023/NEW~new.MOV"],
    }
    assert (found.backed_up, found.in_icloud, found.download_bytes) == (1, 6, 24)


def test_an_asset_listed_in_two_albums_is_stored_once_under_the_hidden_one_and_not_backed_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, library_conn: sqlite3.Connection
) -> None:
    """Otherwise every storage report double-counts it, and a hidden asset gets backed up."""
    serve_pages(
        monkeypatch, [make_photo("id-1", "IMG_1.HEIC")], [make_photo("id-1", "IMG_1.HEIC", album="Hidden")]
    )

    found = survey(library_conn, tmp_path, api=object())

    assert (found.in_icloud, found.downloads) == (1, [])
    assert library_conn.execute("SELECT source_album FROM assets").fetchall()[0][0] == "Hidden"


def test_a_pull_that_loses_a_page_raises_and_leaves_the_library_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, library_conn: sqlite3.Connection
) -> None:
    """Half a library written over a good one would be worse than a stale one."""
    library.replace_assets(library_conn, [make_photo("id-1", "IMG_1.HEIC")])
    serve_pages(monkeypatch, [make_photo("id-2", "IMG_2.HEIC")], PageFetchError("Library offset 100: reset"))

    with pytest.raises(PageFetchError):
        survey(library_conn, tmp_path, api=object())

    assert [tuple(row) for row in library_conn.execute("SELECT id, in_icloud FROM assets")] == [("id-1", 1)]


def test_only_a_file_no_record_claims_is_stray(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, library_conn: sqlite3.Connection
) -> None:
    """A backup outlives its asset in iCloud; that is the point of keeping it."""
    gone = make_photo("gone", "GONE.HEIC", 5)
    library.replace_assets(library_conn, [gone])
    record_backup(library_conn, tmp_path, "gone", write(tmp_path / "2024/GONE~gone.HEIC", b"12345"))
    stray = write(tmp_path / "2024/STRAY.HEIC", b"x")
    serve_pages(monkeypatch, [])

    found = survey(library_conn, tmp_path, api=object())

    assert (found.downloads, found.stray) == ([], [stray])


def test_a_live_photo_lands_whole_dated_by_its_capture_and_recorded_with_its_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, library_conn: sqlite3.Connection
) -> None:
    serve_pages(monkeypatch, [make_photo("new", "NEW.HEIC", 7, live_size=3, captured_at=TAKEN_2023)])
    icloud = FakeDownloads({("new", "original"): b"stillss", ("new", "original_video"): b"mov"})
    icloud.install(monkeypatch)
    found = survey(library_conn, tmp_path, api=object())

    outcome = apply(found.downloads, tmp_path, library_conn, api=object())

    assert (outcome.downloaded, outcome.failed, outcome.aborted) == (1, 0, False)
    assert icloud.lookups == ["new"]
    still, clip = tmp_path / "2023/NEW~new.HEIC", tmp_path / "2023/NEW~new.MOV"
    assert [still.stat().st_mtime, clip.stat().st_mtime] == [TAKEN_2023.timestamp()] * 2
    [files] = library.backed_up(library_conn).values()
    assert [(item.relative_path, item.size_bytes, item.sha256) for item in files] == [
        ("2023/NEW~new.HEIC", 7, hashlib.sha256(b"stillss").hexdigest()),
        ("2023/NEW~new.MOV", 3, hashlib.sha256(b"mov").hexdigest()),
    ]


def test_a_failed_asset_is_counted_leaves_no_file_and_does_not_stop_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, library_conn: sqlite3.Connection
) -> None:
    serve_pages(
        monkeypatch,
        [
            make_photo("short", "SHORT.HEIC", 5),
            make_photo("lost", "LOST.HEIC", 5),
            make_photo("good", "GOOD.HEIC", 5),
        ],
    )
    FakeDownloads({("short", "original"): b"123", ("good", "original"): b"12345"}, missing={"lost"}).install(
        monkeypatch
    )
    found = survey(library_conn, tmp_path, api=object())

    outcome = apply(found.downloads, tmp_path, library_conn, api=object())

    assert (outcome.downloaded, outcome.failed, outcome.aborted) == (1, 2, False)
    assert set(library.backed_up(library_conn)) == {"good"}
    assert not (tmp_path / "2024/SHORT~short.HEIC").exists()


def test_ten_failures_in_a_row_stop_the_run_and_say_how_many_were_not_tried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, library_conn: sqlite3.Connection
) -> None:
    """A run of failures is what a dead session looks like; the rest would only fail too."""
    photos = [make_photo(f"id-{n:02d}", f"IMG_{n}.HEIC") for n in range(13)]
    serve_pages(monkeypatch, photos)
    icloud = FakeDownloads(missing={photo.id for photo in photos}).install(monkeypatch)
    found = survey(library_conn, tmp_path, api=object())

    outcome = apply(found.downloads, tmp_path, library_conn, api=object())

    assert (outcome.downloaded, outcome.failed, outcome.aborted, outcome.remaining) == (0, 10, True, 3)
    assert len(icloud.lookups) == 10


def test_a_file_already_on_the_drive_is_adopted_at_the_right_size_and_never_overwritten_at_the_wrong_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, library_conn: sqlite3.Connection
) -> None:
    """What a crash between download and record leaves behind, versus damage to look at."""
    serve_pages(monkeypatch, [make_photo("adopt", "ADOPT.HEIC", 5), make_photo("wrong", "WRONG.HEIC", 5)])
    write(tmp_path / "2024/ADOPT~adopt.HEIC", b"12345")
    wrong = write(tmp_path / "2024/WRONG~wrong.HEIC", b"123")
    icloud = FakeDownloads().install(monkeypatch)
    found = survey(library_conn, tmp_path, api=object())

    outcome = apply(found.downloads, tmp_path, library_conn, api=object())

    assert (outcome.downloaded, outcome.failed) == (1, 1)
    assert icloud.lookups == []
    assert set(library.backed_up(library_conn)) == {"adopt"}
    assert wrong.read_bytes() == b"123"


@pytest.fixture
def run_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cli, "PHOTOS_DIR", tmp_path)
    monkeypatch.setattr(cli, "authenticate", lambda: object())
    return lambda *args: CliRunner().invoke(cli.app, list(args))


@pytest.mark.parametrize(
    ("missing", "expected_exit", "summary"),
    [(set(), 0, "Downloaded 1, failed 0."), ({"id-1"}, 1, "Downloaded 0, failed 1.")],
    ids=["landed", "failed"],
)
def test_download_exits_non_zero_when_an_asset_fails(
    run_cli, monkeypatch: pytest.MonkeyPatch, missing: set[str], expected_exit: int, summary: str
) -> None:
    serve_pages(monkeypatch, [make_photo("id-1", "IMG_1.HEIC", 5)])
    FakeDownloads({("id-1", "original"): b"12345"}, missing=missing).install(monkeypatch)

    result = run_cli("download")

    assert result.exit_code == expected_exit
    assert summary in result.output


def test_download_fetches_nothing_when_the_metadata_pull_fails(
    run_cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve_pages(monkeypatch, PageFetchError("Library offset 0: reset"))
    icloud = FakeDownloads().install(monkeypatch)

    result = run_cli("download")

    assert result.exit_code == 1
    assert "nothing was downloaded" in result.output
    assert icloud.lookups == []


@pytest.mark.parametrize(
    "body",
    [None, b"short", b"same length, new"],
    ids=["original_deleted", "size_changed", "hash_changed"],
)
def test_verify_fails_on_damage_and_keeps_the_dump_from_when_the_backup_was_whole(
    tmp_path: Path, library_conn: sqlite3.Connection, run_cli, body: bytes | None
) -> None:
    library.replace_assets(library_conn, [make_photo("id-1", "IMG_1.HEIC", 16, live_size=3)])
    still = write(tmp_path / "2024/IMG_1~id-1.HEIC", b"the still bytes!")
    clip = write(tmp_path / "2024/IMG_1~id-1.MOV", b"mov")
    record_backup(library_conn, tmp_path, "id-1", still, clip)
    assert run_cli("verify").exit_code == 0
    whole = (tmp_path / library.DUMP_NAME).read_text()
    assert "IMG_1~id-1.MOV" in whole

    if body is None:
        still.unlink()
    else:
        still.write_bytes(body)
    result = run_cli("verify")

    assert result.exit_code == 1
    assert (tmp_path / library.DUMP_NAME).read_text() == whole
