import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from threading import Event

import httpx
import pytest

from kaspin_kiwi_mcp import server
from kaspin_kiwi_mcp.core import config, zebrunner
from kaspin_kiwi_mcp.core.kiwi import KiwiError
from kaspin_kiwi_mcp.test_case.backup import zebrunner as case_zebrunner
from kaspin_kiwi_mcp.test_run.backup import tools
from kaspin_kiwi_mcp.test_run.backup.importer import INCOMPLETE, MARKER, _start_date, import_run, new_report
from kaspin_kiwi_mcp.test_run.backup.zebrunner import fetch_run, parse_url
from test_offline import FakeKiwi

SPECIAL = """ " ' & < > &amp; """
CASE_KEY = "DEMO" + SPECIAL.rstrip()
URL = "https://sample.zebrunner.com/projects/DEMO/test-runs/395"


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
            TestRun=[], RunProperty=[], ExecutionComment=[],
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
            return [c for c in self.db["ExecutionComment"] if c["execution"] == args[0]]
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
            execution, comment = args
            result = {"execution": execution, "comment": comment}
            self.db["ExecutionComment"].append(result)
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
