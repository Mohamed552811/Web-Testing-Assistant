import json
import os
import sys
import tempfile
import time
import unittest
import uuid
from datetime import date
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if os.name == "nt":
    os.environ.setdefault("QT_QPA_FONTDIR", os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"))

from PySide6.QtCore import QDate  # noqa: E402
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox  # noqa: E402

from wta.app import MainWindow  # noqa: E402
from wta.db import Database  # noqa: E402
from wta.db import tfs as store  # noqa: E402
from wta.tfs import check  # noqa: E402
from wta.tfs.client import TfsClient, TfsError, address_problem, split_address, without_project  # noqa: E402
from wta.tfs.credentials import TokenVault  # noqa: E402
from wta.tfs_dialog import TfsDialog  # noqa: E402

try:
    from fake_tfs import PROJECT, STEPS, TOKEN, USER, FakeTfs  # noqa: E402
    from qt_app import app  # noqa: E402
except ImportError:  # run as tests.<module>
    from tests.fake_tfs import PROJECT, STEPS, TOKEN, USER, FakeTfs  # noqa: E402
    from tests.qt_app import app  # noqa: E402


class MemoryVault:
    """Behaves like TokenVault, without Windows Credential Manager."""

    def __init__(self):
        self.saved: tuple[str, str] | None = None

    def save(self, collection, token):
        self.saved = (collection, token)

    def load(self, collection):
        return self.saved[1] if self.saved and self.saved[0] == collection else None

    def remove(self):
        self.saved = None


class FakeServerCase(unittest.TestCase):
    def fake(self, **options) -> FakeTfs:
        fake = FakeTfs(**options)
        self.addCleanup(fake.close)
        return fake


class ClientTests(FakeServerCase):
    def call(self, fake, token=TOKEN, project=PROJECT):
        return TfsClient(fake.url, project, token).call("GET", "/wit/workitemtypes")

    def test_a_good_token_reads_data(self):
        self.assertEqual("Bug", self.call(self.fake())["value"][0]["name"])

    def test_failures_have_a_message_for_the_user(self):
        fake = self.fake()
        for kwargs, status, text in (({"token": "wrong"}, 401, "expired"), ({"project": "Nope"}, 404, "Not found")):
            with self.subTest(status), self.assertRaises(TfsError) as caught:
                self.call(fake, **kwargs)
            self.assertEqual(status, caught.exception.status)
            self.assertIn(text, str(caught.exception))
            self.assertNotIn(TOKEN, str(caught.exception))

    def test_a_redirect_never_receives_the_token(self):
        other = self.fake()
        with self.assertRaises(TfsError) as caught:
            self.call(self.fake(redirect_to=other.url + "/_apis/x"))
        self.assertIn("somewhere else", str(caught.exception))
        self.assertEqual([], other.requests)

    def test_a_server_that_is_not_there(self):
        fake = FakeTfs()
        fake.close()
        with self.assertRaises(TfsError) as caught:
            self.call(fake)
        self.assertEqual(0, caught.exception.status)

    def test_addresses(self):
        self.assertEqual(("http://tfs.test:8080/Main", "My Project"),
                         split_address("http://tfs.test:8080/Main/My%20Project/_boards/board/t/Team"))
        self.assertEqual(("http://tfs.test/tfs/Main", "P"), split_address("http://tfs.test/tfs/Main/P/_workitems?id=1"))
        self.assertEqual(("https://tfs.test/Main", ""), split_address(" https://tfs.test/Main/ "))
        self.assertEqual(("http://[bad", ""), split_address("http://[bad"))
        self.assertEqual("", address_problem("https://tfs.test/Main"))
        for bad in ("tfs.test/Main", "ftp://tfs.test/Main", "https://me:pw@tfs.test/Main", "https://tfs.test/M?a=1",
                    "http://tfs.test:8080/", "http://tfs.test:x/Main", "http://[bad"):
            with self.subTest(bad):
                self.assertTrue(address_problem(bad))


class CheckTests(FakeServerCase):
    def run_checks(self, fake, token=TOKEN, backlog_id=None):
        return check.run_checks(TfsClient(fake.url, PROJECT, token), backlog_id)

    def test_every_check_passes_and_nothing_is_saved(self):
        fake = self.fake()
        report = self.run_checks(fake, backlog_id=5)
        self.assertEqual({}, {name: entry for name, entry in report.items() if not entry["ok"]})
        self.assertEqual("7.0", report[check.SIGN_IN]["result"]["api_version"])
        self.assertEqual(USER, report["Signed-in user"]["result"])
        self.assertEqual(STEPS, report["Read the test case's steps"]["result"]["fields"]["Microsoft.VSTS.TCM.Steps"])
        self.assertEqual({"area": 2, "iteration": 2}, report["Area and iteration paths"]["result"])
        self.assertEqual(0, fake.saved)
        self.assertEqual(3, sum(query.get("validateOnly") == "true" for _m, _p, query, _b in fake.requests))
        patch = next(body for _m, path, _q, body in fake.requests if path.endswith("$Test Case"))
        self.assertEqual({"rel": "Microsoft.VSTS.Common.TestedBy-Reverse", "url": f"{fake.url}/_apis/wit/workItems/5"},
                         patch[-1]["value"])

    def test_the_newer_version_is_used_when_accepted(self):
        report = self.run_checks(self.fake(versions=("7.0", "7.1")))
        self.assertEqual("7.1", report[check.SIGN_IN]["result"]["api_version"])

    def test_a_refused_token_stops_after_one_request(self):
        fake = self.fake()
        report = self.run_checks(fake, token="wrong")
        self.assertEqual([check.SIGN_IN], list(report))
        self.assertEqual(1, len(fake.requests))

    def test_a_missing_item_does_not_stop_the_other_checks(self):
        report = self.run_checks(self.fake(), backlog_id=99)
        self.assertIn("does not exist", report["Read the backlog item"]["error"])
        self.assertTrue(report["May create a bug"]["ok"])

    def test_a_server_that_stops_answering_ends_the_checks(self):
        client = TfsClient("http://tfs.test/Main", PROJECT, TOKEN)
        answers = [{"value": [{"name": "Bug"}]}, TfsError(0, "The server did not answer: timed out")]
        with mock.patch.object(client, "call", side_effect=answers):
            report = check.run_checks(client)
        self.assertEqual(2, len(report))


@unittest.skipUnless(sys.platform == "win32", "Windows Credential Manager")
class VaultTests(unittest.TestCase):
    def test_the_token_comes_back_only_for_its_address(self):
        vault = TokenVault(f"Web Testing Assistant test {uuid.uuid4()}")
        self.addCleanup(vault.remove)
        self.assertIsNone(vault.load("http://a.test/Main"))
        vault.save("http://a.test/Main", "first")
        vault.save("http://a.test/Main", "second-é")
        self.assertEqual("second-é", vault.load("http://a.test/Main"))
        self.assertIsNone(vault.load("http://b.test/Main"))
        vault.remove()
        self.assertIsNone(vault.load("http://a.test/Main"))
        vault.remove()  # nothing left: not an error


class StoreTests(unittest.TestCase):
    def test_saving_again_replaces_the_connection(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        self.assertIsNone(store.load(db))
        store.save(db, store.ConnectionInput("https://a.test/Main", "One", api_version="7.0"))
        store.save(db, store.ConnectionInput("https://a.test/Main", "Two"))
        self.assertEqual(("Two", None), (store.load(db).project, store.load(db).api_version))
        store.remove(db)
        self.assertIsNone(store.load(db))

    def test_the_reminder_starts_a_week_before(self):
        def message(expires):
            return store.expiry_message(store.TfsConnection(token_expires=expires), date(2026, 12, 23))

        self.assertEqual("", store.expiry_message(None, date(2026, 12, 23)))
        self.assertEqual("", message(None))
        self.assertEqual("", message(date(2026, 12, 31)))
        self.assertIn("expires in 7 days", message(date(2026, 12, 30)))
        self.assertIn("expires in 1 day.", message(date(2026, 12, 24)))
        self.assertIn("expires today", message(date(2026, 12, 23)))
        self.assertIn("has expired", message(date(2026, 12, 22)))


class DialogTests(FakeServerCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.db = Database(self.base / "wta.sqlite3")
        self.addCleanup(self.db.close)
        self.vault = MemoryVault()

    def dialog(self) -> TfsDialog:
        dialog = TfsDialog(self.db, self.base / "exports", self.vault)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def filled(self, fake, token=TOKEN) -> TfsDialog:
        dialog = self.dialog()
        dialog.address.setText(fake.url)
        dialog.project.setText(PROJECT)
        dialog.token.setText(token)
        dialog.http_ok.setChecked(True)
        return dialog

    def run_test(self, dialog):
        dialog.test()
        end = time.monotonic() + 15
        while dialog._testing and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.005)
        self.assertIsNone(dialog._testing)

    def test_an_http_address_needs_the_users_agreement(self):
        dialog = self.dialog()
        self.assertFalse(dialog.save_button.isEnabled())
        dialog.address.setText("http://tfs.test:8080/Main")
        dialog.project.setText("P")
        dialog.token.setText("t")
        self.assertFalse(dialog.http_note.isHidden())
        self.assertFalse(dialog.test_button.isEnabled())
        dialog.http_ok.setChecked(True)
        self.assertTrue(dialog.test_button.isEnabled())
        dialog.address.setText("https://tfs.test/Main")
        self.assertTrue(dialog.http_note.isHidden())
        self.assertTrue(dialog.save_button.isEnabled())

    def test_the_project_in_the_address_is_removed(self):
        self.assertEqual("http://t:80/Main", without_project("http://t:80/Main/my%20project/", "My Project"))
        self.assertEqual("", without_project("http://t:80/Main", "Main"))  # a collection has to stay
        self.assertEqual("", without_project("http://t:80/Main/Other", "P"))
        fake = self.fake()
        dialog = self.filled(fake)
        dialog.address.setText(f"{fake.url}/{PROJECT.replace(' ', '%20').lower()}")
        self.run_test(dialog)
        self.assertEqual(fake.url, dialog._values()[0])
        self.assertIn("Connected", dialog.status.text())
        self.assertIn("project was removed", dialog.results.toPlainText())
        dialog.address.setText(fake.url + "/Nothing")
        self.run_test(dialog)
        self.assertIn("without the project", dialog.status.text())

    def test_a_pasted_board_address_fills_the_project(self):
        dialog = self.dialog()
        dialog.address.setText("http://tfs.test:8080/Main/My%20Project/_boards/board")
        dialog.address.editingFinished.emit()
        self.assertEqual(("http://tfs.test:8080/Main", "My Project"), dialog._values())

    def test_test_then_save_keeps_the_token_out_of_the_database(self):
        fake = self.fake()
        dialog = self.filled(fake)
        dialog.remind.setChecked(True)
        dialog.expires.setDate(QDate(2027, 1, 15))
        self.run_test(dialog)
        self.assertIn(f"Connected as {USER}, API 7.0. Every check passed.", dialog.status.text())
        self.assertNotIn("✗", dialog.results.toPlainText())
        dialog._save()
        self.assertEqual(QDialog.DialogCode.Accepted, dialog.result())
        saved = store.load(self.db)
        self.assertEqual((fake.url, PROJECT, "7.0", USER, date(2027, 1, 15)),
                         (saved.collection_url, saved.project, saved.api_version, saved.display_name,
                          saved.token_expires))
        self.assertEqual((fake.url, TOKEN), self.vault.saved)
        self.assertEqual("", dialog.token.text())
        self.assertNotIn(TOKEN.encode(), (self.base / "wta.sqlite3").read_bytes())

    def test_the_saved_token_is_reused_but_never_for_another_address(self):
        fake = self.fake()
        self.vault.save(fake.url, TOKEN)
        store.save(self.db, store.ConnectionInput(fake.url, PROJECT, api_version="7.0", display_name=USER))
        dialog = self.dialog()
        self.assertEqual("", dialog.token.text())
        self.assertIn("Saved", dialog.token.placeholderText())
        self.run_test(dialog)
        self.assertIn("Connected", dialog.status.text())
        other = self.fake()
        dialog.address.setText(other.url)
        self.assertFalse(dialog.test_button.isEnabled())
        dialog.test()
        self.assertEqual([], other.requests)

    def test_a_refused_token_is_explained(self):
        dialog = self.filled(self.fake(), token="wrong")
        self.run_test(dialog)
        self.assertIn("Not connected", dialog.status.text())
        self.assertIn("expired", dialog.results.toPlainText())
        dialog._save()  # may be saved untested, for example while the server is down
        self.assertIsNone(store.load(self.db).checked_at)

    def test_the_report_has_no_token(self):
        dialog = self.filled(self.fake())
        self.run_test(dialog)
        target = self.base / "report.json"
        with mock.patch.object(QFileDialog, "getSaveFileName", return_value=(str(target), "")):
            dialog._save_report()
        text = target.read_text(encoding="utf-8")
        self.assertTrue(json.loads(text)[check.SIGN_IN]["ok"])
        self.assertNotIn(TOKEN, text)

    def test_remove_deletes_the_token_too(self):
        self.vault.save("https://a.test/Main", "t")
        store.save(self.db, store.ConnectionInput("https://a.test/Main", "P"))
        dialog = self.dialog()
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            dialog._remove()
        self.assertIsNone(self.vault.saved)
        self.assertIsNone(store.load(self.db))

    def test_the_main_window_reminds_before_the_token_expires(self):
        window = MainWindow(self.db, app_dir=self.base, check_sign_in=False)
        self.addCleanup(window.deleteLater)
        window.remind_tfs_token()
        self.assertEqual("", window.statusBar().currentMessage())
        store.save(self.db, store.ConnectionInput("https://a.test/Main", "P", token_expires=date(2020, 1, 1)))
        window.remind_tfs_token()
        self.assertIn("has expired", window.statusBar().currentMessage())
        self.assertIn(window.tfs_action, window.tfs_action.associatedObjects()[0].actions())


if __name__ == "__main__":
    unittest.main()
