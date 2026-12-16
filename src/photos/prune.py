"""Carry out the gallery's marks, checking the copy a mark leaves behind before the other goes.

An iCloud delete lands in Recently Deleted for 30 days; a drive delete is permanent.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any

from src.photos import library
from src.photos import queries
from src.photos.drive import damage
from src.photos.icloud_source import AssetNotFound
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
    files: tuple[BackedUpFile, ...]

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


@dataclass
class PruneOutcome:
    """What a prune actually did. `removed_files` are drive-relative paths."""

    freed_icloud: int = 0
    freed_drive: int = 0
    failures: list[tuple[str, str]] = field(default_factory=list)
    removed_files: list[str] = field(default_factory=list)


def build_plan(conn: sqlite3.Connection, directory: Path) -> PrunePlan:
    """Sort every pending mark into what this run will delete and what it will not."""
    held = library.backed_up(conn)
    ready: list[Target] = []
    blocked: list[Blocked] = []
    for row in queries.pending_marks(conn):
        asset = held.get(row["asset_id"])
        target = Target(
            asset_id=row["asset_id"],
            filename=row["filename"],
            mark=Mark(row["mark"]),
            in_icloud=bool(row["in_icloud"]),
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
    outcome = PruneOutcome()
    for target in plan.ready:
        try:
            if target.frees_icloud:
                fetch_asset(api, target.asset_id).delete()
                library.record_gone(conn, target.asset_id)
                outcome.freed_icloud += 1
            if target.frees_drive:
                if target.mark == Mark.DRIVE:
                    _require_in_icloud(api, target)
                _remove_from_drive(conn, target, directory)
                outcome.freed_drive += 1
                outcome.removed_files.extend(item.relative_path for item in target.files)
            queries.record_executed(conn, target.asset_id, target.mark)
        except Exception as error:  # noqa: BLE001 -- one asset's failure must not abandon the rest
            outcome.failures.append((target.asset_id, f"{type(error).__name__}: {error}"))
    return outcome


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
