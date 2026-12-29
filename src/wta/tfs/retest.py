"""The result of a retest as a comment on the TFS bug. Only the comment and screenshots are added: the bug's state
and its other fields are never sent."""

import enum
from datetime import date
from html import escape

from wta import __version__
from wta.db.models import Step, StepStatus
from wta.tfs.client import TfsClient


class Verdict(enum.StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    UNCLEAR = "unclear"  # nothing failed, but some steps were blocked or not run


_SUMMARY = {Verdict.PASSED: "not reproduced.", Verdict.FAILED: "the problem still happens.",
            Verdict.UNCLEAR: "the retest could not be completed."}
_WORDS = {StepStatus.FAIL: "failed", StepStatus.BLOCKED: "was blocked", StepStatus.NOT_RUN: "was not run"}


def is_reviewed(steps: list[Step]) -> bool:
    return bool(steps) and all(step.final_status is not None for step in steps)


def verdict(steps: list[Step]) -> Verdict:
    """From the tester's final statuses, not from Claude's."""
    statuses = {step.final_status for step in steps}
    if StepStatus.FAIL in statuses:
        return Verdict.FAILED
    return Verdict.PASSED if statuses == {StepStatus.PASS} else Verdict.UNCLEAR


def comment_text(steps: list[Step], url: str, day: date) -> str:
    lines = [f"Retested with Web Testing Assistant {__version__}: {_SUMMARY[verdict(steps)]}",
             f"Tested on {url}, {day.isoformat()}, {len(steps)} step{'s' if len(steps) != 1 else ''}."]
    for step in steps:
        if step.final_status == StepStatus.PASS:
            continue
        lines += ["", f"Step {step.order} {_WORDS[step.final_status]}: {step.action}"]
        lines += [f"{label}: {text}" for label, text in (
            ("Expected", step.expected_result), ("Actual", step.actual_result),
            ("Tester's note", step.latest_review.comment)) if text]
    return "\n".join(lines)


def send(client: TfsClient, tfs_id: int, text: str, files: list[tuple[str, bytes]]) -> None:
    """Upload the files, then add them and the comment in one change."""
    patch = []
    for name, data in files:
        uploaded = client.upload("/wit/attachments", {"fileName": name}, data)
        patch.append({"op": "add", "path": "/relations/-", "value": {
            "rel": "AttachedFile", "url": uploaded["url"],
            "attributes": {"comment": "Retest with Web Testing Assistant"}}})
    history = escape(text.strip(), quote=False).replace("\n", "<br/>")
    patch.append({"op": "add", "path": "/fields/System.History", "value": history})
    client.call("PATCH", f"/wit/workitems/{tfs_id}", body=patch, patch=True, in_project=False)