"""Minimal Kiwi TCMS JSON-RPC client (endpoint /json-rpc/, session cookie after Auth.login)."""
import html
import re
from collections import defaultdict

import httpx


class KiwiError(RuntimeError):
    pass


def _unescape_result(value):
    if isinstance(value, str):
        return html.unescape(value)
    if isinstance(value, dict):
        return {key: _unescape_result(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_unescape_result(item) for item in value]
    return value


class KiwiClient:
    def __init__(self, url, username, password, transport=None):
        self.url, self.username, self.password = url.rstrip("/"), username, password
        self.http = httpx.Client(base_url=self.url, timeout=60, follow_redirects=False, transport=transport)
        self._id = 0
        self._session = None

    def _request(self, method, params):
        self._id += 1
        return {"jsonrpc": "2.0", "id": self._id, "method": method, "params": list(params)}

    def _post(self, payload):
        headers = {"Content-Type": "application/json"}
        if self._session:
            headers["Cookie"] = f"sessionid={self._session}"
        resp = self.http.post(
            "/json-rpc/",
            headers=headers,
            json=payload,
        )
        if resp.status_code >= 300:
            raise KiwiError(f"Kiwi HTTP {resp.status_code} on {resp.url} (check KIWI_URL / ALLOWED_HOSTS)")
        return resp.json()

    @staticmethod
    def _result(method, body):
        if body.get("error"):
            raise KiwiError(f"{method}: {body['error'].get('message')}")
        # Kiwi escapes string values in successful replies before JSON serialization.
        # TestCase.remove's unescaped tuple becomes an array of counts with no string values.
        return _unescape_result(body.get("result"))

    def call(self, method, *params):
        return self._result(method, self._post(self._request(method, params)))

    def call_many(self, method, params):
        """Send several calls to the same method in one JSON-RPC batch."""
        requests = [self._request(method, args) for args in params]
        if not requests:
            return []
        replies = self._post(requests)
        if not isinstance(replies, list) or any(not isinstance(body, dict) for body in replies):
            raise KiwiError(f"{method}: invalid Kiwi batch response")
        by_id = {body.get("id"): body for body in replies}
        if len(replies) != len(requests) or by_id.keys() != {request["id"] for request in requests}:
            raise KiwiError(f"{method}: incomplete Kiwi batch response")
        return [self._result(method, by_id[request["id"]]) for request in requests]

    def login(self):
        self._session = None
        self._session = self.call("Auth.login", self.username, self.password)
        return self

    def first(self, method, query):
        found = self.call(method, query)
        return found[0] if found else None


class CaseTags:
    def __init__(self, kiwi, product_id, project):
        self.cases = defaultdict(set)
        self.keys = defaultdict(set)
        key_tag = re.compile(re.escape(project) + r"-[0-9]+")
        for tag in kiwi.call("Tag.filter", {"case__category__product": product_id}):
            name, case_id = tag["name"], tag["case"]
            if case_id is None:
                continue
            self.cases[name].add(case_id)
            if key_tag.fullmatch(name):
                self.keys[case_id].add(name)
