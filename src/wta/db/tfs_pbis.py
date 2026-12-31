"""Backlog items imported from TFS: each page made from one is a library smoke page, so it can run again on the next
build, and the smoke tests made from it remember the backlog item for the bugs they find."""

from dataclasses import dataclass

from sqlalchemy import select

from wta.db import library, pictures
from wta.db.database import Database
from wta.db.models import LibraryItem, Scenario, ScenarioKind, utcnow
from wta.db.pictures import PictureDraft
from wta.db.scenarios import BatchFullError, SmokePageInput
from wta.db.tfs_bugs import Imported
from wta.db.tfs_models import TfsImportedPbi
from wta.tfs.pbis import PbiContent


@dataclass(frozen=True)
class SavedPage:
    """A page made from the backlog item earlier; one item can have several."""

    item_id: int
    page: SmokePageInput
    pictures: list[PictureDraft]
    account_id: int | None  # what it runs as in this batch
    in_batch: bool


def imported_ids(db: Database, collection: str) -> set[int]:
    """TFS IDs of the backlog items that have a smoke page in the library."""
    with db.Session() as orm:
        return set(orm.scalars(select(TfsImportedPbi.tfs_id)
                               .join(LibraryItem, LibraryItem.tfs_pbi_id == TfsImportedPbi.id)
                               .where(TfsImportedPbi.collection_url == collection)))


def _in_batch(orm, item_id: int, session_id: int, batch: int) -> Scenario | None:
    return orm.scalars(select(Scenario).where(
        Scenario.session_id == session_id, Scenario.batch_number == batch, Scenario.kind == ScenarioKind.SMOKE,
        Scenario.template_id == item_id).order_by(Scenario.position)).first()


def saved_pages(db: Database, collection: str, tfs_id: int, session_id: int, batch: int) -> list[SavedPage]:
    """The pages of this backlog item, with the ones of this batch first, then the last changed."""
    with db.Session() as orm:
        items = orm.scalars(select(LibraryItem).join(TfsImportedPbi, LibraryItem.tfs_pbi_id == TfsImportedPbi.id)
                            .where(TfsImportedPbi.collection_url == collection, TfsImportedPbi.tfs_id == tfs_id)
                            .order_by(LibraryItem.updated_at.desc(), LibraryItem.id.desc())).all()
        found = []
        for item in items:
            here = _in_batch(orm, item.id, session_id, batch)
            found.append(SavedPage(item.id, library.item_input(item).page, pictures.drafts_for_item(db, item.id),
                                   here.account_id if here else None, here is not None))
    return sorted(found, key=lambda p: not p.in_batch)


def save_import(db: Database, collection: str, pbi: PbiContent, page: SmokePageInput, drafts: list[PictureDraft],
                item_id: int | None = None, batch: tuple[int, int] | None = None,
                account_id: int | None = None) -> Imported:
    """Create the library page, or update the one with item_id, and with batch = (session ID, batch number) also the
    page there."""
    with db.Session.begin() as orm:
        row = orm.scalars(select(TfsImportedPbi).where(TfsImportedPbi.collection_url == collection,
                                                       TfsImportedPbi.tfs_id == pbi.id)).first()
        if row is None:
            row = TfsImportedPbi(collection_url=collection, tfs_id=pbi.id)
            orm.add(row)
        row.project, row.title, row.imported_at = pbi.project, pbi.title, utcnow()
        orm.flush()
        item = orm.get(LibraryItem, item_id) if item_id is not None else None
        created = item is None
        if created:
            item = LibraryItem(tfs_pbi_id=row.id, source=f"TFS backlog item {pbi.id}")
            orm.add(item)
        library.fill(item, library.ItemInput(page=page.cleaned()))
        orm.flush()
        pictures.replace(orm, drafts, item_id=item.id)
        if batch is None:
            return Imported(created, None)
        scenario = _in_batch(orm, item.id, *batch)
        if scenario is None:
            try:
                scenario = library.add_one(orm, *batch, item)
            except BatchFullError:
                return Imported(created, None, batch_full=True)
        else:
            library.fill_page(scenario, item)
            pictures.copy_item_to_scenario(orm, item.id, scenario.id)
        scenario.account_id = account_id
        return Imported(created, scenario.id)