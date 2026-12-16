"""Carry out the deletions the gallery's marks decide on.

Whichever copy a mark leaves behind is checked before the other goes. An `icloud`
mark needs the drive to hold every recorded file at its recorded size and hash. A
`drive` mark needs iCloud to still hold the asset outside Recently Deleted, asked
live at deletion time because the library's view is only as fresh as the last
pull. `everywhere` deletes the last copy on purpose and is not checked.

Deleting from iCloud moves the asset to Recently Deleted, where Apple keeps it
for 30 days; deleting from the drive is permanent.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.photos import library
from src.photos import queries
from src.photos.drive import damage
from src.photos.icloud_source import AssetNotFound
from src.photos.icloud_source import delete_asset
from src.photos.icloud_source import fetch_asset
from src.photos.icloud_source import is_in_trash
from src.photos.library import BackedUpFile
from src.photos.library import Mark

TAKES_ICLOUD = frozenset({Mark.ICLOUD, Mark.EVERYWHERE})
TAKES_DRIVE = frozenset({Mark.DRIVE, Mark.EVERYWHERE})


class NotInIcloud(Exception):
    """A `drive` mark's asset is no longer safely in iCloud, so the drive holds the only copy."""


@dataclass(frozen=True)
class Target:
    """One marked asset and everything deciding its fate depends on."""

    asset_id: str
    filename: str
    mark: Mark
    in_icloud: bool
    icloud_bytes: int
    files: tuple[BackedUpFile, ...]

    @property
    def drive_bytes(self) -> int:
        return sum(item.size_bytes for item in self.files)

    @property
    def frees_icloud(self) -> bool:
        return self.in_icloud and self.mark in TAKES_ICLOUD

    @property
    def frees_drive(self) -> bool:
        return bool(self.files) and self.mark in TAKES_DRIVE


@dataclass(frozen=True)
class Blocked:
    """A marked asset this run will not touch, and why not."""

    target: Target
    reason: str


@dataclass(frozen=True)
class PrunePlan:
    """What a prune would delete, and what it refuses to."""

    ready: tuple[Target, ...] = ()
    blocked: tuple[Blocked, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.ready

    def icloud_bytes(self, mark: Mark | None = None) -> int:
        """What iCloud gets back, from every ready target or only those of one mark."""
        return sum(target.icloud_bytes for target in self._of(mark) if target.frees_icloud)

    def drive_bytes(self, mark: Mark | None = None) -> int:
        """What the drive gets back, from every ready target or only those of one mark."""
        return sum(target.drive_bytes for target in self._of(mark) if target.frees_drive)

    def _of(self, mark: Mark | None) -> list[Target]:
        return [target for target in self.ready if mark is None or target.mark == mark]


@dataclass(frozen=True)
class PruneOutcome:
    """What a prune actually did."""

    freed_icloud: tuple[str, ...] = ()
    freed_drive: tuple[str, ...] = ()
    failures: tuple[tuple[str, str], ...] = ()
    icloud_bytes: int = 0
    drive_bytes: int = 0


def build_plan(conn: sqlite3.Connection, directory: Path, *, mark: Mark | None = None) -> PrunePlan:
    """Sort every pending mark, or those of one kind, into what this run will delete and what it will not."""
    held = library.backed_up(conn)
    ready: list[Target] = []
    blocked: list[Blocked] = []
    for row in queries.pending_marks(conn, mark):
        asset = held.get(row["asset_id"])
        target = Target(
            asset_id=row["asset_id"],
            filename=row["filename"],
            mark=Mark(row["mark"]),
            in_icloud=bool(row["in_icloud"]),
            icloud_bytes=row["icloud_bytes"],
            files=asset.files if asset else (),
        )
        reason = _refusal(target, directory)
        if reason is None:
            ready.append(target)
        else:
            blocked.append(Blocked(target=target, reason=reason))
    return PrunePlan(ready=tuple(ready), blocked=tuple(blocked))


def _refusal(target: Target, directory: Path) -> str | None:
    """Why this target must not be deleted, or None if it may be."""
    if not target.in_icloud and not target.files:
        return "already gone from iCloud and not on the drive"
    match target.mark:
        case Mark.EVERYWHERE:
            return None
        case Mark.DRIVE:
            if not target.files:
                return "nothing on the drive to delete"
            if not target.in_icloud:
                return "already gone from iCloud: the drive holds the only copy"
            return None
        case Mark.ICLOUD:
            if not target.in_icloud:
                return "already gone from iCloud"
            if not target.files:
                return "not backed up: the drive holds no copy to fall back on"
            return next((problem for item in target.files if (problem := damage(directory, item))), None)


def apply_plan(plan: PrunePlan, directory: Path, conn: sqlite3.Connection, *, api: Any) -> PruneOutcome:
    """Delete what the plan is ready to delete, one asset at a time.

    iCloud goes before the drive, so a failure leaves at least the copy the asset
    started with. A failure on one asset is recorded and the run moves on; the
    mark is stamped executed only once everything it asked for has happened.
    """
    freed_icloud: list[str] = []
    freed_drive: list[str] = []
    failures: list[tuple[str, str]] = []
    icloud_bytes = 0
    drive_bytes = 0

    for target in plan.ready:
        try:
            if target.frees_icloud:
                delete_asset(fetch_asset(api, target.asset_id))
                library.record_gone(conn, target.asset_id)
                freed_icloud.append(target.asset_id)
                icloud_bytes += target.icloud_bytes
            if target.frees_drive:
                if target.mark == Mark.DRIVE:
                    _require_in_icloud(api, target)
                _remove_from_drive(conn, target, directory)
                freed_drive.append(target.asset_id)
                drive_bytes += target.drive_bytes
            queries.record_executed(conn, target.asset_id)
        except Exception as error:  # noqa: BLE001 -- one asset's failure must not abandon the rest
            failures.append((target.asset_id, f"{type(error).__name__}: {error}"))

    return PruneOutcome(
        freed_icloud=tuple(freed_icloud),
        freed_drive=tuple(freed_drive),
        failures=tuple(failures),
        icloud_bytes=icloud_bytes,
        drive_bytes=drive_bytes,
    )


def _require_in_icloud(api: Any, target: Target) -> None:
    """Raises NotInIcloud unless iCloud holds the asset right now, outside Recently Deleted."""
    try:
        asset = fetch_asset(api, target.asset_id)
    except AssetNotFound as error:
        raise NotInIcloud(f"{target.filename} is no longer in iCloud") from error
    if is_in_trash(asset):
        raise NotInIcloud(f"{target.filename} is in Recently Deleted, so the drive would hold the only copy")


def _remove_from_drive(conn: sqlite3.Connection, target: Target, directory: Path) -> None:
    """Unlink the asset's files, then forget them, so no row ever points at a deleted file."""
    for item in target.files:
        (directory / item.relative_path).unlink(missing_ok=True)
    library.forget_files(conn, target.asset_id)
