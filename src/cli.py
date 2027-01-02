"""Single entry point for Find My lookups: `uv run mycloud <command>`.

Presentation lives here; src/devices.py and src/airtags.py just return
`list[TrackedItem]`, so every command shares the same sorting and output paths.
"""

import atexit
import logging
import signal
import sys
import threading
import time
from collections.abc import Callable

import typer
from app_core.db import migrate

from src.airtags import fetch_airtags
from src.airtags import has_cached_keys
from src.airtags import is_macos_14_plus
from src.airtags import load_trackers
from src.config import DB_PATH
from src.config import FLASK_PORT
from src.config import MIGRATIONS
from src.devices import fetch_devices
from src.errors import FindMyError
from src.tracking import SortKey
from src.tracking import TrackedItem
from src.tracking import items_to_json
from src.tracking import render_items
from src.tracking import sort_items

app = typer.Typer(help="Find My: locate iCloud devices and AirTags.", no_args_is_help=True)

_SortOption = typer.Option(SortKey.DISTANCE, "--sort", help="Order results by this field.")
_JsonOption = typer.Option(False, "--json", help="Emit JSON instead of a table.")
_RefreshOption = typer.Option(
    False, "--refresh-keys", help="Re-read tracker keys from the Keychain, e.g. after pairing one."
)


def _report(fetch: Callable[[], list[TrackedItem]], title: str, sort: SortKey, as_json: bool) -> None:
    """Time a fetch, then print its items as JSON or a table."""
    started = time.perf_counter()
    items = sort_items(fetch(), sort)
    elapsed = time.perf_counter() - started

    if as_json:
        typer.echo(items_to_json(items))
        return
    if not items:
        typer.secho(f"No {title.lower()} found.", fg=typer.colors.YELLOW)
        return
    render_items(items, title=title, elapsed_seconds=elapsed)


@app.command("devices")
def devices_command(sort: SortKey = _SortOption, as_json: bool = _JsonOption) -> None:
    """Locate Apple devices signed into iCloud (iPhones, iPads, Macs, AirPods)."""
    _report(fetch_devices, title="Apple devices", sort=sort, as_json=as_json)


@app.command("airtags")
def airtags_command(
    sort: SortKey = _SortOption,
    as_json: bool = _JsonOption,
    refresh_keys: bool = _RefreshOption,
) -> None:
    """Locate AirTags and other Find My network trackers paired to this Mac."""
    _prepare_keychain_access(refresh_keys)
    _report(lambda: fetch_airtags(refresh_keys), title="AirTags", sort=sort, as_json=as_json)


@app.command("all")
def all_command(
    sort: SortKey = _SortOption,
    as_json: bool = _JsonOption,
    refresh_keys: bool = _RefreshOption,
) -> None:
    """Locate everything: devices and trackers in one table."""
    _prepare_keychain_access(refresh_keys)
    _report(
        lambda: fetch_devices() + fetch_airtags(refresh_keys),
        title="Find My items",
        sort=sort,
        as_json=as_json,
    )


@app.command("serve")
def serve_command(
    host: str = typer.Option("127.0.0.1", "--host", help="Interface to bind the API to."),
    port: int = typer.Option(FLASK_PORT, "--port", help="Port to bind the API to."),
    poll: bool = typer.Option(
        True,
        "--poll/--no-poll",
        help="Run the fetch loop in-process. Use --no-poll when `mycloud poll` runs separately.",
    ),
) -> None:
    """Serve the web UI (dashboard plus its API) on this host.

    By default this also runs the fetch loop in-process, which is what you want
    on a single machine. Deployments that run more than one web worker should
    pass --no-poll and run `mycloud poll` as its own service, so exactly one
    process writes to the database.
    """
    # Imported here, not at module scope, so plain lookups (`mycloud devices`)
    # don't pay to import Flask and wire up telemetry.
    from src.app import create_app
    from src.google_tiles import is_configured
    from src.google_tiles import prune_tile_cache
    from src.metrics import configure_spyglass_logging
    from src.poller import start_background_poller

    configure_spyglass_logging()
    _exit_cleanly_on_sigterm()
    migrate(DB_PATH, MIGRATIONS)
    if is_configured():
        prune_tile_cache()
    if poll:
        atexit.register(start_background_poller().set)
    create_app().run(host=host, port=port)


@app.command("poll")
def poll_command() -> None:
    """Run only the background fetch loop, writing to the shared database.

    The counterpart to `mycloud serve --no-poll`. Needs a warm .icloud_session/,
    so run `mycloud airtags` once at the console first.
    """
    from src.metrics import configure_spyglass_logging
    from src.poller import poller_state
    from src.poller import run_forever

    configure_spyglass_logging()
    _exit_cleanly_on_sigterm()
    migrate(DB_PATH, MIGRATIONS)
    stop_event = threading.Event()
    try:
        run_forever(stop_event, poller_state)
    except KeyboardInterrupt:
        stop_event.set()


@app.command("refresh-keys")
def refresh_keys_command() -> None:
    """Re-read tracker keys from the Keychain without locating anything."""
    _prepare_keychain_access(refresh_keys=True)
    trackers = load_trackers(refresh_keys=True)
    typer.secho(f"Cached keys for {len(trackers)} trackers.", fg=typer.colors.GREEN)


def _exit_cleanly_on_sigterm() -> None:
    """Turn systemd's SIGTERM into a normal exit, so atexit handlers flush RAM session files to disk."""
    signal.signal(signal.SIGTERM, lambda _signum, _frame: sys.exit(0))


def _prepare_keychain_access(refresh_keys: bool) -> None:
    """Warn that the Keychain is about to be read, or exit if this host can't.

    Raises:
        typer.Exit: If keys have to come from the Keychain but this isn't macOS 14+.
    """
    if not refresh_keys and has_cached_keys():
        return

    if not is_macos_14_plus():
        typer.secho(
            "Tracker key operations require macOS 14+. "
            "Run this command on the Mac, then copy .icloud_session/ and trackers.json here.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    typer.echo("Reading tracker keys from this Mac's Find My data (may prompt for Keychain access)...")


def main() -> None:
    # findmy logs a line per accessory missing optional local records, which is
    # normal for trackers that haven't reported in a while, and only noise here.
    logging.getLogger("findmy").setLevel(logging.ERROR)
    try:
        app()
    except FindMyError as error:
        # The one place domain errors become console output and an exit code;
        # see src/errors.py for why the fetch layer doesn't do this itself.
        typer.secho(str(error), fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from error


if __name__ == "__main__":
    main()
