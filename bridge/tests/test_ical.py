"""iCalendar to records, by the rules slate-bridge-mac keeps."""

import pytest

from slate_bridge import ical
from slate_bridge.common import ReadError

ME = {"mike@example.com"}


def feed(*events, extra=""):
    body = "".join(f"BEGIN:VEVENT\n{e.strip()}\nEND:VEVENT\n" for e in events)
    return f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:x\n{extra}{body}END:VCALENDAR\n".replace("\n", "\r\n").encode()


def read(window, *events, **kw):
    return ical.read(feed(*events, **kw), "Work", ME, window)


def one(window, *events, **kw):
    r = read(window, *events, **kw)
    assert not r.problems
    assert len(r.records) == 1
    return r.records[0]


def test_zoned_event(window):
    assert one(window, """UID:a@x
DTSTART;TZID=Asia/Tokyo:20261001T003000
DTEND;TZID=Asia/Tokyo:20261001T010000
SUMMARY:Tokyo sync
LOCATION:Room 4B
URL:https://meet.example/abc
DESCRIPTION:Line one\\nLine two\\, still""") == {
        "uid": "a@x", "title": "Tokyo sync", "start": "2026-10-01T00:30", "end": "2026-10-01T01:00",
        "tz": "Asia/Tokyo", "location": "Room 4B", "url": "https://meet.example/abc", "calendar": "Work",
        "notes": "Line one\nLine two, still"}


def test_floating_event_has_no_zone(window):
    r = one(window, "UID:a\nDTSTART:20260921T093000\nDURATION:PT30M\nSUMMARY:x")
    assert (r["start"], r["end"], "tz" in r) == ("2026-09-21T09:30", "2026-09-21T10:00", False)


@pytest.mark.parametrize("end, last", [("DTEND;VALUE=DATE:20260922", "2026-09-21"),
                                       ("DTEND;VALUE=DATE:20260923", "2026-09-22"),
                                       ("DTEND;VALUE=DATE:20260921", "2026-09-21"),
                                       ("SUMMARY:no end", "2026-09-21")])
def test_all_day_end_is_inclusive(window, end, last):
    r = one(window, f"UID:a\nDTSTART;VALUE=DATE:20260921\n{end}")
    assert (r["start"], r["end"], "tz" in r) == ("2026-09-21", last, False)


def test_windows_zone_name(window):
    r = one(window, "UID:a\nDTSTART;TZID=Eastern Standard Time:20260921T093000\nDURATION:PT1H")
    assert (r["start"], r["tz"]) == ("2026-09-21T09:30", "America/New_York")


def test_zone_only_the_file_defines_goes_on_the_home_clock(window):
    zone = """BEGIN:VTIMEZONE
TZID:Our Office
BEGIN:STANDARD
DTSTART:19700101T000000
TZOFFSETFROM:+0300
TZOFFSETTO:+0300
END:STANDARD
END:VTIMEZONE
"""
    r = one(window, "UID:a\nDTSTART;TZID=Our Office:20260921T163000\nDTEND;TZID=Our Office:20260921T170000", extra=zone)
    assert (r["start"], r["end"], r["tz"]) == ("2026-09-21T09:30", "2026-09-21T10:00", "America/New_York")


SERIES = """UID:s@x
DTSTART;TZID=America/New_York:20260901T093000
DTEND;TZID=America/New_York:20260901T100000
RRULE:FREQ=WEEKLY;COUNT=5
EXDATE;TZID=America/New_York:20260908T093000
SUMMARY:Standup"""
MOVED = """UID:s@x
RECURRENCE-ID;TZID=America/New_York:20260915T093000
DTSTART;TZID=America/New_York:20260916T110000
DTEND;TZID=America/New_York:20260916T113000
SUMMARY:Standup, moved"""
CANCELLED = """UID:s@x
RECURRENCE-ID:20260922T133000Z
DTSTART;TZID=America/New_York:20260922T093000
STATUS:CANCELLED
SUMMARY:Standup"""


def test_series_with_moved_cancelled_and_excluded(window):
    r = read(window, SERIES, MOVED, CANCELLED)
    assert [(x["uid"], x["start"], x["title"]) for x in r.records] == [
        ("s@x/20260901T133000Z", "2026-09-01T09:30", "Standup"),
        ("s@x/20260915T133000Z", "2026-09-16T11:00", "Standup, moved"),  # its uid keeps the original start
        ("s@x/20260929T133000Z", "2026-09-29T09:30", "Standup")]


def test_series_keeps_its_clock_across_daylight_saving(window):
    r = read(window, "UID:s\nDTSTART;TZID=America/New_York:20261025T090000\nDURATION:PT1H\n"
                     "RRULE:FREQ=WEEKLY;COUNT=3")
    assert [x["start"][11:] for x in r.records] == ["09:00"] * 3
    assert [x["uid"] for x in r.records] == ["s/20261025T130000Z", "s/20261101T140000Z", "s/20261108T140000Z"]


def test_all_day_series(window):
    r = read(window, "UID:s\nDTSTART;VALUE=DATE:20260901\nRRULE:FREQ=DAILY;COUNT=2")
    assert [(x["uid"], x["end"]) for x in r.records] == [("s/20260901", "2026-09-01"), ("s/20260902", "2026-09-02")]


def test_one_invited_occurrence_without_its_series(window):
    assert one(window, MOVED)["uid"] == "s@x/20260915T133000Z"


def test_cancelled_event_has_no_record(window):
    r = read(window, "UID:a\nDTSTART:20260921T093000Z\nSTATUS:CANCELLED")
    assert (r.records, r.unreadable) == ([], [])


def test_window_edges(window):
    event = "UID:{0}\nDTSTART;VALUE=DATE:{0}\nSUMMARY:x"
    days = ["20260820", "20260821", "20261220", "20261221"]
    r = read(window, *(event.format(d) for d in days))
    assert [x["uid"] for x in r.records] == ["20260821", "20261220"]


def test_attendees(window):
    r = one(window, """UID:a
DTSTART:20260921T093000Z
ORGANIZER;CN=Zoe:mailto:zoe@example.com
ATTENDEE;CN=Zoe:mailto:ZOE@example.com
ATTENDEE;CN=Mike:MAILTO:Mike@example.com
ATTENDEE;CN=Room 4;CUTYPE=ROOM:mailto:room4@example.com
ATTENDEE;CN="Doe, Jane":mailto:jane%2Bwork@example.com
ATTENDEE:mailto:adam@example.com""")
    assert r["attendees"] == [
        {"name": "Zoe", "email": "zoe@example.com"}, {"email": "adam@example.com"},
        {"name": "Doe, Jane", "email": "jane+work@example.com"},
        {"name": "Mike", "email": "Mike@example.com", "me": True}]


@pytest.mark.parametrize("bad", ["DTSTART:garbage", "SUMMARY:no start", "DTSTART:20260901T090000Z\nRRULE:FREQ=BOGUS",
                                 "DTSTART:20260901T090000\nRRULE:FREQ=DAILY;COUNT=2\nEXDATE:junk",
                                 "DTSTART:20260901T090000Z\nRRULE:FREQ=SECONDLY"])
def test_unreadable_event_is_held_and_spoils_no_other(window, bad):
    r = read(window, f"UID:bad\n{bad}", "UID:good\nDTSTART:20260921T093000Z")
    assert [x["uid"] for x in r.records] == ["good"]
    assert r.unreadable == ["bad"]
    assert "bad" in r.problems[0]


def test_garbled_object_is_held_by_its_uid_or_fails(window):
    assert ical.read(b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:x\r\nEND:VCALENDAR\r\n", "Work", ME, window).unreadable == ["x"]
    with pytest.raises(ReadError):
        ical.read(b"<html>", "Work", ME, window)
