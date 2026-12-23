"""Find the TFS work item of each workbook backlog: the backlog's number is the work item's ID."""

import urllib.parse
from dataclasses import dataclass
from difflib import SequenceMatcher

from wta.tfs.client import TfsClient, TfsError

MAX_IDS = 200  # the server's limit for one request
MAX_WORK_ITEM_ID = 2**31 - 1
SIMILAR_TITLE = 0.5  # below this, the workbook and TFS most likely mean different things
FIELDS = ("System.Title", "System.State", "System.WorkItemType", "System.TeamProject")


@dataclass(frozen=True)
class Backlog:
    id: int  # the app's own row
    number: str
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


def work_item_id(number: str) -> int | None:
    if not (number.isascii() and number.isdigit()):
        return None
    value = int(number)
    return value if 0 < value <= MAX_WORK_ITEM_ID else None


def item_url(collection: str, link: BacklogLink) -> str:
    return f"{collection}/{urllib.parse.quote(link.project, safe='')}/_workitems/edit/{link.tfs_id}"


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


def _link(backlog: Backlog, tfs_id: int, fields: dict, types: set[str], project: str) -> BacklogLink:
    kind, title = fields.get("System.WorkItemType", ""), fields.get("System.Title", "")
    their_project = fields.get("System.TeamProject", "")
    problem = ""
    if their_project.casefold() != project.casefold():
        problem = f"It belongs to another project, “{their_project}”."
    elif types and kind not in types:
        problem = f"It is a {kind}, not a backlog item."
    elif not _same_title(backlog.title, title):
        problem = "Its title is very different from the workbook's. Check that it is the same backlog."
    return BacklogLink(backlog.id, tfs_id, title, fields.get("System.State", ""), kind, their_project, problem)


def lookup(client: TfsClient, backlogs: list[Backlog]) -> list[BacklogLink]:
    """One link per backlog, in the same order. Raises TfsError when the server cannot be asked."""
    wanted = {b.id: work_item_id(b.number) for b in backlogs}
    ids = sorted({i for i in wanted.values() if i is not None})
    found: dict[int, dict] = {}
    types = _backlog_types(client) if ids else set()
    for start in range(0, len(ids), MAX_IDS):
        answer = client.call("GET", "/wit/workitems", in_project=False, query={
            "ids": ",".join(map(str, ids[start:start + MAX_IDS])), "fields": ",".join(FIELDS), "errorPolicy": "omit"})
        found |= {item["id"]: item["fields"] for item in answer["value"] if item}  # null for an ID it cannot show
    links = []
    for backlog in backlogs:
        tfs_id = wanted[backlog.id]
        if tfs_id is None:
            links.append(BacklogLink(backlog.id, problem=f"“{backlog.number}” is not a TFS ID."))
        elif tfs_id not in found:
            links.append(BacklogLink(backlog.id, problem=f"TFS has no work item {tfs_id}, or your account "
                                                         "may not see it."))
        else:
            links.append(_link(backlog, tfs_id, found[tfs_id], types, client.project))
    return links
