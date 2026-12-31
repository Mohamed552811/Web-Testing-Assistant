"""The smoke page form for a backlog item from TFS: the tester reads the requirements and adds the page's address."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QDialogButtonBox, QLabel, QWidget

from wta.db.pictures import MAX_PICTURES, PictureDraft
from wta.db.scenarios import SmokePageInput
from wta.db.tfs_pbis import SavedPage
from wta.scenario_dialogs import SmokePageDialog
from wta.tfs.pbis import PbiContent, name_start, picture_caption


class PbiPageDialog(SmokePageDialog):
    def __init__(self, pbi: PbiContent, saved: list[SavedPage], url: str, login: bool, accounts: list,
                 place: tuple[int, int] = (1, 1), parent: QWidget | None = None) -> None:
        """saved: the pages made from this item earlier; url and login: what a new page starts with."""
        super().__init__(parent, accounts=accounts)
        self.pbi, self.saved = pbi, saved
        self._start = SmokePageInput(pbi.page_name, url, login_needed=login, requirements=pbi.requirements)
        self.setWindowTitle(f"Smoke page for backlog item {pbi.id}"
                            + (f" ({place[0]} of {place[1]})" if place[1] > 1 else ""))
        self.requirements.setFixedHeight(190)
        self.which = QComboBox()
        self.which.setAccessibleName("Page to save")
        self.which.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        for page in saved:
            self.which.addItem(f"Update: {page.page.page_name} — {page.page.url}")
        self.which.addItem("Add another page for this item")
        self.which.setVisible(bool(saved))
        self.note = QLabel()
        self.note.setTextFormat(Qt.TextFormat.PlainText)  # may hold text from the server
        self.note.setWordWrap(True)
        self.layout().insertWidget(0, self.which)
        self.layout().insertWidget(1, self.note)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText("Save page")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Skip")
        self.which.currentIndexChanged.connect(self._show)
        self._show(0)
        self.url.setFocus()
        self.url.selectAll()

    def item_id(self) -> int | None:
        """The library page to update, or None for a new one."""
        page = self._chosen()
        return page.item_id if page else None

    def _chosen(self) -> SavedPage | None:
        index = self.which.currentIndex()
        return self.saved[index] if 0 <= index < len(self.saved) else None

    def _show(self, _index: int) -> None:
        chosen, notes = self._chosen(), []
        if chosen is None:
            self.show_data(self._start)
            self.pictures_box.set_pictures(self.pbi.pictures)
            notes.append("Set the URL to the page this backlog item is about. It now shows the session's address.")
        else:
            mine = chosen.page
            renamed = not mine.page_name.startswith(name_start(self.pbi.id))
            self.show_data(SmokePageInput(
                mine.page_name if renamed else self.pbi.page_name, mine.url, mine.how_to_reach, mine.login_needed,
                mine.page_information, mine.expected_elements, self.pbi.requirements or mine.requirements))
            self.pictures_box.set_pictures(self._with_own_pictures(chosen.pictures))
            self.run_as.setCurrentIndex(max(0, self.run_as.findData(chosen.account_id)))
            if self.pbi.requirements and mine.requirements != self.pbi.requirements:
                notes.append("⚠ The requirements saved in the app are different. This is the text from TFS now; "
                             "saving replaces the saved one.")
        if self.pbi.note:
            notes.append(f"⚠ {self.pbi.note}")
        self.note.setText("\n".join(notes))
        self.note.setVisible(bool(notes))

    def _with_own_pictures(self, before: list[PictureDraft]) -> list[PictureDraft]:
        """The pictures from TFS now, and the ones the tester added to the page."""
        now = list(self.pbi.pictures)
        known = {p.data for p in now}
        own = [p for p in before if p.data not in known and p.caption != picture_caption(self.pbi.id)]
        return (now + own)[:MAX_PICTURES]
