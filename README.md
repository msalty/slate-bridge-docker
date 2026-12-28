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

This is for one vault, in a folder on this machine. If you run Slate's own
container, see [Beside Slate's own container](#beside-slates-own-container). On
Umbrel, install it from
[msalty-umbrel](https://github.com/msalty/msalty-umbrel).

Save [`compose.yaml`](compose.yaml) in a folder of its own, and put a password
of at least 12 characters in `admin-password.txt` beside it. In `compose.yaml`,
set your vault folder, your time zone, and `PUID`/`PGID` to the vault's owner.
Make sure the vault folder exists. Then:

```bash
docker compose up -d
```

To update it later:

```bash
docker compose pull && docker compose up -d
```

Open <http://localhost:8787>, sign in, and choose **Add account**. Tick what to
include and press **Save and sync**. Everything starts ticked except birthdays,
holidays and subscriptions.

It then syncs at start, every 15 minutes, on **Sync now**, and within about two
minutes of a change to a calendar or contact.

**Only one Slate Bridge may write a vault.** If the Mac app has been writing
this one, quit it and delete `.backstage/calendar` and `Contacts/Address Book`
from the vault first. The container writes them again, and refuses to start
until then rather than write everything twice. Copy anything you edited by hand
in those folders first.

### Beside Slate's own container

One bridge serves everyone who has a vault there.
[`compose.slate.yaml`](compose.slate.yaml) runs the two together. What makes it
so is `SLATE_SERVER`, with Slate's whole `/vault` mounted at `/vault` and the
same `PUID` and `PGID`.

- **People** sign in with their Slate name and password, which the bridge
  checks by asking Slate. Each has their own accounts, settings and history,
  and a sync into their own vault only. Nobody has to be added first.
- **The admin** signs in as `admin` with the bridge's `ADMIN_PASSWORD`, and sees
  who uses it and whether their sync works, but not which calendars or contacts
  they have.
- **Photos** set in Slate show here too, if its `/config/photos` is mounted
  read-only at `/photos`, as in `compose.slate.yaml`. You see your own, and the
  admin sees everyone's. Make the folder first if nobody has a photo yet, owned
  by `PUID`: one that Docker makes is root's, and Slate can't save photos in it.
  Never mount the rest of `/config`, which has password hashes and keys.
- **Vault folders:** somebody whose Slate syncs a folder such as `Work` enters
  it under Settings before adding an account.
- **When a user is removed in Slate**, their sync stops. If the name is later
  given to somebody else, the bridge refuses them until the admin has said
  whether it is the same person, so nobody gets another person's calendars.
- A password changed in Slate, or a user removed there, ends a sign-in here
  within 12 hours. A removed user is shut out at once.

Only let in people you trust with your network: whoever adds a CalDAV server or
a calendar link has the bridge fetch that address from where it runs.

A bridge that was set up for one person (`./data/vault/alice:/vault`) goes on
working as it was. Its accounts do not carry over: to switch, remove them with
*Delete its files*, then set it up as above.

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
| `SLATE_SERVER` | Slate's container as the bridge reaches it, such as `http://slate:8080`. With it, `/vault` is Slate's and people sign in with their Slate passwords |
| `TZ` | Your home time zone, read the first time only. Default UTC. Beside Slate, each person's is their browser's |
| `SLATE_BRIDGE_KEY_FILE`, `SLATE_BRIDGE_KEY` | The key that encrypts stored sign-ins. Without it, one is made in `/state` |
| `PUBLIC_PORT` | The port on the host, if it isn't 8787. Only Google's sign-in uses it |

| Volume | Holds |
| --- | --- |
| `/vault` | Your vault, or Slate's, with a folder for each user |
| `/photos` | Optional, read-only: Slate's `/config/photos` |
| `/state` | Settings, sign-ins, history, and the record of files written. Back it up: without it the bridge no longer knows its own files |

### What it keeps

Passwords and sign-ins are encrypted in `/state/config.json`. The key is made
in `/state/secret.key` (beside Slate, in `/state/users/<name>/` for each person), so somebody with the whole folder has both. To keep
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

Beside Slate, `sync` and `dump` take `--user alice`. `slate-bridge --help` lists
the rest.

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
