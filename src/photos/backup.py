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
from src.photos.library import BackedUpFile
from src.photos.pull_metadata import refresh

MAX_CONSECUTIVE_FAILURES = 10

_CANDIDATES = """
SELECT a.id, a.filename, a.asset_date, o.size_bytes AS original_bytes,
       v.asset_id IS NOT NULL AS has_live_video, v.size_bytes AS live_video_bytes
FROM assets a
LEFT JOIN asset_resources o ON o.asset_id = a.id AND o.kind = 'original'
LEFT JOIN asset_resources v ON v.asset_id = a.id AND v.kind = 'original_video'
WHERE a.in_icloud = 1 AND a.source_album NOT IN (?, ?)
"""


@dataclass(frozen=True)
class WantedFile:
    """One file a download owes: the library's kind, pyicloud's resource name, where it lands."""

    kind: str
    version: str
    destination: Path
    expected_bytes: int | None


@dataclass(frozen=True)
class Download:
    """An iCloud asset with no intact copy on the drive."""

    asset_id: str
    filename: str
    asset_date: datetime
    files: tuple[WantedFile, ...]

    @property
    def expected_bytes(self) -> int:
        """What iCloud reports for the files it gave a size for."""
        return sum(item.expected_bytes for item in self.files if item.expected_bytes is not None)


@dataclass(frozen=True)
class Survey:
    """What one look at iCloud and the drive found."""

    downloads: list[Download]
    backed_up: int
    stray: list[Path]
    in_icloud: int
    files_on_drive: int

    @property
    def download_bytes(self) -> int:
        return sum(download.expected_bytes for download in self.downloads)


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
    """Refresh the metadata, then work out which assets the drive lacks an intact copy of.

    An asset whose file vanished or changed size counts as missing, so a download repairs it.
    """
    in_icloud = refresh(conn, api)
    files = scan(directory)
    held = library.backed_up(conn)

    downloads: list[Download] = []
    intact = 0
    for row in conn.execute(_CANDIDATES, NOT_BACKED_UP_ALBUMS):
        asset = held.get(row["id"])
        if asset and all(
            files.get(directory / item.relative_path) == item.size_bytes for item in asset.files
        ):
            intact += 1
        else:
            downloads.append(_download(row, directory))

    claimed = {path for asset in held.values() for path in asset.paths(directory)}
    return Survey(
        downloads=downloads,
        backed_up=intact,
        stray=sorted(set(files) - claimed),
        in_icloud=in_icloud,
        files_on_drive=len(files),
    )


def _download(row: sqlite3.Row, directory: Path) -> Download:
    asset_date = datetime.fromisoformat(row["asset_date"])
    original = directory / backup_filename(row["filename"], asset_date, row["id"])
    files = [WantedFile(library.ORIGINAL, "original", original, row["original_bytes"])]
    if row["has_live_video"]:
        files.append(
            WantedFile(
                library.LIVE_VIDEO, "original_video", original.with_suffix(".MOV"), row["live_video_bytes"]
            )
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
            raise DownloadError(f"iCloud reports no size for its {wanted.version}")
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
            written = download_resource(api, asset, destination, version=wanted.version)
            if written != expected:
                destination.unlink()
                raise DownloadError(f"got {written} bytes of {destination.name}, expected {expected}")
        taken = download.asset_date.timestamp()
        os.utime(destination, (taken, taken))
        relative_path = str(destination.relative_to(directory))
        files.append(BackedUpFile(wanted.kind, relative_path, expected, sha256(destination)))
    return tuple(files)
