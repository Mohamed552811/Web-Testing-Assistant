"""A small stand-in for an Azure DevOps Server, for tests. It follows the documented REST shapes, not a real server."""

import base64
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "fake-token"
PROJECT = "Test Project"
USER = "Test Tester"
STEPS = '<steps id="0" last="2"><step id="2" type="ActionStep"/></steps>'


class FakeTfs:
    def __init__(self, versions=("7.0",), redirect_to: str = ""):
        self.versions = versions
        self.redirect_to = redirect_to
        self.requests: list[tuple[str, str, dict, object]] = []  # method, path, query, body
        self.saved = 0  # writes without validateOnly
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
        body = json.loads(raw) if raw else None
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
        data = json.dumps(answer).encode()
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
            return 200, {"value": [{"referenceName": "Microsoft.VSTS.Common.TestedBy-Reverse", "name": "Tests"},
                                   {"referenceName": "System.LinkTypes.Hierarchy-Forward", "name": "Child"}]}
        if not path.startswith(f"{project}/wit/"):
            return 404, {"message": f"No project or route: {path}"}
        route = path.removeprefix(f"{project}/wit/")
        if method in ("POST", "PATCH") and route.startswith("workitems/"):
            if handler.headers.get("Content-Type") != "application/json-patch+json":
                return 415, {"message": "wrong content type"}
            if query.get("validateOnly") != "true":
                self.saved += 1
            return 200, {"id": 0, "fields": {}}
        if method == "POST" and route == "wiql":
            return 200, {"workItems": [{"id": 21 if "'Bug'" in body["query"] else 11}]}
        if method != "GET":
            return 405, {"message": "method not allowed"}
        if route.startswith("workitems/"):
            kinds = {"5": "Product Backlog Item", "11": "Test Case", "21": "Bug"}
            item_id = route.removeprefix("workitems/")
            if item_id not in kinds:
                return 404, {"message": f"Work item {item_id} does not exist."}
            fields = {"System.WorkItemType": kinds[item_id], "System.Title": f"Item {item_id}"}
            if item_id == "11":
                fields["Microsoft.VSTS.TCM.Steps"] = STEPS
            return 200, {"id": int(item_id), "fields": fields, "relations": [{"rel": "AttachedFile", "url": "x"}]}
        answers = {
            "workitemtypes": [{"name": "Bug"}, {"name": "Test Case"}, {"name": "Product Backlog Item"}],
            "workitemtypecategories": [
                {"referenceName": "Microsoft.BugCategory", "workItemTypes": [{"name": "Bug"}]},
                {"referenceName": "Microsoft.TestCaseCategory", "workItemTypes": [{"name": "Test Case"}]}],
            "workitemtypes/Bug/fields": [{"referenceName": "System.Title", "alwaysRequired": True}],
            "workitemtypes/Test Case/fields": [{"referenceName": "System.Title", "alwaysRequired": True},
                                               {"referenceName": "System.Tags", "alwaysRequired": False}],
            "classificationnodes": [{"structureType": "area", "children": [{"structureType": "area"}]},
                                    {"structureType": "iteration"}],
        }
        return (200, {"value": answers[route]}) if route in answers else (404, {"message": f"No route: {route}"})
