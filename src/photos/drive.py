"""The media files on the backup drive: list them, size them, and check them against the library."""

from __future__ import annotations

import hashlib
from pathlib import Path

from src.photos.library import DUMP_NAME
from src.photos.library import LIBRARY_NAME
from src.photos.library import BackedUpFile

_HASH_CHUNK_BYTES = 1 << 20

_IGNORED_PREFIXES = ("._",)
_IGNORED_NAMES = frozenset({".DS_Store", LIBRARY_NAME, LIBRARY_NAME + "-journal", DUMP_NAME})
_IGNORED_SUFFIXES = frozenset({".aae", ".part"})


def on_drive(directory: Path, relative_path: str) -> Path:
    """Resolve a library path against the drive, raising ValueError for one that points outside it."""
    resolved = (directory / relative_path).resolve()
    if not resolved.is_relative_to(directory.resolve()):
        raise ValueError(f"{relative_path} is not on the drive at {directory}")
    return resolved


def damage(directory: Path, item: BackedUpFile) -> str | None:
    """What is wrong with one file the library records, or None if its bytes are as recorded."""
    path = on_drive(directory, item.relative_path)
    if not path.exists():
        return f"missing: {item.relative_path}"
    found = path.stat().st_size
    if found != item.size_bytes:
        return f"size changed: {item.relative_path} is {found:,} bytes, recorded as {item.size_bytes:,}"
    if sha256(path) != item.sha256:
        return f"hash mismatch: {item.relative_path}"
    return None


def scan(directory: Path) -> dict[Path, int]:
    """Map every media file on the drive, at any depth, to its size in bytes."""
    return {
        path: path.stat().st_size
        for path in directory.rglob("*")
        if path.is_file()
        and not path.name.startswith(_IGNORED_PREFIXES)
        and path.name not in _IGNORED_NAMES
        and path.suffix.lower() not in _IGNORED_SUFFIXES
    }


def sha256(path: Path) -> str:
    """Hash a file's bytes, streaming so a large video never lands in memory."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()
