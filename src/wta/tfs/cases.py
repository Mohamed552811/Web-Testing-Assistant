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
from html import escape

from wta.designer.validation import ASSERT_PREFIX
from wta.tfs.backlogs import MAX_IDS
from wta.tfs.client import TfsClient, TfsError

TESTS = "Microsoft.VSTS.Common.TestedBy-Reverse"  # on the test case, to the backlog item
TESTED_BY = "Microsoft.VSTS.Common.TestedBy-Forward"  # on the backlog item, to its test cases
TITLE, DESCRIPTION, TAGS = "System.Title", "System.Description", "System.Tags"
STEPS, PRIORITY = "Microsoft.VSTS.TCM.Steps", "Microsoft.VSTS.Common.Priority"
MAX_TITLE = 255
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


def action_steps(case: dict) -> list[tuple[str, str]]:
    """(action, expected result) pairs. "Assert that …" lines become the expected result of the action before them;
    the test case's own expected result goes to the last step when that has none."""
    steps: list[tuple[str, list[str]]] = []
    for step in case.get("steps") or []:
        if isinstance(step, dict):
            steps.append((clean(step.get("action", "")), [clean(step.get("expected") or "")]))
            continue
        text = clean(step)
        if text.startswith(ASSERT_PREFIX) and steps:
            steps[-1][1].append(text)
        elif text:
            steps.append((text, []))
    pairs = [(action, "\n".join(_without_prefix(e) for e in expected if e)) for action, expected in steps]
    pairs = [(a, e) for a, e in pairs if a or e]
    final = clean(case.get("expected_result") or "")
    if final and pairs and not pairs[-1][1]:
        pairs[-1] = (pairs[-1][0], final)
    return pairs or ([("", final)] if final else [])


def _without_prefix(text: str) -> str:
    rest = text.removeprefix(ASSERT_PREFIX).strip()
    return rest[:1].upper() + rest[1:] if rest and text.startswith(ASSERT_PREFIX) else text


def steps_xml(pairs: list[tuple[str, str]]) -> str:
    """The format of Microsoft.VSTS.TCM.Steps: HTML, escaped inside XML; step ids start at 2."""
    def part(text: str) -> str:
        return f'<parameterizedString isformatted="true">{escape(f"<P>{html_text(text)}</P>", quote=False)}' \
               "</parameterizedString>"

    steps = "".join(f'<step id="{n}" type="{"ValidateStep" if expected else "ActionStep"}">'
                    f"{part(action)}{part(expected)}<description/></step>"
                    for n, (action, expected) in enumerate(pairs, 2))
    return f'<steps id="0" last="{len(pairs) + 1}">{steps}</steps>'


def case_fields(case: dict) -> dict:
    parts = []
    if case.get("preconditions"):
        parts.append("<p><b>Preconditions</b></p><ul>"
                     + "".join(f"<li>{html_text(p)}</li>" for p in case["preconditions"]) + "</ul>")
    if case.get("expected_result"):
        parts.append(f"<p><b>Expected result</b><br/>{html_text(case['expected_result'])}</p>")
    notes = [f"{label}: {html_text(case[key])}" for key, label in (("id", "Test case"), ("source_reference", "Source"))
             if case.get(key)]
    if notes:
        parts.append(f"<p>{' · '.join(notes)}</p>")
    fields = {TITLE: " ".join(clean(case.get("title", "")).split())[:MAX_TITLE], DESCRIPTION: "".join(parts),
              STEPS: steps_xml(action_steps(case))}
    priority = _PRIORITIES.get(str(case.get("priority", "")).lower())
    if priority:
        fields[PRIORITY] = priority
    tags = split_tags("; ".join(map(str, case.get("tags") or [])))
    if tags:
        fields[TAGS] = "; ".join(tags)
    return fields


def split_tags(text: str) -> list[str]:
    return list(dict.fromkeys(t.strip() for t in re.split("[;,]", clean(text or "")) if t.strip()))


# --- talking to the server --------------------------------------------------------------------------


def _digest(fields: dict, names=(TITLE, DESCRIPTION, STEPS, PRIORITY)) -> str:
    return hashlib.sha256(json.dumps([fields.get(n) for n in names]).encode()).hexdigest()


def case_type(client: TfsClient) -> str:
    """The project's name for test cases."""
    answer = client.call("GET", "/wit/workitemtypecategories")
    return next((c["workItemTypes"][0]["name"] for c in answer["value"]
                 if c["referenceName"] == "Microsoft.TestCaseCategory" and c["workItemTypes"]), "Test Case")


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
        return _digest(client.call("GET", f"/wit/workitems/{tfs_id}")["fields"])
    except (TfsError, KeyError, TypeError):
        return ""  # unknown: the next export does not look for changes made in TFS


def _create(client: TfsClient, kind: str, item: CaseItem, area: str, iteration: str, note: str,
            extra: dict) -> CaseResult:
    fields = {**item.fields, **extra, "System.AreaPath": area, "System.IterationPath": iteration}
    patch = [{"op": "add", "path": f"/fields/{name}", "value": value} for name, value in fields.items()]
    answer = client.call("POST", f"/wit/workitems/${urllib.parse.quote(kind, safe='')}", patch=True,
                         body=[*patch, _link(client, item.parent_id)])
    return CaseResult(item.row_id, CREATED, answer["id"], note, _digest(item.fields, sorted(item.fields)),
                      _seen(client, answer["id"]))


def export_case(client: TfsClient, kind: str, item: CaseItem, area: str, iteration: str, existing: dict[str, int],
                overwrite: bool = False, extra: dict | None = None) -> CaseResult:
    """Create the test case, or update the one it became earlier. `existing` is cases_under() of its backlog item.
    Area, iteration and `extra` (fields the project requires) are only for new test cases: people change existing
    ones. Raises TfsError."""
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
    if current is None:
        return _create(client, kind, item, area, iteration, f"{tfs_id} is no longer in TFS." if tfs_id else "",
                       extra or {})

    values = current["fields"]
    changed = bool(item.seen) and item.seen != _digest(values)
    if (theirs or changed) and not overwrite:
        return CaseResult(item.row_id, CONFLICT, tfs_id,
                          "This backlog item already has a test case with this title in TFS." if theirs
                          else "It was changed in TFS since the last export.")
    sent = _digest(item.fields, sorted(item.fields))
    links = related(current, TESTS)
    if item.parent_id in links and not theirs and not changed and sent == item.sent:
        return CaseResult(item.row_id, UNCHANGED, tfs_id, "", sent, item.seen)
    fields = dict(item.fields)
    tags = split_tags(f"{values.get(TAGS) or ''}; {fields.get(TAGS, '')}")  # keep the tags added in TFS
    if tags:
        fields[TAGS] = "; ".join(tags)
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
