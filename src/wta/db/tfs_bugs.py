"""Bugs imported from TFS: each one is a library scenario, so it can be retested in any session, and the scenarios
made from it remember which bug they retest."""

from dataclasses import dataclass, replace

from sqlalchemy import select

from wta.db import library, pictures
from wta.db.database import Database
from wta.db.models import LibraryItem, Scenario, ScenarioKind, utcnow
from wta.db.scenarios import BatchFullError
from wta.db.tfs_models import TfsBug, TfsBugComment
from wta.tfs.bugs import BugContent


@dataclass(frozen=True)
class Imported:
    created: bool  # False: the library scenario existed and was updated
    scenario_id: int | None  # in the batch; None when it went only to the library
    batch_full: bool = False


def imported_ids(db: Database, collection: str) -> set[int]:
    """TFS IDs of the bugs that have a scenario in the library."""
    with db.Session() as orm:
        return set(orm.scalars(select(TfsBug.tfs_id).join(LibraryItem, LibraryItem.tfs_bug_id == TfsBug.id)
                               .where(TfsBug.collection_url == collection)))


def save_import(db: Database, collection: str, bug: BugContent, batch: tuple[int, int] | None = None) -> Imported:
    """Create or update the bug's library scenario and, with batch = (session ID, batch number), the one there.
    Test data typed in the app is kept; steps, expected result and pictures are replaced."""
    with db.Session.begin() as orm:
        row = orm.scalars(select(TfsBug).where(TfsBug.collection_url == collection, TfsBug.tfs_id == bug.id)).first()
        if row is None:
            row = TfsBug(collection_url=collection, tfs_id=bug.id)
            orm.add(row)
        row.project, row.title, row.imported_at = bug.project, bug.title, utcnow()
        orm.flush()
        item = orm.scalars(select(LibraryItem).where(LibraryItem.tfs_bug_id == row.id)
                           .order_by(LibraryItem.id)).first()
        created = item is None
        if created:
            item = LibraryItem(tfs_bug_id=row.id, source=f"TFS bug {bug.id}")
            orm.add(item)
        library.fill(item, library.ItemInput(scenario=replace(bug.scenario, test_data=item.test_data or "")))
        orm.flush()
        pictures.replace(orm, bug.pictures, item_id=item.id)
        if batch is None:
            return Imported(created, None)
        session_id, number = batch
        scenario = orm.scalars(select(Scenario).where(
            Scenario.session_id == session_id, Scenario.batch_number == number,
            Scenario.kind == ScenarioKind.SCENARIO, Scenario.tfs_bug_id == row.id)).first()
        if scenario is None:
            try:
                scenario = library.add_one(orm, session_id, number, item)
            except BatchFullError:
                return Imported(created, None, batch_full=True)
            return Imported(created, scenario.id)
        scenario.name, scenario.template_id = item.name, item.id
        scenario.test_steps, scenario.expected_result = item.test_steps or None, item.expected_result or None
        pictures.copy_item_to_scenario(orm, item.id, scenario.id)
        return Imported(created, scenario.id)


def bug_of(db: Database, scenario_id: int) -> TfsBug | None:
    with db.Session() as orm:
        return orm.scalars(select(TfsBug).join(Scenario, Scenario.tfs_bug_id == TfsBug.id)
                           .where(Scenario.id == scenario_id)).first()


def record_comment(db: Database, bug_id: int, scenario_id: int, verdict: str) -> None:
    with db.Session.begin() as orm:
        orm.add(TfsBugComment(bug_id=bug_id, scenario_id=scenario_id, verdict=verdict))


def last_comment(db: Database, scenario_id: int) -> TfsBugComment | None:
    with db.Session() as orm:
        return orm.scalars(select(TfsBugComment).where(TfsBugComment.scenario_id == scenario_id)
                           .order_by(TfsBugComment.id.desc())).first()