# slate-bridge-docker

One container that writes calendars and contacts into a Slate vault: the Swift
engine from slate-bridge-mac (`engine/`) with Python connectors, scheduler and
admin page (`bridge/`). It follows `docs/SERVER-PLAN.md` in
msalty/slate-bridge-mac, in a repository of its own. The file format is
`docs/calendar-contacts.md` in msalty/slate, which wins over anything here.

## Rules

- `engine/Sources/BridgeCore` and `BridgeWriter` are upstream's. Read
  `engine/UPSTREAM.md` before changing them.
- Only the engine writes vault files.
- A connector returns everything or raises `ReadError`. A short list means
  deleted files. An item it cannot parse goes in `Records.unreadable`.
- Output is deterministic: anything a server may reorder gets sorted.
- The input JSON (`engine/Sources/slate-bridge-engine/main.swift` and
  `bridge/slate_bridge/engine.py`) is a contract: change both sides together
  and bump its `version`.
- Beside Slate (`SLATE_SERVER`), nobody reaches another person's accounts,
  settings or vault, and the admin sees counts and
  Slate's photos only. In `web.py`, `config` and
  `bridge` are the signed-in person's; `people.py` says whose vault is whose.
- The pages look like Slate's admin: `static/slate.css` is a copy of its
  stylesheet, never edited here. The bridge's own rules go in `bridge.css`.
- No names, titles or paths in the container's log.
- Test with scratch vaults and test accounts, never the owner's.

## Commands

- `docker build -t slate-bridge .` runs the engine's tests too.
- `pip install -r bridge/requirements-test.txt && bridge/test.sh`
