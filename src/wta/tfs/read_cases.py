"""Read the test cases that are linked to a backlog item in TFS, so that they can be edited in the app.

Steps that hold something the app cannot write back (shared steps, parameters, pictures, attachments, formatting) are
read too, with the reason why they must stay as they are.
"""

import re
from dataclasses import dataclass
from xml.etree import ElementTree

from wta.tfs import cases
from wta.tfs.backlogs import MAX_IDS
from wta.tfs.bugs import read_html
from wta.tfs.client import TfsClient

_PARAMETER = re.compile(r"(?<![\w.])@\w+")
_FORMATTED = re.compile(r"<(?:b|strong|i|em|u|s|strike|a|table|ul|ol|h\d|font|pre|code)\b"
                        r"|style\s*=\s*[\"'][^\"']*(?:font-weight:\s*(?:bold|[6-9]00)|font-style:\s*italic"
                        r"|text-decoration|background)", re.IGNORECASE)


@dataclass(frozen=True)
class TfsCase:
    tfs_id: int
    title: str
    steps: tuple[tuple[str, str], ...]  # (action, expected result)
    problem: str  # why the steps cannot be edited in the app, or an empty text
    priority: int | None
    tags: tuple[str, ...]
    preconditions: tuple[str, ...]  # only when the description has them the way the app writes them
    state: str
    seen: str  # digest, see wta.tfs.cases.CaseItem


def _text(html: str) -> str:
    return "\n".join(read_html(html)[0])


def read_steps(xml: str) -> tuple[list[tuple[str, str]], str]:
    """The steps, and why they cannot be edited here."""
    if not (xml or "").strip():
        return [], ""
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return [], "its steps are in a form the app does not know"
    problem = "it uses shared steps" if root.find(".//compref") is not None else ""
    steps = []
    for step in root.iter("step"):
        parts = [p.text or "" for p in step.findall("parameterizedString")]
        parts += [""] * (2 - len(parts))
        action, expected = _text(parts[0]), _text(parts[1])
        if action or expected:
            steps.append((action, expected))
        raw = " ".join(parts)
        problem = problem or (
            "its steps have pictures" if re.search(r"<img\b", raw, re.IGNORECASE)
            else "its steps use parameters" if _PARAMETER.search(f"{action} {expected}")
            else "its steps have formatted text" if _FORMATTED.search(raw) else "")
    return steps, problem


def _case(item: dict) -> TfsCase:
    fields = item["fields"]
    steps, problem = read_steps(fields.get(cases.STEPS) or "")
    if not problem and any("[TestStep=" in str((r.get("attributes") or {}).get("comment") or "")
                           for r in item.get("relations") or ()):
        problem = "its steps have attachments"
    preconditions = cases.preconditions_in(fields.get(cases.DESCRIPTION) or "")
    return TfsCase(item["id"], fields.get(cases.TITLE) or "", tuple(steps), problem, fields.get(cases.PRIORITY),
                   tuple(cases.split_tags(fields.get(cases.TAGS) or "")), tuple(preconditions),
                   fields.get("System.State") or "", cases.digest(fields))


def cases_of(client: TfsClient, parent_id: int) -> list[TfsCase]:
    """The test cases linked to a backlog item, in the order of their IDs. Raises TfsError."""
    parent = client.call("GET", f"/wit/workitems/{parent_id}", query={"$expand": "relations"})
    ids = sorted(cases.related(parent, cases.TESTED_BY))
    if not ids:
        return []
    kinds = cases.case_types(client)
    found = []
    for start in range(0, len(ids), MAX_IDS):
        answer = client.call("GET", "/wit/workitems", in_project=False, query={
            "ids": ",".join(map(str, ids[start:start + MAX_IDS])), "$expand": "relations", "errorPolicy": "omit"})
        found += [_case(item) for item in answer["value"] if item and item["fields"].get("System.WorkItemType") in kinds]
    return found
