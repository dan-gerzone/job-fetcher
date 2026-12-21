"""Simulated days of Workday runs: python3 -m unittest discover tests   (no network, no waiting)

The pretend Workday refuses requests at the rates of the live run on 2026-12-21, using the real employer
list. Each data center gets its own clock, because the lanes run side by side."""
import email.message
import io
import json
import os
import random
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fetch  # noqa: E402
import workday_turns as wt  # noqa: E402

START = 1_800_000_000
# (hour, minutes for Workday): the three scheduled full runs, the daily started one, four extra runs
RUNS = ((0, 25), (3, 25), (5, 25), (7.5, 25), (10, 45), (13, 45), (16, 45), (19, 45))
REFUSED = {"wd1": 0.94, "wd5": 0.935, "wd3": 0.88, "wd115": 0.7, "wd501": 0.6, "wd503": 0.6, "wd504": 0.55}


class Clock:
    def __init__(self, t):
        self.t = t

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


def http_error(code, headers=None):
    h = email.message.Message()
    for k, v in (headers or {}).items():
        h[k] = v
    return urllib.error.HTTPError("u", code, "x", h, io.BytesIO())


class Workday:
    """Every employer has `size` postings, three of them senior and relevant
    (and number 50, which the searches miss)."""

    def __init__(self, seed=1, refused=REFUSED, sizes=(5, 30, 90, 700, 5000)):
        self.rnd, self.refused = random.Random(seed), refused
        self.size = {w["host"]: sizes[i % len(sizes)] for i, w in enumerate(fetch.CFG["workday"])}
        self.closed, self.log, self.down = set(), [], set()

    def posting(self, host, i):
        title = ["Director, Analytics", "Vice President, Data Insights", "Director, Quality Reporting"][i] if i < 3 else "Director, Data" if i == 50 else f"Clerk {i}"
        return {"title": title, "externalPath": f"/job/Remote/x_R{i}", "locationsText": "Remote", "bulletFields": [f"R{i}"]}

    def send(self, clock, url, data):
        host = url.split("/")[2]
        clock.sleep(0.4)
        no = self.rnd.random() < self.refused.get(host.split(".")[1], 0)
        self.log.append((host, clock.t, no))
        if no:
            raise http_error(429)
        if host in self.down:
            raise http_error(404)
        if data is None:
            i = int(url.rsplit("_R", 1)[1])
            if (host, i) in self.closed:
                raise http_error(404)
            p = self.posting(host, i)
            return {"jobPostingInfo": {"title": p["title"], "jobReqId": f"R{i}", "location": "Remote - US",
                                       "jobDescription": "Pay $150,000 - $200,000", "startDate": "2026-12-01"}}
        n, q = self.size[host], data["searchText"]
        hits = [self.posting(host, i) for i in range(min(n, 50) if q else n) if (host, i) not in self.closed]
        if q == "vice president":
            hits = hits[1:2] + hits[3:]
        elif q == "director":
            hits = hits[:1] + hits[2:]
        return {"total": len(hits), "jobPostings": hits[data["offset"]:data["offset"] + 20]}


class Days(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (mock.patch.object(fetch, "OUT", self.tmp.name),):
            p.start()
            self.addCleanup(p.stop)

    def run_once(self, wd, at, minutes=25):
        """One fetch: every lane starts at `at` with its own clock."""
        for d in (fetch.ERRORS, fetch.COUNTS, fetch.ALL_IDS, fetch.WD_STATUS):
            d.clear()
        main = Clock(at)
        real = wt.Lane

        def lane(send, clock, deadline, *a):
            own = Clock(at)
            return real(lambda u, d: wd.send(own, u, d), own, deadline, *a)
        with mock.patch.object(wt, "Lane", lane):
            out = fetch.workday_all(clock=main, send=lambda u, d: None, minutes=minutes)
        return out

    def day(self, wd, start=START):
        for h, minutes in RUNS:
            out = self.run_once(wd, start + h * 3600, minutes)
        return out

    def test_every_employer_gets_a_turn_within_a_day(self):
        for seed in range(3):
            with self.subTest(seed=seed):
                path = os.path.join(self.tmp.name, "workday.json")
                if os.path.exists(path):
                    os.remove(path)
                self.day(Workday(seed))
                self.assertEqual(fetch.COUNTS["workday"]["notRead"], [])
                self.assertEqual(fetch.ERRORS, {})

    def test_stays_covered_on_later_days_and_keeps_listings(self):
        wd = Workday(3)
        for d in range(3):
            out = self.day(wd, START + d * wt.DAY)
            self.assertEqual(fetch.COUNTS["workday"]["notRead"], [], f"day {d}")
        self.assertGreater(len(out), 3 * len(fetch.CFG["workday"]) * 0.95)
        self.assertEqual(len(out), len({c["id"] for c in out}))

    def test_heavier_refusals_still_get_round_to_everyone(self):
        wd = Workday(1, refused={**REFUSED, "wd1": 0.96, "wd5": 0.96})
        self.day(wd)
        self.day(wd, START + wt.DAY)
        self.assertEqual([p for p in fetch.COUNTS["workday"]["notRead"] if fetch.COUNTS[f"workday:{p}"]["lastRead"] is None], [])

    def test_one_request_at_a_time_and_steady_pace(self):
        wd = Workday(2)
        self.run_once(wd, START)
        times = {}
        for host, t, _ in wd.log:
            times.setdefault(host.split(".")[1], []).append(t)
        for dc in ("wd1", "wd5", "wd3"):
            gaps = [b - a for a, b in zip(times[dc][20:], times[dc][21:])]
            self.assertGreaterEqual(min(gaps), 3.0)
            self.assertLessEqual(times[dc][-1], START + 25 * 60 + 5)

    def test_unreachable_run_keeps_listings_and_reports_late_employers(self):
        wd = Workday(1)
        before = self.day(wd)
        wd.refused = {w["host"].split(".")[1]: 1 for w in fetch.CFG["workday"]}
        n = len(wd.log)
        after = self.run_once(wd, START + 60 * 3600)
        self.assertEqual({c["id"] for c in before}, {c["id"] for c in after})
        self.assertEqual(fetch.COUNTS["workday"]["readInLast24h"], 0)
        self.assertIn("last read 20", fetch.ERRORS["workday:cvs"])
        self.assertLess(len(wd.log) - n, 420 * 9)

    def test_closed_posting_is_dropped_and_verified_closed(self):
        wd = Workday(1, refused={}, sizes=(90,))
        self.run_once(wd, START)
        w = fetch.CFG["workday"][0]
        wd.closed.add((w["host"], 0))
        out = self.run_once(wd, START + 6 * 3600)
        did = f"wd-{w['prefix']}-R0"
        self.assertNotIn(did, {c["id"] for c in out})
        self.assertEqual(fetch.verify_one({"id": did}), "closed")
        self.assertEqual(fetch.verify_one({"id": f"wd-{w['prefix']}-R1"}), "open")
        self.assertEqual(fetch.verify_one({"id": f"wd-{w['prefix']}-R999", "url": "x"}), "unknown")

    def test_broken_employer_does_not_hold_up_the_others(self):
        wd = Workday(1)
        w = fetch.CFG["workday"][0]
        wd.down.add(w["host"])
        self.day(wd)
        self.assertEqual(fetch.COUNTS["workday"]["notRead"], [w["prefix"]])
        self.assertIn("404", fetch.ERRORS[f"workday:{w['prefix']}"])

    def test_earlier_listings_are_looked_up(self):
        w = fetch.CFG["workday"][0]
        url = f"https://{w['host']}/{w['site']}/job/Remote/x_R"
        hist = {f"wd-{w['prefix']}-R{i}": {"url": url + str(i)} for i in (50, 51)}
        with open(os.path.join(self.tmp.name, "history.json"), "w") as f:
            json.dump(hist, f)
        wd = Workday(1, refused={}, sizes=(5000,))
        wd.closed.add((w["host"], 51))
        out = self.run_once(wd, START)
        self.assertIn(f"wd-{w['prefix']}-R50", {c["id"] for c in out})
        self.assertEqual(fetch.WD_STATUS[f"wd-{w['prefix']}-R51"], "closed")


class LaneTest(unittest.TestCase):
    def test_retry_after_is_respected(self):
        clock, calls = Clock(0), []

        def send(url, data):
            calls.append(clock.t)
            if len(calls) == 1:
                raise http_error(429, {"Retry-After": "90"})
            return {}
        wt.Lane(send, clock, 1000).get("u")
        self.assertEqual(calls, [0, 90])

    def test_blocked_403_is_not_a_closed_posting(self):
        def send(url, data):
            raise http_error(403, {"Content-Type": "text/html"})
        e = wt.Employer({"host": "h", "tenant": "t", "site": "s"}, {"posts": {"/job/a": {"id": "1"}}}, [], None, None, None)
        with self.assertRaises(urllib.error.HTTPError):
            e.detail("/job/a", wt.Lane(send, Clock(0), 1000))
        self.assertNotIn("gone", e.posts["/job/a"])


if __name__ == "__main__":
    unittest.main()
