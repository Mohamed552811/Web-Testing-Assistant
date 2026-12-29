"""M5 of the TFS connection: bugs found in runs become Bug work items. A fake server stands in for TFS."""

import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

try:
    from fake_tfs import PROJECT
    from test_designer_generation import case
    from test_designer_workspace import Fixture as Designer
    from test_tfs_bugs import PNG, AppCase
except ImportError:  # run as tests.<module>
    from tests.fake_tfs import PROJECT
    from tests.test_designer_generation import case
    from tests.test_designer_workspace import Fixture as Designer
    from tests.test_tfs_bugs import PNG, AppCase

from PySide6.QtCore import Qt

from wta.db import designer_content as content
from wta.db import library, store as sessions
from wta.db import scenarios as sc
from wta.db import tfs as store
from wta.db import tfs_bug_exports as exports
from wta.db.models import Bug, CaptureLog, Scenario, ScenarioKind, Screenshot, StepStatus
from wta.db.tfs_models import TfsBug, TfsTestCase
from wta.scenario_tab import ScenarioTab
from wta.tfs import bug_export, bugs, cases
from wta.tfs_bug_export_dialog import TfsBugExportDialog

AREA, SPRINT = f"{PROJECT}\\Orders", f"{PROJECT}\\Sprint 1"


class ExportCase(AppCase):
    def setUp(self):
        super().setUp()
        self.server.items.clear()
        self.step = self.add_bug(self.scenario.id, "Pay fails")

    def add_bug(self, scenario_id, title, final=StepStatus.FAIL, shot=True):
        step = sc.add_step(self.db, scenario_id, sc.StepInput(action="Click Pay", status=StepStatus.FAIL))
        with self.db.Session.begin() as orm:
            orm.add(self.bug_row(step.id, title))
            orm.add(CaptureLog(step_id=step.id, page_url="https://app.example/pay"))
            if shot:
                path = Path(self.tmp.name) / f"{step.id}.png"
                path.write_bytes(PNG + bytes([step.id]))
                orm.add(Screenshot(step_id=step.id, file_path=str(path)))
        if final == StepStatus.FAIL:
            sc.approve_step(self.db, step.id)
        elif final is not None:
            sc.override_step(self.db, step.id, final)
        return step

    @staticmethod
    def bug_row(step_id, title):
        return Bug(step_id=step_id, title=title, severity="2 - High", priority=1, repro_steps="1. Open <pay>\n2. Pay",
                   expected="It is paid", actual="Error 500", report_text="The API answers 500.")

    def rerun(self, step_id, title):
        """What a re-run does: the bug is written again, the step stays."""
        with self.db.Session.begin() as orm:
            orm.query(Bug).filter(Bug.step_id == step_id).delete()
            orm.add(self.bug_row(step_id, title))

    def candidates(self, kind=ScenarioKind.SCENARIO):
        return exports.candidates(self.db, self.session.id, kind, store.load(self.db))

    def export(self, overwrite=False, **changes):
        """Export every bug, as the dialog does."""
        connection = store.load(self.db)
        found = {c.item.step_id: c for c in self.candidates()}
        results = []
        bug_export.export_all(self.client, bug_export.target(self.client), [replace(c.item, **changes) for c in
                              found.values()], AREA, SPRINT, overwrite, exports.claimed_ids(self.db, connection),
                              results.append, lambda: False)
        for result in results:
            if result.status in (cases.CREATED, cases.UPDATED, cases.UNCHANGED):
                exports.save_exported(self.db, connection, found[result.step_id], result)
        return results


class FieldTests(ExportCase):
    def test_fields(self):
        (bug,) = self.candidates()
        fields = bug.item.fields
        self.assertEqual(("Pay fails", "2 - High", 1, "WebTestingAssistant"),
                         tuple(fields[n] for n in (cases.TITLE, bugs.SEVERITY, cases.PRIORITY, cases.TAGS)))
        repro = fields[bugs.REPRO_STEPS]
        self.assertIn("1. Open &lt;pay&gt;<br/>2. Pay", repro)
        self.assertIn("https://app.example/pay", repro)
        self.assertIn("The API answers 500.", repro)
        self.assertIn("1280 × 800", fields[bug_export.SYSTEM_INFO])
        self.assertTrue(bug.item.files[0][0].startswith("step-1-"))

    def test_an_exported_bug_can_be_imported_again(self):
        made = bugs.scenario_of(5, self.candidates()[0].item.fields)
        self.assertIn("2. Open <pay>\n3. Pay", made.steps)
        self.assertTrue(made.expected_result.startswith("It is paid\n"))

    def test_passwords_never_leave(self):
        sessions.update_session(self.db, self.session.id, sessions.SessionDetails(
            name="S", target_url="https://app.example", test_account_email="t@app.example",
            test_account_password="Error 500"))
        self.assertNotIn("Error 500", str(self.candidates()[0]))

    def test_only_failures_are_offered(self):
        self.add_bug(self.scenario.id, "Not a bug", final=StepStatus.PASS)
        self.add_bug(self.scenario.id, "Waiting", final=None)
        self.assertEqual([("Pay fails", True), ("Waiting", False)],
                         [(c.text.title, c.reviewed) for c in self.candidates()])
        self.assertEqual([], self.candidates(ScenarioKind.SMOKE))


class ServerTests(ExportCase):
    def test_create_then_unchanged_then_updated(self):
        (made,) = self.export()
        self.assertEqual(cases.CREATED, made.status)
        item = self.server.items[made.tfs_id]
        self.assertEqual((AREA, SPRINT, "Bug"), tuple(item["fields"][n] for n in (
            "System.AreaPath", "System.IterationPath", "System.WorkItemType")))
        self.assertNotIn("System.State", item["fields"])
        self.assertEqual(["AttachedFile"], [r["rel"] for r in item["relations"]])
        saved = self.server.saved
        self.assertEqual(cases.UNCHANGED, self.export()[0].status)
        self.assertEqual(saved, self.server.saved)

        item = self.server.items[made.tfs_id]
        item["fields"] |= {"System.State": "Active", "System.Tags": "urgent; WebTestingAssistant",
                           "System.AreaPath": "Moved"}
        row = self.candidates()[0]
        sc.update_bug(self.db, sc.scenario_steps(self.db, self.scenario.id)[0].bugs[0].id,
                      sc.BugEdit("Pay fails always", "1 - Critical", 1, "Pay"))
        (again,) = self.export()
        fields = self.server.items[made.tfs_id]["fields"]
        self.assertEqual((cases.UPDATED, made.tfs_id), (again.status, again.tfs_id))
        self.assertIn("Active", again.message)
        self.assertEqual(("Pay fails always", "Active", "urgent; WebTestingAssistant", "Moved"), tuple(
            fields[n] for n in ("System.Title", "System.State", "System.Tags", "System.AreaPath")))
        self.assertEqual(1, len(self.server.items[made.tfs_id]["relations"]))  # the same picture only once
        self.assertEqual("Pay fails", row.source_title)
        self.assertEqual("", self.candidates()[0].before)  # an edit is not another bug

    def test_a_rerun_updates_the_same_bug(self):
        (made,) = self.export()
        self.rerun(self.step.id, "Pay  FAILS")
        self.assertEqual((made.tfs_id, ""), (self.candidates()[0].item.tfs_id, self.candidates()[0].before))
        self.rerun(self.step.id, "Logo missing")
        self.assertEqual("Pay fails", self.candidates()[0].before)

    def test_changes_made_in_tfs_are_kept(self):
        (made,) = self.export()
        self.server.items[made.tfs_id]["fields"][bugs.SEVERITY] = "4 - Low"
        (skipped,) = self.export()
        self.assertEqual(cases.CONFLICT, skipped.status)
        self.assertEqual("4 - Low", self.server.items[made.tfs_id]["fields"][bugs.SEVERITY])
        self.assertEqual(cases.UPDATED, self.export(overwrite=True)[0].status)
        self.assertEqual("2 - High", self.server.items[made.tfs_id]["fields"][bugs.SEVERITY])

    def test_a_bug_with_the_same_title_is_not_made_twice(self):
        self.server.items[7000] = {"rev": 1, "relations": [], "fields": {
            "System.WorkItemType": "Bug", "System.Title": "Pay fails"}}
        (skipped,) = self.export()
        self.assertEqual((cases.CONFLICT, 7000), (skipped.status, skipped.tfs_id))
        self.assertEqual(1, len(self.server.items))
        (new,) = self.export(as_new=True)
        self.assertEqual(cases.CREATED, new.status)
        self.assertNotEqual(7000, new.tfs_id)

    def test_two_steps_with_one_title_are_two_bugs(self):
        self.add_bug(self.scenario.id, "Pay fails")
        results = self.export()
        self.assertEqual([cases.CREATED] * 2, [r.status for r in results])
        self.assertEqual(2, len({r.tfs_id for r in results}))

    def test_deleted_in_tfs_is_made_again(self):
        (made,) = self.export()
        del self.server.items[made.tfs_id]
        self.server.items[500] = {"rev": 1, "relations": [], "fields": {"System.WorkItemType": "Task",
                                                                        "System.Title": "x"}}
        (again,) = self.export()
        self.assertEqual(cases.CREATED, again.status)
        self.assertIn("no longer in TFS", again.message)
        self.assertEqual(again.tfs_id, exports.exported_bug(self.db, self.step.id).tfs_id)

    def test_project_without_these_fields(self):
        self.server.bug_fields = [bugs.SEVERITY]
        (made,) = self.export()
        fields = self.server.items[made.tfs_id]["fields"]
        self.assertIn("Open &lt;pay&gt;", fields["System.Description"])
        self.assertFalse({bugs.REPRO_STEPS, cases.PRIORITY, bug_export.SYSTEM_INFO} & set(fields))

    def test_link_to_the_retested_bug(self):
        connection = store.load(self.db)
        with self.db.Session.begin() as orm:
            bug = TfsBug(collection_url=connection.collection_url, project=PROJECT, tfs_id=101)
            orm.add(bug)
            orm.flush()
            orm.get(Scenario, self.scenario.id).tfs_bug_id = bug.id
        self.assertEqual(101, self.candidates()[0].retest_of)
        (made,) = self.export()
        self.assertIn(("System.LinkTypes.Related", "101"), [(r["rel"], r["url"].rsplit("/", 1)[1]) for r in
                                                           self.server.items[made.tfs_id]["relations"]])


class TestCaseLinkTests(Designer):
    """Designer test case, library, scenario, bug: the bug links to the exported test case."""

    def test_chain(self):
        self.generate_saved(self.orders, case(1))
        (row,) = content.current_cases(self.db, self.orders.id)
        connection = store.save(self.db, store.ConnectionInput("http://tfs.test/Main", PROJECT))
        session = sessions.create_session(self.db, sessions.SessionDetails(name="S", target_url="https://app.example"))
        (item,) = library.add_items(self.db, [library.ItemInput(scenario=sc.ScenarioInput("A"),
                                                                designer_case_id=row.row_id)])
        (scenario,) = library.add_to_batch(self.db, session.id, 1, [item.id], ScenarioKind.SCENARIO)
        step = sc.add_step(self.db, scenario.id, sc.StepInput(action="Go", status=StepStatus.FAIL))
        with self.db.Session.begin() as orm:
            orm.add(ExportCase.bug_row(step.id, "Broken"))
        (bug,) = exports.candidates(self.db, session.id, ScenarioKind.SCENARIO, connection)
        self.assertEqual((), bug.item.links)  # its test case is not in TFS yet
        with self.db.Session.begin() as orm:
            orm.add(TfsTestCase(collection_url=connection.collection_url, project=PROJECT, tfs_id=77, parent_tfs_id=1,
                                title="A", case_row_id=row.row_id))
        (bug,) = exports.candidates(self.db, session.id, ScenarioKind.SCENARIO, connection)
        self.assertEqual(((bug_export.TESTED_BY, 77),), bug.item.links)


class DialogTests(ExportCase):
    def dialog(self, step_id=None, batch=1):
        dialog = TfsBugExportDialog(self.db, self.session.id, ScenarioKind.SCENARIO, batch, step_id, self.vault)
        self.addCleanup(dialog.deleteLater)
        self.wait(lambda: not dialog.busy)
        return dialog

    def run_export(self, dialog):
        dialog.export_button.click()
        self.wait(lambda: not dialog.busy)

    def test_reviewed_new_bugs_are_ticked(self):
        other = self.add_bug(self.scenario.id, "Waiting", final=None)
        dialog = self.dialog()
        self.assertEqual([self.step.id], dialog.ticked())
        self.assertTrue(dialog._items[other.id].isHidden())
        self.assertIn("(1)", dialog.unreviewed.text())
        dialog.unreviewed.setChecked(True)
        self.assertFalse(dialog._items[other.id].isHidden())
        self.assertIn("Open <pay>", dialog.preview.toPlainText())
        self.assertEqual([], self.dialog(batch=2).ticked())
        self.assertEqual([other.id], self.dialog(step_id=other.id).ticked())

    def test_export_and_remember_the_area(self):
        dialog = self.dialog()
        dialog.area.setCurrentText(AREA)
        self.run_export(dialog)
        self.assertIn("1 created", dialog.message.text())
        self.assertEqual([], dialog.ticked())
        dialog = self.dialog()
        self.assertEqual(AREA, dialog.area.currentText())
        self.assertEqual([], dialog.ticked())  # an update is the user's choice
        self.assertTrue(dialog._items[self.step.id].text(2).startswith("Update "))
        dialog.area.setCurrentText("nowhere")
        dialog._items[self.step.id].setCheckState(0, Qt.CheckState.Checked)
        self.assertFalse(dialog.export_button.isEnabled())

    def test_another_bug_after_a_rerun_can_be_made_new(self):
        self.run_export(self.dialog())
        first = exports.exported_bug(self.db, self.step.id).tfs_id
        self.rerun(self.step.id, "Logo missing")
        dialog = self.dialog()
        self.assertEqual(f"⚠ Update {first}?", dialog._items[self.step.id].text(2))
        dialog.new_box.click()
        self.assertEqual("New", dialog._items[self.step.id].text(2))
        self.run_export(dialog)
        second = exports.exported_bug(self.db, self.step.id).tfs_id
        self.assertNotEqual(first, second)
        self.assertEqual("Pay fails", self.server.items[first]["fields"]["System.Title"])
        self.assertEqual({first, second}, exports.claimed_ids(self.db, store.load(self.db)))

    def test_conflict_stays_ticked(self):
        self.server.items[7000] = {"rev": 1, "relations": [], "fields": {
            "System.WorkItemType": "Bug", "System.Title": "Pay fails"}}
        dialog = self.dialog()
        self.run_export(dialog)
        self.assertEqual([self.step.id], dialog.ticked())
        self.assertIn("already has a bug with this title (7000)", dialog.message.text())
        self.assertTrue(dialog.new_box.isEnabled())
        self.assertIn("7000", dialog.new_box.text())

    def test_server_gone(self):
        dialog = self.dialog()
        self.server.close()
        self.run_export(dialog)
        self.assertIn("may still have arrived", dialog.message.text())
        self.assertEqual([self.step.id], dialog.ticked())

    def test_nothing_to_export(self):
        sc.override_step(self.db, self.step.id, StepStatus.PASS)
        dialog = self.dialog()
        self.assertEqual({}, dialog.bugs)
        self.assertFalse(dialog.export_button.isEnabled())


class TabTests(ExportCase):
    def setUp(self):
        super().setUp()
        self.tab = ScenarioTab(self.db)
        self.tab.vault = self.vault
        self.addCleanup(self.tab.deleteLater)
        self.tab.set_session(self.session.id)

    def test_bug_panel(self):
        card = self.tab.bug_card
        self.assertFalse(card.export_button.isHidden())
        self.assertTrue(card.tfs_link.isHidden())
        card.title.setText("Pay fails badly")  # not saved yet
        with mock.patch("wta.scenario_tab.TfsBugExportDialog") as dialog:
            dialog.return_value.exec.side_effect = self.export
            card.export_button.click()
        self.assertEqual(self.step.id, dialog.call_args.args[4])
        (item,) = self.server.items.values()
        self.assertEqual("Pay fails badly", item["fields"]["System.Title"])
        self.assertFalse(card.tfs_link.isHidden())
        self.assertIn("/_workitems/edit/", card.tfs_link.text())

    def test_buttons_need_a_connection(self):
        self.assertFalse(self.tab.tfs_export_button.isHidden())
        with mock.patch("wta.scenario_tab.TfsBugExportDialog") as dialog:
            self.tab.tfs_export_button.click()
        self.assertIsNone(dialog.call_args.args[4])
        store.remove(self.db)
        self.tab.load_tfs_connection()
        self.assertTrue(self.tab.tfs_export_button.isHidden())
        self.assertTrue(self.tab.bug_card.export_button.isHidden())


if __name__ == "__main__":
    unittest.main()