"""Find work items in TFS, and turn bugs into scenarios for a retest: steps, expected result and pictures.

Pictures are fetched by their attachment ID from the configured collection. The addresses written inside a bug are
never opened, so a bug cannot make the app send the token somewhere else.
"""

import base64
import binascii
import html
import re
import urllib.parse
from dataclasses import dataclass, field
from html.parser import HTMLParser

from wta.db.pictures import MAX_BYTES, MAX_PICTURES, PictureDraft
from wta.db.scenarios import ScenarioInput
from wta.tfs import cases
from wta.tfs.backlogs import MAX_IDS
from wta.tfs.client import TfsClient, TfsError

MAX_FOUND = MAX_IDS
MAX_NAME = 200  # scenario.name
MAX_QUERY_FOLDERS = 50
# What to look for: the category, and its usual type when the server does not say.
BUGS, BACKLOG = ("Microsoft.BugCategory", "Bug"), ("Microsoft.RequirementCategory", "Product Backlog Item")
SEVERITY, STATE, KIND = "Microsoft.VSTS.Common.Severity", "System.State", "System.WorkItemType"
REPRO_STEPS, ACCEPTANCE = "Microsoft.VSTS.TCM.ReproSteps", "Microsoft.VSTS.Common.AcceptanceCriteria"
_IMAGE_NAME = re.compile(r"\.(png|jpe?g|gif|webp)$", re.IGNORECASE)
_ATTACHMENT = re.compile(r"(?:/attachments/|FileNameGuid=)([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})",
                         re.IGNORECASE)
_HEADING = re.compile(r"[\W\d]*(?P<steps>steps?(?: to reproduce)?|repro(?:duction)? steps)"
                      r"|[\W\d]*(?P<expected>expected(?: results?| behaviou?r| outcome)?)"
                      r"|[\W\d]*(?P<actual>actual(?: results?| behaviou?r| outcome)?)", re.IGNORECASE)


# --- finding them -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Search:
    """One of: a saved query, work item IDs, or filters that all have to match."""

    query_id: str = ""
    ids: tuple[int, ...] = ()
    area: str = ""
    state: str = ""
    tags: tuple[str, ...] = ()
    iteration: str = ""


@dataclass(frozen=True)
class Choices:
    areas: list[str]
    states: list[str]
    queries: list[tuple[str, str]]  # (path, ID)
    iterations: list[str]


@dataclass(frozen=True)
class FoundBug:
    id: int
    title: str
    severity: str
    state: str
    project: str
    kind: str = ""


def types_of(client: TfsClient, what: tuple[str, str]) -> list[str]:
    answer = client.call("GET", "/wit/workitemtypecategories")
    return next(([t["name"] for t in c["workItemTypes"]] for c in answer["value"]
                 if c["referenceName"] == what[0] and c["workItemTypes"]), [what[1]])


def bug_types(client: TfsClient) -> list[str]:
    return types_of(client, BUGS)


def _states(client: TfsClient, what: tuple[str, str]) -> list[str]:
    names: dict[str, None] = {}
    for kind in types_of(client, what):
        answer = client.call("GET", f"/wit/workitemtypes/{urllib.parse.quote(kind, safe='')}/states")
        names |= dict.fromkeys(s["name"] for s in answer["value"])
    return list(names)


def _queries(client: TfsClient) -> list[tuple[str, str]]:
    """The saved queries this account can see. The server gives two levels at a time."""
    found: list[tuple[str, str]] = []
    waiting = [""]

    def walk(node: dict) -> None:
        if not node.get("isFolder"):
            found.append((node["path"], node["id"]))
        elif node.get("children"):
            for child in node["children"]:
                walk(child)
        elif node.get("hasChildren"):
            waiting.append(f"/{node['id']}")

    for _ in range(MAX_QUERY_FOLDERS):
        if not waiting:
            break
        answer = client.call("GET", f"/wit/queries{waiting.pop(0)}", query={"$depth": 2})
        for node in answer["value"] if "value" in answer else answer.get("children") or ():
            walk(node)
    return sorted(found, key=lambda q: q[0].casefold())


def choices(client: TfsClient, what: tuple[str, str] = BUGS) -> Choices:
    areas, iterations = cases.paths(client)
    return Choices(areas, _states(client, what), _queries(client), iterations)


def quoted(text: str) -> str:
    return "'" + " ".join(text.split()).replace("'", "''") + "'"


def wiql(search: Search, what: tuple[str, str] = BUGS) -> str:
    where = ["[System.TeamProject] = @project", f"[System.WorkItemType] IN GROUP {quoted(what[0])}"]
    if search.area:
        where.append(f"[System.AreaPath] UNDER {quoted(search.area)}")
    if search.iteration:
        where.append(f"[System.IterationPath] UNDER {quoted(search.iteration)}")
    if search.state:
        where.append(f"[System.State] = {quoted(search.state)}")
    where += [f"[System.Tags] CONTAINS {quoted(tag)}" for tag in search.tags]
    return f"SELECT [System.Id] FROM WorkItems WHERE {' AND '.join(where)} ORDER BY [System.ChangedDate] DESC"


def _found_ids(client: TfsClient, search: Search, what: tuple[str, str]) -> list[int]:
    if search.ids:
        return list(dict.fromkeys(search.ids))
    top = {"$top": MAX_FOUND + 1}
    if search.query_id:
        answer = client.call("GET", f"/wit/wiql/{urllib.parse.quote(search.query_id, safe='')}", query=top)
    else:
        answer = client.call("POST", "/wit/wiql", query=top, body={"query": wiql(search, what)})
    items = answer.get("workItems")
    if items is None:  # a query that shows a tree or links
        items = [r["target"] for r in answer.get("workItemRelations") or () if r.get("target")]
    return list(dict.fromkeys(item["id"] for item in items))


def find(client: TfsClient, search: Search, what: tuple[str, str] = BUGS) -> tuple[list[FoundBug], str]:
    """The bugs (or backlog items) found, and a note about what was left out."""
    ids = _found_ids(client, search, what)
    notes = [f"Only the first {MAX_FOUND} are shown."] if len(ids) > MAX_FOUND else []
    ids = ids[:MAX_FOUND]
    if not ids:
        return [], ""
    kinds = set(types_of(client, what))
    answer = client.call("GET", "/wit/workitems", in_project=False, query={
        "ids": ",".join(map(str, ids)), "errorPolicy": "omit",
        "fields": ",".join((cases.TITLE, KIND, STATE, SEVERITY, "System.TeamProject"))})
    items = {item["id"]: item["fields"] for item in answer["value"] if item}
    bugs = [FoundBug(i, items[i].get(cases.TITLE, ""), items[i].get(SEVERITY, ""), items[i].get(STATE, ""),
                     items[i].get("System.TeamProject", client.project), items[i][KIND])
            for i in ids if i in items and items[i].get(KIND) in kinds]
    others = [i for i in ids if i in items and items[i].get(KIND) not in kinds]
    if others:
        notes.append(f"{len(others)} left out: not a {'bug' if what == BUGS else 'backlog item'} ({_some(others)}).")
    missing = [i for i in ids if i not in items]
    if missing:
        notes.append(f"Not in TFS, or not visible for your account: {_some(missing)}.")
    return bugs, " ".join(notes)


def _some(ids: list[int]) -> str:
    return ", ".join(map(str, ids[:5])) + (", …" if len(ids) > 5 else "")


# --- one bug as a scenario ------------------------------------------------------------------------------


class _Reader(HTMLParser):
    """Text with one line per block, and the addresses of the pictures."""

    BLOCKS = {"p", "div", "br", "li", "ul", "ol", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "hr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.images: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")
        elif tag == "img":
            self.images.append(dict(attrs).get("src") or "")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(re.sub(r"\s+", " ", data))


def read_html(value) -> tuple[list[str], list[str]]:
    """(lines of text, picture addresses) of an HTML field; also takes plain text."""
    value = str(value or "")
    if re.search(r"<[a-zA-Z!/]", value):
        reader = _Reader()
        reader.feed(value)
        reader.close()
        text, images = "".join(reader.parts), reader.images
    else:
        text, images = html.unescape(value), []
    lines = (" ".join(line.split()) for line in text.splitlines())
    return [line for line in lines if line], images


def _sections(lines: list[str]) -> dict[str, list[str]]:
    """Lines under "Steps to reproduce", "Expected result" and "Actual result"; without a heading they are steps."""
    found: dict[str, list[str]] = {"steps": [], "expected": [], "actual": []}
    current = "steps"
    for line in lines:
        head, colon, rest = line.partition(":")
        match = _HEADING.fullmatch(head.strip())
        if match:
            current = match.lastgroup
            line = rest.strip() if colon else ""
        if line:
            found[current].append(line)
    return found


def scenario_of(tfs_id: int, fields: dict) -> ScenarioInput:
    title = " ".join(str(fields.get(cases.TITLE) or "").split())
    lines, _images = read_html(fields.get(REPRO_STEPS) or fields.get(cases.DESCRIPTION))
    parts = _sections(lines)
    expected = parts["expected"] or read_html(fields.get(ACCEPTANCE))[0]
    problem = "\n".join(parts["actual"]) or title
    expected.append(f"The problem described in the bug no longer happens: {problem}")
    return ScenarioInput(f"Bug {tfs_id}: {title}"[:MAX_NAME],
                         "\n".join(parts["steps"]) or f"Check whether this problem still happens: {title}",
                         "\n".join(expected)).cleaned()


@dataclass(frozen=True)
class _Image:
    name: str
    attachment: str = ""  # its ID
    data: str = ""  # base64, when the picture is inside the text


def _images(item: dict, texts: tuple[str, ...]) -> tuple[list[_Image], int]:
    """The pictures in these fields and the attached ones, each once, and how many are stored somewhere else."""
    fields, elsewhere = item["fields"], 0
    found: dict[str, _Image] = {}
    for source in (source for name in texts for source in read_html(fields.get(name))[1]):
        number = len(found) + 1
        if source.startswith("data:image/") and ";base64," in source:
            found[source] = _Image(f"picture-{number}", data=source.split(";base64,", 1)[1])
        elif match := _ATTACHMENT.search(source):
            names = urllib.parse.parse_qs(urllib.parse.urlsplit(source).query)
            name = next((v[0] for k, v in names.items() if k.lower() == "filename"), f"picture-{number}")
            found.setdefault(match[1].lower(), _Image(name, match[1].lower()))
        else:
            elsewhere += 1
    for relation in item.get("relations") or ():
        name = str((relation.get("attributes") or {}).get("name") or "")
        match = _ATTACHMENT.search(str(relation.get("url")))
        if relation.get("rel") == "AttachedFile" and match and _IMAGE_NAME.search(name):
            found.setdefault(match[1].lower(), _Image(name, match[1].lower()))
    return list(found.values()), elsewhere


@dataclass(frozen=True)
class BugContent:
    id: int
    title: str
    project: str
    scenario: ScenarioInput
    pictures: list[PictureDraft] = field(default_factory=list)
    note: str = ""  # pictures that could not be taken along


def _picture(client: TfsClient, image: _Image, caption: str) -> PictureDraft:
    """Raises ValueError or TfsError when it cannot be used."""
    if image.attachment:
        data = client.download(f"/wit/attachments/{image.attachment}", limit=MAX_BYTES)
    else:
        try:
            data = base64.b64decode(image.data)
        except binascii.Error:
            raise ValueError(f"{image.name} is damaged.") from None
    draft = PictureDraft(image.name, data, caption)
    draft.checked()
    return draft


def take_pictures(client: TfsClient, item: dict, texts: tuple[str, ...],
                  caption: str) -> tuple[list[PictureDraft], str]:
    """The work item's pictures, and a note about the ones that could not be taken along."""
    images, elsewhere = _images(item, texts)
    drafts, failed = [], []
    for image in images:
        if len(drafts) == MAX_PICTURES:
            break
        try:
            drafts.append(_picture(client, image, caption))
        except TfsError as error:
            if error.status in (0, 401):
                raise
            failed.append(str(error))
        except ValueError as error:
            failed.append(str(error))
    notes = []
    if len(images) - len(failed) > len(drafts):
        notes.append(f"Only the first {MAX_PICTURES} pictures were taken.")
    if failed:
        notes.append(f"{len(failed)} picture(s) could not be read: {failed[0]}")
    if elsewhere:
        notes.append(f"{elsewhere} picture(s) are stored outside TFS and were left out.")
    return drafts, " ".join(notes)


def fetch(client: TfsClient, tfs_id: int) -> BugContent:
    """Read one bug with its pictures. A picture that fails is noted; the bug still comes along."""
    item = client.call("GET", f"/wit/workitems/{tfs_id}", query={"$expand": "relations"}, in_project=False)
    fields = item["fields"]
    drafts, note = take_pictures(client, item, (REPRO_STEPS if fields.get(REPRO_STEPS) else cases.DESCRIPTION,),
                                 f"Screenshot of the problem, from TFS bug {tfs_id}")
    return BugContent(tfs_id, str(fields.get(cases.TITLE) or ""), fields.get("System.TeamProject") or client.project,
                      scenario_of(tfs_id, fields), drafts, note)