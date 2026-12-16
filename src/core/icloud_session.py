"""Lock pyicloud's session files so the Find My poller and the photo tool can share them.

pyicloud rewrites the session JSON and the cookie jar with a truncating `open(path, "w")`
on every request, so a reader overlapping a write sees a half-written file, treats the
session as missing, and asks for 2FA again. One lock per directory covers both files,
which are written together.
"""

from __future__ import annotations

import fcntl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pyicloud.session import PyiCloudSession

LOCK_NAME = ".session.lock"

_patched = False
_patching = threading.Lock()


@contextmanager
def _holding(directory: str, *, exclusive: bool) -> Iterator[None]:
    path = Path(directory)
    path.mkdir(parents=True, exist_ok=True)
    with (path / LOCK_NAME).open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def harden() -> None:
    """Patch pyicloud's session load and save to hold the lock. Idempotent; call before building a service."""
    global _patched
    with _patching:
        if _patched:
            return
        _patch()
        _patched = True


def _patch() -> None:
    load = PyiCloudSession._load_session_data
    save = PyiCloudSession._save_session_data

    def locked_load(self: PyiCloudSession, *args: Any, **kwargs: Any) -> Any:
        with _holding(self._cookie_directory, exclusive=False):
            return load(self, *args, **kwargs)

    def locked_save(self: PyiCloudSession, *args: Any, **kwargs: Any) -> Any:
        with _holding(self._cookie_directory, exclusive=True):
            return save(self, *args, **kwargs)

    PyiCloudSession._load_session_data = locked_load  # type: ignore[method-assign]
    PyiCloudSession._save_session_data = locked_save  # type: ignore[method-assign]
