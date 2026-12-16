"""The prune the gallery starts and polls, run off the request thread, one at a time."""

from __future__ import annotations

import logging
import threading
from enum import StrEnum
from pathlib import Path
from typing import Any

from src.core.errors import FindMyError
from src.photos import library
from src.photos import prune
from src.photos.icloud_source import authenticate
from src.web.photos import thumbnails

logger = logging.getLogger(__name__)


class JobStatus(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"


class PruneJob:
    """The latest prune this process ran, readable by a poll at any time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {"status": JobStatus.IDLE, "phase": "", "message": ""}

    def state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def is_running(self) -> bool:
        with self._lock:
            return self._state["status"] is JobStatus.RUNNING

    def start(self, directory: Path) -> bool:
        """Start a prune on a worker thread; False if one is already running."""
        with self._lock:
            if self._state["status"] == JobStatus.RUNNING:
                return False
            self._state = {"status": JobStatus.RUNNING, "phase": "Signing in to iCloud", "message": ""}
        threading.Thread(target=self._run, args=(directory,), name="photos-prune", daemon=True).start()
        return True

    def _run(self, directory: Path) -> None:
        try:
            api = authenticate()
            self._set(phase="Deleting what is marked")
            with library.writing(directory) as conn:
                outcome = prune.prune(conn, directory, api=api)
            for relative_path in outcome.removed_files:
                thumbnails.forget((directory / relative_path).resolve())
        except FindMyError as error:
            self._set(status=JobStatus.ERROR, phase="", message=str(error))
        except Exception as error:  # noqa: BLE001 -- the worker thread is the end of the line
            logger.exception("The prune failed.")
            self._set(status=JobStatus.ERROR, phase="", message=f"{type(error).__name__}: {error}")
        else:
            self._set(status=JobStatus.DONE, phase="", message=_outcome_message(outcome))

    def _set(self, **changes: Any) -> None:
        with self._lock:
            self._state |= changes


def _outcome_message(outcome: prune.PruneOutcome) -> str:
    parts = []
    if outcome.freed_icloud:
        parts.append(f"Deleted {_plural(outcome.freed_icloud, 'asset')} from iCloud.")
    if outcome.freed_drive:
        parts.append(f"Removed {_plural(outcome.freed_drive, 'asset')} from the drive.")
    if not parts:
        parts.append("Nothing was deleted." if outcome.blocked or outcome.failures else "Nothing is marked.")
    if outcome.blocked:
        filename, reason = outcome.blocked[0]
        parts.append(f"{_plural(len(outcome.blocked), 'asset')} left marked ({filename}: {reason}).")
    if outcome.failures:
        parts.append(f"Failed on {_plural(len(outcome.failures), 'asset')}, still marked.")
    return " ".join(parts)


def _plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}{'' if count == 1 else 's'}"


pruning = PruneJob()
