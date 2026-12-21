"""Closure checks: a failed board must only affect its own company's listings."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fetch  # noqa: E402

CFG = {**fetch.CFG, "greenhouse": ["goodco", "badco"], "lever": ["goodco", "badco"], "ashby": ["goodco", "badco"],
       "icims": [{"slug": "goodco"}, {"slug": "badco"}]}
HOSTED = {"gh": "https://job-boards.greenhouse.io/{}/jobs/1", "lv": "https://jobs.lever.co/{}/1",
          "ab": "https://jobs.ashbyhq.com/{}/1"}


class VerifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name, value in (("CFG", CFG), ("ERRORS", {}), ("COUNTS", {}), ("ALL_IDS", {}), ("SOURCE_OF", {}),
                            ("OUT", self.tmp.name), ("ROOT", self.tmp.name)):
            p = mock.patch.object(fetch, name, value)
            p.start()
            self.addCleanup(p.stop)
        # in every family, goodco's board is read (listing id 9) and badco's fails
        for fam, source in (("gh", "greenhouse"), ("lv", "lever"), ("ab", "ashby"), ("ic", "icims")):
            fetch.run_source(f"{source}:goodco", lambda fam=fam: fetch.note_ids(fam, [f"{fam}-9"]) or [])
            fetch.run_source(f"{source}:badco", self.fail_board)

    @staticmethod
    def fail_board():
        raise RuntimeError("HTTP Error 404: Not Found")

    def check(self, did, url="", source=None):
        return fetch.verify_one({"id": did, "url": url, "source": source})

    def test_other_companies_are_still_checked(self):
        for fam, url in HOSTED.items():
            with self.subTest(fam):
                self.assertEqual(self.check(f"{fam}-1", url.format("goodco")), "closed")
                self.assertEqual(self.check(f"{fam}-9", url.format("goodco")), "open")

    def test_listing_on_the_failed_board_stays_unknown(self):
        for fam, url in HOSTED.items():
            with self.subTest(fam):
                self.assertEqual(self.check(f"{fam}-1", url.format("badco")), "unknown")
                self.assertEqual(self.check(f"{fam}-1", url.format("BadCo")), "unknown")

    def test_board_name_in_id(self):
        self.assertEqual(self.check("ic-goodco-1"), "closed")
        self.assertEqual(self.check("ic-badco-1"), "unknown")

    def test_recorded_source_is_used_for_custom_domains(self):
        url = "https://careers.example.com/jobs?gh_jid=1"
        self.assertEqual(self.check("gh-1", url, "greenhouse:goodco"), "closed")
        self.assertEqual(self.check("gh-1", url, "greenhouse:badco"), "unknown")

    def test_unidentified_board_stays_unknown_while_any_board_failed(self):
        self.assertEqual(self.check("gh-1", "https://careers.example.com/jobs?gh_jid=1"), "unknown")

    def test_board_no_longer_fetched_stays_unknown(self):
        self.assertEqual(self.check("gh-1", source="greenhouse:removedco"), "unknown")

    def test_source_is_remembered_across_runs(self):
        url = "https://careers.example.com/jobs?gh_jid={}"
        listed = {b: {"id": f"gh-{n}", "url": url.format(n)} for n, b in enumerate(("goodco", "badco"), 1)}
        for board, c in listed.items():
            fetch.run_source(f"greenhouse:{board}", lambda c=c: [c])
        fetch.verify_all(list(listed.values()), "2026-01-01")

        # next run: both listings are gone, but badco's board failed
        for d in (fetch.ERRORS, fetch.COUNTS, fetch.SOURCE_OF):
            d.clear()
        fetch.run_source("greenhouse:goodco", lambda: [])
        fetch.run_source("greenhouse:badco", self.fail_board)
        self.assertEqual(fetch.verify_all([], "2026-01-02"), {"gh-1": "closed", "gh-2": "unknown"})
        with open(os.path.join(self.tmp.name, "history.json")) as f:
            hist = json.load(f)
        self.assertEqual(hist["gh-1"]["closed"], "2026-01-02")
        self.assertNotIn("closed", hist["gh-2"])

    def test_empty_jibe_board_counts_as_failed(self):
        site = {"prefix": "goodco", "host": "careers.example.com", "company": "Good Co"}
        with mock.patch.dict(fetch.CFG, {"jibe": [site]}):
            for reply, status in (({"jobs": [], "totalCount": 0}, "unknown"), ({}, "unknown"),
                                  ({"jobs": [{"data": {"req_id": "9", "title": "Cook"}}]}, "closed")):
                fetch.ERRORS.clear()
                with self.subTest(reply), mock.patch.object(fetch, "jget", return_value=reply):
                    fetch.run_source("jibe:goodco", lambda: fetch.jibe(site))
                    self.assertEqual(self.check("jb-goodco-1"), status)


if __name__ == "__main__":
    unittest.main()
