"""The TFS line on the Test cases tab: reads the test cases that are linked to the chosen backlog's item in TFS and
puts them among the backlog's own. Reading writes nothing in TFS."""

import threading
from datetime import datetime

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QAbstractItemView, QHBoxLayout, QLabel, QPushButton, QWidget

from wta import icons, snackbar
from wta.db import designer_content as content
from wta.db import designer_settings, tfs_cases
from wta.db import tfs as store
from wta.designer.results_panel import ResultsPanel
from wta.designer.tfs_links import TfsLinksBar
from wta.tfs.backlogs import web_url
from wta.tfs.client import TfsClient, TfsError
from wta.tfs.read_cases import cases_of

EDITED, NEWER, GONE = "edited", "⚠ changed in TFS", "⚠ not linked in TFS"


class _Reader(QObject):
    done = Signal(object, object, str)  # key, test cases (or None), error

    def start(self, key: tuple, client: TfsClient, parent_id: int) -> None:
        def work() -> None:
            found, error = None, ""
            try:
                found = cases_of(client, parent_id)
            except TfsError as exc:
                error = str(exc)
            except (KeyError, TypeError, AttributeError, ValueError):
                error = "The server's answer was not in the expected form."
            try:
                self.done.emit(key, found, error)
            except RuntimeError:  # the app closed meanwhile
                pass
        threading.Thread(target=work, daemon=True).start()


class TfsCasesBar(QWidget):
    def __init__(self, links: TfsLinksBar, panel: ResultsPanel) -> None:
        super().__init__(panel)
        self.links, self.panel, self.db = links, panel, links.db
        self.backlog_id: int | None = None
        self.read_at: dict[tuple, str] = {}  # (backlog, collection, project, item): the time it was read
        self.errors: dict[tuple, str] = {}
        self.reading: set[tuple] = set()
        self.ids: dict[int, int] = {}  # row: its ID in TFS
        self.seen: dict[int, str] = {}  # digests of all test cases read, by their ID
        self.label = QLabel()
        self.label.setTextFormat(Qt.TextFormat.PlainText)  # may hold text from the server
        self.label.setWordWrap(True)
        self.label.setProperty("muted", True)
        self.removed_button = QPushButton()
        self.removed_button.setToolTip("Test cases from TFS that you deleted here. They were never deleted in TFS.")
        self.revert_button = QPushButton("Use TFS version")
        self.revert_button.setToolTip("Give up your changes to the selected test case and take the text from TFS")
        self.open_button = QPushButton("Open in TFS")
        self.refresh_button = QPushButton("Read again")
        self.refresh_button.setToolTip("Read the test cases of this backlog from TFS again. Your changes are kept.")
        icons.set_icon(self.open_button, "eye")
        icons.set_icon(self.refresh_button, "rotate-ccw")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.label, 1)
        for button in (self.removed_button, self.revert_button, self.open_button, self.refresh_button):
            row.addWidget(button)
        self.reader = _Reader()
        self.reader.done.connect(self._read)
        self.refresh_button.clicked.connect(self.refresh)
        self.revert_button.clicked.connect(self.use_tfs_version)
        self.removed_button.clicked.connect(self.show_removed)
        self.open_button.clicked.connect(self.open_in_tfs)
        links.updated.connect(self._links_changed)
        links.refresh_button.clicked.connect(self.forget)
        panel.changed.connect(self._show)
        panel.table.selectionModel().selectionChanged.connect(lambda *_: self._show_buttons())
        panel.tfs_marks = self.marks
        self._show()

    # --- reading -----------------------------------------------------------------------------------

    def _key(self) -> tuple | None:
        link, connection = self.links.links.get(self.backlog_id), self.links.connection
        if connection is None or link is None or not link.tfs_id or link.problem:
            return None
        return self.backlog_id, connection.collection_url, connection.project, link.tfs_id

    def show_backlog(self, backlog_id: int | None) -> None:
        """Before the panel shows it: the panel asks for the marks of this backlog."""
        self.backlog_id = backlog_id
        self._read_if_new()

    def _read_if_new(self) -> None:
        key = self._key()
        if key is not None and key not in self.read_at and key not in self.errors:
            self.refresh()

    def _links_changed(self) -> None:
        self._read_if_new()
        self._reload()

    def _editing(self) -> bool:
        return self.panel.table.state() == QAbstractItemView.State.EditingState

    def _reload(self) -> None:
        if self._editing():  # do not take the text being typed away
            QTimer.singleShot(400, self._reload)
        else:
            self.panel.reload()

    def forget(self) -> None:
        """Every backlog is read again when it is shown."""
        self.read_at.clear()
        self.errors.clear()

    def busy(self) -> bool:
        return self._key() in self.reading

    def refresh(self) -> None:
        key = self._key()
        if key is None or key in self.reading:
            return
        client, error = self.links.client()
        if client is None:
            self.errors[key] = error
        else:
            self.reading.add(key)
            self.reader.start(key, client, key[3])
        self._show()

    def _read(self, key: tuple, found, error: str) -> None:
        if key[0] == self.backlog_id and self._editing():  # what is being typed counts as an edit, once it is saved
            QTimer.singleShot(400, lambda: self._read(key, found, error))
            return
        self.reading.discard(key)
        if found is None:
            self.errors[key] = error
        else:
            self.errors.pop(key, None)
            self.read_at[key] = datetime.now().strftime("%H:%M")
            self.seen.update({c.tfs_id: c.seen for c in found})
            self._merge(key, found)
        if key[0] == self.backlog_id:
            self.panel.reload()

    def _merge(self, key: tuple, found: list) -> None:
        backlog_id, collection, project, parent_id = key
        connection = store.load(self.db)
        if connection is None or (connection.collection_url, connection.project) != (collection, project):
            return
        own = [(c.row_id, parent_id, c.data.get("title", "")) for c in content.current_cases(self.db, backlog_id)
               if not c.tfs]
        known = {row.tfs_id for row in store.exported_cases(self.db, connection, own).values()}
        known |= store.exported_from(self.db, connection, tfs_cases.deleted_own_rows(self.db, backlog_id))
        tfs_cases.merge(self.db, backlog_id, collection, found, known, designer_settings.load(self.db))

    # --- what is shown -----------------------------------------------------------------------------

    def marks(self, cases: list) -> dict[int, tuple[str, str]]:
        """{row: (text of the column “In TFS”, tooltip)}; also remembers the IDs for Open in TFS."""
        self.ids = {}
        connection, key = self.links.connection, self._key()
        found = {}
        for case in cases:
            if case.tfs:
                notes = [EDITED] if tfs_cases.changed_keys(case.data, case.tfs) else []
                notes += [NEWER] if case.tfs.get("newer") else [GONE] if case.tfs.get("gone") else []
                tip = [f"State in TFS: {case.tfs.get('state') or '–'}"]
                if EDITED in notes:
                    tip.append("Your changes are not in TFS yet. Use Export to TFS…")
                if NEWER in notes:
                    tip.append("Somebody changed it in TFS too. Choose Use TFS version, or export with Overwrite.")
                if GONE in notes:
                    tip.append("It was deleted in TFS, or is no longer linked to this backlog item.")
                if case.tfs.get("problem"):
                    tip.append(f"The steps cannot be edited here: {case.tfs['problem']}. Change them in TFS.")
                found[case.row_id] = (" · ".join([str(case.tfs["id"]), *notes]), "\n".join(tip))
                self.ids[case.row_id] = case.tfs["id"]
        if connection is not None and key is not None:
            own = [(c.row_id, key[3], c.data.get("title", "")) for c in cases if not c.tfs]
            for row_id, row in store.exported_cases(self.db, connection, own).items():
                if row.tfs_id in self.ids.values():
                    continue
                newer = row.seen and self.seen.get(row.tfs_id, row.seen) != row.seen
                found[row_id] = (f"{row.tfs_id}" + (f" · {NEWER}" if newer else ""),
                                 "Exported from this app." + ("\nIt was changed in TFS since then. Export it with "
                                                              "Overwrite, or change it there." if newer else ""))
                self.ids[row_id] = row.tfs_id
        return found

    def _show(self) -> None:
        cases, key = self.panel.model.cases, self._key()
        mine = [c for c in cases if c.tfs]
        self.setVisible(self.links.connection is not None and self.backlog_id is not None and (
            key is not None or bool(mine)))
        edited = sum(1 for c in mine if tfs_cases.changed_keys(c.data, c.tfs))
        parts = [f"TFS: {len(mine)} test case(s) read from TFS" + (f", {edited} edited and not exported yet"
                                                                  if edited else "")]
        if key in self.reading:
            parts = ["Reading this backlog's test cases from TFS…"]
        elif key in self.errors:
            parts.append(f"⚠ TFS could not be asked. {self.errors[key]}")
        elif key in self.read_at:
            parts.append(f"read at {self.read_at[key]}")
        self.label.setText(" · ".join(parts))
        self.refresh_button.setEnabled(key is not None and key not in self.reading)
        removed = len(tfs_cases.removed(self.db, self.backlog_id)) if self.backlog_id is not None else 0
        self.removed_button.setText(f"Show removed ({removed})")
        self.removed_button.setVisible(removed > 0)
        self._show_buttons()

    def _show_buttons(self) -> None:
        case = self._selected()
        self.open_button.setEnabled(case is not None and case.row_id in self.ids)
        self.revert_button.setEnabled(bool(case and case.tfs and (
            case.tfs.get("newer") or tfs_cases.changed_keys(case.data, case.tfs))))

    def _selected(self):
        row_id = self.panel.selected_row_id()
        return next((c for c in self.panel.model.cases if c.row_id == row_id), None)

    # --- buttons -----------------------------------------------------------------------------------

    def use_tfs_version(self) -> None:
        case = self._selected()
        if case is not None and case.tfs:
            tfs_cases.use_tfs_version(self.db, case.row_id)
            self.panel.reload()
            snackbar.show(self.panel, f"{case.data.get('id', '')} has the text from TFS again.")

    def show_removed(self) -> None:
        tfs_cases.show_removed(self.db, self.backlog_id)
        self.panel.reload()

    def open_in_tfs(self) -> None:
        case, connection = self._selected(), self.links.connection
        if case is not None and connection is not None and case.row_id in self.ids:
            QDesktopServices.openUrl(QUrl(web_url(connection.collection_url, connection.project,
                                                  self.ids[case.row_id])))
