"""Who the bridge works for. With Slate's own container, everyone who has a
vault there: each signs in with their Slate name and password, and has their
own accounts, settings and sign-ins, in /state/users/<name>, and their own
sync into /vault/<name>. Without it, one person: the owner of /vault."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import threading
from pathlib import Path

import requests

from .bridge import JUNK, Blocked, Bridge
from .config import Config, ConfigError, write_private

# Slate's own rules, from docker/admin/users.go and folders.go.
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
FOLDER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 ._-]{0,62}[A-Za-z0-9_-])?")
ADMIN = "admin"


class Slate:
    """Slate's container, asked whether a password is right by opening the
    vault with it. Nothing of Slate's own needs to be read for that."""

    def __init__(self, url: str):
        self.url = url.rstrip("/")

    def knows(self, name: str, password: str) -> bool:
        if not NAME.fullmatch(name):
            return False
        given = base64.b64encode(f"{name}:{password}".encode()).decode()
        try:
            with requests.Session() as s:
                s.trust_env = False  # a neighbour: no proxy, no .netrc
                r = s.request("PROPFIND", f"{self.url}/dav/{name}/", timeout=10, allow_redirects=False,
                              headers={"Authorization": f"Basic {given}", "Depth": "0"})
        except requests.RequestException:
            raise ConfigError("Slate did not answer, so the password could not be checked. Is it running?") from None
        if r.status_code in (401, 403):  # 403: no such user, or their vault is gone
            return False
        if r.status_code != 207:
            raise ConfigError(f"Slate answered {r.status_code}, so the password could not be checked.")
        return True


class Person:
    """One person: their settings and their sync."""

    def __init__(self, name: str, config: Config, bridge: Bridge):
        self.name, self.config, self.bridge = name, config, bridge


class UserBridge(Bridge):
    """A sync into one user's vault inside Slate's."""

    def __init__(self, name: str, config: Config, vaults: Path, need_mount: bool = True):
        self.vaults = vaults
        self._mark_path = config.state / "vault.json"
        self._mark_lock = threading.Lock()
        super().__init__(config, vaults / name, need_mount)

    def check(self, accept=frozenset()) -> None:
        self.check_root(self.vaults)
        match self.whose():
            case "missing":
                raise Blocked("Your vault is not on this server any more. Ask whoever runs it.")
            case "stranger":
                raise Blocked("This is not the vault that was here before. Whoever runs this server has to look.")
        if not self.vault.is_dir() or self.vault.is_symlink():
            raise Blocked(f"There is no folder called {self.config.folder} in your vault. If Slate has a new one, "
                          "choose it in Settings.")
        self.check_vault(accept)

    def tick(self) -> None:
        self.whose()

    def whose(self) -> str:
        """Whether the vault is still the one these accounts belong to:
        "ours", "missing" or "stranger". Slate's admin can remove a user and
        later give the name to somebody else, who must not get the first one's
        calendars. A vault is ours by its folder's inode; once it has been
        seen missing, or has another inode (a restored backup), only by
        holding a file the bridge wrote."""
        with self._mark_lock:
            try:
                here = self.base.lstat().st_ino if self.base.is_dir() and not self.base.is_symlink() else None
                others = here is not None or any(p.name not in JUNK for p in self.vaults.iterdir())
            except OSError:
                return "missing"
            mark = json.loads(self._mark_path.read_text(encoding="utf-8")) if self._mark_path.exists() else {}
            if here is None:
                # An empty /vault is one that did not get mounted: no news.
                if others and mark.get("inode"):
                    write_private(self._mark_path, json.dumps({"inode": None}))
                return "missing"
            if mark.get("inode") == here:
                return "ours"
            if not self.config.data["accounts"] and not self.config.data["apps"] or self._wrote_here():
                write_private(self._mark_path, json.dumps({"inode": here}))
                return "ours"
            return "stranger"

    def _wrote_here(self) -> bool:
        return any((self.vault / e["path"]).is_file() for kept in self.entries().values() for e in kept.values())

    def keep(self) -> None:
        """The admin says that the vault there is the same person's."""
        with self._mark_lock:
            write_private(self._mark_path, json.dumps({"inode": self.base.lstat().st_ino}))
        self.sync_soon("settings")

    def move(self, folder: str) -> None:
        """Another vault folder, such as Work, as Slate's own sync has it."""
        if folder == self.config.folder:
            return
        if folder and (not FOLDER.fullmatch(folder) or (self.base / folder).is_symlink()
                       or not (self.base / folder).is_dir()):
            raise ConfigError(f"There is no folder called {folder} in your vault.")
        with self._run_lock:
            if self.config.accounts:
                raise ConfigError("Remove your accounts before choosing another vault folder: their files are in this one.")
            self.manifest.unlink(missing_ok=True)
            self.config.set_folder(folder)


class One:
    """The owner of the one vault that is mounted."""

    slate = None

    def __init__(self, config: Config, bridge: Bridge):
        self.person = Person("", config, bridge)

    def get(self, name: str = "") -> Person | None:
        return self.person

    def all(self) -> list[Person]:
        return [self.person]

    def start(self) -> None:
        threading.Thread(target=self.person.bridge.loop, daemon=True, name="sync").start()

    def stop(self) -> None:
        self.person.bridge.stop()


class Everyone:
    """Slate's users, each from their first sign-in here."""

    def __init__(self, state: Path, vaults: Path, slate: Slate, need_mount: bool = True, photos: Path | None = None):
        self.photos = photos
        self.root, self.vaults, self.slate, self.need_mount = state / "users", vaults, slate, need_mount
        self._lock = threading.Lock()
        self._running = False
        self._leaving: set[str] = set()
        self._all: dict[str, Person] = {}
        self.root.mkdir(parents=True, exist_ok=True)
        for path in sorted(self.root.iterdir()):
            if path.is_dir() and NAME.fullmatch(path.name):
                self._all[path.name] = self._make(path.name)

    def _make(self, name: str) -> Person:
        config = Config(self.root / name)
        return Person(name, config, UserBridge(name, config, self.vaults, self.need_mount))

    def get(self, name: str = "") -> Person | None:
        with self._lock:
            return self._all.get(name)

    def photo(self, name: str) -> tuple[Path, str] | None:
        """Somebody's photo in Slate and its version, if Slate's photos folder
        is mounted and they have one."""
        if not self.photos or not NAME.fullmatch(name):
            return None
        path = self.photos / f"{name}.jpg"
        try:
            version = f"{path.stat().st_mtime_ns:x}"
        except OSError:
            return None
        return (path, version) if path.is_file() and os.access(path, os.R_OK) else None

    def all(self) -> list[Person]:
        with self._lock:
            return [self._all[n] for n in sorted(self._all)]

    def welcome(self, name: str, zone: str = "") -> Person:
        """The person who just signed in, new or not. A new one's home zone is
        their browser's."""
        with self._lock:
            if name not in self._all:
                if not NAME.fullmatch(name):
                    raise ConfigError("That is not a name in Slate.")
                if name in self._leaving:
                    raise ConfigError("Your setup here is being removed. Try again in a minute.")
                p = self._make(name)
                try:
                    p.config.set_settings({"homeZone": zone})
                except ConfigError:
                    pass
                p.bridge.whose()
                self._all[name] = p
                if self._running:
                    self._begin(p)
            return self._all[name]

    def _begin(self, p: Person) -> None:
        threading.Thread(target=p.bridge.loop, daemon=True, name="sync").start()

    def start(self) -> None:
        with self._lock:
            self._running = True
            for p in self._all.values():
                self._begin(p)

    def stop(self) -> None:
        for p in self.all():
            p.bridge.stop()

    def forget(self, name: str) -> None:
        """Somebody's accounts, settings and history. Their vault is left alone."""
        with self._lock:
            p = self._all.pop(name, None)
            if not p:
                return
            self._leaving.add(name)
        try:
            p.bridge.finish()
            shutil.rmtree(p.config.state)
        finally:
            with self._lock:
                self._leaving.discard(name)
