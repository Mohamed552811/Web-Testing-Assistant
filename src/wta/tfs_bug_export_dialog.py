"""Export the bugs of a session to TFS: choose them, the area and the iteration, read each one as it will look, then
watch the results. Nothing is written before Export is clicked."""

from dataclasses import replace

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSplitter,
    QTextBrowser,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from wta import icons
from wta.db import Database, tfs_bug_exports
from wta.db import tfs as store
from wta.db.models import ScenarioKind
from wta.designer.tfs_export_dialog import path_combo
from wta.tfs import bug_export, cases
from wta.tfs.backlogs import web_url
from wta.tfs.bugs import REPRO_STEPS, SEVERITY
from wta.tfs.client import TfsError
from wta.tfs.credentials import TokenVault, client_for
from wta.tfs_required_box import RequiredBox, refused_text
from wta.tfs_worker import TfsWorker

STATUS_TEXT = {cases.CREATED: "Created {}", cases.UPDATED: "Updated {}", cases.UNCHANGED: "{} is up to date",
               cases.CONFLICT: "⚠ Skipped {}", cases.FAILED: "⚠ Failed"}
WORDS = ((cases.CREATED, "created"), (cases.UPDATED, "updated"), (cases.UNCHANGED, "already up to date"),
         (cases.CONFLICT, "skipped"), (cases.FAILED, "failed"))
_LINK_TEXT = {bug_export.RELATED: "Related to bug", bug_export.TESTED_BY: "Tested by test case"}


class TfsBugExportDialog(QDialog):
    def __init__(self, db: Database, session_id: int, kind: ScenarioKind, batch: int, step_id: int | None = None,
                 vault: TokenVault | None = None, parent: QWidget | None = None) -> None:
        """step_id: tick only this step's bug (opened from the bug panel); otherwise the new bugs of the batch."""
        super().__init__(parent)
        self.setWindowTitle("Export bugs to TFS")
        self.db, self.kind = db, kind
        self.connection = store.load(db)
        self.bugs = {c.item.step_id: c for c in (
            tfs_bug_exports.candidates(db, session_id, kind, self.connection) if self.connection else ())}
        self.target: bug_export.Target | None = None
        self.results: dict[int, bug_export.BugResult] = {}  # the last one of each bug
        self.known: dict[int, int] = {i: c.item.tfs_id for i, c in self.bugs.items() if c.item.tfs_id}
        self.as_new: set[int] = set()
        self.busy = ""
        self._items: dict[int, QTreeWidgetItem] = {}
        self._sending: list[int] = []

        target = QLabel(f"{self.connection.project} · {self.connection.collection_url}" if self.connection else "—")
        target.setTextFormat(Qt.TextFormat.PlainText)
        target.setWordWrap(True)
        self.area = path_combo("Area path")
        self.iteration = path_combo("Iteration path")
        form = QFormLayout()
        form.addRow("Project", target)
        form.addRow("Area path", self.area)
        form.addRow("Iteration path", self.iteration)
        self.link = QComboBox()
        self.link.setAccessibleName("Link to backlog item")
        self.link.setToolTip("For new bugs, and for bugs that have no link to the item yet. A link that is there "
                             "stays as it is.")
        self.link_label = QLabel("Link to backlog item")
        form.addRow(self.link_label, self.link)
        self.form = form
        self.required = RequiredBox("bug")
        self.required.remembered = store.field_values(self.connection, "bug") if self.connection else {}

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Bug", "Severity", "In TFS"])
        self.tree.setAccessibleName("Bugs to export")
        self.tree.setUniformRowHeights(True)
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.setColumnWidth(1, 110)
        self.tree.setColumnWidth(2, 190)
        self.preview = QTextBrowser()
        self.preview.setOpenLinks(False)
        self.preview.setAccessibleName("The bug as it will be sent")
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self.tree)
        split.addWidget(self.preview)
        split.setSizes([240, 220])
        self.unreviewed = QCheckBox("Also show bugs you have not reviewed yet")
        self.new_box = QCheckBox("Selected bug: make a new one in TFS")
        self.overwrite = QCheckBox("Overwrite bugs that were changed in TFS or already exist there")
        note = QLabel("Area and iteration are used for new bugs only. Everyone who can see the project can read the "
                      "bug and its screenshots. An update never changes the state in TFS.")
        note.setProperty("muted", True)
        note.setWordWrap(True)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)  # may hold text from the server
        self.message.setWordWrap(True)
        self.open_button = QPushButton("Open in TFS")
        icons.set_icon(self.open_button, "globe")
        self.export_button = QPushButton("Export")
        self.export_button.setProperty("primary", True)
        self.export_button.setMinimumWidth(150)
        self.close_button = QPushButton("Close")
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
        layout.addWidget(split, 1)
        layout.addWidget(self.unreviewed)
        layout.addWidget(self.new_box)
        layout.addWidget(self.overwrite)
        layout.addWidget(note)
        layout.addWidget(self.message)
        layout.addLayout(buttons)
        self.resize(900, 720)

        self._fill(batch, step_id)
        self.tree.itemChanged.connect(lambda _item, _column: self._update())
        self.tree.currentItemChanged.connect(lambda _now, _before: self._show_current())
        self.tree.itemDoubleClicked.connect(lambda _item, _column: self.open_in_tfs())
        self.unreviewed.toggled.connect(self._show_unreviewed)
        self.new_box.clicked.connect(self._choose_new)
        for combo in (self.area, self.iteration):
            combo.currentTextChanged.connect(lambda _text: self._update())
        self.required.changed.connect(self._update)
        self.open_button.clicked.connect(self.open_in_tfs)
        self.export_button.clicked.connect(self.export)
        self.close_button.clicked.connect(self.reject)
        self.worker = TfsWorker()
        self.worker.progress.connect(self._bug_done)
        self.worker.done.connect(self._done)
        self.client, error = client_for(self.connection, vault or TokenVault())
        if self.client is None:
            self.message.setText(f"⚠ {error}")
        else:
            self.busy = "target"
            self.message.setText("Reading the areas and iterations from TFS…")
            sample = next((bug.item.fields for bug in self.bugs.values()), None)
            with_links = any(bug.item.backlog_id for bug in self.bugs.values())
            self.worker.start("target", lambda: bug_export.target(self.client, sample, with_links))
        self._show_current()

    # --- what can be exported ---------------------------------------------------------------------------

    def _fill(self, batch: int, step_id: int | None) -> None:
        groups: dict[tuple[int, str], QTreeWidgetItem] = {}
        for i, bug in self.bugs.items():
            key = (bug.batch, bug.scenario)
            if key not in groups:
                groups[key] = QTreeWidgetItem([f"Batch {bug.batch} · {bug.scenario}", "", ""])
                self.tree.addTopLevelItem(groups[key])
                groups[key].setExpanded(True)
            item = QTreeWidgetItem([f"{bug.step_order}. {bug.text.title}", bug.text.severity, ""])
            item.setToolTip(0, bug.text.title)
            item.setData(0, Qt.ItemDataRole.UserRole, i)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            # An update, a retest of a known bug or an unreviewed one starts unticked: the user decides.
            ticked = i == step_id if step_id is not None else (
                bug.batch == batch and bug.reviewed and i not in self.known and bug.retest_of is None)
            item.setCheckState(0, Qt.CheckState.Checked if ticked else Qt.CheckState.Unchecked)
            groups[key].addChild(item)
            self._items[i] = item
            self._show_state(i)
        chosen = self.bugs.get(step_id) if step_id is not None else None
        waiting = sum(not bug.reviewed for bug in self.bugs.values())
        self.unreviewed.setText(f"Also show bugs you have not reviewed yet ({waiting})")
        self.unreviewed.setEnabled(waiting > 0)
        self.unreviewed.setChecked(chosen is not None and not chosen.reviewed)
        self._show_unreviewed(self.unreviewed.isChecked())
        first = self._items.get(step_id) or next(
            (item for i, item in self._items.items() if item.checkState(0) == Qt.CheckState.Checked), None) or next(
            (item for i, item in self._items.items() if not item.isHidden()), None)
        if first is not None:
            self.tree.setCurrentItem(first)
            self.tree.scrollToItem(first)

    def _show_unreviewed(self, shown: bool) -> None:
        for i, item in self._items.items():
            item.setHidden(not (shown or self.bugs[i].reviewed))
            if item.isHidden():
                item.setCheckState(0, Qt.CheckState.Unchecked)
        for n in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(n)
            top.setHidden(all(top.child(c).isHidden() for c in range(top.childCount())))
        current = self.tree.currentItem()
        if current is not None and current.isHidden():
            self.tree.setCurrentItem(None)

    def _show_state(self, i: int) -> None:
        """The "In TFS" column before an export."""
        bug, tfs_id = self.bugs[i], self.known.get(i)
        text, tip = "New", ""
        if i in self.as_new:
            tip = "A new bug is made, even when TFS has one with this title."
        elif tfs_id and bug.before:
            text, tip = f"⚠ Update {tfs_id}?", f"A run after the last export reported another title. {tfs_id} was: {bug.before}"
        elif tfs_id:
            text = f"Update {tfs_id}"
        elif bug.retest_of:
            text, tip = f"New, related to {bug.retest_of}", \
                f"This scenario retests bug {bug.retest_of}. If the same problem is back, comment on that bug instead."
        if not bug.reviewed:
            text += " · not reviewed"
        self._items[i].setText(2, text)
        self._items[i].setToolTip(2, tip)

    def ticked(self) -> list[int]:
        return [i for i, item in self._items.items() if item.checkState(0) == Qt.CheckState.Checked]

    def _current(self) -> int | None:
        item = self.tree.currentItem()
        return item.data(0, Qt.ItemDataRole.UserRole) if item is not None else None

    def _tfs_id(self, i: int | None) -> int | None:
        """The TFS bug a row stands for now: the exported one, or the one found with the same title."""
        result = self.results.get(i)
        return self.known.get(i) or (result.tfs_id if result else None)

    def _show_current(self) -> None:
        i = self._current()
        if i is None:
            self.preview.clear()
            self.preview.setPlaceholderText("Select a bug to read it as it will be sent." if self.bugs else
                                            "This session has no bugs to export.")
        else:
            self.preview.setHtml(self._preview_html(self.bugs[i]))
        self._update()

    @staticmethod
    def _preview_html(bug: tfs_bug_exports.Candidate) -> str:
        """Only text the app escaped itself (see bug_fields)."""
        fields = bug.item.fields
        more = [f"Priority {fields[cases.PRIORITY]} · Severity {fields[SEVERITY]} · Tag {fields[cases.TAGS]}"]
        more += [f"{_LINK_TEXT[kind]} {tfs_id}" for kind, tfs_id in bug.item.links]
        if bug.item.backlog_id:
            more.append(f"Found by the smoke test of backlog item {bug.item.backlog_id}")
        more.append(f"Screenshots: {len(bug.item.files)}")
        return (f"<h3>{cases.html_text(fields[cases.TITLE])}</h3><p>{'<br/>'.join(more)}</p>{fields[REPRO_STEPS]}"
                f"<p><b>System info:</b><br/>{fields.get(bug_export.SYSTEM_INFO, '')}</p>")

    def _choose_new(self, new: bool) -> None:
        i = self._current()
        if i is not None:
            (self.as_new.add if new else self.as_new.discard)(i)
            self._show_state(i)
            self._items[i].setCheckState(0, Qt.CheckState.Checked)
            self._update()

    def _paths_valid(self) -> bool:
        return all(c.findText(c.currentText(), Qt.MatchFlag.MatchExactly) >= 0 for c in (self.area, self.iteration))

    def _field_problem(self) -> str:
        """Why the required fields are not ready; they only matter when a new bug is made."""
        making = any(i not in self.known or i in self.as_new for i in self.ticked())
        return self.required.problem() if making else ""

    def _update(self) -> None:
        count, current = len(self.ticked()), self._current()
        self.export_button.setText(f"Export {count} bug{'s' if count != 1 else ''}" if count else "Export")
        self.export_button.setEnabled(bool(count) and not self.busy and self.target is not None and self._paths_valid()
                                      and not self._field_problem())
        self.export_button.setToolTip(self._field_problem())
        existing = self._tfs_id(current)
        self.open_button.setEnabled(existing is not None)
        self.new_box.setChecked(current in self.as_new)
        self.new_box.setEnabled(not self.busy and (existing is not None or current in self.as_new))
        self.new_box.setText(f"Selected bug: make a new one in TFS instead of using {existing}" if existing
                             else "Selected bug: make a new one in TFS")
        backlogs = sorted({b for i in self.ticked() if (b := self.bugs[i].item.backlog_id)})
        self.form.setRowVisible(self.link, bool(backlogs))
        self.link_label.setText(f"Link to backlog item {backlogs[0]}" if len(backlogs) == 1 else
                                "Link to its backlog item")
        for widget in (self.area, self.iteration, self.link, self.required):
            widget.setEnabled(not self.busy and self.target is not None)
        exporting = self.busy == "export"
        self.tree.setEnabled(not exporting)
        self.overwrite.setEnabled(not exporting)
        self.unreviewed.setEnabled(not exporting and any(not b.reviewed for b in self.bugs.values()))
        self.close_button.setText("Stop" if exporting else "Close")

    def open_in_tfs(self) -> None:
        tfs_id = self._tfs_id(self._current())
        if tfs_id is not None:
            QDesktopServices.openUrl(QUrl(web_url(self.connection.collection_url, self.connection.project, tfs_id)))

    # --- exporting ----------------------------------------------------------------------------------------

    def export(self) -> None:
        ids = self.ticked()
        if not ids or self.busy:
            return
        area, iteration, overwrite = self.area.currentText(), self.iteration.currentText(), self.overwrite.isChecked()
        store.remember_paths(self.db, area, iteration)
        store.remember_field_values(self.db, "bug", self.required.texts())
        link = self.link.currentData() or bug_export.NO_LINK
        if any(self.bugs[i].item.backlog_id for i in ids):
            store.remember_bug_link(self.db, link)
        items = [replace(self.bugs[i].item, as_new=i in self.as_new, backlog_link=link) for i in ids]
        first_new = next((item for item in items if item.tfs_id is None or item.as_new), None)
        extra = {} if self.required.problem() else self.required.values()  # also for one that TFS deleted
        claimed = tfs_bug_exports.claimed_ids(self.db, self.connection)
        self.results = {}
        self._sending = list(ids)
        for i in ids:
            self._items[i].setText(2, "Waiting…")
            self._items[i].setToolTip(2, "")
        self.busy = "export"
        self.message.setText(f"Exporting {len(ids)} bug{'s' if len(ids) != 1 else ''}…")
        self._update()

        def work() -> list | None:
            if first_new and (needed := bug_export.still_missing(self.client, self.target, first_new, area, iteration,
                                                                 extra)):
                return needed
            bug_export.export_all(self.client, self.target, items, area, iteration, overwrite, claimed,
                                  self.worker.progress.emit, self.worker.stop.is_set, extra)
        self.worker.start("export", work)

    def _bug_done(self, result: bug_export.BugResult) -> None:
        i = result.step_id
        self.results[i] = result
        self._sending.remove(i)
        item = self._items[i]
        if result.status in (cases.CREATED, cases.UPDATED, cases.UNCHANGED):
            tfs_bug_exports.save_exported(self.db, self.connection, self.bugs[i], result)
            self.known[i] = result.tfs_id
            self.as_new.discard(i)
            self.bugs[i] = replace(self.bugs[i], before="", item=replace(
                self.bugs[i].item, tfs_id=result.tfs_id, sent=result.sent, seen=result.seen))
            item.setCheckState(0, Qt.CheckState.Unchecked)  # what stays ticked still needs attention
        item.setText(2, STATUS_TEXT[result.status].format(result.tfs_id or ""))
        item.setToolTip(2, result.message)
        self.tree.scrollToItem(item)

    def _done(self, name: str, result, error: TfsError | None) -> None:
        self.busy = ""
        if name == "target":
            if error is not None:
                self.message.setText(f"⚠ TFS could not be asked. {error}")
            else:
                self.target = result
                for combo, names, last in ((self.area, result.areas, self.connection.last_area),
                                           (self.iteration, result.iterations, self.connection.last_iteration)):
                    combo.addItems(names)
                    combo.setCurrentIndex(max(0, combo.findText(last or "", Qt.MatchFlag.MatchExactly)))
                for ref, name in [*result.link_types, (bug_export.NO_LINK, "No link")]:
                    self.link.addItem(name, ref)
                last = self.connection.bug_link
                self.link.setCurrentIndex(max(0, self.link.findData(bug_export.RELATED if last is None else last)))
                self.message.setText("")
                self.required.add(result.required)
        else:
            for i in self._sending:
                self._show_state(i)
            self._sending = []
            if result:
                self.required.add(result)
                self.message.setText(f"⚠ {refused_text(result)}")
            else:
                self._show_summary(error)
        self._update()

    def _show_summary(self, error: TfsError | None) -> None:
        done = list(self.results.values())
        parts = [f"{n} {word}" for status, word in WORDS if (n := sum(r.status == status for r in done))]
        lines = [f"Result: {', '.join(parts)}."] if parts else ["Nothing was exported."]
        lines += dict.fromkeys(f"⚠ {r.message}" for r in done if r.status in (cases.CONFLICT, cases.FAILED))
        lines = lines[:5]
        if error is not None and error.status == 0:
            lines.append("⚠ The last bug may still have arrived. Export again when TFS answers: a bug with the same "
                         "title is found, not made twice.")
        elif error is not None:
            lines.append("⚠ The rest was not exported.")
        self.message.setText("\n".join(lines))

    def reject(self) -> None:
        if self.busy == "export":  # the request on its way is finished first, so its result is not lost
            self.worker.stop.set()
            self.message.setText("Stopping after the current bug…")
            return
        super().reject()