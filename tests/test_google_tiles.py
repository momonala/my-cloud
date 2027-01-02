"""Tests for the map tiles: one session per map type, and tiles kept on disk."""

import threading
import time

import httpx
import pytest
from joblib import Memory

from src import google_tiles
from src.google_tiles import GoogleTilesError
from src.google_tiles import UnknownMapType
from src.google_tiles import fetch_tile
from src.google_tiles import session_token


@pytest.fixture(autouse=True)
def _isolated_caches(tmp_path, monkeypatch):
    monkeypatch.setattr(google_tiles, "GOOGLE_MAPS_API_KEY", "key-1")
    monkeypatch.setattr(google_tiles, "_sessions", {})
    memory = Memory(tmp_path / "tiles", verbose=0)
    monkeypatch.setattr(google_tiles, "_cached_download", memory.cache(google_tiles._download_tile))


def _session(token: str = "sess-1", *, expires_in: float = 3600.0) -> httpx.Response:
    return httpx.Response(200, json={"session": token, "expiry": str(time.time() + expires_in)})


def _tile(body: bytes, content_type: str = "image/png") -> httpx.Response:
    return httpx.Response(200, content=body, headers={"Content-Type": content_type})


def test_each_map_type_gets_one_session_which_is_reused(network):
    network.replies = [_session("road"), _session("sat")]
    assert [session_token(name) for name in ("roadmap", "satellite", "roadmap")] == ["road", "sat", "road"]
    assert [body["mapType"] for body in network.bodies] == [
        "roadmap",
        "satellite",
    ]


def test_session_token_is_reminted_near_expiry(network):
    # Inside _EXPIRY_MARGIN_S of expiry, so still valid to Google but due here.
    network.replies = [_session("old", expires_in=60), _session("new")]
    assert [session_token("roadmap"), session_token("roadmap")] == ["old", "new"]


def test_concurrent_callers_mint_one_session_between_them(network, monkeypatch):
    def _slow_mint(_, request):
        time.sleep(0.05)
        network.requests.append(request)
        return _session()

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _slow_mint)
    tokens: list[str] = []
    threads = [threading.Thread(target=lambda: tokens.append(session_token("roadmap"))) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert tokens == ["sess-1"] * 8
    assert len(network.requests) == 1


def test_offered_map_types_depend_on_a_configured_key(monkeypatch):
    assert [entry["type"] for entry in google_tiles.offered_map_types()] == [
        "roadmap",
        "hybrid",
        "satellite",
        "terrain",
    ]
    monkeypatch.setattr(google_tiles, "GOOGLE_MAPS_API_KEY", "")
    assert google_tiles.offered_map_types() == []
    with pytest.raises(GoogleTilesError, match="not set"):
        session_token("roadmap")


def test_unknown_map_type_is_rejected():
    with pytest.raises(UnknownMapType, match="Unknown Google map type"):
        session_token("streetview")


def test_malformed_session_payload_raises_a_google_tiles_error(network):
    network.replies = [httpx.Response(200, json={"sessionToken": "x"})]
    with pytest.raises(GoogleTilesError, match="unusable payload"):
        session_token("roadmap")


def test_a_tile_keeps_its_content_type_and_is_downloaded_once(network):
    network.replies = [_session(), _tile(b"JPG", "image/jpeg")]
    assert fetch_tile("hybrid", 5, 1, 2) == (b"JPG", "image/jpeg")
    assert fetch_tile("hybrid", 5, 1, 2) == (b"JPG", "image/jpeg")
    _, download = network.requests
    assert download.url.path == "/v1/2dtiles/5/1/2"
    assert dict(download.url.params) == {"session": "sess-1", "key": "key-1"}


def test_a_failed_tile_is_neither_retried_nor_cached(network):
    network.replies = [_session(), httpx.Response(500), _tile(b"PNG")]
    with pytest.raises(GoogleTilesError, match="500"):
        fetch_tile("roadmap", 5, 1, 2)
    assert len(network.requests) == 2
    assert fetch_tile("roadmap", 5, 1, 2)[0] == b"PNG"


def test_rejected_session_is_reminted_and_the_tile_retried(network):
    network.replies = [_session("stale"), httpx.Response(401), _session("fresh"), _tile(b"PNG")]
    assert fetch_tile("roadmap", 5, 1, 2)[0] == b"PNG"
    assert network.requests[-1].url.params["session"] == "fresh"


def test_fetch_tile_gives_up_after_one_remint(network):
    network.replies = [_session("stale"), httpx.Response(403), _session("fresh"), httpx.Response(403)]
    with pytest.raises(GoogleTilesError, match="403"):
        fetch_tile("roadmap", 5, 1, 2)
    assert len(network.requests) == 4
