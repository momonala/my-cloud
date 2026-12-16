"""Deleting is the one thing here that cannot be undone by running it again.

So what these pin is the refusals: a mark is only carried out once the copy it
leaves behind is proven to be there. The happy paths are one test per mark.
"""

import sqlite3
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


@pytest.fixture
def drive(tmp_path: Path) -> Path:
    """A drive holding `kept`, really there and really matching; `unbacked` is only in iCloud."""
    directory = tmp_path / "drive"
    (directory / "2024").mkdir(parents=True)
    original = directory / KEPT
    original.write_bytes(BYTES)

    with library.library(directory) as conn:
        library.replace_assets(
            conn,
            [
                make_photo("kept", "IMG_1.HEIC", size=len(BYTES)),
                make_photo("unbacked", "IMG_2.HEIC", size=4_000),
            ],
        )
        record_backup(conn, directory, "kept", original)
    return directory


@pytest.fixture
def icloud(monkeypatch: pytest.MonkeyPatch) -> FakeICloud:
    return FakeICloud().install(monkeypatch)


def prune_marked(directory: Path, *marks: tuple[str, Mark]) -> prune.PruneOutcome:
    with library.library(directory) as conn:
        for asset_id, mark in marks:
            queries.set_mark(conn, asset_id, mark)
        return prune.apply_plan(prune.build_plan(conn, directory), directory, conn, api=None)


def _in_icloud(conn: sqlite3.Connection, asset_id: str) -> int:
    return int(conn.execute("SELECT in_icloud FROM assets WHERE id = ?", (asset_id,)).fetchone()[0])


def _nothing(conn: sqlite3.Connection, drive: Path) -> None:
    pass


def _change_the_bytes(conn: sqlite3.Connection, drive: Path) -> None:
    """Same length, different content: only the hash catches this one."""
    (drive / KEPT).write_bytes(b"X" * len(BYTES))


def _lose_a_live_photo_clip(conn: sqlite3.Connection, drive: Path) -> None:
    still, clip = drive / "2024" / "IMG_3~live.HEIC", drive / "2024" / "IMG_3~live.MOV"
    still.write_bytes(b"still")
    clip.write_bytes(b"motion")
    library.replace_assets(
        conn,
        [
            make_photo("kept", "IMG_1.HEIC", size=len(BYTES)),
            make_photo("live", "IMG_3.HEIC", size=5, live_size=6),
        ],
    )
    record_backup(conn, drive, "live", still, clip)
    clip.unlink()


def _leave_icloud(asset_id: str) -> Callable[[sqlite3.Connection, Path], None]:
    return lambda conn, _drive: library.record_gone(conn, asset_id)


@pytest.mark.parametrize(
    ("setup", "asset_id", "mark", "reason"),
    [
        (_nothing, "unbacked", Mark.ICLOUD, "not backed up: the drive holds no copy to fall back on"),
        (_change_the_bytes, "kept", Mark.ICLOUD, f"hash mismatch: {KEPT}"),
        (_lose_a_live_photo_clip, "live", Mark.ICLOUD, "missing: 2024/IMG_3~live.MOV"),
        (
            _leave_icloud("kept"),
            "kept",
            Mark.DRIVE,
            "already gone from iCloud: the drive holds the only copy",
        ),
        (_nothing, "unbacked", Mark.DRIVE, "nothing on the drive to delete"),
        (
            _leave_icloud("unbacked"),
            "unbacked",
            Mark.EVERYWHERE,
            "already gone from iCloud and not on the drive",
        ),
    ],
    ids=[
        "icloud-unbacked",
        "icloud-hash",
        "icloud-half-live-photo",
        "drive-last-copy",
        "drive-unbacked",
        "gone",
    ],
)
def test_a_mark_whose_surviving_copy_is_unproven_is_refused_and_stays_pending(
    drive: Path,
    icloud: FakeICloud,
    setup: Callable[[sqlite3.Connection, Path], None],
    asset_id: str,
    mark: Mark,
    reason: str,
) -> None:
    with library.library(drive) as conn:
        setup(conn, drive)
        queries.set_mark(conn, asset_id, mark)
        plan = prune.build_plan(conn, drive)
        outcome = prune.apply_plan(plan, drive, conn, api=None)

        assert plan.ready == ()
        assert [(held.target.asset_id, held.reason) for held in plan.blocked] == [(asset_id, reason)]
        assert (outcome.freed_icloud, outcome.freed_drive, icloud.deleted) == (0, 0, [])
        assert [row["asset_id"] for row in queries.pending_marks(conn)] == [asset_id]


@pytest.mark.parametrize("gone", ["trashed", "missing"])
def test_a_drive_mark_is_refused_when_icloud_has_let_go_since_the_last_pull(
    drive: Path, icloud: FakeICloud, gone: str
) -> None:
    """The library's view of iCloud is a pull old, so the live answer is what decides."""
    getattr(icloud, gone).add("kept")

    outcome = prune_marked(drive, ("kept", Mark.DRIVE))

    assert [asset_id for asset_id, _ in outcome.failures] == ["kept"]
    assert "NotInIcloud" in outcome.failures[0][1]
    assert (drive / KEPT).read_bytes() == BYTES


def test_a_drive_prune_takes_the_drive_copy_and_leaves_icloud_alone(drive: Path, icloud: FakeICloud) -> None:
    outcome = prune_marked(drive, ("kept", Mark.DRIVE))

    assert icloud.deleted == []
    assert (outcome.freed_icloud, outcome.freed_drive, outcome.removed_files) == (0, 1, [KEPT])
    assert not (drive / KEPT).exists()
    with library.reading(drive) as conn:
        assert _in_icloud(conn, "kept") == 1
        assert queries.original_path(conn, "kept") is None
        assert queries.pending_marks(conn) == []


def test_an_icloud_prune_frees_icloud_and_leaves_the_drive_alone(drive: Path, icloud: FakeICloud) -> None:
    outcome = prune_marked(drive, ("kept", Mark.ICLOUD))

    assert icloud.deleted == ["kept"]
    assert (outcome.freed_icloud, outcome.freed_drive, outcome.removed_files) == (1, 0, [])
    assert (drive / KEPT).read_bytes() == BYTES
    with library.reading(drive) as conn:
        assert _in_icloud(conn, "kept") == 0
        assert queries.pending_marks(conn) == []
        assert queries.original_path(conn, "kept") == KEPT


def test_an_everywhere_prune_takes_both_copies_and_keeps_the_row(drive: Path, icloud: FakeICloud) -> None:
    """An unbacked asset needs no proof here: discarding every copy is the request."""
    outcome = prune_marked(drive, ("kept", Mark.EVERYWHERE), ("unbacked", Mark.EVERYWHERE))

    assert sorted(icloud.deleted) == ["kept", "unbacked"]
    assert (outcome.freed_icloud, outcome.freed_drive, outcome.removed_files) == (2, 1, [KEPT])
    assert not (drive / KEPT).exists()
    with library.reading(drive) as conn:
        assert queries.get_asset(conn, "kept")["filename"] == "IMG_1.HEIC"


def test_a_refused_icloud_delete_leaves_that_asset_alone_and_carries_on(
    drive: Path, icloud: FakeICloud
) -> None:
    """The drive's copy must survive a failure, its mark stay pending, and the rest still go."""
    icloud.refuses.add("kept")

    outcome = prune_marked(drive, ("kept", Mark.EVERYWHERE), ("unbacked", Mark.EVERYWHERE))

    assert [asset_id for asset_id, _ in outcome.failures] == ["kept"]
    assert icloud.deleted == ["unbacked"]
    assert (drive / KEPT).exists()
    with library.reading(drive) as conn:
        assert [row["asset_id"] for row in queries.pending_marks(conn)] == ["kept"]
        assert _in_icloud(conn, "kept") == 1


def test_a_mark_changed_mid_prune_stays_pending(drive: Path, icloud: FakeICloud) -> None:
    """The plan is a snapshot: the newer `everywhere` decision was never carried out, so it must not close."""
    with library.library(drive) as conn:
        queries.set_mark(conn, "kept", Mark.ICLOUD)
        plan = prune.build_plan(conn, drive)
        queries.set_mark(conn, "kept", Mark.EVERYWHERE)
        prune.apply_plan(plan, drive, conn, api=None)

        assert icloud.deleted == ["kept"]
        assert [row["mark"] for row in queries.pending_marks(conn)] == [Mark.EVERYWHERE]
