"""CalDAV and CardDAV against a real server (Radicale), and against one that
answers wrongly: a read that is not whole must never look like a shorter one."""

import socket
import threading
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest
import requests
from radicale import config as radicale_config
from radicale.app import Application
from slate_bridge.common import AuthError, ReadError
from slate_bridge.dav import Dav, _site

EVENT = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:x
BEGIN:VEVENT
UID:{uid}
DTSTAMP:20260101T000000Z
DTSTART;TZID=America/New_York:{at}
DTEND;TZID=America/New_York:{at}
SUMMARY:{uid}
{extra}END:VEVENT
END:VCALENDAR
"""
CARD = "BEGIN:VCARD\nVERSION:3.0\nUID:{uid}\nFN:{uid}\nN:{uid};;;;\nEND:VCARD\n"


class Quiet(WSGIRequestHandler):
    def log_message(self, *a):
        pass


@pytest.fixture
def server(tmp_path):
    """Radicale on a free port, with a hook that can spoil its answers."""
    conf = radicale_config.load()
    users = tmp_path / "users"
    users.write_text("jane:secret-pass\n")
    conf.update({"storage": {"filesystem_folder": str(tmp_path / "data")},
                 "auth": {"type": "htpasswd", "htpasswd_filename": str(users), "htpasswd_encryption": "plain",
                          "delay": "0"}},
                "test", privileged=True)
    inner = Application(conf)
    hook = {}

    def app(environ, start_response):
        spoil = hook.get("spoil")
        if spoil and (done := spoil(environ, start_response)) is not None:
            return done
        body = inner(environ, start_response)
        change = hook.get("change")
        return [change(environ, b"".join(body))] if change else body

    # Without a length the client reads to the end, so a changed body is all right.
    def nolength(environ, start_response):
        environ["HTTP_ACCEPT_ENCODING"] = ""
        return app(environ, lambda s, h, *a: start_response(s, [x for x in h if x[0].lower() != "content-length"], *a))

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    httpd = make_server("127.0.0.1", port, nolength, handler_class=Quiet)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}/"
    http = requests.Session()
    http.trust_env, http.auth = False, ("jane", "secret-pass")

    def put(path, text, kind="text/calendar"):
        r = http.put(base + path, data=text.replace("\n", "\r\n").encode(), headers={"Content-Type": kind})
        assert r.status_code in (201, 204), r.text

    def collection(path, kind, title):
        ns, tag = (("urn:ietf:params:xml:ns:caldav", "calendar") if kind == "calendars"
                   else ("urn:ietf:params:xml:ns:carddav", "addressbook"))
        r = http.request("MKCOL", base + path, data=f"""<d:mkcol xmlns:d="DAV:" xmlns:x="{ns}"><d:set><d:prop>
            <d:resourcetype><d:collection/><x:{tag}/></d:resourcetype><d:displayname>{title}</d:displayname>
            </d:prop></d:set></d:mkcol>""")
        assert r.status_code == 201, r.text

    collection("jane/work/", "calendars", "Work &amp; Home")
    collection("jane/people/", "contacts", "People")
    put("jane/work/one.ics", EVENT.format(uid="one", at="20260921T093000", extra=""))
    put("jane/work/week ly.ics", EVENT.format(uid="weekly", at="20260901T093000", extra="RRULE:FREQ=WEEKLY;COUNT=3\n"))
    put("jane/work/old.ics", EVENT.format(uid="old", at="20200101T093000", extra=""))
    for n in range(45):  # more than one batch
        put(f"jane/people/{n}.vcf", CARD.format(uid=f"p{n}"), "text/vcard")
    yield type("Server", (), {"base": base, "hook": hook, "put": staticmethod(put), "http": http})
    httpd.shutdown()


@pytest.fixture
def account(server, monkeypatch):
    d = Dav(server.base, server.base, "jane", "secret-pass")
    d.http.session.trust_env = False
    return d


def ids(account, kind):
    return [c.id for c in account.collections(kind)]


def test_finds_and_reads(account, window):
    cal, = account.collections("calendars")
    assert cal.title == "Work & Home"
    r = account.read_events([cal.id], window)
    assert sorted(x["uid"] for x in r.records) == [
        "one", "weekly/20260901T133000Z", "weekly/20260908T133000Z", "weekly/20260915T133000Z"]
    assert r.records[0]["calendar"] == "Work & Home"
    assert len(account.read_contacts(ids(account, "contacts")).records) == 45


def test_a_calendars_own_address_works(server, window):
    d = Dav(server.base + "jane/work/", "", "jane", "secret-pass")
    d.http.session.trust_env = False
    assert len(d.read_events(ids(d, "calendars"), window).records) == 4
    assert d.collections("contacts") == []


def test_stamp_moves_only_with_a_change(server, account):
    chosen = ids(account, "contacts")
    before = account.stamp("contacts", chosen)
    assert before and account.stamp("contacts", chosen) == before
    server.put("jane/people/new.vcf", CARD.format(uid="new"), "text/vcard")
    assert account.stamp("contacts", chosen) != before


def test_wrong_password(server, window):
    d = Dav(server.base, server.base, "jane", "wrong")
    d.http.session.trust_env = False
    with pytest.raises(AuthError):
        d.collections("calendars")


def test_missing_collection_fails(account, window):
    with pytest.raises(ReadError, match="1 chosen calendars are missing"):
        account.read_events(ids(account, "calendars") + ["http://127.0.0.1/gone/"], window)


def answer(status, body=b"", headers=()):
    def spoil(environ, start_response):
        if environ["REQUEST_METHOD"] == "REPORT":
            start_response(status, [("Content-Type", "text/xml"), *headers])
            return [body]
    return spoil


@pytest.mark.parametrize("spoil", [
    answer("401 Unauthorized"), answer("403 Forbidden"), answer("404 Not Found"), answer("500 Oops"),
    answer("503 Busy"), answer("200 OK", b"<html/>"), answer("207 Multi-Status", b"<html/>"), answer("207 Multi-Status"),
    answer("302 Found", headers=[("Location", "http://evil.example/")]),
])
@pytest.mark.parametrize("kind", ["calendars", "contacts"])
def test_bad_answers_fail_the_read(server, account, window, spoil, kind):
    chosen = ids(account, kind)
    server.hook["spoil"] = spoil
    with pytest.raises(ReadError):
        account.read_events(chosen, window) if kind == "calendars" else account.read_contacts(chosen)


def cut(environ, body):
    return body[:len(body) // 2] if environ["REQUEST_METHOD"] == "REPORT" else body


def drop_one(environ, body):
    if environ["REQUEST_METHOD"] == "REPORT" and b"address-data" in body:
        head, _, tail = body.partition(b"<response>")
        return head + tail.partition(b"</response>")[2]
    return body


def limited(environ, body):
    part = b"<response><href>/</href><status>HTTP/1.1 507 Insufficient Storage</status></response></multistatus>"
    return body.replace(b"</multistatus>", part) if environ.get("HTTP_DEPTH") == "1" else body


@pytest.mark.parametrize("change, why", [(cut, "cut short"), (drop_one, "did not come back"), (limited, "only part")])
def test_part_of_an_answer_fails_the_read(server, account, change, why):
    chosen = ids(account, "contacts")
    server.hook["change"] = change
    with pytest.raises(ReadError, match=why):
        account.read_contacts(chosen)


def test_password_stays_on_its_own_site():
    ok = "https://caldav.icloud.com/"
    Dav._check_host("https://p42-caldav.icloud.com:443/1/calendars/", ok)
    for bad in ("https://icloud.com.evil.example/", "http://p42-caldav.icloud.com/", "https://evil.example/", "file:///x"):
        with pytest.raises(ReadError):
            Dav._check_host(bad, ok)
    assert _site("a.example.co.uk") == "example.co.uk"
    assert _site("192.168.1.20") == "192.168.1.20"
