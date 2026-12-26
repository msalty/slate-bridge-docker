"""A whole sync: accounts through the real engine into a scratch vault."""

import json
import shutil
import threading

import pytest
from conftest import ROOT

from slate_bridge.bridge import Blocked, Bridge
from slate_bridge.common import Collection, ReadError, Records
from slate_bridge.config import Config, ConfigError

DAY = "2026-09-21"


class Account:
    """A connector whose answers the test sets."""

    def __init__(self):
        self.events = [{"uid": "a", "title": "Standup", "start": "2026-09-21T09:30", "end": "2026-09-21T10:00",
                        "attendees": [{"name": "J", "email": "Jane@example.com"}]}]
        self.contacts = [{"uid": "p", "name": "Jane Doe", "emails": [{"value": "jane@example.com"}]}]
        self.held = []
        self.mark = "1"

    def collections(self, kind):
        return [Collection("one", "One", kind)]

    def read_events(self, ids, window):
        if isinstance(self.events, Exception):
            raise self.events
        return Records(list(self.events), list(self.held))

    def read_contacts(self, ids):
        if isinstance(self.contacts, Exception):
            raise self.contacts
        return Records(list(self.contacts))

    def stamp(self, kind, ids):
        return self.mark if kind == "calendars" else "same"


@pytest.fixture
def config(tmp_path):
    return Config(tmp_path / "state")


@pytest.fixture
def bridge(tmp_path, config, engine, monkeypatch):
    (tmp_path / "vault").mkdir()
    b = Bridge(config, tmp_path / "vault", need_mount=False)
    config.add("dav", "Home", {"password": "p"}, url="https://x.example/", username="u",
               calendars=["one"], contacts=["one"], ready=True)
    b.fake = Account()
    monkeypatch.setattr(config, "connector", lambda a: b.fake)
    return b


def files(b):
    return sorted(str(p.relative_to(b.vault)) for p in b.vault.rglob("*.md"))


BOTH = [".backstage/calendar/Home/2026/09/Standup (ca97).md", "Contacts/Address Book/Home/Jane Doe.md"]


def test_writes_then_writes_nothing(bridge):
    first = bridge.sync({"launch"})
    assert [c["kind"] for c in first["changes"]] == ["created", "created"]
    assert files(bridge) == BOTH
    text = (bridge.vault / BOTH[0]).read_text()
    assert '  - "[[Jane Doe]]"' in text and "source: home\nuid: a\n" in text
    before = {p: p.stat().st_mtime_ns for p in bridge.vault.rglob("*")}
    assert bridge.sync({"timer"})["changes"] == []
    assert {p: p.stat().st_mtime_ns for p in bridge.vault.rglob("*")} == before


def test_a_failed_read_deletes_nothing_and_the_other_kind_goes_on(bridge):
    bridge.sync({"launch"})
    bridge.fake.events = ReadError("x.example answered 500")
    bridge.fake.contacts = [{"uid": "p", "name": "Jane Doe", "org": "Example Corp"}]
    r = bridge.sync({"timer"})
    assert files(bridge) == BOTH
    assert r["problems"] == ["Home: calendars not read (x.example answered 500); nothing deleted"]
    assert [c["kind"] for c in r["changes"]] == ["updated"]


def test_an_unexpected_error_is_a_failed_read_too(bridge):
    bridge.sync({"launch"})
    bridge.fake.events = KeyError("oops")
    assert "unexpected KeyError" in bridge.sync({"timer"})["problems"][0]
    assert files(bridge) == BOTH


def test_cancelled_goes_and_unreadable_stays(bridge):
    other = {"uid": "b/20260922", "title": "Other", "start": "2026-09-22", "end": "2026-09-22"}
    bridge.fake.events.append(other)
    bridge.sync({"launch"})
    bridge.fake.events, bridge.fake.held = bridge.fake.events[:1], ["b"]
    assert bridge.sync({"timer"})["changes"] == []
    bridge.fake.held = []
    r = bridge.sync({"timer"})
    assert [c["kind"] for c in r["changes"]] == ["deleted"]


def test_an_empty_read_waits_for_confirmation(bridge):
    bridge.sync({"launch"})
    bridge.fake.events = []
    bridge.sync({"timer"})
    assert files(bridge) == BOTH and bridge.last["unconfirmed"] == ["home"]
    bridge.sync({"confirmed"}, confirm={"home"})
    assert files(bridge) == BOTH[1:] and bridge.last["unconfirmed"] == []


def test_an_emptied_vault_is_not_filled_unasked(bridge):
    bridge.sync({"launch"})
    shutil.rmtree(bridge.vault / ".backstage"), shutil.rmtree(bridge.vault / "Contacts")
    assert "folder is empty" in bridge.sync({"timer"})["failure"]
    assert bridge.blocked.accept == "empty" and files(bridge) == []
    bridge.sync({"manual"}, accept={"empty"})
    assert bridge.blocked is None and files(bridge) == BOTH


def test_another_bridges_files_are_not_doubled(bridge):
    shutil.copytree(ROOT / "engine/Tests/Fixtures/vault", bridge.vault, dirs_exist_ok=True)
    before = files(bridge)
    assert "already holds 5" in bridge.sync({"launch"})["failure"]
    assert files(bridge) == before and bridge.blocked.accept == "foreign"
    bridge.sync({"manual"}, accept={"foreign"})
    assert len(files(bridge)) == len(before) + 2


def test_a_vault_nobody_mounted(bridge):
    bridge.need_mount = True
    with pytest.raises(Blocked, match="No folder is mounted"):
        bridge.check()


def test_removing_an_account(bridge):
    bridge.sync({"launch"})
    (bridge.vault / BOTH[1]).write_text((bridge.vault / BOTH[1]).read_text() + "mine\n")
    bridge.remove("home", delete_files=True)
    assert files(bridge) == BOTH[1:]  # the edited one stays
    assert bridge.config.accounts == []


def test_notices_changes(bridge):
    bridge.sync({"launch"})
    assert bridge.changed() == set()
    bridge.fake.mark = "2"
    assert bridge.changed() == {"calendars"}
    bridge.sync({"calendars"})
    assert bridge.changed() == set()


def test_loop_syncs_at_start_and_when_asked(bridge):
    t = threading.Thread(target=bridge.loop, daemon=True)
    ran = threading.Event()
    record = bridge._record
    bridge._record = lambda e, r: (record(e, r), ran.set())
    t.start()
    assert ran.wait(10)
    ran.clear()
    bridge.sync_soon("manual")
    assert ran.wait(10)
    bridge.stop()
    t.join(5)
    assert not t.is_alive()
    assert [e["triggers"] for e in bridge.activity] == [["manual"], ["launch"]]


def test_activity_outlives_a_restart_and_the_log_is_private(bridge, tmp_path):
    bridge.sync({"launch"})
    again = Bridge(bridge.config, bridge.vault, need_mount=False)
    assert again.activity == bridge.activity
    assert "created  Contacts/Address Book/Home/Jane Doe.md" in (tmp_path / "state/logs/last-sync.log").read_text()
    for f in ("config.json", "secret.key", "activity.json", "logs/last-sync.log"):
        assert (tmp_path / "state" / f).stat().st_mode & 0o077 == 0
    assert list((tmp_path / "state/tmp").iterdir()) == []


def test_records_file_makes_the_example_vault(engine, tmp_path):
    """The Mac app's own golden vault, by way of this container's contract."""
    fixtures = ROOT / "engine/Tests/Fixtures"
    records = json.loads((fixtures / "records.json").read_text())
    vault, manifest = tmp_path / "vault", tmp_path / "manifest.json"
    user = [p for p in (fixtures / "vault").rglob("*.md")
            if not str(p.relative_to(fixtures / "vault")).startswith((".backstage", "Contacts/Address Book"))]
    for p in user:
        to = vault / p.relative_to(fixtures / "vault")
        to.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(p, to)
    manifest.write_text(json.dumps({"version": 1, "generation": 0, "entries": {"fastmail": {"jane-doe@fastmail.com": {
        "kind": "contact", "path": "Contacts/Address Book/Fastmail/JD.md", "hash": "", "gen": 0, "name": "JD",
        "priorNames": ["Jane Smith", "JD"]}}}}))
    engine.run(vault, manifest, records["accounts"], home_zone=records["homeZone"])
    tree = lambda root: {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}  # noqa: E731
    assert tree(vault) == tree(fixtures / "vault")


# --- Config

def test_secrets_are_not_in_the_config(config, tmp_path):
    a = config.add("dav", "Home", {"password": "hunter2-hunter2"}, url="https://x.example/", username="u")
    assert "hunter2" not in (tmp_path / "state/config.json").read_text()
    again = Config(tmp_path / "state")
    assert again.open(again.account(a["id"])["secret"]) == {"password": "hunter2-hunter2"}


def test_a_changed_key_is_a_failed_read(config, tmp_path, monkeypatch):
    config.add("dav", "Home", {"password": "p"}, url="https://x.example/", username="u")
    monkeypatch.setenv("SLATE_BRIDGE_KEY", "another key, long enough")
    again = Config(tmp_path / "state")
    with pytest.raises(ReadError, match="sign in again"):
        again.connector(again.account("home"))


def test_home_zone_is_taken_from_tz_once(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    assert Config(tmp_path / "s").home.key == "America/New_York"
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    assert Config(tmp_path / "s").home.key == "America/New_York"


def test_two_accounts_cannot_share_a_source(config):
    config.add("dav", "My Work", {}, url="", username="")
    with pytest.raises(ConfigError, match="another name"):
        config.add("dav", "my work!", {}, url="", username="")


def test_no_accounts_begins_nothing(tmp_path, config):
    (tmp_path / "vault").mkdir()
    b = Bridge(config, tmp_path / "vault", need_mount=False)
    b.sync({"launch"})
    assert b.activity == [] and not b.manifest.exists()
