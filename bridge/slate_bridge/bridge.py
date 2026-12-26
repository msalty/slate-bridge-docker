"""When to sync and what a sync is: at start, every 15 minutes, on Sync now,
and soon after a calendar or an address book says it changed. One at a time;
asked for during a run, one more runs after it."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from . import engine
from .common import UTC, ReadError, Window
from .config import Config, write_private

log = logging.getLogger("slate-bridge")

TRIGGERS = {"launch": "Started", "timer": "On schedule", "calendars": "Calendars changed",
            "contacts": "Contacts changed", "manual": "Sync now", "settings": "Settings changed",
            "confirmed": "Deletions confirmed", "removed": "Account removed"}
KEEP = 300
CALENDAR_ROOT = ".backstage/calendar"
CONTACTS_ROOT = "Contacts/Address Book"
JUNK = {".DS_Store", "lost+found", "@eaDir", ".stfolder", ".stversions", "Thumbs.db"}


class Blocked(Exception):
    """A sync that must not run until the owner looks. With `accept`, the
    owner may say it is all right."""

    def __init__(self, message: str, accept: str | None = None):
        super().__init__(message)
        self.accept = accept


class Bridge:
    def __init__(self, config: Config, vault: Path, need_mount: bool = True):
        self.config = config
        self.base = vault
        self.need_mount = need_mount
        self.manifest = config.state / "manifest.json"
        self.activity_path = config.state / "activity.json"
        self.syncing = False
        self.last: dict = {}  # the last finished run: when, counts, problems, unconfirmed
        self.blocked: Blocked | None = None
        self.activity: list[dict] = self._load_activity()
        self._pending: set[str] = set()
        self._confirm: set[str] = set()
        self._accept: set[str] = set()
        self._wake = threading.Condition()
        self._run_lock = threading.Lock()
        self._write_lock = threading.Lock()  # held while the engine writes
        self._stop = False
        self._stamps: dict[tuple[str, str], str] = {}
        self._pool = ThreadPoolExecutor(8, thread_name_prefix="read")

    @property
    def vault(self) -> Path:
        return self.base / self.config.folder

    def entries(self) -> dict:
        """What the engine has written, by account."""
        if not self.manifest.exists():
            return {}
        return json.loads(self.manifest.read_text(encoding="utf-8")).get("entries", {})

    def tick(self) -> None:
        """Called at least once a minute."""

    def _load_activity(self) -> list[dict]:
        try:
            return json.loads(self.activity_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except ValueError:
            log.warning("activity.json could not be read; starting a new one")
            return []

    # --- Asking for a sync

    def sync_soon(self, trigger: str, confirm: str | None = None, accept: str | None = None) -> None:
        with self._wake:
            self._pending.add(trigger)
            if confirm:
                self._confirm.add(confirm)
            if accept:
                self._accept.add(accept)
            self._wake.notify_all()

    def stop(self) -> None:
        with self._wake:
            self._stop = True
            self._wake.notify_all()
        # A run that is writing finishes; one still reading is let go.
        self._write_lock.acquire()

    def finish(self) -> None:
        """Stops for good, once the run under way has ended."""
        self.stop()
        self._write_lock.release()
        self._run_lock.acquire()

    @contextlib.contextmanager
    def _writing(self):
        with self._write_lock:
            if self._stop:
                raise Blocked("Slate Bridge is stopping.")
            yield

    def loop(self) -> None:
        self.sync_soon("launch")
        next_sync = next_check = 0.0
        while True:
            with self._wake:
                while not self._pending and not self._stop:
                    s = self.config.settings
                    due = min(next_sync, next_check) if s["checkMinutes"] else next_sync
                    if (wait := due - time.monotonic()) <= 0:
                        break
                    self._wake.wait(min(wait, 60))
                    self.tick()
                if self._stop:
                    return
                triggers = set(self._pending)
                confirm, accept = set(self._confirm), set(self._accept)
                self._pending.clear(), self._confirm.clear(), self._accept.clear()
            try:
                if not triggers and time.monotonic() >= next_sync:
                    triggers = {"timer"}
                if not triggers:
                    triggers = self.changed()
                if triggers:
                    self.sync(triggers, confirm, accept)
                    next_sync = time.monotonic() + 60 * self.config.settings["syncMinutes"]
            except Exception:
                log.exception("the sync stopped unexpectedly")
                next_sync = time.monotonic() + 60 * self.config.settings["syncMinutes"]
            next_check = time.monotonic() + 60 * max(1, self.config.settings["checkMinutes"])

    # --- Noticing changes

    def _stamp(self, account: dict, kind: str) -> str | None:
        ids = account[kind]
        if not ids:
            return None
        try:
            return self.config.connector(account).stamp(kind, ids)
        except ReadError:
            return None  # the next full sync reports it
        except Exception:
            log.exception("checking %s for changes failed", account["id"])
            return None

    def _all_stamps(self) -> dict[tuple[str, str], str]:
        jobs = {(a["id"], kind): self._pool.submit(self._stamp, a, kind)
                for a in self.config.accounts if a["ready"] for kind in ("calendars", "contacts")}
        return {k: v for k, job in jobs.items() if (v := job.result())}

    def changed(self) -> set[str]:
        """Which kinds changed since the last sync took their stamps."""
        now = self._all_stamps()
        return {kind for (id, kind), stamp in now.items() if self._stamps.get((id, kind)) not in (None, stamp)}

    # --- One sync

    def check(self, accept: set[str] = frozenset()) -> None:
        """Whether the vault is there, ours to write, and the one written before."""
        self.check_root(self.vault)
        self.check_vault(accept)

    def check_root(self, root: Path) -> None:
        if not root.is_dir():
            raise Blocked(f"There is no vault folder at {root}. Mount yours there.")
        if self.need_mount and not os.path.ismount(root):
            raise Blocked(f"No folder is mounted at {root}, so files would be lost with the container. "
                          "Add your vault under volumes: in compose.yaml.")

    def check_vault(self, accept: set[str]) -> None:
        if not os.access(self.vault, os.W_OK | os.X_OK):
            raise Blocked(f"The vault cannot be written by user {os.getuid()}:{os.getgid()}. "
                          "Set PUID and PGID to the owner of the vault folder.")
        written = sum(len(v) for v in self.entries().values())
        if written and "empty" not in accept and not any(p.name not in JUNK for p in self.vault.iterdir()):
            raise Blocked(f"The vault folder is empty, but {written} files were written to it before. "
                          "Check that the right folder is mounted. To write them all again, choose Continue.", "empty")
        if not self.manifest.exists() and "foreign" not in accept:
            if n := self._foreign():
                raise Blocked(
                    f"The vault already holds {n} calendar or contact files from another Slate Bridge, such as the "
                    f"Mac app, or from this one before its /state was lost. Only one may write a vault, and going on "
                    f"would add a second copy of each. Stop the other one and delete the folders {CALENDAR_ROOT} and "
                    f"{CONTACTS_ROOT}, then sync. To add to them anyway, choose Continue.", "foreign")

    def _foreign(self) -> int:
        n = 0
        for root in (CALENDAR_ROOT, CONTACTS_ROOT):
            for path in (self.vault / root).rglob("*.md"):
                try:
                    with path.open(encoding="utf-8", errors="replace") as f:
                        head = f.read(65536).split("\n---", 1)[0]
                except OSError:
                    continue
                n += "\nsource:" in head and "\nuid:" in head
        return n

    def read(self, account: dict, window: Window) -> dict:
        """One account as the engine takes it. Calendars and contacts fail
        apart; either failing deletes nothing of its own."""
        out = {"source": account["id"], "folder": account["folder"], "problems": [], "unreadable": []}
        for kind, key in (("calendars", "events"), ("contacts", "contacts")):
            ids = account[kind]
            if ids is None:
                continue  # the account has none, or they were not asked for
            if not ids:
                out[key] = []  # all unticked: the engine asks before deleting
                continue
            try:
                c = self.config.connector(account)
                r = c.read_events(ids, window) if kind == "calendars" else c.read_contacts(ids)
                out[key] = r.records
                out["unreadable"] += r.unreadable
                out["problems"] += r.problems
            except ReadError as e:
                out[f"{key}Failed"] = str(e)
            except Exception as e:
                log.exception("reading %s of %s failed", kind, account["id"])
                out[f"{key}Failed"] = f"unexpected {type(e).__name__}; see the container's log"
        return out

    def sync(self, triggers: set[str], confirm: set[str] = frozenset(), accept: set[str] = frozenset(),
             explain: bool = False) -> dict:
        with self._run_lock:
            if self._stop:
                return {"problems": [], "changes": [], "failure": "Slate Bridge is stopping."}
            self.syncing = True
            try:
                return self._sync(triggers, confirm, accept, explain)
            finally:
                self.syncing = False

    def _sync(self, triggers, confirm, accept, explain) -> dict:
        entry = {"date": datetime.now(UTC).isoformat(timespec="seconds"),
                 "triggers": [t for t in TRIGGERS if t in triggers], "changes": [], "problems": []}
        report = None
        try:
            self.check(accept)
            self.blocked = None
            accounts = [a for a in self.config.accounts if a["ready"]]
            if not accounts:
                return entry  # nothing to do, and no manifest to begin
            s = self.config.settings
            window = Window.around(datetime.now(UTC), self.config.home, s["monthsBack"], s["monthsAhead"])
            # Taken before reading, so a change made during it is seen after.
            self._stamps = self._all_stamps() if s["checkMinutes"] else {}
            reads = list(self._pool.map(lambda a: self.read(a, window), accounts))
            with self._writing():
                report = engine.run(self.vault, self.manifest, reads, home_zone=s["homeZone"],
                                    window_start=window.start.date().isoformat(), attendee_cap=s["attendeeCap"],
                                    confirmed=sorted(confirm), explain=explain)
            entry |= {"changes": report["changes"], "problems": report["problems"]}
            self.last = {"date": entry["date"], **{k: report[k] for k in
                                                   ("events", "contacts", "problems", "unconfirmed")}}
        except Blocked as e:
            self.blocked = e
            entry["failure"] = str(e)
        except (engine.EngineError, OSError, ValueError) as e:
            entry["failure"] = f"The sync failed: {e}"
            self.last = {**self.last, "problems": [entry["failure"]]}
        self._record(entry, report)
        return entry | ({"report": report} if report else {})

    def remove(self, id: str, delete_files: bool) -> None:
        """Takes an account away, its files too if asked: still only those the
        engine wrote and nobody edited."""
        account = self.config.account(id)
        if not account:
            return
        with self._run_lock:
            if delete_files and self.manifest.exists():
                self.check()
                with self._writing():
                    report = engine.run(self.vault, self.manifest, [
                        {"source": id, "folder": account["folder"], "events": [], "contacts": []}], confirmed=[id])
                for c in report["changes"]:
                    if c["kind"] == "deleted":
                        c["detail"] = "account removed"
                self._record({"date": datetime.now(UTC).isoformat(timespec="seconds"), "triggers": ["removed"],
                              "changes": report["changes"], "problems": report["problems"]}, report)
            self.config.remove(id)

    # --- Telling

    def _record(self, entry: dict, report: dict | None) -> None:
        # A block that goes on is one line in the history, not one per try.
        if not (entry.get("failure") and self.activity and self.activity[0].get("failure") == entry["failure"]):
            self.activity.insert(0, entry)
            del self.activity[KEEP:]
        write_private(self.activity_path, json.dumps(self.activity, ensure_ascii=False))
        body = engine.text(report) if report else f"failed: {entry['failure']}"
        write_private(self.config.state / "logs" / "last-sync.log", f"{entry['date']}\n{body}\n")
        # Counts only on stdout: paths are people's names and meetings.
        why = ", ".join(TRIGGERS[t] for t in entry["triggers"])
        if report:
            log.info("synced (%s): %d events, %d contacts, %d changed, %d problems", why, report["events"],
                     report["contacts"], len(entry["changes"]), len(entry["problems"]))
        else:
            log.warning("not synced (%s): %s", why, entry["failure"])

    def clear_activity(self) -> None:
        self.activity = []
        write_private(self.activity_path, "[]")


def summary(entry: dict) -> str:
    if entry.get("failure"):
        return entry["failure"]
    n = len(entry["problems"])
    if not entry["changes"]:
        return f"No changes · {n} problem{'s' if n > 1 else ''}" if n else "No changes"
    count = lambda kind: sum(c["kind"] == kind for c in entry["changes"])  # noqa: E731
    return " · ".join(f"{count(k)} {k}" for k in ("created", "updated", "moved", "deleted") if count(k))
