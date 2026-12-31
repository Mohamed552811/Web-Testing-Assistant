"""The bugs of a session as they go to TFS, and which TFS bug each one became.

The link belongs to the step, not to the bug's row: a re-run writes the bugs again but keeps the steps."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select

from wta.db import store
from wta.db.database import Database
from wta.db.models import Bug, Scenario, ScenarioKind, Step, StepStatus, TestSession, utcnow
from wta.db.scenarios import numbered_steps
from wta.db.designer_models import DesignerTestCase
from wta.db.tfs_models import TfsBug, TfsConnection, TfsExportedBug, TfsImportedPbi, TfsTestCase
from wta.results import HIGHLIGHT_SUFFIX
from wta.tfs.bug_export import RELATED, TESTED_BY, BugItem, BugResult, BugText, bug_fields, file_name
from wta.tfs.cases import title_key


@dataclass(frozen=True)
class Candidate:
    """A reported bug that can be exported."""

    item: BugItem
    text: BugText
    batch: int
    scenario: str
    step_order: int
    reviewed: bool  # the tester confirmed the failure
    source_title: str  # as Claude worded it, before any edit
    retest_of: int | None = None  # the TFS bug its scenario retests
    before: str = ""  # the title of the last export, when a re-run now reports something else


def _text(bug: Bug, step: Step, scenario: Scenario, session: TestSession, redact: Callable[[str], str]) -> BugText:
    url = next((c.page_url for c in reversed(step.capture_logs) if c.page_url), "")
    steps = bug.repro_steps
    if not steps.strip():
        steps = numbered_steps("\n".join(s.action for s in scenario.steps if s.order <= step.order))
    environment = (f"Tested application: {session.application or session.target_url}",
                   f"Browser: {session.browser_version}" if session.browser_version else "",
                   f"Window: {session.viewport_width} × {session.viewport_height}",
                   f"Test: {scenario.name}, step {step.order}")
    return BugText(redact(bug.title), bug.severity, bug.priority, redact(steps), redact(bug.expected),
                   redact(bug.actual), redact(bug.report_text), redact(url), tuple(map(redact, environment)))


def _screenshots(step: Step) -> tuple[tuple[str, Path], ...]:
    """The app's marked copy first, then Claude's own; without the ones whose file is gone."""
    paths = [p for s in step.screenshots if (p := Path(s.file_path)).is_file()]
    paths.sort(key=lambda p: not p.name.endswith(HIGHLIGHT_SUFFIX))
    return tuple({file_name(step.order, p): p for p in paths}.items())


def _links(orm, scenario: Scenario, connection: TfsConnection) -> tuple[tuple[tuple[str, int], ...], int | None]:
    links, retest_of = [], None
    if scenario.tfs_bug_id is not None:
        bug = orm.get(TfsBug, scenario.tfs_bug_id)
        if bug is not None and bug.collection_url == connection.collection_url:
            retest_of = bug.tfs_id
            links.append((RELATED, bug.tfs_id))
    if scenario.designer_case_id is not None:
        case_id = orm.scalars(select(TfsTestCase.tfs_id).where(
            TfsTestCase.case_row_id == scenario.designer_case_id,
            TfsTestCase.collection_url == connection.collection_url).order_by(TfsTestCase.id.desc())).first()
        row = orm.get(DesignerTestCase, scenario.designer_case_id)
        if case_id is None and row is not None and row.tfs and row.tfs["collection"] == connection.collection_url:
            case_id = row.tfs["id"]
        if case_id is not None:
            links.append((TESTED_BY, case_id))
    return tuple(links), retest_of


def _backlog_id(orm, scenario: Scenario, connection: TfsConnection) -> int | None:
    """The TFS backlog item this smoke test checks."""
    pbi = orm.get(TfsImportedPbi, scenario.tfs_pbi_id) if scenario.tfs_pbi_id is not None else None
    return pbi.tfs_id if pbi is not None and pbi.collection_url == connection.collection_url else None


def _exported(orm, connection: TfsConnection) -> dict[int, TfsExportedBug]:
    return {row.step_id: row for row in orm.scalars(
        select(TfsExportedBug).where(TfsExportedBug.collection_url == connection.collection_url,
                                     TfsExportedBug.step_id.is_not(None)).order_by(TfsExportedBug.id))}


def candidates(db: Database, session_id: int, kind: ScenarioKind, connection: TfsConnection) -> list[Candidate]:
    """The session's bugs of this kind, without the ones the tester reviewed as something other than a failure."""
    found = []
    with db.Session() as orm:
        session = orm.get(TestSession, session_id)
        secrets = store.session_passwords(session)
        exported = _exported(orm, connection)

        def redact(text: str) -> str:
            for secret in secrets:
                text = text.replace(secret, "[test password]")
            return text

        for scenario in orm.scalars(select(Scenario).where(Scenario.session_id == session_id, Scenario.kind == kind)
                                    .order_by(Scenario.batch_number, Scenario.position)):
            links, retest_of = _links(orm, scenario, connection)
            backlog_id = _backlog_id(orm, scenario, connection)
            for step in scenario.steps:
                if not step.bugs or step.final_status not in (None, StepStatus.FAIL):
                    continue
                bug, known = step.bugs[0], exported.get(step.id)
                text = _text(bug, step, scenario, session, redact)
                source = json.loads(bug.claude_original)["title"] if bug.claude_original else bug.title
                item = BugItem(step.id, bug_fields(text), _screenshots(step), links, backlog_id,
                               **({"tfs_id": known.tfs_id, "sent": known.sent, "seen": known.seen} if known else {}))
                other = known is not None and title_key(known.source_title) != title_key(redact(source))
                found.append(Candidate(item, text, scenario.batch_number, scenario.name, step.order,
                                       step.final_status == StepStatus.FAIL, redact(source), retest_of,
                                       known.title if other else ""))
    return found


def exported_bug(db: Database, step_id: int) -> TfsExportedBug | None:
    """The TFS bug this step's bug became last."""
    with db.Session() as orm:
        return orm.scalars(select(TfsExportedBug).where(TfsExportedBug.step_id == step_id)
                           .order_by(TfsExportedBug.id.desc())).first()


def claimed_ids(db: Database, connection: TfsConnection) -> set[int]:
    with db.Session() as orm:
        return set(orm.scalars(select(TfsExportedBug.tfs_id)
                               .where(TfsExportedBug.collection_url == connection.collection_url)))


def save_exported(db: Database, connection: TfsConnection, candidate: Candidate, result: BugResult) -> None:
    """Remember the TFS bug. One the user replaced by a new one is kept without its step, so it stays claimed."""
    with db.Session.begin() as orm:
        rows = list(orm.scalars(select(TfsExportedBug)
                                .where(TfsExportedBug.collection_url == connection.collection_url)))
        row = next((r for r in rows if r.tfs_id == result.tfs_id), None)
        for old in rows:
            if old.step_id == result.step_id and old is not row:
                old.step_id = None
        if row is None:
            row = TfsExportedBug(collection_url=connection.collection_url, tfs_id=result.tfs_id,
                                 project=connection.project)
            orm.add(row)
        row.step_id, row.title, row.source_title = result.step_id, candidate.text.title, candidate.source_title
        row.sent, row.seen, row.exported_at = result.sent, result.seen, utcnow()