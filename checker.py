#!/usr/bin/env python3
"""BookWhen event watcher for https://bookwhen.com/woofitsagility

Polls the public booking page, detects:
  1. New events posted to the agenda
  2. Existing events becoming bookable (transition from "Fully booked" to open)

and pushes a notification to an ntfy.sh topic.

Stdlib only - no dependencies. State is kept in state.json so it works both
locally and in CI (GitHub Actions commits the state file back).

Environment variables:
  NTFY_TOPIC   (required to actually send; without it, notifications print to stdout)
  NTFY_SERVER  (optional, default https://ntfy.sh)
  NTFY_TOKEN   (optional, bearer token for a protected topic)
  PAGE_URL     (optional, default https://bookwhen.com/woofitsagility)
  STATE_FILE   (optional, default state.json)
"""

import json
import os
import re
import sys
import urllib.request
import urllib.error
from datetime import datetime, timezone

PAGE_URL = os.environ.get("PAGE_URL", "https://bookwhen.com/woofitsagility")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")
BOOKING_URL = os.environ.get("BOOKING_URL", PAGE_URL)

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) agility-training-sniper/1.0"

HTML_ENTITIES = {
    "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"',
    "&#39;": "'", "&rsquo;": "\u2019", "&nbsp;": " ",
}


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


def notify(title: str, message: str) -> str:
    if not NTFY_TOPIC:
        return f"[dry-run, no NTFY_TOPIC] {title}: {message}"
    data = message.encode("utf-8")
    req = urllib.request.Request(f"{NTFY_SERVER}/{NTFY_TOPIC}", data=data, method="POST")
    # ntfy header values must be latin-1-safe; fall back for exotic titles.
    req.add_header("Title", title.encode("ascii", "replace").decode("ascii"))
    req.add_header("Tags", "dog")
    req.add_header("Priority", "high")
    req.add_header("Click", BOOKING_URL)
    if NTFY_TOKEN:
        req.add_header("Authorization", f"Bearer {NTFY_TOKEN}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()
    return f"sent ntfy: {title}: {message}"


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("events"), dict):
                return data
        except (OSError, ValueError):
            pass
    return {"events": {}}


def main() -> int:
    try:
        html = fetch(PAGE_URL)
    except urllib.error.URLError as exc:
        print(f"ERROR: could not fetch {PAGE_URL}: {exc}", file=sys.stderr)
        return 1

    events = parse_events(html)
    if not events:
        print("ERROR: parsed no events - page layout may have changed", file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state = load_state()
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
                    f'{ev["title"]}\n{ev["starts"]}\n{BOOKING_URL}',
                ))
            else:
                notifications.append((
                    "New event posted",
                    f'{ev["title"]}\n{ev["starts"]}\n{BOOKING_URL}',
                ))
        else:
            bookable_now = ev["bookable"] and not prev.get("bookable")
            old[code] = {**ev, "first_seen": prev.get("first_seen", now)}
            if bookable_now:
                notifications.append((
                    "Booking OPEN",
                    f'{ev["title"]}\n{ev["starts"]}\n{BOOKING_URL}',
                ))

    state["updated"] = now
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")

    print(f"checked {len(events)} events at {now}, "
          f"{sum(1 for e in events.values() if e['bookable'])} bookable, "
          f"{len(notifications)} notification(s)")

    for title, message in notifications:
        print(notify(title, message))

    return 0


if __name__ == "__main__":
    sys.exit(main())
