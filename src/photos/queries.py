"""The gallery's reads over the library (filter, sort, page, facet), plus its marks."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from typing import Any

from src.photos import library
from src.photos.icloud_source import TRASH_ALBUM
from src.photos.library import Mark

_RESOURCES = "LEFT JOIN asset_resources r ON r.asset_id = a.id AND r.kind = 'original'"
_FILES = "LEFT JOIN files f ON f.asset_id = a.id AND f.kind = 'original'"
# Pending marks only: an executed one stays as history but is no longer a decision.
_MARKS = "LEFT JOIN marks m ON m.asset_id = a.id AND m.executed_at IS NULL"

_JOINS = f"FROM assets a {_RESOURCES} {_FILES} {_MARKS}"

# No generated columns: each runs json_extract over the exif blob, which costs a grid page seconds.
_GRID_ROW = f"""
SELECT a.id, a.filename, a.asset_date, a.source_album, a.item_type, a.in_icloud,
       a.is_favorite, a.is_live_photo, a.duration_seconds, a.latitude,
       r.width, r.height, r.size_bytes AS original_bytes,
       f.relative_path, m.mark
{_JOINS}
"""

_DETAIL_ROW = f"""
SELECT a.*, r.width, r.height, r.size_bytes AS original_bytes, f.relative_path, m.mark
{_JOINS}
"""

SORTS: dict[str, str] = {
    "newest": "a.asset_date DESC, a.id DESC",
    "oldest": "a.asset_date ASC, a.id ASC",
    "largest": "r.size_bytes DESC NULLS LAST, a.id DESC",
    "smallest": "r.size_bytes ASC NULLS LAST, a.id DESC",
    "longest": "a.duration_seconds DESC NULLS LAST, a.id DESC",
}

# The filter value for "marked, any way"; not a mark an asset can carry.
ANY_MARK = "any"
MARK_FILTERS = (ANY_MARK, *Mark)

DEFAULT_PAGE_SIZE = 120

# Not a filter but the floor under all of them: an asset whose bytes are in
# neither place has nothing to draw and nothing to delete.
_FLOOR = "(a.in_icloud = 1 OR f.relative_path IS NOT NULL)"


@dataclass(frozen=True)
class Filters:
    """Every way the gallery can narrow the library; a field left None is not applied."""

    album: str | None = None
    item_type: str | None = None
    camera_model: str | None = None
    year: int | None = None
    in_icloud: bool | None = None
    backed_up: bool | None = None
    is_favorite: bool | None = None
    has_location: bool | None = None
    mark: str | None = None
    min_bytes: int | None = None
    min_duration: float | None = None
    max_duration: float | None = None
    sort: str = "newest"


@dataclass(frozen=True)
class Page:
    """One screen of the gallery, plus what it took to build it."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    total: int = 0
    total_bytes: int = 0
    offset: int = 0

    @property
    def next_offset(self) -> int | None:
        following = self.offset + len(self.rows)
        return following if following < self.total else None


def search(
    conn: sqlite3.Connection, filters: Filters, *, limit: int = DEFAULT_PAGE_SIZE, offset: int = 0
) -> Page:
    """One page of assets, newest first unless `filters.sort` says otherwise.

    Raises:
        ValueError: If `filters.sort` names no known ordering.
    """
    if filters.sort not in SORTS:
        raise ValueError(f"unknown sort {filters.sort!r}; expected one of {sorted(SORTS)}")

    where, params = _where(filters)
    tally = conn.execute(
        f"SELECT count(*) AS total, coalesce(sum(r.size_bytes), 0) AS total_bytes {_JOINS} {where}",
        params,
    ).fetchone()
    rows = conn.execute(
        f"{_GRID_ROW} {where} ORDER BY {SORTS[filters.sort]} LIMIT ? OFFSET ?", (*params, limit, offset)
    ).fetchall()
    return Page(
        rows=[dict(row) for row in rows],
        total=int(tally["total"]),
        total_bytes=int(tally["total_bytes"]),
        offset=offset,
    )


def facets(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    """The values worth offering as filters, counted the way the unfiltered grid counts them.

    Albums keep the trash, since naming it is how the grid looks inside.
    """
    tiles = f"FROM assets a {_FILES} WHERE {_FLOOR}"
    grid = f"{tiles} AND a.source_album != :trash"

    def counts(sql: str) -> list[dict[str, Any]]:
        return [
            {"value": row["value"], "count": row["n"]} for row in conn.execute(sql, {"trash": TRASH_ALBUM})
        ]

    return {
        "cameras": counts(
            f"SELECT a.camera_model AS value, count(*) AS n {grid}"
            " AND a.camera_model IS NOT NULL GROUP BY 1 ORDER BY n DESC"
        ),
        "years": counts(
            f"SELECT substr(a.asset_date, 1, 4) AS value, count(*) AS n {grid} GROUP BY 1 ORDER BY 1 DESC"
        ),
        "albums": counts(f"SELECT a.source_album AS value, count(*) AS n {tiles} GROUP BY 1 ORDER BY n DESC"),
        "types": counts(f"SELECT a.item_type AS value, count(*) AS n {grid} GROUP BY 1 ORDER BY n DESC"),
    }


def totals(conn: sqlite3.Connection) -> dict[str, int]:
    """The headline numbers: where the library's bytes are, and what is marked.

    iCloud's bytes are the sizes it reports for an original; the drive's are what
    the file on it weighs.
    """
    row = conn.execute(f"""
        SELECT count(*) AS assets,
               coalesce(sum(a.in_icloud), 0) AS in_icloud,
               coalesce(sum(r.size_bytes), 0) AS bytes,
               coalesce(sum(CASE WHEN a.in_icloud THEN r.size_bytes END), 0) AS in_icloud_bytes,
               count(f.relative_path) AS on_disk,
               coalesce(sum(f.size_bytes), 0) AS on_disk_bytes
        FROM assets a {_RESOURCES} {_FILES}
        """).fetchone()
    marked = conn.execute("""
        SELECT m.mark, count(*) AS n, coalesce(sum(r.size_bytes), 0) AS bytes
        FROM marks m
        LEFT JOIN asset_resources r ON r.asset_id = m.asset_id AND r.kind = 'original'
        WHERE m.executed_at IS NULL
        GROUP BY m.mark
        """).fetchall()
    by_mark = {item["mark"]: item for item in marked}
    return {
        "assets": row["assets"],
        "in_icloud": row["in_icloud"],
        "in_icloud_bytes": row["in_icloud_bytes"],
        "on_disk": row["on_disk"],
        "on_disk_bytes": row["on_disk_bytes"],
        "bytes": row["bytes"],
        "marked": sum(item["n"] for item in marked),
        "marked_bytes": sum(item["bytes"] for item in marked),
        **{f"marked_{mark}": by_mark[mark]["n"] if mark in by_mark else 0 for mark in Mark},
    }


def get_asset(conn: sqlite3.Connection, asset_id: str) -> dict[str, Any] | None:
    """One asset with everything the detail panel shows, or None if unknown."""
    row = conn.execute(f"{_DETAIL_ROW} WHERE a.id = ?", (asset_id,)).fetchone()
    if row is None:
        return None
    asset = dict(row)
    for column in ("exif", "people", "keywords"):
        asset[column] = json.loads(asset[column]) if asset[column] else None
    asset["resources"] = [
        dict(item)
        for item in conn.execute(
            "SELECT kind, size_bytes, content_type, width, height FROM asset_resources"
            " WHERE asset_id = ? ORDER BY size_bytes DESC",
            (asset_id,),
        )
    ]
    return asset


def original_path(conn: sqlite3.Connection, asset_id: str) -> str | None:
    """Where this asset's original sits on the drive, or None if it is not backed up."""
    row = conn.execute(
        "SELECT relative_path FROM files WHERE asset_id = ? AND kind = ?",
        (asset_id, library.ORIGINAL),
    ).fetchone()
    return str(row["relative_path"]) if row else None


def set_mark(conn: sqlite3.Connection, asset_id: str, mark: Mark | None) -> bool:
    """Flag an asset for deletion, or clear its pending flag with None. Re-marking is a fresh decision.

    Returns:
        Whether the asset exists. False means nothing was written.
    """
    if conn.execute("SELECT 1 FROM assets WHERE id = ?", (asset_id,)).fetchone() is None:
        return False

    with conn:
        if mark is None:
            conn.execute("DELETE FROM marks WHERE asset_id = ? AND executed_at IS NULL", (asset_id,))
        else:
            conn.execute(
                "INSERT INTO marks (asset_id, mark, marked_at) VALUES (?, ?, ?)"
                " ON CONFLICT(asset_id) DO UPDATE SET mark = excluded.mark,"
                " marked_at = excluded.marked_at, executed_at = NULL",
                (asset_id, mark, library.stamp(datetime.now(UTC))),
            )
    return True


def pending_marks(conn: sqlite3.Connection, mark: Mark | None = None) -> list[dict[str, Any]]:
    """Every mark still waiting to be carried out, oldest decision first, optionally of one kind."""
    where = "AND m.mark = ?" if mark is not None else ""
    rows = conn.execute(
        f"""
        SELECT m.asset_id, m.mark, m.marked_at, a.filename, a.in_icloud,
               a.icloud_bytes, r.size_bytes AS original_bytes
        FROM marks m
        JOIN assets a ON a.id = m.asset_id
        LEFT JOIN asset_resources r ON r.asset_id = m.asset_id AND r.kind = 'original'
        WHERE m.executed_at IS NULL {where}
        ORDER BY m.marked_at, m.asset_id
        """,
        (mark,) if mark is not None else (),
    )
    return [dict(row) for row in rows]


def record_executed(conn: sqlite3.Connection, asset_id: str) -> None:
    """Stamp a mark as carried out, so it stops counting as a to-do."""
    with conn:
        conn.execute(
            "UPDATE marks SET executed_at = ? WHERE asset_id = ?",
            (library.stamp(datetime.now(UTC)), asset_id),
        )


def _where(filters: Filters) -> tuple[str, list[Any]]:
    """The WHERE the page and its count share, over `_JOINS`, with its parameters."""
    clauses: list[str] = []
    params: list[Any] = []

    def add(sql: str, *values: Any) -> None:
        clauses.append(sql)
        params.extend(values)

    add(_FLOOR)

    if filters.album:
        add("a.source_album = ?", filters.album)
    else:
        add("a.source_album != ?", TRASH_ALBUM)
    if filters.item_type:
        add("a.item_type = ?", filters.item_type)
    if filters.camera_model:
        add("a.camera_model = ?", filters.camera_model)
    if filters.year is not None:
        add("substr(a.asset_date, 1, 4) = ?", str(filters.year))
    if filters.in_icloud is not None:
        add("a.in_icloud = ?", int(filters.in_icloud))
    if filters.is_favorite is not None:
        add("a.is_favorite = ?", int(filters.is_favorite))
    if filters.has_location is not None:
        add("a.latitude IS NOT NULL" if filters.has_location else "a.latitude IS NULL")
    if filters.backed_up is not None:
        add("f.relative_path IS NOT NULL" if filters.backed_up else "f.relative_path IS NULL")
    if filters.mark == ANY_MARK:
        add("m.mark IS NOT NULL")
    elif filters.mark is not None:
        add("m.mark = ?", filters.mark)
    if filters.min_bytes is not None:
        add("r.size_bytes >= ?", filters.min_bytes)
    if filters.min_duration is not None:
        add("a.duration_seconds >= ?", filters.min_duration)
    if filters.max_duration is not None:
        add("a.duration_seconds <= ?", filters.max_duration)

    return "WHERE " + " AND ".join(clauses), params
