"""The library database on the drive: `assets` is what iCloud reported, `files` is what this drive holds."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from src.photos.models import PhotoMetadata

LIBRARY_NAME = "library.db"
DUMP_NAME = LIBRARY_NAME + ".dump"
SCHEMA_VERSION = 1

ORIGINAL = "original"
ORIGINAL_VIDEO = "original_video"


class Mark(StrEnum):
    """Which copies of an asset a prune deletes. The schema's CHECK on `marks.mark` lists the same."""

    ICLOUD = "icloud"
    EVERYWHERE = "everywhere"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS assets (
    id               TEXT PRIMARY KEY,
    filename         TEXT NOT NULL,
    source_album     TEXT NOT NULL,
    item_type        TEXT NOT NULL,
    asset_date       TEXT NOT NULL,
    duration_seconds REAL,
    original_bytes   INTEGER,
    live_video_bytes INTEGER,
    in_icloud        INTEGER NOT NULL DEFAULT 1,
    raw              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    asset_id      TEXT NOT NULL REFERENCES assets(id),
    kind          TEXT NOT NULL,
    relative_path TEXT NOT NULL UNIQUE,
    size_bytes    INTEGER NOT NULL,
    sha256        TEXT NOT NULL,
    PRIMARY KEY (asset_id, kind)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS marks (
    asset_id    TEXT PRIMARY KEY REFERENCES assets(id),
    mark        TEXT NOT NULL CHECK (mark IN ('icloud', 'everywhere')),
    marked_at   TEXT NOT NULL,
    executed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_assets_date ON assets (asset_date DESC);
"""


class SchemaMismatch(RuntimeError):
    """The library on the drive was written by a different version of this tool."""


@dataclass(frozen=True)
class BackedUpFile:
    """One file on the drive that an asset claims."""

    kind: str
    relative_path: str
    size_bytes: int
    sha256: str


def exists(directory: Path) -> bool:
    """Whether `directory` holds a library to read: false for an unmounted drive too."""
    return (directory / LIBRARY_NAME).exists()


@contextmanager
def writing(directory: Path) -> Iterator[sqlite3.Connection]:
    """Open the drive's library for writing, creating the schema if the file is new."""
    conn = sqlite3.connect(directory / LIBRARY_NAME)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        if _schema_version(conn) == 0:
            conn.executescript(_SCHEMA)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.commit()
        _require_current(conn, directory)
        yield conn
    finally:
        conn.close()


@contextmanager
def reading(directory: Path) -> Iterator[sqlite3.Connection]:
    """Open the library read-only, so a page view never writes a journal to the drive."""
    conn = sqlite3.connect(f"file:{directory / LIBRARY_NAME}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        _require_current(conn, directory)
        yield conn
    finally:
        conn.close()


def _schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _require_current(conn: sqlite3.Connection, directory: Path) -> None:
    found = _schema_version(conn)
    if found != SCHEMA_VERSION:
        raise SchemaMismatch(
            f"{directory / LIBRARY_NAME} is schema v{found}, this tool speaks v{SCHEMA_VERSION}."
        )


def replace_assets(conn: sqlite3.Connection, photos: Sequence[PhotoMetadata]) -> int:
    """Record a crawl that read every album end to end; return how many assets iCloud still holds.

    An asset the crawl did not find keeps its row with `in_icloud = 0`: the drive may hold its only copy.
    """
    with conn:
        conn.execute("UPDATE assets SET in_icloud = 0")
        conn.executemany(
            """
            INSERT INTO assets (id, filename, source_album, item_type, asset_date, duration_seconds,
                                original_bytes, live_video_bytes, in_icloud, raw)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(id) DO UPDATE SET
                filename = excluded.filename, source_album = excluded.source_album,
                item_type = excluded.item_type, asset_date = excluded.asset_date,
                duration_seconds = excluded.duration_seconds, original_bytes = excluded.original_bytes,
                live_video_bytes = excluded.live_video_bytes, in_icloud = 1, raw = excluded.raw
            """,
            [
                (
                    photo.id,
                    photo.filename,
                    photo.source_album,
                    photo.item_type,
                    stamp(photo.asset_date),
                    photo.duration_seconds,
                    photo.original_bytes,
                    photo.live_video_bytes,
                    json.dumps(photo.raw),
                )
                for photo in photos
            ],
        )
    return int(conn.execute("SELECT count(*) FROM assets WHERE in_icloud = 1").fetchone()[0])


def write_dump(conn: sqlite3.Connection, directory: Path) -> int:
    """Write the SQL that recreates this library, and return its size in bytes."""
    path = directory / DUMP_NAME
    temp = path.with_name(path.name + ".tmp")
    try:
        with temp.open("w") as out:
            out.writelines(f"{line}\n" for line in conn.iterdump())
            out.write(f"PRAGMA user_version={SCHEMA_VERSION};\n")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return path.stat().st_size


def backed_up(conn: sqlite3.Connection) -> dict[str, list[BackedUpFile]]:
    """Every file this drive holds, grouped by asset id."""
    grouped: dict[str, list[BackedUpFile]] = {}
    for row in conn.execute("SELECT * FROM files"):
        grouped.setdefault(row["asset_id"], []).append(
            BackedUpFile(row["kind"], row["relative_path"], row["size_bytes"], row["sha256"])
        )
    return grouped


def record_files(conn: sqlite3.Connection, asset_id: str, files: Sequence[BackedUpFile]) -> None:
    """Note that this drive now holds `files` for `asset_id`, committed at once."""
    with conn:
        conn.executemany(
            """
            INSERT INTO files (asset_id, kind, relative_path, size_bytes, sha256) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(asset_id, kind) DO UPDATE SET
                relative_path = excluded.relative_path, size_bytes = excluded.size_bytes,
                sha256 = excluded.sha256
            """,
            [(asset_id, item.kind, item.relative_path, item.size_bytes, item.sha256) for item in files],
        )


def record_gone(conn: sqlite3.Connection, asset_id: str) -> None:
    """Record that this tool deleted an asset from iCloud, ahead of the next pull noticing."""
    with conn:
        conn.execute("UPDATE assets SET in_icloud = 0 WHERE id = ?", (asset_id,))


def forget_files(conn: sqlite3.Connection, asset_id: str) -> None:
    """Drop this drive's claim on an asset's files; the asset row survives."""
    with conn:
        conn.execute("DELETE FROM files WHERE asset_id = ?", (asset_id,))


def stamp(value: datetime) -> str:
    """Render a datetime as UTC ISO 8601, so string order is time order. Naive means UTC."""
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()
