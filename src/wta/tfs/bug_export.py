"""Create and update Bug work items in TFS from the bugs Claude reported and the tester reviewed.

Nothing is overwritten silently: a bug that was changed in TFS since the last export, or that already exists there
with the same title, is reported and left alone unless the user chose to overwrite. The state is never sent.
"""

import hashlib
import json
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from wta.tfs import cases
from wta.tfs.bugs import REPRO_STEPS, SEVERITY, STATE, bug_types, quoted
from wta.tfs.cases import CONFLICT, CREATED, FAILED, PRIORITY, TAGS, TITLE, UNCHANGED, UPDATED
from wta.tfs.client import TfsClient, TfsError
from wta.tfs.required import RequiredField, missing

SYSTEM_INFO = "Microsoft.VSTS.TCM.SystemInfo"
TAG = "WebTestingAssistant"
RELATED = "System.LinkTypes.Related"  # to the bug that was retested
TESTED_BY = cases.TESTED_BY  # to the test case that found it
CHILD = "System.LinkTypes.Hierarchy-Reverse"  # the bug's link to its parent
NO_LINK = ""
# A link type is named after the other end; these say what the bug becomes. The rest keep the server's name.
_BUG_SIDE = {RELATED: "Related to the item", CHILD: "Child of the item",
             "System.LinkTypes.Hierarchy-Forward": "Parent of the item",
             "System.LinkTypes.Dependency-Forward": "Predecessor of the item",
             "System.LinkTypes.Dependency-Reverse": "Successor of the item"}
_NOT_OFFERED = ("Remote", "Microsoft.VSTS.TestCase.")  # other servers, and shared steps of test cases
_COMPARED = (TITLE, REPRO_STEPS, SYSTEM_INFO, SEVERITY, PRIORITY, cases.DESCRIPTION)


@dataclass(frozen=True)
class BugText:
    """A bug as the app holds it, without test passwords."""

    title: str
    severity: str
    priority: int
    repro_steps: str
    expected: str
    actual: str
    details: str
    page_url: str
    environment: tuple[str, ...]  # lines for System Info


@dataclass(frozen=True)
class BugItem:
    step_id: int  # a re-run replaces the bug's row but keeps its step
    fields: dict
    files: tuple[tuple[str, Path], ...] = ()  # (name in TFS, file)
    links: tuple[tuple[str, int], ...] = ()  # (link type, work item ID)
    backlog_id: int | None = None  # the backlog item its smoke test checks
    backlog_link: str = NO_LINK  # how to link to it, chosen in the export
    # From the last export; empty for a new bug.
    tfs_id: int | None = None
    sent: str = ""
    seen: str = ""
    as_new: bool = False  # the user wants a new one although there is one with this title


@dataclass(frozen=True)
class BugResult:
    step_id: int
    status: str
    tfs_id: int | None = None
    message: str = ""
    sent: str = ""
    seen: str = ""


@dataclass(frozen=True)
class Target:
    """What the project accepts."""

    areas: list[str]
    iterations: list[str]
    kind: str  # its name for bugs
    fields: frozenset[str]
    required: list[RequiredField] = field(default_factory=list)  # that the app does not fill in itself
    link_types: list[tuple[str, str]] = field(default_factory=list)  # (link type, name) for the backlog item


# --- one bug as TFS fields ----------------------------------------------------------------------------


def bug_fields(bug: BugText) -> dict:
    parts = [("Steps to reproduce", bug.repro_steps), ("Expected result", bug.expected),
             ("Actual result", bug.actual), ("Details", bug.details)]
    repro = f"<p><b>Page:</b> {cases.html_text(bug.page_url)}</p>" if bug.page_url.strip() else ""
    repro += "".join(f"<p><b>{label}:</b><br/>{cases.html_text(text)}</p>" for label, text in parts if text.strip())
    fields = {TITLE: " ".join(cases.clean(bug.title).split())[:cases.MAX_TITLE], REPRO_STEPS: repro,
              SEVERITY: bug.severity, PRIORITY: bug.priority, TAGS: TAG}
    info = "<br/>".join(cases.html_text(line) for line in bug.environment if line)
    if info:
        fields[SYSTEM_INFO] = info
    return fields


def file_name(step_order: int, path: Path) -> str:
    """The same picture always gets the same name, so exporting again does not attach it twice."""
    return f"step-{step_order}-{hashlib.sha256(path.read_bytes()).hexdigest()[:8]}{path.suffix.lower()}"


# --- talking to the server ----------------------------------------------------------------------------


def link_types(client: TfsClient) -> list[tuple[str, str]]:
    """How a bug can be linked to its backlog item: the usual ways first."""
    answer = client.call("GET", "/wit/workitemrelationtypes", in_project=False)
    offered = {}
    for kind in answer["value"]:
        ref, about = kind["referenceName"], kind.get("attributes") or {}
        if about.get("usage") == "workItemLink" and about.get("enabled", True) \
                and not any(part in ref for part in _NOT_OFFERED):
            offered[ref] = _BUG_SIDE.get(ref, kind.get("name") or ref)
    usual = [ref for ref in (RELATED, CHILD) if ref in offered]
    others = sorted(set(offered) - set(usual), key=lambda ref: offered[ref].casefold())
    return [(ref, offered[ref]) for ref in usual + others]


def target(client: TfsClient, sample: dict | None = None, with_links: bool = False) -> Target:
    """sample: the fields of a bug that is going to be exported, to find out what else the project requires.
    with_links: also read the link types."""
    areas, iterations = cases.paths(client)
    kind = bug_types(client)[0]
    answer = client.call("GET", f"/wit/workitemtypes/{urllib.parse.quote(kind, safe='')}/fields")
    known = frozenset(f["referenceName"] for f in answer["value"])
    needed = missing(client, kind, _accepted(sample, known))[0] if sample else []
    return Target(areas, iterations, kind, known, needed, link_types(client) if with_links else [])


def still_missing(client: TfsClient, where: Target, item: BugItem, area: str, iteration: str,
                  extra: dict) -> list[RequiredField]:
    """Asked right before an export: rules can depend on the values that were chosen."""
    return missing(client, where.kind, {**_accepted(item.fields, where.fields), **extra, "System.AreaPath": area,
                                        "System.IterationPath": iteration})[0]


def _accepted(fields: dict, known: frozenset[str]) -> dict:
    """Without fields this project's bugs do not have; the text moves to the description when it has to."""
    fields = dict(fields)
    if REPRO_STEPS not in known:
        fields[cases.DESCRIPTION] = fields.pop(REPRO_STEPS)
    return {name: value for name, value in fields.items()
            if name in known or name in (TITLE, TAGS, cases.DESCRIPTION)}


def _digest(values: dict, *more) -> str:
    return hashlib.sha256(json.dumps([*(values.get(n) for n in _COMPARED), *more]).encode()).hexdigest()


def _seen(client: TfsClient, tfs_id: int) -> str:
    try:
        return _digest(client.call("GET", f"/wit/workitems/{tfs_id}", in_project=False)["fields"])
    except (TfsError, KeyError, TypeError):
        return ""  # unknown: the next export does not look for changes made in TFS


def _same_title(client: TfsClient, title: str, claimed: set[int]) -> int | None:
    query = ("SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project AND [System.WorkItemType] IN "
             f"GROUP 'Microsoft.BugCategory' AND [System.Title] = {quoted(title)} ORDER BY [System.Id] DESC")
    found = client.call("POST", "/wit/wiql", query={"$top": 50}, body={"query": query})["workItems"]
    return next((item["id"] for item in found if item["id"] not in claimed), None)


def _attach(client: TfsClient, files: list[tuple[str, Path]]) -> list[dict]:
    patch = []
    for name, path in files:
        uploaded = client.upload("/wit/attachments", {"fileName": name}, path.read_bytes())
        patch.append({"op": "add", "path": "/relations/-", "value": {
            "rel": "AttachedFile", "url": uploaded["url"], "attributes": {"comment": "From Web Testing Assistant"}}})
    return patch


def _links(client: TfsClient, links: list[tuple[str, int]]) -> list[dict]:
    return [{"op": "add", "path": "/relations/-",
             "value": {"rel": kind, "url": f"{client.collection}/_apis/wit/workItems/{tfs_id}"}} for kind, tfs_id in links]


def _is_linked(item: dict, tfs_id: int) -> bool:
    return any(str(r.get("url")).casefold().endswith(f"/workitems/{tfs_id}") for r in item.get("relations") or ())


def _set(fields: dict) -> list[dict]:
    return [{"op": "add", "path": f"/fields/{name}", "value": value} for name, value in fields.items()]


def export_bug(client: TfsClient, where: Target, item: BugItem, area: str, iteration: str, claimed: set[int],
               overwrite: bool = False, extra: dict | None = None) -> BugResult:
    """Create the bug, or update the one it became earlier. Area, iteration and `extra` (fields the project
    requires) are only for new bugs. Raises TfsError or OSError (a screenshot that cannot be read)."""
    fields = _accepted(item.fields, where.fields)
    to_backlog = [(item.backlog_link, item.backlog_id)] if item.backlog_link and item.backlog_id else []
    # Not which link: choosing another one does not change a bug that has its link.
    sent = _digest(fields, [name for name, _path in item.files], sorted(item.links), *(i for _kind, i in to_backlog))
    tfs_id, theirs = (None if item.as_new else item.tfs_id), False
    current, note = None, ""
    if tfs_id is not None:
        try:
            current = client.call("GET", f"/wit/workitems/{tfs_id}", query={"$expand": "relations"}, in_project=False)
        except TfsError as error:
            if error.status != 404:
                raise
            note, tfs_id = f"{tfs_id} is no longer in TFS.", None
    if current is None and not item.as_new:
        tfs_id = _same_title(client, fields[TITLE], claimed)
        theirs = tfs_id is not None
        if theirs and overwrite:
            current = client.call("GET", f"/wit/workitems/{tfs_id}", query={"$expand": "relations"}, in_project=False)
    if theirs and not overwrite:
        return BugResult(item.step_id, CONFLICT, tfs_id, f"TFS already has a bug with this title ({tfs_id}).")
    if current is None:
        patch = _set({**fields, **(extra or {}), "System.AreaPath": area, "System.IterationPath": iteration})
        answer = client.call("POST", f"/wit/workitems/${urllib.parse.quote(where.kind, safe='')}", patch=True,
                             body=patch + _links(client, [*item.links, *to_backlog])
                             + _attach(client, list(item.files)))
        return BugResult(item.step_id, CREATED, answer["id"], note, sent, _seen(client, answer["id"]))

    values = current["fields"]
    changed = bool(item.seen) and not theirs and item.seen != _digest(values)
    if changed and not overwrite:
        return BugResult(item.step_id, CONFLICT, tfs_id, "It was changed in TFS since the last export.")
    if not changed and not theirs and sent == item.sent:
        return BugResult(item.step_id, UNCHANGED, tfs_id, "", sent, item.seen)
    fields[TAGS] = "; ".join(cases.split_tags(f"{values.get(TAGS) or ''}; {TAG}"))  # keep the tags added in TFS
    attached = {(r.get("attributes") or {}).get("name") for r in current.get("relations") or ()}
    links = [(kind, i) for kind, i in item.links if i != tfs_id and i not in cases.related(current, kind)]
    links += [(kind, i) for kind, i in to_backlog if i != tfs_id and not _is_linked(current, i)]
    patch = [{"op": "test", "path": "/rev", "value": current["rev"]}, *_set(fields), *_links(client, links),
             *_attach(client, [f for f in item.files if f[0] not in attached])]
    client.call("PATCH", f"/wit/workitems/{tfs_id}", body=patch, patch=True, in_project=False)
    state = values.get(STATE)
    return BugResult(item.step_id, UPDATED, tfs_id, f"Its state in TFS is still “{state}”." if state else "", sent,
                     _seen(client, tfs_id))


def export_all(client: TfsClient, where: Target, items: list[BugItem], area: str, iteration: str, overwrite: bool,
               claimed: set[int], report, stopped, extra: dict | None = None) -> None:
    """Export one after the other, calling report(BugResult) for each. One failure does not stop the rest, unless the
    server is gone or refuses the token: that raises TfsError. `claimed` are the bugs of other steps, which a bug with
    the same title must not take."""
    claimed = set(claimed)
    for item in items:
        if stopped():
            return
        try:
            result = export_bug(client, where, item, area, iteration, claimed, overwrite, extra)
        except TfsError as error:
            report(BugResult(item.step_id, FAILED, item.tfs_id, str(error)))
            if error.status in (0, 401):
                raise
            continue
        except OSError as error:
            report(BugResult(item.step_id, FAILED, item.tfs_id, f"A screenshot could not be read: {error}"))
            continue
        except (KeyError, TypeError, AttributeError, ValueError):
            report(BugResult(item.step_id, FAILED, item.tfs_id, "The server's answer was not in the expected form."))
            continue
        if result.tfs_id is not None and result.status != CONFLICT:
            claimed.add(result.tfs_id)
        report(result)