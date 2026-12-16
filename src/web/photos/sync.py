"""Running an iCloud sync off the request thread: `mycloud photos download`, polled."""

from __future__ import annotations

from pathlib import Path

from src.photos import library
from src.photos.backup import MetadataPullFailed
from src.photos.backup import Outcome
from src.photos.backup import apply_plan
from src.photos.backup import survey
from src.photos.icloud_source import authenticate
from src.web.photos.jobs import BackgroundJob
from src.web.photos.jobs import JobStatus
from src.web.photos.jobs import plural


class Refresh(BackgroundJob):
    """The sync this process runs."""

    def __init__(self) -> None:
        super().__init__(name="photos-refresh", opening_phase="")

    def start(self, directory: Path) -> bool:
        return self._launch(lambda: self._run(directory))

    def _run(self, directory: Path) -> None:
        try:
            with library.library(directory) as conn:
                found = survey(conn, directory, api=authenticate())
                if found.plan.is_empty:
                    self._finish(JobStatus.DONE, "The drive already matches iCloud.")
                    return
                self._update_phase(f"Downloading {plural(len(found.plan.downloads), 'new file')}")
                outcome = apply_plan(found.plan, directory, conn, api=found.api)
        except MetadataPullFailed as incomplete:
            self._finish(
                JobStatus.ERROR,
                f"{incomplete.result.failed_pages} metadata pages failed, so nothing was downloaded.",
            )
        else:
            self._finish(JobStatus.DONE, _outcome_message(outcome))


def _outcome_message(outcome: Outcome) -> str:
    parts = [f"Downloaded {outcome.downloaded:,}."]
    if outcome.failed:
        parts.append(f"{outcome.failed:,} failed; run the refresh again to retry them.")
    if outcome.aborted:
        parts.append("The session kept expiring, so the rest was left for another run.")
    return " ".join(parts)


refresh = Refresh()
