"""Splits the text of an expected result into the separate results it holds, one for each test step."""

import re

from wta.designer.validation import ASSERT_PREFIX

_BULLET = re.compile(r"\s*(?:[-*•▪–—]|\(?\d{1,2}[.)\-])\s+")
_BREAK = re.compile(r"[;؛](?=\s|$)|[.!?؟…][\"”'’)\]]?(?=\s+[^\Wa-z\d_]|\s+[\"“(\[])")
_ABBREVIATION = re.compile(r"(?:^|[\s(\[\"“])(?:e\.g|i\.e|vs|mr|mrs|ms|dr|st|fig|approx|incl|ref)\.$",
                           re.IGNORECASE)


def _inside(text: str) -> bool:
    """Whether the text ends inside quotation marks or brackets that are still open."""
    return text.count("“") > text.count("”") or text.count("(") > text.count(")") \
        or text.count("[") > text.count("]") or text.count('"') % 2 == 1


def _sentences(line: str) -> list[str]:
    parts, start = [], 0
    for found in _BREAK.finditer(line):
        before = line[start:found.end()]
        if _ABBREVIATION.search(before) or (_inside(before) and not _inside(line)):
            continue
        parts.append(line[start:found.start()] if found.group() in ";؛" else before)
        start = found.end()
    return [p.strip() for p in (*parts, line[start:]) if p.strip()]


def _without_prefix(text: str) -> str:
    rest = text.removeprefix(ASSERT_PREFIX).strip()
    return rest[:1].upper() + rest[1:] if rest and text.startswith(ASSERT_PREFIX) else text


def split_results(text: str) -> list[str]:
    """One text for each line, bullet, sentence or part between semicolons. "and" and commas never split. The items
    of a list keep its heading: "The form shows:" with "- Name" is "The form shows: Name"."""
    lines = [line for line in str(text).splitlines() if line.strip()]
    results, heading = [], ""
    for number, line in enumerate(lines):
        bullet = _BULLET.match(line)
        body = line[bullet.end():].strip() if bullet else line.strip()
        following = lines[number + 1] if number + 1 < len(lines) else ""
        if body.endswith(":") and not bullet and _BULLET.match(following):
            heading = _without_prefix(body)
            continue
        if not bullet:
            heading = ""
        for part in _sentences(body):
            part = _without_prefix(part)
            results.append(f"{heading} {part}" if heading else part)
    return results


def same_result(text: str) -> str:
    """The text as it is compared: without case, spacing and closing punctuation."""
    return " ".join(text.casefold().split()).rstrip(".!;؛ ")
