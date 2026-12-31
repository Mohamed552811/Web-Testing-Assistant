"""Export test cases to TFS: choose the test cases, the area and the iteration, see what will be created or updated,
then watch the result of each one. Nothing is written before Export is clicked."""

import threading
from dataclasses import dataclass

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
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
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from wta import icons
from wta.db import designer_settings, tfs_cases
from wta.db import tfs as store
from wta.db.designer_content import CaseView
from wta.designer.tfs_links import TfsLinksBar
from wta.tfs import cases
from wta.tfs.backlogs import BacklogLink, web_url
from wta.tfs.client import TfsClient, TfsError
from wta.tfs.required import RequiredField, missing, named_field, value_of
from wta.tfs_required_box import RequiredBox, field_input, input_text, refused_text

PROJECT_FIELD = "Project"  # its name on the test case form; not the TFS project itself

STATUS_TEXT = {cases.CREATED: "Created {}", cases.UPDATED: "Updated {}", cases.UNCHANGED: "{} is up to date",
               cases.CONFLICT: "⚠ Skipped {}", cases.FAILED: "⚠ Failed"}


@dataclass
class ExportGroup:
    """One backlog with its test cases and what is known about it in TFS."""

    label: str
    backlog_id: int
    link: BacklogLink | None
    cases: list[CaseView]


class _Worker(QObject):
    paths = Signal(object, str)  # (areas, iterations, required fields, Project field) or None, error
    refused = Signal(object)  # required fields that are missing or not accepted; nothing was exported
    result = Signal(object)  # CaseResult
    finished = Signal(str)  # why it stopped early, or an empty text

    def __init__(self) -> None:
        super().__init__()
        self.stop = threading.Event()

    def _run(self, work) -> None:
        def guarded() -> None:
            try:
                work()
            except RuntimeError:  # the app closed meanwhile
                pass
        threading.Thread(target=guarded, daemon=True).start()

    def load_paths(self, client: TfsClient, sample: dict | None) -> None:
        def work() -> None:
            try:
                kind = cases.case_type(client)
                needed = missing(client, kind, sample)[0] if sample else []
                found, error = (*cases.paths(client), needed,
                                named_field(client, kind, PROJECT_FIELD, sample or {})), ""
            except TfsError as exc:
                found, error = None, str(exc)
            except (KeyError, TypeError, AttributeError):
                found, error = None, "The server's answer was not in the expected form."
            self.paths.emit(found, error)
        self._run(work)

    def export(self, client: TfsClient, items: list[cases.CaseItem], area: str, iteration: str, overwrite: bool,
               claimed: set[int], extra: dict) -> None:
        self.stop.clear()

        def work() -> None:
            first_new = next((item for item in items if item.tfs_id is None), None)
            try:  # rules can depend on the values that were chosen, so ask again before the first write
                needed = missing(client, cases.case_type(client), {
                    **first_new.fields, **extra, "System.AreaPath": area, "System.IterationPath": iteration
                })[0] if first_new else []
            except TfsError as error:
                self.finished.emit(str(error))
                return
            except (KeyError, TypeError, AttributeError, ValueError):
                needed = []  # the export itself reports what is wrong
            if needed:
                self.refused.emit(needed)
                return
            self.finished.emit(cases.export_all(client, items, area, iteration, overwrite, claimed,
                                                self.result.emit, self.stop.is_set, extra))
        self._run(work)


def path_combo(name: str) -> QComboBox:
    combo = QComboBox(editable=True, enabled=False)
    combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
    combo.completer().setFilterMode(Qt.MatchFlag.MatchContains)  # projects can have hundreds of paths
    combo.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
    combo.setAccessibleName(name)
    return combo


class TfsExportDialog(QDialog):
    def __init__(self, bar: TfsLinksBar, groups: list[ExportGroup], current_backlog_id: int | None = None,
                 selected_rows: set[int] | None = None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Export test cases to TFS")
        self.bar, self.db = bar, bar.db
        self.connection = store.load(bar.db)  # fresh: it holds the area and iteration chosen last
        self.groups = groups
        self.results: list[cases.CaseResult] = []  # everything done while the dialog was open
        self.running = False
        self._items: dict[int, QTreeWidgetItem] = {}
        self._data: dict[int, tuple[int, dict]] = {}  # row id: (backlog item in TFS, the app's test case)
        self._known: dict[int, store.TfsTestCase] = {}
        self._tfs: dict[int, dict] = {}  # row id: a test case that was read from TFS, see wta.db.tfs_cases
        self._sent_keys: dict[int, set[str]] = {}
        self._sending: set[int] = set()

        target = QLabel(f"{self.connection.project} · {self.connection.collection_url}")
        target.setTextFormat(Qt.TextFormat.PlainText)
        target.setWordWrap(True)
        self.area = path_combo("Area path")
        self.iteration = path_combo("Iteration path")
        form = QFormLayout()
        form.addRow("TFS connection", target)
        self.project_field: RequiredField | None = None  # when the test case form has one
        self.project_input: QComboBox | QLineEdit | None = None
        self.project_required = False
        self.form = form
        form.addRow("Area path", self.area)
        form.addRow("Iteration path", self.iteration)
        self.required = RequiredBox("test case")
        self.remembered = store.field_values(self.connection, "case")
        self.required.remembered = self.remembered
        self.column_boxes: dict[str, QCheckBox] = {}
        chosen, preset = store.field_values(self.connection, "case_columns"), designer_settings.load(self.db).preset()
        columns = QHBoxLayout()
        for name, (label, on) in cases.COLUMNS.items():
            if preset.includes(name):
                box = QCheckBox(label, checked=chosen[name] == "yes" if name in chosen else on)
                box.setAccessibleName(f"Export {label}")
                box.toggled.connect(lambda _on: self._columns_changed())
                columns.addWidget(box)
                self.column_boxes[name] = box
        columns.addStretch(1)
        form.addRow("Columns", columns)
        note = QLabel("Title and steps are always exported. A column that is not ticked stays as it is in TFS; only "
                      "expected results, which are steps, are then taken out. The fields above the columns are used "
                      "for new test cases only. Each test case is linked to its backlog item "
                      "(“Tests”).")
        note.setProperty("muted", True)
        note.setWordWrap(True)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Test case", "Priority", "In TFS"])
        self.tree.setAccessibleName("Test cases to export")
        self.tree.setUniformRowHeights(True)
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        self.tree.setColumnWidth(2, 190)
        self.preview_title = QLabel()
        self.preview_title.setTextFormat(Qt.TextFormat.PlainText)
        self.preview = QTableWidget(0, 2)
        self.preview.setHorizontalHeaderLabels(["Action", "Expected result"])
        self.preview.setAccessibleName("Steps as they will be in TFS")
        self.preview.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.preview.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.preview.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        below = QWidget()
        below_layout = QVBoxLayout(below)
        below_layout.setContentsMargins(0, 0, 0, 0)
        below_layout.addWidget(self.preview_title)
        below_layout.addWidget(self.preview, 1)
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self.tree)
        splitter.addWidget(below)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        self.overwrite = QCheckBox("Overwrite test cases that were changed in TFS or already exist there")
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)  # may hold text from the server
        self.message.setWordWrap(True)
        self.open_button = QPushButton("Open in TFS")
        icons.set_icon(self.open_button, "eye")
        self.close_button = QPushButton("Close")
        self.export_button = QPushButton("Export")
        self.export_button.setProperty("primary", True)
        self.export_button.setMinimumWidth(170)
        for button in (self.open_button, self.export_button, self.close_button):
            button.setAutoDefault(False)  # Enter in a path field must not press one
        buttons = QHBoxLayout()
        buttons.addWidget(self.open_button)
        buttons.addStretch(1)
        buttons.addWidget(self.export_button)
        buttons.addWidget(self.close_button)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.required)
        layout.addWidget(note)
        layout.addWidget(splitter, 1)
        layout.addWidget(self.overwrite)
        layout.addWidget(self.message)
        layout.addLayout(buttons)
        self.resize(960, 760)

        self._fill(current_backlog_id, selected_rows or set())
        self.tree.itemChanged.connect(lambda _item, _column: self._update())
        self.tree.currentItemChanged.connect(lambda _now, _before: (self._update(), self._show_preview()))
        self.tree.itemDoubleClicked.connect(lambda _item, _column: self.open_in_tfs())
        for combo in (self.area, self.iteration):
            combo.currentTextChanged.connect(lambda _text: self._update())
        self.required.changed.connect(self._update)
        self.open_button.clicked.connect(self.open_in_tfs)
        self.export_button.clicked.connect(self.export)
        self.close_button.clicked.connect(self.reject)
        self.worker = _Worker()
        self.worker.paths.connect(self._paths_loaded)
        self.worker.result.connect(self._case_done)
        self.worker.finished.connect(self._finished)
        self.worker.refused.connect(self._refused)
        self.client, error = bar.client()
        if self.client is None:
            self.message.setText(f"⚠ {error}")
        else:
            self.message.setText("Reading the areas and iterations from TFS…")
            self.worker.load_paths(self.client, next((cases.case_fields(data, self.columns())
                                                       for _parent, data in self._data.values()), None))
        self._update()
        self._show_preview()

    # --- what can be exported ----------------------------------------------------------------------

    def _fill(self, current_backlog_id: int | None, selected: set[int]) -> None:
        wanted = [(c.row_id, g.link.tfs_id, c.data.get("title", "")) for g in self.groups
                  if g.link and g.link.tfs_id for c in g.cases if not c.tfs]
        self._tfs = {c.row_id: c.tfs for g in self.groups for c in g.cases if c.tfs}
        read = {tfs["id"] for tfs in self._tfs.values()}
        self._known = {row_id: known for row_id, known in store.exported_cases(self.db, self.connection, wanted).items()
                       if known.tfs_id not in read}
        for group in self.groups:
            top = QTreeWidgetItem([group.label, "", ""])
            self.tree.addTopLevelItem(top)
            parent_id = group.link.tfs_id if group.link else None
            if parent_id is None:
                top.setText(2, "⚠ no backlog item in TFS")
                top.setToolTip(2, group.link.problem if group.link else "Not looked up in TFS yet.")
                top.setDisabled(True)
                continue
            top.setText(2, f"⚠ check {parent_id}" if group.link.problem else f"Backlog item {parent_id}")
            top.setToolTip(2, group.link.problem or group.link.title)
            top.setFlags(top.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsAutoTristate)
            current = group.backlog_id == current_backlog_id
            for case in group.cases:
                item = QTreeWidgetItem([f"{case.data.get('id', '')}  {case.data.get('title', '')}".strip(),
                                        str(case.data.get("priority", "")), ""])
                item.setToolTip(0, case.data.get("title", ""))
                item.setData(0, Qt.ItemDataRole.UserRole, case.row_id)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                # A doubtful backlog item starts unticked: the user decides.
                ticked = current and not group.link.problem and (not selected or case.row_id in selected) \
                    and (not case.tfs or bool(tfs_cases.changed_keys(case.data, case.tfs)))
                top.addChild(item)
                item.setCheckState(0, Qt.CheckState.Checked if ticked else Qt.CheckState.Unchecked)
                self._items[case.row_id] = item
                self._data[case.row_id] = (parent_id, case.data)
                item.setText(2, self._plan_text(case.row_id))
                if case.tfs and case.tfs["collection"] != self.connection.collection_url:
                    item.setCheckState(0, Qt.CheckState.Unchecked)
                    item.setDisabled(True)
                    item.setText(2, "⚠ from another TFS")
            if current:
                top.setExpanded(True)
                self.tree.setCurrentItem(top)

    def _plan_text(self, row_id: int) -> str:
        """What the export will do with a test case."""
        if row_id in self._tfs:
            tfs = self._tfs[row_id]
            names = [tfs_cases.SENT_NAMES[key] for key in tfs_cases.SENT
                     if key in tfs_cases.changed_keys(self._data[row_id][1], tfs)]
            return f"Update {tfs['id']}: {', '.join(names)}" if names else f"{tfs['id']}, no changes"
        known = self._known.get(row_id)
        return f"Update {known.tfs_id}" if known else "New"

    def columns(self) -> frozenset[str]:
        return frozenset(name for name, box in self.column_boxes.items() if box.isChecked())

    def _columns_changed(self) -> None:
        store.remember_field_values(self.db, "case_columns", {
            name: "yes" if box.isChecked() else "no" for name, box in self.column_boxes.items()})
        self._show_preview()

    def _show_preview(self) -> None:
        item = self.tree.currentItem()
        row_id = item.data(0, Qt.ItemDataRole.UserRole) if item is not None else None
        data = self._data[row_id][1] if row_id is not None else None
        self.preview_title.setText(f"Steps of {data.get('id') or data.get('title', '')} as they will be in TFS"
                                   if data else "Select a test case to see its steps as they will be in TFS.")
        steps = cases.action_steps(data, self.columns()) if data else []
        if row_id in self._tfs and not {"steps", "expected_result"} & tfs_cases.changed_keys(data, self._tfs[row_id]):
            self.preview_title.setText(f"Steps of {data.get('id')} are not changed and stay as they are in TFS")
        self.preview.setRowCount(len(steps))
        for row, texts in enumerate(steps):
            for column, text in enumerate(texts):
                self.preview.setItem(row, column, QTableWidgetItem(text))

    def ticked(self) -> list[int]:
        return [row_id for row_id, item in self._items.items() if item.checkState(0) == Qt.CheckState.Checked]

    def _paths_loaded(self, found, error: str) -> None:
        if found is None:
            self.message.setText(f"⚠ TFS could not be asked. {error}")
            return
        for combo, names, last in zip((self.area, self.iteration), found,
                                      (self.connection.last_area, self.connection.last_iteration)):
            combo.addItems(names)
            combo.setCurrentIndex(max(0, combo.findText(last or "", Qt.MatchFlag.MatchExactly)))
            combo.setEnabled(True)
        self.message.setText("")
        self._add_project_field(found[3])
        self._add_required(found[2])
        self._update()

    def _add_project_field(self, field: RequiredField | None) -> None:
        if field is None or self.project_input is not None:
            return
        before = field.default or self.remembered.get(field.ref, "")
        self.project_field = field
        self.project_input = field_input(field, before, self._update, nothing="(none)")
        self.project_input.setToolTip("The field “Project” of the test case in TFS, for new test cases.")
        self.form.insertRow(1, PROJECT_FIELD, self.project_input)

    def _add_required(self, fields: list[RequiredField]) -> None:
        ref = self.project_field.ref if self.project_field else None
        self.project_required = self.project_required or any(f.ref == ref for f in fields)
        self.required.add([f for f in fields if f.ref != ref])

    def _project_text(self) -> str:
        return input_text(self.project_input) if self.project_input is not None else ""

    def _new_problem(self) -> str:
        """Why no new test case can be made yet, or an empty text."""
        if self._project_text() or self.project_required:
            try:
                value_of(self.project_field, self._project_text())
            except ValueError as error:
                return str(error)
        return self.required.problem()

    def _paths_valid(self) -> bool:
        return all(c.isEnabled() and c.findText(c.currentText(), Qt.MatchFlag.MatchExactly) >= 0
                   for c in (self.area, self.iteration))

    def _update(self) -> None:
        count = len(self.ticked())
        self.export_button.setText(f"Export {count} test case{'s' if count != 1 else ''}" if count else "Export")
        making = any(row_id not in self._known and row_id not in self._tfs for row_id in self.ticked())
        problem = self._new_problem() if making else ""  # they only matter for new test cases
        self.export_button.setEnabled(bool(count) and not self.running and self._paths_valid() and not problem)
        self.export_button.setToolTip(problem)
        self.open_button.setEnabled(self._current_tfs_id() is not None)

    def _current_tfs_id(self) -> int | None:
        item = self.tree.currentItem()
        if item is None:
            return None
        if item.parent() is None:
            link = self.groups[self.tree.indexOfTopLevelItem(item)].link
            return link.tfs_id if link else None
        row_id = item.data(0, Qt.ItemDataRole.UserRole)
        if row_id in self._tfs:
            return self._tfs[row_id]["id"]
        known = self._known.get(row_id)
        return known.tfs_id if known else None

    def open_in_tfs(self) -> None:
        tfs_id = self._current_tfs_id()
        if tfs_id is not None:
            QDesktopServices.openUrl(QUrl(web_url(self.connection.collection_url, self.connection.project, tfs_id)))

    # --- exporting ----------------------------------------------------------------------------------

    def export(self) -> None:
        rows = self.ticked()
        area, iteration = self.area.currentText(), self.iteration.currentText()
        store.remember_paths(self.db, area, iteration)
        store.remember_field_values(self.db, "case", {
            **self.required.texts(), **({self.project_field.ref: self._project_text()} if self._project_text() else {})})
        extra = {}
        if not self._new_problem():  # also for a test case that TFS deleted
            extra = self.required.values()
            if self._project_text():
                extra[self.project_field.ref] = value_of(self.project_field, self._project_text())
        columns = self.columns()
        items, self._sent_keys = [], {}
        for row_id in rows:
            parent_id, data = self._data[row_id]
            if tfs := self._tfs.get(row_id):
                fields, removed, self._sent_keys[row_id] = cases.imported_fields(
                    data, tfs["base"], tfs_cases.changed_keys(data, tfs), columns)
                items.append(cases.CaseItem(row_id, parent_id, fields, tfs["id"], parent_id, "", tfs["seen"], columns,
                                            imported=True, removed_tags=removed))
                self._items[row_id].setText(2, "Waiting…")
                continue
            known = self._known.get(row_id)
            items.append(cases.CaseItem(row_id, parent_id, cases.case_fields(data, columns), *(
                (known.tfs_id, known.parent_tfs_id, known.sent, known.seen) if known else ()), columns=columns))
            self._items[row_id].setText(2, "Waiting…")
        self._sending = set(rows)
        self._set_running(True)
        self.message.setText(f"Exporting {len(rows)} test case(s)…")
        self.worker.export(self.client, items, area, iteration, self.overwrite.isChecked(),
                           store.exported_ids(self.db, self.connection)
                           | {tfs["id"] for tfs in self._tfs.values()}, extra)

    def _set_running(self, running: bool) -> None:
        self.running = running
        for widget in (self.area, self.iteration, self.required, self.overwrite, self.project_input,
                       *self.column_boxes.values()):
            if widget is not None:
                widget.setEnabled(not running)
        self.close_button.setText("Stop" if running else "Close")
        self._update()

    def _case_done(self, result: cases.CaseResult) -> None:
        self.results.append(result)
        self._sending.discard(result.row_id)
        item = self._items[result.row_id]
        parent_id, data = self._data[result.row_id]
        if result.status in (cases.CREATED, cases.UPDATED, cases.UNCHANGED):
            item.setCheckState(0, Qt.CheckState.Unchecked)  # what stays ticked still needs attention
            if result.row_id not in self._tfs:
                self._known[result.row_id] = store.save_exported_case(self.db, self.connection, result, parent_id,
                                                                      cases.case_fields(data)[cases.TITLE])
            elif result.status == cases.UPDATED:
                self._tfs[result.row_id] = tfs_cases.exported(self.db, result.row_id, self._sent_keys[result.row_id],
                                                              result.seen)
        item.setText(2, STATUS_TEXT[result.status].format(result.tfs_id or ""))
        item.setToolTip(2, result.message)
        self.tree.scrollToItem(item)

    def _refused(self, needed: list) -> None:
        self._put_back()
        self._add_required(needed)
        self._update()
        self.message.setText(f"⚠ {refused_text(needed)}")

    def _put_back(self) -> None:
        for row_id in self._sending:
            self._items[row_id].setText(2, self._plan_text(row_id))
        self._sending = set()
        self._set_running(False)

    def _finished(self, stopped: str) -> None:
        self._put_back()
        done = {status: [r for r in self.results if r.status == status] for status in STATUS_TEXT}
        parts = [f"{len(done[s])} {word}" for s, word in (
            (cases.CREATED, "created"), (cases.UPDATED, "updated"), (cases.UNCHANGED, "already up to date"),
            (cases.CONFLICT, "skipped"), (cases.FAILED, "failed")) if done[s]]
        lines = [f"Result: {', '.join(parts)}."] if parts else []
        for status in (cases.CONFLICT, cases.FAILED):
            lines += dict.fromkeys(f"⚠ {r.message}" for r in done[status])
        if stopped:
            lines.append(f"⚠ {stopped}")
        self.message.setText("\n".join(dict.fromkeys(lines[:6])))

    def reject(self) -> None:
        if self.running:  # the request on its way is finished first, so its result is not lost
            self.worker.stop.set()
            self.message.setText("Stopping after the current test case…")
            return
        super().reject()
