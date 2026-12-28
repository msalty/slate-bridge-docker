"""The pages: signing in, accounts, what to include, settings, status, activity."""

from __future__ import annotations

import functools
import secrets
import threading
import time
from datetime import datetime
from urllib.parse import parse_qs, urlsplit
from zoneinfo import available_timezones

from flask import Flask, Response, abort, flash, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.local import LocalProxy

from . import VERSION, dav, google, microsoft
from .bridge import TRIGGERS, Blocked, summary
from .common import UTC, ReadError, Window
from .config import TYPES, ConfigError, check_password
from .engine import EngineError
from .people import ADMIN, NAME, Everyone, One

SESSION = 12 * 3600  # seconds; a password changed in Slate is asked for again by then


class SignIns:
    """Google and Microsoft sign-ins under way."""

    def __init__(self):
        self._lock = threading.Lock()
        self._all: dict[str, dict] = {}

    def add(self, flow, **about) -> str:
        id = secrets.token_urlsafe(16)
        with self._lock:
            now = time.monotonic()
            self._all = {k: v for k, v in self._all.items() if v["until"] > now}
            self._all[id] = {"flow": flow, "until": now + 1800, **about}
        return id

    def get(self, id: str) -> dict | None:
        with self._lock:
            s = self._all.get(id)
            return s if s and s["until"] > time.monotonic() else None

    def by_state(self, state: str) -> tuple[str, dict] | tuple[None, None]:
        with self._lock:
            for id, s in self._all.items():
                known = getattr(s["flow"], "state", None)
                if known and secrets.compare_digest(known.encode(), state.encode()) and s["until"] > time.monotonic():
                    return id, s
        return None, None

    def take(self, id: str) -> dict | None:
        with self._lock:
            return self._all.pop(id, None)


class Guesses:
    """Five wrong passwords for a name, and it waits a minute. Counted before
    the answer is known, so guessing in parallel gains nothing."""

    def __init__(self):
        self._lock = threading.Lock()
        self._all: dict[str, list] = {}  # name → wrong ones, since when

    def allow(self, name: str) -> bool:
        with self._lock:
            now = time.monotonic()
            self._all = {k: v for k, v in self._all.items() if now - v[1] < 60}
            count = self._all.setdefault(name, [0, now])
            if count[0] >= 5:
                return False
            count[:] = count[0] + 1, now
            return True

    def right(self, name: str) -> None:
        with self._lock:
            self._all.pop(name, None)


def create_app(people: One | Everyone, password_hash: str, cli_token: str, public_port: int = 8787) -> Flask:
    app = Flask(__name__)
    many = people.slate is not None
    # Whoever this request is for: `signed_in`, `cli_only` and Google's way
    # back set g.person, and nothing else does.
    config = LocalProxy(lambda: g.person.config)
    bridge = LocalProxy(lambda: g.person.bridge)
    # A new key at each start: a restart signs everyone out, and nothing that
    # could forge a session is kept on disk.
    app.secret_key = secrets.token_bytes(32)
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=256 * 1024,
                      SESSION_COOKIE_NAME="slate_bridge")
    sign_ins = SignIns()
    guesses = Guesses()
    loopback = f"http://127.0.0.1:{public_port}"

    # --- Who may do what

    def whoever() -> str | None:
        """Who is signed in: a name in Slate, ADMIN, or "" for the one owner."""
        who = session.get("who")
        return who if who is not None and time.time() - session.get("at", 0) < SESSION else None

    def allowed(view, admin: bool):
        @functools.wraps(view)
        def inner(*a, **kw):
            who = whoever()
            g.person = None if who is None or many and who == ADMIN else people.get(who)
            if admin and who != ADMIN or not admin and not g.person:
                if request.path.startswith("/api/"):
                    abort(401)
                return redirect(url_for("everyone" if who == ADMIN and many else "login"))
            if many and not admin and g.person.bridge.whose() != "ours":
                session.clear()
                return render_template("message.html", title="Not your vault?", text="Your vault here is gone or is not the one these accounts "
                                       "were set up for. Ask whoever runs this server to look at Slate Bridge."), 403
            if request.method == "POST" and not secrets.compare_digest(
                    session.get("csrf", "").encode(), request.form.get("csrf", "").encode()):
                abort(400, "This page was out of date. Go back, reload it and try again.")
            return view(*a, **kw)
        return inner

    def signed_in(view):
        return allowed(view, admin=False)

    def admin_only(view):
        return allowed(view, admin=True)

    def cli_only(view):
        @functools.wraps(view)
        def inner(*a, **kw):
            given = request.headers.get("Authorization", "").removeprefix("Bearer ")
            if not secrets.compare_digest(given.encode(), cli_token.encode()):
                abort(401)
            g.person = people.get(request.args.get("user", ""))
            if not g.person and request.endpoint != "cli_status":
                abort(404)
            return view(*a, **kw)
        return inner

    @app.before_request
    def nonce():
        g.nonce = secrets.token_urlsafe(16)

    @app.after_request
    def headers(r: Response) -> Response:
        r.headers["Content-Security-Policy"] = (
            f"default-src 'none'; style-src 'self'; script-src 'nonce-{g.get('nonce', '')}'; img-src 'self' data:; "
            "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["Referrer-Policy"] = "no-referrer"
        if request.endpoint != "static":
            r.headers.setdefault("Cache-Control", "no-store")
        return r

    @app.context_processor
    def shared():
        who = whoever()
        return {"my_photo": photo_url("my_photo", who) if many and who and who != ADMIN else None,
                "csrf": session.get("csrf", ""), "version": VERSION, "types": TYPES, "nonce": g.get("nonce", ""),
                "who": who, "many": many, "admin": many and who == ADMIN}

    @app.template_filter("when")
    def when(iso: str) -> str:
        return datetime.fromisoformat(iso).astimezone(config.home).strftime("%a %-d %b, %-I:%M %p")

    @app.template_filter("ago")
    def ago(iso: str) -> str:
        n = int((datetime.now(UTC) - datetime.fromisoformat(iso)).total_seconds() // 60)
        if n < 1:
            return "just now"
        for size, unit in ((1440, "day"), (60, "hour"), (1, "minute")):
            if n >= size:
                return f"{n // size} {unit}{'s' if n // size > 1 else ''} ago"
        return ""

    app.add_template_filter(summary, "summary")
    app.add_template_filter(lambda ts: ", ".join(TRIGGERS.get(t, t) for t in ts), "triggers")
    app.add_template_filter(lambda p: p.rpartition("/")[2].removesuffix(".md"), "note_name")

    @app.errorhandler(ConfigError)
    @app.errorhandler(ReadError)
    def say(e):
        flash(str(e), "error")
        return redirect(request.referrer if _same_site(request.referrer) else url_for("home"))

    def _same_site(url: str | None) -> bool:
        return bool(url) and urlsplit(url).netloc == request.host

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "GET":
            return render_template("login.html")
        name = request.form.get("name", "").strip().lower() if many else ADMIN
        password = request.form.get("password", "")
        if NAME.fullmatch(name):
            if not guesses.allow(name):
                flash("Too many wrong passwords. Wait a minute and try again.", "error")
                return render_template("login.html", name=name), 429
            right = check_password(password, password_hash) if name == ADMIN else people.slate.knows(name, password)
            if right:
                guesses.right(name)
                if many and name != ADMIN:
                    people.welcome(name, request.form.get("zone", ""))
                session.clear()
                session.update(who=name if many else "", at=time.time(), csrf=secrets.token_urlsafe(24))
                return redirect(url_for("everyone" if many and name == ADMIN else "home"))
        flash("That name and password don't match." if many else "That is not the password.", "error")
        return render_template("login.html", name=name), 401

    @app.post("/logout")
    def logout():
        if whoever() is not None and secrets.compare_digest(
                session.get("csrf", "").encode(), request.form.get("csrf", "").encode()):
            session.clear()
        return redirect(url_for("login"))

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    # --- Dashboard

    @app.get("/")
    def home():
        # Google's sign-in comes back here, at the loopback address.
        if "state" in request.args:
            return google_back(request.args.get("state", ""), request.args.get("code", ""))
        return status_page()

    @signed_in
    def status_page():
        recent = [(e["date"], c) for e in bridge.activity[:50] for c in e["changes"]][:8]
        return render_template("home.html", bridge=bridge, last=bridge.last, accounts=config.accounts, recent=recent,
                               names={a["id"]: a["folder"] for a in config.accounts})

    # --- Photos, which are Slate's: your own, and everyone's for the admin

    def photo_url(page: str, who: str, **about) -> str | None:
        # A new photo is a new address, so a browser may keep each one.
        found = people.photo(who)
        return url_for(page, v=found[1], **about) if found else None

    def send_photo(name: str) -> Response:
        found = people.photo(name) if many else None
        try:
            raw = found[0].read_bytes() if found else abort(404)
        except OSError:  # taken away just now
            abort(404)
        return Response(raw, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/photo")
    @signed_in
    def my_photo():
        return send_photo(g.person.name)

    @app.get("/people/<name>/photo")
    @admin_only
    def their_photo(name):
        if not many or not people.get(name):
            abort(404)
        return send_photo(name)

    # --- Everyone, for whoever runs the server

    @app.get("/people")
    @admin_only
    def everyone():
        if not many:
            abort(404)
        return render_template("people.html", rows=[seen(p) for p in people.all()])

    def seen(p) -> dict:
        """What the admin sees of somebody: counts, whether it works, and
        their photo, which Slate shows its admin too."""
        vault, blocked = p.bridge.whose(), bool(p.bridge.blocked)
        return {"name": p.name, "photo": photo_url("their_photo", p.name, name=p.name),
                "accounts": len(p.config.accounts), "last": p.bridge.last, "vault": vault,
                "blocked": blocked, "stopped": blocked or vault != "ours"}

    @app.get("/people/<name>")
    @admin_only
    def person(name):
        p = many and people.get(name)
        if not p:
            abort(404)
        return render_template("person.html", p=seen(p))

    @app.post("/people/<name>/<what>")
    @admin_only
    def change_person(name, what):
        p = many and people.get(name)
        if not p or what not in ("keep", "remove"):
            abort(404)
        if what == "keep":
            if p.bridge.whose() != "stranger":
                raise ConfigError(f"There is nothing to decide for {name}.")
            p.bridge.keep()
        else:
            people.forget(name)
        flash("Kept." if what == "keep" else f"{name}'s accounts and settings here were removed.", "info")
        return redirect(url_for("everyone"))

    @app.get("/api/status")
    @signed_in
    def status():
        return jsonify(syncing=bridge.syncing, runs=bridge.activity[0]["date"] if bridge.activity else None)

    @app.post("/sync")
    @signed_in
    def sync():
        bridge.sync_soon("manual", accept=request.form.get("accept"))
        flash("Syncing…", "info")
        return redirect(url_for("home"))

    @app.post("/confirm/<id>")
    @signed_in
    def confirm(id):
        bridge.sync_soon("confirmed", confirm=id)
        flash("Deleting its files…", "info")
        return redirect(url_for("home"))

    @app.get("/activity")
    @signed_in
    def activity():
        return render_template("activity.html", entries=bridge.activity)

    @app.post("/activity/clear")
    @signed_in
    def clear_activity():
        bridge.clear_activity()
        return redirect(url_for("activity"))

    # --- Settings

    @app.route("/settings", methods=["GET", "POST"])
    @signed_in
    def settings():
        if request.method == "POST":
            if many and "folder" in request.form:
                bridge.move(field("folder"))
            config.set_settings(request.form.to_dict())
            bridge.sync_soon("settings")
            flash("Saved.", "info")
            return redirect(url_for("settings"))
        return render_template("settings.html", s=config.settings, zones=sorted(available_timezones()),
                               folder=config.folder)

    # --- Accounts

    def include_all(connector, account: dict) -> None:
        """What a new account starts with ticked: everything but birthdays,
        holidays and subscriptions. Fails unless something can be read."""
        chosen, found, trouble = {}, 0, []
        for kind in ("calendars", "contacts"):
            try:
                present = connector.collections(kind)
            except ReadError as e:
                trouble.append(str(e))
                chosen[kind] = None
                continue
            found += len(present)
            chosen[kind] = [c.id for c in present if c.default] if present else None
        if not found:
            raise ConfigError("Nothing could be read: " + "; ".join(dict.fromkeys(trouble or ["no calendars or contacts"])))
        for t in dict.fromkeys(trouble):
            flash(f"Part of the account could not be read: {t}", "error")
        account |= chosen

    def add_account(type: str, name: str, secret: dict, **fields) -> dict:
        found: dict = {}
        probe = {"name": name, **fields}
        include_all(config.connect(type, secret, probe), found)
        return config.add(type, name, secret, **fields, **found)

    def addresses() -> list[str]:
        return [a for a in request.form.get("addresses", "").replace(",", " ").split() if "@" in a]

    def field(key: str) -> str:
        return request.form.get(key, "").strip()

    @app.get("/accounts/add")
    @signed_in
    def choose_type():
        return render_template("add.html", type=None)

    @app.route("/accounts/add/<type>", methods=["GET", "POST"])
    @signed_in
    def add(type):
        if type not in TYPES:
            abort(404)
        if request.method == "GET":
            return render_template("add.html", type=type, app=config.data["apps"].get(type), loopback=loopback)
        name = field("name") or TYPES[type]
        if type in ("google", "microsoft"):
            if field("clientId"):
                config.set_app(type, field("clientId"), field("clientSecret"), field("tenant"))
            return begin(type, name=name)
        if type == "feed":
            if "://" not in field("url"):
                raise ConfigError("Paste the calendar's whole address, starting with https:// or webcal://")
            account = add_account(type, name, {"url": field("url")}, addresses=addresses())
        else:
            url, contacts = dav.PRESETS.get(type) or (field("url"), field("contactsUrl") or field("url"))
            if type == "nextcloud":
                url = contacts = url.rstrip("/").removesuffix("/remote.php/dav") + "/remote.php/dav/"
            if not url.startswith(("https://", "http://")):
                raise ConfigError("The server's address starts with https://")
            if not field("username") or not request.form.get("password"):
                raise ConfigError("The user name and the password are both needed")
            account = add_account(type, name, {"password": request.form["password"].strip()}, url=url,
                                  contactsUrl=contacts, username=field("username"), addresses=addresses())
        return redirect(url_for("account", id=account["id"]))

    @app.route("/accounts/<id>", methods=["GET", "POST"])
    @signed_in
    def account(id):
        a = config.account(id)
        if not a:
            abort(404)
        if request.method == "POST":
            chosen = {k: request.form.getlist(k) if request.form.get(f"has_{k}") else a[k]
                      for k in ("calendars", "contacts")}
            config.update(id, folder=" ".join(field("folder").split()) or a["name"], addresses=addresses(),
                          ready=True, **chosen)
            bridge.sync_soon("settings")
            flash("Saved. Syncing…", "info")
            return redirect(url_for("home"))
        found, trouble = {}, []
        for kind in ("calendars", "contacts"):
            try:
                present = config.connector(a).collections(kind)
            except ReadError as e:
                # Not the same as having none: the choice is left as it is.
                found[kind] = None
                trouble.append(str(e))
                continue
            here = {c.id for c in present}
            found[kind] = {"present": present, "gone": [i for i in a[kind] or [] if i not in here]}
        return render_template("account.html", a=a, found=found, trouble=list(dict.fromkeys(trouble)))

    @app.post("/accounts/<id>/sign-in")
    @signed_in
    def sign_in_again(id):
        a = config.account(id)
        if not a:
            abort(404)
        if a["type"] in ("google", "microsoft"):
            return begin(a["type"], account=id)
        secret = {"url": field("url")} if a["type"] == "feed" else {"password": request.form.get("password", "").strip()}
        config.connect(a["type"], secret, a).collections("calendars" if a["calendars"] is not None else "contacts")
        config.update(id, secret=config.seal(secret))
        bridge.sync_soon("settings")
        flash("Saved.", "info")
        return redirect(url_for("account", id=id))

    @app.post("/accounts/<id>/remove")
    @signed_in
    def remove(id):
        try:
            bridge.remove(id, delete_files=request.form.get("files") == "delete")
        except (Blocked, EngineError) as e:
            raise ConfigError(f"The account was not removed: {e}") from None
        flash("The account was removed.", "info")
        return redirect(url_for("home"))

    # --- Signing in to Google and Microsoft

    def begin(type: str, **about):
        app_ = config.app(type)
        if not app_.get("clientId"):
            raise ConfigError("The client ID is missing")
        flow = (google.SignIn(app_["clientId"], app_.get("secret", ""), loopback) if type == "google"
                else microsoft.SignIn(app_["clientId"], app_.get("tenant", "")))
        return redirect(url_for("sign_in", flow=sign_ins.add(flow, type=type, person=g.person, **about)))

    def finish(s: dict, secret: dict) -> str:
        """The account's page once the sign-in went through."""
        if id := s.get("account"):
            config.update(id, secret=config.seal(secret), signedIn=time.time())
            bridge.sync_soon("settings")
        else:
            id = add_account(s["type"], s["name"], secret, addresses=[], signedIn=time.time())["id"]
        flash("Signed in.", "info")
        return url_for("account", id=id)

    def mine(flow: str) -> dict | None:
        """A sign-in under way, if this person began it."""
        s = sign_ins.get(flow)
        return s if s and s["person"] is g.person else None

    @app.get("/sign-in/<flow>")
    @signed_in
    def sign_in(flow):
        s = mine(flow)
        if not s:
            raise ConfigError("That sign-in ran out. Start again.")
        return render_template("sign_in.html", id=flow, s=s, loopback=loopback)

    def google_back(state: str, code: str):
        id, s = sign_ins.by_state(state)
        if not s:
            return render_template("message.html", text="That sign-in ran out. Start again from Slate Bridge."), 400
        if not code:
            return render_template("message.html", text="Google did not give access. Start again to retry."), 400
        g.person = s["person"]
        here = whoever() == g.person.name
        if many and not here:
            # A link somebody else began must not tie this Google account to
            # them: whoever began it brings the address back themselves.
            return render_template("message.html", title="One more step", text="Almost done. Copy this page's whole address and paste it into "
                                   "Slate Bridge, on the page where you began.")
        sign_ins.take(id)
        page = finish(s, s["flow"].finish(code))
        # At 127.0.0.1 the browser may not be signed in to this page.
        return redirect(page) if here else render_template(
            "message.html", title="Signed in", text="Signed in. Go back to Slate Bridge's page and open the account there.")

    @app.post("/sign-in/<flow>/paste")
    @signed_in
    def paste(flow):
        q = parse_qs(urlsplit(field("address")).query)
        s = mine(flow)
        if not s or s["type"] != "google":
            raise ConfigError("That sign-in ran out. Start again.")
        if q.get("state", [""])[0] != s["flow"].state or not q.get("code"):
            raise ConfigError("That is not the address Google sent you to. Copy the whole of it from the address bar.")
        sign_ins.take(flow)
        return redirect(finish(s, s["flow"].finish(q["code"][0])))

    @app.post("/api/sign-in/<flow>")
    @signed_in
    def poll(flow):
        s = mine(flow)
        if not s or s["type"] != "microsoft":
            return jsonify(error="That sign-in ran out. Start again.")
        try:
            secret = s["flow"].poll()
            if not secret:
                return jsonify(waiting=True)
            sign_ins.take(flow)
            return jsonify(go=finish(s, secret))
        except (ReadError, ConfigError) as e:
            sign_ins.take(flow)
            return jsonify(error=str(e))

    # --- For the command line, inside the container

    @app.post("/cli/sync")
    @cli_only
    def cli_sync():
        d = request.get_json(silent=True) or {}
        return jsonify(bridge.sync({"manual"}, set(d.get("confirm") or []), set(d.get("accept") or []),
                                   bool(d.get("explain"))))

    @app.get("/cli/status")
    @cli_only
    def cli_status():
        def of(p):
            return {"last": p.bridge.last, "blocked": str(p.bridge.blocked) if p.bridge.blocked else None,
                    "accounts": [{k: a[k] for k in ("id", "name", "type", "folder", "ready")} for a in p.config.accounts]}
        return jsonify({"users": {p.name: of(p) for p in people.all()}} if many else of(g.person))

    @app.get("/cli/dump/<id>/<kind>")
    @cli_only
    def cli_dump(id, kind):
        a = config.account(id)
        if not a or kind not in ("calendars", "contacts"):
            abort(404)
        c = config.connector(a)
        s = config.settings
        window = Window.around(datetime.now(UTC), config.home, s["monthsBack"], s["monthsAhead"])
        out = []
        for col in c.collections(kind):
            try:
                r = c.read_events([col.id], window) if kind == "calendars" else c.read_contacts([col.id])
                out.append({"id": col.id, "title": col.title, "chosen": col.id in (a[kind] or []),
                            "records": r.records, "problems": r.problems})
            except ReadError as e:
                out.append({"id": col.id, "title": col.title, "chosen": col.id in (a[kind] or []), "failed": str(e)})
        return jsonify(out)

    return app
