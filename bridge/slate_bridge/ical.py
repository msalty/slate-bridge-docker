"""iCalendar to records: recurrence expanded, moved and cancelled occurrences
resolved, times on the wall clock they were written in."""

from __future__ import annotations

import re
import warnings
from datetime import date, datetime, timedelta
from urllib.parse import unquote

import icalendar
import recurring_ical_events

from .common import (Person, ReadError, Records, Window, compact, occurrence_uid, people, timing,
                     zone_or_none)

# The library's notes on odd time zone names are not worth a line in the log.
warnings.filterwarnings("ignore", module=r"icalendar\..*")


def read(data: bytes, calendar: str, me: set[str], window: Window) -> Records:
    """Every occurrence in the window from one iCalendar object or feed."""
    try:
        cal = icalendar.Calendar.from_ical(data)
    except Exception:
        # One object among many: its files are kept if it says whose they are.
        uids = _raw_uids(data)
        if not uids:
            raise ReadError("an event could not be read") from None
        return Records(unreadable=uids, problems=[_unreadable(uids)])

    zones = [c for c in cal.subcomponents if c.name == "VTIMEZONE"]
    series: dict[str, list] = {}
    nameless = 0
    for ev in cal.walk("VEVENT"):
        uid = _text(ev, "UID")
        if uid:
            series.setdefault(uid, []).append(ev)
        else:
            nameless += 1
    out = Records()
    if nameless:
        out.problems.append(f"{nameless} events have no identifier; skipped")
    bad = []
    for uid, events in series.items():
        # Each series alone, so one that cannot be read spoils no other.
        try:
            out.records += _series(uid, events, zones, cal, calendar, me, window)
        except Exception:
            bad.append(uid)
    if bad:
        out.unreadable += bad
        out.problems.append(_unreadable(bad))
    return out


def _unreadable(uids: list[str]) -> str:
    n = len(uids)
    return (f"{n} event{'s' if n > 1 else ''} could not be read and "
            f"{'were' if n > 1 else 'was'} left as {'they were' if n > 1 else 'it was'} "
            f"({', '.join(uids[:3])}{'…' if n > 3 else ''})")


def _raw_uids(data: bytes) -> list[str]:
    text = re.sub(r"\r?\n[ \t]", "", data.decode("utf-8", "replace"))
    return sorted({m.strip() for m in re.findall(r"(?im)^UID(?:;[^:\r\n]*)?:(.+)$", text)} - {""})


def _series(uid: str, events: list, zones: list, source, calendar: str, me: set[str], window: Window) -> list[dict]:
    recurring = False
    for ev in events:
        if rule := ev.get("RRULE"):
            for one in rule if isinstance(rule, list) else [rule]:
                if set(one.get("FREQ", [])) & {"SECONDLY", "MINUTELY"}:
                    raise ValueError("repeats too often")
        recurring = recurring or any(k in ev for k in ("RRULE", "RDATE", "RECURRENCE-ID"))

    cal = icalendar.Calendar()
    # Some feeds give times in UTC and name the real zone here.
    if zone := source.get("X-WR-TIMEZONE"):
        cal.add("X-WR-TIMEZONE", zone)
    for c in zones + events:
        cal.add_component(c)
    pad = timedelta(days=2)  # dates and floating times are not UTC's: filtered exactly below
    found = recurring_ical_events.of(cal, keep_recurrence_attributes=True).between(
        window.start - pad, window.end + pad)
    out = []
    for ev in found:
        if str(ev.get("STATUS", "")).upper() == "CANCELLED":
            continue
        start, end = ev.start, ev.end
        if not window.holds(start, end):
            continue
        original = ev["RECURRENCE-ID"].dt if "RECURRENCE-ID" in ev else start
        out.append(_record(ev, occurrence_uid(uid, original, window) if recurring else uid,
                           start, end, calendar, me, window))
    return sorted(out, key=lambda r: r["uid"])


def _record(ev, uid: str, start, end, calendar: str, me: set[str], window: Window) -> dict:
    zone = None
    if isinstance(start, datetime) and start.tzinfo:
        zone = getattr(start.tzinfo, "key", None) or ("UTC" if start.utcoffset() == timedelta(0)
                                                      and start.tzname() == "UTC" else None)
        if not zone_or_none(zone):
            # A zone only this file defines: the same instant on the home clock.
            zone, start = window.home.key, start.astimezone(window.home)
        end = window.instant(end).astimezone(start.tzinfo)
    return compact({
        "uid": uid,
        "title": _text(ev, "SUMMARY") or "Untitled",
        **timing(start, end, zone),
        "location": _text(ev, "LOCATION"),
        "url": _text(ev, "URL") or _text(ev, "X-GOOGLE-CONFERENCE"),
        "calendar": calendar,
        "notes": _text(ev, "DESCRIPTION"),
        "attendees": people(*_people(ev, me)),
    })


def _people(ev, me: set[str]) -> tuple[Person | None, list[Person]]:
    def many(key):
        v = ev.get(key)
        return [] if v is None else v if isinstance(v, list) else [v]

    def person(v) -> Person:
        params = getattr(v, "params", {})
        email = _email(str(v)) or _email(str(params.get("EMAIL", "")))
        name = str(params.get("CN", "")).strip().strip('"') or None
        return Person(name, email, bool(email and email.lower() in me),
                      str(params.get("CUTYPE", "")).upper() in ("ROOM", "RESOURCE"))

    organizer = many("ORGANIZER")
    return (person(organizer[0]) if organizer else None), [person(a) for a in many("ATTENDEE")]


def _email(url: str) -> str | None:
    s = unquote(re.sub(r"(?i)^mailto:", "", url.strip()))
    return s if "@" in s and "/" not in s and ":" not in s else None


def _text(ev, key: str) -> str | None:
    v = ev.get(key)
    if isinstance(v, list):  # a property that should not repeat: the first
        v = v[0] if v else None
    return (str(v).strip() or None) if v is not None else None
