"""Deleting is the one thing here that cannot be undone by running it again.

So what these pin is the refusals: an iCloud mark is only carried out once the drive's
copy is proven to be there. The happy paths are one test per mark.
"""

from collections.abc import Callable
from pathlib import Path

import pytest

from src.photos import library
from src.photos import prune
from src.photos import queries
from src.photos.library import Mark
from tests.icloud_factories import FakeICloud
from tests.icloud_factories import make_photo
from tests.icloud_factories import record_backup

BYTES = b"the original, as downloaded"
KEPT = "2024/IMG_1~kept.HEIC"
LIVE_STILL = "2024/IMG_3~live.HEIC"
LIVE_CLIP = "2024/IMG_3~live.MOV"
FILENAMES = {"kept": "IMG_1.HEIC", "unbacked": "IMG_2.HEIC", "live": "IMG_3.HEIC"}


@pytest.fixture
def drive(tmp_path: Path) -> Path:
    """A drive holding `kept` and the Live Photo `live`, really there and really matching.

    `unbacked` is only in iCloud.
    """
    directory = tmp_path / "drive"
    (directory / "2024").mkdir(parents=True)
    original = directory / KEPT
    original.write_bytes(BYTES)
    still, clip = directory / LIVE_STILL, directory / LIVE_CLIP
    still.write_bytes(b"still")
    clip.write_bytes(b"motion")

    with library.writing(directory) as conn:
        library.replace_assets(
            conn,
            [
                make_photo("kept", "IMG_1.HEIC", size=len(BYTES)),
                make_photo("unbacked", "IMG_2.HEIC", size=4_000),
                make_photo("live", "IMG_3.HEIC", size=5, live_size=6),
            ],
        )
        record_backup(conn, directory, "kept", original)
        record_backup(conn, directory, "live", still, clip)
    return directory


@pytest.fixture
def icloud(monkeypatch: pytest.MonkeyPatch) -> FakeICloud:
    return FakeICloud().install(monkeypatch)


def prune_marked(directory: Path, *marks: tuple[str, Mark]) -> prune.PruneOutcome:
    with library.writing(directory) as conn:
        for asset_id, mark in marks:
            queries.set_mark(conn, asset_id, mark)
        return prune.prune(conn, directory, api=None)


def _nothing(drive: Path) -> None:
    pass


def _change_the_bytes(drive: Path) -> None:
    """Same length, different content: only the hash catches this one."""
    (drive / KEPT).write_bytes(b"X" * len(BYTES))


def _lose_the_live_photo_clip(drive: Path) -> None:
    (drive / LIVE_CLIP).unlink()


@pytest.mark.parametrize(
    ("setup", "asset_id", "mark", "reason"),
    [
        (_nothing, "unbacked", Mark.ICLOUD, "not backed up: the drive holds no copy to fall back on"),
        (_change_the_bytes, "kept", Mark.ICLOUD, f"hash mismatch: {KEPT}"),
        (_lose_the_live_photo_clip, "live", Mark.ICLOUD, f"missing: {LIVE_CLIP}"),
    ],
    ids=["unbacked", "hash", "half-live-photo"],
)
def test_an_icloud_mark_whose_drive_copy_is_unproven_is_refused_and_stays_pending(
    drive: Path, icloud: FakeICloud, setup: Callable[[Path], None], asset_id: str, mark: Mark, reason: str
) -> None:
    setup(drive)

    outcome = prune_marked(drive, (asset_id, mark))

    assert outcome.blocked == [(FILENAMES[asset_id], reason)]
    assert (outcome.freed_icloud, outcome.freed_drive, icloud.deleted) == (0, 0, [])
    with library.reading(drive) as conn:
        assert [row["asset_id"] for row in queries.pending_marks(conn)] == [asset_id]


def test_an_everywhere_mark_on_an_asset_in_neither_place_is_refused(drive: Path, icloud: FakeICloud) -> None:
    with library.writing(drive) as conn:
        library.record_gone(conn, "unbacked")

    outcome = prune_marked(drive, ("unbacked", Mark.EVERYWHERE))

    assert outcome.blocked == [("IMG_2.HEIC", "already gone from iCloud and not on the drive")]
    assert icloud.deleted == []


def test_an_icloud_prune_frees_icloud_and_leaves_the_drive_alone(drive: Path, icloud: FakeICloud) -> None:
    outcome = prune_marked(drive, ("kept", Mark.ICLOUD))

    assert icloud.deleted == ["kept"]
    assert (outcome.freed_icloud, outcome.freed_drive, outcome.removed_files) == (1, 0, [])
    assert (drive / KEPT).read_bytes() == BYTES
    with library.reading(drive) as conn:
        assert queries.get_asset(conn, "kept")["in_icloud"] == 0
        assert queries.pending_marks(conn) == []
        assert queries.original_path(conn, "kept") == KEPT


def test_an_everywhere_prune_takes_both_copies_of_only_that_asset_and_keeps_the_row(
    drive: Path, icloud: FakeICloud
) -> None:
    """An unbacked asset needs no proof here: discarding every copy is the request."""
    outcome = prune_marked(drive, ("kept", Mark.EVERYWHERE), ("unbacked", Mark.EVERYWHERE))

    assert sorted(icloud.deleted) == ["kept", "unbacked"]
    assert (outcome.freed_icloud, outcome.freed_drive, outcome.removed_files) == (2, 1, [KEPT])
    assert not (drive / KEPT).exists()
    assert (drive / LIVE_STILL).exists() and (drive / LIVE_CLIP).exists()
    with library.reading(drive) as conn:
        assert queries.get_asset(conn, "kept")["filename"] == "IMG_1.HEIC"
        assert set(library.backed_up(conn)) == {"live"}


def test_a_refused_icloud_delete_leaves_that_asset_alone_and_carries_on(
    drive: Path, icloud: FakeICloud
) -> None:
    """The drive's copy must survive a failure, its mark stay pending, and the rest still go."""
    icloud.refuses.add("kept")

    outcome = prune_marked(drive, ("kept", Mark.EVERYWHERE), ("unbacked", Mark.EVERYWHERE))

    assert [filename for filename, _ in outcome.failures] == ["IMG_1.HEIC"]
    assert icloud.deleted == ["unbacked"]
    assert (drive / KEPT).exists()
    with library.reading(drive) as conn:
        assert [row["asset_id"] for row in queries.pending_marks(conn)] == ["kept"]
        assert queries.get_asset(conn, "kept")["in_icloud"] == 1


def test_a_file_recorded_outside_the_drive_is_never_deleted(
    drive: Path, tmp_path: Path, icloud: FakeICloud
) -> None:
    outside = tmp_path / "outside.HEIC"
    outside.write_bytes(BYTES)
    with library.writing(drive) as conn:
        conn.execute("UPDATE files SET relative_path = ? WHERE asset_id = 'kept'", ("../outside.HEIC",))
        conn.commit()

    outcome = prune_marked(drive, ("kept", Mark.EVERYWHERE))

    assert outside.read_bytes() == BYTES
    assert [filename for filename, _ in outcome.failures] == ["IMG_1.HEIC"]
