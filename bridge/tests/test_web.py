import re

import pytest

from slate_bridge import dav, google
from slate_bridge.bridge import Bridge
from slate_bridge.common import Collection, ReadError
from slate_bridge.config import Config, hash_password
from slate_bridge.people import One
from slate_bridge.web import create_app

PASSWORD = "correct horse battery"


@pytest.fixture
def site(tmp_path, monkeypatch):
    config = Config(tmp_path / "state")
    (tmp_path / "vault").mkdir()
    bridge = Bridge(config, tmp_path / "vault", need_mount=False)
    asked = []
    monkeypatch.setattr(bridge, "sync_soon", lambda *a, **k: asked.append((a, k)))
    app = create_app(One(config, bridge), hash_password(PASSWORD), "cli-token")
    c = app.test_client()
    c.config, c.bridge, c.asked = config, bridge, asked

    def post(path, **data):
        page = c.get("/settings").get_data(as_text=True)
        return c.post(path, data={"csrf": re.search(r'name="csrf" value="([^"]+)"', page)[1], **data})
    c.send = post
    return c


@pytest.fixture
def inside(site):
    assert site.post("/login", data={"password": PASSWORD}).status_code == 302
    return site


@pytest.fixture
def server(monkeypatch):
    found = {"calendars": [Collection("https://x/1/", "Work <b>", "calendars"),
                           Collection("https://x/2/", "Holidays", "calendars", default=False)],
             "contacts": [Collection("https://x/c/", "People", "contacts")]}

    def collections(self, kind):
        if isinstance(found[kind], Exception):
            raise found[kind]
        return found[kind]
    monkeypatch.setattr(dav.Dav, "collections", collections)
    return found


def test_nothing_without_signing_in(site):
    for path in ("/", "/activity", "/settings", "/accounts/add", "/accounts/x", "/accounts/add/dav"):
        assert site.get(path).headers["Location"] == "/login"
    assert site.get("/api/status").status_code == 401
    assert site.post("/sync").status_code == 302 and not site.asked
    assert site.get("/healthz").json == {"ok": True}
    assert site.post("/cli/sync").status_code == 401
    assert site.get("/cli/status", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_wrong_passwords_are_slowed(site):
    for _ in range(5):
        assert site.post("/login", data={"password": "no"}).status_code == 401
    assert site.post("/login", data={"password": PASSWORD}).status_code == 429


def test_a_form_from_elsewhere_is_refused(inside):
    assert inside.post("/sync").status_code == 400 and not inside.asked
    assert inside.send("/sync").status_code == 302 and inside.asked


def add(site, **kw):
    return site.send("/accounts/add/icloud", name="iCloud", username="jane@example.com", password="abcd-efgh", **kw)


def test_adding_an_account_starts_with_the_defaults_and_waits(inside, server):
    assert add(inside).headers["Location"] == "/accounts/icloud"
    a = inside.config.account("icloud")
    assert (a["calendars"], a["contacts"], a["ready"]) == (["https://x/1/"], ["https://x/c/"], False)
    assert not inside.asked  # nothing is written before the owner has seen the list
    page = inside.get("/accounts/icloud").get_data(as_text=True)
    assert "Work &lt;b&gt;" in page and "abcd-efgh" not in page
    inside.send("/accounts/icloud", has_calendars="1", calendars=["https://x/2/"], has_contacts="1", folder="Apple")
    a = inside.config.account("icloud")
    assert (a["calendars"], a["contacts"], a["ready"], a["folder"], a["id"]) == (["https://x/2/"], [], True, "Apple", "icloud")
    assert inside.asked


def test_an_unreachable_kind_keeps_its_choice(inside, server):
    add(inside)
    server["contacts"] = ReadError("contacts.icloud.com answered 503")
    assert "answered 503" in (page := inside.get("/accounts/icloud").get_data(as_text=True))
    assert "has_contacts" not in page
    inside.send("/accounts/icloud", has_calendars="1", calendars=["https://x/1/"], folder="iCloud")
    assert inside.config.account("icloud")["contacts"] == ["https://x/c/"]


def test_a_missing_calendar_is_shown_and_kept(inside, server):
    add(inside)
    server["calendars"] = server["calendars"][1:]
    assert "Missing: https://x/1/" in inside.get("/accounts/icloud").get_data(as_text=True)


def test_an_account_that_cannot_be_read_is_not_added(inside, server):
    server["calendars"] = server["contacts"] = ReadError("caldav.icloud.com refused the sign-in")
    add(inside)
    assert inside.config.accounts == []
    assert "refused the sign-in" in inside.get("/").get_data(as_text=True)


def test_settings(inside):
    inside.send("/settings", homeZone="Nowhere/Land", attendeeCap="5")
    assert inside.config.settings["attendeeCap"] == 12
    inside.send("/settings", homeZone="Europe/Lisbon", attendeeCap="5")
    assert inside.config.settings["homeZone"] == "Europe/Lisbon" and inside.config.settings["attendeeCap"] == 5


def test_google_sign_in_by_pasting(inside, monkeypatch):
    monkeypatch.setattr(google.SignIn, "finish", lambda self, code: {"refresh_token": "r-" + code})
    monkeypatch.setattr(google.Google, "collections", lambda self, kind: [Collection("me", "Me", kind)])
    r = inside.send("/accounts/add/google", name="Google", clientId="cid", clientSecret="shh")
    page = inside.get(r.headers["Location"]).get_data(as_text=True)
    state = re.search(r"state=([\w-]+)", page)[1]
    wrong = inside.send(r.headers["Location"] + "/paste", address="http://127.0.0.1:8787/?state=x&code=1")
    assert wrong.status_code == 302 and inside.config.accounts == []
    inside.send(r.headers["Location"] + "/paste", address=f"http://127.0.0.1:8787/?state={state}&code=1")
    a = inside.config.account("google")
    assert inside.config.open(a["secret"]) == {"refresh_token": "r-1"}
    # The state worked once.
    assert inside.get(f"/?state={state}&code=2").status_code == 400


def test_every_page_renders(inside, server):
    add(inside)
    inside.bridge.activity = [{"date": "2026-09-21T10:00:00+00:00", "triggers": ["launch"], "problems": ["a problem"],
                               "changes": [{"kind": "deleted", "path": "Contacts/<x>.md", "detail": "deleted upstream"}]}]
    inside.bridge.last = {"date": "2026-09-21T10:00:00+00:00", "events": 1, "contacts": 2, "problems": ["Home: none"],
                          "unconfirmed": ["icloud"]}
    from slate_bridge.config import TYPES
    for path in ["/", "/activity", "/settings", "/accounts/add", "/accounts/icloud"] + [f"/accounts/add/{t}" for t in TYPES]:
        r = inside.get(path)
        assert r.status_code == 200, path
        assert "<x>" not in r.get_data(as_text=True)
        assert "default-src 'none'" in r.headers["Content-Security-Policy"]
