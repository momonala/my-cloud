"""Deleting is the one thing here that cannot be undone by running it again.

So what these pin is the refusals. An `icloud` mark exists to free space while
the drive keeps the photo, and it is only worth anything if the drive really
does hold it: every way that can be false has a test. The happy path is one
test; the ways to lose a photo are the rest.
"""

import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from src.photos import cli
from src.photos import library
from src.photos import prune
from src.photos import queries
from src.photos.library import Mark
from tests.icloud_factories import FakeICloud
from tests.icloud_factories import make_photo
from tests.icloud_factories import record_backup

BYTES = b"the original, as downloaded"


@pytest.fixture
def drive(tmp_path: Path) -> Path:
    """A drive holding `kept`, whose original is really there and really matches.

    `unbacked` is an asset iCloud has and the drive does not, which is the state
    an `icloud` mark must refuse.
    """
    directory = tmp_path / "drive"
    (directory / "2024").mkdir(parents=True)
    original = directory / "2024" / "IMG_1~kept.HEIC"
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


def plan_for(directory: Path, asset_id: str, mark: Mark) -> prune.PrunePlan:
    with library.library(directory) as conn:
        queries.set_mark(conn, asset_id, mark)
        return prune.build_plan(conn, directory)


def test_an_icloud_mark_whose_copy_is_on_the_drive_is_ready(drive: Path) -> None:
    plan = plan_for(drive, "kept", Mark.ICLOUD)

    assert [target.asset_id for target in plan.ready] == ["kept"]
    assert plan.blocked == ()
    # The drive keeps its copy, so this frees nothing there.
    assert plan.drive_bytes() == 0


def test_an_icloud_mark_on_an_asset_the_drive_never_held_is_refused(drive: Path) -> None:
    plan = plan_for(drive, "unbacked", Mark.ICLOUD)

    assert plan.is_empty
    assert "not backed up" in plan.blocked[0].reason


def test_an_icloud_mark_is_refused_once_the_file_is_gone(drive: Path) -> None:
    (drive / "2024" / "IMG_1~kept.HEIC").unlink()

    plan = plan_for(drive, "kept", Mark.ICLOUD)

    assert plan.is_empty
    assert plan.blocked[0].reason == "missing: 2024/IMG_1~kept.HEIC"


def test_an_icloud_mark_is_refused_when_the_bytes_have_changed(drive: Path) -> None:
    """Same length, different content: only the hash catches this one."""
    (drive / "2024" / "IMG_1~kept.HEIC").write_bytes(b"X" * len(BYTES))

    plan = plan_for(drive, "kept", Mark.ICLOUD)

    assert plan.is_empty
    assert plan.blocked[0].reason == "hash mismatch: 2024/IMG_1~kept.HEIC"


def test_an_everywhere_mark_needs_no_backup_to_fall_back_on(drive: Path) -> None:
    """Discarding the copy is the request, so there is nothing to verify."""
    plan = plan_for(drive, "unbacked", Mark.EVERYWHERE)

    assert [target.asset_id for target in plan.ready] == ["unbacked"]


def test_a_drive_mark_whose_photo_is_still_in_icloud_is_ready(drive: Path) -> None:
    """The surviving copy is Apple's, so there is nothing on the drive to verify."""
    plan = plan_for(drive, "kept", Mark.DRIVE)

    assert [target.asset_id for target in plan.ready] == ["kept"]
    assert plan.drive_bytes() == len(BYTES)
    # iCloud keeps its copy, so this frees nothing there.
    assert plan.icloud_bytes() == 0


def test_a_drive_mark_is_refused_once_the_photo_has_left_icloud(drive: Path) -> None:
    """The mirror of the `icloud` gate: never delete the copy that is the last one."""
    with library.library(drive) as conn:
        queries.set_mark(conn, "kept", Mark.DRIVE)
        library.record_gone(conn, "kept")
        plan = prune.build_plan(conn, drive)

    assert plan.is_empty
    assert "the drive holds the only copy" in plan.blocked[0].reason


@pytest.mark.parametrize("gone", ["trashed", "missing"])
def test_a_drive_mark_is_refused_when_icloud_has_let_go_since_the_last_pull(
    drive: Path, icloud: FakeICloud, gone: str
) -> None:
    """The library's view of iCloud is a pull old, so the live answer is what decides."""
    getattr(icloud, gone).add("kept")

    outcome = prune_marked(drive, ("kept", Mark.DRIVE))

    assert [asset_id for asset_id, _ in outcome.failures] == ["kept"]
    assert "NotInIcloud" in outcome.failures[0][1]
    assert (drive / "2024" / "IMG_1~kept.HEIC").read_bytes() == BYTES


def test_an_icloud_mark_is_refused_when_a_live_photo_has_lost_its_clip(drive: Path) -> None:
    """Half a Live Photo is not a backup of it."""
    still = drive / "2024" / "IMG_3~live.HEIC"
    clip = drive / "2024" / "IMG_3~live.MOV"
    still.write_bytes(b"still")
    clip.write_bytes(b"motion")
    with library.library(drive) as conn:
        library.replace_assets(conn, [make_photo("live", "IMG_3.HEIC", size=5, live_size=6)])
        record_backup(conn, drive, "live", still, clip)
    clip.unlink()

    plan = plan_for(drive, "live", Mark.ICLOUD)

    assert plan.is_empty
    assert plan.blocked[0].reason == "missing: 2024/IMG_3~live.MOV"


def test_a_drive_mark_on_an_asset_the_drive_never_held_is_refused(drive: Path) -> None:
    plan = plan_for(drive, "unbacked", Mark.DRIVE)

    assert plan.is_empty
    assert "nothing on the drive to delete" in plan.blocked[0].reason


def test_a_drive_prune_takes_the_drive_copy_and_leaves_icloud_alone(drive: Path, icloud: FakeICloud) -> None:
    original = drive / "2024" / "IMG_1~kept.HEIC"
    with library.library(drive) as conn:
        queries.set_mark(conn, "kept", Mark.DRIVE)
        outcome = prune.apply_plan(prune.build_plan(conn, drive), drive, conn, api=None)

    assert icloud.deleted == []
    assert outcome.freed_icloud == ()
    assert outcome.freed_drive == ("kept",)
    assert (outcome.icloud_bytes, outcome.drive_bytes) == (0, len(BYTES))
    assert not original.exists()

    with library.reading(drive) as conn:
        assert _in_icloud(conn, "kept") == 1
        assert queries.original_path(conn, "kept") is None
        assert queries.pending_marks(conn) == []


def test_an_asset_already_gone_from_everywhere_is_not_deleted_again(drive: Path) -> None:
    with library.library(drive) as conn:
        queries.set_mark(conn, "unbacked", Mark.EVERYWHERE)
        library.record_gone(conn, "unbacked")
        plan = prune.build_plan(conn, drive)

    assert plan.is_empty
    assert "already gone" in plan.blocked[0].reason


def test_an_icloud_prune_frees_icloud_and_leaves_the_drive_alone(drive: Path, icloud: FakeICloud) -> None:
    original = drive / "2024" / "IMG_1~kept.HEIC"
    with library.library(drive) as conn:
        queries.set_mark(conn, "kept", Mark.ICLOUD)
        outcome = prune.apply_plan(prune.build_plan(conn, drive), drive, conn, api=None)

    assert icloud.deleted == ["kept"]
    assert outcome.freed_icloud == ("kept",)
    assert outcome.freed_drive == ()
    assert (outcome.icloud_bytes, outcome.drive_bytes) == (len(BYTES), 0)
    assert original.read_bytes() == BYTES

    with library.reading(drive) as conn:
        assert _in_icloud(conn, "kept") == 0
        # Nothing left to do, and the library still describes the photo it holds.
        assert queries.pending_marks(conn) == []
        assert queries.original_path(conn, "kept") == "2024/IMG_1~kept.HEIC"


def test_an_everywhere_prune_takes_the_drive_copy_too(drive: Path, icloud: FakeICloud) -> None:
    original = drive / "2024" / "IMG_1~kept.HEIC"
    with library.library(drive) as conn:
        queries.set_mark(conn, "kept", Mark.EVERYWHERE)
        outcome = prune.apply_plan(prune.build_plan(conn, drive), drive, conn, api=None)

    assert outcome.freed_drive == ("kept",)
    assert not original.exists()

    with library.reading(drive) as conn:
        # The row outlives the bytes: it is the only record the photo existed.
        assert queries.original_path(conn, "kept") is None
        assert queries.get_asset(conn, "kept")["filename"] == "IMG_1.HEIC"


def test_a_refused_icloud_delete_leaves_that_asset_alone_and_carries_on(
    drive: Path, icloud: FakeICloud
) -> None:
    """The drive's copy must survive a failure, its mark stay pending, and the rest still go."""
    icloud.refuses.add("kept")

    outcome = prune_marked(drive, ("kept", Mark.EVERYWHERE), ("unbacked", Mark.EVERYWHERE))

    assert [asset_id for asset_id, _ in outcome.failures] == ["kept"]
    assert icloud.deleted == ["unbacked"]
    assert (drive / "2024" / "IMG_1~kept.HEIC").exists()

    with library.reading(drive) as conn:
        assert [row["asset_id"] for row in queries.pending_marks(conn)] == ["kept"]
        assert _in_icloud(conn, "kept") == 1


def test_a_plan_can_be_held_to_one_kind_of_mark(drive: Path) -> None:
    with library.library(drive) as conn:
        queries.set_mark(conn, "kept", Mark.ICLOUD)
        queries.set_mark(conn, "unbacked", Mark.EVERYWHERE)

        assert [target.asset_id for target in prune.build_plan(conn, drive).ready] == ["kept", "unbacked"]
        held = prune.build_plan(conn, drive, mark=Mark.EVERYWHERE)

    assert [target.asset_id for target in held.ready] == ["unbacked"]


def test_re_marking_an_executed_asset_makes_it_pending_again(drive: Path, icloud: FakeICloud) -> None:
    """An asset recovered from Recently Deleted and marked again is a fresh decision."""
    with library.library(drive) as conn:
        queries.set_mark(conn, "kept", Mark.ICLOUD)
        prune.apply_plan(prune.build_plan(conn, drive), drive, conn, api=None)
        assert queries.pending_marks(conn) == []

        queries.set_mark(conn, "kept", Mark.EVERYWHERE)

        assert [row["mark"] for row in queries.pending_marks(conn)] == [Mark.EVERYWHERE]


def _in_icloud(conn: sqlite3.Connection, asset_id: str) -> int:
    return int(conn.execute("SELECT in_icloud FROM assets WHERE id = ?", (asset_id,)).fetchone()[0])


def test_the_command_prints_the_plan_and_deletes_nothing_without_yes(
    drive: Path, icloud: FakeICloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "PHOTOS_DIR", drive)
    with library.library(drive) as conn:
        queries.set_mark(conn, "kept", Mark.EVERYWHERE)

    result = CliRunner().invoke(cli.app, ["prune"])

    assert result.exit_code == 0
    assert f"{len(BYTES):.1f} B" in result.output, "what the drive gets back is in the plan"
    assert "Re-run with --yes" in result.output
    assert icloud.deleted == []
    assert (drive / "2024" / "IMG_1~kept.HEIC").exists()
