"""The Azure DevOps Server (TFS) connection. The token is never here: see wta.tfs.credentials."""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from wta.db.models import Base


class TfsConnection(Base):
    __tablename__ = "tfs_connection"

    id: Mapped[int] = mapped_column(primary_key=True)
    collection_url: Mapped[str] = mapped_column(Text)
    project: Mapped[str] = mapped_column(String(200))
    token_expires: Mapped[date | None] = mapped_column(Date)  # typed by the user, for the reminder
    # What the last successful Test connection found; empty until then.
    api_version: Mapped[str | None] = mapped_column(String(20))
    display_name: Mapped[str | None] = mapped_column(String(300))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime)
