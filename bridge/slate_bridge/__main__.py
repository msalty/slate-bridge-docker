"""`slate-bridge`: `serve` is the container; the rest is run in it with
`docker exec slate-bridge slate-bridge …`."""

from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import signal
import sys
import tempfile
import threading
from pathlib import Path

import requests

from . import VERSION, engine
from .bridge import Bridge
from .config import Config, ConfigError, from_env, hash_password, write_private
from .people import Everyone, One, Slate

STATE = Path(os.environ.get("SLATE_BRIDGE_STATE", "/state"))
VAULT = Path(os.environ.get("SLATE_BRIDGE_VAULT", "/vault"))
PHOTOS = Path(os.environ.get("SLATE_BRIDGE_PHOTOS", "/photos"))  # Slate's, if mounted
PORT = int(os.environ.get("SLATE_BRIDGE_PORT", "8787"))


def serve() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)
    logging.getLogger("waitress.queue").setLevel(logging.ERROR)
    log = logging.getLogger("slate-bridge")
    if os.geteuid() == 0:
        drop_root()
    os.umask(0o022)
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        STATE.chmod(0o700)  # it names people and holds sign-ins
        need_mount = os.environ.get("SLATE_BRIDGE_NEED_MOUNT", "yes") != "no"
        if slate := os.environ.get("SLATE_SERVER"):
            people = Everyone(STATE, VAULT, Slate(slate), need_mount, PHOTOS)
        else:
            config = Config(STATE)
            people = One(config, Bridge(config, VAULT, need_mount))
        password = admin_password(log)
    except (ConfigError, PermissionError) as e:
        sys.exit(f"slate-bridge: {e}")
    token = secrets.token_urlsafe(32)
    write_private(STATE / "cli.token", token)
    for stray in STATE.rglob("tmp/*.json"):  # from a container that was killed
        stray.unlink()

    from waitress import create_server

    from .web import create_app
    app = create_app(people, password, token, int(os.environ.get("PUBLIC_PORT", PORT)))
    server = create_server(app, host="0.0.0.0", port=PORT, threads=8, ident=None)

    def stop(*_):
        # Off the main thread's stack, so a run that is writing can finish.
        threading.Thread(target=lambda: (people.stop(), os._exit(0))).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    people.start()
    log.info("Slate Bridge %s is listening on port %d", VERSION, PORT)
    server.run()


def drop_root() -> None:
    """Hands /state to PUID:PGID and becomes them, so the vault's files have
    their owner's. The vault itself is not changed."""
    try:
        uid, gid = int(os.environ.get("PUID", "1000")), int(os.environ.get("PGID", "1000"))
    except ValueError:
        sys.exit("slate-bridge: PUID and PGID must be numbers")
    if uid == 0:
        return
    STATE.mkdir(parents=True, exist_ok=True)
    for path in [STATE, *STATE.rglob("*")]:
        s = path.lstat()
        if (s.st_uid, s.st_gid) != (uid, gid):
            os.chown(path, uid, gid, follow_symlinks=False)
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    os.environ["HOME"] = str(STATE)


def admin_password(log) -> str:
    if given := from_env("ADMIN_PASSWORD"):
        if len(given) < 12:
            raise ConfigError("ADMIN_PASSWORD needs at least 12 characters")
        return hash_password(given)
    path = STATE / "admin.hash"
    if not path.exists():
        made = secrets.token_urlsafe(12)
        write_private(path, hash_password(made))
        log.info("No ADMIN_PASSWORD was set, so one was made: %s", made)
        log.info("It is shown only this once. Delete /state/admin.hash and restart for a new one.")
    return path.read_text(encoding="utf-8").strip()


def call(method: str, path: str, **kw) -> requests.Response:
    try:
        token = (STATE / "cli.token").read_text(encoding="utf-8")
        s = requests.Session()
        s.trust_env = False  # loopback: no proxy
        r = s.request(method, f"http://127.0.0.1:{PORT}{path}", headers={"Authorization": f"Bearer {token}"},
                      timeout=900, **kw)
    except (OSError, requests.RequestException):
        sys.exit("slate-bridge: the bridge is not running here")
    if r.status_code == 404:
        sys.exit("slate-bridge: there is no such user or account; `slate-bridge status` lists them")
    if r.status_code != 200:
        sys.exit(f"slate-bridge: it answered {r.status_code}")
    return r


def sync(args) -> int:
    if args.records:
        return sync_records(args)
    result = call("POST", "/cli/sync", params={"user": args.user}, json={"confirm": args.confirm, "explain": args.explain,
                                             "accept": args.accept}).json()
    if "report" not in result:
        print(result.get("failure", "There are no accounts to sync yet."), file=sys.stderr)
        return 2
    print(engine.text(result["report"]))
    return 1 if result["problems"] else 0


def sync_records(args) -> int:
    """slate-bridge-mac's `sync --records`: from a file, with no accounts."""
    if not args.vault:
        sys.exit("slate-bridge: --records needs --vault DIR, a folder to write into")
    data = json.loads(Path(args.records).read_text(encoding="utf-8"))
    accounts = []
    for a in data["accounts"]:
        if why := a.pop("failed", None):
            a = {"source": a["source"], "folder": a["folder"], "eventsFailed": why, "contactsFailed": why}
        accounts.append(a)
    with tempfile.TemporaryDirectory() as temp:
        manifest = Path(args.manifest) if args.manifest else Path(temp) / "manifest.json"
        try:
            report = engine.run(Path(args.vault), manifest, accounts, home_zone=data.get("homeZone"),
                                confirmed=args.confirm, explain=args.explain)
        except engine.EngineError as e:
            print(f"slate-bridge: {e}", file=sys.stderr)
            return 2
    print(engine.text(report))
    return 1 if report["problems"] else 0


def dump(args) -> int:
    out = call("GET", f"/cli/dump/{args.account}/{args.kind}", params={"user": args.user}).json()
    if args.summary:
        for c in out:
            c["count"] = len(c.pop("records", []))
            c["problems"] = len(c.get("problems", []))
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def main() -> None:
    p = argparse.ArgumentParser(prog="slate-bridge", description="Calendars and contacts into a Slate vault.")
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="run the bridge and its admin page (what the container does)")
    sub.add_parser("health", help="whether the bridge is up")
    sub.add_parser("status", help="the last sync and the accounts, as JSON")
    s = sub.add_parser("sync", help="sync now and print the report")
    s.add_argument("--user", default="", metavar="NAME", help="whose, beside Slate's container")
    s.add_argument("--explain", action="store_true", help="for each updated file, which keys changed (names only)")
    s.add_argument("--confirm", action="append", default=[], metavar="ACCOUNT",
                   help="delete ACCOUNT's files even though its read came back empty")
    s.add_argument("--accept", action="append", default=[], choices=["empty", "foreign"],
                   help="go on although the vault is empty, or holds another bridge's files")
    s.add_argument("--records", metavar="FILE", help="sync from a records file instead of the accounts")
    s.add_argument("--vault", metavar="DIR", help="with --records, the folder to write into")
    s.add_argument("--manifest", metavar="FILE", help="with --records, where to keep the manifest between runs")
    d = sub.add_parser("dump", help="what an account holds, as JSON")
    d.add_argument("kind", choices=["calendars", "contacts"])
    d.add_argument("account", help="the account's id, from `status`")
    d.add_argument("--user", default="", metavar="NAME", help="whose, beside Slate's container")
    d.add_argument("--summary", action="store_true", help="counts only")
    args = p.parse_args()
    if args.command == "serve":
        serve()
    elif args.command == "health":
        call("GET", "/healthz")
    elif args.command == "status":
        print(json.dumps(call("GET", "/cli/status").json(), indent=2, ensure_ascii=False))
    else:
        sys.exit({"sync": sync, "dump": dump}[args.command](args))


if __name__ == "__main__":
    main()
