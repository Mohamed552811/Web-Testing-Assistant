"""The Azure DevOps Server (TFS) connection and what was found there. The token is never here: see
wta.tfs.credentials."""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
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
    # What was filled in for fields the project requires: JSON {"bug" or "case": {reference name: text}}.
    field_values: Mapped[str | None] = mapped_column(Text)
    # How an exported bug was last linked to its backlog item: a link type, "" for no link, NULL when never chosen.
    bug_link: Mapped[str | None] = mapped_column(String(200))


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


class TfsBug(Base):
    """A bug that was imported for a retest. Work item IDs are unique in a collection."""

    __tablename__ = "tfs_bug"

    id: Mapped[int] = mapped_column(primary_key=True)
    collection_url: Mapped[str] = mapped_column(Text)
    project: Mapped[str] = mapped_column(String(200))
    tfs_id: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(Text, default="")
    imported_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (UniqueConstraint("collection_url", "tfs_id", name="uq_tfs_bug"),)


class TfsImportedPbi(Base):
    """A backlog item that was imported for a smoke test."""

    __tablename__ = "tfs_imported_pbi"

    id: Mapped[int] = mapped_column(primary_key=True)
    collection_url: Mapped[str] = mapped_column(Text)
    project: Mapped[str] = mapped_column(String(200))
    tfs_id: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(Text, default="")
    imported_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (UniqueConstraint("collection_url", "tfs_id", name="uq_tfs_imported_pbi"),)


class TfsBugComment(Base):
    """A retest result that was added to the bug as a comment."""

    __tablename__ = "tfs_bug_comment"

    id: Mapped[int] = mapped_column(primary_key=True)
    bug_id: Mapped[int] = mapped_column(ForeignKey("tfs_bug.id", ondelete="CASCADE"))
    scenario_id: Mapped[int | None] = mapped_column(ForeignKey("scenario.id", ondelete="SET NULL"))
    verdict: Mapped[str] = mapped_column(String(20))
    commented_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TfsExportedBug(Base):
    """A bug that was exported. Kept when its step goes, so that no other bug takes the same work item."""

    __tablename__ = "tfs_exported_bug"

    id: Mapped[int] = mapped_column(primary_key=True)
    collection_url: Mapped[str] = mapped_column(Text)
    project: Mapped[str] = mapped_column(String(200))
    tfs_id: Mapped[int] = mapped_column(Integer)
    step_id: Mapped[int | None] = mapped_column(ForeignKey("step.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(Text, default="")
    source_title: Mapped[str] = mapped_column(Text, default="")  # Claude's wording, to notice another bug after a re-run
    sent: Mapped[str] = mapped_column(String(64), default="")
    seen: Mapped[str] = mapped_column(String(64), default="")
    exported_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (UniqueConstraint("collection_url", "tfs_id", name="uq_tfs_exported_bug"),)
