"""Projects whose rules require more than the app fills in, as the user's own TFS does. A fake server stands in."""

import unittest
import unittest.mock

try:
    from fake_tfs import PROJECT, TOKEN, FakeTfs
    from qt_app import app
    from test_tfs_bug_export import AREA, ExportCase
    from test_tfs_export import DialogTests as CaseDialogs
except ImportError:  # run as tests.<module>
    from tests.fake_tfs import PROJECT, TOKEN, FakeTfs
    from tests.qt_app import app
    from tests.test_tfs_bug_export import AREA, ExportCase
    from tests.test_tfs_export import DialogTests as CaseDialogs

from PySide6.QtCore import Qt

from wta.db import tfs as store
from wta.db.models import ScenarioKind
from wta.designer.tfs_export_dialog import ExportGroup, TfsExportDialog
from wta.tfs import cases, check
from wta.tfs.client import TfsClient
from wta.tfs.required import RequiredField, missing, value_of
from wta.tfs_bug_export_dialog import TfsBugExportDialog

WORK = "Microsoft.VSTS.Scheduling.RemainingWork"
BUG_RULES = {WORK: ("Remaining Work", "double", []), "Custom.Module": ("Module", "string", ["Sales", "Stock"]),
             "Custom.Root": ("Root Cause", "string", []), "Custom.Seen": ("Seen by customer", "boolean", []),
             "Custom.Due": ("Due", "dateTime", [])}
CASE_RULES = {"Custom.TestType": ("Test Type", "string", ["Functional", "UI"])}


def fill(box, texts):
    for ref, text in texts.items():
        widget = box.inputs[ref]
        (widget.setCurrentText if hasattr(widget, "setCurrentText") else widget.setText)(text)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeTfs()
        self.addCleanup(self.server.close)
        self.server.required = {"Bug": dict(BUG_RULES), "Test Case": CASE_RULES}
        self.client = TfsClient(self.server.url, PROJECT, TOKEN)

    def test_every_missing_field_is_found(self):
        for lists_rules in (False, True):
            self.server.lists_rules = lists_rules
            found, refusal = missing(self.client, "Bug", {"System.Title": "x"})
            self.assertIsNone(refusal)
            self.assertEqual(list(BUG_RULES), [f.ref for f in found])
            self.assertEqual(("Module", "string", ("Sales", "Stock")), (found[1].name, found[1].type, found[1].values))
            self.assertEqual(("Yes", "No"), found[3].values)
        self.assertEqual((0, {}), (self.server.saved, self.server.items))  # only asked

    def test_nothing_extra_for_an_ordinary_project(self):
        self.server.required = {}
        self.assertEqual(([], None), missing(self.client, "Bug", {"System.Title": "x"}))
        self.assertEqual(1, len(self.server.requests))

    def test_a_value_that_is_not_accepted_is_named(self):
        good = {WORK: 1, "Custom.Module": "Gone", "Custom.Root": "x", "Custom.Seen": True, "Custom.Due": "2026-01-01"}
        self.assertEqual(["Custom.Module"], [f.ref for f in missing(self.client, "Bug", good)[0]])

    def test_a_rule_that_cannot_be_satisfied(self):
        self.server.required["Bug"]["Custom.Odd"] = ("Odd", "string", ["never"])
        with unittest.mock.patch("wta.tfs.required._trial", return_value="?"):
            found, refusal = missing(self.client, "Bug", {"System.Title": "x"})
        self.assertTrue(found)
        self.assertIn("Rule Error", str(refusal))

    def test_values(self):
        def field(kind):
            return RequiredField("r", "Field", kind)
        self.assertEqual((3, 1.5, True, "2026-02-01", "a"), (
            value_of(field("integer"), "3"), value_of(field("double"), " 1.5"), value_of(field("boolean"), "Yes"),
            value_of(field("dateTime"), "2026-02-01"), value_of(field("string"), " a ")))
        for kind, text in (("integer", "1.5"), ("double", "x"), ("dateTime", "1/2/2026"), ("string", " ")):
            with self.subTest(kind), self.assertRaisesRegex(ValueError, "Field needs"):
                value_of(field(kind), text)

    def test_connection_check_says_what_will_be_asked(self):
        details = {}
        report = check.run_checks(self.client, None, lambda name, ok, detail: details.update({name: (ok, detail)}))
        self.assertEqual((True, "the export will ask for Test Type"), details["May create a test case"])
        self.assertIn("Remaining Work", details["May create a bug"][1])
        self.assertEqual("Test Type", report["May create a test case"]["result"]["required"][0]["name"])
        self.assertEqual(0, self.server.saved)


GOOD = {WORK: "0", "Custom.Module": "Stock", "Custom.Root": "Unknown", "Custom.Seen": "No", "Custom.Due": "2026-12-31"}


class BugDialogTests(ExportCase):
    def setUp(self):
        super().setUp()
        self.server.required = {"Bug": dict(BUG_RULES)}

    def dialog(self):
        dialog = TfsBugExportDialog(self.db, self.session.id, ScenarioKind.SCENARIO, 1, None, self.vault)
        self.addCleanup(dialog.deleteLater)
        self.wait(lambda: not dialog.busy)
        return dialog

    def run_export(self, dialog):
        dialog.export_button.click()
        self.wait(lambda: not dialog.busy)

    def test_fill_in_export_and_remember(self):
        dialog = self.dialog()
        self.assertFalse(dialog.required.isHidden())
        self.assertFalse(dialog.export_button.isEnabled())
        self.assertIn("Remaining Work needs a number", dialog.export_button.toolTip())
        fill(dialog.required, GOOD)
        dialog.area.setCurrentText(AREA)
        self.assertTrue(dialog.export_button.isEnabled())
        self.run_export(dialog)
        self.assertIn("1 created", dialog.message.text())
        (item,) = self.server.items.values()
        self.assertEqual((0.0, "Stock", False), tuple(item["fields"][r] for r in (WORK, "Custom.Module", "Custom.Seen")))

        dialog = self.dialog()
        self.assertEqual(GOOD, dialog.required.texts())
        item["fields"]["Custom.Module"] = "Sales"  # changed by a colleague
        dialog._items[self.step.id].setCheckState(0, Qt.CheckState.Checked)
        self.run_export(dialog)
        self.assertEqual("Sales", item["fields"]["Custom.Module"])
        store.save(self.db, store.ConnectionInput(self.server.url, "Other"))
        self.assertEqual({}, store.field_values(store.load(self.db), "bug"))

    def test_a_rule_that_appears_later_is_asked_for(self):
        dialog = self.dialog()
        fill(dialog.required, GOOD)
        self.server.required["Bug"]["Custom.Late"] = ("Found in build", "string", [])
        self.run_export(dialog)
        self.assertEqual({}, self.server.items)
        self.assertIn("Found in build", dialog.message.text())
        self.assertEqual([self.step.id], dialog.ticked())
        self.assertFalse(dialog.export_button.isEnabled())
        fill(dialog.required, {"Custom.Late": "1.0"})
        self.run_export(dialog)
        self.assertEqual(1, len(self.server.items))

    def test_an_ordinary_project_shows_nothing(self):
        self.server.required = {}
        self.assertTrue(self.dialog().required.isHidden())


class CaseDialogTests(CaseDialogs):
    """Runs the test case export's own dialog tests too, now in a project with a required field that is filled in."""

    def setUp(self):
        super().setUp()
        self.server.required = {"Test Case": CASE_RULES}
        store.remember_field_values(self.db, "case", {"Custom.TestType": "UI"})

    def test_required_field(self):
        store.remember_field_values(self.db, "case", {"Custom.TestType": "Gone"})  # no longer an allowed value
        from wta.db import designer_content as content
        rows = content.current_cases(self.db, self.orders.id)
        dialog = TfsExportDialog(self.bar, [ExportGroup("#1 Login", self.login.id, self.bar.links[self.login.id], rows)],
                                 self.login.id)
        self.addCleanup(dialog.deleteLater)
        self.wait(dialog.area.isEnabled)
        self.assertFalse(dialog.export_button.isEnabled())
        fill(dialog.required, {"Custom.TestType": "Functional"})
        dialog.export_button.click()
        self.wait(lambda: not dialog.running)
        made = [i for i in self.server.items.values() if i["fields"]["System.WorkItemType"] == "Test Case"]
        self.assertEqual({"Functional"}, {i["fields"]["Custom.TestType"] for i in made})
        self.assertEqual(len(rows), len(made))
        self.assertTrue(all(r.status == cases.CREATED for r in dialog.results))


del CaseDialogs, ExportCase  # imported only as bases; unittest would run them here again

if __name__ == "__main__":
    unittest.main()