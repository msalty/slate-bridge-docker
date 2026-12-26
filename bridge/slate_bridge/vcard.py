"""vCard 3 and 4 to contact records, with the labels slate-bridge-mac writes."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .common import ReadError, Records, compact, label_slug, labeled, slug


@dataclass
class Prop:
    name: str
    value: str
    group: str = ""
    params: dict[str, list[str]] = field(default_factory=dict)

    @property
    def types(self) -> list[str]:
        return [t.lower() for t in self.params.get("TYPE", [])]


def read(data: str, fallback_uid: str) -> Records:
    """The contact in one address book object; nothing for a group card."""
    try:
        props = _parse(data)
        record = _record(props, fallback_uid)
    except Exception:
        m = re.search(r"(?im)^UID(?:;[^:\r\n]*)?:(.+)$", _unfold(data))
        uid = _uid(m[1]) if m else fallback_uid
        return Records(unreadable=[uid], problems=[f"1 contact could not be read and was left as it was ({uid})"])
    return Records(records=[record] if record else [])


def _unfold(data: str) -> str:
    return re.sub(r"\r?\n[ \t]", "", data)


def _parse(data: str) -> list[Prop]:
    lines = [l for l in re.split(r"\r\n|\n|\r", _unfold(data)) if l.strip()]
    if len(lines) < 2 or lines[0].strip().upper() != "BEGIN:VCARD" or lines[-1].strip().upper() != "END:VCARD":
        raise ReadError("not a whole vCard")
    return [_property(l) for l in lines[1:-1] if ":" in l]


def _property(line: str) -> Prop:
    # The first colon outside quotes ends the parameters.
    quoted = False
    for i, c in enumerate(line):
        if c == '"':
            quoted = not quoted
        elif c == ":" and not quoted:
            break
    head, value = line[:i], line[i + 1:]
    parts = re.findall(r'(?:[^;"]|"[^"]*")+', head)
    group, _, name = parts[0].rpartition(".")
    params: dict[str, list[str]] = {}
    for p in parts[1:]:
        k, eq, v = p.partition("=")
        if not eq:  # vCard 2.1's bare `;HOME`
            k, v = "TYPE", k
        params.setdefault(k.upper(), []).extend(
            x.strip().strip('"') for x in re.findall(r'"[^"]*"|[^,"]+', v))
    # `TYPE="cell,voice"` is one quoted string holding two.
    params["TYPE"] = [t for v in params.get("TYPE", []) for t in v.split(",") if t]
    return Prop(name.upper(), value, group.lower(), params)


def _split(value: str, sep: str) -> list[str]:
    """Split on unescaped `sep`, then unescape."""
    return [_unescape("".join(p)) for p in _fields(value, sep)]


def _fields(value: str, sep: str) -> list[list[str]]:
    out: list[list[str]] = [[]]
    i = 0
    while i < len(value):
        if value[i] == "\\" and i + 1 < len(value):
            out[-1].append(value[i:i + 2])
            i += 2
        elif value[i] == sep:
            out.append([])
            i += 1
        else:
            out[-1].append(value[i])
            i += 1
    return out


def _unescape(s: str) -> str:
    return re.sub(r"\\(.)", lambda m: "\n" if m[1] in "nN" else m[1], s, flags=re.S).strip()


def _uid(raw: str) -> str:
    return _unescape(raw)


def _record(props: list[Prop], fallback_uid: str) -> dict | None:
    by: dict[str, list[Prop]] = {}
    groups: dict[str, dict[str, str]] = {}
    for p in props:
        by.setdefault(p.name, []).append(p)
        if p.group and p.name in ("X-ABLABEL", "X-ABADR"):
            groups.setdefault(p.group, {})[p.name] = _unescape(p.value)

    def first(name: str) -> str | None:
        return next((v for p in by.get(name, []) if (v := _unescape(p.value))), None)

    if (first("KIND") or first("X-ADDRESSBOOKSERVER-KIND") or "").lower() == "group":
        return None

    def label(p: Prop, kinds: tuple[str, ...] = ("home", "work", "school", "other")) -> str | None:
        own = groups.get(p.group, {}).get("X-ABLABEL") if p.group else None
        if own:
            return label_slug(own)
        known = next((t for t in p.types if t in kinds), None)
        return known or next((s for t in p.types if (s := label_slug(t))), None)

    def many(name: str, make=lambda p: _unescape(p.value), lab=label) -> list[dict]:
        return [labeled(lab(p), v) for p in by.get(name, []) if (v := make(p))]

    org = _split(by["ORG"][0].value, ";") if "ORG" in by else []
    emails = many("EMAIL")
    company = (first("X-ABSHOWAS") or "").upper() == "COMPANY"
    name = ((org[0] if company and org else None) or first("FN") or _full_name(by)
            or (org[0] if org else None) or first("NICKNAME")
            or (emails[0]["value"] if emails else None) or "Untitled")

    dates = [labeled(label(p), d) for n in ("X-ABDATE", "X-ANNIVERSARY", "ANNIVERSARY")
             for p in by.get(n, []) if (d := partial_date(p))]
    for d in dates:
        d.setdefault("label", "anniversary")
    bday = next((d for p in by.get("BDAY", []) if (d := partial_date(p))), None)

    return compact({
        "uid": _uid(by["UID"][0].value) if "UID" in by and first("UID") else fallback_uid,
        "name": " ".join(name.split()),
        "nickname": first("NICKNAME"),
        "org": org[0] if org else None,
        "department": org[1] if len(org) > 1 else None,
        "job_title": first("TITLE"),
        "phones": many("TEL", lambda p: re.sub(r"(?i)^tel:", "", _unescape(p.value)),
                       lambda p: _phone_label(p, label)),
        "emails": emails,
        "addresses": many("ADR", lambda p: _address(p, groups.get(p.group, {}).get("X-ABADR"))),
        "urls": many("URL"),
        "birthday": bday,
        "dates": dates,
        "related": many("X-ABRELATEDNAMES") + many("RELATED", _related),
        "social": _social(by, label),
        "im": _im(by, label),
    })


def _full_name(by: dict[str, list[Prop]]) -> str | None:
    if "N" not in by:
        return None
    f = (_split(by["N"][0].value, ";") + [""] * 5)[:5]
    return " ".join(x for x in (f[3], f[1], f[2], f[0], f[4]) if x) or None


def _phone_label(p: Prop, label) -> str | None:
    t = set(p.types)
    if "fax" in t:
        own = label(p, ())
        if own and own != "fax" and not t & {"home", "work", "other"}:
            return own
        return "home_fax" if "home" in t else "work_fax" if "work" in t else "other_fax"
    if t & {"iphone"}:
        return "iphone"
    if t & {"applewatch", "apple watch"}:
        return "apple_watch"
    if t & {"cell", "mobile"}:
        return "mobile"
    return label(p, ("main", "pager", "home", "work", "school", "other"))


def partial_date(p: Prop) -> str | None:
    """`1984-03-02`, or `--03-02` when the year is not known."""
    m = re.match(r"^(\d{4}|--)-?(\d{2})-?(\d{2})(?:$|[T ])", p.value.strip())
    if not m or not (1 <= int(m[2]) <= 12 and 1 <= int(m[3]) <= 31):
        return None
    # Apple writes a date with no year under a year of its own, 1604.
    omit = p.params.get("X-APPLE-OMIT-YEAR", [None])[0]
    year = "-" if m[1] in ("--", omit, "1604") else m[1]
    return f"{year}-{m[2]}-{m[3]}"


# --- Addresses ---------------------------------------------------------------

# Countries that write the postcode after the town, or on a line of its own.
_REGION_POSTCODE = {"us", "ca", "au", "in", "pr", "gu"}   # City, ST 12345
_POSTCODE_LAST = {"gb", "ie", "nz", "sg", "hk", "za"}     # City / region / postcode
_COUNTRY_CODES = {
    "united states": "us", "united states of america": "us", "usa": "us", "u.s.a.": "us", "us": "us",
    "canada": "ca", "australia": "au", "india": "in", "united kingdom": "gb", "uk": "gb", "england": "gb",
    "scotland": "gb", "wales": "gb", "northern ireland": "gb", "great britain": "gb", "ireland": "ie",
    "new zealand": "nz", "singapore": "sg", "hong kong": "hk", "south africa": "za",
}


def _address(p: Prop, code: str | None) -> list[str]:
    f = (_split(p.value, ";") + [""] * 7)[:7]
    return address_lines([f[0], f[1], f[2]], f[3], f[4], f[5], f[6], code)


def address_lines(street: list[str], city: str, region: str, postcode: str, country: str,
                  code: str | None = None) -> list[str]:
    """The address the way its country writes it, one line per line."""
    lines = [l.strip() for s in street for l in (s or "").split("\n")]
    city, region, postcode, country = ((x or "").strip() for x in (city, region, postcode, country))
    c = (code or "").lower() or _COUNTRY_CODES.get(country.lower())
    if not c:
        # No country: a two-letter region is a state, a province or the like.
        c = "us" if not country and re.fullmatch(r"[A-Z]{2}", region) else ""
    if c in _REGION_POSTCODE:
        lines.append(" ".join(x for x in (city, region, postcode) if x))
    elif c in _POSTCODE_LAST:
        lines += [city, region, postcode]
    else:
        lines.append(" ".join(x for x in (postcode, city) if x))
        lines.append(region)
    lines.append(country)
    return [l for l in lines if l]


# --- People, social, messaging ----------------------------------------------

def _related(p: Prop) -> str | None:
    v = _unescape(p.value)
    return None if v.lower().startswith(("urn:", "http:", "https:")) else v


_IM_LEGACY = {"X-AIM": "aim", "X-ICQ": "icq", "X-JABBER": "jabber", "X-MSN": "msn", "X-YAHOO": "yahoo",
              "X-SKYPE": "skype", "X-SKYPE-USERNAME": "skype", "X-GOOGLE-TALK": "google_talk",
              "X-QQ": "qq", "X-GADUGADU": "gadu_gadu"}
IM_SERVICES = {"googletalk": "google_talk", "gadugadu": "gadu_gadu", "ymsgr": "yahoo", "xmpp": "jabber",
               "gtalk": "google_talk", "msnim": "msn"}


def im_service(raw: str | None) -> str | None:
    raw = re.sub(r"Instant$", "", raw or "")
    return IM_SERVICES.get(raw.lower()) or slug(raw)


def _im(by: dict[str, list[Prop]], label) -> list[dict]:
    out: list[dict] = []

    def add(service: str | None, value: str) -> None:
        item = labeled(service, value)
        if value and item not in out:  # iCloud writes IMPP and X-AIM both
            out.append(item)

    for p in by.get("IMPP", []):
        v = _unescape(p.value)
        scheme, colon, rest = v.partition(":")
        service = im_service((p.params.get("X-SERVICE-TYPE") or [None])[0])
        if not service and colon and scheme.lower() != "x-apple":
            service = im_service(scheme)
        add(service or label(p), rest if colon else v)
    for name, service in _IM_LEGACY.items():
        for p in by.get(name, []):
            add(service, _unescape(p.value))
    return out


SOCIAL = {"linkedin": "linkedin", "sinaweibo": "sina_weibo", "tencentweibo": "tencent_weibo",
          "gamecenter": "game_center", "myspace": "myspace"}


def _social(by: dict[str, list[Prop]], label) -> list[dict]:
    out = []
    for p in by.get("X-SOCIALPROFILE", []):
        user = (p.params.get("X-USER") or [""])[0].strip()
        url = _unescape(p.value)
        value = user or ("" if url.lower().startswith("x-apple:") else url) or url.partition(":")[2]
        raw = next((t for t in p.types if t not in ("pref", "home", "work", "other")), None)
        service = SOCIAL.get(raw or "") or slug(raw) or label(p)
        if value:
            out.append(labeled(service, value))
    return out
