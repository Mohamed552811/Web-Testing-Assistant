"""The one TFS connection, the reminder before its token expires, and the work items found for backlogs."""

import json
from dataclasses import asdict, dataclass
from datetime import date, datetime

from sqlalchemy import delete, func, select

from wta.db.database import Database
from wta.db.designer_models import BacklogItem
from wta.db.models import utcnow
from wta.db.tfs_models import (
    TfsBacklog,
    TfsBug,
    TfsConnection,
    TfsExportedBug,
    TfsImportedPbi,
    TfsTestCase,
)
from wta.tfs.backlogs import Backlog, BacklogLink
from wta.tfs.cases import CaseResult, title_key

REMIND_DAYS = 7


@dataclass(frozen=True)
class ConnectionInput:
    collection_url: str
    project: str
    token_expires: date | None = None
    api_version: str | None = None
    display_name: str | None = None
    checked_at: datetime | None = None


def load(db: Database) -> TfsConnection | None:
    with db.Session() as orm:
        return orm.scalars(select(TfsConnection).order_by(TfsConnection.id).limit(1)).first()


def save(db: Database, values: ConnectionInput) -> TfsConnection:
    with db.Session.begin() as orm:
        row = orm.scalars(select(TfsConnection).order_by(TfsConnection.id).limit(1)).first()
        if row is None:
            row = TfsConnection()
            orm.add(row)
        elif (row.collection_url, row.project) != (values.collection_url, values.project):
            orm.execute(delete(TfsBacklog))  # found in another project
            row.last_area = row.last_iteration = row.field_values = row.bug_link = None
        for name, value in vars(values).items():
            setattr(row, name, value)
    return row


def remove(db: Database) -> None:
    with db.Session.begin() as orm:
        orm.execute(delete(TfsConnection))
        orm.execute(delete(TfsBacklog))


# Kept when the connection goes, so that exporting again after reconnecting updates instead of duplicating.
_LINKS = (("exported test cases", TfsTestCase), ("exported bugs", TfsExportedBug), ("imported bugs", TfsBug),
          ("imported backlog items", TfsImportedPbi))


def link_counts(db: Database) -> dict[str, int]:
    """How many things of the app are linked to a work item, by kind; kinds without any are left out."""
    with db.Session() as orm:
        counts = {name: orm.scalar(select(func.count()).select_from(table)) for name, table in _LINKS}
    return {name: count for name, count in counts.items() if count}


def forget_links(db: Database) -> None:
    """Delete only the links: the scenarios, pages, test cases and bugs stay, here and in TFS."""
    with db.Session.begin() as orm:
        for _name, table in _LINKS:
            orm.execute(delete(table))


def backlog_links(db: Database, backlogs: list[Backlog]) -> dict[int, BacklogLink]:
    """What is stored for these backlogs, without results for an ID the backlog no longer has."""
    wanted = {b.id: b.tfs_id or 0 for b in backlogs}
    with db.Session() as orm:
        return {row.backlog_item_id: BacklogLink(row.backlog_item_id, row.tfs_id, row.title, row.state, row.kind,
                                                 row.project, row.problem, row.asked_id)
                for row in orm.scalars(select(TfsBacklog))
                if row.asked_id is not None and wanted.get(row.backlog_item_id) == row.asked_id}


def save_backlog_links(db: Database, links: list[BacklogLink]) -> None:
    """Replace what is stored for these backlogs; one deleted since the lookup started is skipped."""
    with db.Session.begin() as orm:
        present = set(orm.scalars(select(BacklogItem.id)))
        for link in links:
            if link.backlog_id in present:
                values = asdict(link)
                orm.merge(TfsBacklog(backlog_item_id=values.pop("backlog_id"), looked_up_at=utcnow(), **values))


# --- exported test cases ------------------------------------------------------------------------------


def remember_paths(db: Database, area: str, iteration: str) -> None:
    with db.Session.begin() as orm:
        row = orm.scalars(select(TfsConnection).order_by(TfsConnection.id).limit(1)).first()
        if row is not None:
            row.last_area, row.last_iteration = area, iteration


def field_values(connection: TfsConnection, kind: str) -> dict[str, str]:
    """What was filled in last for required fields; kind is "bug" or "case"."""
    return json.loads(connection.field_values or "{}").get(kind, {})


def remember_field_values(db: Database, kind: str, values: dict[str, str]) -> None:
    with db.Session.begin() as orm:
        row = orm.scalars(select(TfsConnection).order_by(TfsConnection.id).limit(1)).first()
        if row is not None and values:
            stored = json.loads(row.field_values or "{}")
            row.field_values = json.dumps({**stored, kind: {**stored.get(kind, {}), **values}})


def remember_bug_link(db: Database, link: str) -> None:
    with db.Session.begin() as orm:
        row = orm.scalars(select(TfsConnection).order_by(TfsConnection.id).limit(1)).first()
        if row is not None:
            row.bug_link = link


def _exported(orm, connection: TfsConnection) -> list[TfsTestCase]:
    return list(orm.scalars(select(TfsTestCase).where(TfsTestCase.collection_url == connection.collection_url,
                                                      TfsTestCase.project == connection.project)
                            .order_by(TfsTestCase.id.desc())))


def exported_ids(db: Database, connection: TfsConnection) -> set[int]:
    with db.Session() as orm:
        return {row.tfs_id for row in _exported(orm, connection)}


def exported_cases(db: Database, connection: TfsConnection,
                   wanted: list[tuple[int, int, str]]) -> dict[int, TfsTestCase]:
    """What each (row id, backlog item in TFS, title) became in TFS. A test case generated again has a new row: it is
    then recognised by its title under the same backlog item."""
    with db.Session() as orm:
        rows = _exported(orm, connection)
    current = {row_id for row_id, _parent, _title in wanted}
    by_row = {row.case_row_id: row for row in rows if row.case_row_id in current}
    free = {(row.parent_tfs_id, title_key(row.title)): row for row in reversed(rows) if row.case_row_id not in current}
    found = {}
    for row_id, parent_id, title in wanted:
        row = by_row.get(row_id) or free.pop((parent_id, title_key(title)), None)
        if row is not None:
            found[row_id] = row
    return found


def exported_from(db: Database, connection: TfsConnection, row_ids: set[int]) -> set[int]:
    """The IDs in TFS of these rows of the app."""
    with db.Session() as orm:
        return {row.tfs_id for row in _exported(orm, connection) if row.case_row_id in row_ids}


def save_exported_case(db: Database, connection: TfsConnection, result: CaseResult, parent_id: int,
                       title: str) -> TfsTestCase:
    with db.Session.begin() as orm:
        rows = _exported(orm, connection)
        for old in rows:  # its work item was deleted in TFS and made again
            if old.case_row_id == result.row_id and old.tfs_id != result.tfs_id:
                orm.delete(old)
        row = next((r for r in rows if r.tfs_id == result.tfs_id), None)
        if row is None:
            row = TfsTestCase(collection_url=connection.collection_url, project=connection.project,
                              tfs_id=result.tfs_id)
            orm.add(row)
        row.parent_tfs_id, row.title, row.case_row_id = parent_id, title, result.row_id
        row.sent, row.seen, row.exported_at = result.sent, result.seen, utcnow()
    return row


def expiry_message(connection: TfsConnection | None, today: date) -> str:
    """The reminder to show, or an empty text when the token is good for longer or has no date."""
    if connection is None or connection.token_expires is None:
        return ""
    days = (connection.token_expires - today).days
    if days > REMIND_DAYS:
        return ""
    when = "has expired" if days < 0 else "expires today" if days == 0 else \
        f"expires in {days} day{'s' if days != 1 else ''}"
    return f"Your TFS token {when}. Make a new one in TFS and paste it in Tools → TFS connection."
