"""The admin page: accounts, what to include, settings, status, activity."""

from __future__ import annotations

import functools
import secrets
import threading
import time
from datetime import datetime
from urllib.parse import parse_qs, urlsplit
from zoneinfo import available_timezones

from flask import Flask, Response, abort, flash, g, jsonify, redirect, render_template, request, session, url_for

from . import VERSION, dav, google, microsoft
from .bridge import TRIGGERS, Blocked, Bridge, summary
from .common import UTC, ReadError, Window
from .config import TYPES, Config, ConfigError, check_password
from .engine import EngineError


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


def create_app(config: Config, bridge: Bridge, password_hash: str, cli_token: str, public_port: int = 8787) -> Flask:
    app = Flask(__name__)
    # A new key at each start: a restart signs everyone out, and nothing that
    # could forge a session is kept on disk.
    app.secret_key = secrets.token_bytes(32)
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=256 * 1024,
                      SESSION_COOKIE_NAME="slate_bridge")
    sign_ins = SignIns()
    login_lock = threading.Lock()
    failures = {"count": 0, "until": 0.0}
    loopback = f"http://127.0.0.1:{public_port}"

    # --- Who may do what

    def signed_in(view):
        @functools.wraps(view)
        def inner(*a, **kw):
            if not session.get("in"):
                if request.path.startswith("/api/"):
                    abort(401)
                return redirect(url_for("login"))
            if request.method == "POST" and not secrets.compare_digest(
                    session.get("csrf", "").encode(), request.form.get("csrf", "").encode()):
                abort(400, "This page was out of date. Go back, reload it and try again.")
            return view(*a, **kw)
        return inner

    def cli_only(view):
        @functools.wraps(view)
        def inner(*a, **kw):
            given = request.headers.get("Authorization", "").removeprefix("Bearer ")
            if not secrets.compare_digest(given.encode(), cli_token.encode()):
                abort(401)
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
            r.headers["Cache-Control"] = "no-store"
        return r

    @app.context_processor
    def shared():
        return {"csrf": session.get("csrf", ""), "version": VERSION, "types": TYPES, "nonce": g.get("nonce", ""),
                "signed_in": bool(session.get("in"))}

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
        if request.method == "POST":
            with login_lock:  # one guess at a time, slower as they go wrong
                if time.monotonic() < failures["until"]:
                    flash("Too many wrong passwords. Wait a minute and try again.", "error")
                    return render_template("login.html"), 429
                if check_password(request.form.get("password", ""), password_hash):
                    failures.update(count=0, until=0.0)
                    session.clear()
                    session["in"], session["csrf"] = True, secrets.token_urlsafe(24)
                    return redirect(url_for("home"))
                failures["count"] += 1
                if failures["count"] >= 5:
                    failures.update(count=0, until=time.monotonic() + 60)
            flash("That is not the password.", "error")
            return render_template("login.html"), 401
        return render_template("login.html")

    @app.post("/logout")
    @signed_in
    def logout():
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
        if not session.get("in"):
            return redirect(url_for("login"))
        recent = [(e["date"], c) for e in bridge.activity[:50] for c in e["changes"]][:8]
        return render_template("home.html", bridge=bridge, last=bridge.last, accounts=config.accounts, recent=recent,
                               names={a["id"]: a["folder"] for a in config.accounts})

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
            config.set_settings(request.form.to_dict())
            bridge.sync_soon("settings")
            flash("Saved.", "info")
            return redirect(url_for("settings"))
        return render_template("settings.html", s=config.settings, zones=sorted(available_timezones()))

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
        return redirect(url_for("sign_in", flow=sign_ins.add(flow, type=type, **about)))

    def finish(s: dict, secret: dict) -> str:
        """The account's page once the sign-in went through."""
        if id := s.get("account"):
            config.update(id, secret=config.seal(secret), signedIn=time.time())
            bridge.sync_soon("settings")
        else:
            id = add_account(s["type"], s["name"], secret, addresses=[], signedIn=time.time())["id"]
        flash("Signed in.", "info")
        return url_for("account", id=id)

    @app.get("/sign-in/<flow>")
    @signed_in
    def sign_in(flow):
        s = sign_ins.get(flow)
        if not s:
            raise ConfigError("That sign-in ran out. Start again.")
        return render_template("sign_in.html", id=flow, s=s, loopback=loopback)

    def google_back(state: str, code: str):
        id, s = sign_ins.by_state(state)
        if not s:
            return render_template("message.html", text="That sign-in ran out. Start again from Slate Bridge."), 400
        if not code:
            return render_template("message.html", text="Google did not give access. Start again to retry."), 400
        sign_ins.take(id)
        page = finish(s, s["flow"].finish(code))
        # At 127.0.0.1 the browser may not be signed in to this page.
        return redirect(page) if session.get("in") else render_template(
            "message.html", text="Signed in. Go back to Slate Bridge's page and open the account there.")

    @app.post("/sign-in/<flow>/paste")
    @signed_in
    def paste(flow):
        q = parse_qs(urlsplit(field("address")).query)
        s = sign_ins.get(flow)
        if not s or s["type"] != "google":
            raise ConfigError("That sign-in ran out. Start again.")
        if q.get("state", [""])[0] != s["flow"].state or not q.get("code"):
            raise ConfigError("That is not the address Google sent you to. Copy the whole of it from the address bar.")
        sign_ins.take(flow)
        return redirect(finish(s, s["flow"].finish(q["code"][0])))

    @app.post("/api/sign-in/<flow>")
    @signed_in
    def poll(flow):
        s = sign_ins.get(flow)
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
        return jsonify(last=bridge.last, blocked=str(bridge.blocked) if bridge.blocked else None,
                       accounts=[{k: a[k] for k in ("id", "name", "type", "folder", "ready")} for a in config.accounts])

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
