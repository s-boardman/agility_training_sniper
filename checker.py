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
    uv run checker.py agilitybase --exclude "Self Hire"   # keyword filters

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
import urllib.parse
import urllib.request
from typing import Optional
from datetime import datetime, timezone
from urllib.parse import urljoin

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


MAX_PAGES = 50  # safety bound on show-more pagination


def fetch(url: str, ajax: bool = False) -> str:
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html"}
    if ajax:
        # BookWhen's show-more endpoint returns a JavaScript snippet.
        headers = {"User-Agent": USER_AGENT, "Accept": "*/*",
                   "X-Requested-With": "XMLHttpRequest"}
    req = urllib.request.Request(url, headers=headers)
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


def _options_from_html(html: str) -> Optional[dict]:
    m = re.search(r'data-options="([^"]*)"', html)
    if not m:
        return None
    try:
        return json.loads(_html_attr_unescape(m.group(1)))
    except ValueError:
        return None


def _html_attr_unescape(text: str) -> str:
    # The data-options attribute is HTML-escaped JSON (&quot; etc.).
    return text.replace("&quot;", '"').replace("&amp;", "&") \
               .replace("&lt;", "<").replace("&gt;", ">").replace("&#39;", "'")


def _ajax_params(options: dict) -> str:
    """Serialize options like jQuery does for the calendar_items request."""
    params = []
    for key, value in options.items():
        if value is None:
            continue
        if isinstance(value, list):
            params.extend((f"{key}[]", item) for item in value)
        else:
            params.append((key, value))
    return urllib.parse.urlencode(params)


def _extract_rows(js: str) -> Optional[str]:
    """Pull the HTML rows out of the replaceWith("...") JS string."""
    m = re.search(r'replaceWith\(("(?:[^"\\]|\\.)*")\)', js, re.S)
    if not m:
        return None
    try:
        # The payload is a JS string literal; JSON string syntax is a subset
        # (it even allows \/), so json.loads decodes it.
        return json.loads(m.group(1))
    except ValueError:
        return None


def _next_options(js: str) -> Optional[dict]:
    m = re.search(r"app\.agendaList\.options\s*=\s*(\{.*?\})\s*;", js, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except ValueError:
        return None


def fetch_all_events(page_url: str) -> dict:
    """Fetch the agenda, following BookWhen's 'Show more...' pagination.

    Busy accounts render only the first 20 rows; the rest load from
    GET <account>/calendar_items with the data-options JSON as query params.
    The response carries the next rows plus updated options, and keeps the
    show_more button in the footer only while further pages exist.
    """
    html = fetch(page_url)
    events = parse_events(html)

    options = _options_from_html(html)
    update_url = re.search(r'data-update-url="([^"]*)"', html)
    if not options or not update_url or 'data-hook="show_more"' not in html:
        return events  # single-page agenda

    endpoint = urljoin(page_url, update_url.group(1))
    for _ in range(MAX_PAGES):
        options["offset"] = options.get("row_count", len(events))
        js = fetch(f"{endpoint}?{_ajax_params(options)}", ajax=True)

        rows_html = _extract_rows(js)
        if rows_html is None:
            break
        new_events = parse_events(rows_html)
        if not new_events:
            break
        events.update(new_events)

        next_options = _next_options(js)
        if next_options:
            options = next_options
        # The footer HTML arrives inside a JS string with escaped quotes
        # (data-hook=\"show_more\"), so match the button's plain-text label
        # rather than the attribute.
        if "Show more" not in js:
            break  # footer no longer offers another page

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


def title_allowed(title: str, includes: list, excludes: list) -> bool:
    """Case-insensitive substring filter on the event title.

    include: empty = allow all, otherwise any keyword must match.
    exclude: any matching keyword suppresses. Exclusions win over inclusions.
    """
    t = title.lower()
    if any(k.lower() in t for k in excludes):
        return False
    if includes and not any(k.lower() in t for k in includes):
        return False
    return True


def check_account(target: str, includes: list, excludes: list) -> int:
    """Check one account/page. Returns a process exit code."""
    page_url = os.environ.get("PAGE_URL") or url_for_account(target)
    account = target if not target.startswith("http") else (
        page_url.split("bookwhen.com/", 1)[-1].strip("/") or target
    )
    state_file = os.path.join(STATE_DIR, f"{re.sub(r'[^A-Za-z0-9._-]', '_', account)}.json")

    try:
        events = fetch_all_events(page_url)
    except urllib.error.URLError as exc:
        print(f"ERROR: could not fetch {page_url}: {exc}", file=sys.stderr)
        return 1
    if not events:
        print(f"ERROR: parsed no events for {page_url} - layout may have changed",
              file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state = load_state(state_file)
    old = state["events"]
    first_run = not old

    notifications = []

    def consider(kind: str, ev: dict) -> None:
        # Filters apply at notification time only: state above is always
        # updated, so changing filters never causes a notification flood.
        if title_allowed(ev["title"], includes, excludes):
            notifications.append((
                kind,
                f'{ev["title"]}\n{ev["starts"]}\n{page_url}',
            ))

    for code, ev in sorted(events.items()):
        prev = old.get(code)
        if prev is None:
            old[code] = {**ev, "first_seen": now}
            if first_run:
                continue  # seed quietly on the very first run
            if ev["bookable"]:
                consider("New event + booking OPEN", ev)
            else:
                consider("New event posted", ev)
        else:
            bookable_now = ev["bookable"] and not prev.get("bookable")
            old[code] = {**ev, "first_seen": prev.get("first_seen", now)}
            if bookable_now:
                consider("Booking OPEN", ev)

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
    parser.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="KEYWORD",
        help="Only notify for events whose title contains any of these "
             "keywords (case-insensitive substring). Repeatable. "
             "Applies to every account in this invocation.",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="KEYWORD",
        help="Never notify for events whose title contains any of these "
             "keywords (case-insensitive substring). Repeatable. "
             "Exclusions win over inclusions.",
    )
    args = parser.parse_args()

    # Drop empty keywords so e.g. --exclude "" cannot suppress everything.
    includes = [k for k in args.include if k]
    excludes = [k for k in args.exclude if k]

    codes = [check_account(t, includes, excludes) for t in args.accounts]
    return 0 if all(c == 0 for c in codes) else 1


if __name__ == "__main__":
    sys.exit(main())
