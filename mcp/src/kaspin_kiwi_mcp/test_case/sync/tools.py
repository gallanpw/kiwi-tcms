"""Compare and sync Zebrunner cases and suite plans."""
import asyncio
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import partial

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations

from ...core import config, jobs
from ...core.kiwi import CaseTags, KiwiError
from ...core.runtime import _login, _redact_secrets, _thread
from ...core.zebrunner import ZebrunnerError, _explain, read_with_retry
from ...test_run.backup.importer import FALLBACK_PLAN
from ..backup import zebrunner
from ..backup.files import FileReferences
from ..common.importer import pending_sync_case
from . import journal
from .changes import CaseChange, ComparisonError, TextComparison, _history, compare_case, fingerprint
from .report import format_report
from .suites import markers, match_suites, suite_changes, suite_id
from .writer import Writer

_PLAN_BATCH = 50


class ReadOnlyKiwi:
    """Expose only explicit preview reads. Authentication happens before wrapping."""

    allowed = frozenset({
        "Product.filter", "TestPlan.filter", "Tag.filter", "TestCase.filter",
        "TestCase.sortkeys", "TestCase.history", "TestCase.list_attachments",
        "TestCase.comments", "Priority.filter", "TestCaseStatus.filter", "Category.filter",
    })

    def __init__(self, client):
        self._client = client

    def _check(self, method):
        if method not in self.allowed:
            raise KiwiError(f"Kiwi RPC method {method!r} is not allowed in the case sync preview")

    def call(self, method, *args):
        self._check(method)
        return self._client.call(method, *args)

    def call_many(self, method, params):
        self._check(method)
        return self._client.call_many(method, params)

    def first(self, method, query):
        rows = self.call(method, query)
        return rows[0] if rows else None


class WriteKiwi(ReadOnlyKiwi):
    writes = frozenset({
        "Category.create", "Classification.create", "Product.create", "Version.create",
        "TestPlan.create", "TestPlan.update", "TestPlan.add_tag", "TestPlan.add_case", "TestPlan.remove_case",
        "TestCase.create", "TestCase.update", "TestCase.add_tag", "TestCase.add_attachment", "TestCase.add_comment",
    })
    allowed = ReadOnlyKiwi.allowed | writes | frozenset({
        "Classification.filter", "Version.filter", "PlanType.filter",
    })

    def _check(self, method):
        if method not in self.allowed:
            raise KiwiError(f"Kiwi RPC method {method!r} is not allowed in the case sync writer")


@dataclass(frozen=True)
class Source:
    tree: list
    selected: set
    scope: set
    items: list


async def _suites(session, url):
    rows = [row async for row in session.pages("list_test_suites", projectKey=url.project, require_complete=True)]
    if any(type(row.get("id")) is not int or not isinstance(row.get("title"), str)
           or (row.get("parentSuiteId") is not None and type(row["parentSuiteId"]) is not int)
           or (row.get("description") is not None and not isinstance(row["description"], str)) for row in rows):
        raise ZebrunnerError("Zebrunner suite list contains an invalid suite")
    if len({row["id"] for row in rows}) != len(rows):
        raise ZebrunnerError("Zebrunner suite list has duplicate IDs")
    tree = zebrunner.build_tree(rows, None)
    if len(tree) != len(rows):
        raise ZebrunnerError("Zebrunner suite list has missing or cyclic parents")
    return rows, tree


async def _case_items(session, url, expressions):
    items = []
    for expression in expressions:
        items.extend(await zebrunner.list_case_items(session, url.project, expression, require_complete=True))
    return items


async def _source(connect, url, report):
    report["phase"] = "Listing Zebrunner suites"
    rows, tree = await read_with_retry(connect, _suites, url)
    suite_ids = {suite["id"] for suite in tree}
    if url.case_id is not None:
        selected, scope = set(), set()
        expressions = [f"id = {url.case_id}"]
    elif url.suite_id is not None:
        scoped = zebrunner.build_tree(rows, url.suite_id, with_ancestors=False) if url.suite_id in suite_ids else []
        scope = {suite["id"] for suite in scoped}
        selected = ({suite["id"] for suite in zebrunner.build_tree(rows, url.suite_id)}
                    if scope else set())
        expressions = list(zebrunner.suite_case_filters([suite["id"] for suite in scoped]))
    else:
        selected = scope = suite_ids
        expressions = [None]
    report["phase"] = "Listing Zebrunner cases"
    items = await read_with_retry(connect, _case_items, url, expressions) if expressions else []
    return Source(tree, selected, scope, items)


def _index(source, url, report):
    items = defaultdict(list)
    complete = True
    for item in source.items:
        key = item.get("key")
        sid = suite_id(item)
        if not isinstance(key, str) or not key.strip():
            report["failures"].append("Zebrunner returned a case without a key")
            complete = False
        elif (url.case_id is not None and item.get("id") != url.case_id
              or url.case_id is None and url.suite_id is not None
              and sid not in source.scope and (sid is not None or item.get("deleted") is not True)):
            report["failures"].append(f"{key}: Zebrunner returned a case outside the requested scope")
            complete = False
        else:
            items[key].append(item)
    if url.case_id is not None and not source.items:
        report["failures"].append(f"case {url.case_id}: missing from Zebrunner")
    return items, complete


class Inventory:
    def __init__(self, kiwi, url, items, report):
        products = kiwi.call("Product.filter", {"name": url.project.strip()})
        if len(products) > 1:
            raise KiwiError("Multiple Kiwi products match the Zebrunner project")
        product_id = products[0]["id"] if products else None
        self.product_id = product_id
        self.plans, self.cases, self.occupied = {}, {}, set()
        self.memberships, self.names = defaultdict(set), defaultdict(set)
        self.by_key, self.keys = {}, {}
        if product_id is None:
            return

        product = {"product": product_id}
        self.plans = {plan["id"]: plan for plan in kiwi.call("TestPlan.filter", product)}
        tags = CaseTags(kiwi, product_id, url.project)
        self.by_key, self.keys = tags.cases, tags.keys
        query = {"category__product": product_id}
        if url.case_id is not None:
            query["tag__name__in"] = list(items)
        self.cases = {case["id"]: case for case in kiwi.call("TestCase.filter", query)}
        if url.case_id is not None and (pending := [pending_sync_case(key) for key in items]):
            pending_rows = kiwi.call("TestCase.filter", {"category__product": product_id, "extra_link__in": pending})
            self.cases.update((row["id"], row) for row in pending_rows if row.get("extra_link") in pending)
        for name, ids in self.by_key.items():
            for case_id in ids:
                self.names[case_id].add(name)
        pending_keys = {pending_sync_case(key): key for key in items}
        for cid, row in self.cases.items():
            key = pending_keys.get(row.get("extra_link"))
            if key is not None:
                self.by_key[key].add(cid)
                self.keys.setdefault(cid, set()).add(key)

        if url.case_id is not None:
            # Case preview has only one possible target in normal use.
            for case_id in self.cases:
                self.memberships[case_id] = {
                    plan["id"] for plan in kiwi.call("TestPlan.filter", {**product, "cases": case_id})
                    if plan["name"] != FALLBACK_PLAN
                }
        else:
            populated = kiwi.call("TestPlan.filter", {**product, "cases__isnull": False})
            self.occupied = {plan["id"] for plan in populated}
            members = sorted(pid for pid in self.occupied if self.plans[pid]["name"] != FALLBACK_PLAN)
            for start in range(0, len(members), _PLAN_BATCH):
                batch = members[start:start + _PLAN_BATCH]
                report["phase"] = f"Reading Kiwi plan membership ({start}/{len(members)})"
                # Each sortkeys result is keyed by case ID. Batch requests to
                # preserve several plan links to the same case in one round trip.
                results = kiwi.call_many("TestCase.sortkeys", [({"plan": pid},) for pid in batch])
                for pid, sortkeys in zip(batch, results):
                    for case_id in sortkeys:
                        cid = int(case_id)
                        if cid in self.cases:
                            self.memberships[cid].add(pid)


def _descendant_plans(roots, plans):
    children = defaultdict(list)
    for pid, plan in plans.items():
        children[plan["parent"]].append(pid)
    found = set(roots)
    queue = list(roots)
    for pid in queue:
        for child in children[pid]:
            if child not in found:
                found.add(child)
                queue.append(child)
    return found


def _scope(url, source, inventory, matches):
    if url.case_id is not None:
        return set(), set()
    if url.suite_id is None:
        return set(inventory.plans), {key for keys in inventory.keys.values() for key in keys}
    plans = inventory.plans
    roots = {matches[sid].plan_id for sid in source.scope if matches[sid].plan_id is not None}
    if not source.scope:
        candidates = {pid for pid, plan in plans.items()
                      if plan["name"] != FALLBACK_PLAN and url.suite_id in markers(plan)}
        roots = candidates if len(candidates) == 1 and markers(plans[next(iter(candidates))]) == {url.suite_id} else set()
    descendants = _descendant_plans(roots, plans)
    known_suites = {suite["id"] for suite in source.tree}
    # Descendants of a matched plan may include Kiwi-only plans or suites moved in Zebrunner.
    in_scope = roots | {pid for pid in descendants if markers(plans[pid]) - known_suites}
    keys = {key for cid, pids in inventory.memberships.items() if pids & in_scope
            for key in inventory.keys.get(cid, ())}
    gone_plans = descendants if roots else {
        pid for pid, plan in plans.items() if not source.scope and plan["name"] != FALLBACK_PLAN
        and url.suite_id in markers(plan)
    }
    return gone_plans, keys


async def _items_by_key(session, url, batch):
    expression = "key IN (" + ",".join(json.dumps(key) for key in sorted(batch)) + ")"
    rows = await zebrunner.list_case_items(session, url.project, expression, require_complete=True)
    if any(not isinstance(row.get("key"), str) or row["key"] not in batch for row in rows):
        raise ZebrunnerError("Zebrunner returned an unexpected key")
    return rows


def _lookup_missing(connect, url, scope, missing, items, report):
    complete = True
    for start in range(0, len(missing), zebrunner.SUITE_IDS_PER_REQUEST):
        batch = set(missing[start:start + zebrunner.SUITE_IDS_PER_REQUEST])
        report["phase"] = f"Looking up cases by key ({start + len(batch)}/{len(missing)})"
        try:
            rows = asyncio.run(read_with_retry(connect, _items_by_key, url, batch))
            for row in rows:
                if row.get("deleted") is not True and suite_id(row) in scope:
                    complete = False
                    report["failures"].append(f"{row['key']}: active case missing from the suite listing")
                items[row["key"]].append(row)
        except Exception as exc:
            report["failures"].extend(f"{key}: Zebrunner key lookup failed after retry ({_explain(exc)})"
                                      for key in sorted(batch))
            complete = False
    return complete


def _relation_lookup(kiwi):
    methods = {"priority": ("Priority.filter", "value"), "case_status": ("TestCaseStatus.filter", "name")}
    cache = {}

    def lookup(name, pk):
        if name == "category":
            key = (name, pk)
            if key not in cache:
                row = kiwi.first("Category.filter", {"id": pk})
                cache[key] = row["name"] if row else None
            return cache[key]
        if name not in cache:
            method, attr = methods[name]
            cache[name] = {row["id"]: row[attr] for row in kiwi.call(method, {})}
        if pk not in cache[name]:
            raise ComparisonError(f"historical {name} ID {pk} is unavailable")
        return cache[name][pk]

    return lookup


def _case_change(kiwi, key, rows, inventory, tree, matches, homes, references, lookup, complete, overwrite,
                 blocked_plans):
    ids = inventory.by_key.get(key, ())
    if len(rows) > 1:
        return CaseChange(key, "ambiguous", problem="repeated Zebrunner case key")
    if len(ids) > 1:
        return CaseChange(key, "ambiguous", problem="key tag matches several Kiwi cases")
    case_id = next(iter(ids), None)
    if len(inventory.keys.get(case_id, ())) > 1:
        return CaseChange(key, "ambiguous", case_id, problem="several project keys tag the same Kiwi case")
    row = inventory.cases[case_id] if case_id is not None else None
    disabled = row and row["case_status__name"] == "DISABLED"
    if not rows:
        return CaseChange(key, "gone", case_id) if complete else None
    item, = rows
    sid = suite_id(item)
    match = matches.get(sid)
    if match and match.problem:
        return CaseChange(key, "ambiguous", case_id, sid, problem=f"suite {sid} is ambiguous")
    memberships = inventory.memberships.get(case_id, set())
    if memberships & blocked_plans and (match is None or match.plan_id not in memberships):
        return CaseChange(key, "ambiguous", case_id, sid, problem="linked Kiwi suite plan is ambiguous")
    if type(item.get("deleted", False)) is not bool:
        return CaseChange(key, "failure", case_id, problem="invalid Zebrunner deleted flag")
    if item.get("deleted") is True:
        if complete and row and not disabled:
            return CaseChange(key, "trashed", case_id, values={"case_status": "DISABLED"})
        return None
    restore_status = None
    if disabled:
        revisions = _history(kiwi, case_id)
        text = TextComparison(references, {})
        state = journal.read(kiwi, case_id, revisions, lambda r, name: fingerprint(r, name, text))
        restore_status = state.disabled_from
        if restore_status is None:
            return CaseChange(key, "disabled", case_id)
    if sid not in matches:
        return CaseChange(key, "failure", case_id, sid, problem="Zebrunner case has no listed suite")
    return compare_case(kiwi, key, item, tree[sid], row, inventory.names[case_id],
                        inventory.memberships[case_id], homes, match, references, lookup,
                        overwrite=overwrite, restore_status=restore_status)


def _preview(kiwi, connect, base, url, source, report, *, overwrite=False):
    items, complete = _index(source, url, report)
    report["phase"] = "Reading Kiwi product, plans, cases and tags"
    inventory = Inventory(kiwi, url, items, report)
    plans = inventory.plans
    report["phase"] = "Matching suite plans"
    matches = match_suites(source.tree, plans, items, inventory.by_key, inventory.memberships,
                          use_case_evidence=url.case_id is None)
    gone_plans, keys = _scope(url, source, inventory, matches)
    if url.suite_id is not None and url.case_id is None:
        for key, rows in items.items():
            if key not in keys and key in inventory.by_key and any(suite_id(item) is None for item in rows):
                complete = False
                report["failures"].append(f"{key}: Zebrunner returned no suite and Kiwi cannot confirm scope")
        if missing := sorted(keys - items.keys()):
            lookup_complete = _lookup_missing(connect, url, source.scope, missing, items, report)
            complete = complete and lookup_complete
            known = {sid: matches[sid] for sid in source.selected}
            matches = match_suites(source.tree, plans, items, inventory.by_key, inventory.memberships, known=known)
    if any(type(item.get("deleted", False)) is not bool for rows in items.values() for item in rows):
        complete = False
    if url.case_id is not None:
        keys = set()
    elif url.suite_id is not None and not source.scope and not gone_plans:
        report["failures"].append(f"suite {url.suite_id}: missing from Zebrunner and no marked plan in Kiwi")

    report["phase"] = "Comparing suites"
    homes = {match.plan_id: plans[match.plan_id] for match in matches.values()
             if match.plan_id is not None and not match.shared_suites}
    marked = {pid: markers(plan) for pid, plan in plans.items() if plan["name"] != FALLBACK_PLAN}
    counts = Counter(sid for ids in marked.values() for sid in ids)
    for pid, ids in marked.items():
        if len(ids) == 1 and counts[next(iter(ids))] == 1:
            sid = next(iter(ids))
            if sid not in matches or not (matches[sid].problem or matches[sid].shared_suites):
                homes[pid] = plans[pid]
    blocked_plans = {pid for pid, ids in marked.items()
                     if any(sid in matches and matches[sid].problem for sid in ids)}

    tree = {suite["id"]: suite for suite in source.tree}
    references, lookup = FileReferences(base), _relation_lookup(kiwi)
    candidates = items.keys() | (keys if items and complete else set())
    report["total"] = len(candidates)
    report["phase"] = "Comparing cases"
    for key in sorted(candidates):
        try:
            change = _case_change(kiwi, key, items.get(key, ()), inventory, tree, matches,
                                  homes, references, lookup, complete, overwrite, blocked_plans)
        except ComparisonError as exc:
            change = CaseChange(key, "failure", problem=str(exc))
        except Exception as exc:
            change = CaseChange(key, "failure", problem=f"comparison failed ({type(exc).__name__})")
        if change is not None:
            report["cases"].append(change)
        report["processed"] += 1
    # Single case and moved cases found by key lookup can require a new suite
    # outside the selected tree. Include just the missing destination chain.
    selected = set(source.selected)
    for change in report["cases"]:
        if change.kind == "new" or change.moved or change.pending:
            sid = change.suite_id
            while sid is not None and matches[sid].plan_id is None and not matches[sid].problem:
                selected.add(sid)
                sid = tree[sid]["parent"]
    report["suites"].extend(suite_changes(source.tree, selected, matches, plans,
                                         gone=gone_plans if complete else (), occupied=inventory.occupied))
    report["product_new"] = inventory.product_id is None and any(s.kind == "new" for s in report["suites"])
    report["phase"] = "Complete"
    return inventory, matches, items


async def sync_test_cases_from_zebrunner(
    ctx: Context, url: str, dry_run: bool = True, overwrite_conflicts: bool = False,
) -> str:
    """Preview or write Zebrunner test case and suite changes in Kiwi.

    Use a project URL (.../projects/KEY/test-cases), a suite URL (?suiteId=N,
    including descendants), or a single case URL (?caseId=N). Preview first with
    dry_run=true (default). Use dry_run=false to write to Kiwi after the user agrees.
    overwrite_conflicts=true requires a single-case URL and an explicit user request
    to replace Kiwi edits with Zebrunner values. Zebrunner is read-only.
    Project and suite jobs run in the background. Poll get_import_status and show the report verbatim.
    """
    creds = config.creds_from_context(ctx)
    owner, password = creds.kiwi
    username, token = creds.zebrunner

    def redact(message):
        return _redact_secrets(message, password, token)

    try:
        parsed = zebrunner.parse_url(url)
        if overwrite_conflicts and parsed.case_id is None:
            raise ValueError("overwrite_conflicts requires a single-case URL with caseId")
        base = config.check_zebrunner_host(parsed.base)
        connect = partial(zebrunner.open_session, base, username, token)
        client = await _login(creds)
    except Exception as exc:
        error = type(exc) if isinstance(exc, (ZebrunnerError, KiwiError, config.ConfigError, ValueError)) else ZebrunnerError
        raise error(redact(_explain(exc, auth_hint=not isinstance(exc, (KiwiError, config.ConfigError))))) from None

    report = {"project": parsed.project, "phase": "Listing Zebrunner suites", "processed": 0,
              "total": "?", "cases": [], "suites": [], "failures": [], "dry_run": dry_run,
              "written": [], "skipped": [], "write_failures": []}

    def render(state):
        return redact(format_report(state))

    def work():
        try:
            try:
                source = asyncio.run(_source(connect, parsed, report))
            except Exception as exc:
                phase = report["phase"]
                report["phase"] = f"{phase} failed"
                raise ZebrunnerError(redact(_explain(exc))) from None
            result = _preview(ReadOnlyKiwi(client), connect, base, parsed, source, report, overwrite=overwrite_conflicts)
            if not dry_run:
                inventory, matches, items = result

                def download(uuid):
                    return asyncio.run(zebrunner.fetch_image(base, username, token, uuid))

                Writer(WriteKiwi(client), parsed, source.tree, inventory, matches, report,
                       connect, base, download, redact).apply(items)
        except ZebrunnerError:
            raise
        except Exception as exc:
            report["phase"] = "Failed"
            raise KiwiError(redact(f"Could not run case sync: {_explain(exc, auth_hint=False)}")) from None
        finally:
            client.http.close()

    if parsed.case_id is not None:
        await _thread(work)
        return render(report)
    job_id = jobs.start(owner, report, work, formatter=render)
    return (
        f"Running {'preview' if dry_run else 'case sync'} in the background as job {job_id}. "
        f"Call get_import_status('{job_id}') about every 15 seconds until it reports done."
    )


def register(mcp):
    mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))(sync_test_cases_from_zebrunner)
