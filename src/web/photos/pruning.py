"""Carrying out the gallery's marks off the request thread: `mycloud photos prune --yes`, polled."""

from __future__ import annotations

from pathlib import Path

from src.photos import library
from src.photos import prune
from src.photos.icloud_source import authenticate
from src.photos.library import Mark
from src.web.photos.jobs import BackgroundJob
from src.web.photos.jobs import JobStatus
from src.web.photos.jobs import plural


class Prune(BackgroundJob):
    """The prune this process runs. The plan is built in the worker, from the marks as they stand then."""

    def __init__(self) -> None:
        super().__init__(name="photos-prune", opening_phase="Checking the drive holds what is marked")

    def start(self, directory: Path, mark: Mark | None) -> bool:
        return self._launch(lambda: self._run(directory, mark))

    def _run(self, directory: Path, mark: Mark | None) -> None:
        api = authenticate()
        with library.library(directory) as conn:
            plan = prune.build_plan(conn, directory, mark=mark)
            if plan.is_empty:
                self._finish(JobStatus.DONE, _outcome_message(prune.PruneOutcome(), plan))
                return
            self._update_phase(f"Deleting {plural(len(plan.ready), 'asset')}")
            outcome = prune.apply_plan(plan, directory, conn, api=api)
        self._finish(JobStatus.DONE, _outcome_message(outcome, plan))


def _outcome_message(outcome: prune.PruneOutcome, plan: prune.PrunePlan) -> str:
    parts = []
    if outcome.freed_icloud:
        parts.append(f"Deleted {plural(len(outcome.freed_icloud), 'asset')} from iCloud.")
    if outcome.freed_drive:
        parts.append(f"Removed {plural(len(outcome.freed_drive), 'asset')} from the drive.")
    if not parts:
        parts.append("Nothing was deleted." if plan.blocked or outcome.failures else "Nothing is marked.")
    if plan.blocked:
        first = plan.blocked[0]
        parts.append(
            f"{plural(len(plan.blocked), 'asset')} left marked ({first.target.filename}: {first.reason})."
        )
    if outcome.failures:
        parts.append(f"Failed on {plural(len(outcome.failures), 'asset')}, still marked.")
    return " ".join(parts)


pruning = Prune()
