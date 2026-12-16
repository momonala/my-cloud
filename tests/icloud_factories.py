"""Builders for the photo backup tests."""

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest

from src.photos import library
from src.photos import prune
from src.photos import pull_metadata
from src.photos.drive import sha256
from src.photos.icloud_source import AssetNotFound
from src.photos.icloud_source import PageTask
from src.photos.library import BackedUpFile
from src.photos.models import PhotoMetadata
from src.photos.models import StoredResource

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
    resources = {"original": StoredResource(size_bytes=size, content_type="public.heic")}
    if live_size is not None:
        resources["original_video"] = StoredResource(
            size_bytes=live_size, content_type="com.apple.quicktime-movie"
        )
    return PhotoMetadata(
        id=photo_id,
        master_id=f"master-{photo_id}",
        filename=filename,
        source_album=album,
        item_type=item_type,
        is_live_photo=live_size is not None,
        resources=resources,
        total_storage_bytes=size + (live_size or 0),
        asset_date=captured_at,
        added_date=captured_at,
        is_favorite=False,
        is_hidden=False,
    )


def pull(
    conn: sqlite3.Connection, present: Sequence[PhotoMetadata], *, gone: Sequence[PhotoMetadata] = ()
) -> None:
    """Leave the library as two pulls would: `gone` seen once, then no longer in iCloud."""
    library.replace_assets(conn, [*present, *gone])
    library.replace_assets(conn, list(present))


def record_backup(conn: sqlite3.Connection, directory: Path, asset_id: str, *paths: Path) -> None:
    """Record `paths` as the drive's copy of `asset_id`, hashed for real: original first, then any clip."""
    library.record_files(
        conn,
        asset_id,
        [
            BackedUpFile(
                library.ORIGINAL if index == 0 else library.LIVE_VIDEO,
                str(path.relative_to(directory)),
                path.stat().st_size,
                sha256(path),
            )
            for index, path in enumerate(paths)
        ],
    )


def serve_pages(monkeypatch: pytest.MonkeyPatch, *pages: list[PhotoMetadata] | Exception) -> None:
    """Stand in for iCloud's album pages, one task per page, so the metadata pull runs for real."""
    tasks = [PageTask(album=None, album_name="Library", offset=index) for index in range(len(pages))]
    monkeypatch.setattr(pull_metadata, "build_page_tasks", lambda _api: tasks)

    def fetch_page(task: PageTask) -> list[PhotoMetadata]:
        page = pages[task.offset]
        if isinstance(page, Exception):
            raise page
        return page

    monkeypatch.setattr(pull_metadata, "fetch_page", fetch_page)


@dataclass(frozen=True)
class PruneAsset:
    id: str
    trashed: bool
    icloud: "FakeICloud"

    def delete(self) -> None:
        if self.id in self.icloud.refuses:
            raise RuntimeError(f"{self.id}: iCloud said no")
        self.icloud.deleted.append(self.id)


@dataclass
class FakeICloud:
    """Stands in for the calls a prune makes against Apple: which ids it holds, and which it will delete."""

    refuses: set[str] = field(default_factory=set)
    trashed: set[str] = field(default_factory=set)
    missing: set[str] = field(default_factory=set)
    deleted: list[str] = field(default_factory=list)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> "FakeICloud":
        monkeypatch.setattr(prune, "fetch_asset", self.fetch)
        monkeypatch.setattr(prune, "is_in_trash", lambda asset: asset.trashed)
        return self

    def fetch(self, api: object, asset_id: str) -> PruneAsset:
        if asset_id in self.missing:
            raise AssetNotFound(asset_id)
        return PruneAsset(asset_id, trashed=asset_id in self.trashed, icloud=self)
