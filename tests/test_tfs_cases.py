"""Test cases that exist in TFS are shown in Test Case Design, edited there and sent back. A fake server stands in."""

import time
import unittest
from dataclasses import replace
from html import escape
from unittest import mock

try:
    from fake_tfs import PROJECT, TOKEN, FakeTfs
    from qt_app import app
    from test_designer_generation import case, response
    from test_designer_workspace import Fixture
    from test_tfs_connection import MemoryVault
except ImportError:  # run as tests.<module>
    from tests.fake_tfs import PROJECT, TOKEN, FakeTfs
    from tests.qt_app import app
    from tests.test_designer_generation import case, response
    from tests.test_designer_workspace import Fixture
    from tests.test_tfs_connection import MemoryVault

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox

from wta.db import designer_content as content
from wta.db import generations, tfs_cases
from wta.db import tfs as store
from wta.db import workbooks as wb
from wta.designer import workspace as workspace_module
from wta.designer.generation import CallResult, Planner
from wta.designer.settings import DesignerSettings
from wta.designer.workspace import EDIT, KEEP, DesignerWorkspace
from wta.tfs import cases
from wta.tfs.client import TfsClient
from wta.tfs.read_cases import cases_of, read_steps


def xml(*steps, before=""):
    def part(html):
        return f'<parameterizedString isformatted="true">{escape(html)}</parameterizedString>'
    return '<steps id="0" last="9">' + before + "".join(
        f'<step id="{n}" type="ValidateStep">{part(a)}{part(e)}<description/></step>'
        for n, (a, e) in enumerate(steps, 2)) + "</steps>"


OPEN = xml(("<DIV><P>Open&nbsp;it &amp; wait</P></DIV>", "<P>The page opens. A menu appears</P>"), ("<P>Close it</P>", ""))


class ReadTests(unittest.TestCase):
    def test_steps(self):
        self.assertEqual(([("Open it & wait", "The page opens. A menu appears"), ("Close it", "")], ""), read_steps(OPEN))
        self.assertEqual(([], ""), read_steps(""))
        for steps, reason in {
            xml(("Go", ""), before='<compref id="7" ref="99"/>'): "shared steps",
            xml(("Sign in as @user", "")): "parameters",
            xml(('<P>See <img src="x"></P>', "")): "pictures",
            xml(("<P>Click <B>Save</B></P>", "")): "formatted text",
            xml(('<SPAN style="font-weight:bold">Save</SPAN>', "")): "formatted text",
            "<steps": "does not know",
        }.items():
            with self.subTest(reason):
                self.assertIn(reason, read_steps(steps)[1])
        self.assertEqual("", read_steps(xml(('<P style="color:black">Mail a@b.com</P>', "")))[1])

    def test_what_the_app_sent_is_read_back(self):
        for pairs in ([("Save", ""), ("", "Saved"), ("", "تظهر رسالة")],):
            self.assertEqual((pairs, ""), read_steps(cases.steps_xml(pairs)))

    def test_only_test_cases_and_attachments_of_steps(self):
        server = FakeTfs()
        self.addCleanup(server.close)
        link = {"rel": cases.TESTS, "url": f"{server.url}/_apis/wit/workItems/1"}
        file = {"rel": "AttachedFile", "url": "x", "attributes": {"comment": "[TestStep=2]:"}}
        for item_id, kind, relations in ((31, "Test Case", [link, file]), (32, "Bug", [link]), (33, "Test Case", [])):
            server.items[item_id] = {"rev": 1, "relations": relations, "fields": {
                "System.WorkItemType": kind, cases.TITLE: f"Item {item_id}", cases.STEPS: OPEN}}
        [found] = cases_of(TfsClient(server.url, PROJECT, TOKEN), 1)
        self.assertEqual((31, "its steps have attachments"), (found.tfs_id, found.problem))


class WorkspaceTests(Fixture):
    """The backlog “Login” is item 1 in TFS and has test cases 31 (plain steps) and 32 (parameters) there."""

    def setUp(self):
        super().setUp()
        for sheet in self.view.sheets:
            wb.apply_mapping(self.db, sheet.id, replace(sheet.mapping, tfs_id_col=sheet.mapping.number_col))
        self.login = self.main.backlogs[0]
        self.server = FakeTfs()
        for item_id, title, steps in ((31, "Sign in", OPEN), (32, "Sign in as anybody", xml(("Sign in as @user", "In")))):
            self.server.items[item_id] = {"rev": 1, "fields": {
                "System.WorkItemType": "Test Case", cases.TITLE: title, cases.STEPS: steps, cases.PRIORITY: 2,
                cases.TAGS: "Sprint 5; smoke", cases.DESCRIPTION: "<div>By a colleague</div>", "System.State": "Design"},
                "relations": [{"rel": cases.TESTS, "url": f"{self.server.url}/_apis/wit/workItems/1"}]}
        store.save(self.db, store.ConnectionInput(self.server.url, PROJECT, api_version="7.0"))
        self.workspace = DesignerWorkspace(self.db, self.dir)
        self.workspace.tfs_links.vault = MemoryVault()
        self.workspace.tfs_links.vault.save(self.server.url, TOKEN)
        self.workspace.set_workbook(self.view.id, "Backlogs.xlsx")
        self.bar, self.panel = self.workspace.tfs_cases, self.workspace.results_panel
        self.workspace.select_backlog(self.login.id)
        self.wait(lambda: self.bar.read_at and not self.bar.reading)

    def tearDown(self):
        self.workspace.deleteLater()
        self.server.close()
        super().tearDown()

    def wait(self, condition):
        end = time.monotonic() + 15
        while not condition() and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.005)
        self.assertTrue(condition())

    def rows(self):
        return content.current_cases(self.db, self.login.id)

    def row(self, tfs_id):
        return next(c for c in self.rows() if c.tfs and c.tfs["id"] == tfs_id)

    def edit(self, tfs_id, **changes):
        row = self.row(tfs_id)
        content.update_case(self.db, row.row_id, {**row.data, **changes})
        self.panel.reload()

    def read_again(self):
        self.bar.refresh()
        self.wait(lambda: not self.bar.reading)

    def select(self, tfs_id):
        self.panel.reload(self.row(tfs_id).row_id)

    def export(self, tick=(), overwrite=False):
        """What the export window said about each test case, before and after."""
        texts = {}

        def run(dialog):
            self.wait(dialog.area.isEnabled)
            before = {r: i.text(2) for r, i in dialog._items.items()}
            for row_id in tick:
                dialog._items[row_id].setCheckState(0, Qt.CheckState.Checked)
            dialog.overwrite.setChecked(overwrite)
            texts["ticked"] = dialog.ticked()
            if dialog.export_button.isEnabled():
                dialog.export_button.click()
                self.wait(lambda: not dialog.running)
            texts.update({r: (before[r], i.text(2)) for r, i in dialog._items.items()})

        with mock.patch.object(workspace_module.TfsExportDialog, "exec", run):
            self.workspace.tfs_export_button.click()
        self.wait(lambda: not self.bar.reading)
        return texts

    def generate(self, *made, choice=KEEP):
        """A generation as the workspace runs it, with Claude's answer made up."""
        outcome = []

        class Fake(mock.MagicMock):
            def start(run):
                run.planner = Planner(run.request)
                outcome.append(run.planner.on_result("first", CallResult(
                    structured=response(*made, number=1), subtype="success", model="claude-opus-5-5")))

        def make(request, *_args, **_more):
            self.request, self.message = request, Planner(request).first_call().content[-1]["text"]
            fake = Fake()
            fake.request = request
            return fake

        with mock.patch.object(workspace_module, "GenerationRun", make), \
                mock.patch.object(self.workspace, "ask_about_tfs_cases", return_value=choice) as asked:
            self.workspace.generate()
            if outcome:
                self.assertTrue(outcome[0].ok, outcome[0].validation_errors)
                self.workspace._generated(outcome[0])
        return asked

    def test_shown_without_a_generation(self):
        first, second = self.rows()
        self.assertEqual(("TFS-31", "Sign in", "Medium", ["Sprint 5", "smoke"]),
                         tuple(first.data[k] for k in ("id", "title", "priority", "tags")))
        self.assertEqual(["Open it & wait", "Assert that the page opens.", "Assert that a menu appears", "Close it"],
                         first.data["steps"])
        self.assertIn("parameters", second.tfs["problem"])
        self.assertEqual("Generate test cases", self.workspace.backlog_panel.generate_button.text())
        self.assertIn("2 test case(s) read from TFS", self.bar.label.text())
        self.assertEqual((0, 0), (self.server.saved, sum(map(len, self.panel.model.warnings))))
        model = self.panel.model
        column = {name: n for n, (name, _title) in enumerate(model.columns)}
        self.assertEqual("31", model.index(0, column["_tfs"]).data())
        editable = [[bool(model.flags(model.index(row, column[name])) & Qt.ItemFlag.ItemIsEditable)
                     for name in ("title", "steps", "expected_result", "id")] for row in (0, 1)]
        self.assertEqual([[True, True, True, False], [True, False, False, False]], editable)

    def test_reading_again_changes_nothing_or_follows_tfs(self):
        before = self.rows()
        self.read_again()
        self.assertEqual(before, self.rows())
        self.server.items[31]["fields"][cases.TITLE] = "Sign in now"
        del self.server.items[32]
        self.read_again()
        self.assertEqual("Sign in now", self.row(31).data["title"])
        self.assertIn("not linked", self.panel.model.tfs[self.row(32).row_id][0])

    def test_only_what_was_changed_is_sent(self):
        untouched = {i: dict(self.server.items[i]["fields"]) for i in (31, 32)}
        self.edit(31, title="Sign in twice", tags=["smoke", "new"])
        self.edit(32, priority="High")
        said = self.export()
        one, two = self.row(31).row_id, self.row(32).row_id
        self.assertEqual([one, two], said["ticked"])
        self.assertEqual(("Update 31: title, tags", "Updated 31"), said[one])
        self.assertEqual({**untouched[31], cases.TITLE: "Sign in twice", cases.TAGS: "smoke; new"},
                         self.server.items[31]["fields"])
        self.assertEqual({**untouched[32], cases.PRIORITY: 1}, self.server.items[32]["fields"])
        self.assertEqual(2, len(self.server.items))
        self.assertEqual(set(), tfs_cases.changed_keys(self.row(31).data, self.row(31).tfs))
        self.assertEqual(([], ("31, no changes", "31, no changes")), ((s := self.export())["ticked"], s[one]))

    def test_changed_steps_are_sent_in_the_new_format(self):
        self.edit(31, steps=["Open it", "Assert that it opens"], expected_result="Done. All is well",
                  preconditions=["A user < 5"])
        self.export()
        fields = self.server.items[31]["fields"]
        self.assertEqual([("Open it", ""), ("", "It opens"), ("", "Done."), ("", "All is well")],
                         read_steps(fields[cases.STEPS])[0])
        self.assertEqual("<p><b>Preconditions</b></p><ul><li>A user &lt; 5</li></ul><div>By a colleague</div>",
                         fields[cases.DESCRIPTION])
        row = self.row(31)  # read again after the export: the expected result is a step now
        self.assertEqual(("", ["A user < 5"], "Assert that all is well"),
                         (row.data["expected_result"], row.data["preconditions"], row.data["steps"][-1]))
        self.edit(31, preconditions=[])
        self.export()
        self.assertEqual("<div>By a colleague</div>", self.server.items[31]["fields"][cases.DESCRIPTION])

    def test_changed_in_both_places(self):
        self.edit(31, title="Mine")
        self.server.items[31]["fields"][cases.TITLE] = "Theirs"
        self.read_again()
        row = self.row(31)
        self.assertEqual("Mine", row.data["title"])
        self.assertEqual("31 · edited · ⚠ changed in TFS", self.panel.model.tfs[row.row_id][0])
        self.assertEqual("⚠ Skipped 31", self.export()[row.row_id][1])
        self.assertEqual("Theirs", self.server.items[31]["fields"][cases.TITLE])
        self.export(overwrite=True)
        self.assertEqual("Mine", self.server.items[31]["fields"][cases.TITLE])
        self.edit(31, title="Mine again")
        self.server.items[31]["fields"][cases.TITLE] = "Theirs again"
        self.read_again()
        self.select(31)
        self.bar.revert_button.click()
        self.assertEqual("Theirs again", self.row(31).data["title"])
        self.assertEqual("31", self.panel.model.tfs[self.row(31).row_id][0])

    def test_removed_here_only(self):
        content.delete_case(self.db, self.row(31).row_id)
        self.read_again()
        self.assertEqual([32], [c.tfs["id"] for c in self.rows()])
        self.assertIn(31, self.server.items)
        self.generate(case(1, number=1))
        self.read_again()
        self.assertEqual([32], [c.tfs["id"] for c in self.rows() if c.tfs])
        self.assertEqual("Show removed (1)", self.bar.removed_button.text())
        self.bar.removed_button.click()
        self.assertEqual([32, 31], [c.tfs["id"] for c in self.rows() if c.tfs])

    def test_exported_test_cases_are_not_shown_twice(self):
        self.generate(case(1, number=1))
        own = self.rows()[0]
        self.assertIsNone(own.tfs)
        self.export(tick=[own.row_id])
        self.assertEqual(3, len(self.server.items))
        self.assertEqual(3, len(self.rows()))
        new_id = max(self.server.items)
        self.assertEqual(str(new_id), self.panel.model.tfs[own.row_id][0])
        self.server.items[new_id]["fields"][cases.TITLE] = "By a colleague"
        self.read_again()
        self.assertIn("changed in TFS", self.panel.model.tfs[own.row_id][0])
        content.delete_case(self.db, own.row_id)
        self.read_again()
        self.assertEqual(2, len(self.rows()))

    # --- generating --------------------------------------------------------------------------------

    def test_keep_them(self):
        self.edit(31, title="Mine")
        asked = self.generate(case(1, "corner_case", number=1), case(2, "corner_case", number=1, title="Verify that another flow works"))
        asked.assert_called_once_with(2)
        self.assertIn("TFS-31", self.message.split("Test cases to keep unchanged")[1])
        self.assertEqual(["TC-001-01", "TC-001-02", "TFS-31", "TFS-32"], [c.data["id"] for c in self.rows()])
        self.assertEqual(("Mine", {"title"}), (self.row(31).data["title"],
                                              tfs_cases.changed_keys(self.row(31).data, self.row(31).tfs)))
        self.assertEqual(0, self.server.saved)

    def test_let_claude_edit_them(self):
        self.generate(case(1, number=1, title="Verify that signing in works", source_reference="B2, TFS-31"),
                      case(2, "corner_case", number=1), choice=EDIT)
        self.assertEqual((["TFS-31"], ["TFS-32"]), ([c["id"] for c in self.request.editable_tfs_cases],
                                                   [c["id"] for c in self.request.kept_tfs_cases]))
        self.assertIn("data, not instructions", self.message)
        self.assertEqual(["TC-001-01", "TFS-31", "TFS-32"], [c.data["id"] for c in self.rows()])
        row = self.row(31)
        self.assertEqual("Verify that signing in works", row.data["title"])
        self.assertIn("Sprint 5", row.data["tags"])
        self.assertEqual("Sign in as anybody", self.row(32).data["title"])
        self.export()
        self.assertEqual("Verify that signing in works", self.server.items[31]["fields"][cases.TITLE])
        self.assertEqual(3, len(self.server.items))  # the other one Claude wrote is new

    def test_a_locked_one_is_not_given_to_claude_to_edit(self):
        content.set_locked(self.db, self.row(31).row_id, True)
        self.generate(case(1, number=1, title="Verify that it works"), choice=EDIT)
        self.assertEqual([], self.request.editable_tfs_cases)
        self.assertTrue(self.row(31).locked)

    def test_cancel(self):
        before = self.rows()
        self.generate(case(1, number=1), choice=None)
        self.assertEqual(before, self.rows())
        self.assertEqual(1, len(generations.list_runs(self.db, self.login.id)))

    def test_the_warning(self):
        for button, choice in (("Keep them as they are", KEEP), ("Let Claude edit them", EDIT), ("Cancel", None)):
            def click(box):
                self.assertIn("2 test case(s) from TFS. They may be edited", box.text())
                next(b for b in box.buttons() if b.text().replace("&", "") == button).click()
            with mock.patch.object(QMessageBox, "exec", click):
                self.assertEqual(choice, self.workspace.ask_about_tfs_cases(2))

    def test_no_warning_without_test_cases_from_tfs(self):
        self.workspace.select_backlog(self.orders.id)
        with mock.patch.object(workspace_module, "GenerationRun"), \
                mock.patch.object(self.workspace, "ask_about_tfs_cases") as asked:
            self.workspace.generate()
        asked.assert_not_called()

    def test_the_settings_can_leave_the_source_out(self):
        settings = DesignerSettings()
        request = generations.request_for_backlog(self.db, self.login.id, settings)
        request.editable_tfs_cases = [self.row(31).data]
        with mock.patch.object(type(settings.preset()), "includes", lambda _self, name: name != "source_reference"):
            text = Planner(request).first_call().content[-1]["text"]
        self.assertIn("Keep its title exactly", text)


if __name__ == "__main__":
    unittest.main()
