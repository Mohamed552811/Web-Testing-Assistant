"""Load and save the one TFS connection, and remind the user before its token expires."""

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import delete, select

from wta.db.database import Database
from wta.db.tfs_models import TfsConnection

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
        for name, value in vars(values).items():
            setattr(row, name, value)
    return row


def remove(db: Database) -> None:
    with db.Session.begin() as orm:
        orm.execute(delete(TfsConnection))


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
