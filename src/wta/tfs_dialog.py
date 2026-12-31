"""Tools → TFS connection: server, project and personal access token, with Test connection."""

import json
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QDate, QObject, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from wta import snackbar
from wta.db import Database
from wta.db import tfs as store
from wta.db.models import utcnow
from wta.tfs import check
from wta.tfs.client import TfsClient, address_problem, is_unencrypted, split_address, without_project
from wta.tfs.credentials import CredentialError, TokenVault

DEFAULT_DAYS = 30  # the lifetime TFS suggests for a new token


class _Tester(QObject):
    """Runs the checks off the UI thread."""

    progress = Signal(str, bool, str)
    done = Signal(dict)

    def start(self, client: TfsClient, backlog_id: int | None) -> None:
        def work() -> None:
            try:
                self.done.emit(check.run_checks(client, backlog_id, self.progress.emit))
            except RuntimeError:  # the app closed meanwhile
                pass
        threading.Thread(target=work, daemon=True).start()


class TfsDialog(QDialog):
    def __init__(self, db: Database, reports_dir: Path, vault: TokenVault | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.db = db
        self.reports_dir = reports_dir
        self.vault = vault or TokenVault()
        self.report: dict = {}
        self._testing: tuple[str, str, str] | None = None  # what is being tested: address, project, token
        self._passed: tuple[str, str, str] | None = None  # what the last successful test used
        self.setWindowTitle("TFS connection")
        self.setMinimumWidth(620)

        self.address = QLineEdit(placeholderText="e.g. https://tfs.example.local/DefaultCollection")
        self.address.setToolTip("The server with the collection name. You can paste the address of a board: "
                                "the project is then filled in too.")
        self.address.editingFinished.connect(self._tidy_address)
        self.project = QLineEdit(placeholderText="The project's name in TFS")
        self.token = QLineEdit(echoMode=QLineEdit.EchoMode.Password)
        self.token.setToolTip("In TFS: your picture → Security → Personal access tokens → New token, "
                              "with the scope “Work Items: Read & write”.")
        self.expires = QDateEdit(calendarPopup=True, displayFormat="yyyy-MM-dd")
        self.expires.setDate(QDate.currentDate().addDays(DEFAULT_DAYS))
        self.expires.setEnabled(False)
        self.expires.setToolTip("The expiry date you chose in TFS. The app reminds you a week before.")
        self.remind = QCheckBox("Remind me before it expires on")
        self.remind.toggled.connect(self.expires.setEnabled)
        expiry = QHBoxLayout()
        expiry.addWidget(self.remind)
        expiry.addWidget(self.expires, 1)
        self.backlog = QLineEdit(placeholderText="Optional: a backlog item's ID, to check the link to it")

        form = QFormLayout()
        form.addRow("Collection address", self.address)
        form.addRow("Project", self.project)
        form.addRow("Personal access token", self.token)
        form.addRow("Token expiry", expiry)
        form.addRow("Test with backlog item", self.backlog)

        self.http_note = self._note("This address is not encrypted (http): anyone on the way to the server can read "
                                    "your token. Use it only inside your company network.")
        self.http_ok = QCheckBox("I understand, use http for this server")
        self.problem = self._note("")
        self.status = self._note("")
        self.status.setMinimumHeight(self.status.fontMetrics().height() + 8)

        self.results = QPlainTextEdit(readOnly=True)
        self.results.setPlaceholderText("Test connection shows here what the server accepts. "
                                        "It saves nothing on the server.")
        self.results.setMinimumHeight(190)
        self.results.setAccessibleName("Test results")

        self.test_button = QPushButton("Test connection")
        self.report_button = QPushButton("Save test report…", enabled=False)
        self.report_button.setToolTip("Writes what the test found to a file. It has the text of up to three work "
                                      "items, and never the token.")
        self.remove_button = QPushButton("Remove connection")
        self.test_button.clicked.connect(self.test)
        self.report_button.clicked.connect(self._save_report)
        self.remove_button.clicked.connect(self._remove)
        row = QHBoxLayout()
        row.addWidget(self.test_button)
        row.addWidget(self.report_button)
        row.addStretch(1)
        row.addWidget(self.remove_button)

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.save_button = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        self.buttons.accepted.connect(self._save)
        self.buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        for widget in (self.http_note, self.http_ok, self.problem):
            layout.addWidget(widget)
        layout.addLayout(row)
        layout.addWidget(self.results, 1)
        layout.addWidget(self.status)
        layout.addWidget(self.buttons)

        self.tester = _Tester()
        self.tester.progress.connect(self._show_check)
        self.tester.done.connect(self._tested)

        self._fill(store.load(db))
        for field in (self.address, self.project, self.token, self.backlog):
            field.textChanged.connect(self._update)
        self.http_ok.toggled.connect(self._update)
        self._update()

    @staticmethod
    def _note(text: str) -> QLabel:
        label = QLabel(text)
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)  # may hold text from the server
        return label

    def _fill(self, connection) -> None:
        self.saved = connection
        self.remove_button.setEnabled(connection is not None)
        if connection is None:
            return
        self.address.setText(connection.collection_url)
        self.project.setText(connection.project)
        self.http_ok.setChecked(is_unencrypted(connection.collection_url))  # accepted when it was saved
        if connection.token_expires:
            self.expires.setDate(QDate(connection.token_expires))
            self.remind.setChecked(True)
        if connection.checked_at:
            who = f" as {connection.display_name}" if connection.display_name else ""
            self.status.setText(f"Last tested {connection.checked_at:%Y-%m-%d}{who}, API {connection.api_version}.")

    # ---- the form

    def _tidy_address(self) -> None:
        collection, project = split_address(self.address.text())
        self.address.setText(collection)
        if project:
            self.project.setText(project)

    def _values(self) -> tuple[str, str]:
        return self.address.text().strip().rstrip("/"), self.project.text().strip()

    def _token(self) -> str:
        """The typed token, or the saved one when the address it was saved for is unchanged."""
        typed = self.token.text().strip()
        if typed:
            return typed
        try:
            return self.vault.load(self._values()[0]) or ""
        except CredentialError:
            return ""

    def _form_problem(self) -> str:
        address, project = self._values()
        if not address:
            return "Enter the collection address."
        if problem := address_problem(address):
            return problem
        if not project:
            return "Enter the project."
        if not self._token():
            return "Paste your personal access token."
        if is_unencrypted(address) and not self.http_ok.isChecked():
            return "Tick the box to use an http address."
        backlog = self.backlog.text().strip()
        if backlog and not (backlog.isascii() and backlog.isdigit()):
            return "The backlog item's ID is a number."
        return ""

    def _update(self) -> None:
        unencrypted = is_unencrypted(self.address.text())
        self.http_note.setVisible(unencrypted)
        self.http_ok.setVisible(unencrypted)
        problem = self._form_problem()
        self.problem.setText(problem)
        self.problem.setVisible(bool(problem))
        has_saved = not self.token.text() and bool(self._token())
        self.token.setPlaceholderText("Saved. Paste a new one to replace it" if has_saved else "Paste it from TFS")
        busy = self._testing is not None
        self.save_button.setEnabled(not problem and not busy)
        self.test_button.setEnabled(not problem and not busy)
        self.test_button.setText("Testing…" if busy else "Test connection")
        self._fit()

    def _fit(self) -> None:
        """Grow to the full height: the wrapped notes are not part of a dialog's own minimum height."""
        self.layout().activate()
        needed = self.layout().totalHeightForWidth(self.width())
        if self.height() < needed:
            self.resize(self.width(), needed)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._fit()

    # ---- testing

    def test(self) -> None:
        if self._form_problem():
            return
        address, project = self._values()
        backlog = self.backlog.text().strip()
        self._testing = (address, project, self._token())
        self._passed = None
        self.report = {}
        self.results.clear()
        self.report_button.setEnabled(False)
        self.status.setText("")
        self._update()
        self.tester.start(TfsClient(*self._testing), int(backlog) if backlog else None)

    def _show_check(self, name: str, ok: bool, detail: str) -> None:
        self.results.appendPlainText(f"{'✓' if ok else '✗'} {name}" + (f": {detail}" if detail else ""))

    def _tested(self, report: dict) -> None:
        self.report = report
        failed = sum(not entry["ok"] for entry in report.values())
        signed_in = report.get(check.SIGN_IN, {}).get("ok", False)
        address, project, token = self._testing
        self._passed = self._testing if signed_in else None
        self._testing = None
        not_found = report.get(check.SIGN_IN, {}).get("status") == 404
        if not_found and (shorter := without_project(address, project)) and self._values() == (address, project):
            self.token.setText(token)  # a saved token belongs to the old address; this is the same server
            self.address.setText(shorter)
            self.test()
            self.results.appendPlainText("The project was removed from the end of the collection address.")
            return
        self.report_button.setEnabled(bool(report))
        if not signed_in:
            hint = (" The collection address ends with the collection's name, for example "
                    "http://server:8080/DefaultCollection, without the project.") if not_found else ""
            self.status.setText("Not connected. Nothing was saved on the server." + hint)
        else:
            user = self._found_user()
            text = f"Connected{f' as {user}' if user else ''}, API {self._found_version()}."
            self.status.setText(text + (f" {failed} of {len(report)} checks failed." if failed else
                                        " Every check passed."))
        self._update()

    def _found_version(self) -> str:
        return self.report[check.SIGN_IN]["result"]["api_version"]

    def _found_user(self) -> str | None:
        return self.report.get("Signed-in user", {}).get("result")

    def _save_report(self) -> None:
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        path, _ = QFileDialog.getSaveFileName(self, "Save test report", str(self.reports_dir / "tfs-check.json"),
                                              "JSON (*.json)")
        if not path:
            return
        try:
            Path(path).write_text(json.dumps(self.report, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError as error:
            QMessageBox.warning(self, "Save test report", f"The report could not be saved: {error}")
            return
        self.status.setText(f"Report saved: {path}")

    # ---- saving

    def _save(self) -> None:
        if self._form_problem() or self._testing:
            return
        address, project = self._values()
        token = self._token()
        expires = self.expires.date().toPython() if self.remind.isChecked() else None
        found: dict = {}
        if self._passed == (address, project, token):
            found = {"api_version": self._found_version(), "display_name": self._found_user(), "checked_at": utcnow()}
        elif self.saved and (self.saved.collection_url, self.saved.project) == (address, project) \
                and not self.token.text().strip():
            found = {name: getattr(self.saved, name) for name in ("api_version", "display_name", "checked_at")}
        try:
            self.vault.save(address, token)
        except CredentialError as error:
            QMessageBox.warning(self, "TFS connection", str(error))
            return
        store.save(self.db, store.ConnectionInput(
            address, project, expires, **found))
        self.token.clear()
        snackbar.show(self, "TFS connection saved." if found else "TFS connection saved. It has not been tested yet.")
        self.accept()

    def _remove(self) -> None:
        text = ("Remove the TFS connection and delete its token from this PC?\n\nNothing changes in TFS. The token "
                "itself stays valid there until it expires or you revoke it.")
        if store.link_counts(self.db):
            text += ("\n\nThe app keeps which test cases and bugs are already in TFS, so that exporting them after you "
                     "connect again updates them. Tools → Clean up and back up can forget that too.")
        if QMessageBox.question(self, "Remove connection", text) != QMessageBox.StandardButton.Yes:
            return
        try:
            self.vault.remove()
        except CredentialError as error:
            QMessageBox.warning(self, "TFS connection", str(error))
            return
        store.remove(self.db)
        snackbar.show(self, "TFS connection removed.")
        self.accept()


def expiry_reminder(db: Database) -> str:
    return store.expiry_message(store.load(db), datetime.now().date())
