"""Create and update Test Case work items in TFS from the designer's test cases, each linked to its backlog item.

Nothing here overwrites silently: a test case that was changed in TFS since the last export, or that somebody else
already made under the same backlog item with the same title, is reported and left alone unless the user chose to
overwrite.
"""

import hashlib
import json
import re
import urllib.parse
from dataclasses import dataclass, field
from html import escape, unescape

from wta.designer.validation import ASSERT_PREFIX
from wta.tfs.backlogs import MAX_IDS
from wta.tfs.client import TfsClient, TfsError
from wta.tfs.results import same_result, split_results

TESTS = "Microsoft.VSTS.Common.TestedBy-Reverse"  # on the test case, to the backlog item
TESTED_BY = "Microsoft.VSTS.Common.TestedBy-Forward"  # on the backlog item, to its test cases
TITLE, DESCRIPTION, TAGS = "System.Title", "System.Description", "System.Tags"
STEPS, PRIORITY = "Microsoft.VSTS.TCM.Steps", "Microsoft.VSTS.Common.Priority"
MAX_TITLE = 255
# What can be left out of an export, and whether it is sent unless the user says otherwise. Title and steps always go.
COLUMNS = {"expected_result": ("Expected result", True), "priority": ("Priority", True), "tags": ("Tags", True),
           "preconditions": ("Preconditions", True), "id": ("ID", True), "source_reference": ("Source", True),
           "type": ("Type", False), "basis": ("Basis", False)}
DEFAULT_COLUMNS = frozenset(name for name, (_label, on) in COLUMNS.items() if on)
_NOTES = {"id": "Test case", "source_reference": "Source", "type": "Type", "basis": "Basis"}  # in the description
_PRIORITIES = {"high": 1, "medium": 2, "low": 3, "p1": 1, "p2": 2, "p3": 3}
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")  # not allowed in XML

CREATED, UPDATED, UNCHANGED, CONFLICT, FAILED = "created", "updated", "unchanged", "conflict", "failed"


@dataclass(frozen=True)
class CaseItem:
    row_id: int  # the app's own test case
    parent_id: int  # the backlog item in TFS
    fields: dict = field(hash=False)
    # From the last export; empty for a test case that was never exported.
    tfs_id: int | None = None
    old_parent_id: int | None = None
    sent: str = ""  # digest of the fields sent
    seen: str = ""  # digest of what TFS held afterwards
    columns: frozenset[str] = DEFAULT_COLUMNS  # the ones in `fields`
    # Read from TFS before: `fields` holds only what was changed, and nothing else may be touched. Its description is
    # then just the list of preconditions, and its tags just the new ones.
    imported: bool = False
    removed_tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class CaseResult:
    row_id: int
    status: str
    tfs_id: int | None = None
    message: str = ""
    sent: str = ""
    seen: str = ""


# --- one test case as TFS fields --------------------------------------------------------------------


def clean(text) -> str:
    return _CONTROL.sub("", str(text)).strip()


def html_text(text: str) -> str:
    return escape(clean(text), quote=False).replace("\n", "<br/>")


def title_key(title: str) -> str:
    return " ".join(title.casefold().split())


def action_steps(case: dict, columns=DEFAULT_COLUMNS) -> list[tuple[str, str]]:
    """(action, expected result) pairs. Every expected result is a step of its own with an empty action, after the
    action it checks; the test case's own expected result comes last."""
    pairs: list[tuple[str, str]] = []
    for step in case.get("steps") or []:
        if isinstance(step, dict):
            action, expected = clean(step.get("action") or ""), clean(step.get("expected") or "")
        else:
            text = clean(step)
            action, expected = ("", text) if text.startswith(ASSERT_PREFIX) else (text, "")
        if action:
            pairs.append((action, ""))
        pairs += [("", result) for result in split_results(expected)]
    if "expected_result" in columns:
        last_action = max((n for n, (action, _expected) in enumerate(pairs) if action), default=-1)
        checked = {same_result(expected) for _action, expected in pairs[last_action + 1:]}
        pairs += [("", result) for result in split_results(clean(case.get("expected_result") or ""))
                  if same_result(result) not in checked]
    return pairs


def steps_xml(pairs: list[tuple[str, str]]) -> str:
    """The format of Microsoft.VSTS.TCM.Steps: HTML, escaped inside XML; step ids start at 2."""
    def part(text: str) -> str:
        return f'<parameterizedString isformatted="true">{escape(f"<P>{html_text(text)}</P>", quote=False)}' \
               "</parameterizedString>"

    steps = "".join(f'<step id="{n}" type="{"ValidateStep" if expected else "ActionStep"}">'
                    f"{part(action)}{part(expected)}<description/></step>"
                    for n, (action, expected) in enumerate(pairs, 2))
    return f'<steps id="0" last="{len(pairs) + 1}">{steps}</steps>'


def case_fields(case: dict, columns=DEFAULT_COLUMNS) -> dict:
    """The fields to send. What is not in `columns` is left out, so that TFS keeps what it has."""
    fields = {TITLE: " ".join(clean(case.get("title", "")).split())[:MAX_TITLE],
              STEPS: steps_xml(action_steps(case, columns))}
    if "preconditions" in columns or any(name in columns for name in _NOTES):
        fields[DESCRIPTION] = _description(
            _list(case.get("preconditions")) if "preconditions" in columns else "",
            {name: html_text(case[name]).replace("_", " ") if name == "type" else html_text(case[name])
             for name in _NOTES if name in columns and case.get(name)})
    priority = _PRIORITIES.get(str(case.get("priority", "")).lower())
    if priority and "priority" in columns:
        fields[PRIORITY] = priority
    tags = split_tags("; ".join(map(str, case.get("tags") or [])))
    if tags and "tags" in columns:
        fields[TAGS] = "; ".join(tags)
    return fields


def _description(preconditions: str, notes: dict[str, str]) -> str:
    """The description, from HTML parts."""
    texts = " · ".join(f"{label}: {notes[name]}" for name, label in _NOTES.items() if notes.get(name))
    return (f"<p><b>Preconditions</b></p>{preconditions}" if preconditions else "") + (f"<p>{texts}</p>" if texts else "")


_PRECONDITIONS = re.compile(r"<b>Preconditions</b>\s*</p>\s*(<ul>.*?</ul>)", re.IGNORECASE | re.DOTALL)


def preconditions_in(description: str) -> list[str]:
    found = _PRECONDITIONS.search(description)
    items = re.findall(r"<li>(.*?)</li>", found[1], re.IGNORECASE | re.DOTALL) if found else []
    return [unescape(re.sub(r"<[^>]+>", " ", text)).strip() for text in items]


def _with_preconditions(description: str, new: str) -> str:
    """The description from TFS with only its list of preconditions replaced, added in front or taken out."""
    block = f"<p><b>Preconditions</b></p>{new}" if new else ""
    whole = re.compile(r"<p>\s*" + _PRECONDITIONS.pattern, re.IGNORECASE | re.DOTALL)
    if whole.search(description):
        return whole.sub(lambda _found: block, description, count=1)
    return block + description


def imported_fields(data: dict, base: dict, changed: set[str], columns) -> tuple[dict, tuple[str, ...], set[str]]:
    """(fields, removed tags, columns they come from) for a test case that was read from TFS: only what differs from
    `base` and is not left out by the user."""
    sent = {key for key in changed if key in ("title", "steps") or key in columns}
    everything = case_fields(data, frozenset(columns))
    fields = {}
    if "title" in sent:
        fields[TITLE] = everything[TITLE]
    if sent & {"steps", "expected_result"}:
        fields[STEPS] = everything[STEPS]
        sent |= {"steps", "expected_result"} & changed & ({"steps"} | set(columns))
    if "priority" in sent and PRIORITY in everything:
        fields[PRIORITY] = everything[PRIORITY]
    if "preconditions" in sent:
        fields[DESCRIPTION] = _list(data.get("preconditions"))
    removed: tuple[str, ...] = ()
    if "tags" in sent:
        now, before = ({t.casefold(): t for t in split_tags("; ".join(map(str, tags or [])))}
                       for tags in (data.get("tags"), base.get("tags")))
        fields[TAGS] = "; ".join(tag for key, tag in now.items() if key not in before)
        removed = tuple(key for key in before if key not in now)
    return fields, removed, sent


def _list(preconditions) -> str:
    return "<ul>" + "".join(f"<li>{html_text(p)}</li>" for p in preconditions) + "</ul>" if preconditions else ""


def _description_parts(text: str) -> tuple[str, dict[str, str]]:
    """What _description() was made from, read back from TFS; empty for what is not there."""
    found = _PRECONDITIONS.search(text)
    any_label = "|".join(_NOTES.values())
    notes = {}
    for name, label in _NOTES.items():
        note = re.search(rf"(?:<p>| · ){label}: (.*?)(?= · (?:{any_label}): |</p>)", text, re.IGNORECASE | re.DOTALL)
        if note:
            notes[name] = note[1]
    return found[1] if found else "", notes


def keep_unsent(description: str, in_tfs: str, columns) -> str:
    """The new description together with the parts in TFS that belong to columns that are not sent."""
    preconditions, notes = _description_parts(description)
    old_preconditions, old_notes = _description_parts(in_tfs)
    return _description(preconditions if "preconditions" in columns else old_preconditions,
                        {name: (notes if name in columns else old_notes).get(name, "") for name in _NOTES})


def split_tags(text: str) -> list[str]:
    return list(dict.fromkeys(t.strip() for t in re.split("[;,]", clean(text or "")) if t.strip()))


# --- talking to the server --------------------------------------------------------------------------


def digest(fields: dict, names=(TITLE, DESCRIPTION, STEPS, PRIORITY)) -> str:
    return hashlib.sha256(json.dumps([fields.get(n) for n in names]).encode()).hexdigest()


def case_types(client: TfsClient) -> list[str]:
    """The project's names for test cases, the default one first."""
    answer = client.call("GET", "/wit/workitemtypecategories")
    return next(([t["name"] for t in c["workItemTypes"]] for c in answer["value"]
                 if c["referenceName"] == "Microsoft.TestCaseCategory" and c["workItemTypes"]), ["Test Case"])


def case_type(client: TfsClient) -> str:
    return case_types(client)[0]


def paths(client: TfsClient) -> tuple[list[str], list[str]]:
    r"""(area paths, iteration paths) of the project, like "Shop\Orders", parents first."""
    def walk(node: dict, above: str = "") -> list[str]:
        here = f"{above}\\{node['name']}" if above else node["name"]
        return [here, *(p for child in node.get("children") or () for p in walk(child, here))]

    answer = client.call("GET", "/wit/classificationnodes", query={"$depth": 20})
    found = {node["structureType"]: walk(node) for node in answer["value"]}
    return found["area"], found["iteration"]


def related(item: dict, kind: str) -> dict[int, int]:
    """{work item ID: position in the item's relations} for one link type."""
    ids = {}
    for position, relation in enumerate(item.get("relations") or ()):
        last = str(relation["url"]).rsplit("/", 1)[-1]
        if relation["rel"] == kind and last.isdigit():
            ids[int(last)] = position
    return ids


def cases_under(client: TfsClient, parent_id: int) -> dict[str, int]:
    """{title: ID} of the test cases already linked to a backlog item."""
    parent = client.call("GET", f"/wit/workitems/{parent_id}", query={"$expand": "relations"})
    ids = sorted(related(parent, TESTED_BY))
    titles: dict[str, int] = {}
    for start in range(0, len(ids), MAX_IDS):
        answer = client.call("GET", "/wit/workitems", in_project=False, query={
            "ids": ",".join(map(str, ids[start:start + MAX_IDS])), "fields": TITLE, "errorPolicy": "omit"})
        for item in answer["value"]:
            if item:
                titles.setdefault(title_key(item["fields"].get(TITLE, "")), item["id"])
    return titles


def _link(client: TfsClient, parent_id: int) -> dict:
    return {"op": "add", "path": "/relations/-",
            "value": {"rel": TESTS, "url": f"{client.collection}/_apis/wit/workItems/{parent_id}"}}


def _seen(client: TfsClient, tfs_id: int) -> str:
    """What TFS holds after a write; it may store the text a little differently from how it was sent."""
    try:
        return digest(client.call("GET", f"/wit/workitems/{tfs_id}")["fields"])
    except (TfsError, KeyError, TypeError):
        return ""  # unknown: the next export does not look for changes made in TFS


def _create(client: TfsClient, kind: str, item: CaseItem, area: str, iteration: str, note: str,
            extra: dict) -> CaseResult:
    fields = {**item.fields, **extra, "System.AreaPath": area, "System.IterationPath": iteration}
    patch = [{"op": "add", "path": f"/fields/{name}", "value": value} for name, value in fields.items()]
    answer = client.call("POST", f"/wit/workitems/${urllib.parse.quote(kind, safe='')}", patch=True,
                         body=[*patch, _link(client, item.parent_id)])
    return CaseResult(item.row_id, CREATED, answer["id"], note, digest(item.fields, sorted(item.fields)),
                      _seen(client, answer["id"]))


def export_case(client: TfsClient, kind: str, item: CaseItem, area: str, iteration: str, existing: dict[str, int],
                overwrite: bool = False, extra: dict | None = None) -> CaseResult:
    """Create the test case, or update the one it became earlier. `existing` is cases_under() of its backlog item.
    Area, iteration and `extra` (fields the project requires) are only for new test cases: people change existing
    ones. Raises TfsError."""
    if item.imported and not item.fields:
        return CaseResult(item.row_id, UNCHANGED, item.tfs_id, "", "", item.seen)
    tfs_id, theirs = item.tfs_id, False
    if tfs_id is None:
        tfs_id = existing.get(title_key(item.fields[TITLE]))
        theirs = tfs_id is not None
    current = None
    if tfs_id is not None:
        try:
            current = client.call("GET", f"/wit/workitems/{tfs_id}", query={"$expand": "relations"})
        except TfsError as error:
            if error.status != 404:
                raise
    if current is None and item.imported:
        return CaseResult(item.row_id, FAILED, tfs_id, f"{tfs_id} is no longer in TFS.")
    if current is None:
        return _create(client, kind, item, area, iteration, f"{tfs_id} is no longer in TFS." if tfs_id else "",
                       extra or {})

    values = current["fields"]
    changed = bool(item.seen) and item.seen != digest(values)
    if (theirs or changed) and not overwrite:
        return CaseResult(item.row_id, CONFLICT, tfs_id,
                          "This backlog item already has a test case with this title in TFS." if theirs
                          else "It was changed in TFS since the last export.")
    sent = digest(item.fields, sorted(item.fields))
    links = related(current, TESTS)
    if item.parent_id in links and not theirs and not changed and sent == item.sent:
        return CaseResult(item.row_id, UNCHANGED, tfs_id, "", sent, item.seen)
    fields = dict(item.fields)
    if DESCRIPTION in fields and item.imported:
        fields[DESCRIPTION] = _with_preconditions(values.get(DESCRIPTION) or "", fields[DESCRIPTION])
    elif DESCRIPTION in fields:
        fields[DESCRIPTION] = keep_unsent(fields[DESCRIPTION], values.get(DESCRIPTION) or "", item.columns)
    tags = split_tags(f"{values.get(TAGS) or ''}; {fields.get(TAGS, '')}")  # keep the tags added in TFS
    if TAGS in item.fields:
        fields[TAGS] = "; ".join(t for t in tags if t.casefold() not in item.removed_tags)
    patch = [{"op": "test", "path": "/rev", "value": current["rev"]}]  # refused when somebody saves meanwhile
    patch += [{"op": "add", "path": f"/fields/{name}", "value": value} for name, value in fields.items()]
    if item.old_parent_id != item.parent_id and item.old_parent_id in links:  # the backlog's TFS ID was corrected
        patch.append({"op": "remove", "path": f"/relations/{links[item.old_parent_id]}"})
    if item.parent_id not in links:
        patch.append(_link(client, item.parent_id))
    client.call("PATCH", f"/wit/workitems/{tfs_id}", body=patch, patch=True)
    return CaseResult(item.row_id, UPDATED, tfs_id, "", sent, _seen(client, tfs_id))


def export_all(client: TfsClient, items: list[CaseItem], area: str, iteration: str, overwrite: bool,
               claimed: set[int], report, stopped, extra: dict | None = None) -> str:
    """Export one after the other, calling report(CaseResult) for each. One failure does not stop the rest, unless
    the server is gone or refuses the token. `claimed` are the IDs of test cases already exported: another test case
    with the same title must not take them. Returns why it stopped early, or an empty text."""
    try:
        kind = case_type(client)
    except TfsError as error:
        return str(error)
    existing: dict[int, dict[str, int]] = {}
    for item in items:
        if stopped():
            return "Stopped. The test cases already exported stay in TFS."
        try:
            if item.imported:
                report(export_case(client, kind, item, area, iteration, {}, overwrite))
                continue
            if item.parent_id not in existing:
                existing[item.parent_id] = {title: i for title, i in cases_under(client, item.parent_id).items()
                                            if i not in claimed}
            result = export_case(client, kind, item, area, iteration, existing[item.parent_id], overwrite,
                                 extra)
        except TfsError as error:
            report(CaseResult(item.row_id, FAILED, item.tfs_id, str(error)))
            if error.status in (0, 401):
                return f"{error} The rest was not exported. You can export again: what already arrived is found by " \
                       "its title."
            continue
        except (KeyError, TypeError, AttributeError, ValueError):
            report(CaseResult(item.row_id, FAILED, item.tfs_id, "The server's answer was not in the expected form."))
            continue
        if existing[item.parent_id].get(title_key(item.fields[TITLE])) == result.tfs_id:
            del existing[item.parent_id][title_key(item.fields[TITLE])]  # taken; a second one with this title is new
        report(result)
    return ""
