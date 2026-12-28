# agility-training-sniper

Watches BookWhen booking pages (e.g. https://bookwhen.com/woofitsagility) and
pushes a phone notification when:

1. **A new event is posted** to the booking agenda
2. **An existing event becomes bookable** (goes from "Fully booked" to open spots)

Supports any number of BookWhen accounts, each checked in its own parallel
GitHub Actions job. Notifications are prefixed with the account name, e.g.
`[woofitsagility] Booking OPEN`.

## Watching multiple accounts

Set a repository **variable** (Settings → Secrets and variables → Actions →
Variables tab → New repository variable):

- Name: `ACCOUNTS`
- Value: a JSON array. Entries are either a plain account-name string or an
  object with optional keyword filters:

```json
[
  "woofitsagility",
  {"account": "agilitybase", "exclude": ["Self Hire"]},
  {"account": "otherclub", "include": ["Grand Prix", "Championship"]}
]
```

The workflow's matrix expands over that list and checks every account in
parallel. A new account always seeds its state on the first run, so adding one
never triggers a notification flood. Nothing runs until `ACCOUNTS` is set.

### Keyword filters

Filters are **case-insensitive substring matches on the event title**:

- `include`: notify only when the title contains **any** of the keywords
  (empty/absent = include everything)
- `exclude`: suppress when the title contains **any** of the keywords;
  **exclusions always win** over inclusions

Filters apply at **notification time only** — every event is still tracked in
state, so editing filters never causes a notification flood. They apply to new
events and booking openings, not retroactively to events already in state.

The ntfy topic stays in the `NTFY_TOPIC` secret; all accounts share it, and
notifications are prefixed with the account name. (In the Actions UI, jobs for
object entries are labelled with the entry's JSON.)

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

- `checker.py` fetches each account's BookWhen page, which server-renders every
  upcoming event as a table row with a code like `ev-sr623-20261219093000`
  (the code contains the start date/time). Busy accounts only render the first
  20 rows; the checker follows the page's "Show more..." pagination
  (`GET <account>/calendar_items` with the page's `data-options` JSON) until
  the agenda is exhausted, so far-out events are covered too.
- Rows showing BookWhen's `sold_out` icon ("Fully booked") are treated as not
  bookable; a row losing that icon means spots opened up.
- Seen events are stored per account in `state/<account>.json`, which the
  workflow commits back to the repo after each run (parallel jobs commit
  different files and rebase-retry on push races). Delete an account's state
  file to make the next run re-seed it quietly (no notification flood).
- First run after a state reset never notifies — it only records what's live.

Run locally (prints notifications instead of sending when `NTFY_TOPIC` is unset):

```bash
uv run checker.py woofitsagility                         # one account
uv run checker.py club-a club-b                          # several accounts
uv run checker.py https://bookwhen.com/someclub          # full URL
uv run checker.py agilitybase --exclude "Self Hire"      # keyword filters
uv run checker.py agilitybase --include "Grand Prix" --exclude "Self Hire"
NTFY_TOPIC=your-topic uv run checker.py woofitsagility   # actually push
```

Note: `--include`/`--exclude` apply to every account in the invocation, so run
separately per account when each needs different filters (which is how the
Actions workflow calls it).

## Notes & limits

- GitHub scheduled workflows can start a few minutes late under load, and are
  paused after 60 days of repo inactivity (the state commits count as activity,
  so normal use keeps it alive).
- BookWhen has no public API or iCal feed for this account, so the checker
  parses the rendered page. If BookWhen changes their HTML layout, the script
  exits non-zero ("parsed no events") and the Actions run fails as a signal.
- Notifications deep-link to the booking page itself; BookWhen opens event
  details in a JavaScript modal, so there is no per-event URL to link to.
