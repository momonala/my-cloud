"""Tests for src/findmy/airtags.py's tracker key cache, alignment, and VM recycling.

The master keys in `.icloud_session/trackers.json` cannot be regenerated on a
non-macOS host, so what is pinned here is that nothing on the poll path writes
that file, that the one path which does cannot leave a partial file behind, and
that the alignment cache round-trips through the database.

The Anisette provider is stubbed -- the real one is an emulated ARM VM needing a
provisioned session -- so the assertions are about when a new one is built and
that the old one becomes unreachable.
"""

import json
import os
import sqlite3
import stat
from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest

import src.core.db as core_db
import src.findmy.airtags as airtags

PAIRED_AT = datetime(2026, 8, 1, tzinfo=UTC)


def make_accessory(identifier: str = "ID-1", master_key: bytes = b"\x01" * 28):
    """A real FindMyAccessory -- the alignment logic reads upstream's own fields."""
    return airtags.FindMyAccessory(
        master_key=master_key,
        skn=b"\x02" * 32,
        sks=b"\x03" * 32,
        paired_at=PAIRED_AT,
        name=f"Tag {identifier}",
        model="AirTag",
        identifier=identifier,
    )


@pytest.fixture
def session_dir(tmp_path, monkeypatch):
    """Point the tracker cache and the database at temp locations."""
    monkeypatch.setattr(airtags, "_TRACKERS_FILE", tmp_path / "trackers.json")
    monkeypatch.setattr(core_db, "DB_PATH", tmp_path / "findmy.db")
    core_db.init_db()
    return tmp_path


# --------------------------------------------------------------- key cache ----


def test_a_failed_save_leaves_the_previous_keys_intact(session_dir, monkeypatch):
    """A crash mid-write must not destroy keys a Linux host cannot regenerate."""
    airtags._save_trackers([make_accessory("ID-original")])
    original = airtags._TRACKERS_FILE.read_text()

    def _explode(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(airtags.json, "dumps", _explode)
    with pytest.raises(OSError, match="disk full"):
        airtags._save_trackers([make_accessory("ID-replacement")])

    assert airtags._TRACKERS_FILE.read_text() == original
    assert stat.S_IMODE(airtags._TRACKERS_FILE.stat().st_mode) == 0o400
    assert [p.name for p in session_dir.iterdir() if "tmp" in p.name] == []


def test_a_read_only_cache_can_still_be_refreshed(session_dir):
    """0o400 must not wedge --refresh-keys: the rename needs the directory, not the file."""
    airtags._save_trackers([make_accessory("ID-old")])

    airtags._save_trackers([make_accessory("ID-new")])

    assert "ID-new" in airtags._TRACKERS_FILE.read_text()
    assert stat.S_IMODE(airtags._TRACKERS_FILE.stat().st_mode) == 0o400


def test_loading_the_cache_never_writes_it(session_dir):
    """The poll path reads keys and must not touch the file, mode or mtime."""
    airtags._save_trackers([make_accessory()])
    before = airtags._TRACKERS_FILE.stat()
    os.utime(airtags._TRACKERS_FILE, (0, 0))  # an old mtime, so any rewrite shows

    trackers = airtags.load_trackers()
    airtags._persist_alignment(trackers)

    after = airtags._TRACKERS_FILE.stat()
    assert after.st_mtime == 0
    assert stat.S_IMODE(after.st_mode) == stat.S_IMODE(before.st_mode)


# --------------------------------------------------------------- alignment ----


def test_alignment_round_trips_through_the_database_per_tracker(session_dir):
    first, second = make_accessory("ID-1"), make_accessory("ID-2", b"\x09" * 28)
    first.update_alignment(datetime(2026, 8, 20, tzinfo=UTC), 100)
    second.update_alignment(datetime(2026, 8, 21, tzinfo=UTC), 200)
    airtags._persist_alignment([first, second])

    restored = [make_accessory("ID-1"), make_accessory("ID-2", b"\x09" * 28)]
    airtags._apply_alignment(restored)

    assert [(t._alignment_date, t._alignment_index) for t in restored] == [
        (datetime(2026, 8, 20, tzinfo=UTC), 100),
        (datetime(2026, 8, 21, tzinfo=UTC), 200),
    ]


def test_a_tracker_with_no_stored_alignment_is_left_alone(session_dir):
    """A newly paired tracker has no row; that must not raise or reset it."""
    tracker = make_accessory("ID-unseen")

    airtags._apply_alignment([tracker])

    assert tracker._alignment_index == 0
    assert tracker._alignment_date == PAIRED_AT


def test_a_lookup_survives_a_database_with_no_alignment_table(tmp_path, monkeypatch):
    """`mycloud airtags` and `mycloud all` never call init_db(), so the table can
    be absent -- the cache must degrade, not raise."""
    monkeypatch.setattr(airtags, "_TRACKERS_FILE", tmp_path / "trackers.json")
    monkeypatch.setattr(core_db, "DB_PATH", tmp_path / "unmigrated.db")
    airtags._save_trackers([make_accessory()])

    trackers = airtags.load_trackers()
    airtags._persist_alignment(trackers)

    assert [t.identifier for t in trackers] == ["ID-1"]
    assert trackers[0]._alignment_index == 0


def test_alignment_failures_are_logged_not_silent(session_dir, monkeypatch, caplog):
    def _broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(airtags, "load_tracker_alignment", _broken)
    with caplog.at_level("WARNING"):
        airtags._apply_alignment([make_accessory()])

    assert "Could not read tracker alignment" in caplog.text


# ----------------------------------------------------------- VM recycling ----


class _StubProvider:
    """Stands in for a LocalAnisetteProvider, serialed so rebuilds are visible.

    `_ani` stands in for the emulator VM the real provider builds lazily.
    """

    def __init__(self, serial: int) -> None:
        self.serial = serial
        self._ani = object()


def _stub_provider_factory(monkeypatch) -> list[int]:
    """Replace provider construction with a stub, returning one serial per build.

    Serials, not the providers themselves -- holding the objects would keep
    discarded ones alive and defeat the reachability test below.
    """
    built: list[int] = []

    def _build(_state, libs_path=None):  # noqa: ARG001 -- mirrors from_json's signature
        built.append(len(built))
        return _StubProvider(built[-1])

    monkeypatch.setattr(airtags.LocalAnisetteProvider, "from_json", _build)
    monkeypatch.setattr(airtags, "_anisette_provider", None)
    monkeypatch.setattr(airtags, "_anisette_uses", 0)
    return built


_STATE = {"anisette": {"type": "aniLocal", "prov_data": None}}


def test_provider_is_rebuilt_once_per_use_budget(monkeypatch):
    """Recycling the VM is what returns its JIT buffer to the OS; the counter resets
    on rebuild, so recycling stays periodic rather than happening on every call."""
    built = _stub_provider_factory(monkeypatch)

    first = airtags._get_anisette_provider(_STATE)
    for _ in range(airtags._ANISETTE_MAX_USES - 1):
        assert airtags._get_anisette_provider(_STATE) is first
    for _ in range(airtags._ANISETTE_MAX_USES):
        airtags._get_anisette_provider(_STATE)

    assert len(built) == 2

    airtags._get_anisette_provider(_STATE)
    assert len(built) == 3


def test_real_provider_still_has_the_attribute_the_fix_pokes():
    """The recycling path clears `LocalAnisetteProvider._ani` by name, and the stub
    above would survive an upstream rename -- so check the real class. Cheap and
    offline: its __init__ defers building the emulator.
    """
    provider = airtags.LocalAnisetteProvider(libs_path=airtags._ANISETTE_LIBS)

    assert hasattr(provider, "_ani")


def test_recycling_releases_the_vm_without_waiting_for_collection(monkeypatch):
    """Clearing `_ani` caps memory at one live VM: left to the collector,
    `Closable.__del__` resurrects the provider and holds its VM a cycle longer.
    """
    _stub_provider_factory(monkeypatch)

    for _ in range(airtags._ANISETTE_MAX_USES):
        outgoing = airtags._get_anisette_provider(_STATE)
    assert outgoing._ani is not None

    airtags._get_anisette_provider(_STATE)

    assert outgoing._ani is None


def test_dropped_provider_is_not_referenced_elsewhere(monkeypatch):
    """The rebuild only reclaims memory if the module held the last reference."""
    import gc
    import weakref

    _stub_provider_factory(monkeypatch)

    for _ in range(airtags._ANISETTE_MAX_USES):
        provider = airtags._get_anisette_provider(_STATE)
    witness = weakref.ref(provider)
    del provider

    airtags._get_anisette_provider(_STATE)
    gc.collect()

    assert witness() is None


# ------------------------------------------------------ account state save ----


class _StubAccount:
    state: dict = {}

    def __init__(self, _provider, state_info):  # noqa: ARG002 -- mirrors AsyncAppleAccount
        pass

    def to_json(self):
        return _StubAccount.state

    async def close(self):
        pass


@pytest.mark.parametrize("refreshed", [_STATE, {**_STATE, "login": "renewed"}])
def test_locate_rewrites_account_file_only_when_state_changed(monkeypatch, tmp_path, refreshed):
    account_file = tmp_path / "findmy_account.json"
    account_file.write_text(airtags.json.dumps(_STATE, indent=4))
    before_inode = account_file.stat().st_ino

    async def _locate_nothing(_accessories, _account):
        return {}

    _StubAccount.state = refreshed
    monkeypatch.setattr(airtags, "_ACCOUNT_FILE", account_file)
    monkeypatch.setattr(airtags, "AsyncAppleAccount", _StubAccount)
    monkeypatch.setattr(airtags, "locate_accessories", _locate_nothing)
    monkeypatch.setattr(airtags, "_get_anisette_provider", lambda _state: None)

    airtags._get_event_loop().run_until_complete(airtags._locate([]))

    assert airtags.json.loads(account_file.read_text()) == refreshed
    assert (account_file.stat().st_ino == before_inode) == (refreshed is _STATE)


# --------------------------------------------- The device identity Apple issues ----


class _IdentityProvider:
    """A LocalAnisetteProvider that only has to carry, save and restore an identity.

    `prov_data` is the identity: None until Apple has provisioned one.
    """

    def __init__(self, prov_data: str | None = None, *, libs_path: Path | None = None) -> None:
        self.prov_data = prov_data
        self.libs_path = libs_path

    @classmethod
    def from_json(cls, val: Path, *, libs_path: Path | None = None) -> "_IdentityProvider":
        return cls(json.loads(val.read_text())["prov_data"], libs_path=libs_path)

    def to_json(self, dst=None):
        payload = {"type": "aniLocal", "prov_data": self.prov_data}
        if dst is not None:
            json.dump(payload, dst)
        return payload


@pytest.fixture
def identity(monkeypatch, tmp_path: Path) -> Path:
    """Point the identity file at a scratch path, with a provider that only serialises."""
    state = tmp_path / "anisette_state.json"
    monkeypatch.setattr(airtags, "_ANISETTE_STATE", state)
    monkeypatch.setattr(airtags, "LocalAnisetteProvider", _IdentityProvider)
    return state


@pytest.mark.parametrize(
    ("prov_data", "saved"),
    [("issued-by-apple", True), (None, False)],
    ids=["provisioned", "not_yet_provisioned"],
)
def test_only_a_provisioned_identity_is_saved(identity: Path, prov_data: str | None, saved: bool) -> None:
    """A file of nulls would look like a saved identity and suppress the real one."""
    airtags._save_anisette_identity(_IdentityProvider(prov_data))

    assert identity.exists() is saved
    if saved:
        assert json.loads(identity.read_text())["prov_data"] == "issued-by-apple"
        # It is the device Apple knows us by, so it is nobody else's to read.
        assert identity.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(
    ("contents", "reused"),
    [
        (None, None),
        (json.dumps({"type": "aniLocal", "prov_data": "issued-by-apple"}), "issued-by-apple"),
        ("{ this is not json", None),
    ],
    ids=["absent", "saved", "unreadable"],
)
def test_a_saved_identity_is_reused_and_anything_else_provisions_afresh(
    identity: Path, contents: str | None, reused: str | None
) -> None:
    """Provisioning on every retry gets the account throttled; a bad file must not fail the login."""
    if contents is not None:
        identity.write_text(contents)

    assert airtags._login_anisette().prov_data == reused


def test_a_login_that_fails_after_provisioning_still_keeps_the_identity(
    identity: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Apple can answer the login with a 503 after issuing the identity; the retry must reuse it."""

    class _FailingAccount:
        def __init__(self, provider: _IdentityProvider) -> None:
            self.provider = provider

        def login(self, username: str, password: str) -> None:
            self.provider.prov_data = "issued-by-apple"
            raise RuntimeError("503 from GSA")

    monkeypatch.setattr(airtags, "_ACCOUNT_FILE", tmp_path / "findmy_account.json")
    monkeypatch.setattr(airtags, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(airtags, "is_macos_14_plus", lambda: True)
    monkeypatch.setattr(airtags, "require_credentials", lambda: ("user", "password"))
    monkeypatch.setattr(airtags, "AppleAccount", _FailingAccount)

    with pytest.raises(RuntimeError, match="503"):
        airtags._ensure_session()

    assert json.loads(identity.read_text())["prov_data"] == "issued-by-apple"
