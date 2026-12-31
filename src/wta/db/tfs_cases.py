"""Test cases from TFS among a backlog's own test cases.

Such a row has `tfs` set: {"id", "collection", "base", "seen", "problem", "state"} and, when they apply, "newer" and
"gone". `base` is what TFS held when it was read, so what differs from it is what the user (or Claude) changed.
"""

import copy
import re

from sqlalchemy import select

from wta.db import Database
from wta.db.designer_content import current_run_id
from wta.db.designer_models import DesignerTestCase, GenerationRun
from wta.db.models import utcnow
from wta.designer.settings import PER_STEP_EXPECTED, DesignerSettings
from wta.designer.validation import ASSERT_PREFIX
from wta.tfs.cases import title_key
from wta.tfs.read_cases import TfsCase
from wta.tfs.results import split_results

NO_GENERATION = "–"  # the prompt version of a run that only holds test cases read from TFS
SENT = ("title", "steps", "expected_result", "priority", "tags", "preconditions")  # what TFS has a place for
SENT_NAMES = {key: key.replace("_", " ") for key in SENT}
_REFERENCE = re.compile(r"\bTFS-(\d+)\b")


def case_id(tfs_id: int) -> str:
    return f"TFS-{tfs_id}"


def _assertion(result: str) -> str:
    """The way the app writes a check: "Assert that the order is saved"."""
    lower = result[:1].lower() + result[1:] if len(result) > 1 and (result[1].islower() or result[1] == " ") else result
    return f"{ASSERT_PREFIX} {lower}"


def base_of(case: TfsCase, settings: DesignerSettings) -> dict:
    """A test case from TFS in the shape the app edits."""
    preset = settings.preset()
    per_step = preset.steps_style == PER_STEP_EXPECTED
    steps: list = []
    for action, expected in case.steps:
        if action:
            action = " ".join(action.split())
            steps.append({"action": action, "expected": ""} if per_step else action)
        for result in split_results(expected):
            steps.append({"action": "", "expected": result} if per_step else _assertion(result))
    priority = preset.priority_labels[min(int(case.priority), 3) - 1] if case.priority else ""
    return {"title": case.title, "steps": steps, "expected_result": "", "priority": priority, "tags": list(case.tags),
            "preconditions": list(case.preconditions)}


def changed_keys(data: dict, tfs: dict) -> set[str]:
    return {key for key in SENT if (data.get(key) or "") != (tfs["base"].get(key) or "")
            and not (key in ("steps", "expected_result") and tfs.get("problem"))}


def _rows(orm, run_id: int) -> list[DesignerTestCase]:
    return list(orm.scalars(select(DesignerTestCase).where(DesignerTestCase.run_id == run_id)
                            .order_by(DesignerTestCase.seq, DesignerTestCase.id)))


def merge(db: Database, backlog_id: int, collection: str, found: list[TfsCase], known: set[int],
          settings: DesignerSettings) -> bool:
    """Put what was read into the backlog's current test cases; `known` are IDs that the app's own test cases became.
    What the user edited is never replaced. Returns whether anything changed."""
    run_id = current_run_id(db, backlog_id)
    with db.Session() as orm, orm.begin():
        rows = _rows(orm, run_id) if run_id is not None else []
        mine = {r.tfs["id"]: r for r in rows if r.tfs and r.tfs["collection"] == collection}
        new = [c for c in found if c.tfs_id not in mine and c.tfs_id not in known]
        if run_id is None and new:
            run = GenerationRun(backlog_item_id=backlog_id, prompt_version=NO_GENERATION, status="ok",
                                message="Test cases read from TFS. Nothing was generated.", schema_valid=True)
            orm.add(run)
            orm.flush()
            run_id = run.id
        changed = bool(new)
        by_id = {c.tfs_id: c for c in found}
        for tfs_id, row in mine.items():
            before = (row.data, row.tfs)
            _update(row, by_id.get(tfs_id), settings)
            changed = changed or before != (row.data, row.tfs)
        seq = max((r.seq for r in rows if r.deleted_at is None), default=0)
        owner = orm.get(GenerationRun, run_id).backlog_item_id if run_id is not None else backlog_id
        for case in new:
            seq += 1
            base = base_of(case, settings)
            data = {"id": case_id(case.tfs_id), "type": "", "basis": "", "source_reference": case_id(case.tfs_id),
                    **copy.deepcopy(base)}
            orm.add(DesignerTestCase(run_id=run_id, backlog_item_id=owner, case_id=data["id"], seq=seq, data=data, tfs={
                "id": case.tfs_id, "collection": collection, "base": base, "seen": case.seen, "problem": case.problem,
                "state": case.state}))
        return changed


def _update(row: DesignerTestCase, case: TfsCase | None, settings: DesignerSettings) -> None:
    tfs = {k: v for k, v in row.tfs.items() if k not in ("newer", "gone")}
    if case is None:  # deleted in TFS, or no longer linked to this backlog item
        row.tfs = {**row.tfs, "gone": True}
        return
    base = base_of(case, settings)
    tfs |= {"state": case.state}
    if not changed_keys(row.data, row.tfs):
        row.tfs = {**tfs, "base": base, "seen": case.seen, "problem": case.problem}
        if any(row.data.get(k) != v for k, v in base.items()):
            row.data = {**row.data, **copy.deepcopy(base)}
        return
    if case.seen != tfs["seen"]:
        tfs["newer"] = {"base": base, "seen": case.seen, "problem": case.problem}
    row.tfs = tfs


def use_tfs_version(db: Database, row_id: int) -> None:
    """Give up the changes made here."""
    with db.Session() as orm, orm.begin():
        row = orm.get(DesignerTestCase, row_id)
        tfs = {**row.tfs, **row.tfs.get("newer", {})}
        tfs.pop("newer", None)
        row.data, row.tfs, row.edited = {**row.data, **copy.deepcopy(tfs["base"])}, tfs, False


def exported(db: Database, row_id: int, keys: set[str], seen: str) -> dict:
    """These columns are in TFS now. Returns the row's new `tfs`."""
    with db.Session() as orm, orm.begin():
        row = orm.get(DesignerTestCase, row_id)
        tfs = {k: v for k, v in row.tfs.items() if k != "newer"}
        row.tfs = {**tfs, "seen": seen, "base": {**tfs["base"], **{k: copy.deepcopy(row.data.get(k)) for k in keys}}}
        return row.tfs


def removed(db: Database, backlog_id: int) -> list[int]:
    """The rows of test cases from TFS that the user deleted here."""
    run_id = current_run_id(db, backlog_id)
    if run_id is None:
        return []
    with db.Session() as orm:
        return [r.id for r in _rows(orm, run_id) if r.tfs and r.deleted_at is not None]


def show_removed(db: Database, backlog_id: int) -> None:
    ids = removed(db, backlog_id)
    with db.Session() as orm, orm.begin():
        for row_id in ids:
            row = orm.get(DesignerTestCase, row_id)
            seq = max((r.seq for r in _rows(orm, row.run_id) if r.deleted_at is None), default=0)
            row.deleted_at, row.seq = None, seq + 1
            orm.flush()


def deleted_own_rows(db: Database, backlog_id: int) -> set[int]:
    """The app's own test cases that were deleted: what they became in TFS is not shown again."""
    run_id = current_run_id(db, backlog_id)
    if run_id is None:
        return set()
    with db.Session() as orm:
        return {r.id for r in _rows(orm, run_id) if not r.tfs and r.deleted_at is not None}


# --- a new generation -------------------------------------------------------------------------------


def carry_over(orm, old_run_id: int | None, run: GenerationRun, editable: set[int]) -> None:
    """Test cases from TFS stay when a backlog is generated again. Claude's version of an `editable` one takes the
    place of its text and keeps its link; everything else stays as it was. Runs inside the caller's transaction."""
    old = [r for r in _rows(orm, old_run_id) if r.tfs] if old_run_id is not None else []
    if not old:
        return
    made = _rows(orm, run.id)
    by_title = {title_key(r.data.get("title", "")): r for r in reversed(made)}
    by_reference = {}
    for row in reversed(made):
        for number in _REFERENCE.findall(str(row.data.get("source_reference", ""))):
            by_reference[int(number)] = row
    used: set[int] = set()
    seq = len(made)
    for row in old:
        data, tfs, edited = copy.deepcopy(row.data), copy.deepcopy(row.tfs), row.edited
        same_title = by_title.get(title_key(data.get("title", "")))
        version = by_reference.get(tfs["id"]) or same_title if tfs["id"] in editable else None
        if version is not None and version.id not in used and row.deleted_at is None:
            tags = list(dict.fromkeys([*(data.get("tags") or []), *(version.data.get("tags") or [])]))
            known = {t.casefold() for t in data.get("tags") or []}
            tags = [t for t in tags if t in (data.get("tags") or []) or t.casefold() not in known]
            data = {**data, **copy.deepcopy(version.data), "id": data["id"], "tags": tags,
                    "source_reference": data.get("source_reference", "")}
            edited = True
            used.add(version.id)
        elif same_title is not None and row.deleted_at is None:
            used.add(same_title.id)  # Claude wrote again what TFS already has
        seq += 1
        orm.add(DesignerTestCase(run_id=run.id, backlog_item_id=run.backlog_item_id, case_id=data["id"], seq=seq,
                                 data=data, tfs=tfs, locked=row.locked, edited=edited, deleted_at=row.deleted_at))
    for row in made:
        if row.id in used:
            orm.delete(row)
    orm.flush()
    live = [r for r in _rows(orm, run.id) if r.deleted_at is None]
    for position, row in enumerate(live, 1):
        row.seq = position
        row.updated_at = utcnow()
