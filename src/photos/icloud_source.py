"""The only module that touches pyicloud internals (offset paging, raw CKRecord fields, the EXIF blob)."""

from __future__ import annotations

import base64
import logging
import plistlib
import time
from collections.abc import Callable
from collections.abc import Iterator
from dataclasses import asdict
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

import requests
from pyicloud import PyiCloudService
from pyicloud.exceptions import PyiCloudFailedLoginException
from pyicloud.services.photos_cloudkit.constants import DirectionEnum
from pyicloud.services.photos_cloudkit.constants import SmartAlbumEnum
from pyicloud.services.photos_cloudkit.mappers import decode_encrypted_text
from pyicloud.services.photos_cloudkit.mappers import record_field_value
from pyicloud.services.photos_cloudkit.materialize import build_xmp_metadata
from pyicloud.services.photos_cloudkit.models import CKZoneIDReq
from pyicloud.services.photos_cloudkit.service import PhotoAsset
from tqdm import tqdm

from src.core.env import require_credentials
from src.core.errors import InteractiveAuthRequiredError
from src.core.errors import LoginFailedError
from src.core.icloud_session import harden
from src.core.paths import SESSION_DIR
from src.photos.models import PhotoMetadata

logger = logging.getLogger(__name__)

LIBRARY_ALBUM = SmartAlbumEnum.ALL_PHOTOS.value
HIDDEN_ALBUM = SmartAlbumEnum.HIDDEN.value
TRASH_ALBUM = SmartAlbumEnum.RECENTLY_DELETED.value

# Apple bills for Hidden and Recently Deleted too, and the Library listing omits both.
SOURCE_ALBUMS = (LIBRARY_ALBUM, HIDDEN_ALBUM, TRASH_ALBUM)
NOT_BACKED_UP_ALBUMS = (HIDDEN_ALBUM, TRASH_ALBUM)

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


def authenticate() -> PyiCloudService:
    """Open an iCloud session on the trusted cookie jar `mycloud devices` maintains. Never prompts."""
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


def iter_photos(api: PyiCloudService) -> Iterator[PhotoMetadata]:
    """Every asset in the source albums, page by page. A page that fails its retries raises PageFetchError."""
    for album_name in SOURCE_ALBUMS:
        album = api.photos.albums[album_name]
        offsets = range(0, len(album), album.page_size)
        for offset in tqdm(offsets, unit="page", desc=album_name, disable=None):
            try:
                page = _retrying(partial(_read_page, album, offset))
            except Exception as error:
                raise PageFetchError(f"{album_name} offset {offset}: {error}") from error
            yield from (_to_metadata(photo, album_name) for photo in page)


def _retrying[T](request: Callable[[], T]) -> T:
    """Run one request, retrying any failure.

    Apple resets long-lived connections mid-crawl, and pyicloud surfaces that as
    whatever the transport raised.
    """
    for attempt in range(1, _MAX_RETRIES + 1):
        try:
            return request()
        except Exception:  # noqa: BLE001
            if attempt == _MAX_RETRIES:
                raise
            time.sleep(_RETRY_BACKOFF_SECONDS * attempt)
    raise AssertionError("unreachable")


def _read_page(album: Any, offset: int) -> list[Any]:
    # Rank 0 is the newest asset, so ASCENDING reads forward from it; DESCENDING would read backwards.
    return list(album._get_photos_at(offset, DirectionEnum.ASCENDING, album.page_size))


def fetch_asset(api: PyiCloudService, asset_id: str) -> Any:
    """The live pyicloud asset behind one id, by record name. Raises AssetNotFound if CloudKit has none."""
    photos = api.photos
    album = photos.albums[LIBRARY_ALBUM]
    zone = CKZoneIDReq(**album._library.zone_id)
    asset_record = _lookup_one(photos, asset_id, zone, record_type="CPLAsset")
    master_id = _reference_name(record_field_value(asset_record, "masterRef"))
    if master_id is None:
        raise AssetNotFound(f"the CPLAsset for {asset_id} names no master record")
    master_record = _lookup_one(photos, master_id, zone, record_type="CPLMaster")
    return PhotoAsset(album._library.service, master_record, asset_record)


def _reference_name(reference: Any) -> str | None:
    """The record a CloudKit reference points at, whichever shape it arrives in.

    The typed client hands back a `CKReference` object; the raw session path
    hands back the JSON it was parsed from.
    """
    if isinstance(reference, dict):
        return reference.get("recordName")
    return getattr(reference, "recordName", None)


def _lookup_one(photos: Any, record_name: str, zone: CKZoneIDReq, *, record_type: str) -> Any:
    """One CloudKit record by name, or AssetNotFound."""
    response = _retrying(lambda: photos._private_client.lookup(record_names=[record_name], zone_id=zone))
    for record in response.records:
        if record.recordType == record_type:
            return record
    raise AssetNotFound(f"iCloud returned no {record_type} for {record_name}")


def download_resource(api: PyiCloudService, asset: Any, destination: Path, *, version: str) -> int:
    """Stream `version` (`original` or `original_video`) to `destination` via a `.part` file."""
    url = asset.download_url(version)
    if not url:
        raise DownloadError(f"{asset.filename}: no {version} resource to download")

    in_progress = destination.with_suffix(destination.suffix + ".part")
    written = 0
    try:
        response = api.session.get(url, stream=True, timeout=_DOWNLOAD_TIMEOUT_SECONDS)
        with response:
            response.raise_for_status()
            with in_progress.open("wb") as handle:
                for chunk in response.iter_content(chunk_size=_DOWNLOAD_CHUNK_BYTES):
                    handle.write(chunk)
                    written += len(chunk)
    except Exception as error:
        in_progress.unlink(missing_ok=True)
        raise DownloadError(f"{asset.filename}: {_without_url(error)}") from error

    in_progress.replace(destination)
    return written


def _without_url(error: Exception) -> str:
    """Describe a download failure without the signed URL that requests puts in its messages."""
    if isinstance(error, requests.HTTPError) and error.response is not None:
        return f"HTTP {error.response.status_code}"
    if isinstance(error, requests.RequestException):
        return type(error).__name__
    return str(error)


def _to_metadata(photo: Any, source_album: str) -> PhotoMetadata:
    """Build a `PhotoMetadata` from an already-fetched pair of CloudKit records, issuing no request."""
    master, asset = photo._master_record, photo._asset_record
    resources = photo.resources
    xmp = build_xmp_metadata(asset)
    duration_ms = record_field_value(asset, "duration")
    raw = {
        "master_id": photo.master_id,
        "is_live_photo": photo.is_live_photo,
        "added_date": photo.added_date,
        "original_creation_date": record_field_value(master, "originalCreationDate"),
        "time_zone_name": decode_encrypted_text(asset, "timeZoneNameEnc"),
        "is_favorite": bool(record_field_value(asset, "isFavorite")),
        "is_hidden": bool(record_field_value(asset, "isHidden")),
        "resources": {
            key: {"size_bytes": r.size, "content_type": r.type, "width": r.width, "height": r.height}
            for key, r in resources.items()
        },
        "xmp": asdict(xmp) if xmp else None,
        "people": record_field_value(asset, "people"),
        "imported_by": decode_encrypted_text(master, "importedByDisplayNameEnc"),
        "exif": _decode_exif(master),
    }
    return PhotoMetadata(
        id=photo.id,
        filename=photo.filename,
        source_album=source_album,
        item_type=photo.item_type,
        asset_date=photo.asset_date,
        duration_seconds=duration_ms / 1000 if duration_ms is not None else None,
        original_bytes=resources["original"].size if "original" in resources else None,
        live_video_bytes=resources["original_video"].size if "original_video" in resources else None,
        raw=_json_safe(raw),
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
        parsed = None
    if not isinstance(parsed, dict):
        logger.warning(
            "%s: mediaMetaDataEnc is not a plist dict; storing no EXIF.", getattr(master, "recordName", "?")
        )
        return None
    return parsed


def _json_safe(value: Any) -> Any:
    """Coerce decoded CloudKit and plist values into JSON-serializable types; TypeError on anything else."""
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
