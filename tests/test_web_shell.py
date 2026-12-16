"""Tests for the shell: the nav and the shared routes.

Everything here is what a page gets for free by extending base.html --
nothing in it should know about Find My beyond its entry in src/web/nav.py.
"""

import re

import src.core.db as core_db
import src.web.app as app_module
import src.web.tiles as tiles
from src.web.app import create_app


def _current_nav_link(body: str) -> str | None:
    """The href of the nav link marked `aria-current`, or None if none is."""
    match = re.search(r'href="([^"]+)"[^>]*aria-current="page"', body)
    return match.group(1) if match else None


def test_with_the_photo_drive_the_nav_links_the_photos_page(tmp_path, monkeypatch):
    monkeypatch.setattr(core_db, "DB_PATH", tmp_path / "findmy.db")
    body = create_app(start_poller=False, photos_dir=tmp_path).test_client().get("/findmy").data.decode()
    assert 'href="/photos"' in body


def test_without_the_photo_drive_there_is_no_photos_page(client):
    assert client.get("/photos").status_code == 404
    assert client.get("/api/photos/assets").status_code == 404
    assert 'href="/photos"' not in client.get("/findmy").data.decode()


def test_the_root_opens_the_first_page(client):
    """There is no landing page; Find My is the page every install has."""
    response = client.get("/")
    assert response.status_code == 302
    assert response.headers["Location"] == "/findmy"


def test_a_feature_page_marks_its_own_nav_entry(client):
    assert _current_nav_link(client.get("/findmy").data.decode()) == "/findmy"


def test_the_old_dashboard_url_still_reaches_the_page(client):
    """It was the only URL before the shell existed, so bookmarks point at it."""
    response = client.get("/dashboard")
    assert response.status_code == 301
    assert response.headers["Location"] == "/findmy"


def test_config_exposes_the_basemap_keys(client, monkeypatch):
    """Map keys are shell-wide: any page that draws a map reads them from here."""
    monkeypatch.setattr(app_module, "MAPTILER_API_KEY", "mt-key")
    monkeypatch.setattr(
        app_module, "offered_map_types", lambda: [{"type": "roadmap", "label": "Google Roadmap"}]
    )
    assert client.get("/api/config").get_json() == {
        "maptiler_key": "mt-key",
        "google_map_types": [{"type": "roadmap", "label": "Google Roadmap"}],
    }


def test_google_tile_route_proxies_bytes_and_content_type(client, monkeypatch):
    monkeypatch.setattr(tiles, "fetch_tile", lambda *_: (b"JPG", "image/jpeg"))
    response = client.get("/api/tiles/google/hybrid/5/1/2")
    assert response.status_code == 200
    assert response.data == b"JPG"
    assert response.headers["Content-Type"] == "image/jpeg"
    assert response.headers["Cache-Control"] == "public, max-age=2592000, immutable"


def test_google_tile_route_rejects_an_unknown_map_type(client, monkeypatch):
    def _unknown(*_):
        raise tiles.UnknownMapType("nope")

    monkeypatch.setattr(tiles, "fetch_tile", _unknown)
    assert client.get("/api/tiles/google/streetview/5/1/2").status_code == 404


def test_google_tile_route_reports_upstream_failure(client, monkeypatch):
    def _fail(*_):
        raise tiles.GoogleTilesError("boom")

    monkeypatch.setattr(tiles, "fetch_tile", _fail)
    assert client.get("/api/tiles/google/roadmap/5/1/2").status_code == 502
