"""A small stand-in for an Azure DevOps Server, for tests. It follows the documented REST shapes, not a real server."""

import base64
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "fake-token"
PROJECT = "Test Project"
USER = "Test Tester"
# ID: type, title, project
ITEMS = {1: ("Product Backlog Item", "Login page", PROJECT), 5: ("Product Backlog Item", "Item 5", PROJECT),
         7: ("Bug", "Orders", PROJECT), 10: ("Product Backlog Item", "Something unrelated", PROJECT),
         12: ("Product Backlog Item", "Elsewhere", "Other Project")}
STEPS = '<steps id="0" last="2"><step id="2" type="ActionStep"/></steps>'


class FakeTfs:
    def __init__(self, versions=("7.0",), redirect_to: str = ""):
        self.versions = versions
        self.redirect_to = redirect_to
        self.requests: list[tuple[str, str, dict, object]] = []  # method, path, query, body
        self.saved = 0  # writes without validateOnly
        self.items: dict[int, dict] = {}  # what was created: id -> rev, kind, fields, relations
        self.files: dict[str, bytes] = {}  # attachments: ID -> content
        # Rules of the project: work item type -> {reference name: (name, type, allowed values)}
        self.required: dict[str, dict[str, tuple]] = {}
        self.form_fields: dict[str, list[dict]] = {}  # work item type -> more fields on its form, none required
        self.rule_defaults: dict = {}  # what the project's rules fill in for a new work item
        self.refused_links: set[str] = set()  # link types the project does not allow
        self.lists_rules = False  # whether a refusal lists every field, or only names the first one
        self.bug_fields = ["Microsoft.VSTS.TCM.ReproSteps", "Microsoft.VSTS.TCM.SystemInfo",
                           "Microsoft.VSTS.Common.Severity", "Microsoft.VSTS.Common.Priority"]
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self):
                fake._answer(self)

            do_GET = do_POST = do_PATCH = do_OPTIONS = _serve

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}/DefaultCollection"
        threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()

    def _answer(self, handler):
        parts = urllib.parse.urlsplit(handler.path)
        path = urllib.parse.unquote(parts.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        raw = handler.rfile.read(int(handler.headers.get("Content-Length") or 0))
        binary = handler.headers.get("Content-Type") == "application/octet-stream"
        body = raw if binary else json.loads(raw) if raw else None
        self.requests.append((handler.command, path, query, body))
        if self.redirect_to:
            handler.send_response(302)
            handler.send_header("Location", self.redirect_to)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        expected = "Basic " + base64.b64encode(f":{TOKEN}".encode()).decode()
        if handler.headers.get("Authorization") != expected:
            status, answer = 401, {"message": "denied"}
        elif handler.command != "OPTIONS" and query.get("api-version", "").removesuffix("-preview") not in self.versions:
            status, answer = 400, {"message": "The requested REST API version is out of range for this server."}
        else:
            status, answer = self._route(handler, path, query, body)
        data = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def _route(self, handler, path, query, body):
        method = handler.command
        collection, project = "/DefaultCollection/_apis", f"/DefaultCollection/{PROJECT}/_apis"
        if method == "OPTIONS" and path == f"{collection}/":
            return 200, {"value": [{"area": "wit", "resourceName": "workItems", "routeTemplate": "{project}/_apis/wit",
                                    "releasedVersion": "7.0", "maxVersion": "7.1"},
                                   {"area": "git", "resourceName": "repositories"}]}
        if method == "GET" and path == f"{collection}/connectionData":
            return 200, {"authenticatedUser": {"providerDisplayName": USER}}
        if method == "GET" and path == f"{collection}/wit/workitemrelationtypes":
            kinds = (("Microsoft.VSTS.Common.TestedBy-Reverse", "Tests"), ("System.LinkTypes.Related", "Related"),
                     ("System.LinkTypes.Hierarchy-Forward", "Child"), ("System.LinkTypes.Hierarchy-Reverse", "Parent"),
                     ("System.LinkTypes.Dependency-Reverse", "Predecessor"),
                     ("System.LinkTypes.Remote.Related", "Remote Related"),
                     ("Microsoft.VSTS.TestCase.SharedStepReferencedBy-Reverse", "Shared Steps"))
            return 200, {"value": [
                *({"referenceName": ref, "name": name, "attributes": {"usage": "workItemLink", "enabled": True}}
                  for ref, name in kinds),
                {"referenceName": "System.LinkTypes.Old", "name": "Old",
                 "attributes": {"usage": "workItemLink", "enabled": False}},
                {"referenceName": "AttachedFile", "name": "Attached File", "attributes": {"usage": "resourceLink"}}]}
        if method == "GET" and path == f"{collection}/wit/workitems":
            ids = [int(i) for i in query["ids"].split(",")]
            made = {i: {"id": i, "fields": self.items[i]["fields"],
                        **({"relations": self.items[i]["relations"]} if query.get("$expand") == "relations" else {})}
                    for i in ids if i in self.items}
            if len(ids) > 200:
                return 400, {"message": "too many ids"}
            if query.get("errorPolicy") != "omit" and set(ids) - set(ITEMS) - set(made):
                return 404, {"message": "a work item does not exist"}
            return 200, {"value": [{"id": i, "fields": dict(zip(
                ("System.WorkItemType", "System.Title", "System.TeamProject", "System.State"),
                (*ITEMS[i], "Active")))} if i in ITEMS else made.get(i) for i in ids]}
        if path.startswith((f"{collection}/wit/workitems/", f"{collection}/wit/attachments/")):
            path = path.replace(collection, project, 1)  # these two also work without the project
        if not path.startswith(f"{project}/wit/"):
            return 404, {"message": f"No project or route: {path}"}
        route = path.removeprefix(f"{project}/wit/")
        if method in ("POST", "PATCH") and route.startswith("workitems/"):
            if handler.headers.get("Content-Type") != "application/json-patch+json":
                return 415, {"message": "wrong content type"}
            if refusal := self._broken_rules(route.removeprefix("workitems/"), body):
                return 400, refusal
            if any(isinstance(step.get("value"), dict) and step["value"].get("rel") in self.refused_links
                   for step in body):
                return 400, {"message": "The link is not allowed."}
            if query.get("validateOnly") == "true":
                return 200, {"id": 0, "fields": dict(self.rule_defaults)}
            self.saved += 1
            return self._write(route.removeprefix("workitems/"), body)
        if method == "POST" and route == "attachments":
            file_id = f"{len(self.files):08x}-0000-0000-0000-000000000000"
            self.files[file_id] = body
            return 201, {"id": file_id, "url": f"{self.url}/_apis/wit/attachments/{file_id}?fileName={query['fileName']}"}
        if method == "GET" and route.startswith("attachments/"):
            file = self.files.get(route.removeprefix("attachments/"))
            return (404, {"message": "The attachment does not exist."}) if file is None else (200, file)
        if route == "wiql/q-flat":
            return 200, {"workItems": [{"id": i} for i in self.items]}
        if route == "wiql/q-tree":
            return 200, {"workItemRelations": [{"target": {"id": i}} for i in self.items]}
        if method == "POST" and route == "wiql" and "IN GROUP" in body["query"]:
            return 200, {"workItems": [{"id": i} for i, item in self.items.items()
                                       if item["fields"]["System.WorkItemType"] == (
                                           "Bug" if "BugCategory" in body["query"] else "Product Backlog Item")
                                       and ("[System.Title] = " not in body["query"] or "[System.Title] = '" + item[
                                           "fields"]["System.Title"].replace("'", "''") + "'" in body["query"])
                                       ][:int(query["$top"])]}
        if method == "POST" and route == "wiql":
            return 200, {"workItems": [{"id": 21 if "'Bug'" in body["query"] else 11}]}
        if method != "GET":
            return 405, {"message": "method not allowed"}
        if route.startswith("workitems/"):
            kinds = {"5": "Product Backlog Item", "11": "Test Case", "21": "Bug"}
            item_id = route.removeprefix("workitems/")
            if item_id.isdigit() and int(item_id) in self.items:
                return 200, {"id": int(item_id), **self.items[int(item_id)]}
            if int(item_id) in ITEMS and query.get("$expand") == "relations" and item_id != "5":
                return 200, {"id": int(item_id), "rev": 1, "fields": {"System.Title": ITEMS[int(item_id)][1]},
                             "relations": self._tested_by(item_id)}
            if item_id not in kinds:
                return 404, {"message": f"Work item {item_id} does not exist."}
            fields = {"System.WorkItemType": kinds[item_id], "System.Title": f"Item {item_id}"}
            if item_id == "11":
                fields["Microsoft.VSTS.TCM.Steps"] = STEPS
            return 200, {"id": int(item_id), "fields": fields, "relations": [{"rel": "AttachedFile", "url": "x"},
                                                                              *self._tested_by(item_id)]}
        if route == "queries":
            return 200, {"value": [{"id": "f1", "name": "Shared Queries", "path": "Shared Queries", "isFolder": True,
                                    "hasChildren": True, "children": [
                                        {"id": "q-flat", "path": "Shared Queries/Open bugs"},
                                        {"id": "f2", "path": "Shared Queries/Team", "isFolder": True,
                                         "hasChildren": True}]}]}
        if route == "queries/f2":
            return 200, {"id": "f2", "isFolder": True, "children": [{"id": "q-tree", "path": "Shared Queries/Team/Tree"}]}
        answers = {
            "fields": [{"referenceName": ref, "name": name, "type": kind} for rules in self.required.values()
                       for ref, (name, kind, _allowed) in rules.items()],
            "workitemtypes/Bug/states": [{"name": "New"}, {"name": "Resolved"}],
            "workitemtypes/Product Backlog Item/states": [{"name": "New"}, {"name": "Approved"}],
            "workitemtypes": [{"name": "Bug"}, {"name": "Test Case"}, {"name": "Product Backlog Item"}],
            "workitemtypecategories": [
                {"referenceName": "Microsoft.RequirementCategory",
                 "workItemTypes": [{"name": "Product Backlog Item"}]},
                {"referenceName": "Microsoft.BugCategory", "workItemTypes": [{"name": "Bug"}]},
                {"referenceName": "Microsoft.TestCaseCategory", "workItemTypes": [{"name": "Test Case"}]}],
            "workitemtypes/Bug/fields": [{"referenceName": "System.Title", "alwaysRequired": True},
                                         *({"referenceName": name} for name in self.bug_fields)],
            "workitemtypes/Test Case/fields": [{"referenceName": "System.Title", "alwaysRequired": True},
                                               {"referenceName": "System.Tags", "alwaysRequired": False}],
            "classificationnodes": [{"structureType": "area", "name": PROJECT,
                                     "children": [{"structureType": "area", "name": "Orders"}]},
                                    {"structureType": "iteration", "name": PROJECT,
                                     "children": [{"structureType": "iteration", "name": "Sprint 1"}]}],
        }
        for kind, rules in self.required.items():
            answers[f"workitemtypes/{kind}/fields"] += [
                {"referenceName": ref, "name": name, "alwaysRequired": False,
                 **({"allowedValues": allowed} if query.get("$expand") == "allowedValues" else {})}
                for ref, (name, _type, allowed) in rules.items()]
        for kind, more in self.form_fields.items():
            answers[f"workitemtypes/{kind}/fields"] += more
        return (200, {"value": answers[route]}) if route in answers else (404, {"message": f"No route: {route}"})

    def _broken_rules(self, target: str, patch: list[dict]) -> dict | None:
        """The refusal of a new work item that lacks a required value or has one that is not allowed."""
        sent = {step["path"].removeprefix("/fields/"): step.get("value") for step in patch}
        types = {"integer": int, "double": (int, float), "boolean": bool}
        broken = [(ref, name) for ref, (name, kind, allowed) in self.required.get(target.removeprefix("$"), {}).items()
                  if sent.get(ref) in (None, "") or (allowed and str(sent[ref]) not in allowed)
                  or not isinstance(sent[ref], types.get(kind, str))]
        if not broken:
            return None
        more = f" {len(broken) - 1} additional errors occurred during validation of the work item." * (len(broken) > 1)
        return {"message": f"TF401320: Rule Error for field {broken[0][1]}. Error code: Required, HasValues, "
                           f"InvalidEmpty.{more}",
                **({"customProperties": {"RuleValidationErrors": [{"fieldReferenceName": ref} for ref, _n in broken]}}
                   if self.lists_rules else {})}

    def _tested_by(self, item_id: str) -> list[dict]:
        """The other side of the "Tests" links, as the server keeps it."""
        return [{"rel": "Microsoft.VSTS.Common.TestedBy-Forward", "url": f"{self.url}/_apis/wit/workItems/{i}"}
                for i, item in self.items.items() for r in item["relations"]
                if r["rel"] == "Microsoft.VSTS.Common.TestedBy-Reverse" and r["url"].endswith(f"/{item_id}")]

    def _write(self, target: str, patch: list[dict]):
        if target.startswith("$"):
            item_id = 1000 + len(self.items)
            item = {"rev": 0, "fields": {"System.WorkItemType": target[1:]}, "relations": []}
        elif target.isdigit() and int(target) in self.items:
            item_id = int(target)
            item = json.loads(json.dumps(self.items[item_id]))
        else:
            return 404, {"message": f"Work item {target} does not exist."}
        for step in patch:
            path, value = step["path"], step.get("value")
            if step["op"] == "test":
                if path != "/rev" or value != item["rev"]:
                    return 412, {"message": "The work item was changed by someone else."}
            elif path == "/relations/-":
                if value["rel"] == "AttachedFile":  # the server adds the name from the upload
                    value = {**value, "attributes": {**value["attributes"], "name": value["url"].split("fileName=")[1]}}
                item["relations"].append(value)
            elif step["op"] == "remove":
                del item["relations"][int(path.rsplit("/", 1)[1])]
            else:  # the server stores HTML a little differently from how it was sent
                name = path.removeprefix("/fields/")
                item["fields"][name] = value.replace("<br/>", "<br>") if name == "System.Description" else value
        if not item["fields"].get("System.Title"):
            return 400, {"message": "TF401320: Rule Error for field Title. It cannot be empty."}
        item["rev"] += 1
        self.items[item_id] = item
        return 200, {"id": item_id, **item}
