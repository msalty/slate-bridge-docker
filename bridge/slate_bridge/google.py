"""Google Calendar and Google Contacts, through their own APIs, read-only."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import threading
import time
from datetime import date, datetime
from urllib.parse import quote, urlencode

from .common import (AuthError, Collection, Http, Person, ReadError, Records, Window, compact, label_slug,
                     labeled, occurrence_uid, once_per_uid, people, timing, zone_or_none)
from .vcard import address_lines, im_service

SCOPES = ("https://www.googleapis.com/auth/calendar.readonly "
          "https://www.googleapis.com/auth/contacts.readonly openid email")
AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
CALENDAR = "https://www.googleapis.com/calendar/v3"
PEOPLE = "https://people.googleapis.com/v1"
PERSON_FIELDS = ("names,nicknames,organizations,phoneNumbers,emailAddresses,addresses,urls,birthdays,events,"
                 "relations,imClients")


class SignIn:
    """The browser sign-in for an installed app (PKCE, loopback address)."""

    def __init__(self, client_id: str, client_secret: str, redirect: str):
        self.client_id, self.client_secret, self.redirect = client_id, client_secret, redirect
        self.state = secrets.token_urlsafe(24)
        self.verifier = secrets.token_urlsafe(64)

    @property
    def url(self) -> str:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=")
        return AUTHORIZE + "?" + urlencode({
            "client_id": self.client_id, "redirect_uri": self.redirect, "response_type": "code",
            "scope": SCOPES, "access_type": "offline", "prompt": "consent", "state": self.state,
            "code_challenge": challenge.decode(), "code_challenge_method": "S256"})

    def finish(self, code: str) -> dict:
        data = Http().json("POST", TOKEN, ok=(200, 400, 401), data={
            "client_id": self.client_id, "client_secret": self.client_secret, "code": code,
            "code_verifier": self.verifier, "grant_type": "authorization_code", "redirect_uri": self.redirect})
        if not data.get("refresh_token"):
            raise AuthError(f"Google did not complete the sign-in ({data.get('error', 'no lasting access given')})")
        granted = set(data.get("scope", "").split())
        if missing := [s for s in SCOPES.split() if s.endswith(".readonly") and s not in granted]:
            what = " and ".join("calendars" if "calendar" in s else "contacts" for s in missing)
            raise AuthError(f"Access to {what} was not ticked on Google's page. Sign in again and tick it.")
        return {"refresh_token": data["refresh_token"]}


class Google:
    def __init__(self, client_id: str, client_secret: str, secret: dict, addresses: list[str] = ()):
        self.client = (client_id, client_secret)
        self.secret = secret
        self.me = {a.lower() for a in addresses}
        self.http = Http()
        self._access: tuple[str, float] | None = None
        self._lock = threading.Lock()

    def _token(self) -> str:
        with self._lock:
            return self._fresh_token()

    def _fresh_token(self) -> str:
        if self._access and self._access[1] > time.monotonic():
            return self._access[0]
        data = self.http.json("POST", TOKEN, ok=(200, 400, 401), data={
            "client_id": self.client[0], "client_secret": self.client[1],
            "refresh_token": self.secret.get("refresh_token", ""), "grant_type": "refresh_token"})
        if "access_token" not in data:
            raise AuthError("Google ended the sign-in; sign in again")
        self._access = (data["access_token"], time.monotonic() + int(data.get("expires_in", 3600)) - 120)
        return self._access[0]

    def _get(self, url: str, **params) -> dict:
        return self.http.json("GET", url, params=params, headers={"Authorization": f"Bearer {self._token()}"})

    def _pages(self, url: str, key: str, **params) -> list[dict]:
        out: list[dict] = []
        for _ in range(1000):
            page = self._get(url, **params)
            out += page.get(key) or []
            if not page.get("nextPageToken"):
                return out
            params["pageToken"] = page["nextPageToken"]
        raise ReadError("Google's list has no end")

    def collections(self, kind: str) -> list[Collection]:
        if kind == "contacts":
            return [Collection("contacts", "Contacts", kind)]
        out = []
        for c in self._pages(f"{CALENDAR}/users/me/calendarList", "items", maxResults=250):
            if c.get("accessRole") == "freeBusyReader":
                continue  # busy times only, no meetings to write
            if c.get("primary"):
                self.me.add(c["id"].lower())
            holidays = c["id"].endswith("@group.v.calendar.google.com")
            subscribed = c["id"].endswith("@import.calendar.google.com")
            out.append(Collection(c["id"], c.get("summaryOverride") or c.get("summary") or c["id"], kind,
                                  not (holidays or subscribed),
                                  "holidays or birthdays" if holidays else "subscribed" if subscribed else ""))
        return sorted(out, key=lambda c: (c.title, c.id))

    # --- Events

    def read_events(self, ids: list[str], window: Window) -> Records:
        present = [c for c in self.collections("calendars") if c.id in set(ids)]
        if missing := len(set(ids)) - len(present):
            raise ReadError(f"{missing} chosen calendars are missing")
        out = Records()
        for c in present:
            events = self._pages(
                f"{CALENDAR}/calendars/{quote(c.id, safe='')}/events", "items", singleEvents="true",
                timeMin=window.start.isoformat(), timeMax=window.end.isoformat(), maxResults=2500,
                maxAttendees=200, showDeleted="false",
                eventTypes=["default", "focusTime", "fromGmail", "outOfOffice"])
            bad = []
            for e in events:
                try:
                    if (r := self._event(e, c.title, window)):
                        out.records.append(r)
                except Exception:
                    bad.append(e)
            if bad:
                # The series too: one odd occurrence must not cost the others.
                out.unreadable += [e["iCalUID"] for e in bad if e.get("iCalUID")]
                out.problems.append(f"{c.title}: {len(bad)} events could not be read and were left as they were")
        out.records = once_per_uid(out.records)
        return out

    def _event(self, e: dict, calendar: str, window: Window) -> dict | None:
        if e.get("status") == "cancelled":
            return None
        start, zone = self._time(e["start"], window)
        end, _ = self._time(e["end"], window)
        if zone:
            end = end.astimezone(start.tzinfo)
        if not window.holds(start, end):
            return None
        uid = e["iCalUID"]
        if e.get("recurringEventId"):
            uid = occurrence_uid(uid, self._time(e.get("originalStartTime") or e["start"], window)[0], window)

        def person(p: dict) -> Person:
            email = p.get("email")
            return Person(p.get("displayName"), email, bool(p.get("self") or (email or "").lower() in self.me),
                          bool(p.get("resource")))

        attendees = [person(a) for a in e.get("attendees") or []]
        return compact({
            "uid": uid, "title": (e.get("summary") or "").strip() or "Untitled", **timing(start, end, zone),
            "location": e.get("location"), "url": e.get("hangoutLink") or _video(e), "calendar": calendar,
            "notes": e.get("description"),
            "attendees": people(person(e["organizer"]), attendees) if attendees and e.get("organizer")
            and not (e["organizer"].get("email") or "").endswith("@group.calendar.google.com")
            else people(None, attendees),
        })

    @staticmethod
    def _time(t: dict, window: Window) -> tuple[date | datetime, str | None]:
        if "date" in t:
            return date.fromisoformat(t["date"]), None
        at = datetime.fromisoformat(t["dateTime"])
        zone = zone_or_none(t.get("timeZone")) or window.home
        return at.astimezone(zone), zone.key

    # --- Contacts

    def read_contacts(self, ids: list[str]) -> Records:
        out = Records()
        for p in self._pages(f"{PEOPLE}/people/me/connections", "connections", pageSize=1000,
                             personFields=PERSON_FIELDS):
            try:
                out.records.append(contact(p))
            except Exception:
                out.unreadable.append(p.get("resourceName", ""))
                out.problems.append(f"1 contact could not be read and was left as it was ({p.get('resourceName')})")
        return out

    def stamp(self, kind: str, ids: list[str]) -> str | None:
        if kind == "contacts":
            page = self._get(f"{PEOPLE}/people/me/connections", pageSize=1, personFields="metadata",
                             sortOrder="LAST_MODIFIED_DESCENDING")
            newest = [p.get("etag") for p in page.get("connections") or []]
            return f"{page.get('totalItems', page.get('totalPeople'))} {newest}"
        return "\n".join(str(self._get(f"{CALENDAR}/calendars/{quote(i, safe='')}/events", maxResults=1,
                                       fields="updated").get("updated")) for i in sorted(ids))


def _video(e: dict) -> str | None:
    points = (e.get("conferenceData") or {}).get("entryPoints") or []
    return next((p.get("uri") for p in points if p.get("entryPointType") == "video"), None)


def _main(items: list[dict] | None) -> dict:
    """The primary of a list, or its first."""
    items = items or []
    return next((i for i in items if (i.get("metadata") or {}).get("primary")), items[0] if items else {})


def _date(d: dict | None) -> str | None:
    if not d or not d.get("month") or not d.get("day"):
        return None
    year = f"{d['year']:04d}" if d.get("year") else "-"
    return f"{year}-{d['month']:02d}-{d['day']:02d}"


def contact(p: dict) -> dict:
    def many(key: str, value) -> list[dict]:
        return [labeled(label_slug(i.get("type")), v) for i in p.get(key) or [] if (v := value(i))]

    org = _main(p.get("organizations"))
    emails = many("emailAddresses", lambda i: i.get("value"))
    nickname = _main(p.get("nicknames")).get("value")
    return compact({
        "uid": p["resourceName"],
        "name": " ".join((_main(p.get("names")).get("displayName") or org.get("name") or nickname
                          or (emails[0]["value"] if emails else "Untitled")).split()),
        "nickname": nickname, "org": org.get("name"), "department": org.get("department"),
        "job_title": org.get("title"),
        "phones": many("phoneNumbers", lambda i: i.get("value")),
        "emails": emails,
        "addresses": many("addresses", _address),
        "urls": many("urls", lambda i: i.get("value")),
        "birthday": next((d for b in p.get("birthdays") or [] if (d := _date(b.get("date")))), None),
        "dates": many("events", lambda i: _date(i.get("date"))),
        "related": many("relations", lambda i: i.get("person")),
        "im": [labeled(im_service(i.get("protocol")) or label_slug(i.get("type")), i["username"])
               for i in p.get("imClients") or [] if i.get("username")],
    })


def _address(a: dict) -> list[str]:
    if any(a.get(k) for k in ("streetAddress", "city", "postalCode")):
        return address_lines([a.get("poBox") or "", a.get("extendedAddress") or "", a.get("streetAddress") or ""],
                             a.get("city") or "", a.get("region") or "", a.get("postalCode") or "",
                             a.get("country") or "", a.get("countryCode"))
    return [l.strip() for l in re.split(r"\n", a.get("formattedValue") or "") if l.strip()]
