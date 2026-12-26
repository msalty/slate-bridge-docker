"""Settings and accounts, in /state/config.json. Passwords and sign-ins are
encrypted there with a key kept apart from it."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken

from . import dav, feed, google, microsoft
from .common import ReadError, slug, zone_or_none

TYPES = {
    "icloud": "iCloud", "fastmail": "Fastmail", "nextcloud": "Nextcloud", "dav": "CalDAV / CardDAV",
    "google": "Google", "microsoft": "Microsoft 365 / Outlook", "feed": "Calendar link (ICS)",
}


class ConfigError(Exception):
    pass


def write_private(path: Path, data: str) -> None:
    """Whole or not at all, and readable by its owner only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # made 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def from_env(name: str) -> str | None:
    """`NAME_FILE` (a Docker secret) or `NAME`."""
    if path := os.environ.get(f"{name}_FILE"):
        try:
            return Path(path).read_text(encoding="utf-8").strip() or None
        except OSError as e:
            raise ConfigError(f"{name}_FILE cannot be read: {e.strerror}") from None
    return os.environ.get(name) or None


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return salt.hex() + ":" + hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def check_password(password: str, stored: str) -> bool:
    salt, _, digest = stored.partition(":")
    given = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()
    return secrets.compare_digest(given, digest)


class Config:
    def __init__(self, state: Path):
        self.state = state
        self.path = state / "config.json"
        self._lock = threading.RLock()
        self._connectors: dict[str, tuple[str, object]] = {}
        zone = zone_or_none(os.environ.get("TZ")) or ZoneInfo("UTC")
        self.data = {
            "version": 1,
            # The home zone is taken from TZ once, then stays as set: a changed
            # TZ must not rewrite every meeting.
            "settings": {"homeZone": zone.key, "monthsBack": 1, "monthsAhead": 3, "attendeeCap": 12,
                         "syncMinutes": 15, "checkMinutes": 2},
            "apps": {}, "accounts": [],
        }
        if self.path.exists():
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            saved["settings"] = {**self.data["settings"], **saved.get("settings", {})}
            self.data |= saved
        self._fernet = Fernet(self._key())
        self._save()

    def _key(self) -> bytes:
        if key := from_env("SLATE_BRIDGE_KEY"):
            if len(key) < 16:
                raise ConfigError("SLATE_BRIDGE_KEY needs at least 16 characters")
        else:
            path = self.state / "secret.key"
            if not path.exists():
                write_private(path, secrets.token_urlsafe(48))
            key = path.read_text(encoding="utf-8").strip()
        return base64.urlsafe_b64encode(hashlib.sha256(b"slate-bridge:" + key.encode()).digest())

    def _save(self) -> None:
        write_private(self.path, json.dumps(self.data, indent=2, ensure_ascii=False) + "\n")

    # --- Settings

    @property
    def settings(self) -> dict:
        return dict(self.data["settings"])

    @property
    def home(self) -> ZoneInfo:
        return ZoneInfo(self.data["settings"]["homeZone"])

    @property
    def folder(self) -> str:
        """The folder of the vault that is written into, when that is not the
        whole of it."""
        return self.data.get("folder", "")

    def set_folder(self, folder: str) -> None:
        with self._lock:
            self.data["folder"] = folder
            self._save()

    def set_settings(self, form: dict) -> None:
        limits = {"monthsBack": (0, 24), "monthsAhead": (1, 24), "attendeeCap": (0, 500),
                  "syncMinutes": (5, 1440), "checkMinutes": (0, 1440)}
        new = self.settings
        for key, (lo, hi) in limits.items():
            if key in form:
                try:
                    value = int(form[key])
                except ValueError:
                    raise ConfigError(f"{key} must be a number") from None
                if not lo <= value <= hi:
                    raise ConfigError(f"{key} must be between {lo} and {hi}")
                new[key] = value
        if "homeZone" in form:
            if not zone_or_none(form["homeZone"]):
                raise ConfigError("That is not a time zone like America/New_York")
            new["homeZone"] = form["homeZone"]
        with self._lock:
            self.data["settings"] = new
            self._save()

    # --- The owner's own Google and Microsoft app registrations

    def app(self, provider: str) -> dict:
        saved = self.data["apps"].get(provider, {})
        return {**saved, "secret": self.open(saved["secret"])["secret"]} if saved.get("secret") else dict(saved)

    def set_app(self, provider: str, client_id: str, secret: str = "", tenant: str = "") -> None:
        if not client_id:
            raise ConfigError("The client ID is missing")
        if tenant and not re.fullmatch(r"[A-Za-z0-9.-]+", tenant):
            raise ConfigError("The tenant is a domain or an ID, like contoso.onmicrosoft.com")
        app = {"clientId": client_id}
        if secret:
            app["secret"] = self.seal({"secret": secret})
        if tenant:
            app["tenant"] = tenant
        with self._lock:
            self.data["apps"][provider] = app
            self._save()

    # --- Secrets

    def seal(self, secret: dict) -> str:
        return self._fernet.encrypt(json.dumps(secret).encode()).decode()

    def open(self, sealed: str) -> dict:
        try:
            return json.loads(self._fernet.decrypt(sealed.encode()))
        except InvalidToken:
            raise ReadError("its sign-in cannot be decrypted: SLATE_BRIDGE_KEY has changed; sign in again") from None

    # --- Accounts

    @property
    def accounts(self) -> list[dict]:
        with self._lock:
            return copy.deepcopy(self.data["accounts"])

    def account(self, id: str) -> dict | None:
        return next((a for a in self.accounts if a["id"] == id), None)

    def add(self, type: str, name: str, secret: dict, **fields) -> dict:
        """The id is the `source:` in every file, made from the name now and
        fixed for the life of the account."""
        name = " ".join(name.split()) or TYPES[type]
        id = slug(name) or "account"
        with self._lock:
            if any(a["id"] == id for a in self.data["accounts"]):
                raise ConfigError(f"There is already an account called {name}. Give this one another name.")
            account = {"id": id, "name": name, "folder": name, "type": type, "secret": self.seal(secret),
                       "addresses": [], "calendars": None, "contacts": None, "ready": False, **fields}
            self.data["accounts"].append(account)
            self._save()
        return copy.deepcopy(account)

    def update(self, id: str, **fields) -> None:
        with self._lock:
            for a in self.data["accounts"]:
                if a["id"] == id:
                    a.update(fields)
                    self._save()
                    return
        raise ConfigError("That account is gone")

    def remove(self, id: str) -> None:
        with self._lock:
            self.data["accounts"] = [a for a in self.data["accounts"] if a["id"] != id]
            self._connectors.pop(id, None)
            self._save()

    def connector(self, account: dict):
        """The account's connector, kept between runs so its access token is."""
        id = account["id"]
        app = self.data["apps"].get(account["type"], {})
        # Microsoft hands out a new refresh token at each use: that alone is
        # no reason for a new connector.
        mark = json.dumps([account.get(k) for k in ("type", "url", "contactsUrl", "username", "addresses", "name",
                                                    "signedIn")] + [app])
        if account["type"] not in ("microsoft",):
            mark += account["secret"]
        with self._lock:
            known = self._connectors.get(id)
        if known and known[0] == mark:
            return known[1]
        made = self.connect(account["type"], self.open(account["secret"]), account,
                            save=lambda s: self.update(id, secret=self.seal(s)))
        with self._lock:
            self._connectors[id] = (mark, made)
        return made

    def connect(self, type: str, secret: dict, fields: dict, save=lambda s: None):
        addresses = fields.get("addresses") or []
        if type == "google":
            app = self.app("google")
            return google.Google(app.get("clientId", ""), app.get("secret", ""), secret, addresses)
        if type == "microsoft":
            app = self.app("microsoft")
            return microsoft.Microsoft(app.get("clientId", ""), app.get("tenant", ""), secret, addresses, save)
        if type == "feed":
            return feed.Feed(secret["url"], fields["name"], addresses)
        return dav.Dav(fields["url"], fields.get("contactsUrl") or "", fields["username"], secret["password"],
                       addresses)
