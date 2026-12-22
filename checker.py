#!/usr/bin/env python3
"""BookWhen event watcher - e.g. for https://bookwhen.com/woofitsagility

Polls one or more BookWhen account pages and detects, per account:
  1. New events posted to the agenda
  2. Existing events becoming bookable (transition from "Fully booked" to open)

and pushes a notification to an ntfy.sh topic.

Usage:
    uv run checker.py woofitsagility   # account name -> https://bookwhen.com/<name>
    uv run checker.py club-a club-b    # any number of accounts
    uv run checker.py https://bookwhen.com/someclub   # full URL also works

Stdlib only - no dependencies. State is kept per account in
state/<account>.json so it works both locally and in CI (GitHub Actions
commits the state files back).

Environment variables (per run):
  NTFY_TOPIC   (required to actually send; without it, notifications print to stdout)
  NTFY_SERVER  (optional, default https://ntfy.sh)
  NTFY_TOKEN   (optional, bearer token for a protected topic)
  PAGE_URL     (optional, overrides the URL for a single-account run)
  STATE_DIR    (optional, default "state")
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

# Env vars are read with `or` fallbacks because GitHub Actions sets them to an
# empty string when the corresponding repo variable/secret is unset, and an
# empty string must not override the defaults.
STATE_DIR = os.environ.get("STATE_DIR") or "state"
NTFY_SERVER = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC") or ""
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) agility-training-sniper/1.0"

HTML_ENTITIES = {
    "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"',
    "&#39;": "'", "&rsquo;": "\u2019", "&nbsp;": " ",
}


def url_for_account(target: str) -> str:
    """Accept an account name or a full BookWhen URL."""
    if target.startswith("http://") or target.startswith("https://"):
        return target
    return f"https://bookwhen.com/{target.strip('/')}"


def fetch(url: str) -> str:
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", "replace")


def strip_tags(fragment: str) -> str:
    fragment = re.sub(r"<script.*?</script>", " ", fragment, flags=re.S)
    fragment = re.sub(r"<[^>]+>", "\n", fragment)
    for ent, ch in HTML_ENTITIES.items():
        fragment = fragment.replace(ent, ch)
    return fragment


def starts_from_code(code: str) -> str:
    """Event codes look like ev-sr623-20261219093000 (date + start time)."""
    m = re.search(r"-(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})$", code)
    if not m:
        return ""
    y, mo, d, h, mi, _s = (int(g) for g in m.groups())
    try:
        return datetime(y, mo, d, h, mi).strftime("%a %d %b %Y, %H:%M")
    except ValueError:
        return ""


NOISE_PATTERNS = (
    re.compile(r"^\d{1,2}$"),                                # day number
    re.compile(r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun)$"),          # weekday
    re.compile(r"^\d{1,2}:\d{2}(am|pm)\s*(\w+)?$"),          # time cell
    re.compile(r"^\d+\s*(day|days|hr|hrs|hour|hours|min)$"), # duration cell
    re.compile(r"^times shown", re.I),
)


def parse_events(html: str) -> dict:
    """Return {event_code: {title, starts, bookable}} from the agenda table."""
    events = {}
    blocks = re.split(r'<tr[^>]*data-hook="agenda_list_item"', html)
    for block in blocks[1:]:
        block = block.split("</tr>", 1)[0]
        # Drop the remainder of the opening <tr ...> tag: it spans multiple
        # lines and its attributes would otherwise leak into the title text.
        # (Extract data-event first - it lives in those attributes.)
        m = re.search(r'data-event="([^"]+)"', block)
        if not m:
            continue
        block = block.split(">", 1)[1] if ">" in block else block
        code = m.group(1)

        lines = [ln.strip() for ln in strip_tags(block).splitlines() if ln.strip()]
        title = ""
        for ln in lines:
            if any(p.match(ln) for p in NOISE_PATTERNS):
                continue
            if len(ln) > len(title):
                title = ln

        events[code] = {
            "title": title or code,
            "starts": starts_from_code(code),
            # BookWhen renders a "sold_out" icon (title "Fully booked") on
            # rows that cannot be booked. Its absence means spots are open.
            "bookable": "sold_out" not in block,
        }
    return events


def notify(account: str, title: str, message: str, click_url: str) -> str:
    title = f"[{account}] {title}"
    if not NTFY_TOPIC:
        return f"[dry-run, no NTFY_TOPIC] {title}: {message}"
    data = message.encode("utf-8")
    req = urllib.request.Request(f"{NTFY_SERVER}/{NTFY_TOPIC}", data=data, method="POST")
    # ntfy header values must be latin-1-safe; fall back for exotic titles.
    req.add_header("Title", title.encode("ascii", "replace").decode("ascii"))
    req.add_header("Tags", "dog")
    req.add_header("Priority", "high")
    req.add_header("Click", click_url)
    if NTFY_TOKEN:
        req.add_header("Authorization", f"Bearer {NTFY_TOKEN}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()
    return f"sent ntfy: {title}: {message}"


def load_state(path: str) -> dict:
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("events"), dict):
                return data
        except (OSError, ValueError):
            pass
    return {"events": {}}


def check_account(target: str) -> int:
    """Check one account/page. Returns a process exit code."""
    page_url = os.environ.get("PAGE_URL") or url_for_account(target)
    account = target if not target.startswith("http") else (
        page_url.split("bookwhen.com/", 1)[-1].strip("/") or target
    )
    state_file = os.path.join(STATE_DIR, f"{re.sub(r'[^A-Za-z0-9._-]', '_', account)}.json")

    try:
        html = fetch(page_url)
    except urllib.error.URLError as exc:
        print(f"ERROR: could not fetch {page_url}: {exc}", file=sys.stderr)
        return 1

    events = parse_events(html)
    if not events:
        print(f"ERROR: parsed no events for {page_url} - layout may have changed",
              file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state = load_state(state_file)
    old = state["events"]
    first_run = not old

    notifications = []

    for code, ev in sorted(events.items()):
        prev = old.get(code)
        if prev is None:
            old[code] = {**ev, "first_seen": now}
            if first_run:
                continue  # seed quietly on the very first run
            if ev["bookable"]:
                notifications.append((
                    "New event + booking OPEN",
                    f'{ev["title"]}\n{ev["starts"]}\n{page_url}',
                ))
            else:
                notifications.append((
                    "New event posted",
                    f'{ev["title"]}\n{ev["starts"]}\n{page_url}',
                ))
        else:
            bookable_now = ev["bookable"] and not prev.get("bookable")
            old[code] = {**ev, "first_seen": prev.get("first_seen", now)}
            if bookable_now:
                notifications.append((
                    "Booking OPEN",
                    f'{ev["title"]}\n{ev["starts"]}\n{page_url}',
                ))

    state["updated"] = now
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")

    print(f"[{account}] checked {len(events)} events at {now}, "
          f"{sum(1 for e in events.values() if e['bookable'])} bookable, "
          f"{len(notifications)} notification(s)")

    for title, message in notifications:
        print(notify(account, title, message, page_url))

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Watch BookWhen accounts for new events and booking openings."
    )
    parser.add_argument(
        "accounts",
        nargs="+",
        help="BookWhen account name(s) or full URL(s)",
    )
    args = parser.parse_args()

    codes = [check_account(t) for t in args.accounts]
    return 0 if all(c == 0 for c in codes) else 1


if __name__ == "__main__":
    sys.exit(main())
