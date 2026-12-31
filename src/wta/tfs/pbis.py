"""Read a product backlog item from TFS as the start of a smoke page: its requirements and pictures.

A backlog item has no page address, so the tester adds that before anything is saved."""

from dataclasses import dataclass, field

from wta.db.pictures import PictureDraft
from wta.tfs import cases
from wta.tfs.bugs import ACCEPTANCE, MAX_NAME, read_html, take_pictures
from wta.tfs.client import TfsClient

NO_TEXT = "It has no description or acceptance criteria. Type what the page must do."


@dataclass(frozen=True)
class PbiContent:
    id: int
    title: str
    project: str
    requirements: str
    pictures: list[PictureDraft] = field(default_factory=list)
    note: str = ""  # what is missing or could not be taken along

    @property
    def page_name(self) -> str:
        return f"{name_start(self.id)} {self.title}"[:MAX_NAME].strip()


def name_start(tfs_id: int) -> str:
    return f"PBI {tfs_id}:"


def picture_caption(tfs_id: int) -> str:
    return f"From TFS backlog item {tfs_id}"


def requirements_of(fields: dict) -> str:
    """The description, then the acceptance criteria when the item has any."""
    description, criteria = ("\n".join(read_html(fields.get(name))[0]) for name in (cases.DESCRIPTION, ACCEPTANCE))
    if description and criteria:
        return f"{description}\n\nAcceptance criteria:\n{criteria}"
    return description or criteria


def fetch(client: TfsClient, tfs_id: int) -> PbiContent:
    item = client.call("GET", f"/wit/workitems/{tfs_id}", query={"$expand": "relations"}, in_project=False)
    fields = item["fields"]
    pictures, note = take_pictures(client, item, (cases.DESCRIPTION, ACCEPTANCE), picture_caption(tfs_id))
    requirements = requirements_of(fields)
    return PbiContent(tfs_id, " ".join(str(fields.get(cases.TITLE) or "").split()),
                      fields.get("System.TeamProject") or client.project, requirements, pictures,
                      " ".join(filter(None, (note, "" if requirements else NO_TEXT))))