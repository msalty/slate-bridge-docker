"""Runs the Swift engine: the only code that writes vault files."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

ENGINE = os.environ.get("SLATE_BRIDGE_ENGINE", "slate-bridge-engine")


class EngineError(Exception):
    pass


def run(vault: Path, manifest: Path, accounts: list[dict], *, home_zone: str | None = None,
        window_start: str | None = None, attendee_cap: int = 12, confirmed: list[str] = (),
        explain: bool = False) -> dict:
    data = {"version": 1, "accounts": accounts, "attendeeCap": attendee_cap, "confirmed": list(confirmed)}
    if home_zone:
        data["homeZone"] = home_zone
    if window_start:
        data["windowStart"] = window_start
    temp = manifest.parent / "tmp"
    temp.mkdir(parents=True, exist_ok=True)
    # Everyone's calendar and contacts, for a moment: readable by us only.
    with tempfile.NamedTemporaryFile("w", dir=temp, suffix=".json", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        cmd = [ENGINE, "--vault", str(vault), "--state", str(manifest), "--input", f.name]
        # In a session of its own, so stopping the container lets it finish.
        r = subprocess.run(cmd + (["--explain"] if explain else []), capture_output=True, text=True,
                           start_new_session=True)
    if r.returncode != 0:
        raise EngineError(r.stderr.strip().removeprefix("slate-bridge-engine: ") or f"stopped ({r.returncode})")
    return json.loads(r.stdout)


def text(report: dict) -> str:
    """The report as slate-bridge-mac prints it."""
    lines = []
    for c in report["changes"]:
        if c["kind"] == "moved":
            lines.append(f"moved    {c['detail']} → {c['path']}")
        elif c["kind"] == "deleted":
            lines.append(f"deleted  {c['path']} ({c['detail']})")
        else:
            lines.append(f"{c['kind']}  {c['path']}")
            if why := report["details"].get(c["path"]):
                lines.append("         changed: " + ", ".join(why))
    lines += [f"problem  {p}" for p in report["problems"]]
    lines.append(f"{report['events']} events · {report['contacts']} contacts · "
                 f"{len(report['changes'])} changed · {report['unchanged']} unchanged")
    return "\n".join(lines)
