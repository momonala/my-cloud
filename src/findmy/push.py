"""Pushes triggered alerts (src/findmy/alerts.py) to the Hub iPhone app.

Service Monitor holds the Apple push key and the phone's token, so alerts go
through its relay on the same machine.
"""

import sqlite3

import requests

from src.core.config import SERVICE_MONITOR_URL

# The id of Hub's Find My mini app, and what tapping the notification opens.
HUB_APP_ID = "find-my"
_TIMEOUT_S = 10


class PushError(Exception):
    """The alert did not reach the phone."""


def send_movement_alert(alert: sqlite3.Row, moved_m: float) -> None:
    _send(alert, f"Moved {moved_m:.0f} m")


def send_enter_alert(alert: sqlite3.Row) -> None:
    _send(alert, f"Within {alert['threshold_m']:.0f} m of {_anchor_label(alert)}")


def send_exit_alert(alert: sqlite3.Row) -> None:
    _send(alert, f"More than {alert['threshold_m']:.0f} m from {_anchor_label(alert)}")


def _anchor_label(alert: sqlite3.Row) -> str:
    if alert["anchor_lat"] is None:
        return "home"
    return alert["anchor_name"] or "a saved point"


def _send(alert: sqlite3.Row, body: str) -> None:
    title = " ".join(filter(None, [alert["device_icon"], alert["device_name"]]))
    payload = {"message": f"{title}\n{body}", "app": HUB_APP_ID, "item": alert["device_id"]}
    try:
        response = requests.post(f"{SERVICE_MONITOR_URL}/api/alert", json=payload, timeout=_TIMEOUT_S)
        response.raise_for_status()
    except requests.RequestException as error:
        raise PushError(str(error)) from error
