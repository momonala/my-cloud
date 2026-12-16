"""Browser-renderable JPEGs of the originals on the drive, cached under `data/`.

Most originals are HEIC, which only Safari renders. A movie's thumbnail is a frame
taken with whatever `ffmpeg` is on PATH; without one, a movie has no thumbnail.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from io import BytesIO
from pathlib import Path

import pillow_heif
from PIL import Image
from PIL import ImageOps
from PIL import UnidentifiedImageError

from src.core.paths import DATA_DIR

pillow_heif.register_heif_opener()

CACHE_DIR = DATA_DIR / "photo-thumbs"

SIZES = {"grid": 400, "detail": 1600}

_JPEG_QUALITY = 82


VIDEO_SUFFIXES = frozenset({".mov", ".mp4", ".m4v"})

_FRAME_TIMEOUT_SECONDS = 30


class UnrenderableAsset(RuntimeError):
    """Nothing on the drive can be turned into a picture of this asset."""


def thumbnail(original: Path, size: str) -> Path:
    """The cached JPEG for `original` at `size`, building it if it is not there.

    Raises FileNotFoundError without the original, UnrenderableAsset if nothing can decode it.
    """
    edge = SIZES[size]
    cached = _cache_path(original, size)
    if cached.exists():
        return cached
    if not original.exists():
        raise FileNotFoundError(f"No original at {original}.")

    source = BytesIO(_poster_frame(original)) if original.suffix.lower() in VIDEO_SUFFIXES else original
    try:
        with Image.open(source) as image:
            upright = ImageOps.exif_transpose(image)
            upright.thumbnail((edge, edge))
            picture = upright.convert("RGB")
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as error:
        raise UnrenderableAsset(f"{original.name}: {error}") from error

    cached.parent.mkdir(parents=True, exist_ok=True)
    handle, partial_name = tempfile.mkstemp(dir=cached.parent, suffix=".part")
    os.close(handle)
    partial = Path(partial_name)
    try:
        picture.save(partial, "JPEG", quality=_JPEG_QUALITY)
        partial.replace(cached)
    finally:
        partial.unlink(missing_ok=True)
    return cached


def _poster_frame(video: Path) -> bytes:
    """The first frame of `video` as JPEG bytes, or UnrenderableAsset without a usable ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise UnrenderableAsset(f"{video.name}: no ffmpeg on PATH to take a frame from")
    command = [ffmpeg, "-nostdin", "-loglevel", "error", "-i", str(video)]
    command += ["-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-"]
    try:
        result = subprocess.run(command, capture_output=True, timeout=_FRAME_TIMEOUT_SECONDS)
    except (subprocess.TimeoutExpired, OSError) as error:
        raise UnrenderableAsset(f"{video.name}: {error}") from error
    if result.returncode != 0 or not result.stdout:
        detail = result.stderr.decode(errors="replace").strip() or "no frame came back"
        raise UnrenderableAsset(f"{video.name}: {detail}")
    return result.stdout


def forget(original: Path) -> None:
    """Drop every cached size of `original`, once it has left the drive."""
    for size in SIZES:
        _cache_path(original, size).unlink(missing_ok=True)


def _cache_path(original: Path, size: str) -> Path:
    """Where one thumbnail lives, keyed by a hash of the original's path."""
    digest = hashlib.sha256(str(original).encode()).hexdigest()
    return CACHE_DIR / size / f"{digest}.jpg"
