"""Pull iCloud Photos metadata into the library on the drive. Never the bytes.

`refresh_full` reads every page; `refresh_incremental` reads the small albums whole and the
front of the Library until pages stop carrying unseen ids.
"""

from __future__ import annotations

import logging
import sqlite3
import sys
from collections import Counter
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tqdm import tqdm

from src.photos import library
from src.photos.icloud_source import LIBRARY_ALBUM
from src.photos.icloud_source import SMALL_ALBUMS
from src.photos.icloud_source import SOURCE_ALBUMS
from src.photos.icloud_source import PageFetchError
from src.photos.icloud_source import PageTask
from src.photos.icloud_source import album_length
from src.photos.icloud_source import build_page_tasks
from src.photos.icloud_source import fetch_page
from src.photos.models import PhotoMetadata

logger = logging.getLogger(__name__)

_SETTLE_PAGES = 2


@dataclass(frozen=True)
class PullResult:
    """How a refresh went. An incomplete one may still have merged what it read."""

    written: int
    failed_pages: int

    @property
    def is_complete(self) -> bool:
        return self.failed_pages == 0


def refresh_full(conn: sqlite3.Connection, api: Any) -> PullResult:
    """Re-pull every source album and retire what it does not find, unless a page failed."""
    tasks = build_page_tasks(api)
    # Read before the crawl, so a change landing mid-crawl shows up as drift next run.
    reported = _album_lengths(api)
    for album_name, pages in Counter(task.album_name for task in tasks).items():
        logger.info("%s: %d pages", album_name, pages)

    with tqdm(total=len(tasks), unit="page", desc="Fetching pages", disable=None) as bar:
        photos, failed = _fetch_all(tasks, bar=bar)
    if failed:
        return PullResult(written=0, failed_pages=failed)

    written = library.replace_assets(conn, _deduplicate(photos))
    library.save_album_counts(conn, reported)
    return PullResult(written=written, failed_pages=0)


def refresh_incremental(conn: sqlite3.Connection, api: Any) -> PullResult:
    """Refresh from the front of the library, merging over what it already holds.

    Falls back to `refresh_full` with nothing to merge into or compare against,
    or when an album moved at iCloud by more than the merge accounts for. That
    fallback runs after the merge has committed, so an incomplete result may
    have written the pages it read.
    """
    known = library.known_ids(conn)
    if not known:
        logger.info("The library is empty; pulling in full.")
        return refresh_full(conn, api)

    baseline = library.load_album_counts(conn)
    if baseline is None:
        logger.info("No record of what iCloud last reported; pulling in full to establish one.")
        return refresh_full(conn, api)

    reported = _album_lengths(api)
    small_tasks = build_page_tasks(api, SMALL_ALBUMS)
    library_tasks = build_page_tasks(api, (LIBRARY_ALBUM,))

    with tqdm(total=len(small_tasks), unit="page", desc="Reading changes", disable=None) as bar:
        fresh_small, small_failed = _fetch_all(small_tasks, bar=bar)
        fresh_library, library_failed = _walk_until_settled(library_tasks, known, bar=bar)

    failed = small_failed + library_failed
    if failed:
        return PullResult(written=0, failed_pages=failed)

    before = library.live_album_counts(conn)
    written = library.merge_assets(
        conn, _deduplicate([*fresh_library, *fresh_small]), exhaustive_albums=SMALL_ALBUMS
    )
    drift = _unexplained_drift(baseline, reported, before, library.live_album_counts(conn))
    if drift is not None:
        logger.info("%s Pulling in full.", drift)
        return refresh_full(conn, api)

    library.save_album_counts(conn, reported)
    return PullResult(written=written, failed_pages=0)


def _deduplicate(photos: Sequence[PhotoMetadata]) -> list[PhotoMetadata]:
    """One record per asset; an asset listed in two albums keeps its small-album record."""
    ranked = sorted(photos, key=lambda photo: photo.source_album in SMALL_ALBUMS)
    return list({photo.id: photo for photo in ranked}.values())


def _album_lengths(api: Any) -> dict[str, int]:
    return {name: album_length(api, name) for name in SOURCE_ALBUMS}


def _unexplained_drift(
    baseline: Mapping[str, int],
    reported: Mapping[str, int],
    before: Mapping[str, int],
    after: Mapping[str, int],
) -> str | None:
    """Say which album moved at iCloud by more than the merge accounts for.

    Deltas, never absolutes: an album's reported length includes rows its pages
    never return, by an offset that is stable between runs.

    Returns a sentence naming the album and both figures, or None.
    """
    for name, count in reported.items():
        if name not in baseline:
            return f"No record of what iCloud last reported for {name}."
        at_icloud = count - baseline[name]
        in_merge = after.get(name, 0) - before.get(name, 0)
        if at_icloud != in_merge:
            return (
                f"{name} moved by {at_icloud:+,} at iCloud but by {in_merge:+,} in the merge; "
                "something changed deeper than the walk reached."
            )
    return None


def _fetch_or_none(task: PageTask) -> list[PhotoMetadata] | None:
    """One page, or None if it could not be read after its retries."""
    try:
        return fetch_page(task)
    except PageFetchError as error:
        tqdm.write(f"  ! {error}", file=sys.stderr)
        return None


def _fetch_all(tasks: Sequence[PageTask], *, bar: tqdm) -> tuple[list[PhotoMetadata], int]:
    """Fetch every task, returning its records and how many pages failed."""
    photos: list[PhotoMetadata] = []
    failed = 0
    for task in tasks:
        page = _fetch_or_none(task)
        if page is None:
            failed += 1
        else:
            photos.extend(page)
        bar.update(1)
        bar.set_postfix(records=len(photos), failed=failed)
    return photos, failed


def _walk_until_settled(
    tasks: Sequence[PageTask], known: set[str], *, bar: tqdm
) -> tuple[list[PhotoMetadata], int]:
    """Read `tasks` from the front until pages stop carrying unseen ids, keeping whole pages.

    Returns the records read and how many pages failed; the walk stops at the first failure.
    """
    photos: list[PhotoMetadata] = []
    settled = 0
    for task in tasks:
        bar.total += 1
        bar.refresh()
        page = _fetch_or_none(task)
        bar.update(1)
        if page is None:
            return photos, 1
        settled = 0 if any(photo.id not in known for photo in page) else settled + 1
        photos.extend(page)
        if settled >= _SETTLE_PAGES:
            break
    return photos, 0
