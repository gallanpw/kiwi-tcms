import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from threading import Event

import httpx
import pytest
from mcp.types import ImageContent

from kaspin_kiwi_mcp import server
from kaspin_kiwi_mcp.core import config, zebrunner
from kaspin_kiwi_mcp.core.kiwi import KiwiError
from kaspin_kiwi_mcp.test_case.backup import zebrunner as case_zebrunner
from kaspin_kiwi_mcp.test_run.backup import tools
from kaspin_kiwi_mcp.test_run.backup.importer import INCOMPLETE, MARKER, _start_date, import_run, new_report
from kaspin_kiwi_mcp.test_run.backup.zebrunner import fetch_file_metadata, fetch_run, parse_url
from test_offline import FakeKiwi

SPECIAL = """ " ' & < > &amp; """
CASE_KEY = "DEMO" + SPECIAL.rstrip()
URL = "https://sample.zebrunner.com/projects/DEMO/test-runs/395"
UUID1 = "1a211f75-a2ce-85d6-f5b3-b3c8476ec68d"
UUID2 = "2a211f75-a2ce-85d6-f5b3-b3c8476ec68d"
UUID3 = "3a211f75-a2ce-85d6-f5b3-b3c8476ec68d"
OLD_DATE = "2024-03-01T12:15:37Z"
PNG_METADATA = {"sizeInBytes": 3, "contentType": "image/png"}
PNG = ImageContent(type="image", data="YWJj", mimeType="image/png")


class FakeRunKiwi(FakeKiwi):
    """Run-specific endpoints over the same escaping and KiwiClient path as the case fake."""

    def __init__(self):
        super().__init__()
        self.db.update(
            Product=[{"id": 1, "name": "DEMO"}],
            Version=[{"id": 2, "product": 1, "value": "unspecified"}],
            Build=[{"id": 3, "version": 2, "name": "unspecified", "is_active": True}],
            TestPlan=[{"id": 4, "name": "Suite", "product": 1, "product_version": 2, "parent": None}],
            TestCase=[{"id": 5, "tag": CASE_KEY, "category__product": 1, "case_status__name": "DISABLED",
                       "plans": [4], "latest_history": 92}],
            TestExecutionStatus=[{"id": 6, "name": "PASSED"}, {"id": 7, "name": "IDLE"}],
            TestRun=[], RunProperty=[], ExecutionComment=[], ExecutionAttachment=[],
        )
        self.fail_after = None

    def _respond(self, request):
        assert request.method == "POST" and request.url.path == "/json-rpc/"
        try:
            return super()._respond(request)
        except KiwiError as exc:
            rpc = json.loads(request.content)
            return httpx.Response(200, json={
                "jsonrpc": "2.0", "id": rpc["id"], "error": {"code": -32603, "message": str(exc)},
            })

    def _dispatch(self, method, *args):
        if method == "TestCase.history":
            case = next(c for c in self.db["TestCase"] if c["id"] == args[0])
            latest = case["latest_history"]
            return [{"history_id": latest}, {"history_id": latest - 1}]
        if method == "TestRun.filter":
            query = args[0]
            return [
                r for r in self.db["TestRun"]
                if r["plan__product"] == query["plan__product"] and query["notes__contains"] in r["notes"]
            ]
        if method == "TestRun.properties":
            return [p for p in self.db["RunProperty"] if p["run"] == args[0]["run"]]
        if method == "TestExecution.get_comments":
            self.reads.append((method, args[0]))
            return [c for c in self.db["ExecutionComment"] if c["execution"] == args[0]]
        if method == "TestExecution.list_attachments":
            self.reads.append((method, args[0]))
            return [a for a in self.db["ExecutionAttachment"] if a["execution"] == args[0]]
        if method == "TestCase.filter" and "executions__run" in args[0]:
            case_ids = {e["case"] for e in self.db["TestExecution"] if e["run"] == args[0]["executions__run"]}
            return [c for c in self.db["TestCase"] if c["id"] in case_ids]
        if method == "TestRun.create":
            values = dict(args[0])
            assert {"build", "manager", "plan", "summary"} <= values.keys()
            if (user := values["manager"]) != "admin":
                raise KiwiError(f'[(\'manager\', [\'Unknown user: "{user}"\'])]')
            assert values["default_tester"] == user
            plan = next(p for p in self.db["TestPlan"] if p["id"] == values["plan"])
            build = next(b for b in self.db["Build"] if b["id"] == values["build"])
            values.update(
                summary=values["summary"].strip(), notes=values["notes"].strip(),
                plan__name=plan["name"], build__name=build["name"], plan__product=plan["product"],
                manager__username="admin", default_tester__username="admin",
            )
            result = super()._dispatch(method, values)
        elif method == "TestRun.update":
            result = next(r for r in self.db["TestRun"] if r["id"] == args[0])
            if "plan" in args[1]:
                assert args[1]["plan"] == result["plan"] and set(args[1]) == {"notes", "plan"}
            else:
                assert set(args[1]) == {"notes"}
                build = next(b for b in self.db["Build"] if b["id"] == result["build"])
                if not build["is_active"]:
                    raise KiwiError("[('build', ['Select a valid choice.'])]")
            self.writes.append((method, args))
            result["notes"] = args[1]["notes"].strip()
        elif method == "TestExecution.create":
            values = dict(args[0])
            assert {"case", "case_text_version", "status", "run", "build"} <= values.keys()
            case = next(c for c in self.db["TestCase"] if c["id"] == values["case"])
            assert values["case_text_version"] == case["latest_history"]
            assert not any(
                r["case"] == values["case"] and r["run"] == values["run"] for r in self.db["TestExecution"]
            ), "Duplicate backup execution"
            values["status__name"] = next(s["name"] for s in self.db["TestExecutionStatus"] if s["id"] == values["status"])
            result = super()._dispatch(method, values)
        elif method == "TestRun.add_property":
            self.writes.append((method, args))
            run, name, value = args
            result = {"run": run, "name": name, "value": value}
            if result not in self.db["RunProperty"]:
                self.db["RunProperty"].append(result)
        elif method == "TestExecution.add_comment":
            self.writes.append((method, args))
            execution, comment, *overrides = args
            user_id, submit_date = overrides or [21, OLD_DATE]
            self.n += 1
            result = {"id": self.n, "execution": execution, "comment": comment,
                      "user_id": user_id, "submit_date": submit_date}
            self.db["ExecutionComment"].append(result)
        elif method == "TestExecution.remove_comment":
            self.writes.append((method, args))
            execution, comment_id = args
            self.db["ExecutionComment"][:] = [
                row for row in self.db["ExecutionComment"]
                if row["execution"] != execution or (comment_id and row["id"] != comment_id)
            ]
            result = None
        elif method == "TestExecution.add_attachment":
            self.writes.append((method, args))
            execution, name, _ = args
            result = {"execution": execution, "url": f"https://kiwi.example.test/uploads/{execution}/{name}"}
            self.db["ExecutionAttachment"].append(result)
        else:
            return super()._dispatch(method, *args)
        if self.fail_after == method:
            self.fail_after = None
            raise RuntimeError("simulated lost RPC reply")
        return result


def run_source(status="Passed"):
    return (
        {"title": "Title" + SPECIAL, "description": "Description" + SPECIAL, "closed": True,
         "createdAt": "2026-10-22T17:16:26.971428+07:00",
         "environment": {"name": "Env" + SPECIAL},
         "configurations": [{"group": {"name": "Group" + SPECIAL}, "option": {"name": "Option" + SPECIAL}}]},
        [{"testCase": {"key": " " + CASE_KEY + " "}, "result": {"status": {"name": status},
          "details": "Comment" + SPECIAL}}],
    )


@pytest.mark.parametrize("wrong", [
    "http://sample.zebrunner.com/projects/DEMO/test-runs/395",
    "https://sample.zebrunner.com/projects/DEMO/test-cases?testRunId=395",
    "https://sample.zebrunner.com/projects/DEMO/test-runs/abc",
    "https://sample.zebrunner.com/other/projects/DEMO/test-runs/395",
    "https://sample.zebrunner.com/projects/DEMO/test-runs/395/history",
    "https://user:secret@sample.zebrunner.com/projects/DEMO/test-runs/395",
])
def test_rejects_non_run_urls_without_echoing_them(wrong):
    with pytest.raises(zebrunner.ZebrunnerError, match="Expected a Zebrunner test run URL") as err:
        parse_url(wrong)
    assert "secret" not in str(err.value)


def test_fetch_checks_host_and_calls_non_paginated_zebrunner_tools(monkeypatch):
    seen = []
    parsed = parse_url(URL + "/?with=query#fragment")
    assert parsed.canonical == URL

    class Session:
        async def call(self, tool, **args):
            seen.append((tool, args))
            return {"data": {"id": 395}, "items": [{"testCase": {"key": CASE_KEY}}]}

    @asynccontextmanager
    async def connect(*args):
        seen.append(args)
        yield Session()

    monkeypatch.setattr(zebrunner, "open_session", connect)
    monkeypatch.setenv("ZEBRUNNER_URL", parsed.base)
    with pytest.raises(config.ConfigError, match="allowed as Zebrunner host"):
        asyncio.run(tools.import_test_run_from_zebrunner(None, URL.replace("sample", "wrong")))
    assert not seen
    assert asyncio.run(fetch_run(parsed.base, "shared", "synthetic-token", parsed)) == (
        {"id": 395}, [{"testCase": {"key": CASE_KEY}}],
    )
    assert seen[1:] == [
        ("get_test_run", {"projectKey": "DEMO", "id": 395}),
        ("list_test_run_test_cases", {"projectKey": "DEMO", "testRunId": 395}),
    ]
    assert case_zebrunner.ZebrunnerError is zebrunner.ZebrunnerError
    assert case_zebrunner._Session is zebrunner._Session


def test_preview_reports_all_independent_blockers_and_leaves_kiwi_unchanged():
    kiwi = FakeRunKiwi().login()
    source, items = run_source("Mystery")
    items += [{"testCase": {"key": "MISSING"}, "result": {"status": {"name": "Invalid"}}}]
    kiwi.db["TestCase"].append({**kiwi.db["TestCase"][0], "id": 8})
    before = deepcopy(kiwi.db)
    for dry in (True, False):
        report = new_report(parse_url(URL), source, items, dry, "")
        import_run(kiwi, parse_url(URL), source, items, dry, report)
        text = tools.format_report(report)
        for detail in (CASE_KEY, "MISSING", "Mystery", "INVALID", "import_from_zebrunner", "KIWI_TEST_RUN_USER is empty"):
            assert detail in text
    assert kiwi.db == before and kiwi.writes == []


@pytest.mark.parametrize("method", ["TestRun.create", "TestRun.add_property", "TestExecution.create", "TestExecution.add_comment", "TestRun.update"])
def test_retry_after_lost_reply_preserves_text_and_never_duplicates(method):
    kiwi = FakeRunKiwi().login()
    source, cases = run_source("Passed (Translated)")
    url = parse_url(URL)
    preview = new_report(url, source, cases, True, "admin")
    import_run(kiwi, url, source, cases, True, preview)
    assert not kiwi.writes and "Non-CONFIRMED cases: 1" in tools.format_report(preview)

    kiwi.fail_after = method
    with pytest.raises(RuntimeError, match=f"Kiwi {method} failed"):
        import_run(kiwi, url, source, cases, False, new_report(url, source, cases, False, "admin"))
    if method != "TestRun.update":
        assert kiwi.db["TestRun"][0]["notes"].endswith(INCOMPLETE)
    if method == "TestExecution.add_comment":
        # Existing values may have been stripped by a form or edited after a partial import.
        kiwi.db["ExecutionComment"][0]["comment"] = kiwi.db["ExecutionComment"][0]["comment"].strip()
        kiwi.db["RunProperty"][0]["value"] = kiwi.db["RunProperty"][0]["value"].strip()
        kiwi.db["TestExecution"][0]["tested_by"] = "previous-tester"

    report = new_report(url, source, cases, False, "admin")
    import_run(kiwi, url, source, cases, False, report)
    assert report["mode"] == ("already in Kiwi" if method == "TestRun.update" else "resumed")
    run, = kiwi.db["TestRun"]
    assert run["summary"] == source["title"].strip()
    assert run["notes"] == f"{source['description'].strip()}\n\nThis run was closed in Zebrunner.\n{MARKER}{URL}"
    assert run["start_date"] == "2026-10-22 10:16:26"
    execution, = kiwi.db["TestExecution"]
    assert execution["tested_by"] == ("previous-tester" if method == "TestExecution.add_comment" else "admin")
    assert len(kiwi.db["RunProperty"]) == 2
    comment, = kiwi.db["ExecutionComment"]
    assert comment["comment"].strip() == ("Comment" + SPECIAL).strip()
    before = deepcopy(kiwi.db)
    total_writes = len(kiwi.writes)
    import_run(kiwi, url, source, cases, False, new_report(url, source, cases, False, "admin"))
    assert kiwi.db == before and len(kiwi.writes) == total_writes


def test_new_tool_schema_and_existing_registrations():
    registered = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    tool = registered.pop("import_test_run_from_zebrunner")
    assert set(registered) == {
        "check_connection", "import_from_zebrunner", "backfill_from_zebrunner", "get_file_format", "import_cases", "import_csv_text",
        "get_import_status", "search_test_case", "create_test_case", "create_test_case_csv", "get_create_format",
        "get_test_case", "update_test_case", "delete_test_case", "backup_coverage",
        "sync_test_run_from_zebrunner", "list_test_run_changes", "sync_test_cases_from_zebrunner",
    }
    assert tool.inputSchema["required"] == ["url"]
    assert set(tool.inputSchema["properties"]) == {"url", "dry_run"}
    assert tool.inputSchema["properties"]["dry_run"]["default"] is True
    for text in ("INTO Kiwi", "never runs tests", "never writes to Zebrunner", "nothing is written", "user agrees"):
        assert text in tool.description


def test_moved_connection_keeps_case_paging_and_ancestors(monkeypatch):
    from mcp.types import CallToolResult, TextContent

    calls = []

    class Session:
        def __init__(self, read, write):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def initialize(self):
            calls.append("initialize")

        async def call_tool(self, tool, args):
            calls.append((tool, args))
            if tool == "list_test_suites":
                if args.get("pageToken") == "next":
                    data = {"items": [{"id": 2, "title": "Child", "parentSuiteId": 1}]}
                else:
                    data = {"items": [{"id": 1, "title": "Parent"}], "_meta": {"nextPageToken": "next"}}
            else:
                assert tool == "list_test_cases"
                data = {"items": [{"key": "DEMO-1", "title": "Case", "testSuite": {"id": 2}}]}
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(data))])

    @asynccontextmanager
    async def transport(endpoint, *, headers):
        assert endpoint == "https://sample.zebrunner.com/api/mcp"
        assert headers == {"X-Zebrunner-Username": "shared", "X-Zebrunner-Api-Token": "synthetic-token"}
        yield None, None, None

    monkeypatch.setattr(zebrunner, "ClientSession", Session)
    monkeypatch.setattr(zebrunner, "streamablehttp_client", transport)
    base = "https://sample.zebrunner.com"
    for query, expected_filter in (("suiteId=2", "testSuite.id IN (2)"), ("caseId=99", "id = 99")):
        calls.clear()
        parsed = case_zebrunner.parse_url(base + "/projects/DEMO/test-cases?" + query)
        pivot = asyncio.run(case_zebrunner.fetch_pivot(base, "shared", "synthetic-token", parsed))
        assert [s["title"] for s in pivot["suites"]] == ["Parent", "Child"]
        assert [c["key"] for c in pivot["cases"]] == ["DEMO-1"]
        assert calls == [
            "initialize",
            ("list_test_suites", {"projectKey": "DEMO", "maxPageSize": 100}),
            ("list_test_suites", {"projectKey": "DEMO", "maxPageSize": 100, "pageToken": "next"}),
            ("list_test_cases", {"projectKey": "DEMO", "maxPageSize": 100,
                                 "filter": expected_filter, "includeFields": "steps,requirements"}),
        ]


def test_get_import_status_keeps_case_report_text(monkeypatch):
    from kaspin_kiwi_mcp.core import jobs
    from kaspin_kiwi_mcp.test_case.backup.tools import get_import_status
    from kaspin_kiwi_mcp.test_case.common.importer import format_report, new_report

    report = new_report({"product": "DEMO", "cases": [{}]}, True)
    monkeypatch.setenv("KIWI_USERNAME", "qa")
    monkeypatch.setenv("KIWI_PASSWORD", "synthetic-password")

    def get(job_id, owner):
        assert (job_id, owner) == ("case-job", "qa")
        return {"report": report, "state": "done"}

    monkeypatch.setattr(jobs, "get", get)
    assert asyncio.run(get_import_status(None, "case-job")) == "done\n" + format_report(report)


@pytest.mark.parametrize("stamp", [
    "2026-10-22T10:16:26Z",
    "2026-10-22T10:16:26.9Z",
    "2026-10-22T10:16:26.97142Z",
    "2026-10-22T17:16:26.971428123+07:00",
    "2026-10-22T05:16:26.97-05:00",
])
def test_start_date_accepts_any_fraction_length(stamp):
    assert _start_date({"createdAt": stamp}) == "2026-10-22 10:16:26"


@pytest.mark.parametrize("stamp", ["2026-10-22T10:16:26", "2026-10-22T10:16:26.971", "2026-10-22"])
def test_start_date_requires_offset(stamp):
    with pytest.raises(ValueError):
        _start_date({"createdAt": stamp})


def test_existing_run_marker_ignores_line_whitespace():
    kiwi = FakeRunKiwi().login()
    source, items = run_source()
    url = parse_url(URL)
    run = kiwi.call("TestRun.create", {
        "summary": "Manual run", "notes": f"Notes\r\n \t{MARKER}{URL}/  \r\nMore notes",
        "manager": "admin", "default_tester": "admin", "build": 3, "plan": 4,
    })
    kiwi.writes.clear()
    report = new_report(url, source, items, False, "admin")
    import_run(kiwi, url, source, items, False, report)
    assert report["mode"] == "already in Kiwi" and report["run_id"] == run["id"]
    assert kiwi.writes == []


def test_run_id_must_match_whole_marker_url():
    kiwi = FakeRunKiwi().login()
    source, items = run_source()
    existing = kiwi.call("TestRun.create", {
        "summary": "Run 395", "notes": MARKER + URL,
        "manager": "admin", "default_tester": "admin", "build": 3, "plan": 4,
    })
    url = parse_url(URL.removesuffix("/395") + "/39")
    report = new_report(url, source, items, False, "admin")
    import_run(kiwi, url, source, items, False, report)

    old, new = kiwi.db["TestRun"]
    assert old == existing
    assert report["mode"] == "imported" and report["run_id"] == new["id"]
    assert new["notes"].splitlines()[-1] == MARKER + url.canonical


@pytest.fixture
def two_case_run():
    kiwi = FakeRunKiwi().login()
    source, items = run_source()
    kiwi.db["TestCase"].append({
        "id": 8, "tag": "DEMO-8", "category__product": 1, "case_status__name": "CONFIRMED",
        "plans": [4], "latest_history": 94,
    })
    items.append({"testCase": {"key": "DEMO-8"}, "result": {"status": {"name": "Untested"}}})
    return kiwi, source, items


def test_untested_execution_has_no_assignee_or_tester(two_case_run):
    kiwi, source, items = two_case_run
    url = parse_url(URL)
    report = new_report(url, source, items, False, "admin")
    import_run(kiwi, url, source, items, False, report)

    rows = kiwi.call("TestExecution.filter", {"run": report["run_id"]})
    assert {row["status__name"]: (row["assignee"], row["tested_by"]) for row in rows} == {
        "PASSED": ("admin", "admin"),
        "IDLE": (None, None),
    }


def test_execution_sortkeys_follow_zebrunner_list(two_case_run):
    kiwi, source, items = two_case_run
    items.reverse()
    url = parse_url(URL)
    report = new_report(url, source, items, False, "admin")
    import_run(kiwi, url, source, items, False, report)

    rows = kiwi.call("TestExecution.filter", {"run": report["run_id"]})
    assert [(row["case"], row["sortkey"]) for row in sorted(rows, key=lambda row: row["sortkey"])] == [
        (8, 10), (5, 20),
    ]


@pytest.mark.parametrize(("memberships", "expected_plan"), [
    pytest.param(([4, 11, 12], [4, 11, 12]), 11, id="deepest-plan-containing-all-cases"),
    pytest.param(([31, 33], [32, 34]), 11, id="deepest-common-ancestor"),
    pytest.param(([31], [20]), None, id="fallback-without-common-ancestor"),
])
def test_run_plan_selection(two_case_run, memberships, expected_plan):
    kiwi, source, items = two_case_run
    kiwi.db["TestPlan"].extend(
        {"id": plan, "name": f"Plan {plan}", "product": 1, "product_version": 2, "parent": parent}
        for plan, parent in [(11, 4), (12, 4), (20, None), (31, 11), (32, 11), (33, 12), (34, 12)]
    )
    for case, plans in zip(kiwi.db["TestCase"], memberships):
        case["plans"] = plans
    url = parse_url(URL)
    report = new_report(url, source, items, False, "admin")
    import_run(kiwi, url, source, items, False, report)

    run, = kiwi.db["TestRun"]
    created_plans = sum(method == "TestPlan.create" for method, _ in kiwi.writes)
    if expected_plan is None:
        fallback, = kiwi.call("TestPlan.filter", {"name": "Zebrunner Test Runs", "product": 1, "parent": None})
        assert fallback["product_version"] == 2 and fallback["type"] == 1
        assert created_plans == 1
        expected_plan = fallback["id"]
    else:
        assert created_plans == 0
    assert run["plan"] == expected_plan


@pytest.mark.parametrize("name, active", [("Alternate", True), ("unspecified", False)])
def test_resume_reuses_existing_build(name, active):
    kiwi = FakeRunKiwi().login()
    source, items = run_source()
    url = parse_url(URL)
    kiwi.fail_after = "TestRun.create"
    with pytest.raises(KiwiError):
        import_run(kiwi, url, source, items, False, new_report(url, source, items, False, "admin"))
    run, = kiwi.db["TestRun"]
    run.update(build=8, build__name=name)
    kiwi.db["Build"].append({"id": 8, "version": 2, "name": name, "is_active": active})
    before = run.copy()
    report = new_report(url, source, items, False, "admin")
    import_run(kiwi, url, source, items, False, report)
    assert report["mode"] == "resumed" and report["build"] == name
    assert kiwi.db["TestExecution"][0]["build"] == 8
    assert run == {**before, "notes": before["notes"].removesuffix("\n" + INCOMPLETE)}


@pytest.fixture
def run_tool(monkeypatch):
    kiwi = FakeRunKiwi().login()
    source, items = run_source()
    for key, value in {
        "ZEBRUNNER_URL": parse_url(URL).base,
        "ZEBRUNNER_USERNAME": "shared",
        "ZEBRUNNER_API_TOKEN": "synthetic-token",
        "KIWI_USERNAME": "qa",
        "KIWI_PASSWORD": "synthetic-password",
        "KIWI_TEST_RUN_USER": "admin",
    }.items():
        monkeypatch.setenv(key, value)

    async def fetch(*args):
        return source, items

    async def login(creds):
        return kiwi

    monkeypatch.setattr(tools.zebrunner, "fetch_run", fetch)
    monkeypatch.setattr(tools, "_login", login)
    return kiwi, source, items


def test_run_over_1000_cases_is_refused_before_kiwi_login(monkeypatch, run_tool):
    kiwi, _, items = run_tool
    items[:] = [{"testCase": {"key": f"DEMO-{number}"}} for number in range(1001)]

    async def unexpected_login(creds):
        pytest.fail("Oversized run attempted to log in to Kiwi")

    monkeypatch.setattr(tools, "_login", unexpected_login)
    with pytest.raises(ValueError, match=r"1001 cases.*limit is 1000 cases"):
        asyncio.run(tools.import_test_run_from_zebrunner(None, URL, False))
    assert not kiwi.reads and not kiwi.writes


def test_unknown_executor_is_checked_by_kiwi_on_write(monkeypatch, run_tool):
    kiwi, _, _ = run_tool
    monkeypatch.setenv("KIWI_TEST_RUN_USER", "absent")
    preview = asyncio.run(tools.import_test_run_from_zebrunner(None, URL))
    assert "validates KIWI_TEST_RUN_USER when writing" in preview
    assert "Blocking problems" not in preview and not kiwi.writes
    with pytest.raises(KiwiError) as err:
        asyncio.run(tools.import_test_run_from_zebrunner(None, URL, False))
    for detail in ("TestRun.create", "KIWI_TEST_RUN_USER='absent'", 'Unknown user: "absent"'):
        assert detail in str(err.value)
    assert not kiwi.db["TestRun"]


def test_zebrunner_401_keeps_reason_and_hint_without_token(monkeypatch):
    token = "synthetic-token"

    @asynccontextmanager
    async def connect(*args):
        raise RuntimeError(f"HTTP 401 Unauthorized using {token}")
        yield

    monkeypatch.setattr(zebrunner, "open_session", connect)
    with pytest.raises(zebrunner.ZebrunnerError) as err:
        asyncio.run(fetch_run(parse_url(URL).base, "shared", token, parse_url(URL)))
    text = str(err.value)
    assert "RuntimeError" in text and "401 Unauthorized" in text and "check X-Zebrunner-Username" in text
    assert token not in text


@pytest.mark.parametrize("stage", ["login", "read", "unexpected"])
def test_kiwi_error_diagnostics_preserve_reason_and_redact_credentials(monkeypatch, run_tool, stage):
    kiwi, _, _ = run_tool
    if stage == "login":
        async def fail(creds):
            raise KiwiError("Auth.login: invalid credentials synthetic-password")

        monkeypatch.setattr(tools, "_login", fail)
        expected = "Auth.login: invalid credentials"
    elif stage == "read":
        def fail(method, *args):
            raise KiwiError('Authentication failed when calling "Product.filter": synthetic-token')

        monkeypatch.setattr(kiwi, "_dispatch", fail)
        expected = 'Authentication failed when calling "Product.filter"'
    else:
        def fail(*args):
            raise RuntimeError("simulated failure synthetic-password")

        monkeypatch.setattr(tools, "import_run", fail)
        expected = "RuntimeError"

    with pytest.raises(KiwiError, match=expected) as err:
        asyncio.run(tools.import_test_run_from_zebrunner(None, URL))
    assert "synthetic-password" not in str(err.value) and "synthetic-token" not in str(err.value)


def test_background_write_error_is_visible_without_credentials(monkeypatch, run_tool):
    from kaspin_kiwi_mcp.test_case.backup.tools import get_import_status

    kiwi, source, _ = run_tool
    source["title"] = "Test title synthetic-token"
    dispatch = kiwi._dispatch

    def fail(method, *args):
        if method == "TestRun.create":
            raise KiwiError('Authentication failed when calling "TestRun.create": synthetic-password')
        return dispatch(method, *args)

    monkeypatch.setattr(kiwi, "_dispatch", fail)
    monkeypatch.setattr(tools, "BACKGROUND_FROM", 0)

    async def scenario():
        result = await tools.import_test_run_from_zebrunner(None, URL, False)
        job_id = result.split(" as job ", 1)[1].split()[0]
        while True:
            status = await get_import_status(None, job_id)
            assert "synthetic-password" not in status and "synthetic-token" not in status
            if status.startswith("FAILED"):
                return status
            await asyncio.sleep(0.001)

    text = asyncio.run(asyncio.wait_for(scenario(), 5))
    assert 'Authentication failed when calling "TestRun.create"' in text
    assert "Run the same import again" in text and "[redacted]" in text


def test_cancelled_inline_request_keeps_write_lock_until_worker_finishes(monkeypatch, run_tool):
    entered, unblock, finished = Event(), Event(), Event()
    import_run_impl = tools.import_run
    run_thread = tools._thread

    def hold(*args):
        entered.set()
        assert unblock.wait(5)
        return import_run_impl(*args)

    async def track(work):
        def tracked():
            try:
                return work()
            finally:
                finished.set()

        return await run_thread(tracked)

    monkeypatch.setattr(tools, "import_run", hold)
    monkeypatch.setattr(tools, "_thread", track)

    async def scenario():
        request = asyncio.create_task(tools.import_test_run_from_zebrunner(None, URL, False))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(request, 2)
            duplicate = await tools.import_test_run_from_zebrunner(None, URL, False)
            assert "already in progress" in duplicate
        finally:
            unblock.set()
            assert await asyncio.to_thread(finished.wait, 5)
        assert "already in Kiwi" in await tools.import_test_run_from_zebrunner(None, URL, False)

    asyncio.run(scenario())


def test_cancel_before_worker_starts_releases_lock_and_abandons_queued_work(monkeypatch, run_tool):
    kiwi, _, _ = run_tool
    queued = []

    async def delay(work):
        queued.append(work)
        await asyncio.Future()

    async def scenario():
        with monkeypatch.context() as patch:
            patch.setattr(tools, "_thread", delay)
            request = asyncio.create_task(tools.import_test_run_from_zebrunner(None, URL, False))
            await asyncio.sleep(0)
            assert len(queued) == 1
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        await asyncio.to_thread(queued[0])
        assert kiwi.writes == []
        assert "imported" in await tools.import_test_run_from_zebrunner(None, URL, False)

    asyncio.run(scenario())


def test_worker_start_failure_releases_reservation(monkeypatch, run_tool):
    async def fail(work):
        raise RuntimeError("synthetic-token")

    with monkeypatch.context() as patch:
        patch.setattr(tools, "_thread", fail)
        with pytest.raises(KiwiError, match="Could not start Kiwi backup worker .*RuntimeError") as err:
            asyncio.run(tools.import_test_run_from_zebrunner(None, URL, False))
        assert "synthetic-token" not in str(err.value)
    assert "imported" in asyncio.run(tools.import_test_run_from_zebrunner(None, URL, False))


@pytest.fixture
def run_images(monkeypatch):
    metadata = {uuid: dict(PNG_METADATA) for uuid in (UUID1, UUID2, UUID3)}
    downloads = []

    async def list_files(base, user, token, uuids):
        assert base == parse_url(URL).base
        return {uuid: metadata[uuid] for uuid in uuids if uuid in metadata}

    async def download(base, user, token, uuid):
        downloads.append(uuid)
        return PNG

    monkeypatch.setattr(tools.zebrunner, "fetch_file_metadata", list_files)
    monkeypatch.setattr(tools, "fetch_image", download)
    return metadata, downloads


def _backup_run(dry_run=False):
    return asyncio.run(tools.import_test_run_from_zebrunner(None, URL, dry_run))


def _image_details(uuid=UUID1):
    return f"  Comment &amp; <ok>\r\n\r\n![screen](/files/{uuid})  "


def _attachment_path(execution, uuid):
    return f"/uploads/{execution}/img-{uuid}.png"


def _old_backup(kiwi, source, items):
    # Import with no file metadata so the stored result text retains the broken links.
    url = parse_url(URL)
    import_run(kiwi, url, source, items, False, new_report(url, source, items, False, "admin"))
    kiwi.writes.clear()


@pytest.mark.parametrize(("name", "expected_status"), [
    ("Pass With Note", "PASSED WITH NOTE"),
    ("Passed W/Note", "PASSED WITH NOTE"),
    ("To Be Discuss", "TO BE DISCUSS"),
    (" \tTO be DISCUSS (Translated)  ", "TO BE DISCUSS"),
])
def test_backup_maps_new_zebrunner_statuses_in_preview_and_write(run_tool, name, expected_status):
    kiwi, _, items = run_tool
    items[0]["result"]["status"]["name"] = name
    kiwi.db["TestExecutionStatus"].append({"id": 8, "name": expected_status})

    preview = _backup_run(dry_run=True)
    assert f"Executions: 1 ({expected_status} 1)" in preview
    assert "Blocking problems" not in preview and not kiwi.writes

    assert _backup_run().startswith("imported |")
    execution, = kiwi.db["TestExecution"]
    assert execution["status__name"] == expected_status
    assert (execution["assignee"], execution["tested_by"]) == ("admin", "admin")


@pytest.mark.parametrize(("name", "problem"), [
    ("To Be Discuss", "Missing Kiwi execution statuses: TO BE DISCUSS. Ask an administrator to add them."),
    ("Passed With Note", "Unknown Zebrunner execution statuses: Passed With Note"),
    ("To Be Discuss (First) (Second)", "Unknown Zebrunner execution statuses: To Be Discuss (First) (Second)"),
])
def test_backup_blocks_missing_or_unknown_execution_statuses(run_tool, name, problem):
    kiwi, _, items = run_tool
    items[0]["result"]["status"]["name"] = name

    assert f"Blocking problems:\n- {problem}\n" in _backup_run(dry_run=True)
    result = _backup_run()
    assert result.startswith("blocked |")
    assert f"Blocking problems:\n- {problem}\n" in result
    assert not kiwi.writes


def test_new_run_copies_union_and_preserves_comment_text(run_tool, run_images):
    kiwi, _, items = run_tool
    _, downloads = run_images
    base = parse_url(URL).base
    absolute = f"{base.upper()}/files/{UUID1.upper()}?download=1#screen"
    outside = f"https://outside.example.test/files/{UUID3}"
    details = _image_details() + f"\n![same]({absolute}) and ![outside]({outside})\r\n"
    items[0]["result"].update(details=details, attachments=[{"fileUuid": UUID1}, {"fileUuid": UUID2}] * 2)

    preview = _backup_run(dry_run=True)
    assert "Files to upload (2)" in preview and UUID3 not in preview
    assert not kiwi.writes and not downloads
    assert "Files uploaded (2)" in _backup_run()
    execution, = kiwi.db["TestExecution"]
    execution_id = execution["id"]
    uploads = [args for method, args in kiwi.writes if method == "TestExecution.add_attachment"]
    assert uploads == [(execution_id, f"img-{UUID1}.png", PNG.data), (execution_id, f"file-{UUID2}.png", PNG.data)]
    assert downloads == [UUID1, UUID2]
    assert [method for method, _ in kiwi.writes][-5:] == [
        "TestExecution.create", "TestExecution.add_attachment", "TestExecution.add_attachment",
        "TestExecution.add_comment", "TestRun.update",
    ]
    path = _attachment_path(execution_id, UUID1)
    assert kiwi.db["ExecutionComment"][0]["comment"] == details.replace(f"/files/{UUID1}", path).replace(absolute, path)


def test_repair_preserves_human_comments_and_other_run_data(run_tool, run_images):
    kiwi, source, items = run_tool
    metadata, downloads = run_images
    metadata[UUID3] = {**PNG_METADATA, "contentType": "image/svg+xml"}
    details = _image_details() + "\n" + _image_details(UUID3)
    items[0]["result"]["details"] = details
    _old_backup(kiwi, source, items)
    old, = kiwi.db["ExecutionComment"]
    execution = old["execution"]
    human = kiwi.call("TestExecution.add_comment", execution, details + "\nEdited by hand")
    wrong_image = kiwi.call("TestExecution.add_comment", execution, details.replace(f"/files/{UUID1}", _attachment_path(execution, UUID3)))
    kiwi.writes.clear()
    before = deepcopy(kiwi.db)

    preview = _backup_run(dry_run=True)
    assert "Files to upload (1)" in preview and CASE_KEY in preview
    assert "old comment deleted after the new one is stored and confirmed" in preview
    assert "Comments left as is (2)" in preview and f"{UUID3}: SVG is unsupported" in preview
    assert "after the user agrees" in preview
    assert before == kiwi.db and not downloads and not kiwi.writes

    report = _backup_run()
    assert "repaired" in report and "Stale comments deleted (1)" in report
    assert downloads == [UUID1]
    assert kiwi.writes[-2:] == [
        ("TestExecution.add_comment", (execution, details.replace(f"/files/{UUID1}", _attachment_path(execution, UUID1)), 21, OLD_DATE)),
        ("TestExecution.remove_comment", (execution, old["id"])),
    ]
    assert kiwi.db["ExecutionComment"][:2] == [human, wrong_image]
    for table in ("TestRun", "TestExecution", "RunProperty"):
        assert kiwi.db[table] == before[table]
    kiwi.writes.clear()
    assert "No further action needed." in _backup_run()
    assert not kiwi.writes and downloads == [UUID1]


def test_repair_preview_reports_finished_backup_after_repair(run_tool, run_images):
    kiwi, source, items = run_tool
    items[0]["result"]["details"] = _image_details()
    _old_backup(kiwi, source, items)
    assert "repaired" in _backup_run()
    kiwi.writes.clear()

    preview = _backup_run(dry_run=True)
    assert preview.startswith("already in Kiwi |")
    assert preview.endswith("No further action needed.")
    assert not kiwi.writes


def test_repair_preview_lists_non_actionable_results_without_asking_to_write(run_tool, run_images):
    kiwi, source, items = run_tool
    metadata, _ = run_images
    metadata[UUID1]["contentType"] = "image/svg+xml"
    items[0]["result"]["details"] = _image_details()
    _old_backup(kiwi, source, items)
    kiwi.db["ExecutionComment"][0]["comment"] = "Human edit"
    items.append({"testCase": {"key": "MISSING"}, "result": {"details": _image_details(UUID2)}})

    preview = _backup_run(dry_run=True)
    assert preview.startswith("already in Kiwi |")
    assert f"{UUID1}: SVG is unsupported" in preview
    assert "Comments left as is (1)" in preview
    assert "MISSING: case key is missing" in preview
    assert preview.endswith("No further action needed.")
    assert not kiwi.writes


@pytest.mark.parametrize("failed_read", ["metadata", "attachments", "comments"])
def test_repair_preview_with_no_plan_after_a_read_failure_asks_to_preview_again(run_tool, run_images, failed_read):
    kiwi, source, items = run_tool
    metadata, _ = run_images
    items[0]["result"]["details"] = _image_details()
    _old_backup(kiwi, source, items)
    if failed_read == "metadata":
        metadata[UUID1] = {"error": "Metadata unavailable"}
        failure = "Metadata unavailable"
    elif failed_read == "attachments":
        kiwi.denied.add("TestExecution.list_attachments")
        failure = "File failures (1)"
    else:
        execution, = kiwi.db["TestExecution"]
        kiwi.call("TestExecution.add_attachment", execution["id"], f"img-{UUID1}.png", PNG.data)
        kiwi.denied.add("TestExecution.get_comments")
        failure = "Comment failures (1)"
    kiwi.writes.clear()

    preview = _backup_run(dry_run=True)
    assert failure in preview
    assert preview.endswith("Preview the run again.")
    assert "No further action needed" not in preview and "dry_run=false" not in preview
    assert not kiwi.writes


@pytest.mark.parametrize("dry_run", [True, False])
def test_background_repair_reports_live_progress(monkeypatch, run_tool, run_images, dry_run):
    from kaspin_kiwi_mcp.test_case.backup.tools import get_import_status

    kiwi, source, items = run_tool
    items[0]["result"]["details"] = _image_details()
    for case_id, details in ((8, _image_details(UUID2)), (9, "No file")):
        key = f"DEMO-{case_id}"
        kiwi.db["TestCase"].append({**kiwi.db["TestCase"][0], "id": case_id, "tag": key})
        items.append({"testCase": {"key": key}, "result": {"status": {"name": "Passed"}, "details": details}})
    _old_backup(kiwi, source, items)
    items.append({"testCase": {"key": "MISSING"}, "result": {"details": _image_details(UUID3)}})

    metadata_started, allow_metadata = Event(), Event()
    second_started, allow_second = Event(), Event()
    metadata = tools.zebrunner.fetch_file_metadata
    dispatch = kiwi._dispatch
    second_id, = (row["id"] for row in kiwi.db["TestExecution"] if row["case"] == 8)

    async def pause_metadata(*args):
        metadata_started.set()
        assert await asyncio.to_thread(allow_metadata.wait, 5)
        return await metadata(*args)

    def pause_second(method, *args):
        if method == "TestExecution.list_attachments" and args[0] == second_id:
            second_started.set()
            assert allow_second.wait(5)
        return dispatch(method, *args)

    monkeypatch.setattr(tools, "BACKGROUND_FROM", 1)
    monkeypatch.setattr(tools.zebrunner, "fetch_file_metadata", pause_metadata)
    monkeypatch.setattr(kiwi, "_dispatch", pause_second)

    async def scenario():
        response = await tools.import_test_run_from_zebrunner(None, URL, dry_run)
        job_id = response.split(" as job ", 1)[1].split()[0]
        mode = "repair check in progress" if dry_run else "repair in progress"
        try:
            assert await asyncio.to_thread(metadata_started.wait, 5)
            status = await get_import_status(None, job_id)
            assert status.startswith(f"running\n{mode} 0/3 |")
            assert status.endswith("Call get_import_status for progress.")
            allow_metadata.set()

            assert await asyncio.to_thread(second_started.wait, 5)
            status = await get_import_status(None, job_id)
            assert status.startswith(f"running\n{mode} 2/3 |")
            assert status.endswith("Call get_import_status for progress.")
        finally:
            allow_metadata.set()
            allow_second.set()

        while True:
            status = await get_import_status(None, job_id)
            if not status.startswith("running"):
                return status
            await asyncio.sleep(0.001)

    final = asyncio.run(asyncio.wait_for(scenario(), 5))
    expected = "repair dry run" if dry_run else "repaired"
    assert final.startswith(f"done\n{expected} |")
    assert "get_import_status" not in final


def test_repair_report_caps_each_section_but_keeps_all_failures():
    url = parse_url(URL)
    source, items = run_source()
    report = new_report(url, source, items, True, "admin")
    report["file_events"] = {
        "Files to upload": [f"upload {i}" for i in range(61)],
        "Comments to replace": [f"replace {i}" for i in range(31)],
        "File failures": [f"file error {i}" for i in range(18)],
        "Comment failures": [f"comment error {i}" for i in range(17)],
    }

    output = tools.format_report(report)
    assert "Files to upload (61):\n" + "".join(f"- upload {i}\n" for i in range(15)) + "- ... and 46 more\n" in output
    assert "Comments to replace (31):\n" + "".join(f"- replace {i}\n" for i in range(15)) + "- ... and 16 more\n" in output
    assert "File failures (18):\n" + "".join(f"- file error {i}\n" for i in range(18)) in output
    assert "Comment failures (17):\n" + "".join(f"- comment error {i}\n" for i in range(17)) in output


@pytest.mark.parametrize("invalid_id", [None, 0, "", True, -2, "1"])
def test_repair_never_removes_comments_with_invalid_ids(run_tool, run_images, invalid_id):
    kiwi, source, items = run_tool
    details = items[0]["result"]["details"] = _image_details()
    _old_backup(kiwi, source, items)
    old, = kiwi.db["ExecutionComment"]
    old["id"] = invalid_id
    execution = old["execution"]
    kiwi.call("TestExecution.add_attachment", execution, f"img-{UUID1}.png", PNG.data)
    kiwi.call("TestExecution.add_comment", execution, details.replace(f"/files/{UUID1}", _attachment_path(execution, UUID1)))
    kiwi.call("TestExecution.add_comment", execution, "Human note")
    before = deepcopy(kiwi.db["ExecutionComment"])
    kiwi.writes.clear()

    assert "invalid ID" in _backup_run()
    assert kiwi.db["ExecutionComment"] == before and not kiwi.writes


def test_repair_requires_new_comment_confirmation(run_tool, run_images, monkeypatch):
    kiwi, source, items = run_tool
    items[0]["result"]["details"] = _image_details()
    _old_backup(kiwi, source, items)
    before = deepcopy(kiwi.db["ExecutionComment"])
    dispatch = kiwi._dispatch

    def drop_new_comment(method, *args):
        if method == "TestExecution.add_comment":
            return {"id": 200, "comment": args[1]}
        return dispatch(method, *args)

    monkeypatch.setattr(kiwi, "_dispatch", drop_new_comment)
    assert "Replacement comment was not confirmed" in _backup_run()
    assert kiwi.db["ExecutionComment"] == before
    assert all(method != "TestExecution.remove_comment" for method, _ in kiwi.writes)


def test_repair_removes_only_strictly_superseded_comments(run_tool, run_images):
    kiwi, source, items = run_tool
    details = items[0]["result"]["details"] = _image_details() + "\n" + _image_details()
    _old_backup(kiwi, source, items)
    raw, = kiwi.db["ExecutionComment"]
    execution = raw["execution"]
    kiwi.call("TestExecution.add_attachment", execution, f"img-{UUID1}.png", PNG.data)
    corrected = details.replace(f"/files/{UUID1}", _attachment_path(execution, UUID1))
    partial = kiwi.call("TestExecution.add_comment", execution, details.replace(f"/files/{UUID1}", _attachment_path(execution, UUID1), 1))
    keep = [kiwi.call("TestExecution.add_comment", execution, corrected) for _ in range(2)]
    kiwi.writes.clear()

    preview = _backup_run(dry_run=True)
    assert "Stale comments to delete (replacement already stored) (2)" in preview
    assert preview.endswith("Run again with dry_run=false after the user agrees.")
    assert not kiwi.writes
    assert "Stale comments deleted (2)" in _backup_run()
    assert kiwi.db["ExecutionComment"] == keep
    assert kiwi.writes == [("TestExecution.remove_comment", (execution, row["id"])) for row in (raw, partial)]


def test_repair_does_not_treat_incomparable_comments_as_stale(run_tool, run_images):
    kiwi, source, items = run_tool
    links = [UUID1, UUID2, UUID3]
    details = items[0]["result"]["details"] = "\n".join(_image_details(uuid) for uuid in links)
    _old_backup(kiwi, source, items)
    first, = kiwi.db["ExecutionComment"]
    execution = first["execution"]
    for uuid in links:
        kiwi.call("TestExecution.add_attachment", execution, f"img-{uuid}.png", PNG.data)
    first["comment"] = details.replace(f"/files/{UUID1}", _attachment_path(execution, UUID1))
    other = details.replace(f"/files/{UUID2}", _attachment_path(execution, UUID2))
    other = other.replace(f"/files/{UUID3}", _attachment_path(execution, UUID3))
    kiwi.call("TestExecution.add_comment", execution, other)
    kiwi.writes.clear()

    preview = _backup_run(dry_run=True)
    assert "Comments to replace" in preview and "Stale comments to delete" not in preview
    assert "Stale comments deleted (2)" in _backup_run()
    assert [method for method, _ in kiwi.writes] == [
        "TestExecution.add_comment", "TestExecution.remove_comment", "TestExecution.remove_comment",
    ]


def test_repair_cleans_up_interrupted_replacement_when_more_files_become_available(run_tool, run_images):
    kiwi, source, items = run_tool
    details = items[0]["result"]["details"] = _image_details() + "\n" + _image_details(UUID2)
    _old_backup(kiwi, source, items)
    raw, = kiwi.db["ExecutionComment"]
    execution = raw["execution"]
    kiwi.call("TestExecution.add_attachment", execution, f"img-{UUID1}.png", PNG.data)
    partial = kiwi.call("TestExecution.add_comment", execution, details.replace(f"/files/{UUID1}", _attachment_path(execution, UUID1)))
    kiwi.writes.clear()

    assert "Comments still to repair" in _backup_run()
    assert kiwi.db["ExecutionComment"] == [partial]
    assert [method for method, _ in kiwi.writes] == ["TestExecution.add_attachment", "TestExecution.remove_comment"]
    assert "Replacement comments stored (1)" in _backup_run()
    assert "No further action needed." in _backup_run()


def test_failed_deletion_pauses_replacements_but_uploads_continue(run_tool, run_images):
    kiwi, source, items = run_tool
    kiwi.db["TestCase"].append({**kiwi.db["TestCase"][0], "id": 8, "tag": "DEMO-8"})
    items[0]["result"]["details"] = _image_details()
    items.append({"testCase": {"key": "DEMO-8"}, "result": {"status": {"name": "Passed"}, "details": _image_details(UUID2)}})
    _old_backup(kiwi, source, items)
    first, second = deepcopy(kiwi.db["ExecutionComment"])
    kiwi.denied.add("TestExecution.remove_comment")

    text = _backup_run()
    assert "deletion failed" in text and "Further replacements paused" in text and "DEMO-8" in text
    assert len(kiwi.db["ExecutionAttachment"]) == 2
    assert sum(method == "TestExecution.add_comment" for method, _ in kiwi.writes) == 1
    assert len(kiwi.db["ExecutionComment"]) == 3

    kiwi.denied.clear()
    kiwi.writes.clear()
    assert "Stale comments deleted (2)" in _backup_run()
    assert kiwi.writes[0] == ("TestExecution.remove_comment", (first["execution"], first["id"]))
    assert sum(method == "TestExecution.add_comment" for method, _ in kiwi.writes) == 1
    assert kiwi.writes[-1] == ("TestExecution.remove_comment", (second["execution"], second["id"]))


def test_repair_skips_missing_ambiguous_and_unexecuted_cases(run_tool, run_images):
    kiwi, source, items = run_tool
    items[0]["result"]["details"] = _image_details()
    _old_backup(kiwi, source, items)
    for key in ("AMBIGUOUS", "AMBIGUOUS", "UNEXECUTED"):
        kiwi.db["TestCase"].append({**kiwi.db["TestCase"][0], "id": 6 + len(kiwi.db["TestCase"]), "tag": key})
    for key in ("MISSING", "AMBIGUOUS", "UNEXECUTED"):
        items.append({"testCase": {"key": key}, "result": {"details": _image_details(UUID2)}})
    items.append({"testCase": {"key": "IGNORED"}, "result": {"details": "No file"}})

    report = _backup_run()
    assert "MISSING: case key is missing" in report
    assert "AMBIGUOUS: case key is ambiguous" in report
    assert "UNEXECUTED: no execution in this run" in report
    assert "IGNORED" not in report and "Files uploaded (1)" in report
    assert all(method != "TestExecution.create" for method, _ in kiwi.writes)


@pytest.mark.parametrize("interrupt", [True, False])
def test_failed_image_keeps_original_link_and_can_be_retried(run_tool, run_images, monkeypatch, interrupt):
    kiwi, _, items = run_tool
    _, downloads = run_images
    details = items[0]["result"]["details"] = _image_details() + "\n" + _image_details(UUID2)
    dispatch = kiwi._dispatch

    def reject_png(method, *args):
        if method == "TestExecution.add_attachment" and UUID2 in args[1]:
            raise KiwiError("['Upload a valid image. synthetic-password']")
        return dispatch(method, *args)

    with monkeypatch.context() as patch:
        patch.setattr(kiwi, "_dispatch", reject_png)
        if interrupt:
            kiwi.fail_after = "TestExecution.add_comment"
            with pytest.raises(KiwiError, match="TestExecution.add_comment failed"):
                _backup_run()
        else:
            report = _backup_run()
            assert f"{CASE_KEY} file {UUID2}" in report and "['Upload a valid image. [redacted]']" in report
            assert "synthetic-password" not in report
    execution = kiwi.db["TestExecution"][0]["id"]
    expected_partial = details.replace(f"/files/{UUID1}", _attachment_path(execution, UUID1))
    assert kiwi.db["ExecutionComment"][0]["comment"] == expected_partial
    assert kiwi.db["TestRun"][0]["notes"].endswith(INCOMPLETE) == interrupt
    kiwi.writes.clear()

    assert ("resumed" if interrupt else "repaired") in _backup_run()
    assert downloads == [UUID1, UUID2, UUID2]
    comment, = kiwi.db["ExecutionComment"]
    assert comment["comment"] == expected_partial.replace(f"/files/{UUID2}", _attachment_path(execution, UUID2))
    assert all(method != "TestExecution.create" for method, _ in kiwi.writes)


def test_fully_rewritten_comment_is_not_added_again_on_resume(run_tool, run_images):
    kiwi, _, items = run_tool
    _, downloads = run_images
    items[0]["result"]["details"] = _image_details()
    kiwi.fail_after = "TestExecution.add_comment"
    with pytest.raises(KiwiError, match="TestExecution.add_comment failed"):
        _backup_run()
    kiwi.writes.clear()
    assert "resumed" in _backup_run()
    assert [method for method, _ in kiwi.writes] == ["TestRun.update"]
    assert downloads == [UUID1]


def test_unconfirmed_upload_and_size_mismatch_keep_source_links(run_tool, run_images, monkeypatch):
    kiwi, _, items = run_tool
    metadata, downloads = run_images
    metadata[UUID2]["sizeInBytes"] = 2
    del metadata[UUID3]
    details = "\n".join(_image_details(uuid) for uuid in (UUID1, UUID2, UUID3))
    items[0]["result"]["details"] = details
    dispatch = kiwi._dispatch

    def miss_attachment(method, *args):
        return [] if method == "TestExecution.list_attachments" else dispatch(method, *args)

    monkeypatch.setattr(kiwi, "_dispatch", miss_attachment)
    report = _backup_run()
    assert f"{UUID1}: Upload was not confirmed" in report
    assert f"{UUID2}: size mismatch (expected 2 bytes, got 3)" in report
    assert f"{UUID3}: metadata missing" in report
    assert downloads == [UUID1, UUID2]
    assert kiwi.db["ExecutionComment"][0]["comment"] == details
    assert not kiwi.db["TestRun"][0]["notes"].endswith(INCOMPLETE)


def test_file_metadata_batched_errors_and_silent_omissions(monkeypatch):
    uuids = [f"{i:08x}-a2ce-85d6-f5b3-b3c8476ec68d" for i in range(201)]
    batches = []

    class Session:
        async def call(self, method, *, fileUuids):
            assert method == "list_files_metadata"
            batches.append(fileUuids)
            if len(batches) == 2:
                raise zebrunner.ZebrunnerError("metadata unavailable")
            return {"items": [{"uuid": fileUuids[0].upper(), **PNG_METADATA}]}

    @asynccontextmanager
    async def connect(*args):
        yield Session()

    monkeypatch.setattr(zebrunner, "open_session", connect)
    result = asyncio.run(fetch_file_metadata(parse_url(URL).base, "shared", "token", [*uuids, uuids[0], "bad"]))
    assert list(map(len, batches)) == [100, 100, 1]
    assert uuids[0] in result and uuids[1] not in result and uuids[-1] in result
    assert result[uuids[100]] == {"error": "metadata unavailable"}


def test_files_count_toward_background_threshold(monkeypatch, run_tool, run_images):
    from kaspin_kiwi_mcp.test_case.backup.tools import get_import_status

    _, _, items = run_tool
    items[0]["result"]["details"] = _image_details()
    monkeypatch.setattr(tools, "BACKGROUND_FROM", 1)

    async def scenario():
        result = await tools.import_test_run_from_zebrunner(None, URL, False)
        assert "running in the background as job" in result
        job_id = result.split(" as job ", 1)[1].split()[0]
        while True:
            status = await get_import_status(None, job_id)
            if not status.startswith("running"):
                return status
            await asyncio.sleep(0.001)

    assert "Files uploaded (1)" in asyncio.run(asyncio.wait_for(scenario(), 5))
