import pytest

from slate_bridge import vcard
from slate_bridge.common import label_slug


def card(body, version="3.0"):
    r = vcard.read(f"BEGIN:VCARD\nVERSION:{version}\n{body.strip()}\nEND:VCARD\n".replace("\n", "\r\n"), "file.vcf")
    assert not r.problems
    return r.records[0] if r.records else None


def test_an_icloud_card():
    assert card(r"""PRODID:-//Apple Inc.//iOS 18//EN
N:Doe;Jane;;;
FN:Jane Doe
NICKNAME:Janey
ORG:Example Corp;Design
TITLE:Head of Design
TEL;type=CELL;type=VOICE;type=pref:+1 555 0143
TEL;type=IPHONE;type=CELL;type=VOICE:+1 555 0144
TEL;type=WORK;type=FAX:+1 555 0101
TEL;type=MAIN:+1 555 0100
item1.TEL:+1 555 0199
item1.X-ABLabel:Lake house
EMAIL;type=INTERNET;type=HOME;type=pref:jane@example.com
item2.EMAIL;type=INTERNET:jd@me.example
item2.X-ABLabel:_$!<Other>!$_
item3.ADR;type=HOME:;;12 Rua Augusta;Lisboa;;1100-053;Portugal
item3.X-ABADR:pt
item4.URL:https\://jane.example
item4.X-ABLabel:_$!<HomePage>!$_
BDAY;X-APPLE-OMIT-YEAR=1604:1604-03-02
item5.X-ABDATE;type=pref:2010-06-14
item5.X-ABLabel:_$!<Anniversary>!$_
item6.X-ABRELATEDNAMES:Sam Doe
item6.X-ABLabel:_$!<YoungerSibling>!$_
X-SOCIALPROFILE;type=linkedin;x-user=janedoe:http://www.linkedin.com/in/janedoe
IMPP;X-SERVICE-TYPE=Skype;type=HOME;type=pref:skype:jane.d
X-SKYPE:jane.d
NOTE:never written
PHOTO;ENCODING=b;TYPE=JPEG:/9j/4AAQ
UID:ABC-123""") == {
        "uid": "ABC-123", "name": "Jane Doe", "nickname": "Janey", "org": "Example Corp", "department": "Design",
        "job_title": "Head of Design",
        "phones": [{"label": "mobile", "value": "+1 555 0143"}, {"label": "iphone", "value": "+1 555 0144"},
                   {"label": "work_fax", "value": "+1 555 0101"}, {"label": "main", "value": "+1 555 0100"},
                   {"label": "lake_house", "value": "+1 555 0199"}],
        "emails": [{"label": "home", "value": "jane@example.com"}, {"label": "other", "value": "jd@me.example"}],
        "addresses": [{"label": "home", "value": ["12 Rua Augusta", "1100-053 Lisboa", "Portugal"]}],
        "urls": [{"label": "homepage", "value": "https://jane.example"}],
        "birthday": "--03-02", "dates": [{"label": "anniversary", "value": "2010-06-14"}],
        "related": [{"label": "younger_sibling", "value": "Sam Doe"}],
        "social": [{"label": "linkedin", "value": "janedoe"}], "im": [{"label": "skype", "value": "jane.d"}]}


def test_vcard_4():
    r = card('''FN:Sam Ortiz
TEL;VALUE=uri;TYPE="cell,voice":tel:+1-555-0102
EMAIL;TYPE=work:sam@example.com
BDAY:--0302
ANNIVERSARY:20100614
RELATED;TYPE=spouse;VALUE=text:Alex
RELATED;TYPE=friend:urn:uuid:123
IMPP:xmpp:sam@example.com
UID:urn:uuid:4fbe8971''', "4.0")
    assert r["phones"] == [{"label": "mobile", "value": "+1-555-0102"}]
    assert (r["birthday"], r["dates"]) == ("--03-02", [{"label": "anniversary", "value": "2010-06-14"}])
    assert r["related"] == [{"label": "spouse", "value": "Alex"}]
    assert r["im"] == [{"label": "jabber", "value": "sam@example.com"}]
    assert r["uid"] == "urn:uuid:4fbe8971"


@pytest.mark.parametrize("body, name", [
    ("FN:Jane Doe\nORG:Example Corp;\nX-ABShowAs:COMPANY", "Example Corp"),
    ("FN:\nN:Doe;Jane;Q;Dr.;Jr.", "Dr. Jane Q Doe Jr."),
    ("FN:\nORG:Example Corp", "Example Corp"),
    ("FN:\nEMAIL:a@example.com", "a@example.com"),
    ("FN:\nTEL:1", "Untitled")])
def test_names(body, name):
    assert card(body)["name"] == name


def test_groups_are_not_contacts():
    assert card("FN:Family\nX-ADDRESSBOOKSERVER-KIND:group\nUID:g") is None
    assert card("FN:Family\nKIND:group\nUID:g", "4.0") is None


def test_folded_lines_and_escapes():
    r = card("FN:Jane\n  Doe\nORG:Smith\\; Sons\\, Ltd;R\\&D\nUID:1")
    assert (r["name"], r["org"], r["department"]) == ("Jane Doe", "Smith; Sons, Ltd", "R&D")


def test_no_uid_takes_the_files_name():
    assert card("FN:Jane")["uid"] == "file.vcf"


def test_half_a_card_is_held():
    r = vcard.read("BEGIN:VCARD\r\nFN:Jane\r\nUID:half\r\n", "x")
    assert (r.records, r.unreadable) == ([], ["half"])


@pytest.mark.parametrize("args, lines", [
    ((["1 Main St", "", ""], "Springfield", "IL", "62701", "USA"), ["1 Main St", "Springfield IL 62701", "USA"]),
    ((["1 High St"], "London", "", "SW1A 1AA", "United Kingdom"), ["1 High St", "London", "SW1A 1AA", "United Kingdom"]),
    ((["Hauptstr. 1"], "Berlin", "", "10115", "Germany"), ["Hauptstr. 1", "10115 Berlin", "Germany"])])
def test_addresses(args, lines):
    assert vcard.address_lines(*args) == lines


@pytest.mark.parametrize("raw, slug", [
    ("_$!<HomeFAX>!$_", "home_fax"), ("homeFax", "home_fax"), ("Lake house", "lake_house"), ("INTERNET", None),
    ("null", None), ("_$!<GirlfriendOrBoyfriend>!$_", "girlfriend_or_boyfriend"), ("", None), ("日本", None)])
def test_labels(raw, slug):
    assert label_slug(raw) == slug
