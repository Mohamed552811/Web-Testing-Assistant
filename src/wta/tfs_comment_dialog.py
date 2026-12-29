"""Add the reviewed retest result to the TFS bug as a comment. The user sees and can change the text and choose the
screenshots first; the bug's state is never changed."""

from datetime import date
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from wta import icons
from wta.db import Database, tfs_bugs
from wta.db import scenarios as sc
from wta.db import store as sessions
from wta.db import tfs as store
from wta.db.models import Scenario, Step, StepStatus
from wta.results import HIGHLIGHT_SUFFIX
from wta.runner import make_redactor
from wta.tfs import retest
from wta.tfs.backlogs import web_url
from wta.tfs.client import TfsError
from wta.tfs.credentials import TokenVault, client_for
from wta.tfs_worker import TfsWorker

RESULT_TEXT = {retest.Verdict.PASSED: "Passed", retest.Verdict.FAILED: "Failed",
               retest.Verdict.UNCLEAR: "Not completed (blocked or not run steps)"}


def _screenshots(steps: list[Step]) -> list[tuple[str, Path]]:
    """(name for TFS, file) of the steps that did not pass; the app's marked copy when there is one."""
    found = []
    for step in steps:
        paths = [p for s in step.screenshots if (p := Path(s.file_path)).is_file()]
        if step.final_status != StepStatus.PASS and paths:
            path = next((p for p in paths if p.name.endswith(HIGHLIGHT_SUFFIX)), paths[0])
            found.append((f"retest-step-{step.order}{path.suffix.lower()}", path))
    return found


class TfsCommentDialog(QDialog):
    def __init__(self, db: Database, scenario: Scenario, vault: TokenVault | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Comment on TFS bug")
        self.db, self.scenario = db, scenario
        self.bug = tfs_bugs.bug_of(db, scenario.id)
        self.connection = store.load(db)
        self.sending = False
        steps = sc.scenario_steps(db, scenario.id)
        session = sessions.load_session(db, scenario.session_id)
        self.verdict = retest.verdict(steps)
        redact = make_redactor(*sessions.session_passwords(session))

        title = QLabel(f"{self.bug.tfs_id}  {self.bug.title}")
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setWordWrap(True)
        self.text = QPlainTextEdit(redact(retest.comment_text(steps, session.target_url, date.today())))
        self.text.setAccessibleName("Comment")
        self.files = QListWidget()
        self.files.setAccessibleName("Screenshots to attach")
        self.files.setMaximumHeight(110)
        for name, path in _screenshots(steps):
            item = QListWidgetItem(name)
            item.setData(Qt.ItemDataRole.UserRole, str(path))
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self.files.addItem(item)
        form = QFormLayout()
        form.addRow("Bug", title)
        form.addRow("Retest result", QLabel(RESULT_TEXT[self.verdict]))
        form.addRow("Comment", self.text)
        if self.files.count():
            form.addRow("Attach", self.files)
        note = QLabel("Everyone who can see the bug can read the comment"
                      + (" and see the screenshots. Double-click one to look at it first." if self.files.count()
                         else ".") + " The bug's state stays as it is.")
        note.setWordWrap(True)
        note.setProperty("muted", True)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)  # may hold text from the server
        self.message.setWordWrap(True)
        self.open_button = QPushButton("Open in TFS")
        icons.set_icon(self.open_button, "globe")
        self.send_button = QPushButton("Add comment")
        self.send_button.setProperty("primary", True)
        self.send_button.setMinimumWidth(140)
        self.cancel_button = QPushButton("Cancel")
        for button in (self.open_button, self.send_button, self.cancel_button):
            button.setAutoDefault(False)
        buttons = QHBoxLayout()
        buttons.addWidget(self.open_button)
        buttons.addStretch(1)
        buttons.addWidget(self.send_button)
        buttons.addWidget(self.cancel_button)
        layout = QVBoxLayout(self)
        layout.addLayout(form, 1)
        layout.addWidget(note)
        layout.addWidget(self.message)
        layout.addLayout(buttons)
        self.resize(720, 520)

        self.text.textChanged.connect(self._update)
        self.files.itemDoubleClicked.connect(
            lambda item: QDesktopServices.openUrl(QUrl.fromLocalFile(item.data(Qt.ItemDataRole.UserRole))))
        self.open_button.clicked.connect(lambda: QDesktopServices.openUrl(
            QUrl(web_url(self.bug.collection_url, self.bug.project, self.bug.tfs_id))))
        self.send_button.clicked.connect(self.send)
        self.cancel_button.clicked.connect(self.reject)
        self.worker = TfsWorker()
        self.worker.done.connect(self._sent)
        self.client, error = client_for(self.connection, vault or TokenVault())
        if self.client is not None and self.connection.collection_url != self.bug.collection_url:
            self.client = None
            error = f"This bug was imported from {self.bug.collection_url}, but the app is now connected to " \
                    f"{self.connection.collection_url}. Import the bug again to comment on it here."
        last = tfs_bugs.last_comment(db, scenario.id)
        if self.client is None:
            self.message.setText(f"⚠ {error}")
        elif last is not None:
            self.message.setText(f"⚠ You already commented on this bug from this scenario "
                                 f"({last.commented_at:%Y-%m-%d %H:%M} UTC). This adds another comment.")
        self._update()

    def _update(self) -> None:
        self.send_button.setEnabled(self.client is not None and not self.sending
                                    and bool(self.text.toPlainText().strip()))
        self.send_button.setText("Adding…" if self.sending else "Add comment")
        for widget in (self.text, self.files, self.cancel_button):
            widget.setEnabled(not self.sending)

    def send(self) -> None:
        text, files = self.text.toPlainText(), []
        try:
            for i in range(self.files.count()):
                item = self.files.item(i)
                if item.checkState() == Qt.CheckState.Checked:
                    files.append((item.text(), Path(item.data(Qt.ItemDataRole.UserRole)).read_bytes()))
        except OSError as error:
            self.message.setText(f"⚠ A screenshot could not be read: {error}")
            return
        self.sending = True
        self.message.setText("Adding the comment to the bug…")
        self._update()
        self.worker.start("comment", lambda: retest.send(self.client, self.bug.tfs_id, text, files))

    def _sent(self, _name: str, _result, error: TfsError | None) -> None:
        self.sending = False
        if error is None:
            tfs_bugs.record_comment(self.db, self.bug.id, self.scenario.id, self.verdict.value)
            self.accept()
            return
        unsure = " The comment may still have arrived: look at the bug before you try again." \
            if error.status in (0, 200) else ""
        self.message.setText(f"⚠ {error}{unsure}")
        self._update()

    def reject(self) -> None:
        if not self.sending:  # the answer decides whether the comment is there
            super().reject()