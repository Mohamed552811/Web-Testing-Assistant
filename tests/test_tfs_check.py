import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "tests")]

import tfs_check  # noqa: E402
from fake_tfs import PROJECT, STEPS, TOKEN, FakeTfs  # noqa: E402


class TfsCheckTest(unittest.TestCase):
    def fake(self, **options) -> FakeTfs:
        fake = FakeTfs(**options)
        self.addCleanup(fake.close)
        return fake

    def check(self, fake: FakeTfs, token: str = TOKEN, project: str = PROJECT, **ids) -> dict:
        return tfs_check.run_checks(tfs_check.Server(fake.url, project, token), say=lambda _line: None, **ids)

    def test_every_check_passes_and_nothing_is_saved(self):
        fake = self.fake()
        report = self.check(fake, backlog_id=5)
        self.assertEqual({}, {name: entry for name, entry in report.items() if not entry["ok"]})
        self.assertEqual("7.0", report["sign-in and API version"]["result"]["api_version"])
        self.assertEqual(STEPS, report["test case steps"]["result"]["fields"]["Microsoft.VSTS.TCM.Steps"])
        self.assertEqual({"area": 2, "iteration": 1}, report["area and iteration paths"]["result"])
        self.assertEqual(0, fake.saved)
        writes = [r for r in fake.requests if r[0] == "PATCH" or "$" in r[1]]
        self.assertEqual(3, len(writes))

    def test_the_newer_version_is_used_when_accepted(self):
        report = self.check(self.fake(versions=("7.0", "7.1")))
        self.assertEqual("7.1", report["sign-in and API version"]["result"]["api_version"])

    def test_the_test_case_links_to_the_backlog(self):
        fake = self.fake()
        self.check(fake, backlog_id=5)
        patch = next(body for method, path, _q, body in fake.requests if path.endswith("$Test Case"))
        self.assertEqual({"rel": "Microsoft.VSTS.Common.TestedBy-Reverse", "url": f"{fake.url}/_apis/wit/workItems/5"},
                         patch[-1]["value"])

    def test_a_refused_token_stops_after_one_request(self):
        fake = self.fake()
        report = self.check(fake, token="wrong")
        self.assertEqual(401, report["sign-in and API version"]["status"])
        self.assertEqual(1, len(report))
        self.assertEqual(1, len(fake.requests))

    def test_a_missing_item_does_not_stop_the_other_checks(self):
        report = self.check(self.fake(), backlog_id=99)
        self.assertIn("does not exist", report["backlog item"]["error"])
        self.assertTrue(report["create a bug"]["ok"])

    def test_an_unknown_project_is_reported(self):
        report = self.check(self.fake(), project="Nope")
        self.assertFalse(report["sign-in and API version"]["ok"])

    def test_a_redirect_never_receives_the_token(self):
        other = self.fake()
        report = self.check(self.fake(redirect_to=other.url + "/_apis/x"))
        self.assertIn("redirects", report["sign-in and API version"]["error"])
        self.assertEqual([], other.requests)

    def test_addresses(self):
        self.assertEqual("https://tfs.test/Main", tfs_check.collection_address(" https://tfs.test/Main/ "))
        self.assertEqual("http://tfs.test/Main", tfs_check.collection_address("http://tfs.test/Main", True))
        for bad in ("tfs.test/Main", "http://tfs.test/Main", "https://me:pw@tfs.test/Main", "https://tfs.test/?a=1"):
            with self.subTest(bad), self.assertRaises(SystemExit):
                tfs_check.collection_address(bad)

    def test_the_token_is_not_printed_or_written(self):
        fake = self.fake()
        with tempfile.TemporaryDirectory() as folder:
            report, out = Path(folder) / "build" / "tfs-check.json", io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
            with (mock.patch.object(tfs_check, "REPORT", report), redirect_stdout(out),
                  mock.patch.object(tfs_check.getpass, "getpass", return_value=TOKEN)):
                code = tfs_check.main(["--url", fake.url, "--project", PROJECT, "--allow-http"])
            out.seek(0)
            printed, written = out.read(), report.read_text(encoding="utf-8")
        self.assertEqual(0, code)
        self.assertIn("checks passed", printed)
        self.assertTrue(json.loads(written))
        self.assertNotIn(TOKEN, printed + written)


if __name__ == "__main__":
    unittest.main()
