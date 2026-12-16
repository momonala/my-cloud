"""Pull iCloud Photos metadata into the library on the drive. Never the bytes."""

from __future__ import annotations

import logging
import sqlite3
from collections import Counter
from collections.abc import Sequence
from typing import Any

from tqdm import tqdm

from src.photos import library
from src.photos.icloud_source import NOT_BACKED_UP_ALBUMS
from src.photos.icloud_source import build_page_tasks
from src.photos.icloud_source import fetch_page
from src.photos.models import PhotoMetadata

logger = logging.getLogger(__name__)


def refresh(conn: sqlite3.Connection, api: Any) -> int:
    """Re-pull every source album and retire what it does not find; return how many assets iCloud holds.

    A page that fails its retries raises PageFetchError before anything is written.
    """
    tasks = build_page_tasks(api)
    for album_name, pages in Counter(task.album_name for task in tasks).items():
        logger.info("%s: %d pages", album_name, pages)

    photos: list[PhotoMetadata] = []
    for task in tqdm(tasks, unit="page", desc="Fetching pages", disable=None):
        photos.extend(fetch_page(task))
    return library.replace_assets(conn, _deduplicate(photos))


def _deduplicate(photos: Sequence[PhotoMetadata]) -> list[PhotoMetadata]:
    """One record per asset; an asset listed in two albums keeps its Hidden or Recently Deleted record."""
    ranked = sorted(photos, key=lambda photo: photo.source_album in NOT_BACKED_UP_ALBUMS)
    return list({photo.id: photo for photo in ranked}.values())
