# agility-training-sniper

Watches the Woofits Agility BookWhen page (https://bookwhen.com/woofitsagility)
and pushes a phone notification when:

1. **A new event is posted** to the booking agenda
2. **An existing event becomes bookable** (goes from "Fully booked" to open spots)

Runs on GitHub Actions every 5 minutes; notifications arrive via
[ntfy.sh](https://ntfy.sh) push. Managed with [uv](https://docs.astral.sh/uv/);
the checker itself needs no third-party packages.

## Setup

### 1. Install ntfy on your phone

- Install the **ntfy** app (App Store / Play Store / F-Droid), or use https://ntfy.sh in a browser.
- Subscribe to a topic. The topic name is the address — pick something unguessable
  since anyone who knows it can send to you, e.g. `woofits-agility-x7k2p9`.
- Test it: publish anything to that topic from https://ntfy.sh and it should pop up.

### 2. Push this repo to GitHub

```bash
git remote add origin git@github.com:<you>/agility-training-sniper.git
git push -u origin main
```

### 3. Add the topic as a GitHub secret

Repo → Settings → Secrets and variables → Actions → **New repository secret**:

- Name: `NTFY_TOPIC` — value: your topic name from step 1 (just the topic, no URL)

That's it. The workflow (`.github/workflows/check.yml`) then polls every 5 minutes.
Notifications only fire on changes, so a quiet page means no pings.

Optional extras (Settings → Secrets / Variables):

- `NTFY_TOKEN` (secret) — if you protect the topic with an access token
- `NTFY_SERVER` (variable) — if you self-host ntfy (default `https://ntfy.sh`)

## How it works

- `checker.py` fetches the BookWhen agenda page, which server-renders every
  upcoming event as a table row with a code like `ev-sr623-20261219093000`
  (the code contains the start date/time).
- Rows showing BookWhen's `sold_out` icon ("Fully booked") are treated as not
  bookable; a row losing that icon means spots opened up.
- Seen events are stored in `state.json`, which the workflow commits back to the
  repo after each run. Delete `state.json` to make the next run re-seed quietly
  (no notification flood).
- First run after a state reset never notifies — it only records what's live.

Run locally (prints notifications instead of sending when `NTFY_TOPIC` is unset):

```bash
uv run checker.py                            # dry-run to stdout
NTFY_TOPIC=your-topic uv run checker.py      # actually push
```

## Notes & limits

- GitHub scheduled workflows can start a few minutes late under load, and are
  paused after 60 days of repo inactivity (the state commits count as activity,
  so normal use keeps it alive).
- BookWhen has no public API or iCal feed for this account, so the checker
  parses the rendered page. If BookWhen changes their HTML layout, the script
  exits non-zero ("parsed no events") and the Actions run fails as a signal.
- Notifications deep-link to the booking page itself; BookWhen opens event
  details in a JavaScript modal, so there is no per-event URL to link to.
