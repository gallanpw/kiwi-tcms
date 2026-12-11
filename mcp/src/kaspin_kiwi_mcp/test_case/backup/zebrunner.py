"""Read test cases from Zebrunner through its documented MCP endpoint
(https://zebrunner.com/documentation/guide/mcp/): {workspace}/api/mcp, Streamable HTTP,
headers X-Zebrunner-Username and X-Zebrunner-Api-Token. Result: a pivot dict (see formats.py).

Suite URLs (?suiteId=) give that suite, its child suites and its ancestors (so the plan tree
keeps its place); case URLs (?caseId=) give one case plus the ancestors of its suite.
"""
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from .files import FileReferences, UUID

# Re-export the connection names for callers of the original module.
from ...core.zebrunner import (
    PAGE_SIZE as PAGE_SIZE,
    ClientSession as ClientSession,
    ZebrunnerError as ZebrunnerError,
    _Session as _Session,
    _explain as _explain,
    open_session,
    streamablehttp_client as streamablehttp_client,
)

SUITE_IDS_PER_REQUEST = 50


@dataclass(frozen=True)
class ZebrunnerUrl:
    base: str
    project: str
    suite_id: int = None
    case_id: int = None


def parse_url(url):
    """https://host/projects/KEY/test-cases?suiteId=1 (or ?caseId=2) -> ZebrunnerUrl."""
    parsed = urlparse(url.strip())
    match = re.search(r"/projects/([^/]+)", parsed.path)
    if not (parsed.scheme and parsed.netloc and match):
        raise ZebrunnerError(f"Not a Zebrunner project URL: {url}")
    query = parse_qs(parsed.query)

    def number(name):
        return int(query[name][0]) if query.get(name, [""])[0].isdigit() else None

    return ZebrunnerUrl(f"{parsed.scheme}://{parsed.netloc}", match.group(1), number("suiteId"), number("caseId"))


def build_tree(suites, root_id, with_children=True, with_ancestors=True):
    """Flat suites (parentSuiteId) -> [{id, parent, title}], parents before children.

    root_id=None means every suite. Otherwise: ancestors of root (unless with_ancestors is
    False), root, and (optionally) all its descendants.

    Ancestors are only containers so the plan tree keeps its place; their own test cases are
    NOT part of what the user pointed at. Use with_ancestors=False to get the suites whose
    cases should be imported.
    """
    by_id = {s["id"]: s for s in suites}
    by_parent = {}
    for suite in suites:
        by_parent.setdefault(suite.get("parentSuiteId"), []).append(suite)

    def node(suite, parent):
        node = {"id": suite["id"], "parent": parent, "title": suite["title"]}
        if suite.get("description"):
            node["description"] = suite["description"]
        return node

    result = []
    if root_id is None:
        queue = [(s, None) for s in by_parent.get(None, [])]
    else:
        if root_id not in by_id:
            raise ZebrunnerError(f"Suite {root_id} not found in project")
        chain, current = [], by_id[root_id]
        while current:
            chain.append(current)
            current = by_id.get(current.get("parentSuiteId"))
        chain.reverse()
        if not with_ancestors:
            chain = chain[-1:]
        result = [node(s, chain[i - 1]["id"] if i else None) for i, s in enumerate(chain)]
        queue = [(c, root_id) for c in by_parent.get(root_id, [])] if with_children else []
    while queue:
        suite, parent = queue.pop(0)
        result.append(node(suite, parent))
        queue.extend((c, suite["id"]) for c in by_parent.get(suite["id"], []))
    return result


def to_pivot_case(item):
    steps = item.get("steps") or []
    case = {
        "key": item["key"],
        "suite": item["testSuite"]["id"],
        "priority": (item.get("priority") or {}).get("name") or "Not set",
        "title": item["title"],
        "desc": item.get("description") or "",
        "pre": item.get("preConditions") or "",
        "post": item.get("postConditions") or "",
        "draft": bool(item.get("draft")),
        "steps": [[s.get("action") or "", s.get("expectedResult") or ""] for s in steps],
    }
    for field in ("customField", "requirements", "deprecated", "automationState"):
        if item.get(field):
            case[field] = item[field]
    refs = [{"uuid": file.get("fileUuid")} for file in item.get("attachments") or []]
    refs.extend(
        {"uuid": file.get("fileUuid"), "step": number}
        for number, step in enumerate(steps, 1)
        for file in step.get("attachments") or []
    )
    if refs:
        case["file_references"] = refs
    return case


async def list_case_items(session, project, expression=None, *, require_complete=False):
    args = {"filter": expression} if expression is not None else {}
    if require_complete:
        args["require_complete"] = True
    return [
        item async for item in session.pages(
            "list_test_cases", projectKey=project, includeFields="steps,requirements", **args,
        )
    ]


def suite_case_filters(ids):
    for start in range(0, len(ids), SUITE_IDS_PER_REQUEST):
        chunk = ",".join(str(x) for x in ids[start : start + SUITE_IDS_PER_REQUEST])
        yield f"testSuite.id IN ({chunk})"


async def count_suites(base_url, username, token, project):
    try:
        async with open_session(base_url, username, token) as z:
            return len([x async for x in z.pages("list_test_suites", projectKey=project)])
    except ZebrunnerError:
        raise
    except Exception as exc:
        raise ZebrunnerError(_explain(exc)) from exc


async def fetch_pivot(base_url, username, token, url: ZebrunnerUrl, *, file_metadata=False, max_cases=None):
    try:
        return await _fetch_pivot(base_url, username, token, url, file_metadata, max_cases)
    except (ZebrunnerError, ValueError):
        raise
    except Exception as exc:
        raise ZebrunnerError(_explain(exc)) from exc


async def _fetch_pivot(base_url, username, token, url, file_metadata, max_cases):
    project = url.project
    async with open_session(base_url, username, token) as z:
        suites = [s async for s in z.pages("list_test_suites", projectKey=project)]
        if url.case_id is not None:
            items = await list_case_items(z, project, f"id = {url.case_id}")
            if not items:
                raise ZebrunnerError(f"Test case {url.case_id} not found in {project}")
            tree = build_tree(suites, items[0]["testSuite"]["id"], with_children=False)
        else:
            tree = build_tree(suites, url.suite_id)
            items = []
            # cases only from the chosen suite and its children; ancestors stay empty plans
            ids = [s["id"] for s in build_tree(suites, url.suite_id, with_ancestors=False)]
            for expression in suite_case_filters(ids):
                items.extend(await list_case_items(z, project, expression))
        cases = [to_pivot_case(i) for i in items if not i.get("deleted")]
        if max_cases is not None and len(cases) > max_cases:
            raise ValueError(f"{len(cases)} cases is over the limit of {max_cases} per import; split the source.")
        pivot = {"product": project, "suites": tree, "cases": cases}
        if file_metadata:
            references = FileReferences(base_url)
            uuids = list(dict.fromkeys(
                uuid for case in cases for uuid in references.for_case(case) if UUID.fullmatch(uuid)
            ))
            pivot["file_metadata"] = await file_metadata_for(z, uuids)
        return pivot


async def file_metadata_for(session, uuids):
    metadata = {}
    for start in range(0, len(uuids), PAGE_SIZE):
        batch = uuids[start : start + PAGE_SIZE]
        try:
            data = await session.call("list_files_metadata", fileUuids=batch)
        except ZebrunnerError as exc:
            metadata.update((uuid, {"error": str(exc)}) for uuid in batch)
            continue
        metadata.update((item["uuid"].lower(), item) for item in data.get("items", ()))
    return metadata


async def fetch_image(base_url, username, token, uuid):
    try:
        async with open_session(base_url, username, token) as session:
            return await session.image(uuid)
    except ZebrunnerError:
        raise
    except Exception as exc:
        raise ZebrunnerError(_explain(exc)) from exc
