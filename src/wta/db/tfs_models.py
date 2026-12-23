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
    last_area: Mapped[str | None] = mapped_column(Text)  # chosen in the last export
    last_iteration: Mapped[str | None] = mapped_column(Text)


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


class TfsTestCase(Base):
    """A test case that was exported. Kept when the app's test case, its workbook or the connection goes, so that
    exporting the same test case again updates the work item instead of making a second one."""

    __tablename__ = "tfs_test_case"

    id: Mapped[int] = mapped_column(primary_key=True)
    collection_url: Mapped[str] = mapped_column(Text)
    project: Mapped[str] = mapped_column(String(200))
    tfs_id: Mapped[int] = mapped_column(Integer)
    parent_tfs_id: Mapped[int] = mapped_column(Integer)  # the backlog item it is linked to
    title: Mapped[str] = mapped_column(Text)
    case_row_id: Mapped[int | None] = mapped_column(ForeignKey("designer_test_case.id", ondelete="SET NULL"))
    sent: Mapped[str] = mapped_column(String(64), default="")  # see wta.tfs.cases.CaseItem
    seen: Mapped[str] = mapped_column(String(64), default="")
    exported_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
