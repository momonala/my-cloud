"""Spyglass metrics and logging. Spyglass puts the name of the calling function in each metric's name."""

import logging

from app_core.logs import QUIET_LIBRARIES
from spyglass import MetricsCollector
from spyglass import configure_logging

from src.config import SPYGLASS_HOST
from src.config import project

metrics = MetricsCollector(host=SPYGLASS_HOST, project=project.name)


def configure_spyglass_logging() -> None:
    configure_logging(host=SPYGLASS_HOST, project=project.name)
    for library in (*QUIET_LIBRARIES, "pyicloud"):
        logging.getLogger(library).setLevel(logging.WARNING)
