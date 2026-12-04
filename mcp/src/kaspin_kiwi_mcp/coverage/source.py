"""Compact Zebrunner snapshots and a credential-scoped cache."""
import asyncio
import hashlib
import json
import re
import time
from collections import OrderedDict, defaultdict, deque
from concurrent.futures import Future
from dataclasses import dataclass, replace
from threading import BoundedSemaphore, Lock

import httpx
from mcp.shared.exceptions import McpError

from ..core import zebrunner

CACHE_TTL = 2 * 60 * 60
CACHE_SIZE = 80
MAX_CRAWLS = 4
_cache = OrderedDict()
_pending = {}
_lock = Lock()
_crawl_slots = BoundedSemaphore(MAX_CRAWLS)

_AUTH_ERROR = re.compile(r"\b(?:401|403|unauthorized|forbidden|permission denied|access denied|"
                         r"authentication failed)\b", re.IGNORECASE)
_TRANSIENT_ERROR = re.compile(r"\b(?:429|5[0-9]{2}|too many requests|timeout|timed out|"
                              r"connection (?:error|refused|reset|closed|failed|aborted)|"
                              r"failed to connect|server disconnected)\b", re.IGNORECASE)


def is_transient(exc):
    # AnyIO can wrap the HTTP failure in nested exception groups.
    if failures := getattr(exc, "exceptions", None):
        return all(is_transient(failure) for failure in failures)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status == 429 or 500 <= status < 600
    if isinstance(exc, (zebrunner.ZebrunnerError, McpError)):
        message = str(exc)
        if _AUTH_ERROR.search(message):
            return False
        if isinstance(exc, McpError) and 400 <= exc.error.code < 600:
            status = exc.error.code
            return status in (408, 429) or 500 <= status < 600
        return bool(_TRANSIENT_ERROR.search(message))
    return isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError, httpx.TimeoutException,
                            httpx.NetworkError, httpx.RemoteProtocolError))


@dataclass(frozen=True, slots=True)
class Suite:
    id: int
    parent: int | None
    title: str
    position: int


@dataclass(frozen=True, slots=True)
class Snapshot:
    suites: tuple[Suite, ...]
    cases: tuple[tuple[str, int], ...] | None
    outside_tree: int
    fetched_at: float
    run_ids: frozenset[int] | None = None


def list_projects(base, username, token):
    with _crawl_slots:
        return asyncio.run(_list_projects(base, username, token))


async def _list_projects(base, username, token):
    async with zebrunner.open_session(base, username, token) as session:
        response = await session.call("list_projects")
        if isinstance(response, dict):
            response = response["items"] if "items" in response else response["data"]
        return sorted({item["key"] for item in response})


def _ordered_tree(suites):
    children = defaultdict(list)
    for suite in sorted(suites, key=lambda s: (s.position, s.id)):
        children[suite.parent].append(suite)

    # Like the importer, only suites reachable from roots are in the tree.
    queue = deque(children[None])
    while queue:
        suite = queue.popleft()
        yield suite
        queue.extend(children[suite.id])


async def _fetch(base, username, token, project, include_cases, include_runs, snapshot):
    new_snapshot = snapshot is None
    async with zebrunner.open_session(base, username, token) as session:
        if snapshot is None:
            suites = {
                item["id"]: Suite(item["id"], item.get("parentSuiteId"), item["title"],
                                  item.get("relativePosition") or 0)
                async for item in session.pages("list_test_suites", projectKey=project)
            }
            snapshot = Snapshot(tuple(_ordered_tree(suites.values())), None, 0, 0)
        if include_cases and snapshot.cases is None:
            suite_ids = {suite.id for suite in snapshot.suites}
            cases = []
            outside_tree = 0
            async for item in session.pages("list_test_cases", projectKey=project):
                if item.get("deleted"):
                    continue
                suite_id = (item.get("testSuite") or {}).get("id")
                if suite_id in suite_ids:
                    cases.append((item["key"], suite_id))
                else:
                    outside_tree += 1
            snapshot = replace(snapshot, cases=tuple(cases), outside_tree=outside_tree)
        if include_runs and snapshot.run_ids is None:
            run_ids = frozenset([
                item["id"] async for item in session.pages("list_test_runs", projectKey=project)
            ])
            snapshot = replace(snapshot, run_ids=run_ids)
    return replace(snapshot, fetched_at=time.monotonic()) if new_snapshot else snapshot


def get_snapshot(base, username, token, project, *, include_runs, refresh, include_cases=True):
    """Run in the job thread. Same-key readers share the active crawl, including refreshes."""
    key = hashlib.sha256(json.dumps([base, username, token, project]).encode()).digest()
    requested_at = time.monotonic()
    while True:
        with _lock:
            now = time.monotonic()
            for expired in [k for k, entry in _cache.items() if now - entry.fetched_at >= CACHE_TTL]:
                del _cache[expired]
            pending = _pending.get(key)
            if pending is None:
                snapshot = _cache.get(key)
                if refresh and snapshot is not None and snapshot.fetched_at < requested_at:
                    snapshot = None
                if (
                    snapshot is not None
                    and (not include_cases or snapshot.cases is not None)
                    and (not include_runs or snapshot.run_ids is not None)
                ):
                    _cache.move_to_end(key)
                    return snapshot
                pending = _pending[key] = Future()
                break
        # Other views may have fetched fewer fields. Recheck scope after the shared crawl.
        pending.result()

    try:
        # Only the pending future's owner takes a slot. Readers waiting on it hold none.
        with _crawl_slots:
            snapshot = asyncio.run(_fetch(base, username, token, project, include_cases, include_runs, snapshot))
    except BaseException as exc:
        with _lock:
            pending.set_exception(exc)
            del _pending[key]
        raise
    with _lock:
        _cache[key] = snapshot
        _cache.move_to_end(key)
        if len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)
        pending.set_result(snapshot)
        del _pending[key]
    return snapshot
