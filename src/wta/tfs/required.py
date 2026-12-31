"""Fields a TFS project requires that the app does not fill in itself, such as "Test Type".

They depend on the project's own rules, so the server is asked with "validateOnly", which saves nothing: each refusal
names at least one field, which gets a trial value until the server accepts or names nothing new.
"""

import re
import urllib.parse
from dataclasses import dataclass, replace
from datetime import date

from wta.tfs.client import TfsClient, TfsError

MAX_ROUNDS = 25
WHOLE, DECIMAL, YES_NO, DAY = "integer", "double", "boolean", "dateTime"
_NAMED = re.compile(r"Rule Error for field (.+?)\. Error code", re.IGNORECASE)
_OWN_INPUTS = ("System.AreaPath", "System.IterationPath")  # the export dialogs always ask for these


@dataclass(frozen=True)
class RequiredField:
    ref: str  # its reference name, like Custom.TestType
    name: str
    type: str = "string"
    values: tuple[str, ...] = ()  # the allowed ones; empty when anything goes
    default: str = ""


def value_of(field: RequiredField, text: str):
    """The typed text as the server wants it. Raises ValueError with a message for the user."""
    text = text.strip()
    try:
        if not text:
            raise ValueError
        if field.type == WHOLE:
            return int(text)
        if field.type == DECIMAL:
            return float(text)
        if field.type == YES_NO:
            return {"yes": True, "no": False}[text.casefold()]
        if field.type == DAY:
            return date.fromisoformat(text).isoformat()
    except (ValueError, KeyError):
        wanted = {WHOLE: "a whole number", DECIMAL: "a number", DAY: "a date like 2026-12-31"}.get(field.type, "a value")
        raise ValueError(f"{field.name} needs {wanted}.") from None
    return text


def _trial(field: RequiredField):
    if field.values:
        return value_of(field, field.values[0])
    return {WHOLE: 1, DECIMAL: 1, YES_NO: False, DAY: date.today().isoformat()}.get(field.type, "x")


def _fields(client: TfsClient, kind: str) -> dict[str, RequiredField]:
    types = {}
    for f in client.call("GET", "/wit/fields")["value"]:
        types[f["referenceName"]] = "identity" if f.get("isIdentity") else {
            "picklistInteger": WHOLE, "picklistDouble": DECIMAL}.get(f.get("type"), f.get("type") or "string")
    answer = client.call("GET", f"/wit/workitemtypes/{urllib.parse.quote(kind, safe='')}/fields",
                         query={"$expand": "allowedValues"})
    found = {}
    for f in answer["value"]:
        ref = f["referenceName"]
        type_ = types.get(ref, "string")
        values = ("Yes", "No") if type_ == YES_NO else () if type_ in ("identity", "treePath") else tuple(
            str(v) for v in f.get("allowedValues") or () if isinstance(v, (str, int, float)) and str(v).strip())
        found[ref] = RequiredField(ref, f.get("name") or ref, type_, values, _text(f.get("defaultValue")))
    return found


def _text(value) -> str:
    """A field's value the way value_of() reads it."""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return str(value).strip() if isinstance(value, (str, int, float)) else ""


def named_field(client: TfsClient, kind: str, name: str, fields: dict) -> RequiredField | None:
    """The field of a work item type with this name on the form, with its options and its default, or None. A default
    that only the project's rules set is read from a trial with `fields` that saves nothing."""
    field = next((f for f in _fields(client, kind).values() if f.name.casefold() == name.casefold()), None)
    if field is None or field.default:
        return field
    try:
        made = client.call("POST", f"/wit/workitems/${urllib.parse.quote(kind, safe='')}", patch=True,
                           query={"validateOnly": "true"},
                           body=[{"op": "add", "path": f"/fields/{ref}", "value": v} for ref, v in fields.items()])
    except TfsError as error:
        if error.status in (0, 401, 403):
            raise
        return field  # another required field is missing, so the server does not say
    return replace(field, default=_text((made.get("fields") or {}).get(field.ref)))


def _named(error: TfsError, known: dict[str, RequiredField]) -> list[RequiredField]:
    by_name = {f.name.casefold(): f for f in known.values()}
    found = [known[ref] for ref in error.fields if ref in known]
    found += [by_name[n.casefold()] for n in _NAMED.findall(str(error)) if n.casefold() in by_name]
    return [f for f in dict.fromkeys(found) if f.ref not in _OWN_INPUTS]


def missing(client: TfsClient, kind: str, fields: dict, links: tuple[dict, ...] = ()
            ) -> tuple[list[RequiredField], TfsError | None]:
    """What the server still wants, or does not accept, for a new work item with these fields; and its refusal when
    trial values did not help. Raises TfsError when the server cannot be asked."""
    known: dict[str, RequiredField] = {}
    found: dict[str, RequiredField] = {}
    values = dict(fields)
    refusal = None
    for _ in range(MAX_ROUNDS):
        patch = [{"op": "add", "path": f"/fields/{ref}", "value": value} for ref, value in values.items()]
        try:
            client.call("POST", f"/wit/workitems/${urllib.parse.quote(kind, safe='')}", patch=True,
                        query={"validateOnly": "true"}, body=[*patch, *links])
            return list(found.values()), None
        except TfsError as error:
            if error.status in (0, 401, 403):
                raise
            refusal = error
        known = known or _fields(client, kind)
        new = [f for f in _named(refusal, known) if f.ref not in found]
        if not new:
            break
        for field in new:
            found[field.ref] = field
            values[field.ref] = _trial(field)
    return list(found.values()), refusal