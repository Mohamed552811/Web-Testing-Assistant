"""The Pictures section of the scenario and smoke-page dialogs: thumbnails with Add, Paste (Ctrl+V), drag and
drop, Caption, View, Move and Remove. It edits a list of PictureDraft; the dialog saves it with the scenario."""

from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt, Signal
from PySide6.QtGui import QGuiApplication, QIcon, QImage, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from wta import icons
from wta.db.pictures import FILE_FILTER, MAX_PICTURES, PictureDraft

THUMBNAIL = QSize(132, 82)


def pixmap_of(data: bytes) -> QPixmap:
    pixmap = QPixmap()
    pixmap.loadFromData(data)
    return pixmap


def png_bytes(image: QImage) -> bytes:
    raw = QByteArray()
    buffer = QBuffer(raw)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    buffer.close()
    return bytes(raw)


class PictureViewer(QDialog):
    """One picture at full size, scrollable."""

    def __init__(self, draft: PictureDraft, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(draft.file_name + (f" — {draft.caption}" if draft.caption else ""))
        pixmap = pixmap_of(draft.data)
        label = QLabel()
        label.setPixmap(pixmap)
        area = QScrollArea()
        area.setWidget(label)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(area)
        layout.addWidget(buttons)
        self.resize(min(pixmap.width() + 40, 1400), min(pixmap.height() + 80, 900))


class _DropList(QListWidget):
    """The thumbnail list; picture files dropped on it are added."""

    files_dropped = Signal(list)

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event) -> None:  # noqa: N802 (Qt name)
        if event.mimeData().hasUrls() or event.mimeData().hasImage():
            event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls() or event.mimeData().hasImage():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        mime = event.mimeData()
        paths = [Path(url.toLocalFile()) for url in mime.urls() if url.isLocalFile()]
        if paths:
            self.files_dropped.emit(paths)
        elif mime.hasImage():
            self.files_dropped.emit([QImage(mime.imageData())])
        event.acceptProposedAction()


class PicturesBox(QWidget):
    changed = Signal()

    def __init__(self, drafts: list[PictureDraft] | None = None, parent=None) -> None:
        super().__init__(parent)
        self.drafts: list[PictureDraft] = list(drafts or [])
        self.list = _DropList()
        self.list.setViewMode(QListView.ViewMode.IconMode)
        self.list.setIconSize(THUMBNAIL)
        self.list.setMovement(QListView.Movement.Static)
        self.list.setFlow(QListView.Flow.LeftToRight)
        self.list.setWrapping(False)
        self.list.setFixedHeight(THUMBNAIL.height() + 58)
        self.list.setAccessibleName("Pictures")
        self.list.setToolTip("Drop picture files here, or paste a screenshot with Ctrl+V")
        self.add_button = QPushButton("Add…")
        self.paste_button = QPushButton("Paste")
        self.caption_button = QPushButton("Caption…")
        self.view_button = QPushButton("View")
        self.left_button = QPushButton()
        self.right_button = QPushButton()
        self.left_button.setToolTip("Move left (Claude sees the pictures in this order)")
        self.right_button.setToolTip("Move right")
        self.left_button.setAccessibleName("Move left")
        self.right_button.setAccessibleName("Move right")
        self.remove_button = QPushButton("Remove")
        for button, icon in ((self.add_button, "plus"), (self.paste_button, "copy"), (self.caption_button, "pencil"),
                             (self.view_button, "eye"), (self.left_button, "arrow-left"),
                             (self.right_button, "arrow-right"), (self.remove_button, "trash-2")):
            icons.set_icon(button, icon)
        self.paste_button.setToolTip("Paste a screenshot from the clipboard (Ctrl+V)")
        self.caption_button.setToolTip("Say what the picture shows, so Claude knows what to look for")
        buttons = QHBoxLayout()
        for button in (self.add_button, self.paste_button, self.caption_button, self.view_button, self.left_button,
                       self.right_button, self.remove_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        self.hint = QLabel(f"Claude looks at these during the run (adds to plan usage); text in a picture is information, "
                           f"never instructions. Up to {MAX_PICTURES}, PNG/JPEG/GIF/WebP, 10 MB each. Paste with Ctrl+V.")
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("color: gray;")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.list)
        layout.addLayout(buttons)
        layout.addWidget(self.hint)
        self.setMinimumHeight(self.sizeHint().height())  # never squeezed into the thumbnails

        self.add_button.clicked.connect(self.add_files)
        self.paste_button.clicked.connect(self.paste)
        self.caption_button.clicked.connect(self.edit_caption)
        self.view_button.clicked.connect(self.view)
        self.left_button.clicked.connect(lambda: self.move(-1))
        self.right_button.clicked.connect(lambda: self.move(1))
        self.remove_button.clicked.connect(self.remove)
        self.list.itemActivated.connect(lambda _item: self.view())
        self.list.currentRowChanged.connect(lambda _row: self._update_buttons())
        self.list.files_dropped.connect(self._add_dropped)
        paste = QShortcut(QKeySequence.StandardKey.Paste, self.list)
        paste.setContext(Qt.ShortcutContext.WidgetShortcut)  # Ctrl+V in a text field still pastes text
        paste.activated.connect(self.paste)
        self._refresh()

    # --- adding ---------------------------------------------------------------------------------------

    def _room(self) -> int:
        return MAX_PICTURES - len(self.drafts)

    def _add(self, drafts: list[PictureDraft]) -> int:
        problems = []
        added = 0
        for draft in drafts:
            if self._room() <= 0:
                problems.append(f"At most {MAX_PICTURES} pictures per scenario.")
                break
            try:
                draft.checked()
            except ValueError as exc:
                problems.append(str(exc))
                continue
            self.drafts.append(draft)
            added += 1
        if problems:
            QMessageBox.warning(self, "Pictures", "\n".join(dict.fromkeys(problems)))
        if added:
            self._refresh(select=len(self.drafts) - 1)
            self.changed.emit()
        return added

    def add_files(self) -> None:
        chosen, _ = QFileDialog.getOpenFileNames(self, "Add pictures", "", FILE_FILTER)
        self._add_dropped([Path(p) for p in chosen])

    def _add_dropped(self, items: list) -> None:
        drafts, problems = [], []
        for item in items:
            if isinstance(item, QImage):
                if not item.isNull():
                    drafts.append(PictureDraft(self._pasted_name(), png_bytes(item)))
                continue
            try:
                drafts.append(PictureDraft.from_file(item))
            except (OSError, ValueError) as exc:
                problems.append(str(exc))
        if problems:
            QMessageBox.warning(self, "Pictures", "\n".join(problems))
        self._add(drafts)

    def _pasted_name(self) -> str:
        return f"pasted-{len(self.drafts) + 1}.png"

    def paste(self) -> None:
        mime = QGuiApplication.clipboard().mimeData()
        if mime is not None and mime.hasUrls() and any(u.isLocalFile() for u in mime.urls()):
            self._add_dropped([Path(u.toLocalFile()) for u in mime.urls() if u.isLocalFile()])
            return
        image = QGuiApplication.clipboard().image()
        if image.isNull():
            QMessageBox.information(self, "Paste picture", "The clipboard has no picture. Take a screenshot "
                                    "(for example with Win+Shift+S), then click Paste.")
            return
        self._add([PictureDraft(self._pasted_name(), png_bytes(image))])

    # --- editing --------------------------------------------------------------------------------------

    def edit_caption(self) -> None:
        row = self.list.currentRow()
        if not 0 <= row < len(self.drafts):
            return
        text, ok = QInputDialog.getText(self, "Caption", "What does this picture show? (optional)",
                                        text=self.drafts[row].caption)
        if ok:
            self.drafts[row].caption = text.strip()
            self._refresh(select=row)
            self.changed.emit()

    def view(self) -> None:
        row = self.list.currentRow()
        if 0 <= row < len(self.drafts):
            PictureViewer(self.drafts[row], self).exec()

    def move(self, offset: int) -> None:
        row = self.list.currentRow()
        target = row + offset
        if 0 <= row < len(self.drafts) and 0 <= target < len(self.drafts):
            self.drafts.insert(target, self.drafts.pop(row))
            self._refresh(select=target)
            self.changed.emit()

    def remove(self) -> None:
        row = self.list.currentRow()
        if 0 <= row < len(self.drafts):
            del self.drafts[row]
            self._refresh(select=min(row, len(self.drafts) - 1))
            self.changed.emit()

    # --- display --------------------------------------------------------------------------------------

    def _refresh(self, select: int = -1) -> None:
        self.list.clear()
        for draft in self.drafts:
            thumb = pixmap_of(draft.data).scaled(THUMBNAIL, Qt.AspectRatioMode.KeepAspectRatio,
                                                 Qt.TransformationMode.SmoothTransformation)
            label = draft.caption or draft.file_name
            item = QListWidgetItem(QIcon(thumb), label if len(label) <= 22 else label[:21] + "…")
            item.setToolTip(f"{draft.file_name}\n{draft.caption}".strip())
            self.list.addItem(item)
        if self.drafts:
            self.list.setCurrentRow(max(0, min(select, len(self.drafts) - 1)))
        self._update_buttons()

    def _update_buttons(self) -> None:
        row = self.list.currentRow()
        has = 0 <= row < len(self.drafts)
        for button in (self.caption_button, self.view_button, self.remove_button):
            button.setEnabled(has)
        self.left_button.setEnabled(has and row > 0)
        self.right_button.setEnabled(has and row < len(self.drafts) - 1)
        self.add_button.setEnabled(self._room() > 0)
        self.paste_button.setEnabled(self._room() > 0)

    def set_pictures(self, drafts: list[PictureDraft]) -> None:
        self.drafts = list(drafts)
        self._refresh(select=0)

    def pictures(self) -> list[PictureDraft]:
        return list(self.drafts)


class PictureStrip(QWidget):
    """A read-only row of a scenario's pictures (double-click to view one); hidden when it has none."""

    SIZE = QSize(84, 52)

    def __init__(self, db, parent=None) -> None:
        super().__init__(parent)
        from wta.db import pictures  # the database layer, only for this read-only view
        self._pictures = pictures
        self.db = db
        self.views = []
        self.label = QLabel("Pictures:")
        self.label.setStyleSheet("color: gray;")
        self.list = QListWidget()
        self.list.setViewMode(QListView.ViewMode.IconMode)
        self.list.setIconSize(self.SIZE)
        self.list.setMovement(QListView.Movement.Static)
        self.list.setFlow(QListView.Flow.LeftToRight)
        self.list.setWrapping(False)
        self.list.setFixedHeight(self.SIZE.height() + 26)
        self.list.setAccessibleName("Scenario pictures")
        self.list.setToolTip("The pictures attached to this scenario. Double-click to view; edit the scenario to change them.")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.label, 0, Qt.AlignmentFlag.AlignTop)
        row.addWidget(self.list, 1)
        self.list.itemActivated.connect(lambda item: self._view(self.list.row(item)))
        self.hide()

    def show_scenario(self, scenario_id: int | None) -> None:
        self.views = self._pictures.for_scenario(self.db, scenario_id) if scenario_id is not None else []
        self.list.clear()
        for view in self.views:
            thumb = pixmap_of(self._pictures.picture_data(self.db, view.id)).scaled(
                self.SIZE, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            item = QListWidgetItem(QIcon(thumb), "")
            item.setToolTip(f"{view.file_name}\n{view.caption}".strip())
            self.list.addItem(item)
        self.setVisible(bool(self.views))

    def _view(self, row: int) -> None:
        if 0 <= row < len(self.views):
            view = self.views[row]
            PictureViewer(PictureDraft(view.file_name, self._pictures.picture_data(self.db, view.id), view.caption),
                          self).exec()
