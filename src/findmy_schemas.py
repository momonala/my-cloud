"""What the Find My API accepts and what it answers."""

import sqlite3
import unicodedata
from datetime import UTC
from datetime import datetime
from enum import StrEnum
from typing import Annotated
from typing import Any
from typing import Literal
from typing import Self

from pydantic import AfterValidator
from pydantic import BaseModel
from pydantic import Field
from pydantic import model_validator

from src.alerts import is_current
from src.alerts import radius_center
from src.tracking import distance_from_home_m_at

# Both are mirrored in static/dashboard.js.
MAX_ANCHOR_NAME_LENGTH = 40
MAX_ICON_LENGTH = 16

# Sensible fallback emoji for common Apple device kinds (src/devices.py's
# `device.device_type` values), used until a user sets their own via
# PUT /locations/<id>/icon. Trackers/items have no such lookup -- their kind
# is user-defined hardware, not a fixed Apple product line.
DEFAULT_ICONS = {
    "iPhone": "📱",
    "iPad": "📱",
    "MacBookPro": "💻",
    "MacBookAir": "💻",
}


def _short_text(max_length: int) -> AfterValidator:
    """Strips the text, makes a blank one None, and refuses control characters or anything too long."""

    def check(value: str | None) -> str | None:
        value = (value or "").strip()
        if len(value) > max_length:
            raise ValueError(f"must be at most {max_length} characters")
        if any(unicodedata.category(character) == "Cc" for character in value):
            raise ValueError("must not contain control characters")
        return value or None

    return AfterValidator(check)


class Anchor(StrEnum):
    """Where an `enter` or `exit` alert measures from."""

    HOME = "home"
    CURRENT = "current"
    """Where the device is now, stored as a fixed point."""
    SAVED = "saved"
    """The fixed point the alert already has."""


class IconChange(BaseModel):
    emoji: Annotated[str | None, _short_text(MAX_ICON_LENGTH)]


class AlertChange(BaseModel):
    alert_type: Literal["movement", "enter", "exit"]
    threshold_m: float = Field(strict=True, gt=0, allow_inf_nan=False)
    anchor: Anchor = Anchor.HOME
    anchor_name: Annotated[str | None, _short_text(MAX_ANCHOR_NAME_LENGTH)] = None

    @model_validator(mode="after")
    def _drop_what_does_not_apply(self) -> Self:
        """A movement alert has no anchor, and home needs no name."""
        if self.alert_type == "movement":
            self.anchor = Anchor.HOME
        if self.anchor is Anchor.HOME:
            self.anchor_name = None
        return self


class NewAlert(AlertChange):
    device_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def _has_no_saved_point(self) -> Self:
        if self.anchor is Anchor.SAVED:
            raise ValueError("a new alert has no saved point yet")
        return self


def serialize_location(row: sqlite3.Row) -> dict[str, Any]:
    """Shape a device row for the API, including its distance from home.

    `distance_m` is computed here rather than in the browser so that the CLI's
    `--json` output and this response share one haversine implementation.
    """
    latitude, longitude = row["latitude"], row["longitude"]
    has_fix = latitude is not None and longitude is not None
    return {
        "id": row["id"],
        "name": row["name"],
        "kind": row["kind"],
        "source": row["source"],
        "icon": row["icon"] or DEFAULT_ICONS.get(row["kind"]),
        "battery_level": row["battery_level"],
        "latitude": latitude,
        "longitude": longitude,
        "seen_at": row["seen_at"],
        "distance_m": round(distance_from_home_m_at(latitude, longitude)) if has_fix else None,
    }


def serialize_fix(row: sqlite3.Row) -> dict[str, Any]:
    return {"latitude": row["latitude"], "longitude": row["longitude"], "seen_at": row["seen_at"]}


def serialize_alert(row: sqlite3.Row) -> dict[str, Any]:
    center_lat, center_lon = radius_center(row) or (None, None)
    return {
        "id": row["id"],
        "device_id": row["device_id"],
        "device_name": row["device_name"],
        "device_icon": row["device_icon"],
        "alert_type": row["alert_type"],
        "threshold_m": row["threshold_m"],
        "created_at": row["created_at"],
        "is_active": bool(row["is_active"]),
        "is_current": is_current(row, datetime.now(UTC)),
        "center_lat": center_lat,
        "center_lon": center_lon,
        "triggered_at": row["triggered_at"],
        "anchor_lat": row["anchor_lat"],
        "anchor_lon": row["anchor_lon"],
        "anchor_name": row["anchor_name"],
    }
