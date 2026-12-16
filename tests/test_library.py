"""The library is the drive's durable record: an asset leaving iCloud keeps its row, and no field slips."""

import json
import sqlite3
from pathlib import Path

import pytest

from src.photos import library
from src.photos.library import BackedUpFile
from tests.icloud_factories import make_photo


def test_an_asset_is_stored_whole_and_survives_leaving_icloud_and_coming_back(
    library_conn: sqlite3.Connection,
) -> None:
    """The drive may be its only copy once iCloud lets go, so the row and its raw record stay."""
    photo = make_photo("id-1", "IMG_1.HEIC", live_size=500).model_copy(
        update={"raw": {"exif": {"Make": "Apple"}}}
    )

    library.replace_assets(library_conn, [photo])
    assert library.replace_assets(library_conn, []) == 0
    gone = library_conn.execute("SELECT * FROM assets").fetchone()
    library.replace_assets(library_conn, [photo])
    back = library_conn.execute("SELECT * FROM assets").fetchone()

    assert (gone["in_icloud"], back["in_icloud"]) == (0, 1)
    assert (back["original_bytes"], back["live_video_bytes"]) == (1000, 500)
    assert back["asset_date"] == "2024-06-01T12:00:00+00:00"
    assert json.loads(back["raw"]) == {"exif": {"Make": "Apple"}}


def test_recording_a_file_twice_updates_the_one_row(library_conn: sqlite3.Connection) -> None:
    """A re-download after damage must not leave two rows claiming one asset."""
    library.replace_assets(library_conn, [make_photo("id-1", "IMG_1.HEIC")])
    for digest in ("first", "second"):
        library.record_files(
            library_conn, "id-1", [BackedUpFile(library.ORIGINAL, "2024/IMG_1~id-1.HEIC", 1000, digest)]
        )

    assert [item.sha256 for item in library.backed_up(library_conn)["id-1"]] == ["second"]


@pytest.mark.parametrize("opener", [library.writing, library.reading], ids=["writing", "reading"])
def test_a_library_from_another_schema_refuses_to_open(tmp_path: Path, opener: object) -> None:
    """Reading or writing rows laid out for another version would misread them or corrupt them."""
    with library.writing(tmp_path):
        pass
    conn = sqlite3.connect(tmp_path / library.LIBRARY_NAME)
    conn.execute(f"PRAGMA user_version={library.SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()

    with pytest.raises(library.SchemaMismatch), opener(tmp_path):
        pass


def test_the_dump_restores_a_library_that_can_be_read_back(tmp_path: Path) -> None:
    """A dump that cannot rebuild the library is not a backup of anything."""
    with library.writing(tmp_path) as conn:
        library.replace_assets(conn, [make_photo("asset-1", "IMG_1.HEIC")])
        library.record_files(
            conn, "asset-1", [BackedUpFile(library.ORIGINAL, "2024/IMG_1.HEIC", 1000, "a-hash")]
        )
        library.write_dump(conn, tmp_path)

    restored = tmp_path / "restored"
    restored.mkdir()
    connection = sqlite3.connect(restored / library.LIBRARY_NAME)
    connection.executescript((tmp_path / library.DUMP_NAME).read_text())
    connection.close()

    with library.reading(restored) as conn:
        assert library.backed_up(conn)["asset-1"][0].sha256 == "a-hash"
