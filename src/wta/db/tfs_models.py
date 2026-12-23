"""The Azure DevOps Server (TFS) connection and what was found there. The token is never here: see
wta.tfs.credentials."""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from wta.db.models import Base, utcnow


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


class TfsBacklog(Base):
    """The work item found for a workbook backlog, as TFS described it at the last lookup."""

    __tablename__ = "tfs_backlog"

    backlog_item_id: Mapped[int] = mapped_column(ForeignKey("designer_backlog.id", ondelete="CASCADE"),
                                                 primary_key=True)
    tfs_id: Mapped[int | None] = mapped_column(Integer)  # empty when no work item was found
    title: Mapped[str] = mapped_column(Text, default="")
    state: Mapped[str] = mapped_column(String(100), default="")
    kind: Mapped[str] = mapped_column(String(100), default="")
    project: Mapped[str] = mapped_column(String(200), default="")
    problem: Mapped[str] = mapped_column(Text, default="")
    asked_id: Mapped[int | None] = mapped_column(Integer)  # empty in rows of 1.3.3, which asked for the number
    looked_up_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
