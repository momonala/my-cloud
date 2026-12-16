"""The pyicloud adapter: downloads, lookups by id, and signing in, against fakes of pyicloud's objects."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import requests
from pyicloud.exceptions import PyiCloudFailedLoginException

from src.core.errors import InteractiveAuthRequiredError
from src.core.errors import LoginFailedError
from src.photos import icloud_source
from src.photos.icloud_source import LIBRARY_ALBUM
from src.photos.icloud_source import AssetNotFound
from src.photos.icloud_source import DownloadError
from src.photos.icloud_source import download_resource
from src.photos.icloud_source import fetch_asset

SIGNED_URL = "https://cvws.icloud-content.com/B/secret-signature/IMG_1.HEIC"


class FailingResponse:
    """A streamed response that fails the way `requests` does, URL in the message."""

    def __init__(self, failure: Exception, *, mid_stream: bool) -> None:
        self.failure = failure
        self.mid_stream = mid_stream

    def __enter__(self) -> "FailingResponse":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def raise_for_status(self) -> None:
        if not self.mid_stream:
            raise self.failure

    def iter_content(self, chunk_size: int) -> Any:
        yield b"partial bytes"
        raise self.failure


@dataclass
class DownloadApi:
    response: FailingResponse

    @property
    def session(self) -> "DownloadApi":
        return self

    def get(self, url: str, **_: Any) -> FailingResponse:
        return self.response


@dataclass
class DownloadAsset:
    url: str | None
    filename: str = "IMG_1.HEIC"

    def download_url(self, version: str) -> str | None:
        return self.url


def http_error() -> requests.HTTPError:
    response = requests.Response()
    response.status_code = 410
    return requests.HTTPError(f"410 Client Error: Gone for url: {SIGNED_URL}", response=response)


@pytest.mark.parametrize(
    ("failure", "mid_stream", "reported"),
    [
        (http_error(), False, "HTTP 410"),
        (requests.ConnectionError(f"Connection reset for url: {SIGNED_URL}"), True, "ConnectionError"),
    ],
    ids=["http_status", "reset_mid_stream"],
)
def test_a_failed_download_leaves_nothing_behind_and_keeps_the_signed_url_out_of_the_error(
    tmp_path: Path, failure: Exception, mid_stream: bool, reported: str
) -> None:
    destination = tmp_path / "IMG_1.HEIC"
    api = DownloadApi(FailingResponse(failure, mid_stream=mid_stream))

    with pytest.raises(DownloadError) as raised:
        download_resource(api, DownloadAsset(SIGNED_URL), destination, version="original")

    assert str(raised.value) == f"IMG_1.HEIC: {reported}"
    assert list(tmp_path.iterdir()) == []


class Record(dict):
    """A raw CloudKit record: pyicloud's field reader takes a dict, the lookup reads `recordType`."""

    def __init__(self, record_type: str, **fields: Any) -> None:
        super().__init__(fields={name: {"value": value} for name, value in fields.items()})
        self.recordType = record_type


@dataclass
class LookupApi:
    """Answers record lookups by name, the way CloudKit's private zone does."""

    records: dict[str, list[Record]]

    @property
    def photos(self) -> "LookupApi":
        return self

    @property
    def _private_client(self) -> "LookupApi":
        return self

    @property
    def albums(self) -> dict[str, Any]:
        library = type("Library", (), {"zone_id": {"zoneName": "PrimarySync"}, "service": None})
        return {LIBRARY_ALBUM: type("Album", (), {"_library": library})}

    def lookup(self, record_names: list[str], zone_id: Any) -> Any:
        [name] = record_names
        return type("Response", (), {"records": self.records.get(name, [])})


def test_an_asset_is_looked_up_by_id_through_its_master_record() -> None:
    master = Record("CPLMaster")
    api = LookupApi(
        {"asset-1": [Record("CPLAsset", masterRef={"recordName": "master-1"})], "master-1": [master]}
    )

    assert fetch_asset(api, "asset-1")._master_record is master


@pytest.mark.parametrize(
    "records",
    [{}, {"asset-1": [Record("CPLAsset")]}],
    ids=["no_asset_record", "no_master_reference"],
)
def test_an_id_icloud_cannot_resolve_is_not_found(records: dict[str, list[Record]]) -> None:
    with pytest.raises(AssetNotFound):
        fetch_asset(LookupApi(records), "asset-1")


@pytest.mark.parametrize(
    ("service", "expected"),
    [
        (PyiCloudFailedLoginException("bad password"), LoginFailedError),
        (type("Service", (), {"requires_2fa": True}), InteractiveAuthRequiredError),
    ],
    ids=["login_refused", "wants_2fa"],
)
def test_signing_in_never_prompts_and_reports_why_it_could_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: Any, expected: type[Exception]
) -> None:
    """The gallery's prune runs on a worker thread, where a 2FA prompt would hang forever."""

    def build(*_: Any, **__: Any) -> Any:
        if isinstance(service, Exception):
            raise service
        return service()

    monkeypatch.setattr(icloud_source, "require_credentials", lambda: ("me@example.com", "secret"))
    monkeypatch.setattr(icloud_source, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(icloud_source, "PyiCloudService", build)

    with pytest.raises(expected):
        icloud_source.authenticate()
