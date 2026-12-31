"""Secrets loaded from .env (copy .env.example to .env for local development)."""

import os

from dotenv import load_dotenv

from src.core.paths import REPO_ROOT

load_dotenv(REPO_ROOT / ".env")

HOME_LATITUDE = float(os.environ["HOME_LATITUDE"])
HOME_LONGITUDE = float(os.environ["HOME_LONGITUDE"])

ICLOUD_USERNAME = os.environ.get("ICLOUD_USERNAME", "")
ICLOUD_PASSWORD = os.environ.get("ICLOUD_PASSWORD", "")

# Optional shared secret gating the API's write routes (icon and alert config).
# Unset leaves writes open, which is fine for the localhost default; set it
# before exposing the dashboard on a network or through a tunnel.
API_WRITE_TOKEN = os.environ.get("API_WRITE_TOKEN", "")

# Google Cloud key for the Map Tiles API, which draws the dashboard's map. It is
# never sent to the browser; src/maps/google_tiles.py explains why. Unset leaves
# the dashboard without a basemap.
GOOGLE_MAPS_API_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "")
