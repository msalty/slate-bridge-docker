"""What every connector shares: its result types, its one way to fail, the
window, label slugs, and the rules for who is on a meeting."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from dateutil.relativedelta import relativedelta

UTC = timezone.utc


class ReadError(Exception):
    """A read that did not complete. Nothing is deleted on one, so anything
    short of the whole answer must end up here, never as a shorter list."""


class AuthError(ReadError):
    """The account refused the stored sign-in."""


@dataclass
class Collection:
    """A calendar or an address book."""

    id: str
    title: str
    kind: str  # "calendars" or "contacts"
    default: bool = True
    note: str = ""


@dataclass
class Records:
    """A complete read. `unreadable` holds ids that are there upstream but
    could not be understood: their files are kept, not taken for cancelled."""

    records: list[dict] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def add(self, other: "Records") -> None:
        self.records += other.records
        self.unreadable += other.unreadable
        self.problems += other.problems


@dataclass(frozen=True)
class Window:
    """A month back and three ahead unless set otherwise, in the home zone.
    Fixed to whole days, so runs on the same day ask for the same thing."""

    start: datetime
    end: datetime
    home: ZoneInfo

    @classmethod
    def around(cls, now: datetime, home: ZoneInfo, back: int = 1, ahead: int = 3) -> "Window":
        today = now.astimezone(home).date()
        return cls(cls._midnight(today - relativedelta(months=back), home),
                   cls._midnight(today + relativedelta(months=ahead), home), home)

    @staticmethod
    def _midnight(d: date, home: ZoneInfo) -> datetime:
        return datetime(d.year, d.month, d.day, tzinfo=home)

    def instant(self, value: date | datetime) -> datetime:
        """A date, or a time with no zone, is the home zone's."""
        if not isinstance(value, datetime):
            return self._midnight(value, self.home)
        return value if value.tzinfo else value.replace(tzinfo=self.home)

    def holds(self, start: date | datetime, end: date | datetime) -> bool:
        a, b = (self.instant(x).astimezone(UTC) for x in (start, end))
        lo, hi = self.start.astimezone(UTC), self.end.astimezone(UTC)
        return a < hi and (b > lo or (a == b and a >= lo))


# --- Occurrences ------------------------------------------------------------

def occurrence_uid(series: str, original: date | datetime, window: Window) -> str:
    """slate-bridge-mac's scheme: the event's own id, then the occurrence's
    original start, which a moved occurrence keeps."""
    if not isinstance(original, datetime):
        return f"{series}/{original:%Y%m%d}"
    return f"{series}/{window.instant(original).astimezone(UTC):%Y%m%dT%H%M%SZ}"


def wall(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S" if dt.second else "%Y-%m-%dT%H:%M")


def timing(start: date | datetime, end: date | datetime, zone: str | None) -> dict:
    """`start`, `end` and `tz` as the file writes them. An all-day `end` comes
    in exclusive, as every provider gives it, and goes out inclusive."""
    if not isinstance(start, datetime):
        return {"start": start.isoformat(), "end": max(start, end - timedelta(days=1)).isoformat()}
    out = {"start": wall(start), "end": wall(max(start, end))}
    if zone:
        out["tz"] = zone
    return out


def zone_or_none(name: str | None) -> ZoneInfo | None:
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except Exception:  # unknown, malformed, or a directory of the tz database
        return None


@dataclass
class Person:
    name: str | None = None
    email: str | None = None
    me: bool = False
    resource: bool = False  # a room or equipment: booked, not invited


def people(organizer: Person | None, attendees: list[Person]) -> list[dict]:
    """Organizer first, then by name and address: the order a server lists
    them in is no reason to rewrite a file."""
    rest = sorted(attendees, key=lambda p: ((p.name or "").lower(), (p.email or "").lower()))
    out, seen = [], set()
    for p in ([organizer] if organizer else []) + rest:
        if p.resource or not (p.name or p.email):
            continue
        key = (p.email or "").lower()
        if key and key in seen:
            continue
        seen.add(key)
        item = {k: v for k, v in (("name", p.name), ("email", p.email)) if v}
        if p.me:
            item["me"] = True
        out.append(item)
    return out


def once_per_uid(records: list[dict]) -> list[dict]:
    """A meeting in two of an account's calendars is written once, from the
    first of them."""
    seen: set[str] = set()
    return [r for r in records if not (r["uid"] in seen or seen.add(r["uid"]))]


def compact(record: dict) -> dict:
    return {k: v for k, v in record.items() if v not in (None, "", [])}


# --- Labels -----------------------------------------------------------------

NOT_LABELS = {"internet", "pref", "null", "x-internet", "voice"}


def slug(raw: str | None) -> str | None:
    """The engine's `Labels.slug`: "Lake house" is `lake_house`."""
    return re.sub(r"[^a-z0-9]+", "_", (raw or "").lower()).strip("_") or None


def label_slug(raw: str | None) -> str | None:
    """A label from any provider: Apple's `_$!<HomeFAX>!$_` and Google's
    `homeFax` are both `home_fax`; the owner's own are slugged as typed."""
    if not raw or raw.lower() in NOT_LABELS:
        return None
    if m := re.fullmatch(r"_\$!<(.*)>!\$_", raw):
        raw = _split_camel(m[1])
    elif re.fullmatch(r"[a-z]+(?:[A-Z][a-z]+)+", raw):
        raw = _split_camel(raw)
    found = slug(raw)
    return "homepage" if found == "home_page" else found  # Apple's one label that is a word


def _split_camel(s: str) -> str:
    return re.sub(r"(?<=[^A-Z\s])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", s)


def labeled(label: str | None, value) -> dict:
    return {"label": label, "value": value} if label else {"value": value}


# --- HTTP -------------------------------------------------------------------

class Http:
    """HTTPS with timeouts, a few polite retries, and every failure a
    ReadError that names the host and never the credentials."""

    TIMEOUT = (15, 90)
    RETRIES = 2

    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "slate-bridge/1"
        # A stray ~/.netrc must not replace an account's own sign-in.
        self.session.trust_env = True
        self.session.auth = _NoAuth()

    def request(self, method: str, url: str, ok: tuple[int, ...] = (200,), **kw) -> requests.Response:
        host = requests.utils.urlparse(url).hostname or url
        for attempt in range(self.RETRIES + 1):
            last = attempt == self.RETRIES
            try:
                r = self.session.request(method, url, timeout=self.TIMEOUT, allow_redirects=False, **kw)
            except requests.RequestException as e:
                if last:
                    raise ReadError(f"{host} could not be reached ({type(e).__name__})") from None
                time.sleep(1 + attempt)
                continue
            if r.status_code in (429, 502, 503, 504) and r.status_code not in ok and not last:
                wait = r.headers.get("Retry-After", "")
                time.sleep(min(int(wait), 20) if wait.isdigit() else 2 * (attempt + 1))
                continue
            break
        if r.status_code in ok:
            return r
        if r.status_code == 401:
            raise AuthError(f"{host} refused the sign-in")
        raise ReadError(f"{host} answered {r.status_code}")

    def json(self, method: str, url: str, **kw) -> dict:
        r = self.request(method, url, **kw)
        try:
            data = r.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise ReadError(f"{requests.utils.urlparse(url).hostname} sent something that is not JSON")
        return data


class _NoAuth(requests.auth.AuthBase):
    def __call__(self, r):
        return r
