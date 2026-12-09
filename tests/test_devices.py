"""Tests for src/findmy/devices.py: when the poller may attempt an iCloud login."""

import os

import pytest

import src.findmy.devices as devices
from src.core.errors import InteractiveAuthRequiredError
from src.core.ram_files import RamMirror


class _FakeICloud:
    logins = 0

    def __init__(self, *_args, **_kwargs) -> None:
        type(self).logins += 1
        self.requires_2fa = True
        self.devices = []


@pytest.fixture
def session_files(tmp_path, monkeypatch):
    disk = tmp_path / "disk"
    disk.mkdir()
    (disk / "me.session").write_text("expired")
    mirror = RamMirror(disk, "pyicloud", ("*.session",), ram_root=tmp_path / "run")
    _FakeICloud.logins = 0
    monkeypatch.setattr(devices, "_session_files", mirror)
    monkeypatch.setattr(devices, "SESSION_DIR", disk)
    monkeypatch.setattr(devices, "_api", None)
    monkeypatch.setattr(devices, "_disk_session_when_2fa_demanded", None)
    monkeypatch.setattr(devices, "require_credentials", lambda: ("me", "pw"))
    monkeypatch.setattr(devices, "PyiCloudService", _FakeICloud)
    monkeypatch.setattr(devices.sys.stdin, "isatty", lambda: False)
    return mirror


def test_no_login_is_retried_after_a_2fa_demand_until_the_disk_session_changes(session_files):
    for _ in range(3):
        with pytest.raises(InteractiveAuthRequiredError):
            devices.fetch_devices()
    assert _FakeICloud.logins == 1

    fresh = session_files.disk_dir / "me.session"
    fresh.write_text("from a console login")
    os.utime(fresh, (1, 1))

    with pytest.raises(InteractiveAuthRequiredError):
        devices.fetch_devices()
    assert _FakeICloud.logins == 2
    assert (session_files.dir / "me.session").read_text() == "from a console login"
