# Slate Bridge for Docker

One container that writes your calendars and contacts into your
[Slate](https://github.com/msalty/slate) vault as ordinary Markdown files, so
meetings show on Slate's agenda and `[[Jane Doe]]` links to a real person.

It does what the Mac app,
[slate-bridge-mac](https://github.com/msalty/slate-bridge-mac), does, on
anything that runs Docker. The part that writes files is the Mac app's own
engine, so the files, their names and the safety rules are the same. The Mac
app reads accounts through macOS; the container signs in to them itself, so it
stores passwords (see [What it keeps](#what-it-keeps)). It only ever reads
your accounts. It never changes a calendar or a contact.

| Account | Calendars | Contacts | Signs in with |
| --- | --- | --- | --- |
| iCloud | ✓ | ✓ | App-specific password |
| Fastmail, Nextcloud, any CalDAV/CardDAV server | ✓ | ✓ | App password |
| Google | ✓ | ✓ | Your own [Google client](#google) |
| Exchange online, Microsoft 365, Outlook.com | ✓ | ✓ | Your own [app registration](#microsoft) |
| A calendar link (ICS) | ✓ | – | The link itself |

> **How far it is tested.** CalDAV and CardDAV are tested against a real server
> (Radicale). iCloud, Fastmail, Google and Microsoft are written from their
> documentation and have **not yet been run against live accounts**. Point it
> at an empty folder first and look at what it writes.

## Start

```bash
git clone https://github.com/msalty/slate-bridge-docker.git
```

In that folder, put a password of at least 12 characters in
`admin-password.txt`. In `compose.yaml`, set your vault folder, your time zone,
and `PUID`/`PGID` to the vault's owner. Make sure the vault folder exists. Then:

```bash
docker compose up -d --build
```

Open <http://localhost:8787>, sign in, and choose **Add account**. Tick what to
include and press **Save and sync**. Everything starts ticked except birthdays,
holidays and subscriptions.

It then syncs at start, every 15 minutes, on **Sync Now**, and within about two
minutes of a change to a calendar or contact.

**Only one Slate Bridge may write a vault.** If the Mac app has been writing
this one, quit it and delete `.backstage/calendar` and `Contacts/Address Book`
from the vault first. The container writes them again, and refuses to start
until then rather than write everything twice. Copy anything you edited by hand
in those folders first.

### Beside Slate's own container

Give both the same `PUID` and `PGID`, and mount one person's folder:
`./data/vault/alice:/vault`. Run one bridge per person.

## What it writes

```
<vault>/.backstage/calendar/<Account>/<year>/<month>/Standup (a41b).md
<vault>/Contacts/Address Book/<Account>/Jane Doe.md
```

One file per meeting occurrence, from a month back to three months ahead, and
one per contact. The Mac app's
[README](https://github.com/msalty/slate-bridge-mac#what-it-writes) shows them
in full.

## Your files are safe

- It overwrites or deletes a file only if it wrote that file, the file still
  carries its `source:`, and nobody has edited it since. A file you edit is
  left alone for good.
- It follows a file you move or rename, by its `uid:`.
- It deletes only after a complete read. If a server is down, refuses the
  sign-in, or sends part of a list, nothing is deleted. If an account that had
  something comes back empty, it asks you first.
- One event or contact it cannot read keeps its file as it was.
- It never rewrites an unchanged file.
- It stops, and says why, if no vault is mounted, if the vault is suddenly
  empty, or if another bridge has been writing it.

## Signing in

**iCloud:** make an app-specific password at
[account.apple.com](https://account.apple.com) → Sign-In and Security.

**Fastmail:** Settings → Privacy & Security → App passwords, with calendars and
contacts.

### Google

Google has no app passwords for calendars, so you make a client of your own,
once. (A calendar's *secret iCal address*, added as a calendar link, avoids
this, but has no contacts and Google can take hours to update it.)

1. In the [Google Cloud console](https://console.cloud.google.com), create a
   project. Under *APIs & Services → Library*, enable the **Google Calendar
   API** and the **People API**.
2. Under *Google Auth Platform*, set up the app as **External**, then under
   *Audience* choose **Publish app**. While it is in *Testing*, Google ends the
   sign-in every 7 days.
3. Under *Clients*, create an OAuth client of type **Desktop app**.
4. In Slate Bridge, add a Google account with that client ID and secret.
   Google warns that the app isn't verified. It is yours: choose
   *Advanced → Go to…*, and tick both calendars and contacts.
5. Google sends you to `http://127.0.0.1:8787`. If the bridge is on another
   machine, that page won't load. Copy its address and paste it where Slate
   Bridge asks.

### Microsoft

1. In [Microsoft Entra](https://entra.microsoft.com) → *App registrations*,
   make a new registration for accounts in any organization and personal
   accounts. It needs no redirect address.
2. Under *Authentication*, turn on **Allow public client flows**.
3. Under *API permissions*, add the delegated Microsoft Graph permissions
   **Calendars.Read**, **Contacts.Read** and **User.Read**.
4. In Slate Bridge, add a Microsoft account with the *Application (client) ID*,
   and type the code it shows at Microsoft's page.

An organization may want an administrator to approve this. Exchange servers
that an organization runs itself are not covered.

## Settings

The window, home time zone, attendee cap and timing are on the Settings page.
The container itself takes:

| Variable | Meaning |
| --- | --- |
| `ADMIN_PASSWORD_FILE`, `ADMIN_PASSWORD` | The admin page's password. With neither, one is made and shown once in the log |
| `PUID`, `PGID` | Who the files belong to. Default `1000` |
| `TZ` | Your home time zone, read the first time only. Default UTC |
| `SLATE_BRIDGE_KEY_FILE`, `SLATE_BRIDGE_KEY` | The key that encrypts stored sign-ins. Without it, one is made in `/state` |
| `PUBLIC_PORT` | The port on the host, if it isn't 8787. Only Google's sign-in uses it |

| Volume | Holds |
| --- | --- |
| `/vault` | Your vault |
| `/state` | Settings, sign-ins, history, and the record of files written. Back it up: without it the bridge no longer knows its own files |

### What it keeps

Passwords and sign-ins are encrypted in `/state/config.json`. The key is made
in `/state/secret.key`, so somebody with the whole folder has both. To keep
them apart, give a key of your own (16 characters or more) as a Docker secret
in `SLATE_BRIDGE_KEY_FILE`. The access asked for is read-only at Google and
Microsoft. App passwords have no read-only kind, but the bridge only reads.

The container's log has counts and problems. File names, which are people and
meetings, are only in `/state` and on the Activity page.

## Command line

```bash
docker exec slate-bridge slate-bridge sync --explain
```

```bash
docker exec slate-bridge slate-bridge status
```

```bash
docker exec slate-bridge slate-bridge dump calendars icloud --summary
```

`slate-bridge --help` lists the rest.

## Differences from the Mac app

- **Meeting and contact ids can differ** from the ones macOS gives, so a vault
  can't be handed from one to the other with its files kept.
- **Addresses** follow their country's layout for the common cases; macOS knows
  more of them.
- **Microsoft deletions** are noticed at the next 15-minute sync rather than
  within two minutes. So is every change in a calendar link.
- **An event in a time zone that only its own file defines** is written on your
  home zone's clock, at the same moment.

## Development

| Folder | What |
| --- | --- |
| `engine/` | Swift: the Mac app's engine and tests, and the small program around it. See [`engine/UPSTREAM.md`](engine/UPSTREAM.md) |
| `bridge/` | Python: the connectors, scheduling, admin page and command line |

`docker build -t slate-bridge .` builds the image and runs the engine's tests.
`bridge/test.sh` runs the Python tests with the engine from that image.
A `v*` tag publishes `ghcr.io/<owner>/slate-bridge-server` for amd64 and arm64.
