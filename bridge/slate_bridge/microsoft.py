"""Exchange, Microsoft 365 and Outlook.com, through Microsoft Graph, read-only."""

from __future__ import annotations

import re
import threading
import time
from datetime import date, datetime
from typing import Callable
from urllib.parse import quote, urlsplit

from icalendar.timezone.windows_to_olson import WINDOWS_TO_OLSON

from .common import (UTC, AuthError, Collection, Http, Person, ReadError, Records, Window, compact, labeled,
                     occurrence_uid, once_per_uid, people, timing, zone_or_none)
from .vcard import address_lines

SCOPES = "offline_access User.Read Calendars.Read Contacts.Read"
LOGIN = "https://login.microsoftonline.com"
GRAPH = "https://graph.microsoft.com/v1.0"
EVENT_FIELDS = ("id,iCalUId,seriesMasterId,type,subject,start,end,originalStart,originalStartTimeZone,isAllDay,"
                "isCancelled,location,body,attendees,organizer,onlineMeeting")
CONTACT_FIELDS = ("id,displayName,nickName,companyName,department,jobTitle,mobilePhone,homePhones,businessPhones,"
                  "emailAddresses,homeAddress,businessAddress,otherAddress,businessHomePage,birthday,spouseName,"
                  "manager,assistantName,children,imAddresses")


class SignIn:
    """The device-code sign-in: a short code typed at Microsoft's own page."""

    def __init__(self, client_id: str, tenant: str):
        self.client_id, self.tenant = client_id, tenant or "common"
        data = Http().json("POST", self._url("devicecode"), ok=(200, 400, 401),
                           data={"client_id": client_id, "scope": SCOPES})
        if "device_code" not in data:
            raise AuthError(_why(data, "Microsoft did not start the sign-in"))
        self.device_code, self.code, self.page = data["device_code"], data["user_code"], data["verification_uri"]
        self.interval = int(data.get("interval", 5))
        self.expires = time.monotonic() + int(data.get("expires_in", 900))
        self._next = 0.0

    def _url(self, what: str) -> str:
        return f"{LOGIN}/{quote(self.tenant, safe='')}/oauth2/v2.0/{what}"

    def poll(self) -> dict | None:
        """The secret once the owner has signed in; None until then."""
        if time.monotonic() < self._next:
            return None
        self._next = time.monotonic() + self.interval
        if time.monotonic() > self.expires:
            raise AuthError("The code ran out. Start again.")
        data = Http().json("POST", self._url("token"), ok=(200, 400, 401), data={
            "client_id": self.client_id, "device_code": self.device_code,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        if data.get("refresh_token"):
            return {"refresh_token": data["refresh_token"]}
        if data.get("error") == "slow_down":
            self.interval += 5
        elif data.get("error") != "authorization_pending":
            raise AuthError(_why(data, "Microsoft did not complete the sign-in"))
        return None


def _why(data: dict, what: str) -> str:
    detail = (data.get("error_description") or data.get("error") or "").splitlines()
    return f"{what} ({detail[0][:200]})" if detail else what


class Microsoft:
    def __init__(self, client_id: str, tenant: str, secret: dict, addresses: list[str] = (),
                 save: Callable[[dict], None] = lambda s: None):
        self.client_id, self.tenant = client_id, tenant or "common"
        self.secret = secret
        self.save = save
        self.me = {a.lower() for a in addresses}
        self.http = Http()
        self._access: tuple[str, float] | None = None
        self._lock = threading.Lock()
        self._known = False

    def _token(self) -> str:
        with self._lock:
            return self._fresh_token()

    def _fresh_token(self) -> str:
        if self._access and self._access[1] > time.monotonic():
            return self._access[0]
        data = self.http.json(
            "POST", f"{LOGIN}/{quote(self.tenant, safe='')}/oauth2/v2.0/token", ok=(200, 400, 401),
            data={"client_id": self.client_id, "refresh_token": self.secret.get("refresh_token", ""),
                  "grant_type": "refresh_token", "scope": SCOPES})
        if "access_token" not in data:
            raise AuthError("Microsoft ended the sign-in; sign in again")
        if (new := data.get("refresh_token")) and new != self.secret.get("refresh_token"):
            self.secret = {"refresh_token": new}  # each use hands out the next one
            self.save(self.secret)
        self._access = (data["access_token"], time.monotonic() + int(data.get("expires_in", 3600)) - 120)
        return self._access[0]

    def _get(self, url: str, **params) -> dict:
        if urlsplit(url).hostname != urlsplit(GRAPH).hostname:
            raise ReadError("Microsoft pointed to another site")
        return self.http.json("GET", url, params=params or None, headers={
            "Authorization": f"Bearer {self._token()}",
            "Prefer": 'outlook.timezone="UTC", outlook.body-content-type="text", IdType="ImmutableId"'})

    def _pages(self, url: str, **params) -> list[dict]:
        out: list[dict] = []
        for _ in range(1000):
            page = self._get(url, **params)
            if "value" not in page:
                raise ReadError("Microsoft sent only part of a list")
            out += page["value"]
            if not (url := page.get("@odata.nextLink")):
                return out
            params = {}
        raise ReadError("Microsoft's list has no end")

    def _who(self) -> None:
        if not self._known:
            me = self._get(f"{GRAPH}/me", **{"$select": "mail,userPrincipalName"})
            self.me |= {a.lower() for a in (me.get("mail"), me.get("userPrincipalName")) if a}
            self._known = True

    def collections(self, kind: str) -> list[Collection]:
        if kind == "contacts":
            folders = self._pages(f"{GRAPH}/me/contactFolders", **{"$top": "100", "$select": "id,displayName"})
            return [Collection("contacts", "Contacts", kind)] + sorted(
                (Collection(f["id"], f["displayName"], kind) for f in folders), key=lambda c: (c.title, c.id))
        self._who()
        out = []
        for c in self._pages(f"{GRAPH}/me/calendars", **{"$top": "100", "$select": "id,name,owner,isDefaultCalendar"}):
            # Birthdays and holidays are calendars Outlook makes by itself.
            extra = not c.get("isDefaultCalendar") and bool(re.search(r"(?i)birthday|holiday", c["name"]))
            out.append(Collection(c["id"], c["name"], kind, not extra, "holidays or birthdays" if extra else ""))
        return sorted(out, key=lambda c: (c.title, c.id))

    def _chosen(self, kind: str, ids: list[str], what: str) -> list[Collection]:
        present = [c for c in self.collections(kind) if c.id in set(ids)]
        if missing := len(set(ids)) - len(present):
            raise ReadError(f"{missing} chosen {what} are missing")
        return present

    # --- Events

    def read_events(self, ids: list[str], window: Window) -> Records:
        out = Records()
        for c in self._chosen("calendars", ids, "calendars"):
            bad = []
            for e in self._pages(f"{GRAPH}/me/calendars/{quote(c.id, safe='')}/calendarView", **{
                    "startDateTime": f"{window.start.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}",
                    "endDateTime": f"{window.end.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}",
                    "$top": "200", "$select": EVENT_FIELDS}):
                try:
                    if (r := self._event(e, c.title, window)):
                        out.records.append(r)
                except Exception:
                    bad.append(e)
            if bad:
                out.unreadable += [i for e in bad if (i := e.get("seriesMasterId") or e.get("iCalUId"))]
                out.problems.append(f"{c.title}: {len(bad)} events could not be read and were left as they were")
        out.records = once_per_uid(out.records)
        return out

    def _event(self, e: dict, calendar: str, window: Window) -> dict | None:
        if e.get("isCancelled"):
            return None
        zone = _zone(e.get("originalStartTimeZone")) or window.home
        start, end = _utc(e["start"]["dateTime"]), _utc(e["end"]["dateTime"])
        original = _utc(e["originalStart"]) if e.get("originalStart") else start
        if e.get("isAllDay"):
            start, end, original = (_day(t, zone) for t in (start, end, original))
        else:
            start, end = start.astimezone(zone), end.astimezone(zone)
        if not window.holds(start, end):
            return None
        uid = (occurrence_uid(e["seriesMasterId"], original, window) if e.get("seriesMasterId") else e["iCalUId"])

        def person(p: dict) -> Person:
            a = p.get("emailAddress") or {}
            email = a.get("address") or None
            return Person(a.get("name") or None, email, (email or "").lower() in self.me, p.get("type") == "resource")

        attendees = [person(a) for a in e.get("attendees") or []]
        organizer = person(e["organizer"]) if e.get("organizer") and attendees else None
        return compact({
            "uid": uid, "title": (e.get("subject") or "").strip() or "Untitled",
            **timing(start, end, None if e.get("isAllDay") else zone.key),
            "location": (e.get("location") or {}).get("displayName"),
            "url": (e.get("onlineMeeting") or {}).get("joinUrl"), "calendar": calendar,
            "notes": ((e.get("body") or {}).get("content") or "").strip(),
            "attendees": people(organizer, attendees),
        })

    # --- Contacts

    def _contacts_url(self, id: str) -> str:
        return f"{GRAPH}/me/contacts" if id == "contacts" else f"{GRAPH}/me/contactFolders/{quote(id, safe='')}/contacts"

    def read_contacts(self, ids: list[str]) -> Records:
        out = Records()
        for c in self._chosen("contacts", ids, "contact folders"):
            for p in self._pages(self._contacts_url(c.id), **{"$top": "200", "$select": CONTACT_FIELDS}):
                try:
                    out.records.append(contact(p))
                except Exception:
                    out.unreadable.append(p.get("id", ""))
                    out.problems.append(f"{c.title}: 1 contact could not be read and was left as it was")
        out.records = once_per_uid(out.records)
        return out

    def stamp(self, kind: str, ids: list[str]) -> str | None:
        """The newest change. Something deleted doesn't show here; the regular
        sync finds it."""
        urls = [f"{GRAPH}/me/calendars/{quote(i, safe='')}/events" if kind == "calendars" else self._contacts_url(i)
                for i in sorted(ids)]
        return "\n".join(str([e.get("lastModifiedDateTime") for e in self._get(u, **{
            "$top": "1", "$select": "lastModifiedDateTime", "$orderby": "lastModifiedDateTime desc"}).get("value", [])])
            for u in urls)


def _utc(s: str) -> datetime:
    # Seven digits of a second, and sometimes a Z.
    return datetime.fromisoformat(re.sub(r"(\.\d+)?Z?$", "", s)).replace(tzinfo=UTC)


def _day(t: datetime, zone) -> date:
    """An all-day time is a midnight: UTC's as asked for, or, where Graph
    gives an instant instead, that of the event's own zone."""
    return t.date() if (t.hour, t.minute) == (0, 0) else t.astimezone(zone).date()


def _zone(name: str | None):
    return zone_or_none(WINDOWS_TO_OLSON.get(name or "", name))


def contact(p: dict) -> dict:
    def phones(label: str, numbers) -> list[dict]:
        return [labeled(label, n) for n in numbers or [] if n]

    def address(label: str, a: dict | None) -> list[dict]:
        a = a or {}
        lines = address_lines([(a.get("street") or "").replace("\r\n", "\n")], a.get("city") or "",
                              a.get("state") or "", a.get("postalCode") or "", a.get("countryOrRegion") or "")
        return [labeled(label, lines)] if lines else []

    emails = [labeled(None, e["address"]) for e in p.get("emailAddresses") or [] if e.get("address")]
    birthday = None
    if p.get("birthday"):
        d = date.fromisoformat(p["birthday"][:10])
        birthday = f"-{d:-%m-%d}" if d.year <= 1604 else d.isoformat()
    related = [labeled(label, n) for label, n in
               [("spouse", p.get("spouseName")), ("manager", p.get("manager")), ("assistant", p.get("assistantName"))]
               + [("child", c) for c in p.get("children") or []] if n]
    return compact({
        "uid": p["id"],
        "name": " ".join((p.get("displayName") or p.get("companyName") or p.get("nickName")
                          or (emails[0]["value"] if emails else "Untitled")).split()),
        "nickname": p.get("nickName"), "org": p.get("companyName"), "department": p.get("department"),
        "job_title": p.get("jobTitle"),
        "phones": phones("mobile", [p.get("mobilePhone")]) + phones("work", p.get("businessPhones"))
        + phones("home", p.get("homePhones")),
        "emails": emails,
        "addresses": address("home", p.get("homeAddress")) + address("work", p.get("businessAddress"))
        + address("other", p.get("otherAddress")),
        "urls": [labeled("work", p["businessHomePage"])] if p.get("businessHomePage") else [],
        "birthday": birthday, "related": related,
        "im": [labeled(None, i) for i in p.get("imAddresses") or [] if i],
    })
