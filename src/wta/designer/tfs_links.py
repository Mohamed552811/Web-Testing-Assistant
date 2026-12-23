"""The TFS line under the backlog list: looks up the workbook's backlogs in TFS and keeps what was found.

Nothing is shown without a saved connection. Results are stored, so they stay visible when TFS cannot be reached.
"""

import threading

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QLabel, QPushButton, QVBoxLayout, QWidget

from wta import icons
from wta.db import Database
from wta.db import tfs as store
from wta.tfs.backlogs import Backlog, BacklogLink, item_url, lookup
from wta.tfs.client import VERSIONS, TfsClient, TfsError
from wta.tfs.credentials import CredentialError, TokenVault


class LookupWorker(QObject):
    done = Signal(object, object, str)  # key, links (or None), error

    def start(self, key: object, client: TfsClient, backlogs: list[Backlog]) -> None:
        def work() -> None:
            links, error = None, ""
            try:
                links = lookup(client, backlogs)
            except TfsError as exc:
                error = str(exc)
            except (KeyError, TypeError, AttributeError):
                error = "The server's answer was not in the expected form."
            try:
                self.done.emit(key, links, error)
            except RuntimeError:  # the app closed meanwhile
                pass
        threading.Thread(target=work, daemon=True).start()


class TfsLinksBar(QWidget):
    updated = Signal()

    def __init__(self, db: Database, vault: TokenVault | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.db = db
        self.vault = vault or TokenVault()
        self.backlogs: list[Backlog] = []
        self.links: dict[int, BacklogLink] = {}
        self.connection = None
        self.busy = False
        self.error = ""

        self.label = QLabel()
        self.label.setWordWrap(True)
        self.label.setTextFormat(Qt.TextFormat.PlainText)  # may hold text from the server
        self.label.setProperty("muted", True)
        self.refresh_button = QPushButton("Refresh from TFS")
        self.refresh_button.setToolTip("Look up every backlog of this workbook in TFS by its TFS ID. "
                                       "Only the IDs are sent.")
        icons.set_icon(self.refresh_button, "rotate-ccw")
        self.refresh_button.clicked.connect(self.refresh)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.label)
        layout.addWidget(self.refresh_button)

        self.worker = LookupWorker()
        self.worker.done.connect(self._found)
        self.hide()

    def _key(self) -> tuple[str, str] | None:
        return (self.connection.collection_url, self.connection.project) if self.connection else None

    def set_backlogs(self, backlogs: list[Backlog]) -> None:
        """Show what is known about this workbook's backlogs, and look up the ones never asked about."""
        self.backlogs = backlogs
        self.error = ""
        self.connection = store.load(self.db)
        self.links = store.backlog_links(self.db, backlogs) if self.connection else {}
        self._show()
        if any(b.id not in self.links for b in backlogs):
            self.refresh()

    def url(self, backlog_id: int) -> str:
        link = self.links.get(backlog_id)
        return item_url(self.connection.collection_url, link) if link and link.tfs_id and self.connection else ""

    def client(self) -> tuple[TfsClient | None, str]:
        """A client for the saved connection, or None and why there is none."""
        if self.connection is None:
            return None, "There is no TFS connection."
        try:
            token = self.vault.load(self.connection.collection_url)
        except CredentialError as error:
            return None, str(error)
        if not token:
            return None, "No saved token. Open Tools → TFS connection and paste one."
        return TfsClient(*self._key(), token, self.connection.api_version or VERSIONS[-1]), ""

    def refresh(self) -> None:
        if self.connection is None or self.busy or not self.backlogs:
            return
        client, self.error = self.client()
        if client is None:
            self._show()
            return
        self.busy = True
        self._show()
        self.worker.start(self._key(), client, self.backlogs)

    def _found(self, key: tuple[str, str], links: list[BacklogLink] | None, error: str) -> None:
        self.busy = False
        if key != self._key():  # the connection changed while it was asked
            if self.connection is not None:
                self.set_backlogs(self.backlogs)
            return
        self.error = error
        if links is not None:
            store.save_backlog_links(self.db, links)
            self.links = store.backlog_links(self.db, self.backlogs)
        self._show()
        asked = {(link.backlog_id, link.asked_id) for link in links or ()}
        if links is not None and any(b.id not in self.links and (b.id, b.tfs_id or 0) not in asked
                                     for b in self.backlogs):
            self.refresh()  # another workbook was opened, or an ID changed, meanwhile

    def _show(self) -> None:
        self.setVisible(self.connection is not None and bool(self.backlogs))
        self.refresh_button.setEnabled(not self.busy)
        linked = sum(1 for link in self.links.values() if link.tfs_id and not link.problem)
        without = sum(1 for link in self.links.values() if not link.asked_id)
        doubtful = sum(1 for link in self.links.values() if link.problem and link.asked_id)
        if self.busy:
            text = "Looking up the backlogs in TFS…"
        elif self.error:
            text = f"TFS could not be asked. {self.error}"
        else:
            text = f"TFS: {linked} of {len(self.backlogs)} linked" + (f", {doubtful} to check" if doubtful else "") \
                + (f", {without} without a TFS ID" if without else "")
        self.label.setText(text)
        self.updated.emit()
