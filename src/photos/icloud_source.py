"""The only module that knows how pyicloud and Apple's CloudKit payloads work.

It leans on pyicloud internals (offset paging, raw CKRecord fields, the undecoded
`mediaMetaDataEnc` EXIF blob) that a patch release can move; the rest of the
package sees `PhotoMetadata` only.
"""

from __future__ import annotations

import base64
import logging
import plistlib
import threading
import time
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from pyicloud import PyiCloudService
from pyicloud.exceptions import PyiCloudFailedLoginException
from pyicloud.services.photos_cloudkit.constants import DirectionEnum
from pyicloud.services.photos_cloudkit.constants import SmartAlbumEnum
from pyicloud.services.photos_cloudkit.mappers import decode_encrypted_text
from pyicloud.services.photos_cloudkit.mappers import record_field_value
from pyicloud.services.photos_cloudkit.materialize import build_xmp_metadata
from pyicloud.services.photos_cloudkit.models import CKZoneIDReq
from pyicloud.services.photos_cloudkit.service import PhotoAsset

from src.core.env import require_credentials
from src.core.errors import InteractiveAuthRequiredError
from src.core.errors import LoginFailedError
from src.core.icloud_session import harden
from src.core.paths import SESSION_DIR
from src.photos.models import GpsFix
from src.photos.models import PhotoMetadata
from src.photos.models import StoredResource

logger = logging.getLogger(__name__)

LIBRARY_ALBUM = SmartAlbumEnum.ALL_PHOTOS.value
HIDDEN_ALBUM = SmartAlbumEnum.HIDDEN.value
TRASH_ALBUM = SmartAlbumEnum.RECENTLY_DELETED.value

# Apple bills for Hidden and Recently Deleted too, and the Library listing omits both.
SOURCE_ALBUMS = (LIBRARY_ALBUM, HIDDEN_ALBUM, TRASH_ALBUM)
SMALL_ALBUMS = (HIDDEN_ALBUM, TRASH_ALBUM)

# Every request through pyicloud's session rewrites the cookie jar and the
# session JSON with a truncating open(), so two concurrent requests can
# interleave those writes and leave the session file half-written. Only the
# response bodies stream in parallel.
_SESSION_LOCK = threading.Lock()

_MAX_RETRIES = 3
_RETRY_BACKOFF_SECONDS = 2.0
_DOWNLOAD_CHUNK_BYTES = 1 << 20
_DOWNLOAD_TIMEOUT_SECONDS = (10.0, 60.0)


class PageFetchError(Exception):
    """A page of photo metadata could not be fetched, retries exhausted."""


class DownloadError(Exception):
    """An asset's original file could not be fetched."""


class AssetNotFound(Exception):
    """iCloud has no record under that asset id."""


class DeleteFailed(Exception):
    """iCloud refused to delete an asset."""


class AlbumMissing(LookupError):
    """iCloud no longer lists an album a pull depends on."""


@dataclass(frozen=True)
class PageTask:
    """One page of one album -- the unit of work a pull is split into."""

    album: Any
    album_name: str
    offset: int
    page_size: int


def authenticate() -> PyiCloudService:
    """Open an iCloud session on the trusted cookie jar `mycloud devices` maintains. Never prompts.

    Raises:
        MissingCredentialsError, LoginFailedError.
        InteractiveAuthRequiredError: If Apple wants a 2FA code.
    """
    username, password = require_credentials()
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    harden()
    try:
        api = PyiCloudService(username, password, cookie_directory=str(SESSION_DIR), accept_terms=True)
    except PyiCloudFailedLoginException as error:
        raise LoginFailedError(f"Login failed: {error}") from error
    if api.requires_2fa:
        raise InteractiveAuthRequiredError(
            "Apple wants a 2FA code. Run `uv run mycloud devices` in a terminal to sign in, then retry."
        )
    return api


def _album(api: PyiCloudService, album_name: str) -> Any:
    """Raises AlbumMissing rather than letting a pull read an absent album as an empty one."""
    album = api.photos.albums.get(album_name)
    if album is None:
        raise AlbumMissing(f"iCloud no longer lists the album {album_name!r}")
    return album


def build_page_tasks(api: PyiCloudService, albums: Iterable[str] = SOURCE_ALBUMS) -> list[PageTask]:
    """Split the given albums into fetchable pages, newest page first.

    Offsets ascend and rank 0 is an album's newest asset, so the task list runs
    newest to oldest -- which is what lets a caller walk only the front of it.
    See `find_assets` for why the direction works out that way.
    """
    tasks: list[PageTask] = []
    for album_name in albums:
        album = _album(api, album_name)
        tasks.extend(
            PageTask(album=album, album_name=album_name, offset=offset, page_size=album.page_size)
            for offset in range(0, len(album), album.page_size)
        )
    return tasks


def album_length(api: PyiCloudService, album_name: str) -> int:
    """How many assets iCloud reports in an album, from a count query rather than a crawl."""
    return len(_album(api, album_name))


def fetch_page(task: PageTask) -> list[PhotoMetadata]:
    """Fetch and flatten one page of photo metadata.

    Raises:
        PageFetchError: If the query still fails after `_MAX_RETRIES` attempts.
    """
    try:
        page = _read_page(task.album, task.offset, task.page_size)
    except Exception as error:
        raise PageFetchError(f"{task.album_name} offset {task.offset}: {error}") from error
    return [_to_metadata(photo, task.album_name) for photo in page]


def find_assets(
    api: PyiCloudService,
    wanted_ids: AbstractSet[str],
    albums: Iterable[str],
    *,
    on_page: Callable[[str, int], None],
    resume_from: Mapping[str, int],
) -> Iterator[Any]:
    """Yield the live pyicloud assets for `wanted_ids`, stopping once all are found.

    Rank 0 is the album's *newest* asset and ASCENDING reads forward from
    there, so this walks newest to oldest. Do not "fix" it to DESCENDING,
    which reads backwards from a rank and would reach recent assets last.
    `album._get_photo(id)` crawls the whole album on a miss, so it is no shortcut.

    Args:
        on_page: Given the album name and the offset just past each page read.
        resume_from: Per album, the offset to start at.
    """
    remaining = set(wanted_ids)
    albums_by_name = api.photos.albums
    for album_name in albums:
        album = albums_by_name.get(album_name)
        if album is None:
            continue
        start = resume_from.get(album_name, 0)
        for offset in range(start, len(album), album.page_size):
            page = _read_page(album, offset, album.page_size)
            for asset in page:
                if asset.id not in remaining:
                    continue
                remaining.discard(asset.id)
                yield asset
                if not remaining:
                    return
            on_page(album_name, offset + album.page_size)


def _retrying[T](request: Callable[[], T]) -> T:
    """Run one request with the session to itself, retrying any failure.

    Apple resets long-lived connections mid-crawl, and pyicloud surfaces that as
    whatever the transport raised, so no narrower exception is worth catching.
    """
    for attempt in range(1, _MAX_RETRIES + 1):
        try:
            with _SESSION_LOCK:
                return request()
        except Exception:  # noqa: BLE001
            if attempt == _MAX_RETRIES:
                raise
            time.sleep(_RETRY_BACKOFF_SECONDS * attempt)
    raise AssertionError("unreachable")


def _read_page(album: Any, offset: int, page_size: int) -> list[Any]:
    return _retrying(lambda: list(album._get_photos_at(offset, DirectionEnum.ASCENDING, page_size)))


def fetch_asset(api: PyiCloudService, asset_id: str) -> Any:
    """The live pyicloud asset behind one id, by record name: one request whatever its age.

    Raises:
        AssetNotFound: If CloudKit returns no `CPLAsset` under that id.
        AlbumMissing: If the Library album, whose zone every asset shares, is gone.
    """
    photos = api.photos
    album = _album(api, LIBRARY_ALBUM)
    zone = CKZoneIDReq(**album._library.zone_id)
    asset_record = _lookup_one(photos, asset_id, zone, record_type="CPLAsset")
    master_id = _reference_name(record_field_value(asset_record, "masterRef"))
    if master_id is None:
        raise AssetNotFound(f"the CPLAsset for {asset_id} names no master record")
    master_record = _lookup_one(photos, master_id, zone, record_type="CPLMaster")
    return PhotoAsset(album._library.service, master_record, asset_record)


def is_in_trash(asset: Any) -> bool:
    """Whether a live asset has been deleted and sits in Recently Deleted."""
    return bool(record_field_value(asset._asset_record, "isDeleted"))


def _reference_name(reference: Any) -> str | None:
    """The record a CloudKit reference points at, whichever shape it arrives in.

    The typed client hands back a `CKReference` object; the raw session path
    hands back the JSON it was parsed from.
    """
    if isinstance(reference, dict):
        return reference.get("recordName")
    return getattr(reference, "recordName", None)


def _lookup_one(photos: Any, record_name: str, zone: CKZoneIDReq, *, record_type: str) -> Any:
    """One CloudKit record by name.

    Raises:
        AssetNotFound: If nothing of that type comes back.
    """
    response = _retrying(lambda: photos._private_client.lookup(record_names=[record_name], zone_id=zone))
    for record in response.records:
        if record.recordType == record_type:
            return record
    raise AssetNotFound(f"iCloud returned no {record_type} for {record_name}")


def delete_asset(asset: Any) -> None:
    """Move one asset to Recently Deleted, where Apple holds it for 30 days.

    Raises:
        DeleteFailed: If iCloud does not accept the change.
    """
    try:
        with _SESSION_LOCK:
            asset.delete()
    except Exception as error:  # noqa: BLE001
        raise DeleteFailed(f"{asset.id}: {error}") from error


def download_resource(api: PyiCloudService, asset: Any, destination: Path, *, version: str) -> int:
    """Stream one of an asset's stored files to `destination` via a `.part` file, returning bytes written.

    Args:
        version: Which stored resource: `original`, or `original_video` for a Live Photo's clip.

    Raises:
        DownloadError: If the asset exposes no such resource, or the stream fails.
    """
    url = asset.download_url(version)
    if not url:
        raise DownloadError(f"{asset.filename}: no {version} resource to download")

    partial = destination.with_suffix(destination.suffix + ".part")
    written = 0
    try:
        with _SESSION_LOCK:
            response = api.session.get(url, stream=True, timeout=_DOWNLOAD_TIMEOUT_SECONDS)
        with response:
            response.raise_for_status()
            with partial.open("wb") as handle:
                for chunk in response.iter_content(chunk_size=_DOWNLOAD_CHUNK_BYTES):
                    handle.write(chunk)
                    written += len(chunk)
    except Exception as error:
        partial.unlink(missing_ok=True)
        raise DownloadError(f"{asset.filename}: {error}") from error

    partial.replace(destination)
    return written


def _to_metadata(photo: Any, source_album: str) -> PhotoMetadata:
    """Build a `PhotoMetadata` from an already-fetched pair of CloudKit records, issuing no request."""
    master, asset = photo._master_record, photo._asset_record
    resources = {
        key: StoredResource(
            size_bytes=resource.size,
            content_type=resource.type,
            width=resource.width,
            height=resource.height,
            checksum=resource.checksum,
        )
        for key, resource in photo.resources.items()
    }
    xmp = build_xmp_metadata(asset)

    return PhotoMetadata(
        id=photo.id,
        master_id=photo.master_id,
        filename=photo.filename,
        source_album=source_album,
        item_type=photo.item_type,
        is_live_photo=photo.is_live_photo,
        asset_subtype_v2=record_field_value(asset, "assetSubtypeV2"),
        hdr_type=record_field_value(asset, "assetHDRType"),
        burst_flags=record_field_value(asset, "burstFlags"),
        data_class_type=record_field_value(master, "dataClassType"),
        resources=resources,
        total_storage_bytes=sum(r.size_bytes for r in resources.values() if r.size_bytes),
        asset_date=photo.asset_date,
        added_date=photo.added_date,
        original_creation_date=record_field_value(master, "originalCreationDate"),
        import_date=record_field_value(master, "importDate"),
        master_modified=record_field_value(master, "recordModificationDate"),
        asset_modified=record_field_value(asset, "recordModificationDate"),
        time_zone_name=decode_encrypted_text(asset, "timeZoneNameEnc"),
        time_zone_offset_seconds=record_field_value(asset, "timeZoneOffset"),
        duration_seconds=_duration_seconds(asset),
        video_frame_rate=record_field_value(master, "videoFrameRate"),
        orientation=xmp.orientation if xmp else None,
        original_orientation=record_field_value(master, "originalOrientation"),
        is_favorite=bool(record_field_value(asset, "isFavorite")),
        is_hidden=bool(record_field_value(asset, "isHidden")),
        rating=xmp.rating if xmp else None,
        title=xmp.title if xmp else None,
        description=xmp.description if xmp else None,
        keywords=xmp.keywords if xmp else None,
        people=_json_safe(record_field_value(asset, "people") or []),
        view_count=record_field_value(asset, "viewCount"),
        play_count=record_field_value(asset, "playCount"),
        share_count=record_field_value(asset, "shareCount"),
        imported_by_bundle_id=decode_encrypted_text(master, "importedByBundleIdentifierEnc"),
        imported_by_display_name=decode_encrypted_text(master, "importedByDisplayNameEnc"),
        location=_gps_fix(xmp),
        exif=_decode_exif(master),
    )


def _duration_seconds(asset: Any) -> float | None:
    """Apple reports duration in milliseconds."""
    raw = record_field_value(asset, "duration")
    return raw / 1000 if raw is not None else None


def _gps_fix(xmp: Any) -> GpsFix | None:
    """Build a location from decoded XMP, if the asset recorded one."""
    if xmp is None or xmp.gps_latitude is None or xmp.gps_longitude is None:
        return None
    return GpsFix(
        latitude=xmp.gps_latitude,
        longitude=xmp.gps_longitude,
        altitude=xmp.gps_altitude,
        speed=xmp.gps_speed,
        timestamp=xmp.gps_timestamp,
    )


def _decode_exif(master: Any) -> dict[str, Any] | None:
    """Decode `mediaMetaDataEnc`, the binary-plist EXIF/TIFF/GPS dump pyicloud leaves encoded."""
    value = record_field_value(master, "mediaMetaDataEnc")
    if not value:
        return None
    raw = value if isinstance(value, bytes) else base64.b64decode(value)
    try:
        parsed = plistlib.loads(raw)
    except plistlib.InvalidFileException:
        logger.warning(
            "%s: mediaMetaDataEnc is not a plist; storing no EXIF.", getattr(master, "recordName", "?")
        )
        return None
    if not isinstance(parsed, dict):
        logger.warning(
            "%s: mediaMetaDataEnc is not a dict; storing no EXIF.", getattr(master, "recordName", "?")
        )
        return None
    return _json_safe(parsed)


def _json_safe(value: Any) -> Any:
    """Coerce a decoded plist value into JSON-serializable types.

    Raises:
        TypeError: On a type never yet seen out of a Photos plist.
    """
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    raise TypeError(f"unexpected plist value type {type(value).__name__}")
