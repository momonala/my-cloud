"""Shared fixtures and builders."""

import json
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import httpx
import pytest
from app_core.db import migrate

from src import db
from src.app import create_app
from src.config import MIGRATIONS
from src.locations import record_fetch
from src.tracking import Location
from src.tracking import TrackedItem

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
def empty_db(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "findmy.db")
    migrate(tmp_path / "findmy.db", MIGRATIONS)


class Network:
    """Answers each HTTP request with the next of `replies`: a response, an error to raise, or else a 200."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.replies: list[httpx.Response | Exception] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0) if self.replies else httpx.Response(200)
        if isinstance(reply, Exception):
            raise reply
        return reply

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(request.content) for request in self.requests]


@pytest.fixture(autouse=True)
def network(monkeypatch) -> Network:
    network = Network()
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, request: network.handle(request))
    return network


@pytest.fixture
def conn():
    with db.db_connection() as connection:
        yield connection


@pytest.fixture
def client():
    return create_app().test_client()


@pytest.fixture
def seed():
    """Write items straight to the database, bypassing Apple."""

    def _seed(*items: TrackedItem) -> None:
        with db.db_connection() as connection:
            record_fetch(connection, list(items))

    return _seed
