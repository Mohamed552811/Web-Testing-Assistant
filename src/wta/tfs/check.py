"""Test connection: what an Azure DevOps Server (TFS) accepts, without saving anything on it.

Reads are plain GETs or queries. Creating a test case, a bug or a comment is only tried with the server's own
"validateOnly" switch. Uploading an attachment has no such switch, so it is not tried.
The report holds text of the work items it read; the app writes it to a file only when the user asks.
"""

import urllib.parse
from collections.abc import Callable

from wta.tfs.client import VERSIONS, TfsClient, TfsError
from wta.tfs.required import missing

SIGN_IN = "Sign-in and API version"
RESOURCES = ("workitems", "wiql", "attachments", "comments", "classificationnodes", "workitemtypes")
SAMPLE_STEPS = ('<steps id="0" last="2"><step id="2" type="ValidateStep">'
                '<parameterizedString isformatted="true">Open the page</parameterizedString>'
                '<parameterizedString isformatted="true">The page opens</parameterizedString>'
                '<description/></step></steps>')


def _find_version(client: TfsClient) -> dict:
    refused: list[str] = []
    last = TfsError(0, "No API version was accepted.")
    for version in VERSIONS:
        try:
            types = client.call("GET", "/wit/workitemtypes", version=version)
        except TfsError as error:
            if error.status in (0, 401):  # another version would not help
                raise
            refused.append(f"{version}: {error}")
            last = error
            continue
        client.version = version
        return {"api_version": version, "refused": refused, "work_item_types": [t["name"] for t in types["value"]]}
    raise last


def _user(client: TfsClient) -> str:
    answer = client.call("GET", "/connectionData", version=f"{client.version}-preview", in_project=False)
    return answer["authenticatedUser"]["providerDisplayName"]


def _routes(client: TfsClient) -> dict:
    answer = client.call("OPTIONS", "/", version=None, in_project=False)
    return {f"{r['area']}/{r['resourceName']}": {k: r.get(k) for k in ("routeTemplate", "releasedVersion", "maxVersion")}
            for r in answer["value"]
            if r.get("area", "").lower() == "wit" and r.get("resourceName", "").lower() in RESOURCES}


def _categories(client: TfsClient) -> dict:
    wanted = {"Microsoft.RequirementCategory", "Microsoft.BugCategory", "Microsoft.TestCaseCategory"}
    answer = client.call("GET", "/wit/workitemtypecategories")
    return {c["referenceName"]: [t["name"] for t in c["workItemTypes"]]
            for c in answer["value"] if c["referenceName"] in wanted}


def _required_fields(client: TfsClient, kind: str) -> list[dict]:
    answer = client.call("GET", f"/wit/workitemtypes/{urllib.parse.quote(kind, safe='')}/fields")
    return [{"field": f["referenceName"], "default": f.get("defaultValue")}
            for f in answer["value"] if f.get("alwaysRequired")]


def _paths(client: TfsClient) -> dict:
    def count(node: dict) -> int:
        return 1 + sum(map(count, node.get("children", ())))

    answer = client.call("GET", "/wit/classificationnodes", query={"$depth": 10})
    return {node["structureType"]: count(node) for node in answer["value"]}


def _links(client: TfsClient) -> dict:
    answer = client.call("GET", "/wit/workitemrelationtypes", in_project=False)
    return {r["referenceName"]: r["name"] for r in answer["value"]
            if "TestedBy" in r["referenceName"] or r["referenceName"] in ("AttachedFile", "System.LinkTypes.Related")}


def _newest(client: TfsClient, kind: str) -> int | None:
    name = kind.replace("'", "''")
    query = ("SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
             f"AND [System.WorkItemType] = '{name}' ORDER BY [System.Id] DESC")
    found = client.call("POST", "/wit/wiql", query={"$top": 1}, body={"query": query})["workItems"]
    return found[0]["id"] if found else None


def _item(client: TfsClient, item_id: int, fields: tuple[str, ...]) -> dict:
    answer = client.call("GET", f"/wit/workitems/{item_id}", query={"$expand": "relations"})
    values = answer["fields"]
    return {"id": item_id, "type": values.get("System.WorkItemType"),
            "fields": {name: values.get(name) for name in fields},
            "relations": sorted({r["rel"] for r in answer.get("relations") or ()})}


def _try_create(client: TfsClient, kind: str, fields: dict, backlog_id: int | None = None) -> dict:
    links = ()
    if backlog_id:
        links = ({"op": "add", "path": "/relations/-",
                  "value": {"rel": "Microsoft.VSTS.Common.TestedBy-Reverse",
                            "url": f"{client.collection}/_apis/wit/workItems/{backlog_id}"}},)
    needed, refusal = missing(client, kind, fields, links)
    if refusal is not None:
        raise refusal
    found = {"accepted": "nothing saved" + (f", linked to {backlog_id}" if backlog_id else "")}
    if needed:
        found["note"] = f"the export will ask for {', '.join(f.name for f in needed)}"
        found["required"] = [vars(f) for f in needed]
    return found


def _try_comment(client: TfsClient, bug_id: int) -> str:
    client.call("PATCH", f"/wit/workitems/{bug_id}", query={"validateOnly": "true"}, patch=True,
                body=[{"op": "add", "path": "/fields/System.History", "value": "Check from Web Testing Assistant"}])
    return "accepted through System.History, nothing saved"


def run_checks(client: TfsClient, backlog_id: int | None = None,
               progress: Callable[[str, bool, str], None] = lambda name, ok, detail: None) -> dict:
    """Run every check and return {name: {"ok", "result" | "error"}}. Stops early when the server is not usable."""
    report: dict = {}

    class Unreachable(Exception):
        pass

    def check(name: str, action, *args):
        try:
            result = action(client, *args)
        except TfsError as error:
            report[name] = {"ok": False, "status": error.status, "error": str(error)}
            progress(name, False, str(error))
            if error.status == 0:  # do not wait for the timeout of every other check
                raise Unreachable from None
            return None
        except (KeyError, TypeError, AttributeError, IndexError) as error:
            report[name] = {"ok": False, "error": f"Unexpected answer: {error!r}"}
            progress(name, False, "The server's answer was not in the expected form.")
            return None
        report[name] = {"ok": True, "result": result}
        progress(name, True, result.get("note", "") if isinstance(result, dict) else "")
        return result

    try:
        if check(SIGN_IN, _find_version) is None:
            return report
        check("Signed-in user", _user)
        check("API routes", _routes)
        kinds = check("Work item types", _categories) or {}
        case_kind = (kinds.get("Microsoft.TestCaseCategory") or ["Test Case"])[0]
        bug_kind = (kinds.get("Microsoft.BugCategory") or ["Bug"])[0]
        check("Required test case fields", _required_fields, case_kind)
        check("Required bug fields", _required_fields, bug_kind)
        check("Area and iteration paths", _paths)
        check("Link types", _links)
        if backlog_id:
            check("Read the backlog item", _item, backlog_id, ("System.Title", "System.State"))
        case_id = check("Find a test case", _newest, case_kind)
        if case_id:
            check("Read the test case's steps", _item, case_id, ("System.Title", "Microsoft.VSTS.TCM.Steps"))
        bug_id = check("Find a bug", _newest, bug_kind)
        if bug_id:
            check("Read the bug", _item, bug_id,
                  ("System.Title", "System.State", "Microsoft.VSTS.TCM.ReproSteps", "Microsoft.VSTS.TCM.SystemInfo",
                   "Microsoft.VSTS.Common.Severity", "Microsoft.VSTS.Common.Priority"))
        check("May create a test case" + (" linked to the backlog item" if backlog_id else ""), _try_create, case_kind,
              {"System.Title": "Web Testing Assistant check", "Microsoft.VSTS.TCM.Steps": SAMPLE_STEPS}, backlog_id)
        check("May create a bug", _try_create, bug_kind,
              {"System.Title": "Web Testing Assistant check", "Microsoft.VSTS.TCM.ReproSteps": "<p>Check</p>"})
        if bug_id:
            check("May comment on a bug", _try_comment, bug_id)
    except Unreachable:
        pass
    return report
