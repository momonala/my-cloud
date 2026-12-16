"""Secrets loaded from .env (copy .env.example to .env for local development)."""

import os
from pathlib import Path

from dotenv import load_dotenv

from src.core.errors import MissingCredentialsError
from src.core.paths import REPO_ROOT

load_dotenv(REPO_ROOT / ".env")

HOME_LATITUDE = float(os.environ["HOME_LATITUDE"])
HOME_LONGITUDE = float(os.environ["HOME_LONGITUDE"])

ICLOUD_USERNAME = os.environ.get("ICLOUD_USERNAME", "")
ICLOUD_PASSWORD = os.environ.get("ICLOUD_PASSWORD", "")


def require_credentials() -> tuple[str, str]:
    """Return the iCloud username and password.

    Raises:
        MissingCredentialsError: If either is unset. Callers decide how to
            report it -- see src/core/errors.py for why this isn't a `typer.Exit`.
    """
    if not ICLOUD_USERNAME or not ICLOUD_PASSWORD:
        raise MissingCredentialsError("Set ICLOUD_USERNAME and ICLOUD_PASSWORD in .env first.")
    return ICLOUD_USERNAME, ICLOUD_PASSWORD


# Optional shared secret gating the API's write routes (icon and alert config).
# Unset leaves writes open, which is fine for the localhost default; set it
# before exposing the dashboard on a network or through a tunnel.
API_WRITE_TOKEN = os.environ.get("API_WRITE_TOKEN", "")

# Optional Telegram bot used to push alert notifications (src/findmy/telegram.py).
# Unset leaves alerting in-app only -- the dashboard still shows triggered
# alerts via GET /alerts.
TELEGRAM_API_TOKEN = os.environ.get("TELEGRAM_API_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# Optional MapTiler key that unlocks extra, more-reliable tile options in the
# dashboard's map style picker (see GET /config). Unset keeps the free
# CARTO/OSM raster styles only.
MAPTILER_API_KEY = os.environ.get("MAPTILER_API_KEY", "")

# Optional Google Cloud key for the Map Tiles API, which adds Google's styles to
# the dashboard's picker. Unlike MAPTILER_API_KEY it is never sent to the
# browser; src/maps/google_tiles.py explains why. Unset hides those styles.
GOOGLE_MAPS_API_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "")

# Where the photo backup drive is mounted. Set only on the machine the drive
# plugs into; unset leaves the photos pages and API out of the app entirely.
PHOTOS_DIR = Path(os.environ["PHOTOS_DIR"]) if os.environ.get("PHOTOS_DIR") else None
