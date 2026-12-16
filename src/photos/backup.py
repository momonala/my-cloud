"""Back up iCloud originals, and Live Photo clips, to the drive under names carrying their asset id."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from tqdm import tqdm

from src.photos import library
from src.photos.drive import scan
from src.photos.drive import sha256
from src.photos.icloud_source import NOT_BACKED_UP_ALBUMS
from src.photos.icloud_source import DownloadError
from src.photos.icloud_source import download_resource
from src.photos.icloud_source import fetch_asset
from src.photos.icloud_source import iter_photos
from src.photos.library import BackedUpFile

MAX_CONSECUTIVE_FAILURES = 10


@dataclass(frozen=True)
class WantedFile:
    """One file a download owes: its kind (pyicloud's resource name) and where it lands."""

    kind: str
    destination: Path
    expected_bytes: int | None


@dataclass(frozen=True)
class Download:
    """An iCloud asset with no intact copy on the drive."""

    asset_id: str
    filename: str
    asset_date: datetime
    files: tuple[WantedFile, ...]


@dataclass(frozen=True)
class Survey:
    """What one look at iCloud and the drive found."""

    downloads: list[Download]
    backed_up: int
    stray: list[Path]
    in_icloud: int

    @property
    def download_bytes(self) -> int:
        return sum(item.expected_bytes or 0 for download in self.downloads for item in download.files)


@dataclass
class Outcome:
    downloaded: int = 0
    failed: int = 0
    aborted: bool = False
    remaining: int = 0


def backup_filename(filename: str, asset_date: datetime, asset_id: str) -> Path:
    """The drive-relative path an asset's original takes, unique by its id fragment."""
    name = Path(filename)
    return Path(str(asset_date.year)) / f"{name.stem}~{asset_id[:8]}{name.suffix}"


def survey(conn: sqlite3.Connection, directory: Path, *, api: Any) -> Survey:
    """Re-pull iCloud's metadata, then work out which assets the drive lacks an intact copy of.

    A page that fails its retries raises PageFetchError before anything is written. An asset
    listed in two albums keeps its Hidden or Recently Deleted record, so it is neither counted
    twice nor backed up. A file that vanished or changed size counts as missing, so a download
    repairs it.
    """
    photos = sorted(iter_photos(api), key=lambda photo: photo.source_album in NOT_BACKED_UP_ALBUMS)
    in_icloud = library.replace_assets(conn, list({photo.id: photo for photo in photos}.values()))
    files = scan(directory)
    held = library.backed_up(conn)

    downloads: list[Download] = []
    intact = 0
    candidates = conn.execute(
        "SELECT id, filename, asset_date, original_bytes, live_video_bytes FROM assets"
        " WHERE in_icloud = 1 AND source_album NOT IN (?, ?)",
        NOT_BACKED_UP_ALBUMS,
    )
    for row in candidates:
        owned = held.get(row["id"])
        if owned and all(files.get(directory / item.relative_path) == item.size_bytes for item in owned):
            intact += 1
        else:
            downloads.append(_download(row, directory))

    claimed = {directory / item.relative_path for owned in held.values() for item in owned}
    return Survey(
        downloads=downloads, backed_up=intact, stray=sorted(set(files) - claimed), in_icloud=in_icloud
    )


def _download(row: sqlite3.Row, directory: Path) -> Download:
    asset_date = datetime.fromisoformat(row["asset_date"])
    original = directory / backup_filename(row["filename"], asset_date, row["id"])
    files = [WantedFile(library.ORIGINAL, original, row["original_bytes"])]
    if row["live_video_bytes"] is not None:
        files.append(
            WantedFile(library.ORIGINAL_VIDEO, original.with_suffix(".MOV"), row["live_video_bytes"])
        )
    return Download(row["id"], row["filename"], asset_date, tuple(files))


def apply(downloads: list[Download], directory: Path, conn: sqlite3.Connection, *, api: Any) -> Outcome:
    """Download each asset by id, recording it as it lands.

    A run of failures reads as a dead session, so it stops there; re-running resumes.
    """
    outcome = Outcome()
    consecutive_failures = 0
    with tqdm(total=len(downloads), unit="asset", desc="Downloading", disable=None) as bar:
        for done, download in enumerate(downloads, start=1):
            try:
                files = _fetch(api, download, directory)
            except Exception as error:  # noqa: BLE001 -- one asset's failure must not abandon the rest
                tqdm.write(f"  ! {download.filename}: {error}")
                outcome.failed += 1
                consecutive_failures += 1
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    outcome.aborted = True
                    outcome.remaining = len(downloads) - done
                    break
            else:
                library.record_files(conn, download.asset_id, files)
                outcome.downloaded += 1
                consecutive_failures = 0
            bar.update(1)
    return outcome


def _fetch(api: Any, download: Download, directory: Path) -> tuple[BackedUpFile, ...]:
    """Land every file of one asset intact, keeping one already on the drive at the right size.

    A file already there at the wrong size raises DownloadError: damage to look at, not to overwrite.
    """
    asset = None
    files: list[BackedUpFile] = []
    for wanted in download.files:
        expected = wanted.expected_bytes
        if expected is None:
            raise DownloadError(f"iCloud reports no size for its {wanted.kind}")
        destination = wanted.destination
        if destination.exists():
            found = destination.stat().st_size
            if found != expected:
                raise DownloadError(
                    f"{destination.name} is on the drive at {found} bytes, expected {expected}"
                )
        else:
            asset = asset or fetch_asset(api, download.asset_id)
            destination.parent.mkdir(parents=True, exist_ok=True)
            written = download_resource(api, asset, destination, version=wanted.kind)
            if written != expected:
                destination.unlink()
                raise DownloadError(f"got {written} bytes of {destination.name}, expected {expected}")
        taken = download.asset_date.timestamp()
        os.utime(destination, (taken, taken))
        relative_path = str(destination.relative_to(directory))
        files.append(BackedUpFile(wanted.kind, relative_path, expected, sha256(destination)))
    return tuple(files)
