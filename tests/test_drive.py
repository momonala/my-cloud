"""Scanning the drive: what counts as media, and what is the drive's own litter."""

from pathlib import Path

from src.photos import drive
from src.photos.drive import scan


def test_scan_finds_media_under_year_directories_and_skips_clutter(tmp_path: Path) -> None:
    """macOS and this tool both leave files on the drive that are not media."""
    clutter = (
        "._IMG_1.MOV",
        ".DS_Store",
        "IMG_1.aae",
        "IMG_2.MOV.part",
        drive.LIBRARY_NAME,
        drive.LIBRARY_NAME + "-journal",
        drive.DUMP_NAME,
    )
    for name in clutter:
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "2024").mkdir()
    (tmp_path / "2024" / "IMG_1~abcd1234.HEIC").write_bytes(b"12345")

    assert scan(tmp_path) == {tmp_path / "2024" / "IMG_1~abcd1234.HEIC": 5}
