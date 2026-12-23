"""M2 of the TFS connection: the workbook's backlogs linked to their work items. A fake server stands in for TFS."""

import time
import unittest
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

from wta.db import tfs as store
from wta.db import workbooks as wb
from wta.designer import backlog_panel
from wta.designer.workspace import ALL_SHEETS, DesignerWorkspace
from wta.tfs.backlogs import Backlog, lookup, work_item_id
from wta.tfs.client import TfsClient, TfsError


class LookupTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeTfs()
        self.addCleanup(self.server.close)
        self.client = TfsClient(self.server.url, PROJECT, TOKEN)

    def problem(self, number, title=""):
        return lookup(self.client, [Backlog(1, number, title)])[0].problem

    def test_only_plain_numbers_are_ids(self):
        self.assertEqual([5, 5, None, None, None, None, None],
                         [work_item_id(n) for n in ("5", "05", "BL-5", "5.1", "0", "", "99999999999")])

    def test_a_found_item(self):
        [link] = lookup(self.client, [Backlog(40, "1", "Login")])
        self.assertEqual((40, 1, "Login page", "Active", "Product Backlog Item", ""),
                         (link.backlog_id, link.tfs_id, link.title, link.state, link.kind, link.problem))

    def test_what_needs_checking(self):
        self.assertIn("not a TFS ID", self.problem("BL-7"))
        self.assertIn("no work item 99", self.problem("99"))
        self.assertIn("is a Bug", self.problem("7", "Orders"))
        self.assertIn("another project, “Other Project”", self.problem("12", "Elsewhere"))
        self.assertIn("title is very different", self.problem("10", "Export to Excel"))
        self.assertEqual("", self.problem("1", "LOGIN  page"))
        self.assertEqual("", self.problem("1", ""))  # nothing to compare with

    def test_many_backlogs_are_asked_in_parts(self):
        links = lookup(self.client, [Backlog(n, str(n), "") for n in range(1, 451)])
        self.assertEqual(450, len(links))
        self.assertEqual(set(ITEMS), {link.tfs_id for link in links if link.tfs_id})
        asked = [r for r in self.server.requests if r[1].endswith("/_apis/wit/workitems")]
        self.assertEqual([200, 200, 50], [len(r[2]["ids"].split(",")) for r in asked])

    def test_no_request_without_a_number(self):
        lookup(self.client, [Backlog(1, "BL-7", "x")])
        self.assertEqual([], self.server.requests)

    def test_a_refused_token_is_an_error_not_a_result(self):
        with self.assertRaises(TfsError):
            lookup(TfsClient(self.server.url, PROJECT, "wrong"), [Backlog(1, "1", "")])


class WorkspaceTests(Fixture):
    """The workbook has backlogs 1, 7, 10, 7 (again) on “Main” and BL-7 on “Extra”."""

    def setUp(self):
        super().setUp()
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
        self.assertEqual("TFS: 1 of 5 linked, 4 to check", self.workspace.tfs_links.label.text())
        login, orders, empty, _again = self.texts()
        self.assertIn("TFS: Active", login)
        self.assertNotIn("⚠", login)
        self.assertIn("check TFS link", orders)
        self.assertIn("check TFS link", empty)
        self.workspace.sheet_combo.setCurrentIndex(self.workspace.sheet_combo.findData(ALL_SHEETS))
        self.assertIn("not in TFS", self.texts()[-1])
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
        self.assertIn("not a TFS ID", panel.tfs_label.text())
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
        ids = [self.main.backlogs[0].id]
        self.assertEqual(1, len(store.backlog_links(self.db, ids)))
        self.connect("Other Project")
        self.assertEqual({}, store.backlog_links(self.db, ids))

    def test_a_backlog_deleted_during_the_lookup_is_not_asked_forever(self):
        self.connect()
        ghost = Backlog(9999, "5", "Gone")
        self.workspace.tfs_links.set_backlogs([ghost])
        self.wait()
        self.assertEqual({}, store.backlog_links(self.db, [9999]))
        self.assertFalse(self.workspace.tfs_links.busy)

    def test_deleting_a_workbook_deletes_its_links(self):
        self.connect()
        self.open()
        wb.delete_workbook(self.db, self.view.id)
        self.assertEqual({}, store.backlog_links(self.db, [b.id for b in self.main.backlogs]))


if __name__ == "__main__":
    unittest.main()
