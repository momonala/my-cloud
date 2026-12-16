"""Reads that back the gallery: filtering, paging, facets, and marking.

The filters are the point of the database, and marking is the only thing in the
library a person authors.
"""

import sqlite3
from datetime import UTC
from datetime import datetime

import pytest

from src.photos import library
from src.photos import queries
from src.photos.library import BackedUpFile
from src.photos.library import Mark
from src.photos.queries import Filters
from tests.icloud_factories import make_photo
from tests.icloud_factories import pull


def stock(conn: sqlite3.Connection) -> None:
    """A small library spanning the filtered dimensions; distinct dates and sizes keep orders unambiguous."""
    library.replace_assets(
        conn,
        [
            make_photo(
                "still-2024", "IMG_1.HEIC", size=6_000_000, captured_at=datetime(2024, 6, 1, tzinfo=UTC)
            ),
            make_photo(
                "clip",
                "IMG_3.MOV",
                size=2_000,
                item_type="movie",
                captured_at=datetime(2024, 3, 1, tzinfo=UTC),
            ),
            make_photo(
                "hidden",
                "IMG_4.HEIC",
                size=9_000,
                album="Hidden",
                captured_at=datetime(2024, 1, 1, tzinfo=UTC),
            ),
            make_photo("binned", "IMG_5.HEIC", size=7_000, album="Recently Deleted"),
            make_photo("still-2023", "IMG_2.HEIC", size=1_000, captured_at=datetime(2023, 5, 1, tzinfo=UTC)),
        ],
    )
    conn.execute("UPDATE assets SET duration_seconds = 42 WHERE id = 'clip'")
    conn.commit()


def ids(conn: sqlite3.Connection, filters: Filters) -> list[str]:
    return [row["id"] for row in queries.search(conn, filters).rows]


def back_up(conn: sqlite3.Connection, asset_id: str, size: int = 1_000) -> None:
    library.record_files(
        conn, asset_id, [BackedUpFile(library.ORIGINAL, f"2024/{asset_id}.HEIC", size, "hash")]
    )


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        (Filters(), ["still-2024", "clip", "hidden", "still-2023"]),
        (Filters(item_type="movie"), ["clip"]),
        (Filters(album="Hidden"), ["hidden"]),
        (Filters(album="Recently Deleted"), ["binned"]),
        (Filters(year=2023), ["still-2023"]),
        (Filters(min_bytes=5_000_000), ["still-2024"]),
        (Filters(min_duration=10), ["clip"]),
        (Filters(sort="largest"), ["still-2024", "hidden", "clip", "still-2023"]),
        (Filters(sort="oldest"), ["still-2023", "hidden", "clip", "still-2024"]),
    ],
    ids=[
        "unfiltered-skips-trash",
        "type",
        "album",
        "trash-only-when-asked",
        "year",
        "min-bytes",
        "min-duration",
        "largest",
        "oldest",
    ],
)
def test_each_filter_narrows_to_what_it_names(
    library_conn: sqlite3.Connection, filters: Filters, expected: list[str]
) -> None:
    stock(library_conn)

    assert ids(library_conn, filters) == expected


@pytest.mark.parametrize(
    ("mark", "expected"),
    [(queries.ANY_MARK, ["still-2024", "clip"]), (Mark.ICLOUD, ["clip"])],
    ids=["any", "one"],
)
def test_the_mark_filter_finds_marked_assets(
    library_conn: sqlite3.Connection, mark: str, expected: list[str]
) -> None:
    stock(library_conn)
    queries.set_mark(library_conn, "clip", Mark.ICLOUD)
    queries.set_mark(library_conn, "still-2024", Mark.EVERYWHERE)

    assert ids(library_conn, Filters(mark=mark)) == expected


def test_an_asset_left_in_neither_place_is_not_a_tile(library_conn: sqlite3.Connection) -> None:
    """A freed asset shows while the drive holds it; once neither holds it, only `get_asset` knows it."""
    pull(
        library_conn,
        [make_photo("live", "IMG_1.HEIC")],
        gone=[make_photo("freed", "IMG_2.HEIC"), make_photo("pruned", "IMG_3.HEIC")],
    )
    back_up(library_conn, "freed")

    rows = {
        row["id"]: (row["in_icloud"], row["relative_path"])
        for row in queries.search(library_conn, Filters()).rows
    }

    assert rows == {"live": (1, None), "freed": (0, "2024/freed.HEIC")}
    assert queries.get_asset(library_conn, "pruned")["filename"] == "IMG_3.HEIC"


def test_a_page_says_where_the_next_one_starts_and_when_there_is_none(
    library_conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    stock(library_conn)
    monkeypatch.setattr(queries, "PAGE_SIZE", 3)

    first = queries.search(library_conn, Filters())
    last = queries.search(library_conn, Filters(), offset=3)

    assert (first.total, first.next_offset) == (4, 3)
    assert (len(last.rows), last.next_offset) == (1, None)


def test_a_page_tallies_the_bytes_behind_every_match_not_just_its_rows(
    library_conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tally spans past the page, and a size filter must not double-count the resources join."""
    stock(library_conn)
    monkeypatch.setattr(queries, "PAGE_SIZE", 1)

    whole = queries.search(library_conn, Filters())
    movies = queries.search(library_conn, Filters(item_type="movie"))
    large = queries.search(library_conn, Filters(min_bytes=5_000))

    assert (whole.total, whole.total_bytes) == (4, 6_012_000)
    assert (movies.total, movies.total_bytes) == (1, 2_000)
    assert (large.total, large.total_bytes) == (2, 6_009_000)


def test_the_detail_view_carries_everything_including_the_raw_plists(
    library_conn: sqlite3.Connection,
) -> None:
    exif = {"{TIFF}": {"Model": "iPhone 13"}}
    library.replace_assets(library_conn, [make_photo("id-1", "IMG_1.HEIC").model_copy(update={"exif": exif})])

    asset = queries.get_asset(library_conn, "id-1")

    assert asset["camera_model"] == "iPhone 13"
    assert asset["exif"] == exif, "decoded, not left as a JSON string"
    assert {"relative_path", "mark", "in_icloud", "original_bytes"} <= set(asset)
    assert queries.get_asset(library_conn, "never-existed") is None


def test_facets_offer_only_values_the_library_actually_holds(library_conn: sqlite3.Connection) -> None:
    stock(library_conn)

    found = queries.facets(library_conn)

    assert {item["value"] for item in found["albums"]} == {"Library", "Hidden", "Recently Deleted"}
    assert {item["value"] for item in found["types"]} == {"image", "movie"}
    assert found["years"][0] == {"value": "2024", "count": 3}


def test_marking_replaces_clears_and_reopens(library_conn: sqlite3.Connection) -> None:
    """Re-marking is a fresh decision: it replaces the old one, even one already carried out."""
    stock(library_conn)

    assert queries.set_mark(library_conn, "clip", Mark.ICLOUD) is True
    queries.record_executed(library_conn, "clip", Mark.ICLOUD)
    assert queries.pending_marks(library_conn) == []

    queries.set_mark(library_conn, "clip", Mark.EVERYWHERE)
    assert [row["mark"] for row in queries.pending_marks(library_conn)] == [Mark.EVERYWHERE]

    queries.set_mark(library_conn, "clip", None)
    assert queries.pending_marks(library_conn) == []


def test_a_mark_changed_since_the_plan_is_not_stamped_as_done(library_conn: sqlite3.Connection) -> None:
    """A prune works from a snapshot; stamping by id alone would close the newer decision unexecuted."""
    stock(library_conn)
    queries.set_mark(library_conn, "clip", Mark.ICLOUD)
    queries.set_mark(library_conn, "clip", Mark.EVERYWHERE)

    queries.record_executed(library_conn, "clip", Mark.ICLOUD)

    assert [row["mark"] for row in queries.pending_marks(library_conn)] == [Mark.EVERYWHERE]


def test_marking_an_asset_the_library_does_not_know_writes_nothing(library_conn: sqlite3.Connection) -> None:
    assert queries.set_mark(library_conn, "never-existed", Mark.ICLOUD) is False
    assert library_conn.execute("SELECT count(*) FROM marks").fetchone()[0] == 0


def test_totals_count_icloud_the_drive_and_the_marks_apart(library_conn: sqlite3.Connection) -> None:
    """The drive's bytes are the file's own, not iCloud's reported size, so the figures are not one split."""
    pull(
        library_conn,
        [
            make_photo("both", "IMG_1.HEIC", size=6_000_000),
            make_photo("icloud-only", "IMG_3.HEIC", size=3_000),
        ],
        gone=[make_photo("drive-only", "IMG_2.HEIC", size=2_000)],
    )
    back_up(library_conn, "both", size=500)
    back_up(library_conn, "drive-only", size=500)
    queries.set_mark(library_conn, "both", Mark.ICLOUD)

    found = queries.totals(library_conn)

    assert found["assets"] == 3
    assert (found["in_icloud"], found["in_icloud_bytes"]) == (2, 6_003_000)
    assert (found["on_disk"], found["on_disk_bytes"]) == (2, 1_000)
    assert (found["marked"], found["marked_bytes"]) == (1, 6_000_000)
