"""The only module that sends requests to an Azure DevOps Server (TFS): REST calls with a personal access token.

Requests go only to the collection address the user entered: redirects are reported, never followed, because a
redirect would carry the token to another address.
"""

import base64
import http.client
import json
import urllib.error
import urllib.parse
import urllib.request

VERSIONS = ("7.1", "7.0")  # tried in this order; Azure DevOps Server 2022 accepts at least 7.0
TIMEOUT = 20


class TfsError(Exception):
    """A request that failed, with a message for the user. status is 0 when the server did not answer."""

    def __init__(self, status: int, message: str, fields: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.status = status
        self.fields = fields  # reference names of the fields it was refused for, when the server lists them


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def split_address(text: str) -> tuple[str, str]:
    """(collection address, project) from what the user pasted; a board's address gives both.

    http://tfs.test:8080/Main/My%20Project/_boards/board -> ("http://tfs.test:8080/Main", "My Project")
    """
    text = text.strip()
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:  # address_problem explains it
        return text, ""
    segments = [s for s in parts.path.split("/") if s]
    page = next((i for i, s in enumerate(segments) if s.startswith("_")), None)
    if page is None or page < 2 or not parts.netloc:
        return text.rstrip("/"), ""
    base = urllib.parse.urlunsplit((parts.scheme, parts.netloc, "/".join(segments[:page - 1]), "", ""))
    return base, urllib.parse.unquote(segments[page - 1])


def without_project(address: str, project: str) -> str:
    """The address without the project at its end, or an empty text when it does not end with it."""
    base, _, last = address.rstrip("/").rpartition("/")
    same = urllib.parse.unquote(last).casefold() == project.casefold()
    return base if same and not address_problem(base) else ""


def address_problem(address: str) -> str:
    """Why this collection address cannot be used, or an empty text."""
    try:
        parts = urllib.parse.urlsplit(address)
        host, _port = parts.hostname, parts.port
    except ValueError:
        return "This is not a valid address."
    if parts.scheme.lower() not in ("http", "https") or not host:
        return "Start the address with http:// or https://."
    if parts.username or parts.password or parts.query or parts.fragment:
        return "Give only the collection address, without a user name, password or anything after “?”."
    if not parts.path.strip("/"):
        return "Add the collection name after the server, for example /DefaultCollection."
    return ""


def is_unencrypted(address: str) -> bool:
    return address.strip().lower().startswith("http://")


class TfsClient:
    def __init__(self, collection: str, project: str, token: str, version: str = VERSIONS[-1]) -> None:
        self.collection = collection.rstrip("/")
        self.project = project
        self.version = version
        self._auth = "Basic " + base64.b64encode(f":{token}".encode()).decode()
        self._opener = urllib.request.build_opener(_NoRedirect)

    def call(self, method: str, path: str, *, query: dict | None = None, body=None, patch: bool = False,
             version: str | None = "", in_project: bool = True):
        """One request; returns the decoded JSON or raises TfsError. version=None sends no api-version."""
        data, headers = None, {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json-patch+json" if patch else "application/json"
        return _decoded(*self._send(method, path, query, data, headers, version, in_project))

    def download(self, path: str, limit: int) -> bytes:
        """A file, at most `limit` bytes."""
        raw, status = self._send("GET", path, None, None, {"Accept": "application/octet-stream"},
                                 in_project=False, limit=limit)
        if len(raw) > limit:
            raise TfsError(status, f"A file is larger than {limit // (1024 * 1024)} MB.")
        return raw

    def upload(self, path: str, query: dict, data: bytes):
        return _decoded(*self._send("POST", path, query, data, {"Content-Type": "application/octet-stream"}))

    def _send(self, method: str, path: str, query: dict | None, data: bytes | None, headers: dict,
              version: str | None = "", in_project: bool = True, limit: int | None = None) -> tuple[bytes, int]:
        base = self.collection + ("/" + urllib.parse.quote(self.project, safe="") if in_project else "")
        params = dict(query or {})
        if version is not None:
            params["api-version"] = version or self.version
        url = f"{base}/_apis{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
        request = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": self._auth, "Accept": "application/json", **headers})
        try:
            with self._opener.open(request, timeout=TIMEOUT) as response:
                return response.read() if limit is None else response.read(limit + 1), response.status
        except urllib.error.HTTPError as error:
            with error:
                raise _refusal(error) from None
        except (OSError, http.client.HTTPException) as error:  # URLError, timeouts and certificate errors
            raise TfsError(0, f"The server did not answer: {getattr(error, 'reason', error)}") from None


def _decoded(raw: bytes, status: int):
    try:
        return json.loads(raw)
    except ValueError:
        raise TfsError(status, "The server answered with a page instead of data. "
                               "Check the address and the token.") from None


def _refusal(error: urllib.error.HTTPError) -> TfsError:
    try:
        answer = json.loads(error.read())
    except (ValueError, OSError):
        answer = None
    try:
        rules = answer["customProperties"]["RuleValidationErrors"]  # not documented, so never relied on
        fields = tuple(str(rule["fieldReferenceName"]) for rule in rules)
    except (KeyError, TypeError):
        fields = ()
    return TfsError(error.code, _message(error, answer), fields)


def _message(error: urllib.error.HTTPError, answer) -> str:
    if error.code == 401:
        return ("Sign-in refused. The token is wrong, expired or revoked, does not have the “Work Items: Read & write” "
                "scope, or tokens are turned off on the server.")
    if 300 <= error.code < 400:
        return "The server sends this address somewhere else. Check the collection address."
    try:
        message = str(answer["message"])
    except (KeyError, TypeError):
        message = f"The server answered {error.code} ({error.reason})."
    if error.code == 403:
        return f"Not allowed for this account or token: {message}"
    if error.code == 404:
        return f"Not found: {message}"
    return message
