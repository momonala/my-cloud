"""List Apple devices signed into iCloud via the classic Find My iPhone API.

Covers iPhones, iPads, Macs and AirPods — hardware that reports its own
location. AirTags and third-party trackers are not served by this API at all;
see src/findmy/airtags.py for those.

Authenticates via pyicloud, prompting for a 2FA code on first run. Session
cookies are cached in .icloud_session/ so later runs skip verification. pyicloud
works on a RAM copy of them (see src/core/ram_files.py), written back at most
hourly, on shutdown, and straight after a 2FA login.
"""

import sys
from datetime import UTC
from datetime import datetime
from typing import Any

import typer
from pyicloud import PyiCloudService
from pyicloud.exceptions import PyiCloudAuthRequiredException
from pyicloud.exceptions import PyiCloudFailedLoginException

from src.core.errors import InteractiveAuthRequiredError
from src.core.errors import LoginFailedError
from src.core.errors import TwoFactorRejectedError
from src.core.icloud_session import harden
from src.core.paths import SESSION_DIR
from src.core.ram_files import RamMirror
from src.findmy.tracking import Location
from src.findmy.tracking import TrackedItem
from src.findmy.tracking import require_credentials

# Mirrors POLL_INTERVAL_SECONDS in src/findmy/poller.py -- not imported from there
# because the poller imports this module. pyicloud refreshes device locations on
# a background thread at this interval, so leaving it at pyicloud's five-minute
# default would have the poller rewriting the same stale fix for five cycles.
_DEVICE_REFRESH_SECONDS = 60

_session_files = RamMirror(
    SESSION_DIR, "pyicloud", ("*.cookiejar", "*.session"), flush_interval_seconds=60 * 60
)

_api: PyiCloudService | None = None
_disk_session_when_2fa_demanded: dict[str, float] | None = None


def _authenticate() -> PyiCloudService:
    """Return an authenticated pyicloud session, reusing cached cookies if valid.

    Raises:
        MissingCredentialsError, LoginFailedError, TwoFactorRejectedError.
        InteractiveAuthRequiredError: If Apple wants a 2FA code and there's no
            terminal to prompt on (the background poller's case).
    """
    username, password = require_credentials()
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    harden()

    try:
        api = PyiCloudService(
            username,
            password,
            cookie_directory=str(_session_files.open()),
            refresh_interval=_DEVICE_REFRESH_SECONDS,
            # Apple blocks login until updated iCloud terms are accepted, and the
            # headless poller has no one to click through them.
            accept_terms=True,
        )
    except PyiCloudFailedLoginException as error:
        raise LoginFailedError(f"Login failed: {error}") from error

    if api.requires_2fa:
        if not sys.stdin.isatty():
            raise InteractiveAuthRequiredError(
                "Apple requires a 2FA code, but there is no terminal to prompt on. "
                "Run `uv run mycloud devices` once at the console, then retry."
            )
        code = typer.prompt("Enter the 2FA code sent to your trusted device")
        if not api.validate_2fa_code(code):
            raise TwoFactorRejectedError("2FA code was not accepted.")
        if not api.is_trusted_session:
            api.trust_session()
        _session_files.flush()

    return api


def _get_api() -> PyiCloudService:
    """Return the process-wide pyicloud session, authenticating on first use.

    Rebuilding this every poll cycle is what leaked: `_authenticate()` opens a
    fresh `requests.Session`, and the first touch of `api.devices` starts a
    background refresh thread that holds a reference back to the whole session
    graph, so each discarded session stayed reachable forever.

    Every password login that Apple answers with a 2FA demand pushes an
    "Apple Account sign-in requested" prompt to all of the account's devices.
    So after one, no further login is attempted until the session files on disk
    change, which is what a console login does.
    """
    global _api, _disk_session_when_2fa_demanded
    if _api is None:
        if _disk_session_when_2fa_demanded is not None:
            if _session_files.disk_snapshot() == _disk_session_when_2fa_demanded:
                raise InteractiveAuthRequiredError(
                    "Apple requires a 2FA code. Not retrying until `uv run mycloud devices` "
                    "is run at the console."
                )
            _session_files.reload()
            _disk_session_when_2fa_demanded = None
        try:
            _api = _authenticate()
        except InteractiveAuthRequiredError:
            _disk_session_when_2fa_demanded = _session_files.disk_snapshot()
            raise
    return _api


def _discard_api() -> None:
    """Drop the cached session, stopping the refresh thread that pins it alive.

    `FindMyiPhoneServiceManager` runs a daemon thread holding a reference back
    to the manager, so dropping the last reference is not enough to collect it
    -- the monitor has to be told to stop. pyicloud's own session reset skips
    this, which is why it is done by hand here.
    """
    global _api
    manager = getattr(_api, "_devices", None)
    if manager is not None:
        manager.stop_event.set()
    _api = None


def _to_location(raw: dict[str, Any]) -> Location:
    """Convert a pyicloud location payload, whose timestamp is epoch milliseconds."""
    return Location(
        latitude=raw["latitude"],
        longitude=raw["longitude"],
        seen_at=datetime.fromtimestamp(raw["timeStamp"] / 1000, tz=UTC),
    )


def _collect_devices(api: PyiCloudService) -> list[TrackedItem]:
    return [
        TrackedItem(
            id=str(device.data["id"]),
            name=device.name,
            kind=device.device_type,
            source="device",
            location=_to_location(device.location) if device.location else None,
        )
        for device in api.devices
    ]


def fetch_devices() -> list[TrackedItem]:
    """Return every Apple device on the account with its last known location.

    A cached session Apple has since expired surfaces as
    `PyiCloudAuthRequiredException`. That's worth one silent re-login here:
    the session is now long-lived, so without it a single expiry would wedge
    the poller until the process was restarted.
    """
    try:
        devices = _collect_devices(_get_api())
    except PyiCloudAuthRequiredException:
        _discard_api()
        devices = _collect_devices(_get_api())
    _session_files.maybe_flush()
    return devices
