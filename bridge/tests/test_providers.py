"""Google and Microsoft: their JSON to records. The answers are written from
their API documentation, not recorded from an account."""

import re

import pytest
from conftest import FakeHttp

from slate_bridge import google, microsoft
from slate_bridge.common import AuthError, ReadError
from slate_bridge.feed import Feed

TOKEN = {"access_token": "t", "expires_in": 3600}


def make_google(*routes):
    g = google.Google("id", "secret", {"refresh_token": "r"})
    g.http = FakeHttp([(google.TOKEN, TOKEN), *routes])
    return g


LIST = {"items": [{"id": "me@example.com", "summary": "Work", "primary": True, "accessRole": "owner"},
                  {"id": "en.usa#holiday@group.v.calendar.google.com", "summary": "Holidays", "accessRole": "reader"},
                  {"id": "busy@example.com", "summary": "Busy", "accessRole": "freeBusyReader"}]}


def test_google_calendars():
    g = make_google((f"{google.CALENDAR}/users/me/calendarList", LIST))
    assert [(c.title, c.default) for c in g.collections("calendars")] == [("Holidays", False), ("Work", True)]


def test_google_events_over_two_pages(window):
    one = {"iCalUID": "one@google.com", "id": "one", "status": "confirmed", "summary": "Design review",
           "start": {"dateTime": "2026-09-21T06:30:00-07:00", "timeZone": "America/New_York"},
           "end": {"dateTime": "2026-09-21T07:00:00-07:00", "timeZone": "America/New_York"},
           "hangoutLink": "https://meet.google.com/abc", "organizer": {"email": "zoe@example.com", "displayName": "Zoe"},
           "attendees": [{"email": "me@example.com", "self": True}, {"email": "room@example.com", "resource": True},
                         {"email": "jane@example.com", "displayName": "Jane Doe"}]}
    two = {"iCalUID": "s@google.com", "id": "s_1", "recurringEventId": "s", "status": "confirmed",
           "start": {"date": "2026-09-22"}, "end": {"date": "2026-09-24"}, "originalStartTime": {"date": "2026-09-21"}}
    odd = {"iCalUID": "odd@google.com", "start": {}, "end": {}}

    def events(url, kw):
        return {"items": [two, odd]} if kw["params"].get("pageToken") else {"items": [one], "nextPageToken": "2"}

    g = make_google((f"{google.CALENDAR}/users", LIST), (f"{google.CALENDAR}/calendars/me%40example.com/events", events))
    r = g.read_events(["me@example.com"], window)
    assert r.records == [
        {"uid": "one@google.com", "title": "Design review", "start": "2026-09-21T09:30", "end": "2026-09-21T10:00",
         "tz": "America/New_York", "url": "https://meet.google.com/abc", "calendar": "Work",
         "attendees": [{"name": "Zoe", "email": "zoe@example.com"}, {"email": "me@example.com", "me": True},
                       {"name": "Jane Doe", "email": "jane@example.com"}]},
        {"uid": "s@google.com/20260921", "title": "Untitled", "start": "2026-09-22", "end": "2026-09-23",
         "calendar": "Work"}]
    assert r.unreadable == ["odd@google.com"]


def test_google_missing_calendar_and_ended_sign_in_fail(window):
    g = make_google((f"{google.CALENDAR}/users", LIST))
    with pytest.raises(ReadError, match="missing"):
        g.read_events(["gone@example.com"], window)
    g = make_google()
    g.http.routes = [(google.TOKEN, {"error": "invalid_grant"})]
    with pytest.raises(AuthError, match="sign in again"):
        g.read_contacts(["contacts"])


def test_google_contact():
    assert google.contact({
        "resourceName": "people/c1", "names": [{"displayName": "Jane Doe"}],
        "organizations": [{"name": "Old"}, {"name": "Example Corp", "title": "Head", "metadata": {"primary": True}}],
        "phoneNumbers": [{"value": "+1 555", "type": "homeFax"}, {"value": "+2 555", "type": "Lake house"}],
        "emailAddresses": [{"value": "jane@example.com"}],
        "addresses": [{"type": "work", "formattedValue": "Somewhere\nPortugal"},
                      {"type": "home", "streetAddress": "12 Rua Augusta", "city": "Lisboa", "postalCode": "1100-053",
                       "country": "Portugal"}],
        "urls": [{"value": "https://jane.example", "type": "homePage"}],
        "birthdays": [{"date": {"month": 3, "day": 2}}], "events": [{"type": "anniversary", "date": {
            "year": 2010, "month": 6, "day": 14}}],
        "relations": [{"person": "Sam", "type": "spouse"}],
        "imClients": [{"username": "jane", "protocol": "googleTalk"}]}) == {
        "uid": "people/c1", "name": "Jane Doe", "org": "Example Corp", "job_title": "Head",
        "phones": [{"label": "home_fax", "value": "+1 555"}, {"label": "lake_house", "value": "+2 555"}],
        "emails": [{"value": "jane@example.com"}],
        "addresses": [{"label": "work", "value": ["Somewhere", "Portugal"]},
                      {"label": "home", "value": ["12 Rua Augusta", "1100-053 Lisboa", "Portugal"]}],
        "urls": [{"label": "homepage", "value": "https://jane.example"}], "birthday": "--03-02",
        "dates": [{"label": "anniversary", "value": "2010-06-14"}], "related": [{"label": "spouse", "value": "Sam"}],
        "im": [{"label": "google_talk", "value": "jane"}]}


def test_google_sign_in_asks_for_no_more_than_reading():
    s = google.SignIn("id", "secret", "http://127.0.0.1:8787")
    assert "code_challenge_method=S256" in s.url and s.state in s.url
    assert set(re.findall(r"auth%2F(\S+?)(?:\+|&)", s.url)) == {"calendar.readonly", "contacts.readonly"}


def make_microsoft(*routes, saved=None):
    m = microsoft.Microsoft("id", "", {"refresh_token": "r"}, save=lambda s: saved.append(s) if saved is not None else None)
    m.http = FakeHttp([(microsoft.LOGIN, {**TOKEN, "refresh_token": "next"}),
                       (f"{microsoft.GRAPH}/me?", {}), *routes])
    return m


GRAPH_ME = {"mail": "Me@example.com", "userPrincipalName": "me@tenant.example"}


def graph_event(**kw):
    return {"iCalUId": "ical-1", "type": "singleInstance", "subject": "Design review", "isAllDay": False,
            "isCancelled": False, "start": {"dateTime": "2026-09-21T13:30:00.0000000", "timeZone": "UTC"},
            "end": {"dateTime": "2026-09-21T14:00:00.0000000", "timeZone": "UTC"},
            "originalStartTimeZone": "Eastern Standard Time", **kw}


def person(name, address, **kw):
    return {"emailAddress": {"name": name, "address": address}, **kw}


def test_microsoft_events(window):
    events = [
        graph_event(location={"displayName": "Room 4B"}, body={"content": "Walk through\r\n"},
                    onlineMeeting={"joinUrl": "https://teams.microsoft.com/l/x"}, organizer=person("Zoe", "zoe@example.com"),
                    attendees=[person("Me", "me@example.com"), person("Room", "r@example.com", type="resource")]),
        graph_event(iCalUId="ical-2", type="exception", seriesMasterId="M", originalStart="2026-09-20T13:30:00Z"),
        graph_event(iCalUId="ical-3", isAllDay=True, start={"dateTime": "2026-09-21T00:00:00.0000000"},
                    end={"dateTime": "2026-09-22T00:00:00.0000000"}),
        graph_event(iCalUId="ical-4", isCancelled=True)]

    def view(url, kw):
        return {"value": events[2:]} if "skip" in url else {
            "value": events[:2], "@odata.nextLink": f"{microsoft.GRAPH}/me/calendars/C/calendarView?skip=2"}

    saved = []
    m = make_microsoft((f"{microsoft.GRAPH}/me/calendars/C/calendarView", view),
                       (f"{microsoft.GRAPH}/me/calendars", {"value": [
                           {"id": "C", "name": "Calendar", "isDefaultCalendar": True}, {"id": "B", "name": "Birthdays"}]}),
                       (f"{microsoft.GRAPH}/me", GRAPH_ME), saved=saved)
    assert [(c.title, c.default) for c in m.collections("calendars")] == [("Birthdays", False), ("Calendar", True)]
    r = m.read_events(["C"], window)
    assert not r.problems
    assert r.records == [
        {"uid": "ical-1", "title": "Design review", "start": "2026-09-21T09:30", "end": "2026-09-21T10:00",
         "tz": "America/New_York", "location": "Room 4B", "url": "https://teams.microsoft.com/l/x",
         "calendar": "Calendar", "notes": "Walk through",
         "attendees": [{"name": "Zoe", "email": "zoe@example.com"}, {"name": "Me", "email": "me@example.com", "me": True}]},
        {"uid": "M/20260920T133000Z", "title": "Design review", "start": "2026-09-21T09:30", "end": "2026-09-21T10:00",
         "tz": "America/New_York", "calendar": "Calendar"},
        {"uid": "ical-3", "title": "Design review", "start": "2026-09-21", "end": "2026-09-21", "calendar": "Calendar"}]
    assert saved == [{"refresh_token": "next"}]


def test_microsoft_page_without_a_list_fails(window):
    m = make_microsoft((f"{microsoft.GRAPH}/me/contactFolders", {"value": []}),
                       (f"{microsoft.GRAPH}/me/contacts", {"unexpected": True}))
    with pytest.raises(ReadError, match="part of a list"):
        m.read_contacts(["contacts"])


def test_microsoft_does_not_follow_a_link_elsewhere(window):
    m = make_microsoft((f"{microsoft.GRAPH}/me/contactFolders", {"value": [], "@odata.nextLink": "https://evil.example/"}))
    with pytest.raises(ReadError, match="another site"):
        m.collections("contacts")


def test_microsoft_contact():
    assert microsoft.contact({
        "id": "1", "displayName": "Jane Doe", "companyName": "Example Corp", "mobilePhone": "+1", "businessPhones": ["+2"],
        "homePhones": [], "emailAddresses": [{"address": "jane@example.com", "name": "Jane"}],
        "businessAddress": {"street": "1 Main St", "city": "Springfield", "state": "IL", "postalCode": "62701",
                            "countryOrRegion": "USA"}, "homeAddress": {}, "birthday": "1604-03-02T11:59:00Z",
        "spouseName": "Sam", "children": ["Kit"]}) == {
        "uid": "1", "name": "Jane Doe", "org": "Example Corp",
        "phones": [{"label": "mobile", "value": "+1"}, {"label": "work", "value": "+2"}],
        "emails": [{"value": "jane@example.com"}],
        "addresses": [{"label": "work", "value": ["1 Main St", "Springfield IL 62701", "USA"]}],
        "birthday": "--03-02", "related": [{"label": "spouse", "value": "Sam"}, {"label": "child", "value": "Kit"}]}


class Answer:
    status_code = 200

    def __init__(self, content):
        self.content = content


@pytest.mark.parametrize("content", [b"<html>", b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:a", b""])
def test_feed_that_is_not_whole_fails(window, monkeypatch, content):
    f = Feed("webcal://example.com/x.ics", "Club")
    assert f.url == "https://example.com/x.ics"
    monkeypatch.setattr(f.http, "request", lambda *a, **k: Answer(content))
    with pytest.raises(ReadError):
        f.read_events(["feed"], window)
