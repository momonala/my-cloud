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
from typing import Any

from src.photos.models import PhotoMetadata

LIBRARY_NAME = "library.db"
DUMP_NAME = LIBRARY_NAME + ".dump"
SCHEMA_VERSION = 4

ORIGINAL = "original"
LIVE_VIDEO = "live_video"
_FILE_ORDER = (ORIGINAL, LIVE_VIDEO)


class Mark(StrEnum):
    """Which copies of an asset a prune deletes. The schema's CHECK on `marks.mark` lists the same."""

    ICLOUD = "icloud"
    DRIVE = "drive"
    EVERYWHERE = "everywhere"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS assets (
    id                       TEXT PRIMARY KEY,
    master_id                TEXT NOT NULL,
    filename                 TEXT NOT NULL,
    source_album             TEXT NOT NULL,

    in_icloud                INTEGER NOT NULL DEFAULT 1,
    icloud_gone_at           TEXT,
    first_seen_at            TEXT NOT NULL,

    item_type                TEXT NOT NULL,
    is_live_photo            INTEGER NOT NULL,
    asset_subtype_v2         INTEGER,
    hdr_type                 INTEGER,
    burst_flags              INTEGER,
    data_class_type          INTEGER,
    icloud_bytes             INTEGER NOT NULL,

    asset_date               TEXT NOT NULL,
    added_date               TEXT NOT NULL,
    original_creation_date   TEXT,
    import_date              TEXT,
    master_modified          TEXT,
    asset_modified           TEXT,
    time_zone_name           TEXT,
    time_zone_offset_seconds INTEGER,

    duration_seconds         REAL,
    video_frame_rate         REAL,
    orientation              INTEGER,
    original_orientation     INTEGER,

    is_favorite              INTEGER NOT NULL,
    is_hidden                INTEGER NOT NULL,
    rating                   INTEGER,
    title                    TEXT,
    description              TEXT,
    view_count               INTEGER,
    play_count               INTEGER,
    share_count              INTEGER,
    imported_by_bundle_id    TEXT,
    imported_by_display_name TEXT,

    latitude                 REAL,
    longitude                REAL,
    altitude                 REAL,
    gps_speed                REAL,
    gps_timestamp            TEXT,

    keywords                 TEXT,
    people                   TEXT,
    exif                     TEXT,

    camera_make  TEXT    GENERATED ALWAYS AS (json_extract(exif, '$."{TIFF}".Make'))               VIRTUAL,
    camera_model TEXT    GENERATED ALWAYS AS (json_extract(exif, '$."{TIFF}".Model'))              VIRTUAL,
    lens_model   TEXT    GENERATED ALWAYS AS (json_extract(exif, '$."{Exif}".LensModel'))          VIRTUAL,
    iso          INTEGER GENERATED ALWAYS AS (json_extract(exif, '$."{Exif}".ISOSpeedRatings[0]')) VIRTUAL,
    f_number     REAL    GENERATED ALWAYS AS (json_extract(exif, '$."{Exif}".FNumber'))            VIRTUAL,
    focal_length REAL    GENERATED ALWAYS AS (json_extract(exif, '$."{Exif}".FocalLength'))        VIRTUAL
);

CREATE TABLE IF NOT EXISTS asset_resources (
    asset_id     TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    kind         TEXT NOT NULL,
    size_bytes   INTEGER,
    content_type TEXT,
    width        INTEGER,
    height       INTEGER,
    checksum     TEXT,
    PRIMARY KEY (asset_id, kind)
) WITHOUT ROWID;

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
    mark        TEXT NOT NULL CHECK (mark IN ('icloud', 'drive', 'everywhere')),
    marked_at   TEXT NOT NULL,
    executed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_assets_date       ON assets (asset_date DESC);
CREATE INDEX IF NOT EXISTS idx_assets_album_date ON assets (source_album, asset_date DESC);
CREATE INDEX IF NOT EXISTS idx_assets_camera     ON assets (camera_model);
CREATE INDEX IF NOT EXISTS idx_assets_type       ON assets (item_type);
"""

_ASSET_COLUMNS = (
    "id",
    "master_id",
    "filename",
    "source_album",
    "item_type",
    "is_live_photo",
    "asset_subtype_v2",
    "hdr_type",
    "burst_flags",
    "data_class_type",
    "icloud_bytes",
    "asset_date",
    "added_date",
    "original_creation_date",
    "import_date",
    "master_modified",
    "asset_modified",
    "time_zone_name",
    "time_zone_offset_seconds",
    "duration_seconds",
    "video_frame_rate",
    "orientation",
    "original_orientation",
    "is_favorite",
    "is_hidden",
    "rating",
    "title",
    "description",
    "view_count",
    "play_count",
    "share_count",
    "imported_by_bundle_id",
    "imported_by_display_name",
    "latitude",
    "longitude",
    "altitude",
    "gps_speed",
    "gps_timestamp",
    "keywords",
    "people",
    "exif",
)


class SchemaMismatch(RuntimeError):
    """The library on the drive was written by a different version of this tool."""


@dataclass(frozen=True)
class BackedUpFile:
    """One file on the drive that an asset claims."""

    kind: str
    relative_path: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class BackedUpAsset:
    """Every file this drive holds for one asset. Half an asset is not backed up."""

    asset_id: str
    files: tuple[BackedUpFile, ...]

    def paths(self, directory: Path) -> list[Path]:
        return [directory / item.relative_path for item in self.files]


def exists(directory: Path) -> bool:
    """Whether `directory` holds a library to read: false for an unmounted drive too."""
    return (directory / LIBRARY_NAME).exists()


@contextmanager
def library(directory: Path) -> Iterator[sqlite3.Connection]:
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
    """Record a crawl that read every album end to end; return how many assets iCloud still holds."""
    survivors = {photo.id for photo in photos}
    with conn:
        _upsert(conn, photos)
        live = [row["id"] for row in conn.execute("SELECT id FROM assets WHERE in_icloud = 1")]
        _mark_gone(conn, [asset_id for asset_id in live if asset_id not in survivors])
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


def backed_up(conn: sqlite3.Connection) -> dict[str, BackedUpAsset]:
    """Every asset this drive holds files for, keyed by asset id."""
    grouped: dict[str, list[BackedUpFile]] = {}
    for row in conn.execute("SELECT * FROM files"):
        grouped.setdefault(row["asset_id"], []).append(
            BackedUpFile(
                kind=row["kind"],
                relative_path=row["relative_path"],
                size_bytes=row["size_bytes"],
                sha256=row["sha256"],
            )
        )
    return {
        asset_id: BackedUpAsset(asset_id=asset_id, files=tuple(sorted(files, key=_file_rank)))
        for asset_id, files in grouped.items()
    }


def _file_rank(item: BackedUpFile) -> int:
    """Raises ValueError on a kind this version does not know, rather than misfiling it."""
    return _FILE_ORDER.index(item.kind)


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
        _mark_gone(conn, [asset_id])


def forget_files(conn: sqlite3.Connection, asset_id: str) -> None:
    """Drop this drive's claim on an asset's files; the asset row survives."""
    with conn:
        conn.execute("DELETE FROM files WHERE asset_id = ?", (asset_id,))


def _upsert(conn: sqlite3.Connection, photos: Sequence[PhotoMetadata]) -> None:
    """Write `photos` over the library's rows, keeping `first_seen_at` and restoring `in_icloud`."""
    columns = ", ".join(_ASSET_COLUMNS)
    placeholders = ", ".join("?" * len(_ASSET_COLUMNS))
    updates = ", ".join(f"{name} = excluded.{name}" for name in _ASSET_COLUMNS if name != "id")
    conn.executemany(
        f"""
        INSERT INTO assets ({columns}, in_icloud, icloud_gone_at, first_seen_at)
        VALUES ({placeholders}, 1, NULL, ?)
        ON CONFLICT(id) DO UPDATE SET {updates}, in_icloud = 1, icloud_gone_at = NULL
        """,
        [(*_to_row(photo), stamp(datetime.now(UTC))) for photo in photos],
    )
    _write_resources(conn, photos)


def _write_resources(conn: sqlite3.Connection, photos: Sequence[PhotoMetadata]) -> None:
    conn.executemany("DELETE FROM asset_resources WHERE asset_id = ?", [(photo.id,) for photo in photos])
    conn.executemany(
        "INSERT INTO asset_resources VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (photo.id, kind, res.size_bytes, res.content_type, res.width, res.height, res.checksum)
            for photo in photos
            for kind, res in photo.resources.items()
        ],
    )


def _mark_gone(conn: sqlite3.Connection, asset_ids: Sequence[str]) -> None:
    """Record that assets have left iCloud, stamping `icloud_gone_at` only on the way out."""
    conn.executemany(
        "UPDATE assets SET in_icloud = 0, icloud_gone_at = ? WHERE id = ? AND in_icloud = 1",
        [(stamp(datetime.now(UTC)), asset_id) for asset_id in asset_ids],
    )


def _to_row(photo: PhotoMetadata) -> tuple[Any, ...]:
    """Flatten one asset into `_ASSET_COLUMNS` order."""
    fix = photo.location
    values: dict[str, Any] = {
        "icloud_bytes": photo.total_storage_bytes,
        "latitude": fix.latitude if fix else None,
        "longitude": fix.longitude if fix else None,
        "altitude": fix.altitude if fix else None,
        "gps_speed": fix.speed if fix else None,
        "gps_timestamp": stamp(fix.timestamp) if fix and fix.timestamp else None,
        "keywords": json.dumps(photo.keywords) if photo.keywords is not None else None,
        "people": json.dumps(photo.people),
        "exif": json.dumps(photo.exif) if photo.exif is not None else None,
    }
    for name in _ASSET_COLUMNS:
        if name not in values:
            field = getattr(photo, name)
            values[name] = stamp(field) if isinstance(field, datetime) else field
    return tuple(values[name] for name in _ASSET_COLUMNS)


def stamp(value: datetime) -> str:
    """Render a datetime as UTC ISO 8601, so string order is time order. Naive means UTC."""
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()
