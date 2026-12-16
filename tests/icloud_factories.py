"""Builders for the photo backup tests."""

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest

from src.photos import backup
from src.photos import library
from src.photos import prune
from src.photos.drive import sha256
from src.photos.library import BackedUpFile
from src.photos.models import PhotoMetadata

# Fixed so anything deriving an ordering or a capture year is deterministic.
CAPTURED_AT = datetime(2024, 6, 1, 12, 0, tzinfo=UTC)


def make_photo(
    photo_id: str,
    filename: str,
    size: int = 1000,
    *,
    album: str = "Library",
    item_type: str = "image",
    live_size: int | None = None,
    captured_at: datetime = CAPTURED_AT,
) -> PhotoMetadata:
    """One iCloud asset. `live_size` gives it a Live Photo motion clip."""
    return PhotoMetadata(
        id=photo_id,
        filename=filename,
        source_album=album,
        item_type=item_type,
        asset_date=captured_at,
        original_bytes=size,
        live_video_bytes=live_size,
    )


def record_backup(conn: sqlite3.Connection, directory: Path, asset_id: str, *paths: Path) -> None:
    """Record `paths` as the drive's copy of `asset_id`, hashed for real: original first, then any clip."""
    library.record_files(
        conn,
        asset_id,
        [
            BackedUpFile(
                library.ORIGINAL if index == 0 else library.ORIGINAL_VIDEO,
                str(path.relative_to(directory)),
                path.stat().st_size,
                sha256(path),
            )
            for index, path in enumerate(paths)
        ],
    )


def serve_pages(monkeypatch: pytest.MonkeyPatch, *pages: list[PhotoMetadata] | Exception) -> None:
    """Stand in for iCloud's album pages, in order, so the metadata pull runs for real."""

    def iter_photos(_api: object) -> Iterator[PhotoMetadata]:
        for page in pages:
            if isinstance(page, Exception):
                raise page
            yield from page

    monkeypatch.setattr(backup, "iter_photos", iter_photos)


@dataclass(frozen=True)
class PruneAsset:
    id: str
    icloud: "FakeICloud"

    def delete(self) -> None:
        if self.id in self.icloud.refuses:
            raise RuntimeError(f"{self.id}: iCloud said no")
        self.icloud.deleted.append(self.id)


@dataclass
class FakeICloud:
    """Stands in for the deletes a prune asks Apple for: which it refuses, and which it carried out."""

    refuses: set[str] = field(default_factory=set)
    deleted: list[str] = field(default_factory=list)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> "FakeICloud":
        monkeypatch.setattr(prune, "fetch_asset", lambda _api, asset_id: PruneAsset(asset_id, icloud=self))
        return self
