"""M4 of the TFS connection: bugs become scenarios, and the retest result becomes a comment. A fake server stands in
for TFS."""

import base64
import struct
import time
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

try:
    from fake_tfs import PROJECT, TOKEN, FakeTfs
    from qt_app import app
    from test_scenario_ui import Fixture
    from test_tfs_connection import MemoryVault
except ImportError:  # run as tests.<module>
    from tests.fake_tfs import PROJECT, TOKEN, FakeTfs
    from tests.qt_app import app
    from tests.test_scenario_ui import Fixture
    from tests.test_tfs_connection import MemoryVault

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog

from wta.db import library, pictures, store as sessions, tfs_bugs
from wta.db import scenarios as sc
from wta.db import tfs as store
from wta.db.models import Screenshot, ScenarioKind, StepStatus
from wta.scenario_tab import ScenarioTab
from wta.tfs import bugs, retest
from wta.tfs.client import TfsClient, TfsError
from wta.tfs_comment_dialog import TfsCommentDialog
from wta.tfs_import_dialog import IDS, QUERY, TfsImportDialog

PNG = b"\x89PNG\r\n\x1a\n" + b"\0\0\0\rIHDR" + struct.pack(">II", 4, 3)
FILE = "aaaaaaaa-1111-2222-3333-444444444444"
OTHER_FILE = "bbbbbbbb-1111-2222-3333-444444444444"
REPRO = ('<div><b>Steps to reproduce:</b></div><ol><li>Open&nbsp;the order</li><li>Click <i>Save</i> &amp; wait</li></ol>'
         f'<p><img src="http://elsewhere.test/Main/_apis/wit/attachments/{FILE.upper()}?fileName=screen.png"></p>'
         "<p>Expected result: The order is saved</p><p>Actual result:</p><p>An error page<br>opens</p>"
         "<script>bad()</script>")


class ReadingTests(unittest.TestCase):
    def test_repro_steps_become_a_scenario(self):
        made = bugs.scenario_of(1234, {"System.Title": "Saving  fails", bugs.REPRO_STEPS: REPRO})
        self.assertEqual("Bug 1234: Saving fails", made.name)
        self.assertEqual("1. Open the order\n2. Click Save & wait", made.steps)
        self.assertEqual("The order is saved\nThe problem described in the bug no longer happens: An error page\nopens",
                         made.expected_result)

    def test_bug_without_headings_or_text(self):
        made = bugs.scenario_of(5, {"System.Title": "x" * 250, bugs.REPRO_STEPS: "1. Go\nStep 2: Expected totals show"})
        self.assertEqual("1. Go\n2. Expected totals show", made.steps)
        self.assertEqual(200, len(made.name))
        empty = bugs.scenario_of(5, {"System.Title": "No total", bugs.REPRO_STEPS: "<div><br></div>"})
        self.assertEqual("1. Check whether this problem still happens: No total", empty.steps)
        self.assertIn("no longer happens: No total", empty.expected_result)

    def test_search_text_is_quoted(self):
        text = bugs.wiql(bugs.Search(area="Shop\\It's", state="Done", tags=("a' OR 1=1", "b")))
        self.assertIn("[System.AreaPath] UNDER 'Shop\\It''s'", text)
        self.assertIn("CONTAINS 'a'' OR 1=1' AND [System.Tags] CONTAINS 'b'", text)


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.server = FakeTfs()
        self.addCleanup(self.server.close)
        self.client = TfsClient(self.server.url, PROJECT, TOKEN)
        self.server.files = {FILE: PNG, OTHER_FILE: PNG + b"2"}
        add_bug(self.server, 101, "Saving fails", REPRO, [("shot.png", FILE), ("two.PNG", OTHER_FILE),
                                                         ("log.txt", FILE.replace("a", "c"))])
        add_bug(self.server, 102, "Wrong total", "Open it")
        self.server.items[103] = {"rev": 1, "relations": [], "fields": {
            "System.WorkItemType": "Task", "System.Title": "A task", "System.TeamProject": PROJECT}}


def add_bug(server, tfs_id, title, repro, files=()):
    server.items[tfs_id] = {"rev": 1, "fields": {
        "System.WorkItemType": "Bug", "System.Title": title, "System.State": "Resolved", "System.TeamProject": PROJECT,
        bugs.SEVERITY: "2 - High", bugs.REPRO_STEPS: repro},
        "relations": [{"rel": "AttachedFile", "url": f"{server.url}/_apis/wit/attachments/{file}",
                       "attributes": {"name": name}} for name, file in files]}


class ServerTests(ServerCase):
    def test_choices(self):
        found = bugs.choices(self.client)
        self.assertEqual(["New", "Resolved"], found.states)
        self.assertIn(f"{PROJECT}\\Orders", found.areas)
        self.assertEqual([("Shared Queries/Open bugs", "q-flat"), ("Shared Queries/Team/Tree", "q-tree")], found.queries)

    def test_find(self):
        found, note = bugs.find(self.client, bugs.Search(state="Resolved"))
        self.assertEqual([101, 102], [b.id for b in found])
        self.assertEqual(("Saving fails", "2 - High", "Resolved", PROJECT, ""),
                         (found[0].title, found[0].severity, found[0].state, found[0].project, note))
        for query in ("q-flat", "q-tree"):
            found, note = bugs.find(self.client, bugs.Search(query_id=query))
            self.assertEqual([101, 102], [b.id for b in found])
            self.assertIn("not a bug (103)", note)
        found, note = bugs.find(self.client, bugs.Search(ids=(102, 999, 102)))
        self.assertEqual([102], [b.id for b in found])
        self.assertIn("999", note)

    def test_only_the_first_200_are_shown(self):
        for i in range(300, 510):
            add_bug(self.server, i, "Many", "")
        found, note = bugs.find(self.client, bugs.Search())
        self.assertEqual(200, len(found))
        self.assertIn("first 200", note)

    def test_fetch_takes_each_picture_once_and_only_from_the_server(self):
        bug = bugs.fetch(self.client, 101)
        self.assertEqual([("screen.png", PNG), ("two.PNG", PNG + b"2")], [(p.file_name, p.data) for p in bug.pictures])
        self.assertIn("TFS bug 101", bug.pictures[0].caption)
        self.assertEqual("", bug.note)
        self.assertEqual(0, self.server.saved)

    def test_pictures_that_cannot_be_used_are_noted(self):
        inside = base64.b64encode(PNG).decode()
        gone = FILE.replace("a", "d")
        add_bug(self.server, 104, "Odd", f'<img src="data:image/png;base64,{inside}"><img src="http://else.test/a.png">'
                                         f'<img src="data:image/png;base64,abc">', [("gone.png", gone)])
        bug = bugs.fetch(self.client, 104)
        self.assertEqual([PNG], [p.data for p in bug.pictures])
        self.assertIn("2 picture(s) could not be read", bug.note)
        self.assertIn("1 picture(s) are stored outside TFS", bug.note)

    def test_picture_limits(self):
        self.server.files = {f"{i:08x}-1111-2222-3333-444444444444": PNG + bytes([i]) for i in range(12)}
        add_bug(self.server, 105, "Many", "", [(f"{i}.png", f) for i, f in enumerate(self.server.files)])
        bug = bugs.fetch(self.client, 105)
        self.assertEqual(10, len(bug.pictures))
        self.assertIn("first 10", bug.note)
        with self.assertRaisesRegex(TfsError, "larger"):
            self.client.download(f"/wit/attachments/{next(iter(self.server.files))}", limit=5)

    def test_send_adds_only_a_comment_and_files(self):
        before = dict(self.server.items[101]["fields"])
        retest.send(self.client, 101, "Line <1>\nLine 2", [("retest-step-1.png", PNG)])
        after = self.server.items[101]
        self.assertEqual("Line &lt;1&gt;<br/>Line 2", after["fields"].pop("System.History"))
        self.assertEqual(before, after["fields"])  # the state too
        added = after["relations"][-1]
        self.assertEqual("AttachedFile", added["rel"])
        self.assertEqual(PNG, self.server.files[bugs._ATTACHMENT.search(added["url"])[1]])


class AppCase(Fixture):
    """A session with a TFS connection to the fake server."""

    def setUp(self):
        super().setUp()
        ServerCase.setUp(self)
        self.vault = MemoryVault()
        self.vault.save(self.server.url, TOKEN)
        store.save(self.db, store.ConnectionInput(self.server.url, PROJECT, api_version="7.0"))

    def wait(self, ready):
        end = time.monotonic() + 10
        while not ready():
            self.assertLess(time.monotonic(), end, "timed out")
            app.processEvents()
            time.sleep(0.005)

    def import_bug(self, tfs_id=101, batch=1):
        return tfs_bugs.save_import(self.db, self.server.url, bugs.fetch(self.client, tfs_id),
                                    (self.session.id, batch) if batch else None)


class StorageTests(AppCase):
    def test_import_twice_updates(self):
        first = self.import_bug()
        self.assertTrue(first.created)
        (item,) = library.list_items(self.db, ScenarioKind.SCENARIO)
        self.assertEqual("TFS bug 101", item.source)
        self.assertEqual(2, len(pictures.for_scenario(self.db, first.scenario_id)))
        sc.update_scenario(self.db, first.scenario_id, sc.ScenarioInput("Mine", "other", "", "customer 5"))
        self.server.items[101]["fields"]["System.Title"] = "Saving still fails"
        second = self.import_bug()
        self.assertEqual((False, first.scenario_id), (second.created, second.scenario_id))
        scenario = sc.batch_scenarios(self.db, self.session.id, 1)[-1]
        self.assertEqual(("Bug 101: Saving still fails", "customer 5"), (scenario.name, scenario.test_data))
        self.assertEqual(1, len(library.list_items(self.db, ScenarioKind.SCENARIO)))
        self.assertNotEqual(first.scenario_id, self.import_bug(batch=2).scenario_id)  # retested in another batch

    def test_link_to_the_bug_survives(self):
        scenario_id = self.import_bug().scenario_id
        (item,) = library.list_items(self.db, ScenarioKind.SCENARIO)
        (again,) = library.add_to_batch(self.db, self.session.id, 2, [item.id], ScenarioKind.SCENARIO)
        library.delete_item(self.db, item.id)
        self.assertEqual([101, 101], [tfs_bugs.bug_of(self.db, i).tfs_id for i in (scenario_id, again.id)])
        self.assertEqual(set(), tfs_bugs.imported_ids(self.db, self.server.url))
        saved, created = library.save_scenario(self.db, scenario_id)
        self.assertTrue(created)
        self.assertEqual({101}, tfs_bugs.imported_ids(self.db, self.server.url))
        self.assertIsNone(tfs_bugs.bug_of(self.db, self.scenario.id))

    def test_full_batch(self):
        for i in range(4):
            sc.add_scenario(self.db, self.session.id, 1, sc.ScenarioInput(f"S{i}"))
        done = self.import_bug()
        self.assertEqual((True, None, True), (done.created, done.scenario_id, done.batch_full))
        self.assertEqual(1, len(library.list_items(self.db, ScenarioKind.SCENARIO)))


class ImportDialogTests(AppCase):
    def dialog(self, room=4):
        dialog = TfsImportDialog(self.db, self.session.id, 1, room, self.vault)
        self.addCleanup(dialog.deleteLater)
        self.wait(lambda: not dialog.busy)
        return dialog

    def find(self, dialog):
        dialog.find_button.click()
        self.wait(lambda: not dialog.busy)

    def test_find_and_import(self):
        dialog = self.dialog()
        self.assertEqual(3, dialog.state.count())
        self.find(dialog)
        self.assertEqual({101, 102}, set(dialog._items))
        self.assertFalse(dialog.import_button.isEnabled())  # nothing is ticked for the user
        dialog._items[101].setCheckState(0, Qt.CheckState.Checked)
        self.assertEqual("Import 1 bug", dialog.import_button.text())
        dialog.import_button.click()
        self.wait(lambda: not dialog.busy)
        self.assertEqual("In batch 1", dialog._items[101].text(3))
        self.assertIn("1 new. 1 in batch 1.", dialog.message.text())
        self.assertEqual(2, len(sc.batch_scenarios(self.db, self.session.id, 1)))
        self.find(dialog)
        self.assertEqual("Update", dialog._items[101].text(3))

    def test_one_failing_bug_does_not_stop_the_rest(self):
        dialog = self.dialog()
        self.find(dialog)
        for item in dialog._items.values():
            item.setCheckState(0, Qt.CheckState.Checked)
        del self.server.items[101]
        dialog.import_button.click()
        self.wait(lambda: not dialog.busy)
        self.assertEqual([101], dialog.ticked())
        self.assertIn("1 new, 1 failed", dialog.message.text())
        self.assertIn("101: Not found", dialog.message.text())

    def test_ids_and_queries(self):
        dialog = self.dialog()
        dialog.by.setCurrentIndex(IDS)
        self.assertFalse(dialog.find_button.isEnabled())
        dialog.ids.setText("101, x")
        self.assertIsNone(dialog.search())
        dialog.ids.setText("#101; 102 ")
        self.assertEqual((101, 102), dialog.search().ids)
        dialog.by.setCurrentIndex(QUERY)
        dialog.query.setCurrentIndex(1)
        self.assertEqual("q-tree", dialog.search().query_id)
        dialog.query.setCurrentText("Shared")
        self.assertFalse(dialog.find_button.isEnabled())

    def test_library_only(self):
        dialog = self.dialog(room=0)
        self.assertFalse(dialog.to_batch.isChecked())
        self.find(dialog)
        dialog._items[102].setCheckState(0, Qt.CheckState.Checked)
        dialog.import_button.click()
        self.wait(lambda: not dialog.busy)
        self.assertEqual("In the library", dialog._items[102].text(3))
        self.assertEqual(1, len(sc.batch_scenarios(self.db, self.session.id, 1)))

    def test_without_a_token(self):
        self.vault.remove()
        dialog = self.dialog()
        self.assertIn("No saved token", dialog.message.text())
        self.assertFalse(dialog.find_button.isEnabled())


class CommentTests(AppCase):
    def setUp(self):
        super().setUp()
        self.scenario_id = self.import_bug().scenario_id
        self.tab = ScenarioTab(self.db)
        self.tab.vault = self.vault
        self.addCleanup(self.tab.deleteLater)

    def add_step(self, claude=StepStatus.PASS, final=None, actual="", comment=""):
        step = sc.add_step(self.db, self.scenario_id, sc.StepInput(action="Click Save", expected_result="Saved",
                                                                   actual_result=actual, status=claude))
        if final in (None, claude):
            sc.approve_step(self.db, step.id, comment)
        else:
            sc.override_step(self.db, step.id, final, comment)
        return step

    def scenario_row(self):
        return next(s for s in sc.batch_scenarios(self.db, self.session.id, 1) if s.id == self.scenario_id)

    def dialog(self):
        dialog = TfsCommentDialog(self.db, self.scenario_row(), self.vault)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def send(self, dialog):
        dialog.send_button.click()
        self.wait(lambda: not dialog.sending)

    def test_button_needs_a_reviewed_bug_scenario(self):
        self.tab.set_session(self.session.id)
        self.assertFalse(self.tab.tfs_import_button.isHidden())
        self.tab.show_scenario(self.scenario.id)
        self.assertTrue(self.tab.tfs_comment_button.isHidden())
        self.tab.show_scenario(self.scenario_id)
        self.assertFalse(self.tab.tfs_comment_button.isHidden())
        self.assertFalse(self.tab.tfs_comment_button.isEnabled())
        step = sc.add_step(self.db, self.scenario_id, sc.StepInput(action="Go", status=StepStatus.PASS))
        self.tab.show_scenario(self.scenario_id)
        self.assertFalse(self.tab.tfs_comment_button.isEnabled())
        self.tab.approve_button.click()
        self.assertTrue(self.tab.tfs_comment_button.isEnabled())
        sc.request_rerun(self.db, step.id)
        self.tab.show_scenario(self.scenario_id)
        self.assertFalse(self.tab.tfs_comment_button.isEnabled())

    def test_import_button_needs_a_connection(self):
        smoke = ScenarioTab(self.db, kind=ScenarioKind.SMOKE)
        self.addCleanup(smoke.deleteLater)
        self.assertFalse(smoke.tfs_import_button.isHidden())  # it imports backlog items
        store.remove(self.db)
        self.tab.load_tfs_connection()
        self.assertTrue(self.tab.tfs_import_button.isHidden())

    def test_passed(self):
        self.add_step(StepStatus.FAIL, final=StepStatus.PASS)  # the tester decides, not Claude
        dialog = self.dialog()
        self.assertIn("not reproduced.", dialog.text.toPlainText())
        self.assertNotIn("Step 1", dialog.text.toPlainText())
        self.assertEqual(0, dialog.files.count())
        self.send(dialog)
        self.assertEqual(QDialog.DialogCode.Accepted, dialog.result())
        fields = self.server.items[101]["fields"]
        self.assertIn("not reproduced.<br/>", fields["System.History"])
        self.assertEqual("Resolved", fields["System.State"])
        self.assertEqual("passed", tfs_bugs.last_comment(self.db, self.scenario_id).verdict)
        self.assertIn("already commented", self.dialog().message.text())

    def test_failed_with_a_screenshot_and_without_the_password(self):
        sessions.update_session(self.db, self.session.id, sessions.SessionDetails(
            name="S", target_url="https://app.example", test_account_email="t@app.example",
            test_account_password="s3cret-pw"))
        step = self.add_step(StepStatus.FAIL, actual="Typed s3cret-pw, error 500", comment="Same as before")
        self.add_step(StepStatus.PASS)
        shot = Path(self.tmp.name) / "one.png"
        shot.write_bytes(PNG)
        with self.db.Session.begin() as orm:
            orm.add(Screenshot(step_id=step.id, file_path=str(shot)))
        dialog = self.dialog()
        text = dialog.text.toPlainText()
        self.assertIn("still happens", text)
        self.assertIn("Step 1 failed: Click Save\nExpected: Saved\nActual: Typed [test password], error 500\n"
                      "Tester's note: Same as before", text)
        self.assertEqual("retest-step-1.png", dialog.files.item(0).text())
        self.send(dialog)
        self.assertEqual(4, len(self.server.items[101]["relations"]))
        dialog = self.dialog()
        dialog.files.item(0).setCheckState(Qt.CheckState.Unchecked)
        self.send(dialog)
        self.assertEqual(4, len(self.server.items[101]["relations"]))

    def test_blocked_is_not_a_pass(self):
        self.add_step(StepStatus.PASS)
        self.add_step(StepStatus.BLOCKED)
        steps = sc.scenario_steps(self.db, self.scenario_id)
        self.assertEqual(retest.Verdict.UNCLEAR, retest.verdict(steps))
        self.assertIn("could not be completed", retest.comment_text(steps, "https://x", date(2026, 1, 2)))

    def test_refused_comment_is_not_recorded(self):
        self.add_step()
        dialog = self.dialog()
        del self.server.items[101]
        self.send(dialog)
        self.assertIn("⚠", dialog.message.text())
        self.assertTrue(dialog.send_button.isEnabled())
        self.assertIsNone(tfs_bugs.last_comment(self.db, self.scenario_id))

    def test_another_server_is_refused(self):
        self.add_step()
        store.save(self.db, store.ConnectionInput("http://other.test/Main", PROJECT))
        self.vault.save("http://other.test/Main", TOKEN)
        dialog = self.dialog()
        self.assertFalse(dialog.send_button.isEnabled())
        self.assertIn("other.test", dialog.message.text())

    def test_tab_opens_both_dialogs(self):
        self.add_step()
        self.tab.set_session(self.session.id)
        self.tab.show_scenario(self.scenario_id)
        with mock.patch("wta.scenario_tab.TfsCommentDialog") as comment, \
                mock.patch("wta.scenario_tab.TfsImportDialog") as imported:
            comment.return_value.exec.return_value = QDialog.DialogCode.Rejected
            imported.return_value.imported = 0
            self.tab.tfs_comment_button.click()
            self.tab.tfs_import_button.click()
        self.assertEqual(self.scenario_id, comment.call_args.args[1].id)
        self.assertEqual((self.session.id, 1, 3), imported.call_args.args[1:4])


if __name__ == "__main__":
    unittest.main()