#!/usr/bin/env python3
"""
VOX Cinemas Egypt showtime watcher.

Checks movie pages on egy.voxcinemas.com and sends a push notification
(ntfy and/or Telegram) as soon as showtimes appear.

It is built to fail loudly rather than silently:
  * Every run first checks a movie that is showing right now (the "self-test").
    If the checker can't see sessions there, VOX changed its page layout or is
    blocking the checker, and you get told, instead of the watcher quietly
    reporting "no showtimes" forever.
  * If VOX can't be reached for several runs in a row, you get an alert.
  * Any new "Dune" listing that appears on VOX (a different URL than the ones
    below) triggers an alert and is watched automatically.

Python 3.9+. Works with the standard library alone, but install curl_cffi
(pip install curl_cffi) so requests look like Chrome; VOX's bot protection
stalls plain Python requests from some servers. The GitHub workflow installs it.

Usage:
  python3 watcher.py              # normal check (what the scheduler runs)
  python3 watcher.py --test       # send a test notification with full status
  python3 watcher.py --heartbeat  # send the daily "still watching" message
  python3 watcher.py --dry-run    # print what would be sent, change nothing

Environment variables (set at least one channel):
  NTFY_TOPIC            ntfy topic name (install the ntfy app, subscribe to it)
  NTFY_SERVER           optional, default https://ntfy.sh
  NTFY_TOKEN            optional access token if your ntfy topic is protected
  TELEGRAM_BOT_TOKEN    optional, Telegram bot token from @BotFather
  TELEGRAM_CHAT_ID      optional, your chat id with that bot
  TEST_NOTIFY=1         same as --test
  HEARTBEAT=1           same as --heartbeat
"""

import argparse
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

# --------------------------------------------------------------------------
# What to watch. Edit this list to watch other movies.
# --------------------------------------------------------------------------
BASE = "https://egy.voxcinemas.com"

TARGETS = [
    {"slug": "dune-part-one-re-release", "name": "Dune: Part One (Re-Release)"},
    {"slug": "dune-part-two-re-release", "name": "Dune: Part Two (Re-Release)"},
    {"slug": "dune-part-three-preview-screening", "name": "Dune: Part Three (Preview Screening)"},
]

# Any listing on Now Showing / Coming Soon whose URL contains this word and is
# not in TARGETS or IGNORE_SLUGS triggers a "new listing" alert and gets watched.
WATCH_KEYWORD = "dune"
# The regular Dune: Part Three release (already bookable, not what we're after).
IGNORE_SLUGS = {"dune-part-three"}

URGENT_REPEATS = 3        # the "showtimes are out" alert repeats on this many runs in a row
FAIL_ALERT_AFTER = 3      # consecutive failed runs before you're told something is wrong
FAIL_REALERT_HOURS = 6    # while still failing, remind every N hours
CONTROL_TRIES = 3         # how many now-showing movies the self-test may try

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

BOOKING_RE = re.compile(r"/booking/(\d+-\d+)")
LISTING_RE = re.compile(
    r'href="(?:https?://egy\.voxcinemas\.com)?/movies/([a-z0-9-]+)(?=["#?])'
)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
NOT_MOVIES = {"whatson", "comingsoon"}


class FetchError(Exception):
    pass


class CheckError(Exception):
    pass


# --------------------------------------------------------------------------
# Time helpers (patched in tests)
# --------------------------------------------------------------------------
def utcnow():
    return datetime.now(timezone.utc)


def cairo_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Africa/Cairo")
    except Exception:
        return timezone(timedelta(hours=2))


def cairo_now():
    return utcnow().astimezone(cairo_tz())


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# Fetching
#
# VOX sits behind bot protection that can silently stall clients that don't
# look like a browser (seen from GitHub's servers with Python's urllib: every
# request timed out). So each page is tried with several methods, most
# browser-like first, and the one that works is preferred for the rest of the run:
#   1. chrome-impersonation: curl_cffi, which copies Chrome's TLS + HTTP/2 fingerprint
#   2. curl-http2: the curl command with browser headers over HTTP/2
#   3. python-urllib: plain standard library, last resort
# --------------------------------------------------------------------------
FETCH_TIMEOUT = 20          # seconds per request
RUN_DEADLINE = 7 * 60       # stop fetching after this many seconds (job limit is 10 min)

BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}


class MethodUnavailable(Exception):
    pass


def _fetch_chrome_impersonation(url):
    try:
        from curl_cffi import requests as cffi_requests
    except Exception:
        raise MethodUnavailable("curl_cffi not installed")
    r = cffi_requests.get(url, impersonate="chrome", timeout=FETCH_TIMEOUT,
                          allow_redirects=True,
                          headers={"Accept-Language": "en-US,en;q=0.9"})
    return r.status_code, str(r.url), r.text


def _fetch_curl(url):
    import shutil
    import subprocess
    if not shutil.which("curl"):
        raise MethodUnavailable("curl not installed")
    marker = "\n__VOX_WATCHER__"
    cmd = ["curl", "-sS", "-L", "--compressed", "--http2",
           "--max-time", str(FETCH_TIMEOUT), "-w", marker + "%{http_code} %{url_effective}"]
    for k, v in BROWSER_HEADERS.items():
        cmd += ["-H", f"{k}: {v}"]
    cmd.append(url)
    p = subprocess.run(cmd, capture_output=True, timeout=FETCH_TIMEOUT + 10)
    out = p.stdout.decode("utf-8", "replace")
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(f"curl exit {p.returncode}: {err[-1] if err else ''}"[:160])
    body, sep, tail = out.rpartition(marker)
    if not sep:
        raise RuntimeError("curl gave no status line")
    code, _, final = tail.strip().partition(" ")
    return int(code), final or url, body


def _fetch_urllib(url):
    req = urllib.request.Request(url, headers=BROWSER_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as r:
            return r.status, r.geturl(), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, url, ""


FETCH_METHODS = [
    ("chrome-impersonation", _fetch_chrome_impersonation),
    ("curl-http2", _fetch_curl),
    ("python-urllib", _fetch_urllib),
]

_fetch = {"start": time.monotonic(), "worked": {}, "unavailable": {}, "dead_urls": 0}


def reset_fetch_state():
    _fetch.update(start=time.monotonic(), worked={}, unavailable={}, dead_urls=0)


def fetch_summary():
    """Which methods worked this run, e.g. 'chrome-impersonation (6 pages)'."""
    return ", ".join(f"{k} ({v} pages)" for k, v in _fetch["worked"].items())


def _short_error(e):
    msg = f"{type(e).__name__}: {e}".replace("\n", " ")
    if "timed out" in msg.lower() or "timeout" in type(e).__name__.lower():
        return "timed out"
    return msg[:140]


def fetch(path, attempts=2):
    """Return (final_url, html). Raises FetchError naming what each method saw."""
    url = path if path.startswith("http") else BASE + path
    # once a page has failed with every method, don't spend long on the others
    if _fetch["dead_urls"]:
        attempts = 1
    order = sorted(FETCH_METHODS, key=lambda m: -_fetch["worked"].get(m[0], 0))
    errors = {}
    for attempt in range(attempts):
        for name, fn in order:
            if name in _fetch["unavailable"]:
                errors[name] = _fetch["unavailable"][name]
                continue
            if time.monotonic() - _fetch["start"] > RUN_DEADLINE:
                errors["time"] = "ran out of time for this run"
                break
            try:
                status, final, body = fn(url)
            except MethodUnavailable as e:
                _fetch["unavailable"][name] = str(e)
                errors[name] = str(e)
                continue
            except Exception as e:
                errors[name] = _short_error(e)
                continue
            if status == 200 and body:
                _fetch["worked"][name] = _fetch["worked"].get(name, 0) + 1
                return final, body
            errors[name] = f"HTTP {status}"
        if "time" in errors:
            break
        if attempt < attempts - 1:
            time.sleep(4)
    _fetch["dead_urls"] += 1
    detail = "; ".join(f"{k}: {v}" for k, v in errors.items())
    raise FetchError(f"couldn't load {url.replace(BASE, '')} ({detail})")


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------
class ShowtimeParser(HTMLParser):
    """Reads <section id="showtimes"> on a VOX movie page.

    Layout (checked on the live site, Dec 2026):
      <section id="showtimes">
        <nav class="date-filter"> <ol> <li><span>Thu 17 Dec</span></li>
                                       <li><a href="...">Fri 18 Dec</a></li> ...
        <div class="dates">
          <h3 class="highlight">City Centre Almaza</h3>
          <ol class="showtimes"> <li> <strong>IMAX</strong>
             <ol> <li data-id="0047-276742">
                    <a class="action showtime" href=".../booking/0047-276742">12:30pm</a>
    The first date in the strip is the one whose sessions are listed.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found_section = False
        self.dates = []
        self.sessions = []  # (cinema, format, time)
        self._sec_depth = 0
        self._in_nav = False
        self._capture = None
        self._buf = []
        self._cinema = None
        self._format = None

    @staticmethod
    def _text(parts):
        return " ".join("".join(parts).split())

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "section":
            if self._sec_depth:
                self._sec_depth += 1
            elif a.get("id") == "showtimes":
                self._sec_depth = 1
                self.found_section = True
            return
        if not self._sec_depth:
            return
        if tag == "nav" and "date-filter" in cls:
            self._in_nav = True
        elif self._in_nav and tag == "li":
            self._capture, self._buf = "date", []
        elif not self._in_nav and tag == "h3":
            self._capture, self._buf = "cinema", []
        elif not self._in_nav and tag == "strong":
            self._capture, self._buf = "format", []
        elif not self._in_nav and tag == "a" and (
            "showtime" in cls or "/booking/" in (a.get("href") or "")
        ):
            self._capture, self._buf = "time", []

    def handle_endtag(self, tag):
        if tag == "section" and self._sec_depth:
            self._sec_depth -= 1
            return
        if not self._sec_depth:
            return
        if tag == "nav" and self._in_nav:
            self._in_nav = False
        elif tag == "li" and self._capture == "date":
            t = self._text(self._buf)
            if t:
                self.dates.append(t)
            self._capture = None
        elif tag == "h3" and self._capture == "cinema":
            self._cinema, self._format = self._text(self._buf), None
            self._capture = None
        elif tag == "strong" and self._capture == "format":
            self._format = self._text(self._buf)
            self._capture = None
        elif tag == "a" and self._capture == "time":
            t = self._text(self._buf)
            if t:
                self.sessions.append((self._cinema or "?", self._format or "", t))
            self._capture = None

    def handle_data(self, data):
        if self._capture:
            self._buf.append(data)


def normalize_date(label, today):
    """'Today'/'Tomorrow' -> 'Sat 05 Dec' so they can be compared across days."""
    low = label.strip().lower()
    if low == "today":
        return today.strftime("%a %d %b")
    if low == "tomorrow":
        return (today + timedelta(days=1)).strftime("%a %d %b")
    return label.strip()


def analyze_movie_page(body):
    p = ShowtimeParser()
    p.feed(body)
    p.close()
    today = cairo_now()
    return {
        "session_ids": sorted(set(BOOKING_RE.findall(body))),
        "has_section": p.found_section,
        "dates": [normalize_date(d, today) for d in p.dates],
        "sessions": p.sessions,
    }


def has_showtimes(analysis):
    return bool(analysis["session_ids"]) or analysis["has_section"]


def page_title(body):
    m = TITLE_RE.search(body)
    if not m:
        return ""
    import html as _html
    return " ".join(_html.unescape(m.group(1)).split())


def listing_slugs(body):
    return [s for s in dict.fromkeys(LISTING_RE.findall(body)) if s not in NOT_MOVIES]


def check_real_movie_page(slug, final_url, body):
    """Make sure we got the real movie page, not a block/challenge/redirect page,
    so a broken fetch can never look like 'no showtimes yet'."""
    path = final_url.split("?")[0].split("#")[0].rstrip("/")
    if not path.endswith("/movies/" + slug):
        raise CheckError(f"{slug}: VOX redirected to {final_url} (page moved or removed?)")
    if len(body) < 15000 or "voxcinemas" not in body.lower():
        raise CheckError(
            f"{slug}: got an unexpected page ({len(body)} bytes), possibly a block or error page"
        )
    title = page_title(body)
    if WATCH_KEYWORD not in title.lower():
        raise CheckError(f"{slug}: unexpected page title '{title[:80]}'")
    return title


def summarize(analysis, max_lines=12):
    """Human-readable lines: first date's sessions grouped by cinema and format."""
    lines = []
    if analysis["dates"]:
        lines.append("Dates: " + ", ".join(analysis["dates"]))
    groups = {}
    for cinema, fmt, t in analysis["sessions"]:
        groups.setdefault((cinema, fmt), []).append(t)
    if groups:
        head = analysis["dates"][0] if analysis["dates"] else "Listed"
        lines.append(f"{head}:")
        for (cinema, fmt), times in list(groups.items())[:max_lines]:
            label = f"{cinema} ({fmt})" if fmt else cinema
            lines.append(f"- {label}: {', '.join(times)}")
        if len(groups) > max_lines:
            lines.append(f"- ...and {len(groups) - max_lines} more")
    elif analysis["session_ids"]:
        lines.append(f"{len(analysis['session_ids'])} sessions listed")
    else:
        lines.append("Showtimes section is up (no bookable sessions shown yet)")
    return lines


# --------------------------------------------------------------------------
# Notifications
# --------------------------------------------------------------------------
class Alert:
    def __init__(self, title, message, priority=3, tags=None, click=None, on_sent=None):
        self.title = title
        self.message = message
        self.priority = priority
        self.tags = tags or []
        self.click = click
        self.on_sent = on_sent

    def __repr__(self):
        return f"Alert(p{self.priority} {self.title!r})"


def _post_json(url, payload, headers=None, attempts=3):
    data = json.dumps(payload).encode("utf-8")
    last = "unknown error"
    for i in range(attempts):
        try:
            req = urllib.request.Request(
                url, data=data, method="POST",
                headers={"Content-Type": "application/json", **(headers or {})},
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                if 200 <= r.status < 300:
                    return
                last = f"HTTP {r.status}"
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:200]
            last = f"HTTP {e.code}: {body}"
            if 400 <= e.code < 500 and e.code != 429:
                break
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
        if i < attempts - 1:
            time.sleep(2 * (i + 1))
    raise RuntimeError(last)


class Notifier:
    def __init__(self, env=None, dry_run=False):
        env = os.environ if env is None else env
        self.dry_run = dry_run
        self.ntfy_topic = env.get("NTFY_TOPIC", "").strip()
        self.ntfy_server = (env.get("NTFY_SERVER", "") or "https://ntfy.sh").strip().rstrip("/")
        self.ntfy_token = env.get("NTFY_TOKEN", "").strip()
        self.tg_token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.tg_chat = env.get("TELEGRAM_CHAT_ID", "").strip()

    def channels(self):
        out = []
        if self.ntfy_topic:
            out.append("ntfy")
        if self.tg_token and self.tg_chat:
            out.append("telegram")
        return out

    def send(self, alert):
        """Returns (number_of_channels_delivered, [error strings])."""
        if self.dry_run:
            print(f"\n[dry-run] would send (priority {alert.priority}): {alert.title}\n{alert.message}\n")
            return 1, []
        ok, errors = 0, []
        message = alert.message[:3000]
        if self.ntfy_topic:
            try:
                payload = {"topic": self.ntfy_topic, "title": alert.title,
                           "message": message, "priority": alert.priority}
                if alert.tags:
                    payload["tags"] = alert.tags
                if alert.click:
                    payload["click"] = alert.click
                headers = {"Authorization": f"Bearer {self.ntfy_token}"} if self.ntfy_token else {}
                _post_json(self.ntfy_server + "/", payload, headers)
                ok += 1
            except Exception as e:
                errors.append(f"ntfy: {e}")
        if self.tg_token and self.tg_chat:
            try:
                text = f"{alert.title}\n\n{message}"
                if alert.click:
                    text += f"\n\n{alert.click}"
                _post_json(
                    f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                    {"chat_id": self.tg_chat, "text": text[:4000],
                     "disable_web_page_preview": True},
                )
                ok += 1
            except Exception as e:
                errors.append(f"telegram: {e}")
        return ok, errors


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------
def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}
    state.setdefault("version", 1)
    state.setdefault("targets", {})
    state.setdefault("failures", {"consecutive": 0, "alerted_at": None, "last_error": None})
    configured = {t["slug"] for t in TARGETS}
    for slug in [s for s, e in state["targets"].items()
                 if not e.get("extra") and s not in configured]:
        del state["targets"][slug]  # removed from TARGETS: stop watching it
    for t in TARGETS:
        entry = state["targets"].setdefault(t["slug"], {})
        entry["name"] = t["name"]
        entry.setdefault("extra", False)
    for entry in state["targets"].values():
        entry.setdefault("urgent_sent", 0)
        entry.setdefault("dates", [])
        entry.setdefault("first_seen", None)
        entry.setdefault("discovery_alerted", True)
    return state


def dump_state(state):
    return json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def save_state(path, state, original_text):
    text = dump_state(state)
    if text != original_text:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return True
    return False


# --------------------------------------------------------------------------
# One check
# --------------------------------------------------------------------------
def movie_url(slug):
    return f"{BASE}/movies/{slug}"


def run_check(state, mode="normal"):
    """Do one full check. Returns (alerts, report). Mutates state for facts;
    'alert was delivered' bookkeeping happens in each alert's on_sent."""
    now = utcnow()
    alerts, errors, report = [], [], {"targets": {}, "control": None}

    # 1. The movies we care about (first, so they're checked even if time runs short)
    for slug, entry in state["targets"].items():
        try:
            final_url, body = fetch(f"/movies/{slug}")
            title = check_real_movie_page(slug, final_url, body)
            a = analyze_movie_page(body)
        except (FetchError, CheckError) as e:
            errors.append(str(e))
            report["targets"][slug] = ("error", str(e))
            continue
        if entry["extra"] and entry["name"] == slug:
            entry["name"] = title.split("|")[0].strip() or slug
        name = entry["name"]
        url = movie_url(slug)

        if not has_showtimes(a):
            report["targets"][slug] = ("none", None)
            continue

        report["targets"][slug] = ("out", a)
        if not entry["first_seen"]:
            entry["first_seen"] = iso(now)
        lines = summarize(a)

        if entry["urgent_sent"] < URGENT_REPEATS:
            n = entry["urgent_sent"] + 1
            suffix = "" if n == 1 else f" (reminder {n - 1})"

            def mark_urgent(e=entry, d=a["dates"]):
                e["urgent_sent"] += 1
                e["dates"] = sorted(set(e["dates"]) | set(d))
            alerts.append(Alert(
                title=f"SHOWTIMES ARE OUT: {name}{suffix}",
                message="Booking is open on VOX Cinemas Egypt.\n" + "\n".join(lines) + "\n\nTap to book.",
                priority=5, tags=["rotating_light", "movie_camera"], click=url,
                on_sent=mark_urgent))
        else:
            new_dates = [d for d in a["dates"] if d not in entry["dates"]]
            if new_dates:
                def mark_dates(e=entry, d=a["dates"]):
                    e["dates"] = sorted(set(e["dates"]) | set(d))
                alerts.append(Alert(
                    title=f"New dates added: {name}",
                    message="New dates: " + ", ".join(new_dates) + "\n" + "\n".join(lines),
                    priority=4, tags=["date"], click=url, on_sent=mark_dates))

    # 2. Listing pages (also the source for the self-test and new-listing scan)
    listings = {}
    for page in ("whatson", "comingsoon"):
        try:
            _, body = fetch(f"/movies/{page}")
            slugs = listing_slugs(body)
            if not slugs:
                raise CheckError(f"/movies/{page} has no movie links; page layout may have changed")
            listings[page] = slugs
        except (FetchError, CheckError) as e:
            errors.append(str(e))

    # 3. Self-test: a movie showing right now must have bookable sessions
    target_slugs = set(state["targets"])
    if "whatson" in listings:
        candidates = [s for s in listings["whatson"]
                      if s not in target_slugs and WATCH_KEYWORD not in s]
        tried = []
        for slug in candidates[:CONTROL_TRIES]:
            try:
                _, body = fetch(f"/movies/{slug}")
                n = len(analyze_movie_page(body)["session_ids"])
            except FetchError as e:
                tried.append(str(e))
                continue
            if n:
                report["control"] = (slug, n)
                break
            tried.append(f"{slug}: 0 sessions")
        if not report["control"]:
            errors.append(
                "Self-test failed: couldn't see showtimes on movies that are showing now ("
                + "; ".join(tried or ["no candidates"])
                + "). VOX may have changed its page layout or be blocking the checker."
            )

    # 4. New listings matching the keyword (watched from the next run)
    seen = []
    for slugs in listings.values():
        seen.extend(slugs)
    for slug in dict.fromkeys(seen):
        if WATCH_KEYWORD in slug and slug not in target_slugs and slug not in IGNORE_SLUGS:
            state["targets"][slug] = {"name": slug, "extra": True, "urgent_sent": 0,
                                      "dates": [], "first_seen": None,
                                      "discovery_alerted": False}
            target_slugs.add(slug)
    for slug, entry in state["targets"].items():
        if not entry["discovery_alerted"]:
            def mark(e=entry):
                e["discovery_alerted"] = True
            alerts.append(Alert(
                title=f"New Dune listing on VOX: {entry['name']}",
                message=("A new page appeared on VOX Cinemas Egypt that wasn't on the watch list. "
                         "It is being watched for showtimes too.\n" + movie_url(slug)),
                priority=4, tags=["eyes"], click=movie_url(slug), on_sent=mark))

    # 5. Health: fail loudly
    f = state["failures"]
    if errors:
        f["consecutive"] += 1
        f["last_error"] = errors[0][:500]
        due = f["alerted_at"] is None or (
            now - parse_iso(f["alerted_at"]) >= timedelta(hours=FAIL_REALERT_HOURS))
        if f["consecutive"] >= FAIL_ALERT_AFTER and due:
            def mark_fail(fs=f, t=iso(now)):
                fs["alerted_at"] = t
            alerts.append(Alert(
                title="VOX watcher: having trouble checking",
                message=(f"The last {f['consecutive']} checks had problems, so a showtime release "
                         "could be missed. Check the VOX pages yourself until this clears.\n\n"
                         + "\n".join("- " + e[:300] for e in errors[:5])),
                priority=4, tags=["warning"], click=movie_url(TARGETS[0]["slug"]),
                on_sent=mark_fail))
    else:
        if f["alerted_at"]:
            def mark_ok(fs=f):
                fs["alerted_at"] = None
            alerts.append(Alert(
                title="VOX watcher: back to normal",
                message="Checks are working again. You'll be notified when showtimes appear.",
                priority=3, tags=["white_check_mark"], on_sent=mark_ok))
        f["consecutive"] = 0
        f["last_error"] = None

    report["errors"] = errors

    # 6. Test / heartbeat status message
    if mode in ("test", "heartbeat"):
        alerts.append(status_alert(state, report, mode))
    return alerts, report


def status_alert(state, report, mode):
    lines = []
    for slug, entry in state["targets"].items():
        status, detail = report["targets"].get(slug, ("pending", None))
        if status == "out":
            first = detail["dates"][0] if detail["dates"] else ""
            lines.append(f"- {entry['name']}: SHOWTIMES OUT {first}".rstrip())
        elif status == "none":
            lines.append(f"- {entry['name']}: no showtimes yet")
        elif status == "pending":
            lines.append(f"- {entry['name']}: new, checked from the next run")
        else:
            lines.append(f"- {entry['name']}: couldn't check")
    lines.append(f"\nLoaded VOX with: {fetch_summary() or 'nothing worked'}")
    if report["control"]:
        slug, n = report["control"]
        lines.append(f"\nSelf-test OK: '{slug}' shows {n} sessions, so the checker can see showtimes.")
    else:
        lines.append("\nSelf-test FAILED: the checker couldn't see showtimes on a movie that's showing now.")
    if report["errors"]:
        lines.append("\nProblems:\n" + "\n".join("- " + e[:300] for e in report["errors"][:5]))
    stamp = cairo_now().strftime("%a %d %b %H:%M")
    ok = not report["errors"]
    if mode == "test":
        title = "VOX watcher test: it works" if ok else "VOX watcher test: PROBLEM"
        tags = ["white_check_mark"] if ok else ["warning"]
        prio = 3 if ok else 4
    else:
        title = "VOX watcher: still watching" if ok else "VOX watcher: still watching, with problems"
        tags = ["eyes"] if ok else ["warning"]
        prio = 2 if ok else 4
    return Alert(title=title, message=f"Status at {stamp} (Cairo):\n" + "\n".join(lines),
                 priority=prio, tags=tags)


def deliver(alerts, notifier):
    """Send alerts; run on_sent only if at least one channel delivered.
    Returns list of delivery error strings."""
    problems = []
    for alert in alerts:
        ok, errs = notifier.send(alert)
        if ok and alert.on_sent:
            alert.on_sent()
        for e in errs:
            problems.append(f"{alert.title}: {e}")
        print(f"  sent {alert!r} via {ok} channel(s)" + (f"; errors: {errs}" if errs else ""))
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description="VOX Cinemas Egypt showtime watcher")
    ap.add_argument("--test", action="store_true", help="send a test notification with full status")
    ap.add_argument("--heartbeat", action="store_true", help="send the daily status message")
    ap.add_argument("--dry-run", action="store_true", help="print alerts instead of sending; don't save state")
    ap.add_argument("--state", default=STATE_FILE, help="path to state.json")
    args = ap.parse_args(argv)

    mode = "normal"
    if args.heartbeat or os.environ.get("HEARTBEAT") == "1":
        mode = "heartbeat"
    if args.test or os.environ.get("TEST_NOTIFY") == "1":
        mode = "test"

    notifier = Notifier(dry_run=args.dry_run)
    if not args.dry_run and not notifier.channels():
        print("ERROR: no notification channel configured. Set NTFY_TOPIC "
              "(and/or TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID).", file=sys.stderr)
        return 1

    try:
        with open(args.state, encoding="utf-8") as f:
            original = f.read()
    except FileNotFoundError:
        original = ""
    state = load_state(args.state)

    print(f"VOX watcher run at {cairo_now():%Y-%m-%d %H:%M} Cairo, mode={mode}, "
          f"channels={notifier.channels() or ['dry-run']}")
    exit_code = 0
    try:
        alerts, report = run_check(state, mode)
        for slug, (status, detail) in report["targets"].items():
            extra = ""
            if status == "out":
                extra = f" ({len(detail['session_ids'])} sessions, dates: {', '.join(detail['dates'])})"
            elif status == "error":
                extra = f" ({detail})"
            print(f"  {slug}: {status}{extra}")
        print(f"  self-test: {report['control'] or 'FAILED'}")
        print(f"  fetch methods that worked: {fetch_summary() or 'none'}")
        for e in report["errors"]:
            print(f"  problem: {e}")
        problems = deliver(alerts, notifier)
        if problems:
            print("ERROR: some notifications could not be delivered:", file=sys.stderr)
            for p in problems:
                print("  " + p, file=sys.stderr)
            exit_code = 1
    except Exception:
        traceback.print_exc()
        exit_code = 1
    finally:
        if not args.dry_run:
            changed = save_state(args.state, state, original)
            print(f"  state {'updated' if changed else 'unchanged'}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
