"""Check what an Azure DevOps Server (TFS) accepts, before the app's TFS connection is built (milestone M0).

    .venv\\Scripts\\python tools\\tfs_check.py

Asks for the collection address, the project and a personal access token (typed hidden, never saved or printed).
Nothing is saved on the server: reads are plain GETs or queries, and creating a test case, a bug or a comment is
only tried with the server's own "validateOnly" switch. Uploading an attachment has no such switch, so it is not tried.

The findings go to build/tfs-check.json. That file holds text from the chosen work items; it is ignored by git.
"""

import argparse
import base64
import getpass
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORT = ROOT / "build" / "tfs-check.json"
VERSIONS = ("7.1", "7.0")
TIMEOUT = 20
RESOURCES = ("workitems", "wiql", "attachments", "comments", "classificationnodes", "workitemtypes")
SAMPLE_STEPS = ('<steps id="0" last="2"><step id="2" type="ValidateStep">'
                '<parameterizedString isformatted="true">Open the page</parameterizedString>'
                '<parameterizedString isformatted="true">The page opens</parameterizedString>'
                '<description/></step></steps>')


class TfsError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}" if status else message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token to another address, so it is reported instead of followed."""

    def redirect_request(self, *args, **kwargs):
        return None


class Server:
    def __init__(self, collection: str, project: str, token: str):
        self.collection = collection.rstrip("/")
        self.project = project
        self.version = VERSIONS[-1]
        self._auth = "Basic " + base64.b64encode(f":{token}".encode()).decode()
        self._opener = urllib.request.build_opener(_NoRedirect)

    def call(self, method: str, path: str, *, query: dict | None = None, body=None, patch: bool = False,
             version: str | None = "", in_project: bool = True):
        base = self.collection + ("/" + urllib.parse.quote(self.project) if in_project else "")
        params = dict(query or {})
        if version is not None:
            params["api-version"] = version or self.version
        url = f"{base}/_apis{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
        headers = {"Authorization": self._auth, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json-patch+json" if patch else "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener.open(request, timeout=TIMEOUT) as response:
                raw, status = response.read(), response.status
        except urllib.error.HTTPError as error:
            raise TfsError(error.code, _message(error)) from None
        except OSError as error:  # URLError, timeouts and certificate errors
            raise TfsError(0, f"no answer: {getattr(error, 'reason', error)}") from None
        try:
            return json.loads(raw)
        except ValueError:  # a sign-in page instead of data
            raise TfsError(status, "the answer is not JSON (a sign-in page?)") from None


def _message(error: urllib.error.HTTPError) -> str:
    if error.code == 401:
        return "sign-in refused (token wrong, expired or too small a scope, or tokens turned off on the server)"
    if 300 <= error.code < 400:
        return "the server redirects this address; check the collection address"
    try:
        return json.loads(error.read())["message"]
    except (ValueError, KeyError, TypeError, OSError):
        return str(error.reason)


def find_version(server: Server) -> dict:
    errors = []
    for version in VERSIONS:
        try:
            types = server.call("GET", "/wit/workitemtypes", version=version)
        except TfsError as error:
            if error.status in (0, 401):  # another version would not help
                raise
            errors.append(f"{version} -> {error}")
            continue
        server.version = version
        return {"api_version": version, "refused": errors, "work_item_types": [t["name"] for t in types["value"]]}
    raise TfsError(0, "; ".join(errors))


def resources(server: Server) -> dict:
    answer = server.call("OPTIONS", "/", version=None, in_project=False)
    return {f"{r['area']}/{r['resourceName']}": {k: r.get(k) for k in ("routeTemplate", "releasedVersion", "maxVersion")}
            for r in answer["value"]
            if r.get("area", "").lower() == "wit" and r.get("resourceName", "").lower() in RESOURCES}


def categories(server: Server) -> dict:
    wanted = {"Microsoft.RequirementCategory", "Microsoft.BugCategory", "Microsoft.TestCaseCategory"}
    answer = server.call("GET", "/wit/workitemtypecategories")
    return {c["referenceName"]: [t["name"] for t in c["workItemTypes"]]
            for c in answer["value"] if c["referenceName"] in wanted}


def required_fields(server: Server, kind: str) -> list[dict]:
    answer = server.call("GET", f"/wit/workitemtypes/{urllib.parse.quote(kind)}/fields")
    return [{"field": f["referenceName"], "default": f.get("defaultValue")}
            for f in answer["value"] if f.get("alwaysRequired")]


def paths(server: Server) -> dict:
    def count(node: dict) -> int:
        return 1 + sum(map(count, node.get("children", ())))

    answer = server.call("GET", "/wit/classificationnodes", query={"$depth": 10})
    return {node["structureType"]: count(node) for node in answer["value"]}


def test_links(server: Server) -> dict:
    answer = server.call("GET", "/wit/workitemrelationtypes", in_project=False)
    return {r["referenceName"]: r["name"] for r in answer["value"]
            if "TestedBy" in r["referenceName"] or r["referenceName"] in ("AttachedFile", "System.LinkTypes.Related")}


def newest(server: Server, kind: str) -> int | None:
    name = kind.replace("'", "''")
    query = (f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
             f"AND [System.WorkItemType] = '{name}' ORDER BY [System.Id] DESC")
    found = server.call("POST", "/wit/wiql", query={"$top": 1}, body={"query": query})["workItems"]
    return found[0]["id"] if found else None


def item(server: Server, item_id: int, fields: tuple[str, ...]) -> dict:
    answer = server.call("GET", f"/wit/workitems/{item_id}", query={"$expand": "relations"})
    values = answer["fields"]
    return {"id": item_id, "type": values.get("System.WorkItemType"),
            "fields": {name: values.get(name) for name in fields},
            "relations": sorted({r["rel"] for r in answer.get("relations") or ()})}


def try_create(server: Server, kind: str, fields: dict, backlog_id: int | None = None) -> str:
    patch = [{"op": "add", "path": f"/fields/{name}", "value": value} for name, value in fields.items()]
    if backlog_id:
        patch.append({"op": "add", "path": "/relations/-",
                      "value": {"rel": "Microsoft.VSTS.Common.TestedBy-Reverse",
                                "url": f"{server.collection}/_apis/wit/workItems/{backlog_id}"}})
    server.call("POST", f"/wit/workitems/${urllib.parse.quote(kind)}", query={"validateOnly": "true"},
                body=patch, patch=True)
    return "accepted (validated only, nothing saved)" + (f", linked to {backlog_id}" if backlog_id else "")


def try_comment(server: Server, bug_id: int) -> str:
    server.call("PATCH", f"/wit/workitems/{bug_id}", query={"validateOnly": "true"}, patch=True,
                body=[{"op": "add", "path": "/fields/System.History", "value": "Check from Web Testing Assistant"}])
    return "accepted through System.History (validated only, nothing saved)"


def run_checks(server: Server, backlog_id: int | None = None, test_case_id: int | None = None,
               bug_id: int | None = None, say=print) -> dict:
    report: dict = {}

    def check(name: str, action, *args):
        try:
            result = action(*args)
        except TfsError as error:
            report[name] = {"ok": False, "status": error.status, "error": str(error)}
            say(f"  NO  {name}: {error}")
            return None
        except (KeyError, TypeError, AttributeError) as error:
            report[name] = {"ok": False, "error": f"unexpected answer: {error!r}"}
            say(f"  NO  {name}: unexpected answer from the server")
            return None
        report[name] = {"ok": True, "result": result}
        say(f"  ok  {name}")
        return result

    if check("sign-in and API version", find_version, server) is None:
        return report
    check("API routes", resources, server)
    kinds = check("work item types", categories, server) or {}
    case_kind = (kinds.get("Microsoft.TestCaseCategory") or ["Test Case"])[0]
    bug_kind = (kinds.get("Microsoft.BugCategory") or ["Bug"])[0]
    check("required test case fields", required_fields, server, case_kind)
    check("required bug fields", required_fields, server, bug_kind)
    check("area and iteration paths", paths, server)
    check("link types", test_links, server)

    if backlog_id:
        check("backlog item", item, server, backlog_id, ("System.Title", "System.State"))
    test_case_id = test_case_id or check("find a test case", newest, server, case_kind)
    if test_case_id:
        check("test case steps", item, server, test_case_id, ("System.Title", "Microsoft.VSTS.TCM.Steps"))
    bug_id = bug_id or check("find a bug", newest, server, bug_kind)
    if bug_id:
        check("bug fields", item, server, bug_id,
              ("System.Title", "System.State", "Microsoft.VSTS.TCM.ReproSteps", "Microsoft.VSTS.TCM.SystemInfo",
               "Microsoft.VSTS.Common.Severity", "Microsoft.VSTS.Common.Priority"))

    check("create a test case", try_create, server, case_kind,
          {"System.Title": "Web Testing Assistant check", "Microsoft.VSTS.TCM.Steps": SAMPLE_STEPS}, backlog_id)
    check("create a bug", try_create, server, bug_kind,
          {"System.Title": "Web Testing Assistant check", "Microsoft.VSTS.TCM.ReproSteps": "<p>Check</p>"})
    if bug_id:
        check("comment on a bug", try_comment, server, bug_id)
    return report


def collection_address(text: str, allow_http: bool = False) -> str:
    parts = urllib.parse.urlsplit(text.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SystemExit("The address must look like https://tfs.example.local/DefaultCollection")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise SystemExit("Give only the collection address, without a user name, password or anything after '?'.")
    if parts.scheme == "http" and not allow_http:
        raise SystemExit("This address is http, so the token would travel unencrypted. Use https, or add --allow-http "
                         "if the server has only http and you accept that on your network.")
    return text.strip().rstrip("/")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check what an Azure DevOps Server accepts. Saves nothing on it.")
    parser.add_argument("--url", help="collection address, e.g. https://tfs.example.local/DefaultCollection")
    parser.add_argument("--project")
    parser.add_argument("--backlog", type=int, help="ID of a backlog item to try the link with")
    parser.add_argument("--test-case", type=int, help="ID of a test case made by hand (default: the newest)")
    parser.add_argument("--bug", type=int, help="ID of a bug (default: the newest)")
    parser.add_argument("--allow-http", action="store_true", help="accept an unencrypted http address")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(errors="replace")

    url = collection_address(args.url or input("Collection address: "), args.allow_http)
    project = (args.project or input("Project name: ")).strip()
    backlog = args.backlog
    if backlog is None and args.url is None:
        answer = input("A backlog item's ID (Enter to skip): ").strip()
        if answer and not answer.isdigit():
            raise SystemExit("The backlog ID must be a number.")
        backlog = int(answer) if answer else None
    token = getpass.getpass("Personal access token (hidden while you paste it): ").strip()
    if not project or not token:
        raise SystemExit("The project and the token are both needed.")

    report = run_checks(Server(url, project, token), backlog, args.test_case, args.bug)
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    failed = sum(not entry["ok"] for entry in report.values())
    print(f"{len(report) - failed} of {len(report)} checks passed. Findings: {REPORT}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
