"""Tests for src/poller.py.

The poller is the piece that runs unattended, so the behaviour worth pinning is
what it does when Apple fetches fail: keep the last known data, back off, and
escalate the log level once the failure looks persistent rather than transient.
"""

import logging
import threading
from datetime import UTC
from datetime import datetime

import pytest

import src.findmy_routes as findmy_routes
import src.poller as poller
from src.db import db_connection
from src.errors import MissingCredentialsError
from src.locations import latest_location_for
from tests.conftest import make_item
from tests.conftest import make_location

T0 = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
T1 = datetime(2030, 1, 1, 12, 1, tzinfo=UTC)


def failed_state(failures: int) -> poller.PollerState:
    state = poller.PollerState()
    for _ in range(failures):
        state.record_failure()
    return state


class FakeMetrics:
    def __init__(self) -> None:
        self.gauges: list[tuple[str, int]] = []
        self.increments: list[str] = []

    def gauge(self, name: str, value: int) -> None:
        self.gauges.append((name, value))

    def increment(self, name: str) -> None:
        self.increments.append(name)


class FixedClock:
    @staticmethod
    def now(tz):
        assert tz is UTC
        return T1


def test_failure_becomes_persistent_exactly_at_the_threshold():
    state = poller.PollerState()
    state.record_poll(T0)

    assert state.record_failure() == (poller.PollerPhase.FAILING, 1)
    assert state.record_failure() == (poller.PollerPhase.FAILING, 2)
    assert state.record_failure() == (poller.PollerPhase.PERSISTENTLY_FAILING, 3)
    assert state.record_failure() == (poller.PollerPhase.PERSISTENTLY_FAILING, 4)
    assert state.last_success_at == T0


@pytest.mark.parametrize(
    ("failures", "expected"),
    [(0, 60), (1, 120), (2, 240), (3, 480), (4, 900), (50, 900)],
)
def test_backoff_doubles_per_failure_up_to_the_cap(failures, expected):
    assert failed_state(failures).backoff_seconds() == expected


def test_poll_once_records_fetched_items(monkeypatch):
    monkeypatch.setattr(poller, "fetch_devices", lambda: [make_item("tag-1", make_location(52.5, 13.4))])
    monkeypatch.setattr(poller, "fetch_airtags", lambda: [])

    poller._poll_once()

    with db_connection() as conn:
        assert latest_location_for(conn, "tag-1")["latitude"] == 52.5


def test_poll_once_evaluates_alerts_at_a_utc_aware_now(monkeypatch):
    monkeypatch.setattr(poller, "fetch_devices", lambda: [make_item("tag-1", make_location(52.5, 13.4))])
    monkeypatch.setattr(poller, "fetch_airtags", lambda: [])
    received = []
    monkeypatch.setattr(poller, "check_alerts", lambda _conn, _moved_device_ids, now: received.append(now))

    poller._poll_once()

    assert len(received) == 1
    assert received[0].tzinfo == UTC


def test_run_forever_records_when_a_cycle_succeeded(monkeypatch):
    state = failed_state(2)
    stop_event = threading.Event()
    monkeypatch.setattr(poller, "_poll_once", stop_event.set)
    monkeypatch.setattr(poller, "datetime", FixedClock)
    fake_metrics = FakeMetrics()
    monkeypatch.setattr(poller, "metrics", fake_metrics)
    waits = []
    monkeypatch.setattr(stop_event, "wait", waits.append)

    poller.run_forever(stop_event, state)

    assert state.last_success_at == T1
    assert waits == [poller.POLL_INTERVAL_SECONDS]
    assert fake_metrics.gauges == [("consecutive_failures", 0)]


def test_run_forever_survives_failures_backs_off_and_escalates_at_the_threshold(monkeypatch, caplog):
    stop_event = threading.Event()
    calls = []

    def failing_poll():
        calls.append(1)
        if len(calls) >= 4:
            stop_event.set()
        raise MissingCredentialsError("no credentials")

    monkeypatch.setattr(poller, "_poll_once", failing_poll)
    waits = []
    monkeypatch.setattr(stop_event, "wait", waits.append)

    with caplog.at_level(logging.WARNING, logger=poller.logger.name):
        poller.run_forever(stop_event, poller.PollerState())

    assert waits == [120, 240, 480, 900]

    assert [record.levelno for record in caplog.records] == [
        logging.WARNING,
        logging.WARNING,
        logging.ERROR,
        logging.ERROR,
    ]
    assert "failed 3 times in a row" in caplog.records[2].getMessage()


def test_the_background_thread_and_the_status_route_share_one_state(monkeypatch):
    started = []

    class RecordingThread:
        def __init__(self, target, args, daemon):
            started.append((target, args, daemon))

        def start(self):
            pass

    monkeypatch.setattr(poller.threading, "Thread", RecordingThread)

    stop_event = poller.start_background_poller()

    assert started == [(poller.run_forever, (stop_event, poller.poller_state), True)]
    assert findmy_routes.poller_state is poller.poller_state
