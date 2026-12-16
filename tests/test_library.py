"""The library is the drive's durable record: an asset leaving iCloud keeps its row, and no field slips."""

import json
import sqlite3
from pathlib import Path

import pytest

from src.photos import library
from src.photos.library import BackedUpFile
from src.photos.models import GpsFix
from src.photos.models import PhotoMetadata
from src.photos.models import StoredResource
from tests.icloud_factories import CAPTURED_AT
from tests.icloud_factories import make_photo


def fully_populated() -> PhotoMetadata:
    """An asset with every optional field set, including the awkward shapes."""
    return PhotoMetadata(
        id="asset-1",
        master_id="master-1",
        filename="IMG_1.HEIC",
        source_album="Library",
        item_type="image",
        is_live_photo=True,
        asset_subtype_v2=3,
        hdr_type=0,
        burst_flags=1,
        data_class_type=1,
        resources={
            "original": StoredResource(
                size_bytes=1000, content_type="public.heic", width=4032, height=3024, checksum="AQ=="
            ),
            "original_video": StoredResource(size_bytes=500, content_type="com.apple.quicktime-movie"),
        },
        total_storage_bytes=1500,
        asset_date=CAPTURED_AT,
        added_date=CAPTURED_AT,
        original_creation_date=CAPTURED_AT,
        import_date=CAPTURED_AT,
        master_modified=CAPTURED_AT,
        asset_modified=CAPTURED_AT,
        time_zone_name="Europe/Berlin",
        time_zone_offset_seconds=7200,
        duration_seconds=2.5,
        video_frame_rate=30.0,
        orientation=1,
        original_orientation=1,
        is_favorite=True,
        is_hidden=False,
        rating=-1,
        title="A title",
        description="A description",
        keywords=["holiday", "berlin"],
        people=[{"name": "someone"}],
        view_count=3,
        play_count=1,
        share_count=0,
        imported_by_bundle_id="com.apple.springboard",
        imported_by_display_name="SpringBoard",
        location=GpsFix(latitude=52.55, longitude=13.39, altitude=53.1, speed=0.0, timestamp=CAPTURED_AT),
        exif={"{TIFF}": {"Make": "Apple", "Model": "iPhone 13"}, "{Exif}": {"FNumber": 1.6}},
    )


def test_every_field_lands_in_its_column(library_conn: sqlite3.Connection) -> None:
    """A field lost here is lost for good once iCloud no longer holds the asset."""
    library.replace_assets(library_conn, [fully_populated()])

    row = library_conn.execute("SELECT * FROM assets").fetchone()
    assert (row["icloud_bytes"], row["time_zone_name"], row["duration_seconds"]) == (
        1500,
        "Europe/Berlin",
        2.5,
    )
    assert (row["latitude"], row["longitude"], row["altitude"], row["gps_speed"]) == (52.55, 13.39, 53.1, 0.0)
    assert row["gps_timestamp"] == "2024-06-01T12:00:00+00:00"
    assert json.loads(row["keywords"]) == ["holiday", "berlin"]
    assert json.loads(row["people"]) == [{"name": "someone"}]
    assert (row["camera_model"], row["f_number"]) == ("iPhone 13", 1.6)
    resources = {
        r["kind"]: (r["size_bytes"], r["width"], r["checksum"])
        for r in library_conn.execute("SELECT * FROM asset_resources")
    }
    assert resources == {"original": (1000, 4032, "AQ=="), "original_video": (500, None, None)}


def test_an_asset_that_leaves_icloud_keeps_its_row(library_conn: sqlite3.Connection) -> None:
    """The drive is the only copy at that point, so forgetting it loses everything."""
    kept, freed = make_photo("id-1", "IMG_1.HEIC"), make_photo("id-2", "IMG_2.HEIC")

    library.replace_assets(library_conn, [kept, freed])
    live = library.replace_assets(library_conn, [kept])

    assert live == 1
    rows = library_conn.execute("SELECT id, in_icloud FROM assets ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [("id-1", 1), ("id-2", 0)]


def test_the_departure_time_is_when_it_went_not_when_it_was_last_missed(
    library_conn: sqlite3.Connection,
) -> None:
    library.replace_assets(library_conn, [make_photo("id-1", "IMG_1.HEIC")])
    library.replace_assets(library_conn, [])
    first = library_conn.execute("SELECT icloud_gone_at FROM assets").fetchone()[0]
    library.replace_assets(library_conn, [])

    assert library_conn.execute("SELECT icloud_gone_at FROM assets").fetchone()[0] == first


def test_an_asset_recovered_from_recently_deleted_comes_back(library_conn: sqlite3.Connection) -> None:
    """Restoring in the Photos app must undo the departure, not leave a tombstone."""
    photo = make_photo("id-1", "IMG_1.HEIC")

    library.replace_assets(library_conn, [photo])
    first_seen = library_conn.execute("SELECT first_seen_at FROM assets").fetchone()[0]
    library.replace_assets(library_conn, [])
    library.replace_assets(library_conn, [photo])

    row = library_conn.execute("SELECT in_icloud, icloud_gone_at, first_seen_at FROM assets").fetchone()
    assert (row["in_icloud"], row["icloud_gone_at"], row["first_seen_at"]) == (1, None, first_seen)


def test_re_pulling_an_asset_replaces_its_resources_rather_than_adding_to_them(
    library_conn: sqlite3.Connection,
) -> None:
    library.replace_assets(library_conn, [make_photo("id-1", "IMG_1.HEIC", live_size=500)])
    library.replace_assets(library_conn, [make_photo("id-1", "IMG_1.HEIC")])

    kinds = [row["kind"] for row in library_conn.execute("SELECT kind FROM asset_resources")]
    assert kinds == ["original"]


def test_recording_a_file_twice_updates_the_one_row(library_conn: sqlite3.Connection) -> None:
    """A re-download after damage must not leave two rows claiming one asset."""
    library.replace_assets(library_conn, [make_photo("id-1", "IMG_1.HEIC")])
    for digest in ("first", "second"):
        library.record_files(
            library_conn, "id-1", [BackedUpFile(library.ORIGINAL, "2024/IMG_1~id-1.HEIC", 1000, digest)]
        )

    [asset] = library.backed_up(library_conn).values()
    assert [item.sha256 for item in asset.files] == ["second"]


@pytest.mark.parametrize("opener", [library.library, library.reading], ids=["writing", "reading"])
def test_a_library_from_another_schema_refuses_to_open(tmp_path: Path, opener: object) -> None:
    """Reading or writing rows laid out for another version would misread them or corrupt them."""
    with library.library(tmp_path):
        pass
    conn = sqlite3.connect(tmp_path / library.LIBRARY_NAME)
    conn.execute(f"PRAGMA user_version={library.SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()

    with pytest.raises(library.SchemaMismatch), opener(tmp_path):
        pass


def test_the_dump_restores_a_library_that_can_be_read_back(tmp_path: Path) -> None:
    """A dump that cannot rebuild the library is not a backup of anything."""
    with library.library(tmp_path) as conn:
        library.replace_assets(conn, [fully_populated()])
        library.record_files(
            conn, "asset-1", [BackedUpFile(library.ORIGINAL, "2024/IMG_1.HEIC", 1000, "a-hash")]
        )
        library.write_dump(conn, tmp_path)

    restored = tmp_path / "restored"
    restored.mkdir()
    sql = (tmp_path / library.DUMP_NAME).read_text()
    connection = sqlite3.connect(restored / library.LIBRARY_NAME)
    connection.executescript(sql)
    connection.close()

    with library.reading(restored) as conn:
        assert (
            conn.execute("SELECT camera_model FROM assets WHERE id = 'asset-1'").fetchone()[0] == "iPhone 13"
        )
        assert library.backed_up(conn)["asset-1"].files[0].sha256 == "a-hash"
