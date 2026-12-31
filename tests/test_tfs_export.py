"""M3 of the TFS connection: designer test cases become Test Case work items. A fake server stands in for TFS."""

import time
import unittest
from dataclasses import replace
from unittest import mock
from xml.etree import ElementTree

try:
    from fake_tfs import PROJECT, TOKEN, FakeTfs
    from qt_app import app
    from test_designer_generation import case
    from test_designer_workspace import Fixture
    from test_tfs_connection import MemoryVault
except ImportError:  # run as tests.<module>
    from tests.fake_tfs import PROJECT, TOKEN, FakeTfs
    from tests.qt_app import app
    from tests.test_designer_generation import case
    from tests.test_designer_workspace import Fixture
    from tests.test_tfs_connection import MemoryVault

from PySide6.QtCore import Qt
from sqlalchemy import select

from wta.db import designer_content as content
from wta.db import tfs as store
from wta.db import workbooks as wb
from wta.db.designer_models import DesignerTestCase, ExportLog
from wta.designer import workspace as workspace_module
from wta.designer.tfs_export_dialog import ExportGroup, TfsExportDialog
from wta.designer.workspace import DesignerWorkspace
from wta.tfs import cases
from wta.tfs.client import TfsClient, TfsError
from wta.tfs.required import named_field
from wta.tfs.results import split_results

AREA, SPRINT = f"{PROJECT}\\Orders", f"{PROJECT}\\Sprint 1"
CASE = {"id": "TC-016-01", "title": "Verify that an invoice is made", "priority": "High", "tags": ["smoke", "regression"],
        "preconditions": ["An order & a customer exist"], "source_reference": "D4",
        "steps": ["Open the order.", "Click \"Invoice\".", "Assert that the total is < 100.", "Assert that it is saved.",
                  "Close it."], "expected_result": "The invoice exists."}


class FieldTests(unittest.TestCase):
    def test_every_expected_result_is_a_step_of_its_own(self):
        self.assertEqual([("Open the order.", ""), ("Click \"Invoice\".", ""), ("", "The total is < 100."),
                          ("", "It is saved."), ("Close it.", ""), ("", "The invoice exists.")],
                         cases.action_steps(CASE))
        self.assertEqual([("", "It opens.")], cases.action_steps({"steps": ["Assert that it opens."]}))
        self.assertEqual([("Save.", ""), ("", "Saved."), ("", "Listed"), ("", "Done")], cases.action_steps(
            {"steps": [{"action": "Save.", "expected": "Saved.\nListed"}], "expected_result": "Done"}))
        self.assertEqual([("", "Done")], cases.action_steps({"steps": [], "expected_result": "Done"}))
        self.assertEqual(("Close it.", ""), cases.action_steps(CASE, cases.DEFAULT_COLUMNS - {"expected_result"})[-1])

    def test_the_final_result_is_not_sent_twice(self):
        steps = ["Save.", "Assert that the order is saved."]
        self.assertEqual([("Save.", ""), ("", "The order is saved."), ("", "It is listed")], cases.action_steps(
            {"steps": steps, "expected_result": "The order is saved\nIt is listed"}))
        self.assertEqual(4, len(cases.action_steps(  # the same check after another action is a check of its own
            {"steps": [*steps, "Close."], "expected_result": "The order is saved"})))

    def test_splitting(self):
        for text, expected in {
            "1. Saved\n2) Listed\n- Third\n\n• Fourth": ["Saved", "Listed", "Third", "Fourth"],
            "The order is saved. A message appears; The form closes": ["The order is saved.", "A message appears",
                                                                      "The form closes"],
            "Total is 1.5, tax and net are shown": ["Total is 1.5, tax and net are shown"],
            "A total (e.g. Net) is shown, e.g. The net": ["A total (e.g. Net) is shown, e.g. The net"],
            "“Saved. Continue?” appears. It closes": ["“Saved. Continue?” appears.", "It closes"],
            'The text "Saved. Continue?" appears': ['The text "Saved. Continue?" appears'],
            "The form shows:\n- Name\n- Date\nIt is empty": ["The form shows: Name", "The form shows: Date",
                                                             "It is empty"],
            "تم حفظ الطلب. تظهر رسالة؛ يغلق النموذج": ["تم حفظ الطلب.", "تظهر رسالة", "يغلق النموذج"],
            "2026-12-31 is shown": ["2026-12-31 is shown"], "-5 is refused": ["-5 is refused"], " \n": [],
        }.items():
            with self.subTest(text):
                self.assertEqual(expected, split_results(text))

    def test_steps_xml(self):
        root = ElementTree.fromstring(cases.steps_xml(cases.action_steps(CASE)))
        self.assertEqual(("0", "7"), (root.get("id"), root.get("last")))
        self.assertEqual([("2", "ActionStep"), ("3", "ActionStep"), ("4", "ValidateStep"), ("5", "ValidateStep"),
                          ("6", "ActionStep"), ("7", "ValidateStep")], [(s.get("id"), s.get("type")) for s in root])
        self.assertEqual(["<P></P>", "<P>The total is &lt; 100.</P>"],
                         [p.text for p in root[2].findall("parameterizedString")])
        ElementTree.fromstring(cases.steps_xml([("a\x0bb ]]> <script>", "ü")]))  # still valid XML

    def test_columns(self):
        data = {**CASE, "type": "happy_path", "basis": "specified"}
        everything = cases.case_fields(data, frozenset(cases.COLUMNS))
        self.assertTrue(everything[cases.DESCRIPTION].endswith(
            "<p>Test case: TC-016-01 · Source: D4 · Type: happy path · Basis: specified</p>"))
        self.assertNotIn("Type", cases.case_fields(data)[cases.DESCRIPTION])
        self.assertEqual({cases.TITLE, cases.STEPS}, set(cases.case_fields(data, frozenset())))

    def test_parts_of_the_description_that_are_not_sent_are_kept(self):
        old = cases.case_fields({**CASE, "source_reference": "Book · Sheet · #4"})[cases.DESCRIPTION]
        columns = frozenset({"id"})
        new = cases.case_fields({**CASE, "id": "TC-2"}, columns)[cases.DESCRIPTION]
        self.assertEqual("<p>Test case: TC-2</p>", new)
        self.assertEqual(old.replace("TC-016-01", "TC-2"), cases.keep_unsent(new, old, columns))
        self.assertEqual(new, cases.keep_unsent(new, "<div>Something else</div>", columns))

    def test_fields(self):
        fields = cases.case_fields(CASE)
        self.assertEqual(("Verify that an invoice is made", 1, "smoke; regression"),
                         (fields[cases.TITLE], fields[cases.PRIORITY], fields[cases.TAGS]))
        self.assertIn("<li>An order &amp; a customer exist</li>", fields[cases.DESCRIPTION])
        self.assertIn("TC-016-01", fields[cases.DESCRIPTION])
        plain = cases.case_fields({"title": "x " * 300, "priority": "odd", "steps": ["Go."]})
        self.assertLessEqual(len(plain[cases.TITLE]), 255)
        self.assertNotIn(cases.PRIORITY, plain)
        self.assertNotIn(cases.TAGS, plain)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeTfs()
        self.addCleanup(self.server.close)
        self.client = TfsClient(self.server.url, PROJECT, TOKEN)
        self.item = cases.CaseItem(1, 1, cases.case_fields(CASE))

    def export(self, *items, overwrite=False, claimed=(), stopped=lambda: False):
        results = []
        self.stopped = cases.export_all(self.client, list(items), AREA, SPRINT, overwrite, set(claimed), results.append,
                                        stopped)
        return results

    def again(self, result, item=None, **changes):
        """The same test case at the next export, as the database remembers it."""
        item = item or self.item
        return replace(item, tfs_id=result.tfs_id, old_parent_id=item.parent_id, sent=result.sent, seen=result.seen,
                       **changes)

    def renamed(self, title):
        return cases.case_fields({**CASE, "title": title})

    def test_an_unticked_column_stays_as_it_is_in_tfs(self):
        [made] = self.export(self.item)
        before = dict(self.server.items[made.tfs_id]["fields"])
        columns = frozenset()
        fields = cases.case_fields({**CASE, "title": "Renamed", "priority": "Low", "tags": ["new"]}, columns)
        [result] = self.export(self.again(made, fields=fields, columns=columns))
        after = self.server.items[made.tfs_id]["fields"]
        self.assertEqual((cases.UPDATED, "Renamed"), (result.status, after[cases.TITLE]))
        for name in (cases.PRIORITY, cases.TAGS, cases.DESCRIPTION):
            self.assertEqual(before[name], after[name])
        self.assertEqual(cases.UNCHANGED, self.export(self.again(result, fields=fields, columns=columns))[0].status)

    def test_the_project_field(self):
        def find():
            return named_field(self.client, "Test Case", "Project", {cases.TITLE: "x"})
        self.assertIsNone(find())
        field = {"referenceName": "Custom.Project", "name": "Project", "allowedValues": ["Shop", "Stock"]}
        self.server.form_fields = {"Test Case": [field]}
        self.assertEqual(("Custom.Project", ("Shop", "Stock"), ""), (find().ref, find().values, find().default))
        self.server.rule_defaults = {"Custom.Project": "Stock"}
        self.assertEqual("Stock", find().default)
        field["defaultValue"] = "Shop"
        self.assertEqual("Shop", find().default)
        self.assertEqual(0, self.server.saved)

    def test_paths(self):
        self.assertEqual(([PROJECT, AREA], [PROJECT, SPRINT]), cases.paths(self.client))

    def test_create_with_a_link_to_the_backlog_item(self):
        [result] = self.export(self.item)
        self.assertEqual((cases.CREATED, ""), (result.status, self.stopped))
        made = self.server.items[result.tfs_id]
        self.assertEqual(("Test Case", AREA, SPRINT), tuple(made["fields"][f"System.{n}"] for n in (
            "WorkItemType", "AreaPath", "IterationPath")))
        self.assertEqual([{"rel": "Microsoft.VSTS.Common.TestedBy-Reverse",
                           "url": f"{self.server.url}/_apis/wit/workItems/1"}], made["relations"])

    def test_exporting_again_updates_instead_of_duplicating(self):
        [first] = self.export(self.item)
        saved = self.server.saved
        [same] = self.export(self.again(first), claimed=[first.tfs_id])
        self.assertEqual((cases.UNCHANGED, saved), (same.status, self.server.saved))
        self.server.items[first.tfs_id]["fields"] |= {"System.Tags": "smoke; from-tfs", "System.AreaPath": PROJECT}
        [changed] = self.export(self.again(first, fields=self.renamed("New title")), claimed=[first.tfs_id])
        self.assertEqual((cases.UPDATED, first.tfs_id, 1), (changed.status, changed.tfs_id, len(self.server.items)))
        fields = self.server.items[first.tfs_id]["fields"]
        self.assertEqual("New title", fields[cases.TITLE])
        self.assertEqual("smoke; from-tfs; regression", fields[cases.TAGS])  # tags added in TFS stay
        self.assertEqual(PROJECT, fields["System.AreaPath"])  # moved in TFS: left there

    def test_a_change_made_in_tfs_is_not_overwritten_silently(self):
        [first] = self.export(self.item)
        self.server.items[first.tfs_id]["fields"][cases.TITLE] = "Edited in TFS"
        item = self.again(first, fields=self.renamed("Edited here"))
        [result] = self.export(item, claimed=[first.tfs_id])
        self.assertEqual(cases.CONFLICT, result.status)
        self.assertEqual("Edited in TFS", self.server.items[first.tfs_id]["fields"][cases.TITLE])
        [result] = self.export(item, claimed=[first.tfs_id], overwrite=True)
        self.assertEqual(cases.UPDATED, result.status)
        self.assertEqual("Edited here", self.server.items[first.tfs_id]["fields"][cases.TITLE])

    def test_a_test_case_somebody_else_exported_is_found_by_its_title(self):
        [theirs] = self.export(self.item)
        [result] = self.export(replace(self.item, row_id=2))
        self.assertEqual((cases.CONFLICT, theirs.tfs_id, 1), (result.status, result.tfs_id, len(self.server.items)))

    def test_two_test_cases_with_the_same_title_stay_two(self):
        twin = replace(self.item, row_id=2)
        first, second = self.export(self.item, twin, overwrite=True)
        self.assertEqual([cases.CREATED] * 2, [first.status, second.status])
        [third] = self.export(replace(self.item, row_id=3), overwrite=True, claimed=[first.tfs_id, second.tfs_id])
        self.assertEqual((cases.CREATED, 3), (third.status, len(self.server.items)))

    def test_a_corrected_backlog_id_moves_the_link(self):
        [first] = self.export(self.item)
        [moved] = self.export(self.again(first, parent_id=10), claimed=[first.tfs_id])
        self.assertEqual(cases.UPDATED, moved.status)
        self.assertEqual([f"{self.server.url}/_apis/wit/workItems/10"],
                         [r["url"] for r in self.server.items[first.tfs_id]["relations"]])

    def test_one_deleted_in_tfs_is_made_again(self):
        [first] = self.export(self.item)
        kept = self.server.items.pop(first.tfs_id)
        self.server.items[1500] = {**kept, "relations": []}
        [second] = self.export(self.again(first), claimed=[first.tfs_id])
        self.assertEqual(cases.CREATED, second.status)
        self.assertNotEqual(first.tfs_id, second.tfs_id)
        self.assertIn("no longer in TFS", second.message)

    def test_one_refused_test_case_does_not_stop_the_rest(self):
        bad = replace(self.item, row_id=2, fields={**self.item.fields, cases.TITLE: ""})
        refused, made = self.export(bad, self.item)
        self.assertEqual((cases.FAILED, cases.CREATED), (refused.status, made.status))
        self.assertIn("cannot be empty", refused.message)

    def test_a_lost_connection_or_a_stop_ends_the_export(self):
        with mock.patch.object(cases, "export_case", side_effect=TfsError(0, "Gone.")) as tried:
            results = self.export(self.item, replace(self.item, row_id=2))
        self.assertEqual((1, 1), (len(results), tried.call_count))
        self.assertIn("not exported", self.stopped)
        self.assertEqual([], self.export(self.item, stopped=lambda: True))
        self.assertIn("Stopped", self.stopped)


class DialogTests(Fixture):
    """Backlog 1 “Login” fits its item in TFS; 7 is a bug there."""

    def setUp(self):
        super().setUp()
        for sheet in self.view.sheets:
            wb.apply_mapping(self.db, sheet.id, replace(sheet.mapping, tfs_id_col=sheet.mapping.number_col))
        self.login = self.main.backlogs[0]
        self.generate_saved(self.orders, case(1), case(2, "corner_case"))
        self.server = FakeTfs()
        self.workspace = DesignerWorkspace(self.db, self.dir)
        self.workspace.tfs_links.vault = MemoryVault()
        self.workspace.tfs_links.vault.save(self.server.url, TOKEN)
        store.save(self.db, store.ConnectionInput(self.server.url, PROJECT, api_version="7.0"))
        self.workspace.set_workbook(self.view.id, "Backlogs.xlsx")
        self.wait(lambda: not self.workspace.tfs_links.busy)
        self.bar = self.workspace.tfs_links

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

    def dialog(self, selected=()):
        """The test cases of “Orders”, offered under the backlog item that fits."""
        group = ExportGroup("#1 Login", self.login.id, self.bar.links[self.login.id],
                            content.current_cases(self.db, self.orders.id))
        dialog = TfsExportDialog(self.bar, [group], self.login.id, set(selected))
        self.addCleanup(dialog.deleteLater)
        self.wait(dialog.area.isEnabled)
        return dialog

    def export(self, dialog):
        dialog.export_button.click()
        self.wait(lambda: not dialog.running)

    def test_export_and_export_again(self):
        dialog = self.dialog()
        self.assertEqual("Export 2 test cases", dialog.export_button.text())
        dialog.area.setCurrentText("Nowhere")
        self.assertFalse(dialog.export_button.isEnabled())
        dialog.area.setCurrentText(AREA)
        self.assertEqual(0, self.server.saved)
        self.export(dialog)
        self.assertEqual("Result: 2 created.", dialog.message.text())
        self.assertEqual({AREA}, {i["fields"]["System.AreaPath"] for i in self.server.items.values()})
        self.assertEqual([], dialog.ticked())

        again = self.dialog()
        self.assertEqual(AREA, again.area.currentText())  # remembered
        top = again.tree.topLevelItem(0)
        self.assertEqual({f"Update {i}" for i in self.server.items}, {top.child(n).text(2) for n in range(2)})
        self.export(again)
        self.assertEqual("Result: 2 already up to date.", again.message.text())
        self.assertEqual(2, len(self.server.items))

    def test_project_field_of_the_form(self):
        self.assertIsNone(self.dialog().project_input)
        self.server.form_fields = {"Test Case": [{"referenceName": "Custom.Project", "name": "Project",
                                                  "allowedValues": ["Shop", "Stock"], "defaultValue": "Stock"}]}
        dialog = self.dialog()
        self.assertEqual("Stock", dialog.project_input.currentText())
        dialog.project_input.setCurrentText("Shop")
        self.export(dialog)
        self.assertEqual({"Shop"}, {i["fields"]["Custom.Project"] for i in self.server.items.values()})
        with self.db.Session.begin() as orm:  # changed in the app, so the next export updates it
            row = orm.scalars(select(DesignerTestCase)).first()
            row.data = {**row.data, "expected_result": "Something else"}
        again = self.dialog()
        self.assertEqual("Stock", again.project_input.currentText())  # the default of TFS comes first
        self.export(again)
        self.assertEqual({"Shop"}, {i["fields"]["Custom.Project"] for i in self.server.items.values()})
        del self.server.form_fields["Test Case"][0]["defaultValue"]
        self.assertEqual("Stock", self.dialog().project_input.currentText())  # chosen last

    def test_a_required_project_field_is_asked_for_once(self):
        rules = {**self.server.required.get("Test Case", {}), "Custom.Project": ("Project", "string", ["Shop"])}
        self.server.required = {"Test Case": rules}
        dialog = self.dialog()
        self.assertNotIn("Custom.Project", dialog.required.inputs)
        self.assertFalse(dialog.export_button.isEnabled())
        self.assertIn("Project", dialog.export_button.toolTip())
        dialog.project_input.setCurrentText("Shop")
        self.export(dialog)
        self.assertEqual("Result: 2 created.", dialog.message.text())

    def test_columns_and_preview(self):
        dialog = self.dialog()
        self.assertEqual(0, dialog.preview.rowCount())
        dialog.tree.setCurrentItem(dialog.tree.topLevelItem(0).child(0))
        rows = dialog.preview.rowCount()
        self.assertEqual(("", True), (dialog.preview.item(rows - 1, 0).text(),
                                      bool(dialog.preview.item(rows - 1, 1).text())))
        dialog.column_boxes["priority"].setChecked(False)
        dialog.column_boxes["type"].setChecked(True)
        self.export(dialog)
        made = next(iter(self.server.items.values()))["fields"]
        self.assertNotIn(cases.PRIORITY, made)
        self.assertIn("Type: happy path", made[cases.DESCRIPTION])
        again = self.dialog()  # remembered
        self.assertEqual((False, True), (again.column_boxes["priority"].isChecked(),
                                         again.column_boxes["type"].isChecked()))
        self.export(again)
        self.assertEqual("Result: 2 already up to date.", again.message.text())

    def test_generating_again_updates_the_test_case_with_the_same_title(self):
        self.export(self.dialog())
        self.generate_saved(self.orders, case(1), case(2, "corner_case", title="Verify that something new works"))
        dialog = self.dialog()
        texts = [dialog.tree.topLevelItem(0).child(n).text(2) for n in range(2)]
        self.assertTrue(texts[0].startswith("Update"))
        self.assertEqual("New", texts[1])
        self.export(dialog)
        self.assertEqual(3, len(self.server.items))

    def test_only_the_selected_test_cases_start_ticked(self):
        row = content.current_cases(self.db, self.orders.id)[1].row_id
        self.assertEqual([row], self.dialog([row]).ticked())

    def test_from_the_workspace(self):
        self.assertFalse(self.workspace.tfs_export_button.isHidden())
        self.workspace.select_backlog(self.orders.id)
        shown = []

        def run(dialog):
            self.wait(dialog.area.isEnabled)
            shown.append((dialog.ticked(), dialog.tree.topLevelItem(0).text(2)))
            dialog.tree.topLevelItem(0).child(0).setCheckState(0, Qt.CheckState.Checked)
            self.export(dialog)

        with mock.patch.object(workspace_module.TfsExportDialog, "exec", run):
            self.workspace.tfs_export_button.click()
        self.assertEqual([([], "⚠ check 7")], shown)  # it is a bug in TFS: nothing is ticked for the user
        self.assertEqual(1, len(self.server.items))
        with self.db.Session() as orm:
            self.assertEqual("tfs", orm.scalars(select(ExportLog)).one().format)

    def test_a_backlog_without_an_item_cannot_be_exported(self):
        group = ExportGroup("BL-7", self.extra.backlogs[0].id, self.bar.links[self.extra.backlogs[0].id],
                            content.current_cases(self.db, self.orders.id))
        dialog = TfsExportDialog(self.bar, [group], self.extra.backlogs[0].id)
        self.addCleanup(dialog.deleteLater)
        self.wait(dialog.area.isEnabled)
        self.assertEqual("⚠ no backlog item in TFS", dialog.tree.topLevelItem(0).text(2))
        self.assertFalse(dialog.export_button.isEnabled())


if __name__ == "__main__":
    unittest.main()
