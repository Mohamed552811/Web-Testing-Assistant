"""Pictures attached to scenarios, smoke pages and library items (screenshots of how a screen should look,
of a bug to re-check, and so on). Claude reads them during the run; see runner.copy_pictures and prompt.py.

A picture belongs to one scenario or one library item. Dialogs edit a list of PictureDraft and save it with
replace_*; library save and add-to-batch copy the pictures along.
"""

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import func, select

from wta.db.database import Database
from wta.db.models import ScenarioPicture
from wta.designer.xlsx_reader import image_info

MAX_PICTURES = 10
MAX_BYTES = 10 * 1024 * 1024
EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}
FILE_FILTER = "Pictures (*.png *.jpg *.jpeg *.gif *.webp)"


@dataclass
class PictureDraft:
    """A picture being edited in a dialog: from a file, the clipboard or the database."""

    file_name: str
    data: bytes = field(repr=False)
    caption: str = ""

    def checked(self) -> tuple[str, int, int]:
        """(mime, width, height); raises ValueError with a message for the user."""
        if not self.data:
            raise ValueError(f"{self.file_name} is empty.")
        if len(self.data) > MAX_BYTES:
            raise ValueError(f"{self.file_name} is larger than {MAX_BYTES // (1024 * 1024)} MB.")
        mime, width, height = image_info(self.data)
        if mime not in EXTENSIONS:
            raise ValueError(f"{self.file_name} is not a PNG, JPEG, GIF or WebP picture.")
        return mime, width, height

    @classmethod
    def from_file(cls, path: Path | str) -> "PictureDraft":
        path = Path(path)
        size = path.stat().st_size
        if size > MAX_BYTES:
            raise ValueError(f"{path.name} is larger than {MAX_BYTES // (1024 * 1024)} MB.")
        draft = cls(path.name, path.read_bytes())
        draft.checked()
        return draft


@dataclass
class PictureView:
    id: int
    position: int
    file_name: str
    mime: str
    width: int
    height: int
    size: int
    caption: str


def check_all(drafts: list[PictureDraft]) -> None:
    if len(drafts) > MAX_PICTURES:
        raise ValueError(f"At most {MAX_PICTURES} pictures per scenario.")
    for draft in drafts:
        draft.checked()


def _owner(scenario_id: int | None, item_id: int | None):
    return (ScenarioPicture.scenario_id == scenario_id) if scenario_id is not None \
        else (ScenarioPicture.library_item_id == item_id)


def _rows(orm, scenario_id: int | None = None, item_id: int | None = None) -> list[ScenarioPicture]:
    return list(orm.scalars(select(ScenarioPicture).where(_owner(scenario_id, item_id))
                            .order_by(ScenarioPicture.position, ScenarioPicture.id)))


def _view(row: ScenarioPicture) -> PictureView:
    return PictureView(row.id, row.position, row.file_name, row.mime, row.width, row.height, row.size, row.caption)


def _replace(orm, drafts: list[PictureDraft], scenario_id: int | None = None, item_id: int | None = None) -> None:
    check_all(drafts)
    for row in _rows(orm, scenario_id, item_id):
        orm.delete(row)
    orm.flush()
    for position, draft in enumerate(drafts):
        mime, width, height = draft.checked()
        orm.add(ScenarioPicture(scenario_id=scenario_id, library_item_id=item_id, position=position,
                                file_name=draft.file_name[:255], mime=mime, width=width, height=height,
                                size=len(draft.data), sha256=hashlib.sha256(draft.data).hexdigest(),
                                caption=draft.caption.strip(), data=draft.data))


def _drafts(orm, scenario_id: int | None = None, item_id: int | None = None) -> list[PictureDraft]:
    return [PictureDraft(row.file_name, row.data, row.caption) for row in _rows(orm, scenario_id, item_id)]


# --- scenarios and smoke pages ----------------------------------------------------------------------


def for_scenario(db: Database, scenario_id: int) -> list[PictureView]:
    with db.Session() as orm:
        return [_view(r) for r in _rows(orm, scenario_id=scenario_id)]


def drafts_for_scenario(db: Database, scenario_id: int) -> list[PictureDraft]:
    with db.Session() as orm:
        return _drafts(orm, scenario_id=scenario_id)


def replace_for_scenario(db: Database, scenario_id: int, drafts: list[PictureDraft]) -> None:
    with db.Session.begin() as orm:
        _replace(orm, drafts, scenario_id=scenario_id)


def counts(db: Database, scenario_ids: list[int]) -> dict[int, int]:
    """How many pictures each scenario has (scenarios without pictures are left out)."""
    if not scenario_ids:
        return {}
    with db.Session() as orm:
        rows = orm.execute(select(ScenarioPicture.scenario_id, func.count(ScenarioPicture.id))
                           .where(ScenarioPicture.scenario_id.in_(scenario_ids))
                           .group_by(ScenarioPicture.scenario_id))
        return dict(rows.all())


def total_size(db: Database) -> tuple[int, int]:
    """(number of pictures, bytes) attached to scenarios and library items, for the Clean up dialog."""
    with db.Session() as orm:
        count, size = orm.execute(select(func.count(ScenarioPicture.id), func.coalesce(func.sum(ScenarioPicture.size), 0))).one()
        return int(count), int(size)


def picture_data(db: Database, picture_id: int) -> bytes:
    with db.Session() as orm:
        row = orm.get(ScenarioPicture, picture_id)
        if row is None:
            raise LookupError(f"Picture {picture_id} not found")
        return row.data


# --- library items ----------------------------------------------------------------------------------


def for_item(db: Database, item_id: int) -> list[PictureView]:
    with db.Session() as orm:
        return [_view(r) for r in _rows(orm, item_id=item_id)]


def drafts_for_item(db: Database, item_id: int) -> list[PictureDraft]:
    with db.Session() as orm:
        return _drafts(orm, item_id=item_id)


def replace_for_item(db: Database, item_id: int, drafts: list[PictureDraft]) -> None:
    with db.Session.begin() as orm:
        _replace(orm, drafts, item_id=item_id)


def copy_scenario_to_item(orm, scenario_id: int, item_id: int) -> None:
    """Inside a library transaction: the item gets the scenario's pictures (replacing its own)."""
    _replace(orm, _drafts(orm, scenario_id=scenario_id), item_id=item_id)


def copy_item_to_scenario(orm, item_id: int, scenario_id: int) -> None:
    _replace(orm, _drafts(orm, item_id=item_id), scenario_id=scenario_id)


# --- runs -------------------------------------------------------------------------------------------


REFERENCES_FOLDER = "references"


def write_into_run(db: Database, scenario_id: int, run_dir: Path) -> list[tuple[str, str]]:
    """Copy the scenario's pictures into <run folder>/references/ for Claude to read.

    Returns (path relative to the run folder, caption) in the scenario's order; [] when it has none."""
    with db.Session() as orm:
        rows = _rows(orm, scenario_id=scenario_id)
        written = []
        if rows:
            folder = Path(run_dir) / REFERENCES_FOLDER
            folder.mkdir(parents=True, exist_ok=True)
            for number, row in enumerate(rows, 1):
                name = f"picture-{number}{EXTENSIONS.get(row.mime, '.png')}"
                (folder / name).write_bytes(row.data)
                written.append((f"{REFERENCES_FOLDER}/{name}", row.caption))
        return written


def as_png(data: bytes, mime: str) -> bytes:
    """Reports embed PNG only (wta.export.xlsx.PngImage); other types are converted with Qt."""
    if mime == "image/png":
        return data
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QImage

    image = QImage()
    if not image.loadFromData(data):
        return b""
    raw = QByteArray()
    buffer = QBuffer(raw)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    buffer.close()
    return bytes(raw)


def write_for_report(db: Database, scenario_id: int, folder: Path, stem: str) -> list[tuple[Path, str, str]]:
    """The scenario's pictures as PNG files for an export: (path, file name, caption)."""
    written = []
    with db.Session() as orm:
        for number, row in enumerate(_rows(orm, scenario_id=scenario_id), 1):
            png = as_png(row.data, row.mime)
            if not png:
                continue
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f"{stem}-picture-{number}.png"
            target.write_bytes(png)
            written.append((target, row.file_name, row.caption))
    return written
