"""Offline tests for watcher.py. Run: python3 -m unittest -v test_watcher.py

The fake pages copy the structure of the live VOX Egypt pages (Dec 2026):
movie pages without sessions have no <section id="showtimes"> and no
/booking/ links; pages with sessions have both.
"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import watcher as w

FILLER = "<div class='x'>" + ("lorem ipsum " * 2000) + "</div>"
PICKER = "<label><input type='checkbox'> Dune: Part Three</label>"  # on every page, like the real site


def movie_page(title, blocks=None, dates=None):
    """blocks: list of (cinema, format, [(time, id), ...])"""
    head = (f"<!DOCTYPE html><html><head><title>{title} | Now Showing | Book Tickets | "
            f"VOX Cinemas Egypt</title></head><body><a href='https://egy.voxcinemas.com/'>VOX</a>")
    sec = ""
    if blocks:
        dates = dates or ["Today", "Tomorrow"]
        lis = [f"<li> <span>{dates[0]}</span> </li>"] + [
            f'<li> <a href="/movies/x?d=2026121{i}">{d}</a> </li>' for i, d in enumerate(dates[1:])]
        sec = ('<section id="showtimes"> <hr class="dashed"> <h2 class="highlight">'
               f'{title} - Showtimes</h2> <nav class="date-filter"> <div class="scroll"> '
               f'<div class="viewport"> <ol> {" ".join(lis)} </ol> </div> </div> </nav> '
               '<div class="dates">')
        for cinema, fmt, times in blocks:
            items = "".join(
                f'<li data-id="{sid}"> <a class="action showtime" '
                f'href="https://egy.voxcinemas.com/booking/{sid}" data-id="{sid}">{t} </a> </li>'
                for t, sid in times)
            sec += (f'<h3 class="highlight">{cinema}</h3> <ol class="showtimes"> <li> '
                    f'<strong>{fmt}</strong> <ol> {items} </ol> </li> </ol>')
        sec += "</div> </section>"
    return head + PICKER + sec + FILLER + "</body></html>"


def listing_page(slugs):
    cards = "".join(
        f'<a href="/movies/{s}"><img></a><h3><a href="/movies/{s}">{s}</a></h3>'
        f'<a href="/movies/{s}#showtimes">Showtimes</a>' for s in slugs)
    return ('<html><head><title>Now Showing</title></head><body>'
            '<a href="https://egy.voxcinemas.com/movies/whatson">Now</a>'
            '<a href="https://egy.voxcinemas.com/movies/comingsoon">Soon</a>'
            + cards + FILLER + "</body></html>")


CONTROL = movie_page("Hexed", [("City Centre Almaza", "Kids", [("10:15pm", "0047-280253")]),
                               ("Mall of Egypt", "Kids", [("10:00pm", "0028-573188")])])
DUNE1_NONE = movie_page("Dune: Part One (Re-Release)")
DUNE2_NONE = movie_page("Dune: Part Two (Re-Release)")
DUNE3P_NONE = movie_page("Dune: Part Three -Preview Screening")
DUNE1_OUT = movie_page(
    "Dune: Part One (Re-Release)",
    [("City Centre Almaza", "IMAX", [("12:30pm", "0047-300001"), ("4:00pm", "0047-300002")]),
     ("Mall of Egypt", "GOLD", [("8:15pm", "0028-600001")])],
    dates=["Thu 10 Dec", "Fri 11 Dec"])


class FakeSite:
    def __init__(self):
        self.pages = {
            "/movies/whatson": listing_page(["hexed", "avengers-doomsday", "dune-part-three"]),
            "/movies/comingsoon": listing_page(["dune-part-one-re-release", "dune-part-two-re-release",
                                                "dune-part-three-preview-screening", "dune-part-three"]),
            "/movies/hexed": CONTROL,
            "/movies/avengers-doomsday": CONTROL,
            "/movies/dune-part-one-re-release": DUNE1_NONE,
            "/movies/dune-part-two-re-release": DUNE2_NONE,
            "/movies/dune-part-three-preview-screening": DUNE3P_NONE,
        }
        self.down = False
        self.redirects = {}
        self.calls = []

    def fetch(self, path, attempts=3):
        self.calls.append(path)
        if self.down:
            raise w.FetchError(f"URLError fetching {path}: timed out")
        if path not in self.pages:
            raise w.FetchError(f"HTTP 404 from {w.BASE}{path}")
        return w.BASE + self.redirects.get(path, path), self.pages[path]


class FakeNotifier:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    def send(self, alert):
        if self.fail:
            return 0, ["ntfy: HTTP 500"]
        self.sent.append(alert)
        return 1, []


class Base(unittest.TestCase):
    def setUp(self):
        self.site = FakeSite()
        self.now = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc)  # 22:00 Cairo
        self.p1 = mock.patch.object(w, "fetch", self.site.fetch)
        self.p2 = mock.patch.object(w, "utcnow", lambda: self.now)
        self.p1.start()
        self.p2.start()
        self.state = w.load_state("/nonexistent/state.json")

    def tearDown(self):
        self.p1.stop()
        self.p2.stop()

    def run_once(self, mode="normal", notifier=None, minutes=5):
        self.now += timedelta(minutes=minutes)
        n = notifier or FakeNotifier()
        alerts, report = w.run_check(self.state, mode)
        problems = w.deliver(alerts, n)
        return n.sent, report, problems


class TestParsing(Base):
    def test_page_without_sessions(self):
        a = w.analyze_movie_page(DUNE1_NONE)
        self.assertFalse(w.has_showtimes(a))
        self.assertEqual(a["session_ids"], [])

    def test_page_with_sessions(self):
        a = w.analyze_movie_page(DUNE1_OUT)
        self.assertTrue(w.has_showtimes(a))
        self.assertEqual(len(a["session_ids"]), 3)
        self.assertEqual(a["dates"], ["Thu 10 Dec", "Fri 11 Dec"])
        self.assertIn(("City Centre Almaza", "IMAX", "12:30pm"), a["sessions"])
        self.assertIn(("Mall of Egypt", "GOLD", "8:15pm"), a["sessions"])
        text = "\n".join(w.summarize(a))
        self.assertIn("City Centre Almaza (IMAX): 12:30pm, 4:00pm", text)

    def test_today_tomorrow_normalized(self):
        a = w.analyze_movie_page(CONTROL)
        self.assertEqual(a["dates"], ["Sat 05 Dec", "Sun 06 Dec"])

    def test_listing_slugs(self):
        s = w.listing_slugs(self.site.pages["/movies/comingsoon"])
        self.assertEqual(s, ["dune-part-one-re-release", "dune-part-two-re-release",
                             "dune-part-three-preview-screening", "dune-part-three"])


class TestFlow(Base):
    def test_quiet_when_nothing_released(self):
        sent, report, problems = self.run_once()
        self.assertEqual(sent, [])
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["control"], ("hexed", 2))
        self.assertEqual(problems, [])

    def test_release_alerts_urgently_three_times_then_new_dates_only(self):
        self.run_once()
        self.site.pages["/movies/dune-part-one-re-release"] = DUNE1_OUT
        titles = []
        for _ in range(5):
            sent, _, _ = self.run_once()
            titles.append([a.title for a in sent])
        self.assertEqual(titles[0], ["SHOWTIMES ARE OUT: Dune: Part One (Re-Release)"])
        self.assertEqual(titles[1], ["SHOWTIMES ARE OUT: Dune: Part One (Re-Release) (reminder 1)"])
        self.assertEqual(titles[2], ["SHOWTIMES ARE OUT: Dune: Part One (Re-Release) (reminder 2)"])
        self.assertEqual(titles[3], [])
        self.assertEqual(titles[4], [])
        # first alert content
        self.site.pages["/movies/dune-part-one-re-release"] = movie_page(
            "Dune: Part One (Re-Release)", [("City Centre Alexandria", "Standard", [("1:00pm", "0032-1")])],
            dates=["Thu 10 Dec", "Fri 11 Dec", "Sat 12 Dec"])
        sent, _, _ = self.run_once()
        self.assertEqual([a.title for a in sent], ["New dates added: Dune: Part One (Re-Release)"])
        self.assertIn("Sat 12 Dec", sent[0].message)
        self.assertNotIn("Fri 11 Dec,", sent[0].message.split("\n")[0])
        sent, _, _ = self.run_once()
        self.assertEqual(sent, [])

    def test_urgent_alert_content(self):
        self.site.pages["/movies/dune-part-one-re-release"] = DUNE1_OUT
        sent, _, _ = self.run_once()
        a = sent[0]
        self.assertEqual(a.priority, 5)
        self.assertEqual(a.click, "https://egy.voxcinemas.com/movies/dune-part-one-re-release")
        self.assertIn("Dates: Thu 10 Dec, Fri 11 Dec", a.message)
        self.assertIn("City Centre Almaza (IMAX): 12:30pm, 4:00pm", a.message)

    def test_site_down_alerts_after_three_runs_then_every_six_hours_then_recovers(self):
        self.site.down = True
        counts = []
        for _ in range(4):
            sent, report, _ = self.run_once()
            counts.append([a.title for a in sent])
        self.assertEqual(counts[:2], [[], []])
        self.assertEqual(counts[2], ["VOX watcher: having trouble checking"])
        self.assertEqual(counts[3], [])
        sent, _, _ = self.run_once(minutes=6 * 60)
        self.assertEqual([a.title for a in sent], ["VOX watcher: having trouble checking"])
        self.site.down = False
        sent, _, _ = self.run_once()
        self.assertEqual([a.title for a in sent], ["VOX watcher: back to normal"])
        sent, _, _ = self.run_once()
        self.assertEqual(sent, [])

    def test_one_blip_is_not_an_alert(self):
        self.site.down = True
        self.run_once()
        self.site.down = False
        sent, _, _ = self.run_once()
        self.assertEqual(sent, [])
        self.assertEqual(self.state["failures"]["consecutive"], 0)

    def test_layout_change_is_caught_by_self_test(self):
        # VOX changes markup: booking links vanish everywhere -> must NOT look like "no showtimes"
        broken = movie_page("Hexed").replace("Hexed", "Hexed")
        self.site.pages["/movies/hexed"] = broken
        self.site.pages["/movies/avengers-doomsday"] = broken
        for _ in range(3):
            sent, report, _ = self.run_once()
        self.assertIn("Self-test failed", report["errors"][0])
        self.assertEqual([a.title for a in sent], ["VOX watcher: having trouble checking"])

    def test_block_page_is_an_error_not_no_showtimes(self):
        self.site.pages["/movies/dune-part-two-re-release"] = "<html><title>Just a moment...</title></html>"
        sent, report, _ = self.run_once()
        self.assertEqual(report["targets"]["dune-part-two-re-release"][0], "error")
        self.assertTrue(any("unexpected page" in e for e in report["errors"]))

    def test_redirect_is_an_error(self):
        self.site.redirects["/movies/dune-part-two-re-release"] = "/movies/whatson"
        _, report, _ = self.run_once()
        self.assertTrue(any("redirected" in e for e in report["errors"]))

    def test_errors_on_one_movie_do_not_block_alert_for_another(self):
        self.site.pages["/movies/dune-part-two-re-release"] = "<html>blocked</html>"
        self.site.pages["/movies/dune-part-one-re-release"] = DUNE1_OUT
        sent, _, _ = self.run_once()
        self.assertIn("SHOWTIMES ARE OUT: Dune: Part One (Re-Release)", [a.title for a in sent])

    def test_new_dune_listing_is_announced_once_and_watched(self):
        slug = "dune-part-one-imax-re-release"
        self.site.pages["/movies/comingsoon"] = listing_page(
            ["dune-part-one-re-release", slug, "dune-part-three"])
        self.site.pages["/movies/" + slug] = movie_page("Dune: Part One (IMAX Re-Release)")
        sent, _, _ = self.run_once()
        self.assertEqual([a.title for a in sent], [f"New Dune listing on VOX: {slug}"])
        sent, _, _ = self.run_once()
        self.assertEqual(sent, [])
        self.site.pages["/movies/" + slug] = movie_page(
            "Dune: Part One (IMAX Re-Release)", [("City Centre Almaza", "IMAX", [("9:00pm", "0047-9")])])
        sent, _, _ = self.run_once()
        self.assertEqual([a.title for a in sent], ["SHOWTIMES ARE OUT: Dune: Part One (IMAX Re-Release)"])

    def test_regular_dune_three_is_ignored(self):
        sent, report, _ = self.run_once()
        self.assertNotIn("dune-part-three", self.state["targets"])

    def test_failed_delivery_is_retried_next_run(self):
        self.site.pages["/movies/dune-part-one-re-release"] = DUNE1_OUT
        sent, _, problems = self.run_once(notifier=FakeNotifier(fail=True))
        self.assertTrue(problems)
        self.assertEqual(self.state["targets"]["dune-part-one-re-release"]["urgent_sent"], 0)
        sent, _, _ = self.run_once()
        self.assertEqual([a.title for a in sent], ["SHOWTIMES ARE OUT: Dune: Part One (Re-Release)"])

    def test_test_and_heartbeat_messages(self):
        sent, _, _ = self.run_once(mode="test")
        self.assertEqual(sent[-1].title, "VOX watcher test: it works")
        self.assertIn("Self-test OK: 'hexed' shows 2 sessions", sent[-1].message)
        self.assertIn("Dune: Part Three (Preview Screening): no showtimes yet", sent[-1].message)
        self.site.down = True
        sent, _, _ = self.run_once(mode="heartbeat")
        self.assertEqual(sent[-1].title, "VOX watcher: still watching, with problems")


class TestMain(unittest.TestCase):
    """End-to-end through main(): state file written, exit codes."""

    def setUp(self):
        self.site = FakeSite()
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "state.json")
        self.posts = []
        self.patches = [
            mock.patch.object(w, "fetch", self.site.fetch),
            mock.patch.object(w, "_post_json", lambda url, payload, headers=None, attempts=3:
                              self.posts.append((url, payload))),
            mock.patch.dict(os.environ, {"NTFY_TOPIC": "test-topic", "TEST_NOTIFY": "", "HEARTBEAT": ""}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_no_channel_configured_fails(self):
        with mock.patch.dict(os.environ, {"NTFY_TOPIC": ""}):
            self.assertEqual(w.main(["--state", self.path]), 1)

    def test_ntfy_payload_and_state_file(self):
        self.site.pages["/movies/dune-part-one-re-release"] = DUNE1_OUT
        self.assertEqual(w.main(["--state", self.path]), 0)
        url, payload = self.posts[0]
        self.assertEqual(url, "https://ntfy.sh/")
        self.assertEqual(payload["topic"], "test-topic")
        self.assertEqual(payload["priority"], 5)
        self.assertEqual(payload["click"], "https://egy.voxcinemas.com/movies/dune-part-one-re-release")
        with open(self.path) as f:
            st = json.load(f)
        self.assertEqual(st["targets"]["dune-part-one-re-release"]["urgent_sent"], 1)
        # unchanged state is not rewritten (keeps repo commits rare)
        mtime = os.path.getmtime(self.path)
        self.site.pages["/movies/dune-part-one-re-release"] = DUNE1_NONE
        self.assertEqual(w.main(["--state", self.path]), 0)
        self.assertEqual(os.path.getmtime(self.path), mtime)

    def test_delivery_failure_exits_nonzero_but_keeps_state(self):
        def boom(*a, **k):
            raise RuntimeError("HTTP 500")
        self.site.pages["/movies/dune-part-one-re-release"] = DUNE1_OUT
        with mock.patch.object(w, "_post_json", boom):
            self.assertEqual(w.main(["--state", self.path]), 1)
        with open(self.path) as f:
            st = json.load(f)
        self.assertEqual(st["targets"]["dune-part-one-re-release"]["urgent_sent"], 0)

    def test_crash_exits_nonzero(self):
        with mock.patch.object(w, "run_check", side_effect=ValueError("bug")):
            self.assertEqual(w.main(["--state", self.path]), 1)


if __name__ == "__main__":
    unittest.main()
