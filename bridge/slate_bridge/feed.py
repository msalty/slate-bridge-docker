"""A calendar published at an address: a subscription, or the private iCal
link Google and Outlook give each calendar."""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

from . import ical
from .common import Collection, Http, ReadError, Records, Window, once_per_uid


class Feed:
    def __init__(self, url: str, title: str, addresses: list[str] = ()):
        self.url = re.sub(r"(?i)^webcals?://", "https://", url.strip())
        self.title = title
        self.me = {a.lower() for a in addresses}
        self.http = Http()

    def _fetch(self) -> bytes:
        url = self.url
        for _ in range(6):
            if urlsplit(url).scheme not in ("http", "https"):
                raise ReadError("the calendar's address is not a web address")
            r = self.http.request("GET", url, ok=(200, 301, 302, 303, 307, 308))
            if r.status_code == 200:
                data = r.content.strip()
                if not data.startswith(b"BEGIN:VCALENDAR") and not data.startswith(b"\xef\xbb\xbfBEGIN:VCALENDAR"):
                    raise ReadError(f"{urlsplit(url).hostname} did not send a calendar")
                if not data.endswith(b"END:VCALENDAR"):
                    raise ReadError(f"{urlsplit(url).hostname} sent only part of the calendar")
                return data
            url = urljoin(url, r.headers.get("Location", ""))
        raise ReadError("the calendar's address redirects in a circle")

    def collections(self, kind: str) -> list[Collection]:
        if kind == "contacts":
            return []
        self._fetch()
        return [Collection("feed", self.title, kind)]

    def read_events(self, ids: list[str], window: Window) -> Records:
        out = ical.read(self._fetch(), self.title, self.me, window)
        out.records = once_per_uid(out.records)
        return out

    def read_contacts(self, ids: list[str]) -> Records:
        return Records()

    def stamp(self, kind: str, ids: list[str]) -> str | None:
        return None  # nothing cheaper than reading it: the regular sync does
