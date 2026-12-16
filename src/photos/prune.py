"""Carry out the gallery's marks, freeing iCloud only when the drive holds an intact copy.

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
from src.photos.drive import on_drive
from src.photos.icloud_source import fetch_asset
from src.photos.library import BackedUpFile
from src.photos.library import Mark


@dataclass
class PruneOutcome:
    """What a prune did. `blocked` and `failures` pair a filename with why."""

    freed_icloud: int = 0
    freed_drive: int = 0
    blocked: list[tuple[str, str]] = field(default_factory=list)
    failures: list[tuple[str, str]] = field(default_factory=list)
    removed_files: list[str] = field(default_factory=list)  # drive-relative paths


def prune(conn: sqlite3.Connection, directory: Path, *, api: Any) -> PruneOutcome:
    """Carry out every pending mark, one asset at a time.

    iCloud goes before the drive, so a failure leaves at least the copy the asset
    started with. An iCloud mark is refused unless the drive holds an intact copy. A
    refused or failed asset stays marked and the run moves on; a mark is stamped
    executed once nothing it asked for is left, including when that was already so.
    """
    outcome = PruneOutcome()
    held = library.backed_up(conn)
    for row in queries.pending_marks(conn):
        asset_id, mark, in_icloud = row["asset_id"], Mark(row["mark"]), bool(row["in_icloud"])
        files = held.get(asset_id, [])
        try:
            if mark == Mark.ICLOUD and in_icloud and (reason := _no_safe_copy(files, directory)):
                outcome.blocked.append((row["filename"], reason))
                continue
            if in_icloud:
                fetch_asset(api, asset_id).delete()
                library.record_gone(conn, asset_id)
                outcome.freed_icloud += 1
            if mark == Mark.EVERYWHERE and files:
                for item in files:
                    on_drive(directory, item.relative_path).unlink(missing_ok=True)
                library.forget_files(conn, asset_id)
                outcome.freed_drive += 1
                outcome.removed_files.extend(item.relative_path for item in files)
            queries.record_executed(conn, asset_id)
        except Exception as error:  # noqa: BLE001 -- one asset's failure must not abandon the rest
            outcome.failures.append((row["filename"], f"{type(error).__name__}: {error}"))
    return outcome


def _no_safe_copy(files: list[BackedUpFile], directory: Path) -> str | None:
    """Why the drive's copy cannot stand in for iCloud's, or None if it is intact."""
    if not files:
        return "not backed up: the drive holds no copy to fall back on"
    return next((problem for item in files if (problem := damage(directory, item))), None)
