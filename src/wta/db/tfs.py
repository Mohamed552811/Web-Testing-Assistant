"""The one TFS connection, the reminder before its token expires, and the work items found for backlogs."""

from dataclasses import asdict, dataclass
from datetime import date, datetime

from sqlalchemy import delete, select

from wta.db.database import Database
from wta.db.designer_models import BacklogItem
from wta.db.models import utcnow
from wta.db.tfs_models import TfsBacklog, TfsConnection
from wta.tfs.backlogs import Backlog, BacklogLink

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
        for name, value in vars(values).items():
            setattr(row, name, value)
    return row


def remove(db: Database) -> None:
    with db.Session.begin() as orm:
        orm.execute(delete(TfsConnection))
        orm.execute(delete(TfsBacklog))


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
