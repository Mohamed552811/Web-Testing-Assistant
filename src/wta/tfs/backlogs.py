"""Find the TFS work item of each workbook backlog, by the ID in the workbook or typed by the user."""

import urllib.parse
from dataclasses import dataclass
from difflib import SequenceMatcher

from wta.tfs.client import TfsClient, TfsError

MAX_IDS = 200  # the server's limit for one request
SIMILAR_TITLE = 0.5  # below this, the workbook and TFS most likely mean different things
FIELDS = ("System.Title", "System.State", "System.WorkItemType", "System.TeamProject")


@dataclass(frozen=True)
class Backlog:
    id: int  # the app's own row
    tfs_id: int | None
    title: str


@dataclass(frozen=True)
class BacklogLink:
    backlog_id: int
    tfs_id: int | None = None  # set only when the work item was found
    title: str = ""
    state: str = ""
    kind: str = ""
    project: str = ""
    problem: str = ""  # why it may be the wrong item, or why there is none
    asked_id: int = 0  # the ID that was looked up; 0 when the backlog has none


def web_url(collection: str, project: str, tfs_id: int) -> str:
    return f"{collection}/{urllib.parse.quote(project, safe='')}/_workitems/edit/{tfs_id}"


def item_url(collection: str, link: BacklogLink) -> str:
    return web_url(collection, link.project, link.tfs_id)


def _backlog_types(client: TfsClient) -> set[str]:
    """The project's backlog item types (Product Backlog Item, User Story …); empty when the server does not say."""
    try:
        answer = client.call("GET", "/wit/workitemtypecategories")
    except TfsError as error:
        if error.status in (0, 401):
            raise
        return set()
    return {t["name"] for c in answer["value"] if c["referenceName"] == "Microsoft.RequirementCategory"
            for t in c["workItemTypes"]}


def _same_title(ours: str, theirs: str) -> bool:
    a, b = (" ".join(t.casefold().split()) for t in (ours, theirs))
    return not a or not b or a in b or b in a or SequenceMatcher(None, a, b).ratio() >= SIMILAR_TITLE


def _link(backlog: Backlog, fields: dict, types: set[str], project: str) -> BacklogLink:
    kind, title = fields.get("System.WorkItemType", ""), fields.get("System.Title", "")
    their_project = fields.get("System.TeamProject", "")
    problem = ""
    if their_project.casefold() != project.casefold():
        problem = f"It belongs to another project, “{their_project}”."
    elif types and kind not in types:
        problem = f"It is a {kind}, not a backlog item."
    elif not _same_title(backlog.title, title):
        problem = "Its title is very different from the workbook's. Check that it is the same backlog."
    return BacklogLink(backlog.id, backlog.tfs_id, title, fields.get("System.State", ""), kind, their_project,
                       problem, backlog.tfs_id)


def lookup(client: TfsClient, backlogs: list[Backlog]) -> list[BacklogLink]:
    """One link per backlog, in the same order. Raises TfsError when the server cannot be asked."""
    ids = sorted({b.tfs_id for b in backlogs if b.tfs_id})
    found: dict[int, dict] = {}
    types = _backlog_types(client) if ids else set()
    for start in range(0, len(ids), MAX_IDS):
        answer = client.call("GET", "/wit/workitems", in_project=False, query={
            "ids": ",".join(map(str, ids[start:start + MAX_IDS])), "fields": ",".join(FIELDS), "errorPolicy": "omit"})
        found |= {item["id"]: item["fields"] for item in answer["value"] if item}  # null for an ID it cannot show
    links = []
    for backlog in backlogs:
        if not backlog.tfs_id:
            links.append(BacklogLink(backlog.id, problem="The workbook has no TFS ID for this backlog."))
        elif backlog.tfs_id not in found:
            links.append(BacklogLink(backlog.id, asked_id=backlog.tfs_id,
                                     problem=f"TFS has no work item {backlog.tfs_id}, or your account may not see it."))
        else:
            links.append(_link(backlog, found[backlog.tfs_id], types, client.project))
    return links
