"""Several people, beside Slate's own container."""

import base64
import os
import re
import shutil
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from slate_bridge import google
from slate_bridge.bridge import Blocked
from slate_bridge.common import Collection, Records
from slate_bridge.config import ConfigError, hash_password
from slate_bridge.people import Everyone, Slate
from slate_bridge.web import create_app

ADMIN = "correct horse battery"
USERS = {"alice": "alice's password é", "bob": "bob's password 12"}


@pytest.fixture
def slate():
    """Answers a PROPFIND as Slate's Apache does."""
    class Handler(BaseHTTPRequestHandler):
        def do_PROPFIND(self):
            name = self.path.removeprefix("/dav/").strip("/")
            given = base64.b64decode(self.headers["Authorization"].removeprefix("Basic ")).decode()
            code = self.server.answer or (403 if name not in USERS else
                                          207 if given == f"{name}:{USERS[name]}" else 401)
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.answer = None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.at = Slate(f"http://127.0.0.1:{server.server_port}/")
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def vaults(tmp_path):
    for name in USERS:
        (tmp_path / "vault" / name).mkdir(parents=True)
    return tmp_path / "vault"


@pytest.fixture
def people(tmp_path, vaults, slate):
    return Everyone(tmp_path / "state", vaults, slate.at, need_mount=False)


class Browser:
    def __init__(self, app):
        self.c = app.test_client()

    def get(self, path):
        return self.c.get(path)

    def text(self, path):
        return self.c.get(path, follow_redirects=True).get_data(as_text=True)

    def enter(self, name, password, **data):
        return self.c.post("/login", data={"name": name, "password": password, **data})

    def send(self, path, **data):
        csrf = re.search(r'name="csrf" value="([^"]+)"', self.text("/"))[1]
        return self.c.post(path, data={"csrf": csrf, **data})


@pytest.fixture
def app(people):
    return create_app(people, hash_password(ADMIN), "cli-token")


@pytest.fixture
def browser(app):
    def make(name=None):
        b = Browser(app)
        if name:
            r = b.enter(name, ADMIN if name == "admin" else USERS[name])
            assert r.status_code == 302, name
        return b
    return make


def account(person, name="Home"):
    return person.config.add("dav", name, {"password": "p"}, url="https://x.example/", username="u",
                             calendars=None, contacts=["one"], ready=True)


class Contacts:
    def __init__(self, name):
        self.name = name

    def read_contacts(self, ids):
        return Records([{"uid": self.name, "name": self.name}])

    def stamp(self, kind, ids):
        return "1"


def syncs(person, name, monkeypatch):
    account(person)
    monkeypatch.setattr(person.config, "connector", lambda a: Contacts(name))
    return person.bridge


# --- Signing in

def test_slate_decides_who_gets_in(browser, people, slate):
    b = browser()
    assert b.enter("alice", USERS["bob"]).status_code == 401
    assert b.enter("carol", "whatever at all").status_code == 401
    assert b.enter("../alice", USERS["alice"]).status_code == 401
    assert people.all() == []
    assert b.enter(" Alice ", USERS["alice"], zone="Europe/Lisbon").headers["Location"] == "/"
    assert people.get("alice").config.settings["homeZone"] == "Europe/Lisbon"
    b.enter("alice", USERS["alice"], zone="Asia/Tokyo")  # only the first time
    assert people.get("alice").config.settings["homeZone"] == "Europe/Lisbon"


def test_no_answer_from_slate_lets_nobody_in(browser, people, slate):
    for code in (200, 302, 500):
        slate.answer = code
        b = browser()
        assert b.enter("alice", USERS["alice"]).headers["Location"] == "/"
        assert f"Slate answered {code}" in b.text("/")
    assert people.all() == []
    with pytest.raises(ConfigError, match="did not answer"):
        Slate("http://127.0.0.1:9").knows("alice", "x")


def test_guesses_are_slowed_for_that_name_alone(browser):
    b = browser()
    for _ in range(5):
        assert b.enter("alice", "wrong").status_code == 401
    assert b.enter("alice", USERS["alice"]).status_code == 429
    assert b.enter("bob", USERS["bob"]).status_code == 302


def test_a_session_ends(browser, monkeypatch):
    b = browser("alice")
    assert b.get("/settings").status_code == 200
    import time
    now = time.time()
    monkeypatch.setattr("slate_bridge.web.time.time", lambda: now + 13 * 3600)
    assert b.get("/settings").headers["Location"] == "/login"


# --- Kept apart

def test_nobody_sees_anybody_elses(browser, people):
    alice, bob = browser("alice"), browser("bob")
    account(people.get("alice"), "Alice Work")
    people.get("alice").bridge.activity = [{"date": "2026-09-21T10:00:00+00:00", "triggers": ["launch"], "problems": [],
                                            "changes": [{"kind": "created", "path": "Contacts/Secret Person.md"}]}]
    assert "Alice Work" in alice.text("/") and "Secret Person" in alice.text("/activity")
    for path in ("/", "/activity", "/settings"):
        assert "Alice Work" not in bob.text(path) and "Secret Person" not in bob.text(path)
    assert bob.get("/accounts/alice_work").status_code == 404
    assert bob.send("/accounts/alice_work/sign-in", password="x").status_code == 404
    bob.send("/accounts/alice_work/remove", files="delete")
    assert people.get("alice").config.accounts
    for path in ("/people", "/people/alice", "/people/bob"):
        assert bob.get(path).headers["Location"] == "/login"
    assert bob.send("/people/alice/remove").headers["Location"] == "/login" and people.get("alice")


def test_the_admin_sees_counts_and_not_contents(browser, people):
    browser("alice")
    account(people.get("alice"), "Alice Work")
    people.get("alice").bridge.last = {"date": "2026-09-21T10:00:00+00:00", "events": 1, "contacts": 2,
                                       "problems": ["Secret calendar: gone"], "unconfirmed": []}
    admin = browser("admin")
    page = admin.text("/")
    assert "alice" in page and "1 account<" in page and "1 to look at" in page
    page += admin.text("/people/alice")
    assert page.count("1 to look at") == 2 and "Alice Work" not in page and "Secret" not in page
    assert admin.get("/people/bob").status_code == 404
    for path in ("/activity", "/settings", "/accounts/add", "/accounts/alice_work"):
        assert admin.get(path).headers["Location"] == "/people"
    assert admin.get("/api/status").status_code == 401


def test_a_sign_in_is_its_own_persons(browser, people, monkeypatch):
    monkeypatch.setattr(google.SignIn, "finish", lambda self, code: {"refresh_token": code})
    monkeypatch.setattr(google.Google, "collections", lambda self, kind: [Collection("me", "Me", kind)])
    alice, bob = browser("alice"), browser("bob")
    page = bob.send("/accounts/add/google", name="Google", clientId="cid", clientSecret="s").headers["Location"]
    state = re.search(r"state=([\w-]+)", bob.text(page))[1]
    assert "ran out" in alice.text(page)
    # Bob sends Alice his link: her Google account must not become his.
    for victim in (alice, browser()):
        assert "Copy this page" in victim.get(f"/?state={state}&code=1").get_data(as_text=True)
    assert not people.get("alice").config.accounts and not people.get("bob").config.accounts
    bob.send(page + "/paste", address=f"http://127.0.0.1:8787/?state={state}&code=1")
    assert people.get("bob").config.account("google") and not people.get("alice").config.accounts


def test_each_syncs_into_their_own_vault(people, vaults, engine, monkeypatch):
    for name in USERS:
        p = people.welcome(name)
        syncs(p, name.title(), monkeypatch).sync({"manual"})
    found = sorted(str(p.relative_to(vaults)) for p in vaults.rglob("*.md"))
    assert found == ["alice/Contacts/Address Book/Home/Alice.md", "bob/Contacts/Address Book/Home/Bob.md"]


def test_everyone_is_back_after_a_restart(people, tmp_path, vaults, slate):
    account(people.welcome("alice"))
    again = Everyone(tmp_path / "state", vaults, slate.at, need_mount=False)
    assert [p.name for p in again.all()] == ["alice"] and again.get("alice").config.accounts
    assert again.get("alice").bridge.whose() == "ours"


# --- A vault folder

def test_a_vault_folder(browser, people, vaults, engine, monkeypatch):
    b, p = browser("alice"), people.get("alice")
    (vaults / "alice" / "Work").mkdir()
    (vaults / "alice" / "Out").symlink_to(vaults / "bob")
    for wrong in ("../bob", "Nope", "/", "Out", ".backstage"):
        b.send("/settings", folder=wrong)
        assert p.config.folder == "", wrong
    b.send("/settings", folder="Work")
    syncs(p, "Alice", monkeypatch).sync({"manual"})
    assert (vaults / "alice/Work/Contacts/Address Book/Home/Alice.md").is_file()
    b.send("/settings", folder="")
    assert p.config.folder == "Work"  # its files are there
    p.bridge.remove("home", delete_files=True)
    b.send("/settings", folder="")
    assert p.config.folder == ""


# --- Vaults that go, and come back

def test_a_name_given_to_somebody_else(browser, people, vaults, engine, monkeypatch):
    p = people.welcome("alice")
    bridge = syncs(p, "Alice", monkeypatch)
    bridge.sync({"manual"})
    signed_in = browser("alice")
    shutil.move(vaults / "alice", vaults / ".deleted-alice")
    bridge.tick()
    assert "Your vault here is gone" in signed_in.get("/").get_data(as_text=True)
    with pytest.raises(Blocked, match="not on this server"):
        bridge.check()
    (vaults / "alice").mkdir()
    assert bridge.whose() == "stranger"
    assert "failure" in bridge.sync({"manual"}) and not list((vaults / "alice").iterdir())
    assert "Home" not in browser("alice").get("/").get_data(as_text=True)
    admin = browser("admin")
    assert "not the one these accounts were set up for" in admin.text("/")
    assert "still the same person" in admin.text("/people/alice")
    admin.send("/people/alice/remove")
    assert people.get("alice") is None and not p.config.state.exists()
    assert browser("alice").text("/").count("No accounts yet")


def test_a_restored_vault_is_known_by_its_files(people, vaults, engine, monkeypatch):
    bridge = syncs(people.welcome("alice"), "Alice", monkeypatch)
    bridge.sync({"manual"})
    shutil.copytree(vaults / "alice", vaults / "copy")
    shutil.rmtree(vaults / "alice")
    bridge.tick()
    (vaults / "copy").rename(vaults / "alice")
    assert bridge.whose() == "ours" and "failure" not in bridge.sync({"manual"})


def test_the_admin_can_keep(browser, people, vaults):
    p = people.welcome("alice")
    account(p)
    (vaults / "alice").rmdir()
    p.bridge.tick()
    (vaults / "alice").mkdir()
    browser("admin").send("/people/alice/keep")
    assert p.bridge.whose() == "ours"


def test_a_volume_that_did_not_mount_is_not_a_removal(people, vaults):
    p = people.welcome("alice")
    account(p)
    vaults.rename(vaults.with_name("away"))
    p.bridge.tick()
    vaults.mkdir()
    p.bridge.tick()
    vaults.rmdir()
    vaults.with_name("away").rename(vaults)
    assert p.bridge.whose() == "ours"


def test_removing_somebody_waits_for_their_sync(people, monkeypatch, engine):
    people.start()
    p = people.welcome("alice")
    reading, go = threading.Event(), threading.Event()

    class Slow(Contacts):
        def read_contacts(self, ids):
            reading.set()
            go.wait(10)
            return super().read_contacts(ids)
    account(p)
    monkeypatch.setattr(p.config, "connector", lambda a: Slow("Alice"))
    p.bridge.sync_soon("manual")
    assert reading.wait(10)
    t = threading.Thread(target=people.forget, args=("alice",))
    t.start()
    while people.get("alice"):
        pass
    assert people.get("bob") is None  # others are not held up
    with pytest.raises(ConfigError, match="being removed"):
        people.welcome("alice")
    go.set()
    t.join(10)
    assert not t.is_alive() and not p.config.state.exists() and not list(p.bridge.vault.iterdir())
    people.stop()


# --- The command line

def test_the_command_line_names_a_user(app, people):
    account(people.welcome("alice"))
    c, me = app.test_client(), {"Authorization": "Bearer cli-token"}
    assert list(c.get("/cli/status", headers=me).json["users"]) == ["alice"]
    assert c.post("/cli/sync", headers=me).status_code == 404
    assert c.post("/cli/sync?user=bob", headers=me).status_code == 404
    assert c.get("/cli/dump/nope/contacts?user=alice", headers=me).status_code == 404


# --- Photos

def test_photos_are_slates_and_only_the_admin_sees_other_peoples(browser, people, tmp_path):
    def shown(b, page):
        found = re.search(r'<img src="([^"]+)"', b.text(page))
        return found and found[1].replace("&amp;", "&")

    alice, bob, admin = browser("alice"), browser("bob"), browser("admin")
    assert not shown(alice, "/")  # nothing is mounted
    assert alice.get("/photo").status_code == 404
    people.photos = tmp_path / "photos"
    assert not shown(alice, "/")
    people.photos.mkdir()
    (people.photos / "alice.jpg").write_bytes(b"alice's")
    (people.photos / "carol.jpg").write_bytes(b"carol's")

    r = alice.get(shown(alice, "/"))
    assert (r.data, r.mimetype, r.headers["Cache-Control"]) == (b"alice's", "image/jpeg", "private, max-age=86400")
    assert not shown(bob, "/")
    assert bob.get("/photo").status_code == 404
    assert bob.get("/people/alice/photo").status_code == 302
    assert browser().get("/photo").status_code == 302
    for page in ("/people", "/people/alice"):
        assert admin.get(shown(admin, page)).data == b"alice's"
    assert admin.get("/people/carol/photo").status_code == 404  # never signed in here
    assert alice.get("/").headers["Cache-Control"] == "no-store"

    before = shown(alice, "/")
    os.utime(people.photos / "alice.jpg", (1, 1))
    assert shown(alice, "/") != before
