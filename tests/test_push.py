"""Tests for src/findmy/push.py: what the phone shows, what a tap opens, and failures."""

import pytest
import requests

import src.findmy.push as push


def _alert(**overrides) -> dict:
    return {
        "device_id": "a/b+c=",
        "device_name": "Bike",
        "device_icon": None,
        "threshold_m": 100.0,
        "anchor_lat": None,
        "anchor_name": None,
    } | overrides


def test_movement_alert_names_the_item_and_opens_it(relayed):
    push.send_movement_alert(_alert(device_icon="🚲"), 250.4)

    assert relayed == [{"message": "🚲 Bike\nMoved 250 m", "app": "find-my", "item": "a/b+c="}]


@pytest.mark.parametrize(
    ("anchor", "place"),
    [
        ({}, "home"),
        ({"anchor_lat": 52.5}, "a saved point"),
        ({"anchor_lat": 52.5, "anchor_name": "Work"}, "Work"),
    ],
    ids=["home", "unnamed-saved-point", "named-saved-point"],
)
def test_radius_alerts_name_the_point_they_measure_from(relayed, anchor, place):
    push.send_enter_alert(_alert(**anchor))
    push.send_exit_alert(_alert(**anchor))

    assert [payload["message"] for payload in relayed] == [
        f"Bike\nWithin 100 m of {place}",
        f"Bike\nMore than 100 m from {place}",
    ]


def _refused(*_args, **_kwargs):
    raise requests.ConnectionError("refused")


def _bad_gateway(*_args, **_kwargs):
    response = requests.Response()
    response.status_code = 502
    return response


@pytest.mark.parametrize("post", [_refused, _bad_gateway])
def test_an_alert_the_relay_did_not_take_raises(monkeypatch, post):
    monkeypatch.setattr(push.requests, "post", post)

    with pytest.raises(push.PushError):
        push.send_enter_alert(_alert())
