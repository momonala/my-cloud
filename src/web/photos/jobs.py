"""The long photo jobs the gallery starts and polls: a refresh or a prune, one of either at a time."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from enum import StrEnum
from typing import Any

from src.core.errors import FindMyError

logger = logging.getLogger(__name__)

# Both jobs write the same library and share one iCloud session.
_one_photo_job = threading.Lock()


class JobStatus(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"


class BackgroundJob:
    """One kind of job and what its latest run is doing, readable by a poll at any time."""

    def __init__(self, name: str, opening_phase: str) -> None:
        self._name = name
        self._opening_phase = opening_phase
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {"status": JobStatus.IDLE, "phase": "", "message": ""}

    def state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def _launch(self, work: Callable[[], None]) -> bool:
        """Run `work` on a worker thread, unless any photo job is already running."""
        if not _one_photo_job.acquire(blocking=False):
            return False
        with self._lock:
            self._state = {"status": JobStatus.RUNNING, "phase": self._opening_phase, "message": ""}
        threading.Thread(target=self._guarded, args=(work,), name=self._name, daemon=True).start()
        return True

    def _guarded(self, work: Callable[[], None]) -> None:
        try:
            work()
        except FindMyError as error:
            self._finish(JobStatus.ERROR, str(error))
        except Exception as error:  # noqa: BLE001 -- the worker thread is the end of the line
            logger.exception("The %s job failed.", self._name)
            self._finish(JobStatus.ERROR, f"{type(error).__name__}: {error}")
        finally:
            _one_photo_job.release()

    def _update_phase(self, phase: str) -> None:
        with self._lock:
            self._state["phase"] = phase

    def _finish(self, status: JobStatus, message: str) -> None:
        with self._lock:
            self._state = {"status": status, "phase": "", "message": message}


def plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}{'' if count == 1 else 's'}"
