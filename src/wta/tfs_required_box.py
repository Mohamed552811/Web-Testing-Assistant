"""Inputs for the fields a TFS project requires and the app cannot fill in itself (see wta.tfs.required)."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QGridLayout, QLabel, QLineEdit, QVBoxLayout, QWidget

from wta.tfs.required import DAY, RequiredField, value_of

CHOOSE = "Choose…"
COLUMNS = 2  # inputs beside each other


def field_input(field: RequiredField, text: str, changed, nothing: str = CHOOSE) -> QComboBox | QLineEdit:
    """A list when the field has options, otherwise a text box. `nothing` is the first entry of the list."""
    if field.values:
        box = QComboBox()
        box.addItems([nothing, *field.values])
        box.setCurrentIndex(max(0, box.findText(text, Qt.MatchFlag.MatchExactly)))
        box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        box.setMinimumContentsLength(14)
        box.currentIndexChanged.connect(lambda _index: changed())
    else:
        box = QLineEdit(text, placeholderText={DAY: "2026-12-31", "integer": "A whole number", "double": "A number",
                                               "identity": "Name or email in TFS"}.get(field.type, ""))
        box.textChanged.connect(lambda _text: changed())
    box.setAccessibleName(field.name)
    return box


def input_text(box: QComboBox | QLineEdit) -> str:
    """What is filled in, or an empty text."""
    if isinstance(box, QComboBox):
        return box.currentText() if box.currentIndex() > 0 else ""
    return box.text().strip()


class RequiredBox(QWidget):
    changed = Signal()

    def __init__(self, what: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.fields: list[RequiredField] = []
        self.inputs: dict[str, QComboBox | QLineEdit] = {}
        self.remembered: dict[str, str] = {}
        note = QLabel(f"Your TFS project also requires these. They are used for every new {what} in this export:")
        note.setWordWrap(True)
        self.grid = QGridLayout()
        for column in range(COLUMNS):
            self.grid.setColumnStretch(column * 2 + 1, 1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(note)
        layout.addLayout(self.grid)
        self.hide()

    def add(self, fields: list[RequiredField]) -> None:
        for field in fields:
            if field.ref in self.inputs:
                continue
            place = len(self.fields)
            self.fields.append(field)
            box = field_input(field, self.remembered.get(field.ref, ""), self.changed.emit)
            label = QLabel(field.name)
            label.setTextFormat(Qt.TextFormat.PlainText)  # from the server
            row, column = divmod(place, COLUMNS)
            self.grid.addWidget(label, row, column * 2)
            self.grid.addWidget(box, row, column * 2 + 1)
            self.inputs[field.ref] = box
        self.setVisible(bool(self.fields))
        self.changed.emit()

    def texts(self) -> dict[str, str]:
        """What is filled in, to remember for the next export."""
        return {ref: text for ref, box in self.inputs.items() if (text := input_text(box))}

    def values(self) -> dict:
        """{reference name: value}. Raises ValueError with a message about the first input that is not usable."""
        texts = self.texts()
        return {field.ref: value_of(field, texts.get(field.ref, "")) for field in self.fields}

    def problem(self) -> str:
        try:
            self.values()
        except ValueError as error:
            return str(error)
        return ""


def refused_text(fields: list[RequiredField]) -> str:
    names = ", ".join(f.name for f in fields)
    return f"Nothing was sent. TFS still needs, or does not accept: {names}. Fill them in and export again."