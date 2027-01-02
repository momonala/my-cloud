"""The Find My API: locations, history and alerts, as the poller last stored them."""

import sqlite3

from app_core.web import parse_body
from flask import Blueprint
from flask import abort
from flask import jsonify
from flask import request
from flask.typing import ResponseReturnValue

from src.auth import require_write_token
from src.config import HOME_LATITUDE
from src.config import HOME_LONGITUDE
from src.db import db_connection
from src.findmy_schemas import AlertChange
from src.findmy_schemas import Anchor
from src.findmy_schemas import IconChange
from src.findmy_schemas import NewAlert
from src.findmy_schemas import serialize_alert
from src.findmy_schemas import serialize_fix
from src.findmy_schemas import serialize_location
from src.locations import all_latest_locations
from src.locations import create_alert
from src.locations import get_alert
from src.locations import history_for
from src.locations import last_updated
from src.locations import latest_location_for
from src.locations import list_alerts
from src.locations import remove_alert
from src.locations import set_device_icon
from src.locations import update_alert
from src.poller import poller_state

findmy = Blueprint("findmy_api", __name__, url_prefix="/api/findmy")


@findmy.get("/config")
def get_config() -> ResponseReturnValue:
    """This feature's own settings. Map types come from the shell's /api/config."""
    return jsonify({"home_latitude": HOME_LATITUDE, "home_longitude": HOME_LONGITUDE})


@findmy.get("/status")
def get_status() -> ResponseReturnValue:
    last_success_at = poller_state.last_success_at
    if last_success_at is None:
        with db_connection() as conn:
            return jsonify({"last_updated": last_updated(conn)})
    return jsonify({"last_updated": last_success_at.isoformat()})


@findmy.get("/locations")
def list_locations() -> ResponseReturnValue:
    with db_connection() as conn:
        rows = all_latest_locations(conn)
    return jsonify([serialize_location(row) for row in rows])


@findmy.get("/locations/<path:device_id>")
def get_location(device_id: str) -> ResponseReturnValue:
    with db_connection() as conn:
        row = latest_location_for(conn, device_id)
    if row is None:
        abort(404)
    return jsonify(serialize_location(row))


@findmy.put("/locations/<path:device_id>/icon")
def put_icon(device_id: str) -> ResponseReturnValue:
    require_write_token()
    emoji = parse_body(IconChange).emoji
    with db_connection() as conn:
        if not set_device_icon(conn, device_id, emoji):
            abort(404)
        # Re-read so the response goes through the same serializer as GET.
        # Non-None: set_device_icon just confirmed the device exists, and
        # nothing else can delete it out from under this same connection.
        row = latest_location_for(conn, device_id)
        assert row is not None
    return jsonify(serialize_location(row))


@findmy.get("/locations/<path:device_id>/history")
def get_history(device_id: str) -> ResponseReturnValue:
    since = request.args.get("since")
    limit = request.args.get("limit", type=int)
    with db_connection() as conn:
        rows = history_for(conn, device_id, since=since, limit=limit)
    if rows is None:
        abort(404)
    return jsonify([serialize_fix(row) for row in rows])


@findmy.get("/alerts")
def get_alerts() -> ResponseReturnValue:
    with db_connection() as conn:
        rows = list_alerts(conn)
    return jsonify([serialize_alert(row) for row in rows])


@findmy.post("/alerts")
def post_alert() -> ResponseReturnValue:
    require_write_token()
    fields = parse_body(NewAlert)
    device_id = fields.device_id
    anchor_lat = anchor_lon = None
    with db_connection() as conn:
        if fields.anchor is Anchor.CURRENT:
            location = latest_location_for(conn, device_id)
            if location is None:
                abort(404, description=f"Unknown device_id: {device_id!r}.")
            anchor_lat, anchor_lon = _current_fix(location)

        alert_id = create_alert(
            conn,
            device_id,
            fields.alert_type,
            fields.threshold_m,
            anchor_lat=anchor_lat,
            anchor_lon=anchor_lon,
            anchor_name=fields.anchor_name,
        )
        if alert_id is None:
            abort(404, description=f"Unknown device_id: {device_id!r}.")
        row = get_alert(conn, alert_id)
        assert row is not None
    return jsonify(serialize_alert(row)), 201


@findmy.put("/alerts/<int:alert_id>")
def put_alert(alert_id: int) -> ResponseReturnValue:
    require_write_token()
    fields = parse_body(AlertChange)
    with db_connection() as conn:
        existing = get_alert(conn, alert_id)
        if existing is None:
            abort(404)

        anchor_lat = anchor_lon = None
        if fields.anchor is Anchor.CURRENT:
            anchor_lat, anchor_lon = _current_fix(latest_location_for(conn, existing["device_id"]))
        elif fields.anchor is Anchor.SAVED:
            if existing["anchor_lat"] is None:
                abort(400, description="Cannot keep the saved point: this alert is measured from home.")
            anchor_lat, anchor_lon = existing["anchor_lat"], existing["anchor_lon"]

        updated = update_alert(
            conn,
            alert_id,
            fields.alert_type,
            fields.threshold_m,
            anchor_lat=anchor_lat,
            anchor_lon=anchor_lon,
            anchor_name=fields.anchor_name,
        )
        if not updated:
            abort(404)
        row = get_alert(conn, alert_id)
        assert row is not None
    return jsonify(serialize_alert(row))


def _current_fix(location: sqlite3.Row | None) -> tuple[float, float]:
    if location is None or location["latitude"] is None:
        abort(400, description="Cannot anchor to current location: device has no fix yet.")
    return location["latitude"], location["longitude"]


@findmy.delete("/alerts/<int:alert_id>")
def delete_alert(alert_id: int) -> ResponseReturnValue:
    require_write_token()
    with db_connection() as conn:
        if not remove_alert(conn, alert_id):
            abort(404)
    return "", 204
