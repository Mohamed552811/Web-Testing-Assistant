"""M2 of the TFS connection: the workbook's backlogs linked to their work items. A fake server stands in for TFS."""

import time
import unittest
from dataclasses import replace
from unittest import mock

try:
    from fake_tfs import ITEMS, PROJECT, TOKEN, FakeTfs
    from qt_app import app
    from test_designer_workspace import Fixture
    from test_tfs_connection import MemoryVault
except ImportError:  # run as tests.<module>
    from tests.fake_tfs import ITEMS, PROJECT, TOKEN, FakeTfs
    from tests.qt_app import app
    from tests.test_designer_workspace import Fixture
    from tests.test_tfs_connection import MemoryVault

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QStyleOptionViewItem
from sqlalchemy import select

from wta.db import tfs as store
from wta.db import workbooks as wb
from wta.db.tfs_models import TfsBacklog
from wta.designer import backlog_panel
from wta.designer.tfs_id_dialog import TfsIdDialog
from wta.designer.workspace import ALL_SHEETS, DesignerWorkspace
from wta.tfs.backlogs import Backlog, lookup
from wta.tfs.client import TfsClient, TfsError


class LookupTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeTfs()
        self.addCleanup(self.server.close)
        self.client = TfsClient(self.server.url, PROJECT, TOKEN)

    def problem(self, tfs_id, title=""):
        return lookup(self.client, [Backlog(1, tfs_id, title)])[0].problem

    def test_a_found_item(self):
        [link] = lookup(self.client, [Backlog(40, 1, "Login")])
        self.assertEqual((40, 1, "Login page", "Active", "Product Backlog Item", ""),
                         (link.backlog_id, link.tfs_id, link.title, link.state, link.kind, link.problem))

    def test_what_needs_checking(self):
        self.assertIn("has no TFS ID", self.problem(None))
        self.assertIn("no work item 99", self.problem(99))
        self.assertIn("is a Bug", self.problem(7, "Orders"))
        self.assertIn("another project, “Other Project”", self.problem(12, "Elsewhere"))
        self.assertIn("title is very different", self.problem(10, "Export to Excel"))
        self.assertEqual("", self.problem(1, "LOGIN  page"))
        self.assertEqual("", self.problem(1, ""))  # nothing to compare with

    def test_many_backlogs_are_asked_in_parts(self):
        links = lookup(self.client, [Backlog(n, n, "") for n in range(1, 451)])
        self.assertEqual(450, len(links))
        self.assertEqual(set(ITEMS), {link.tfs_id for link in links if link.tfs_id})
        asked = [r for r in self.server.requests if r[1].endswith("/_apis/wit/workitems")]
        self.assertEqual([200, 200, 50], [len(r[2]["ids"].split(",")) for r in asked])

    def test_no_request_without_an_id(self):
        lookup(self.client, [Backlog(1, None, "x")])
        self.assertEqual([], self.server.requests)

    def test_a_refused_token_is_an_error_not_a_result(self):
        with self.assertRaises(TfsError):
            lookup(TfsClient(self.server.url, PROJECT, "wrong"), [Backlog(1, 1, "")])


class WorkspaceTests(Fixture):
    """The workbook has backlogs 1, 7, 10, 7 (again) on “Main” and BL-7 on “Extra”. Here the numbers are the TFS IDs."""

    def setUp(self):
        super().setUp()
        for sheet in self.view.sheets:
            wb.apply_mapping(self.db, sheet.id, replace(sheet.mapping, tfs_id_col=sheet.mapping.number_col))
        self.server = FakeTfs()
        self.vault = MemoryVault()
        self.workspace = DesignerWorkspace(self.db, self.dir)
        self.workspace.tfs_links.vault = self.vault

    def tearDown(self):
        self.wait()
        self.workspace.deleteLater()
        self.server.close()
        super().tearDown()

    def connect(self, project=PROJECT):
        self.vault.save(self.server.url, TOKEN)
        store.save(self.db, store.ConnectionInput(self.server.url, project, api_version="7.0"))

    def wait(self):
        end = time.monotonic() + 15
        while self.workspace.tfs_links.busy and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.005)
        self.assertFalse(self.workspace.tfs_links.busy)

    def open(self):
        self.workspace.set_workbook(self.view.id, "Backlogs.xlsx")
        self.wait()

    def texts(self):
        return [self.workspace.backlogs.item(i).text() for i in range(self.workspace.backlogs.count())]

    def test_without_a_connection_nothing_is_shown(self):
        self.open()
        self.assertTrue(self.workspace.tfs_links.isHidden())
        self.workspace.select_backlog(self.orders.id)
        self.assertTrue(self.workspace.backlog_panel.tfs_label.isHidden())
        self.assertNotIn("TFS", "".join(self.texts()))

    def test_opening_a_workbook_links_its_backlogs(self):
        self.connect()
        self.open()
        self.assertEqual("TFS: 1 of 5 linked, 3 to check, 1 without a TFS ID", self.workspace.tfs_links.label.text())
        login, orders, empty, _again = self.texts()
        self.assertIn("TFS: Active", login)
        self.assertNotIn("⚠", login)
        self.assertIn("check TFS link", orders)
        self.assertIn("check TFS link", empty)
        self.workspace.sheet_combo.setCurrentIndex(self.workspace.sheet_combo.findData(ALL_SHEETS))
        self.assertIn("no TFS ID", self.texts()[-1])
        sent = [r for r in self.server.requests if r[1].endswith("/_apis/wit/workitems")]
        self.assertEqual("1,7,10", sent[0][2]["ids"])

    def test_the_backlog_page_shows_and_opens_the_item(self):
        self.connect()
        self.open()
        panel = self.workspace.backlog_panel
        self.workspace.select_backlog(self.main.backlogs[0].id)
        self.assertEqual("TFS 1: Login page · Product Backlog Item · Active", panel.tfs_label.text())
        with mock.patch.object(backlog_panel.QDesktopServices, "openUrl") as opened:
            panel.tfs_button.click()
        self.assertEqual(f"{self.server.url}/Test%20Project/_workitems/edit/1",
                         opened.call_args.args[0].toString(backlog_panel.QUrl.ComponentFormattingOption.FullyEncoded))
        self.workspace.select_backlog(self.extra.backlogs[0].id)
        self.assertIn("has no TFS ID", panel.tfs_label.text())
        self.assertTrue(panel.tfs_button.isHidden())

    def test_results_are_kept_and_not_asked_again_until_refresh(self):
        self.connect()
        self.open()
        before = len(self.server.requests)
        self.open()
        self.assertEqual(before, len(self.server.requests))
        self.workspace.tfs_links.refresh_button.click()
        self.wait()
        self.assertGreater(len(self.server.requests), before)

    def test_an_unreachable_server_keeps_the_earlier_results(self):
        self.connect()
        self.open()
        self.server.close()
        self.workspace.tfs_links.refresh()
        self.wait()
        self.assertIn("could not be asked", self.workspace.tfs_links.label.text())
        self.assertIn("TFS: Active", self.texts()[0])

    def test_a_lookup_does_not_reload_the_open_backlog(self):
        self.connect()
        self.open()
        self.workspace.select_backlog(self.orders.id)
        self.workspace.backlog_panel.guidance.setText("half typed")
        with mock.patch.object(self.workspace.results_panel, "show_backlog") as reloaded:
            self.workspace.tfs_links.refresh()
            self.wait()
        reloaded.assert_not_called()
        self.assertEqual("half typed", self.workspace.backlog_panel.guidance.text())

    def test_a_missing_token_is_explained(self):
        self.connect()
        self.vault.remove()
        self.open()
        self.assertIn("No saved token", self.workspace.tfs_links.label.text())
        self.assertEqual([], self.server.requests)

    def test_another_project_forgets_the_old_links(self):
        self.connect()
        self.open()
        store.save(self.db, store.ConnectionInput(self.server.url, PROJECT, api_version="7.0"))
        login = [Backlog(self.main.backlogs[0].id, 1, "Login")]
        self.assertEqual(1, len(store.backlog_links(self.db, login)))
        self.connect("Other Project")
        self.assertEqual({}, store.backlog_links(self.db, login))

    def dialog(self, backlog):
        dialog = TfsIdDialog(self.workspace.tfs_links, wb.load_backlog(self.db, backlog.id))
        self.addCleanup(dialog.deleteLater)
        return dialog

    def save(self, dialog, text=None):
        if text is not None:
            dialog.edit.setText(text)
            dialog.edit.textEdited.emit(text)
        dialog.save_button.click()
        end = time.monotonic() + 15
        while not dialog.save_button.isEnabled() and dialog.result() == 0 and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.005)

    def test_the_dialog_shows_the_id_and_save_checks_it(self):
        self.connect()
        self.open()
        login, other = self.main.backlogs[0], self.extra.backlogs[0]
        self.assertEqual("1", self.dialog(login).edit.text())
        dialog = self.dialog(other)
        self.assertEqual("", dialog.edit.text())
        self.save(dialog, "abc")
        self.assertIn("is a number", dialog.message.text())
        self.save(dialog, "99")
        self.assertIn("no work item 99", dialog.message.text())
        self.assertEqual("Save anyway", dialog.save_button.text())
        self.assertIsNone(wb.load_backlog(self.db, other.id).tfs_id)
        self.save(dialog, "1")  # typing again means checking again
        self.assertIn("title is very different", dialog.message.text())
        self.save(dialog)
        self.assertEqual((TfsIdDialog.DialogCode.Accepted, 1),
                         (dialog.result(), wb.load_backlog(self.db, other.id).tfs_id))

    def test_a_fitting_id_is_saved_at_once_and_an_empty_field_goes_back_to_the_workbook(self):
        self.connect()
        self.open()
        orders = wb.load_backlog(self.db, self.orders.id)
        dialog = self.dialog(orders)
        dialog.backlog.title = "Login"
        self.save(dialog, "1")
        self.assertEqual((TfsIdDialog.DialogCode.Accepted, "Login page"), (dialog.result(), dialog.saved.title))
        self.assertEqual(1, wb.load_backlog(self.db, orders.id).tfs_id)
        self.save(self.dialog(orders), "")
        self.assertEqual(7, wb.load_backlog(self.db, orders.id).tfs_id)

    def test_an_id_can_be_saved_when_tfs_cannot_be_reached(self):
        self.connect()
        self.open()
        self.server.close()
        dialog = self.dialog(self.extra.backlogs[0])
        self.save(dialog, "5")
        self.assertIn("could not be asked", dialog.message.text())
        self.save(dialog)
        self.assertEqual(5, wb.load_backlog(self.db, self.extra.backlogs[0].id).tfs_id)

    def test_clicking_the_pencil_beside_a_backlog(self):
        self.connect()
        self.workspace.resize(1200, 800)
        self.workspace.show()
        self.open()
        app.processEvents()
        view = self.workspace.backlogs
        index = view.model().index(1, 0)
        option = QStyleOptionViewItem()
        view.initViewItemOption(option)
        option.rect = view.visualRect(index)
        spot = self.workspace.edit_icons.icon_rect(option, index)
        self.assertGreater(spot.left(), option.rect.center().x())
        with mock.patch.object(self.workspace, "edit_tfs_id") as edit:
            QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=option.rect.topLeft() + QPoint(5, 5))
            edit.assert_not_called()
            QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=spot.center())
        edit.assert_called_once_with(self.orders.id)

    def test_results_of_1_3_3_are_asked_again(self):
        """That version looked up the backlog number; its rows have no asked_id."""
        self.connect()
        self.open()
        with self.db.Session.begin() as orm:
            for row in orm.scalars(select(TfsBacklog)):
                row.asked_id = None
        before = len(self.server.requests)
        self.open()
        self.assertGreater(len(self.server.requests), before)
        self.assertIn("TFS: Active", self.texts()[0])

    def test_a_backlog_deleted_during_the_lookup_is_not_asked_forever(self):
        self.connect()
        ghost = Backlog(9999, 5, "Gone")
        self.workspace.tfs_links.set_backlogs([ghost])
        self.wait()
        self.assertEqual({}, store.backlog_links(self.db, [ghost]))
        self.assertFalse(self.workspace.tfs_links.busy)

    def test_deleting_a_workbook_deletes_its_links(self):
        self.connect()
        self.open()
        wb.delete_workbook(self.db, self.view.id)
        self.assertEqual({}, store.backlog_links(self.db, [Backlog(b.id, int(b.number), b.title) for b in self.main.backlogs]))


if __name__ == "__main__":
    unittest.main()
