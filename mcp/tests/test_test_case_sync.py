import asyncio
import json
import re
from collections import Counter
from contextlib import asynccontextmanager
from threading import Event
from types import SimpleNamespace

import pytest

from kaspin_kiwi_mcp import server
from kaspin_kiwi_mcp.core import config, zebrunner
from kaspin_kiwi_mcp.core.kiwi import KiwiError
from kaspin_kiwi_mcp.test_case.backup.tools import get_import_status
from kaspin_kiwi_mcp.test_case.common.importer import SUITE_MARKER
from kaspin_kiwi_mcp.test_case.sync import tools

from test_backup_completeness import BASE, FIRST

URL = BASE + "/projects/DEMO/test-cases"
OLD = "2026-12-07T12:00:00Z"
IMPORTED = "2026-12-10T12:00:00Z"
NEW = "2026-12-10T13:00:00Z"


def source_case(n, sid=15, **fields):
    return {"id": n, "key": f"DEMO-{n}", "testSuite": {"id": sid}, "title": f"Case {n}",
            "lastModifiedAt": OLD, **fields}


def suite(sid, title, parent=None, **fields):
    return {"id": sid, "title": title, "parentSuiteId": parent, **fields}


class Source:
    def __init__(self, suites, items, project="DEMO"):
        self.suites, self.items = suites, items
        self.project = project
        self.sessions, self.reads, self.faults = 0, [], Counter()

    @asynccontextmanager
    async def connect(self, base, username, token):
        assert base == BASE
        assert username == "zeb-user" and token == "zeb-token"
        self.sessions += 1
        yield self

    async def pages(self, method, *, projectKey, require_complete, **args):
        assert projectKey == self.project and require_complete
        expression = args.get("filter", "")
        self.reads.append((self.sessions, method, expression))
        if method == "list_test_suites":
            rows = self.suites
        else:
            assert method == "list_test_cases" and args["includeFields"] == "steps,requirements"
            if expression.startswith("id = "):
                rows = [i for i in self.items if i["id"] == int(expression[5:])]
            elif expression.startswith("testSuite.id IN "):
                ids = {int(s) for s in re.findall(r"\d+", expression)}
                rows = [i for i in self.items if i["testSuite"]["id"] in ids]
            elif expression.startswith("key IN "):
                keys = json.loads("[" + expression.removeprefix("key IN (")[:-1] + "]")
                rows = [i for i in self.items if i["key"] in keys]
            else:
                assert expression == ""
                rows = self.items
        for row in rows:
            yield row
        fault = (method, expression) if self.faults[method, expression] else expression
        if self.faults[fault]:
            self.faults[fault] -= 1
            raise ConnectionError("lost MCP transport with zeb-token")


class Kiwi:
    def __init__(self):
        self.plans, self.cases, self.tags, self.members, self.history = {}, {}, [], {}, {}
        self.attachments, self.reads = {}, []
        self.batches = []
        self.http = SimpleNamespace(close=lambda: None)

    def plan(self, pid, name, marker=None, parent=None, text=None):
        self.plans[pid] = {"id": pid, "name": name, "parent": parent, "is_active": True,
                           "text": text if text is not None else f"{SUITE_MARKER}{marker}" if marker else ""}
        self.members[pid] = {}

    def case(self, n, *plans, cid=None, **fields):
        cid = n if cid is None else cid
        category = self.plans[plans[0]]["name"]
        row = {"id": cid, "summary": f"Case {n}", "text": "(no steps)", "category": plans[0],
               "category__name": category, "priority__value": "P3", "priority": 1,
               "case_status": 1, "case_status__name": "CONFIRMED", "requirement": "", "notes": ""}
        self.history[cid] = [{**row, "history_date": IMPORTED, "history_id": 1, "history_type": "+",
                              "category_id": row["category"], "priority_id": 1, "case_status_id": 1}]
        self.cases[cid] = {**row, **fields}
        if n is not None:
            self.tags.append({"name": f"DEMO-{n}", "case": cid})
        for pid in plans:
            self.members[pid][str(cid)] = 0

    def call(self, method, *args):
        self.reads.append((method, args))
        if method == "Product.filter":
            return [{"id": 1}]
        if method == "Tag.filter":
            return self.tags
        if method == "TestPlan.filter":
            query, = args
            if query.get("cases__isnull") is False:
                return [self.plans[pid] for pid, cases in self.members.items() if cases]
            if "cases" in query:
                return [self.plans[pid] for pid, cases in self.members.items() if str(query["cases"]) in cases]
            return list(self.plans.values())
        if method == "TestCase.filter":
            query, = args
            if "tag__name__in" in query:
                return [self.cases[tag["case"]] for tag in self.tags if tag["name"] in query["tag__name__in"]]
            return list(self.cases.values())
        if method == "TestCase.sortkeys":
            return self.members[args[0]["plan"]]
        if method == "TestCase.history":
            return self.history[args[0]]
        if method == "TestCase.comments":
            return []
        if method == "TestCase.list_attachments":
            return self.attachments.get(args[0], [])
        pytest.fail(f"Unexpected Kiwi method {method}")

    def call_many(self, method, params):
        self.batches.append((method, len(params)))
        return [self.call(method, *args) for args in params]


def install(monkeypatch, kiwi, zeb):
    for key, value in {"KIWI_USERNAME": "reader", "KIWI_PASSWORD": "kiwi-pass", "ZEBRUNNER_URL": BASE,
                       "ZEBRUNNER_USERNAME": "zeb-user", "ZEBRUNNER_API_TOKEN": "zeb-token"}.items():
        monkeypatch.setenv(key, value)

    async def login(_creds):
        return kiwi

    monkeypatch.setattr(tools, "_login", login)
    monkeypatch.setattr(tools.zebrunner, "open_session", zeb.connect)


async def finish_preview(kickoff):
    if not (match := re.search(r"job ([a-f0-9]+)", kickoff)):
        return kickoff
    while (result := await get_import_status(None, match[1])).startswith("running"):
        assert "cases checked" in result
        await asyncio.sleep(0.01)
    return result


async def run_preview(url, **options):
    return await asyncio.wait_for(finish_preview(await tools.sync_test_cases_from_zebrunner(None, url, **options)), 30)


def preview(url=URL):
    return asyncio.run(run_preview(url))


def test_schema_host_and_read_only_guard(monkeypatch):
    tool = next(t for t in asyncio.run(server.mcp.list_tools()) if t.name == "sync_test_cases_from_zebrunner")
    assert list(tool.inputSchema["properties"]) == ["url", "dry_run", "overwrite_conflicts"]
    assert tool.inputSchema["required"] == ["url"]
    assert tool.inputSchema["properties"]["dry_run"]["default"]
    assert tool.annotations.readOnlyHint is False and tool.annotations.destructiveHint is False
    kiwi, zeb = Kiwi(), Source([], [])
    install(monkeypatch, kiwi, zeb)
    with pytest.raises(config.ConfigError, match="is allowed"):
        preview(URL.replace(BASE, "https://other.invalid"))
    assert not zeb.reads and not kiwi.reads

    with pytest.raises(ValueError, match="single-case"):
        asyncio.run(run_preview(URL + "?suiteId=15", overwrite_conflicts=True))

    def try_write(client, *_, **_options):
        client.call("TestCase.update", 1, {"summary": "blocked"})

    monkeypatch.setattr(tools, "_preview", try_write)
    with pytest.raises(KiwiError, match="not allowed"):
        preview(URL + "?caseId=1")
    assert kiwi.reads == []
    with pytest.raises(KiwiError, match="not allowed"):
        tools.ReadOnlyKiwi(kiwi).call_many("TestCase.create", [({"summary": "blocked"},)])
    for method in ("TestCase.remove", "TestPlan.remove", "Category.remove", "TestCase.add_property"):
        with pytest.raises(KiwiError, match="not allowed"):
            tools.WriteKiwi(kiwi).call(method, {})
    assert not kiwi.batches


def test_three_way_case_preview(monkeypatch):
    kiwi = Kiwi()
    kiwi.plan(1, "One", 15)
    kiwi.plan(2, "Two", 150)
    kiwi.plan(3, "QA extras")
    for n in range(1, 16):
        if n != 13:
            manual = {"summary": f"QA {n}"} if n in (3, 4, 5) else {}
            if n in (8, 10):
                manual["case_status__name"] = "DISABLED"
            kiwi.case(n, *((1, 3) if n == 14 else (1,)), **manual)
    kiwi.case(12, 1, cid=99)
    del kiwi.history[15]
    items = [
        source_case(1),
        source_case(2, title="New", lastModifiedAt="2026-12-09T12:00:01Z", draft=True, requirements=["Req"],
                    description="SECRET BODY", priority={"name": "High"}, attachments=[{"fileUuid": FIRST}],
                    customField={"testCategory": "tag", "qaseSeverity": "Critical", "qaseType": "Functional"}),
        source_case(3, title="QA 3", lastModifiedAt=NEW),
        source_case(4),
        source_case(5, title="Different", lastModifiedAt=NEW),
        source_case(6, title="Old formatting", lastModifiedAt="2026-12-09T12:00:00Z"),
        source_case(7, deleted=True), source_case(8), source_case(10, deleted=True),
        source_case(11), source_case(11), source_case(12), source_case(13),
        source_case(14, 150, lastModifiedAt=NEW), source_case(15, title="Unreadable history", lastModifiedAt=NEW),
    ]
    install(monkeypatch, kiwi, Source([suite(15, "One"), suite(150, "Two")], items))
    report = preview()
    for line in (
        "Unchanged cases (2)", "DEMO-2: will update (title, text, priority, draft status, requirement, notes)",
        'add tags "tag", "severity:Critical"', f"add files {FIRST}",
        "DEMO-4: edited in Kiwi, kept (title)", "DEMO-5: conflict (title)",
        "DEMO-6: format difference, kept (title)", "DEMO-7: trashed in Zebrunner, would be set DISABLED",
        "DEMO-8: DISABLED in Kiwi, left as is", "DEMO-9: gone, report only",
        "DEMO-11: ambiguous, skipped (repeated Zebrunner case key)",
        "DEMO-12: ambiguous, skipped (key tag matches several Kiwi cases)", "DEMO-13: new in Zebrunner",
        'DEMO-14: will update (category) | moved to suite 150 from Kiwi plan 1, category "Two"',
        "DEMO-15: could not compare",
    ):
        assert line in report
    assert "DEMO-10:" not in report and "SECRET BODY" not in report
    assert [args[0] for method, args in kiwi.reads if method == "TestCase.history"] == [14, 15, 2, 4, 5, 6, 8]
    assert [args[0] for method, args in kiwi.reads if method == "TestCase.list_attachments"] == [2]


def test_suite_lookup_scopes_moves_trash_and_absence(monkeypatch):
    kiwi = Kiwi()
    kiwi.plan(1, "Old", 15)
    kiwi.plan(2, "Other", 150)
    kiwi.plan(3, "Parent", 3)
    kiwi.plan(4, "QA only", parent=1)
    for n, pid in enumerate((1, 1, 1, 1, 2, 3, 4), 1):
        kiwi.case(n, pid)
    suites = [suite(3, "Parent"), suite(15, "Old", 3), suite(150, "Other")]
    items = [source_case(1), source_case(2, 150, lastModifiedAt=NEW), source_case(3, 150, deleted=True),
             source_case(5, 150), source_case(6, 3)]
    zeb = Source(suites, items)
    install(monkeypatch, kiwi, zeb)
    zeb.faults['key IN ("DEMO-2","DEMO-3","DEMO-4")'] = 1
    report = preview(URL + "?suiteId=15")
    assert "DEMO-2: will update (category) | moved to suite 150" in report
    assert "DEMO-3: trashed" in report and "DEMO-4: gone" in report
    assert all(f"DEMO-{n}:" not in report for n in (5, 6, 7))
    lookups = [session for session, _, expression in zeb.reads if expression.startswith("key IN")]
    assert len(set(lookups)) == 2

    zeb.faults['key IN ("DEMO-2","DEMO-3","DEMO-4")'] = 2
    report = preview(URL + "?suiteId=15")
    assert "DEMO-4: Zebrunner key lookup failed after retry" in report
    assert "DEMO-3: trashed" not in report and "DEMO-4: gone" not in report
    assert "zeb-token" not in report and "[redacted]" in report

    report = preview(URL + "?caseId=2")
    assert "DEMO-2: will update (category) | moved to suite 150" in report
    assert "suite 15 \"" not in report and "DEMO-1:" not in report


def test_suite_matching_and_parent_dependencies(monkeypatch):
    kiwi = Kiwi()
    kiwi.plan(15, "Old name", 15)
    kiwi.plan(150, "Other", 150, text=f"Old description\n\n{SUITE_MARKER}150")
    kiwi.plan(3, "Old parent")
    kiwi.plan(4, "Old child", parent=3)
    kiwi.plan(60, "Empty gone", 60)
    kiwi.plan(61, "Occupied", 61)
    kiwi.plan(70, "Zebrunner Test Runs", 70)
    kiwi.plan(80, "Ambiguous", 80)
    kiwi.plan(81, "Duplicate", 80)
    kiwi.plan(82, "Marked but blocked", 82)
    kiwi.case(1, 4)
    kiwi.case(None, 61, cid=900)
    suites = [
        suite(15, "Renamed", 150, description="Fill me"), suite(150, "Other", description="New description"),
        suite(3, "Renamed parent"), suite(4, "New child", 3), suite(50, "New parent"),
        suite(51, "New child", 50), suite(70, "Zebrunner Test Runs"), suite(80, "Ambiguous"), suite(82, "Child", 80),
    ]
    install(monkeypatch, kiwi, Source(suites, [source_case(1, 4, lastModifiedAt=NEW), source_case(2, 82)]))
    report = preview()
    for line in (
        'suite 15 "Renamed": renamed from "Old name" | moved to suite 150 | description would be filled',
        'suite 150 "Other": description differs, report only',
        'suite 3 "Renamed parent": renamed from "Old parent" | matched without a marker',
        'suite 4 "New child": renamed from "Old child" | matched without a marker',
        'suite 60 "Empty gone": gone (would be deactivated)', 'suite 61 "Occupied": gone (has cases',
        'suite 70 "Zebrunner Test Runs": ambiguous', 'suite 80 "Ambiguous": ambiguous',
        'suite 82 "Child": ambiguous (parent suite 80 is ambiguous)', "DEMO-2: ambiguous, skipped",
    ):
        assert line in report
    assert report.index('suite 50 "New parent": new') < report.index('suite 51 "New child": new')
    assert "900" not in report


def test_empty_and_interrupted_listings(monkeypatch):
    kiwi = Kiwi()
    kiwi.plan(1, "One", 15)
    kiwi.case(1, 1)
    zeb = Source([suite(15, "One")], [])
    install(monkeypatch, kiwi, zeb)
    assert "DEMO-1: gone" not in preview()
    zeb.items = [source_case(1, deleted=True)]
    zeb.faults["list_test_cases", ""] = 2
    failed = preview()
    assert failed.startswith("FAILED: lost MCP transport with [redacted]")
    assert "Listing Zebrunner cases failed" in failed and "DEMO-1:" not in failed
    assert "DEMO-1: trashed" in preview()


def test_incomplete_listing_reports_no_removals(monkeypatch):
    kiwi = Kiwi()
    kiwi.plan(1, "One", 15)
    kiwi.plan(60, "Old suite", 60)
    for n in (1, 2, 3):
        kiwi.case(n, 1)
    zeb = Source([suite(15, "One")], [source_case(1), source_case(2, deleted=True)])
    install(monkeypatch, kiwi, zeb)
    removals = ("DEMO-2: trashed", "DEMO-3: gone", 'suite 60 "Old suite": gone')
    report = preview()
    assert all(line in report for line in removals), report

    zeb.items.append({**source_case(4), "key": ""})
    report = preview()
    assert "Zebrunner returned a case without a key" in report
    assert not any(line in report for line in removals), report


@pytest.mark.parametrize("query", ["", "?suiteId=15"])
def test_background_job_returns_before_case_listing_finishes(monkeypatch, query):
    kiwi = Kiwi()
    listing, release, logged_in = Event(), Event(), Event()

    class BlockedSource(Source):
        async def pages(self, method, **args):
            assert logged_in.is_set()
            if method == "list_test_cases":
                listing.set()
                assert await asyncio.to_thread(release.wait, 5)
            async for row in super().pages(method, **args):
                yield row

    zeb = BlockedSource([suite(15, "One")], [source_case(1)])
    install(monkeypatch, kiwi, zeb)

    async def login(_creds):
        logged_in.set()
        return kiwi

    monkeypatch.setattr(tools, "_login", login)

    async def run():
        try:
            kickoff = await asyncio.wait_for(tools.sync_test_cases_from_zebrunner(None, URL + query), 2)
            job_id = re.search(r"job ([a-f0-9]+)", kickoff)[1]
            assert await asyncio.to_thread(listing.wait, 2)
            state = await get_import_status(None, job_id)
            assert state.startswith("running\n") and "Listing Zebrunner cases" in state
        finally:
            release.set()
        assert "DEMO-1: new in Zebrunner" in await asyncio.wait_for(finish_preview(kickoff), 5)

    asyncio.run(run())


def test_strict_paging_rejects_partial_data():
    class Session(zebrunner._Session):
        async def call(self, tool, **args):
            if "pageToken" not in args:
                return {"items": [{"id": 1}], "_meta": {"nextPageToken": "repeat"}}
            return {"items": [], "_meta": {"nextPageToken": "repeat"}}

    async def read():
        return [row async for row in Session(None).pages("list_test_cases", require_complete=True)]

    with pytest.raises(zebrunner.ZebrunnerError, match="repeated page token"):
        asyncio.run(read())


def test_project_scale_background_progress_and_report_caps(monkeypatch):
    kiwi = Kiwi()
    suites, items = [], []
    for sid in range(1, 563):
        suites.append(suite(sid, f"Suite {sid}"))
        kiwi.plan(sid, f"Suite {sid}", sid)
    for n in range(1, 3556):
        sid = 1 + n % 562
        kiwi.case(n, sid, **({"text": "Kiwi edit"} if n <= 20 else {}))
        if n <= 20:
            items.append(source_case(n, sid, description="Zebrunner edit", lastModifiedAt=NEW))
        elif n <= 40:
            items.append(source_case(n, sid, deleted=True))
        elif 60 < n <= 80:
            items.extend([source_case(n, sid), source_case(n, sid)])
        elif 80 < n <= 100:
            items.append(source_case(n, sid, title=None))
        elif n > 100:
            items.append(source_case(n, sid))
    install(monkeypatch, kiwi, Source(suites, items))
    report = preview()
    assert report.startswith("done\n") and "3555/3555 cases checked" in report
    assert "Conflicts (20)" in report and "DEMO-20: conflict (text)" in report
    assert "Trashed cases (20)" in report and "DEMO-40: trashed" in report
    assert "Gone cases (20)" in report and "DEMO-60: gone" in report
    assert "Ambiguous cases (20)" in report and "DEMO-80: ambiguous" in report
    assert "Case failures (20)" in report and "DEMO-99: could not compare" in report
    assert "Unchanged cases (3455)" in report and "DEMO-3555:" not in report and 'suite 562 "' not in report
    reads = Counter(method for method, _ in kiwi.reads)
    assert reads["Tag.filter"] == reads["TestCase.filter"] == 1
    assert reads["TestPlan.filter"] == 2 and reads["TestCase.sortkeys"] == 562
    assert kiwi.batches == [("TestCase.sortkeys", 50)] * 11 + [("TestCase.sortkeys", 12)]
    assert reads["TestCase.history"] == reads["TestCase.list_attachments"] == 20
