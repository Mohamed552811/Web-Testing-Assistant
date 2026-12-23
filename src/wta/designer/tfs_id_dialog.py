"""The pencil beside each backlog in the list, and the dialog it opens: the backlog's work item ID in TFS.

Save looks the ID up first. A fitting item is saved at once; otherwise the dialog says what is wrong and the
button becomes "Save anyway", so an ID can also be entered when TFS cannot be reached.
"""

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QHelpEvent
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolTip,
    QVBoxLayout,
)

from wta import icons
from wta.db import tfs as store
from wta.db import workbooks as wb
from wta.designer.layout import tfs_id_of
from wta.designer.tfs_links import LookupWorker, TfsLinksBar
from wta.tfs.backlogs import Backlog, BacklogLink


class EditIconDelegate(QStyledItemDelegate):
    """Draws a pencil at the right of every row and reports clicks on it."""

    clicked = Signal(object)  # the row's QModelIndex

    def __init__(self, tooltip: str, parent=None) -> None:
        super().__init__(parent)
        self.tooltip = tooltip
        self.enabled = False

    def initStyleOption(self, option: QStyleOptionViewItem, index) -> None:  # noqa: N802 (Qt)
        super().initStyleOption(option, index)
        if self.enabled:
            option.features |= QStyleOptionViewItem.ViewItemFeature.HasDecoration
            option.icon = icons.themed_icon("pencil")
            option.decorationSize = QSize(16, 16)
            option.decorationPosition = QStyleOptionViewItem.Position.Right
            option.decorationAlignment = Qt.AlignmentFlag.AlignCenter

    def icon_rect(self, option: QStyleOptionViewItem, index):
        full = QStyleOptionViewItem(option)
        self.initStyleOption(full, index)
        style = full.widget.style()
        return style.subElementRect(QStyle.SubElement.SE_ItemViewItemDecoration, full, full.widget)

    def editorEvent(self, event, model, option, index) -> bool:  # noqa: N802 (Qt)
        if (self.enabled and event.type() == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.LeftButton
                and self.icon_rect(option, index).contains(event.position().toPoint())):
            self.clicked.emit(index)
            return True
        return super().editorEvent(event, model, option, index)

    def helpEvent(self, event: QHelpEvent, view, option, index) -> bool:  # noqa: N802 (Qt)
        if self.enabled and index.isValid() and self.icon_rect(option, index).contains(event.pos()):
            QToolTip.showText(event.globalPos(), self.tooltip, view)
            return True
        return super().helpEvent(event, view, option, index)


class TfsIdDialog(QDialog):
    def __init__(self, bar: TfsLinksBar, backlog: wb.BacklogView, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("TFS ID")
        self.bar = bar
        self.backlog = backlog
        self.saved: BacklogLink | None = None  # what TFS has under the saved ID, when it was found
        self._asked: Backlog | None = None  # being looked up
        self._doubtful: BacklogLink | None = None  # looked up with a problem; empty link when TFS was not reached

        heading = QLabel(f"#{backlog.number}  {backlog.title}")
        heading.setTextFormat(Qt.TextFormat.PlainText)
        heading.setWordWrap(True)
        self.edit = QLineEdit(str(backlog.tfs_id or ""), placeholderText="e.g. 324717")
        self.edit.setAccessibleName("TFS ID")
        self.edit.selectAll()
        hint = QLabel(f"The workbook has {backlog.sheet_tfs_id}. Leave the field empty to use that."
                      if backlog.sheet_tfs_id else "The workbook has no TFS ID for this backlog.")
        hint.setProperty("muted", True)
        hint.setWordWrap(True)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)  # may hold text from the server
        self.message.setWordWrap(True)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.save_button = buttons.button(QDialogButtonBox.StandardButton.Save)
        self.save_button.setMinimumWidth(130)  # also fits "Save anyway"
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        form = QFormLayout()
        form.addRow("TFS ID", self.edit)
        layout = QVBoxLayout(self)
        layout.addWidget(heading)
        layout.addLayout(form)
        layout.addWidget(hint)
        layout.addWidget(self.message)
        layout.addStretch(1)
        layout.addWidget(buttons)
        self.setMinimumWidth(460)

        self.worker = LookupWorker()
        self.worker.done.connect(self._found)
        self.edit.textEdited.connect(lambda _text: self._reset())
        self._reset()

    def _reset(self) -> None:
        self._asked = self._doubtful = None
        self.save_button.setText("Save")
        self.save_button.setEnabled(True)
        self.message.setText("Save checks the ID in TFS first.")

    def save(self) -> None:
        text = self.edit.text().strip()
        tfs_id = tfs_id_of(text)
        if text and tfs_id is None:
            self.message.setText("⚠ A TFS ID is a number, for example 324717.")
            return
        if self._doubtful is not None or tfs_id is None:  # nothing to ask, or "Save anyway"
            self._store(tfs_id, self._doubtful)
            return
        client, error = self.bar.client()
        if client is None:
            self._doubt(BacklogLink(self.backlog.id), f"TFS could not be asked. {error}")
            return
        self._asked = Backlog(self.backlog.id, tfs_id, self.backlog.title)
        self.save_button.setEnabled(False)
        self.message.setText(f"Checking {tfs_id} in TFS…")
        self.worker.start(self._asked, client, [self._asked])

    def _found(self, asked: Backlog, links: list[BacklogLink] | None, error: str) -> None:
        if asked != self._asked:  # another ID was typed meanwhile, or the dialog was cancelled
            return
        self._asked = None
        if links is None:
            self._doubt(BacklogLink(self.backlog.id), f"TFS could not be asked. {error}")
        elif links[0].problem:
            [link] = links
            found = f"TFS {link.tfs_id}: {link.title}. " if link.tfs_id else ""
            self._doubt(link, found + link.problem)
        else:
            self._store(asked.tfs_id, links[0])

    def _doubt(self, link: BacklogLink, message: str) -> None:
        self._doubtful = link
        self.message.setText(f"⚠ {message}")
        self.save_button.setText("Save anyway")
        self.save_button.setEnabled(True)

    def _store(self, tfs_id: int | None, link: BacklogLink | None) -> None:
        wb.set_manual_tfs_id(self.bar.db, self.backlog.id, tfs_id if tfs_id != self.backlog.sheet_tfs_id else None)
        if link is not None and link.asked_id:
            store.save_backlog_links(self.bar.db, [link])  # so the list need not ask again
            self.saved = link if link.tfs_id else None
        self.accept()

    def done(self, result: int) -> None:
        self._asked = None
        super().done(result)
