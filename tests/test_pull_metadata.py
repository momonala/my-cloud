"""Refreshing the library's view of iCloud: a pull lands completely or not at all."""

import sqlite3

import pytest

from src.photos import library
from src.photos.icloud_source import PageFetchError
from src.photos.pull_metadata import refresh
from tests.icloud_factories import make_photo
from tests.icloud_factories import serve_pages


def albums_by_id(conn: sqlite3.Connection) -> dict[str, tuple[str, int]]:
    return {
        row["id"]: (row["source_album"], row["in_icloud"]) for row in conn.execute("SELECT * FROM assets")
    }


def test_a_pull_that_loses_a_page_raises_and_leaves_the_library_untouched(
    monkeypatch: pytest.MonkeyPatch, library_conn: sqlite3.Connection
) -> None:
    """Half a library written over a good one would be worse than a stale one."""
    library.replace_assets(library_conn, [make_photo("id-1", "IMG_1.MOV")])
    serve_pages(monkeypatch, [make_photo("id-2", "IMG_2.MOV")], PageFetchError("Library offset 100: reset"))

    with pytest.raises(PageFetchError):
        refresh(library_conn, object())

    assert albums_by_id(library_conn) == {"id-1": ("Library", 1)}


def test_a_pull_reclassifies_moved_assets_and_retires_missing_ones_without_forgetting_them(
    monkeypatch: pytest.MonkeyPatch, library_conn: sqlite3.Connection
) -> None:
    """The drive may hold a retired asset's only copy, so its row stays."""
    library.replace_assets(
        library_conn,
        [make_photo("id-kept", "A.MOV"), make_photo("id-binned", "B.MOV"), make_photo("id-purged", "C.MOV")],
    )
    serve_pages(
        monkeypatch,
        [make_photo("id-kept", "A.MOV")],
        [make_photo("id-binned", "B.MOV", album="Recently Deleted")],
    )

    in_icloud = refresh(library_conn, object())

    assert in_icloud == 2
    assert albums_by_id(library_conn) == {
        "id-kept": ("Library", 1),
        "id-binned": ("Recently Deleted", 1),
        "id-purged": ("Library", 0),
    }


def test_an_asset_listed_in_two_albums_is_stored_once_under_the_hidden_one(
    monkeypatch: pytest.MonkeyPatch, library_conn: sqlite3.Connection
) -> None:
    """Otherwise every storage report double-counts it, and a hidden asset gets backed up."""
    serve_pages(
        monkeypatch, [make_photo("id-1", "IMG_1.MOV")], [make_photo("id-1", "IMG_1.MOV", album="Hidden")]
    )

    assert refresh(library_conn, object()) == 1
    assert albums_by_id(library_conn) == {"id-1": ("Hidden", 1)}
