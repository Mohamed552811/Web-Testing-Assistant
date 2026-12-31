"""Import from TFS: bugs become scenarios for a retest, and backlog items become smoke pages, after the tester added the
page's address. Both go to the library and, when there is room, to the current batch. TFS itself is only read."""

import re

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from wta import icons
from wta.db import Database, tfs_bugs, tfs_pbis
from wta.db import store as sessions
from wta.db import tfs as store
from wta.db.models import ScenarioKind
from wta.tfs import bugs, pbis
from wta.tfs.backlogs import web_url
from wta.tfs.client import TfsClient, TfsError
from wta.tfs.credentials import TokenVault, client_for
from wta.tfs_pbi_dialog import PbiPageDialog
from wta.tfs_worker import UNEXPECTED, TfsWorker

FILTERS, IDS, QUERY = range(3)
ANY_AREA, ANY_ITERATION, ANY_STATE = "Any area", "Any iteration", "Any state"


def _combo(name: str) -> QComboBox:
    combo = QComboBox(editable=True)
    combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
    combo.completer().setFilterMode(Qt.MatchFlag.MatchContains)  # projects can have hundreds
    combo.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
    combo.setAccessibleName(name)
    return combo


def _fetch_all(client: TfsClient, ids: list[int], worker: TfsWorker, fetch) -> None:
    """Emit (ID, its content or None, error) for each work item. One that fails does not stop the rest, unless the server is
    gone or refuses the token."""
    for tfs_id in ids:
        if worker.stop.is_set():
            return
        try:
            worker.progress.emit((tfs_id, fetch(client, tfs_id), ""))
        except TfsError as error:
            if error.status in (0, 401):
                raise
            worker.progress.emit((tfs_id, None, str(error)))
        except (KeyError, TypeError, AttributeError, ValueError):
            worker.progress.emit((tfs_id, None, UNEXPECTED))


class TfsImportDialog(QDialog):
    def __init__(self, db: Database, session_id: int, batch: int, room: int, vault: TokenVault | None = None,
                 parent: QWidget | None = None, kind: ScenarioKind = ScenarioKind.SCENARIO) -> None:
        super().__init__(parent)
        self.pages = kind == ScenarioKind.SMOKE  # backlog items as smoke pages, not bugs as scenarios
        self.what, self.noun = (bugs.BACKLOG, "backlog item") if self.pages else (bugs.BUGS, "bug")
        self.setWindowTitle(f"Import {self.noun}s from TFS")
        self.db, self.session_id, self.batch = db, session_id, batch
        self.connection = store.load(db)
        self.last_scenario_id: int | None = None  # the last one put in the batch, for the tab to select
        self.imported = 0
        self.busy = ""
        imported = tfs_pbis if self.pages else tfs_bugs
        self._known = imported.imported_ids(db, self.connection.collection_url) if self.connection else set()
        self._read: list[pbis.PbiContent] = []  # read from TFS, waiting for the tester
        self._items: dict[int, QTreeWidgetItem] = {}
        self._found: dict[int, bugs.FoundBug] = {}
        self._counts: dict[str, int] = {}
        self._notes: list[str] = []

        target = QLabel(f"{self.connection.project} · {self.connection.collection_url}" if self.connection else "—")
        target.setTextFormat(Qt.TextFormat.PlainText)
        target.setWordWrap(True)
        self.by = QComboBox()
        self.by.addItems(["Area, iteration, state and tags", "IDs", "Saved query"] if self.pages else
                         ["Area, state and tags", "Bug IDs", "Saved query"])
        self.by.setAccessibleName(f"Find {self.noun}s by")
        self.area = _combo("Area path")
        self.area.addItem(ANY_AREA)
        self.iteration = _combo("Iteration path")
        self.iteration.addItem(ANY_ITERATION)
        self.state = QComboBox()
        self.state.addItem(ANY_STATE)
        self.state.setAccessibleName("State")
        self.tags = QLineEdit(placeholderText="Tags" if self.pages else
                              "Tags, separated by commas (a bug must have all of them)")
        self.tags.setAccessibleName("Tags")
        self.tags.setToolTip(f"Separate tags with commas. A {self.noun} must have all of them.")
        self.ids = QLineEdit(placeholderText="For example 1234, 1240")
        self.ids.setAccessibleName(f"{self.noun.capitalize()} IDs")
        self.query = _combo("Saved query")
        filters = QWidget()
        row = QHBoxLayout(filters)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.area, 3)
        if self.pages:
            row.addWidget(self.iteration, 3)
        row.addWidget(self.state, 1)
        row.addWidget(self.tags, 2 if self.pages else 3)
        self.stack = QStackedWidget()
        for page in (filters, self.ids, self.query):
            self.stack.addWidget(page)
        self.find_button = QPushButton("Find")
        find_row = QHBoxLayout()
        find_row.addWidget(self.by)
        find_row.addWidget(self.stack, 1)
        find_row.addWidget(self.find_button)
        form = QFormLayout()
        form.addRow("Project", target)
        form.addRow("Find by", find_row)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([self.noun.capitalize(), "Type" if self.pages else "Severity", "State", "In the app"])
        self.tree.setAccessibleName(f"{self.noun.capitalize()}s found")
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column, width in ((1, 160 if self.pages else 120), (2, 110), (3, 170)):
            self.tree.setColumnWidth(column, width)
        self.to_batch = QCheckBox(f"Also add them to batch {batch} (room for {room} more)")
        self.to_batch.setChecked(room > 0)
        note = QLabel("Each backlog item becomes a smoke page in the library. You first see its description and "
                      "pictures, and add the address of the page. When you run the test, Claude gets this text and the "
                      "pictures." if self.pages else
                      "Each bug becomes a scenario in the library, with its steps, expected result and pictures. "
                      "Importing a bug again replaces these three, also when you changed them here. Read the steps "
                      "before you run: a run gives them, and the pictures, to Claude.")
        note.setWordWrap(True)
        note.setProperty("muted", True)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)  # may hold text from the server
        self.message.setWordWrap(True)
        self.open_button = QPushButton("Open in TFS")
        icons.set_icon(self.open_button, "globe")
        self.import_button = QPushButton("Import")
        self.import_button.setProperty("primary", True)
        self.import_button.setMinimumWidth(140)
        self.close_button = QPushButton("Close")
        for button in (self.find_button, self.open_button, self.import_button, self.close_button):
            button.setAutoDefault(False)
        buttons = QHBoxLayout()
        buttons.addWidget(self.open_button)
        buttons.addStretch(1)
        buttons.addWidget(self.import_button)
        buttons.addWidget(self.close_button)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.tree, 1)
        layout.addWidget(self.to_batch)
        layout.addWidget(note)
        layout.addWidget(self.message)
        layout.addLayout(buttons)
        self.resize(920, 620)

        self.by.currentIndexChanged.connect(self.stack.setCurrentIndex)
        self.by.currentIndexChanged.connect(lambda _index: self._update())
        for combo in (self.area, self.iteration, self.query):
            combo.currentTextChanged.connect(lambda _text: self._update())
        self.ids.textChanged.connect(lambda _text: self._update())
        self.tree.itemChanged.connect(lambda _item, _column: self._update())
        self.tree.currentItemChanged.connect(lambda _now, _before: self._update())
        self.tree.itemDoubleClicked.connect(lambda _item, _column: self.open_in_tfs())
        self.find_button.clicked.connect(self.find)
        for typed in (self.tags, self.ids):
            typed.returnPressed.connect(self.find)
        self.open_button.clicked.connect(self.open_in_tfs)
        self.import_button.clicked.connect(self.import_ticked)
        self.close_button.clicked.connect(self.reject)
        self.worker = TfsWorker()
        self.worker.progress.connect(self._bug_read)
        self.worker.done.connect(self._done)
        self.client, error = client_for(self.connection, vault or TokenVault())
        if self.client is None:
            self.message.setText(f"⚠ {error}")
            self._update()
        else:
            self._start("choices", "Reading the areas, states and saved queries from TFS…",
                        lambda: bugs.choices(self.client, self.what))

    def _start(self, name: str, message: str, work) -> None:
        self.busy = name
        self.message.setText(message)
        self._update()
        self.worker.start(name, work)

    # --- finding ------------------------------------------------------------------------------------

    def _typed_ids(self) -> tuple[int, ...]:
        """The IDs typed, or () when the text is not a list of IDs."""
        parts = [p.lstrip("#") for p in re.split(r"[\s,;]+", self.ids.text().strip()) if p]
        return tuple(map(int, parts)) if all(p.isascii() and p.isdigit() and len(p) < 10 for p in parts) else ()

    def search(self) -> bugs.Search | None:
        """What the user asks for, or None while a field is not usable."""
        if self.by.currentIndex() == IDS:
            ids = self._typed_ids()
            return bugs.Search(ids=ids) if ids else None
        combo = self.query if self.by.currentIndex() == QUERY else self.area
        index = combo.findText(combo.currentText(), Qt.MatchFlag.MatchExactly)
        if index < 0:
            return None
        if combo is self.query:
            return bugs.Search(query_id=combo.itemData(index))
        iteration = self.iteration.findText(self.iteration.currentText(), Qt.MatchFlag.MatchExactly)
        if iteration < 0:
            return None
        return bugs.Search(area=combo.currentText() if index else "",
                           iteration=self.iteration.currentText() if iteration else "",
                           state=self.state.currentText() if self.state.currentIndex() else "",
                           tags=tuple(t.strip() for t in re.split("[;,]", self.tags.text()) if t.strip()))

    def find(self) -> None:
        search = self.search()
        if search is None or self.busy or self.client is None:
            return
        self._start("find", f"Looking for {self.noun}s in TFS…", lambda: bugs.find(self.client, search, self.what))

    def _show_found(self, found: list[bugs.FoundBug], note: str) -> None:
        self.tree.clear()
        self._items, self._found = {}, {bug.id: bug for bug in found}
        for bug in found:
            item = QTreeWidgetItem([f"{bug.id}  {bug.title}", bug.kind if self.pages else bug.severity, bug.state,
                                    "Update" if bug.id in self._known else "New"])
            item.setToolTip(0, bug.title)
            item.setData(0, Qt.ItemDataRole.UserRole, bug.id)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(0, Qt.CheckState.Unchecked)
            self.tree.addTopLevelItem(item)
            self._items[bug.id] = item
        count = f"{len(found)} {self.noun}{'s' if len(found) != 1 else ''} found." if found else \
            f"No {self.noun}s found."
        self.message.setText(f"{count} {note}".strip())

    # --- importing ----------------------------------------------------------------------------------

    def ticked(self) -> list[int]:
        return [i for i, item in self._items.items() if item.checkState(0) == Qt.CheckState.Checked]

    def import_ticked(self) -> None:
        ids = self.ticked()
        if not ids or self.busy:
            return
        self._counts, self._notes, self._read = {}, [], []
        for tfs_id in ids:
            self._items[tfs_id].setText(3, "Waiting…")
        self._start("import", f"Reading {len(ids)} {self.noun}{'s' if len(ids) != 1 else ''} from TFS…",
                    lambda: _fetch_all(self.client, ids, self.worker, pbis.fetch if self.pages else bugs.fetch))

    def _count(self, what: str) -> None:
        self._counts[what] = self._counts.get(what, 0) + 1

    def _bug_read(self, answer: tuple) -> None:
        tfs_id, bug, error = answer
        item = self._items[tfs_id]
        if bug is None:
            self._count("failed")
            self._notes.append(f"{tfs_id}: {error}")
            item.setText(3, "⚠ Failed")
            item.setToolTip(3, error)
            return
        if self.pages:
            self._read.append(bug)  # the tester completes them when all are read
            return
        done = tfs_bugs.save_import(self.db, self.connection.collection_url, bug, self._chosen_batch())
        self._saved(tfs_id, done, bug.note)

    def _chosen_batch(self) -> tuple[int, int] | None:
        return (self.session_id, self.batch) if self.to_batch.isChecked() else None

    def _complete_pages(self) -> None:
        """Show each backlog item in the page form, for the tester to add the address."""
        session = sessions.load_session(self.db, self.session_id)
        collection = self.connection.collection_url
        for number, pbi in enumerate(self._read, start=1):
            saved = tfs_pbis.saved_pages(self.db, collection, pbi.id, self.session_id, self.batch)
            form = PbiPageDialog(pbi, saved, session.target_url, bool(session.test_account_email),
                                 sessions.account_choices(session), (number, len(self._read)), self)
            if form.exec() != QDialog.DialogCode.Accepted:
                self._count("skipped")
                self._items[pbi.id].setText(3, "Skipped")
                continue
            done = tfs_pbis.save_import(self.db, collection, pbi, form.data(), form.pictures(), form.item_id(),
                                        self._chosen_batch(), form.account_id())
            self._saved(pbi.id, done, "" if pbi.note == pbis.NO_TEXT else pbi.note)

    def _saved(self, tfs_id: int, done: tfs_bugs.Imported, note: str) -> None:
        item = self._items[tfs_id]
        self._known.add(tfs_id)
        self.imported += 1
        self._count("new" if done.created else "updated")
        if done.scenario_id is not None:
            self.last_scenario_id = done.scenario_id
            self._count("in batch")
        if done.batch_full:
            self._count("only library")
        if note:
            self._notes.append(f"{tfs_id}: {note}")
        item.setText(3, ("⚠ " if note else "") + (f"In batch {self.batch}" if done.scenario_id is not None
                                                     else "In the library"))
        item.setToolTip(3, note)
        item.setCheckState(0, Qt.CheckState.Unchecked)  # what stays ticked still needs attention
        self.tree.scrollToItem(item)

    def _show_result(self) -> None:
        for tfs_id, item in self._items.items():
            if item.text(3) == "Waiting…":
                item.setText(3, "Update" if tfs_id in self._known else "New")
        words = [f"{self._counts[key]} {key}" for key in ("new", "updated", "skipped", "failed") if self._counts.get(key)]
        lines = [f"Result: {', '.join(words)}."] if words else []
        if self._counts.get("in batch"):
            lines[0] += f" {self._counts['in batch']} in batch {self.batch}."
        if self._counts.get("only library"):
            lines.append(f"The batch is full: {self._counts['only library']} went only to the library. Add them to "
                         "another batch with “Add from library…”.")
        self.message.setText("\n".join(lines + [f"⚠ {note}" for note in self._notes[:4]]) or "Nothing was imported.")

    def _done(self, name: str, result, error: TfsError | None) -> None:
        self.busy = ""
        if name == "import":
            if self._read:
                self.message.setText("Complete each page.")
                self._complete_pages()
            self._show_result()
            if error is not None:
                self.message.setText(f"{self.message.text()}\n⚠ {error} The rest was not imported.")
        elif error is not None:
            self.message.setText(f"⚠ {error}")
        elif name == "choices":
            self.area.addItems(result.areas)
            self.iteration.addItems(result.iterations)
            self.state.addItems(result.states)
            for path, query_id in result.queries:
                self.query.addItem(path, query_id)
            self.message.setText("Choose what to look for, then click Find.")
        else:
            self._show_found(*result)
        self._update()

    # --- the rest -----------------------------------------------------------------------------------

    def _update(self) -> None:
        count = len(self.ticked())
        self.find_button.setEnabled(not self.busy and self.client is not None and self.search() is not None)
        self.import_button.setText(f"Import {count} {self.noun}{'s' if count != 1 else ''}" if count else "Import")
        self.import_button.setEnabled(bool(count) and not self.busy)
        self.open_button.setEnabled(self.tree.currentItem() is not None)
        self.tree.setEnabled(self.busy != "import")
        self.to_batch.setEnabled(self.busy != "import")
        self.close_button.setText("Stop" if self.busy == "import" else "Close")

    def open_in_tfs(self) -> None:
        item = self.tree.currentItem()
        if item is not None:
            bug = self._found[item.data(0, Qt.ItemDataRole.UserRole)]
            QDesktopServices.openUrl(QUrl(web_url(self.connection.collection_url, bug.project, bug.id)))

    def reject(self) -> None:
        if self.busy == "import":
            self.worker.stop.set()
            self.message.setText(f"Stopping after the current {self.noun}…")
            return
        super().reject()