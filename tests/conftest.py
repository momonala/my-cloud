"""Shared fixtures and builders for the test suite.

`make_item`/`make_location` were duplicated verbatim in test_api.py and
test_db.py; they live here so the domain shape is described once. `make_item`
takes a whole `Location` rather than loose coordinates, so a half-specified
position (a latitude with no longitude) can't be expressed at all.
"""

from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

import src.core.db as core_db
import src.findmy.db as db
import src.findmy.push as push
from src.findmy.tracking import Location
from src.findmy.tracking import TrackedItem
from src.web.app import create_app

# Fixed so that anything deriving an age or ordering from it is deterministic.
NOW = datetime(2026, 8, 12, 12, 0, tzinfo=UTC)


def make_location(latitude: float, longitude: float, seen_at: datetime = NOW) -> Location:
    return Location(latitude=latitude, longitude=longitude, seen_at=seen_at)


def make_item(
    item_id: str,
    location: Location | None = None,
    *,
    kind: str = "AirTag",
    source: str = "item",
) -> TrackedItem:
    return TrackedItem(
        id=item_id,
        name=f"Item {item_id}",
        kind=kind,
        source=source,
        location=location,
    )


def minutes_later(minutes: int) -> datetime:
    """A timestamp `minutes` after NOW, for building movement sequences."""
    return NOW + timedelta(minutes=minutes)


@pytest.fixture(autouse=True)
def relayed(monkeypatch) -> list[dict]:
    """Every payload sent to Service Monitor's relay, which no test may really reach."""
    payloads: list[dict] = []

    class Accepted:
        def raise_for_status(self) -> None: ...

    def _post(url, *, json, timeout):
        assert url == "http://localhost:5001/api/alert"
        payloads.append(json)
        return Accepted()

    monkeypatch.setattr(push.requests, "post", _post)
    return payloads


@pytest.fixture
def conn(tmp_path):
    """An open connection to a freshly initialised temp database."""
    db_path = tmp_path / "findmy.db"
    core_db.init_db(db_path)
    connection = core_db.get_connection(db_path)
    yield connection
    connection.close()


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A Flask test client backed by a temp DB, with no background poller."""
    monkeypatch.setattr(core_db, "DB_PATH", tmp_path / "findmy.db")
    app = create_app(start_poller=False)
    return app.test_client()


@pytest.fixture
def seed(client):
    """Write items straight to the client's database, bypassing Apple."""

    def _seed(*items: TrackedItem) -> None:
        with core_db.connection() as connection:
            db.record_fetch(connection, list(items))

    return _seed
