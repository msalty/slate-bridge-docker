"""CalDAV and CardDAV: iCloud, Fastmail, Nextcloud and any other server.

A collection is read in two steps: list every object in it, then fetch each by
name. A read counts only when every listed object came back whole, so a server
that answers in part can never look like one with less in it."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import unquote, urljoin, urlsplit
from xml.sax.saxutils import escape

from defusedxml import ElementTree

from . import ical, vcard
from .common import UTC, Collection, Http, ReadError, Records, Window, once_per_uid

NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav", "a": "urn:ietf:params:xml:ns:carddav",
      "s": "http://calendarserver.org/ns/"}
XMLNS = " ".join(f'xmlns:{k}="{v}"' for k, v in NS.items())
BATCH = 40

PRESETS = {
    "icloud": ("https://caldav.icloud.com/", "https://contacts.icloud.com/"),
    "fastmail": ("https://caldav.fastmail.com/", "https://carddav.fastmail.com/"),
}


def _site(host: str) -> str:
    """Roughly the registrable domain: `p42-caldav.icloud.com` is icloud.com."""
    parts = host.lower().split(".")
    if len(parts) < 3 or parts[-1].isdigit():
        return host.lower()
    n = 3 if len(parts[-1]) == 2 and len(parts[-2]) <= 3 else 2
    return ".".join(parts[-n:])


class Dav:
    """One account on one or two servers (iCloud keeps contacts on another)."""

    def __init__(self, calendars_url: str, contacts_url: str, username: str, password: str,
                 addresses: list[str] = ()):
        self.urls = {"calendars": calendars_url, "contacts": contacts_url}
        self.auth = (username, password)
        self.http = Http()
        self.me = {a.lower() for a in [*addresses, username] if "@" in a}
        self._homes: dict[str, list[str]] = {}

    # --- Requests

    def _request(self, method: str, url: str, body: str, depth: int, base: str) -> tuple[str, bytes]:
        for _ in range(6):
            self._check_host(url, base)
            r = self.http.request(
                method, url, ok=(207, 301, 302, 303, 307, 308),
                auth=(self.auth[0].encode(), self.auth[1].encode()), data=body.encode(),
                headers={"Depth": str(depth), "Content-Type": "application/xml; charset=utf-8"})
            if r.status_code == 207:
                return url, r.content
            url = urljoin(url, r.headers.get("Location", ""))
        raise ReadError(f"{urlsplit(url).hostname} redirects in a circle")

    @staticmethod
    def _check_host(url: str, base: str) -> None:
        """The password goes only to the server it was given for, or another
        of the same site's, and never from HTTPS down to HTTP."""
        a, b = urlsplit(url), urlsplit(base)
        if a.scheme not in ("http", "https") or not a.hostname or (b.scheme == "https" and a.scheme != "https"):
            raise ReadError(f"{b.hostname} pointed to an address that is not secure")
        if a.hostname != b.hostname and _site(a.hostname) != _site(b.hostname or ""):
            raise ReadError(f"{b.hostname} pointed to another site, {a.hostname}")

    def _multistatus(self, method: str, url: str, body: str, depth: int, base: str) -> list["Item"]:
        url, data = self._request(method, url, body, depth, base)
        host = urlsplit(url).hostname
        try:
            root = ElementTree.fromstring(data)
        except Exception:
            raise ReadError(f"{host} sent an answer that was cut short or is not XML") from None
        if root.tag != "{DAV:}multistatus":
            raise ReadError(f"{host} sent an answer that is not WebDAV's")
        items = [Item(url, r) for r in root.findall("d:response", NS)]
        if any(i.status == 507 for i in items):
            raise ReadError(f"{host} sent only part of the list")
        return items

    def _propfind(self, url: str, props: str, depth: int, base: str) -> list["Item"]:
        return self._multistatus(
            "PROPFIND", url, f'<?xml version="1.0"?><d:propfind {XMLNS}><d:prop>{props}</d:prop></d:propfind>',
            depth, base)

    # --- Discovery

    def _home(self, kind: str) -> list[str]:
        if kind in self._homes:
            return self._homes[kind]
        base = self.urls[kind]
        if not base:
            return []
        want = "c:calendar-home-set" if kind == "calendars" else "a:addressbook-home-set"
        known = "/.well-known/caldav" if kind == "calendars" else "/.well-known/carddav"
        props = f"<d:current-user-principal/><{want}/><c:calendar-user-address-set/><d:resourcetype/>"
        failure: ReadError | None = None
        homes: list[str] = []
        for start in (base, urljoin(base, known)):
            try:
                items = self._propfind(start, props, 0, base)
                if items and not items[0].hrefs(want) and (p := items[0].hrefs("d:current-user-principal")):
                    items = self._propfind(p[0], props, 0, base)
            except ReadError as e:
                failure = failure or e
                continue
            if not items:
                continue
            self.me |= {h[7:].lower() for h in items[0].hrefs("c:calendar-user-address-set", raw=True)
                        if h.lower().startswith("mailto:")}
            homes = items[0].hrefs(want)
            if not homes and start == base and items[0].is_a(_TYPE[kind]):
                homes = [base]  # the address of one calendar or address book
            if homes:
                break
        if not homes:
            raise failure or ReadError(f"no {kind} were found at {urlsplit(base).hostname}")
        self._homes[kind] = homes
        return homes

    def collections(self, kind: str) -> list[Collection]:
        base = self.urls[kind]
        out: dict[str, Collection] = {}
        for home in self._home(kind):
            for i in self._propfind(home, "<d:resourcetype/><d:displayname/><c:supported-calendar-component-set/>",
                                    1, base):
                if not i.is_a(_TYPE[kind]):
                    continue
                comps = i.prop("c:supported-calendar-component-set")
                if comps is not None and len(comps) and "VEVENT" not in {c.get("name", "").upper() for c in comps}:
                    continue  # a task list
                if i.is_a("c:schedule-inbox") or i.is_a("c:schedule-outbox"):
                    continue
                title = (i.text("d:displayname") or unquote(i.href.rstrip("/").rpartition("/")[2])).strip()
                out[i.href] = Collection(i.href, title, kind)
        return sorted(out.values(), key=lambda c: (c.title, c.id))

    # --- Reading

    def _chosen(self, kind: str, ids: list[str]) -> list[Collection]:
        present = [c for c in self.collections(kind) if c.id in set(ids)]
        if missing := len(set(ids)) - len(present):
            what = "calendars" if kind == "calendars" else "address books"
            raise ReadError(f"{missing} chosen {what} are missing")
        return present

    def _objects(self, c: Collection, window: Window | None) -> list[tuple[str, str]]:
        """(address, content) of every object, or a ReadError."""
        base = self.urls[c.kind]
        if window:
            pad = timedelta(days=2)
            a, b = (f"{t.astimezone(UTC):%Y%m%dT%H%M%SZ}" for t in (window.start - pad, window.end + pad))
            listed = self._multistatus("REPORT", c.id, (
                f'<?xml version="1.0"?><c:calendar-query {XMLNS}><d:prop><d:getetag/></d:prop><c:filter>'
                '<c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
                f'<c:time-range start="{a}" end="{b}"/></c:comp-filter></c:comp-filter></c:filter>'
                "</c:calendar-query>"), 1, base)
        else:
            listed = self._propfind(c.id, "<d:getetag/><d:resourcetype/>", 1, base)
        hrefs = sorted({i.href for i in listed
                        if i.href.rstrip("/") != c.id.rstrip("/") and not i.is_a("d:collection")})
        data = "c:calendar-data" if window else "a:address-data"
        report = "c:calendar-multiget" if window else "a:addressbook-multiget"
        out: dict[str, str] = {}
        for n in range(0, len(hrefs), BATCH):
            batch = hrefs[n:n + BATCH]
            names = "".join(f"<d:href>{escape(urlsplit(h).path)}</d:href>" for h in batch)
            got = self._multistatus("REPORT", c.id, (
                f'<?xml version="1.0"?><{report} {XMLNS}><d:prop><d:getetag/><{data}/></d:prop>{names}</{report}>'),
                1, base)
            for i in got:
                if text := i.text(data):
                    out[unquote(i.href)] = text
        missing = [h for h in hrefs if unquote(h) not in out]
        if missing:
            raise ReadError(f"{c.title}: {len(missing)} of {len(hrefs)} items did not come back")
        return [(h, out[unquote(h)]) for h in hrefs]

    def read_events(self, ids: list[str], window: Window) -> Records:
        out = Records()
        for c in self._chosen("calendars", ids):
            for _, text in self._objects(c, window):
                out.add(ical.read(text.encode(), c.title, self.me, window))
        out.records = once_per_uid(out.records)
        return out

    def read_contacts(self, ids: list[str]) -> Records:
        out = Records()
        for c in self._chosen("contacts", ids):
            for href, text in self._objects(c, None):
                out.add(vcard.read(text, unquote(href.rstrip("/").rpartition("/")[2])))
        return out

    def stamp(self, kind: str, ids: list[str]) -> str | None:
        """Changes when anything in the collections does; None if the server
        keeps no such mark."""
        marks = []
        for id in sorted(ids):
            items = self._propfind(id, "<s:getctag/><d:sync-token/>", 0, self.urls[kind])
            mark = items and (items[0].text("s:getctag") or items[0].text("d:sync-token"))
            if not mark:
                return None
            marks.append(mark)
        return "\n".join(marks)


_TYPE = {"calendars": "c:calendar", "contacts": "a:addressbook"}


class Item:
    """One `response` of a multistatus: its address and the properties that
    came back 200."""

    def __init__(self, base: str, el):
        self.base = base
        self.href = self._absolute(el.findtext("d:href", "", NS))
        self.status = _code(el.findtext("d:status", None, NS))
        self.props = [p for s in el.findall("d:propstat", NS) if _code(s.findtext("d:status", None, NS)) in (200, None)
                      for p in s.findall("d:prop", NS)]

    def _absolute(self, href: str) -> str:
        u = urlsplit(urljoin(self.base, href.strip()))
        # Some servers write out the port that goes without saying.
        host = u.netloc.removesuffix(":443" if u.scheme == "https" else ":80")
        return u._replace(netloc=host).geturl()

    def prop(self, name: str):
        for p in self.props:
            if (el := p.find(name, NS)) is not None:
                return el
        return None

    def text(self, name: str) -> str | None:
        el = self.prop(name)
        return el.text if el is not None and el.text and el.text.strip() else None

    def hrefs(self, name: str, raw: bool = False) -> list[str]:
        el = self.prop(name)
        found = [h.text.strip() for h in el.findall("d:href", NS) if h.text] if el is not None else []
        return found if raw else [self._absolute(h) for h in found]

    def is_a(self, kind: str) -> bool:
        types = self.prop("d:resourcetype")
        return types is not None and types.find(kind, NS) is not None


def _code(status: str | None) -> int | None:
    parts = (status or "").split()
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
