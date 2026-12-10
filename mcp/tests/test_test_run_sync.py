import asyncio
import json
import socket
import time
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from threading import Event, Thread

import httpx
import pytest

from kaspin_kiwi_mcp import server
from kaspin_kiwi_mcp.core import config, zebrunner
from kaspin_kiwi_mcp.core.kiwi import KiwiError
from kaspin_kiwi_mcp.test_case.backup.tools import get_import_status
from kaspin_kiwi_mcp.test_run.backup import tools as backup
from kaspin_kiwi_mcp.test_run.backup.importer import INCOMPLETE, MARKER
from kaspin_kiwi_mcp.test_run.backup.zebrunner import fetch_run
from kaspin_kiwi_mcp.test_run.sync import tools
from test_test_run import FakeRunKiwi, PNG, PNG_METADATA, URL, UUID1, UUID2

BASE = "https://sample.zebrunner.com"


class FakeSyncKiwi(FakeRunKiwi):
    def __init__(self):
        super().__init__()
        self.db["TestCase"].clear()
        self.db["TestExecutionStatus"].append({"id": 8, "name": "FAILED"})

    def _dispatch(self, method, *args):
        if method == "Tag.filter":
            self.reads.append((method, args[0]))
            return [{"name": case["tag"], "case": case["id"]} for case in self.db["TestCase"]
                    if case["tag"] and args[0]["case__category__product"] == case["category__product"]]
        if method == "TestExecution.update":
            execution_id, values = args
            row = next(row for row in self.db["TestExecution"] if row["id"] == execution_id)
            self.writes.append((method, args))
            if status := values.get("status"):
                assert values.get("tested_by") == values.get("assignee") in (11, "admin")
                assert values["build"] == row["build"]
                row["status__name"] = self.status_name(status)
            row.update(values)
            if self.fail_after == (method, bool(values.get("status"))):
                self.fail_after = None
                raise RuntimeError("simulated lost RPC reply")
            return row
        if method == "TestExecution.remove":
            query, = args
            assert set(query) == {"pk", "run"} and all(type(value) is int and value > 0 for value in query.values())
            self.writes.append((method, args))
            self.db["TestExecution"][:] = [row for row in self.db["TestExecution"]
                                          if (row["id"], row["run"]) != (query["pk"], query["run"])]
            if self.fail_after == method:
                self.fail_after = None
                raise RuntimeError("simulated lost RPC reply")
            return None
        if method == "TestExecution.create":
            rows = self.db["TestExecution"]
            before = len(rows)
            try:
                return super()._dispatch(method, args[0])
            finally:
                if len(rows) > before:
                    rows[-1].update(start_date=None, stop_date=None, assignee__username="admin",
                                    tested_by__username="admin")
        return super()._dispatch(method, *args)

    def status_name(self, status_id):
        return next(s["name"] for s in self.db["TestExecutionStatus"] if s["id"] == status_id)

    def case(self, case_id, key):
        self.db["TestCase"].append({"id": case_id, "tag": key, "category__product": 1,
                                    "case_status__name": "DISABLED", "plans": [4], "latest_history": 92})

    def run(self, source_id=395, notes=None):
        run_id = len(self.db["TestRun"]) + 1
        self.db["TestRun"].append({"id": run_id, "summary": "Run", "build": 3, "plan": 4,
                                   "plan__product": 1, "notes": notes if notes is not None else
                                   f"{MARKER}{BASE}/projects/DEMO/test-runs/{source_id}"})
        return run_id

    def execution(self, case_id, status=7, run=1, **fields):
        execution_id = len(self.db["TestExecution"]) + 10
        user = 11 if status != 7 else None
        self.db["TestExecution"].append({
            "id": execution_id, "case": case_id, "run": run, "sortkey": execution_id * 10,
            "status": status, "status__name": self.status_name(status), "build": 3,
            "start_date": None, "stop_date": None, "assignee": user, "tested_by": user,
            "assignee__username": "admin" if user else None, "tested_by__username": "admin" if user else None,
            **fields,
        })
        return execution_id


def item(key, status="Untested", **result):
    return {"testCase": {"key": key}, "result": {"status": {"name": status}, **result}}


@pytest.fixture
def setup_sync(monkeypatch):
    kiwi = FakeSyncKiwi().login()
    source = {"title": "Run"}
    items = []
    downloads = []
    for name, value in {
        "ZEBRUNNER_URL": BASE, "ZEBRUNNER_USERNAME": "shared", "ZEBRUNNER_API_TOKEN": "fake-token",
        "KIWI_USERNAME": "qa", "KIWI_PASSWORD": "fake-password", "KIWI_TEST_RUN_USER": "11",
    }.items():
        monkeypatch.setenv(name, value)

    async def login(_):
        return kiwi

    async def fetch(*args, require_complete):
        assert require_complete
        return source, items

    async def metadata(*_args):
        return {UUID1: PNG_METADATA, UUID2: PNG_METADATA}

    async def image(_base, _username, _token, uuid):
        downloads.append(uuid)
        return PNG

    monkeypatch.setattr(tools, "_login", login)
    monkeypatch.setattr(backup.zebrunner, "fetch_run", fetch)
    monkeypatch.setattr(backup.zebrunner, "fetch_file_metadata", metadata)
    monkeypatch.setattr(tools, "fetch_image", image)
    return kiwi, source, items, downloads


def sync(dry_run=True, remove_missing=False):
    return asyncio.run(tools.sync_test_run_from_zebrunner(None, URL, dry_run, remove_missing))


def test_tool_schemas():
    registered = {t.name: t.inputSchema for t in asyncio.run(server.mcp.list_tools())}
    schema = registered["sync_test_run_from_zebrunner"]
    assert set(schema["properties"]) == {"url", "dry_run", "remove_missing"}
    assert schema["required"] == ["url"]
    assert schema["properties"]["dry_run"]["default"] is True
    assert schema["properties"]["remove_missing"]["default"] is False
    assert registered["list_test_run_changes"]["required"] == ["project"]


@pytest.mark.parametrize("incomplete", [False, True])
def test_no_writes_for_missing_marker_or_incomplete_import(setup_sync, incomplete):
    kiwi, _, items, _ = setup_sync
    kiwi.run(notes=f"{MARKER}{URL}\n{INCOMPLETE}" if incomplete else f"See {URL}")
    items.append(item("DEMO-1", "Passed", details="new"))
    report = sync(False, True)
    assert ("Finish the incomplete import" if incomplete else "Import this run first") in report
    assert "import_test_run_from_zebrunner" in report and not kiwi.writes


def test_preview_and_sync_cover_mixed_results_and_preserve_existing_comments(setup_sync):
    kiwi, source, items, downloads = setup_sync
    kiwi.run()
    for n in range(1, 13):
        kiwi.case(n, f"DEMO-{n}")
    kiwi.case(21, "DEMO-7")  # ambiguous
    kiwi.case(22, None)
    kiwi.execution(1)
    same = kiwi.execution(2, 6)
    manual = kiwi.execution(3, 6, stop_date="now")
    kiwi.execution(4, 6, tested_by=55)
    kiwi.execution(5, 6, start_date="now")
    kiwi.execution(6)
    kiwi.execution(6)
    kiwi.execution(7)
    kiwi.execution(21)
    kiwi.execution(8, 6)
    kiwi.execution(9, 6, assignee=55)
    kiwi.execution(10, 6, tested_by=None)
    kiwi.execution(22)
    kiwi.execution(11, 6)  # agrees with source
    source.update(title="New title", milestone={"name": "Sprint"})
    details = f"Screen: ![](/files/{UUID1})"
    kiwi.call("TestExecution.add_comment", same, f"  Screen: ![](/uploads/{same}/img-{UUID1}.png) ")
    kiwi.call("TestExecution.add_attachment", same, f"img-{UUID1}.png", PNG.data)
    kiwi.call("TestExecution.add_comment", manual, "old hand comment")
    kiwi.writes.clear()
    items.extend([
        item("DEMO-1", "Passed", details="new comment", attachments=[{"fileUuid": UUID2}]),
        item("DEMO-2", "Passed", details=details),
        item("DEMO-3", details="new comment", attachments=[{"fileUuid": UUID2}]),
        item("DEMO-4", "Passed"), item("DEMO-5", "Passed"),
        item("DEMO-6"), item("DEMO-7"), item("DEMO-8"), item("DEMO-8"),
        item("DEMO-11", "Passed"), item("DEMO-12", "Failed"), item("DEMO-99"),
    ])
    before = deepcopy(kiwi.db)
    preview = sync(remove_missing=True)
    for detail in (
        "DEMO-1: IDLE -> PASSED", "DEMO-1: new comment", "DEMO-3: skipped, edited in Kiwi",
        "DEMO-6: skipped, multiple executions", "DEMO-7: skipped, case key ambiguous",
        "DEMO-8: skipped, repeated", "DEMO-12: new execution FAILED", "Import the case first",
        "Milestone = Sprint", "Title differs", "has no DEMO case key tag",
    ):
        assert detail in preview
    assert "DEMO-2:" not in preview and "DEMO-4:" not in preview and "DEMO-5:" not in preview
    assert not kiwi.writes and not downloads and before == kiwi.db
    assert "sync complete" in sync(False, True)
    assert downloads == [UUID2]
    assert not any(method == "TestExecution.remove" for method, _ in kiwi.writes)
    assert kiwi.db["TestRun"] == before["TestRun"]
    assert len(kiwi.db["ExecutionComment"]) == 3
    assert "No changes to apply." in sync()


@pytest.mark.parametrize("status,notice", [
    ("Surprise", "Unknown Zebrunner execution statuses"),
    ("Blocked", "Missing Kiwi execution statuses"),
])
def test_invalid_status_anywhere_blocks_whole_sync(setup_sync, status, notice):
    kiwi, source, items, _ = setup_sync
    kiwi.run()
    kiwi.case(1, "DEMO-1")
    kiwi.execution(1)
    source["environment"] = {"name": "Environment"}
    items.extend([item("DEMO-1", "Passed"), item("DEMO-999", status)])
    assert notice in sync(False, True)
    assert not kiwi.writes


@pytest.mark.parametrize("blank", [False, True])
def test_removal_disabled_for_empty_or_blank_keys(setup_sync, blank):
    kiwi, _, items, _ = setup_sync
    kiwi.run()
    kiwi.case(1, "DEMO-1")
    kiwi.execution(1)
    if blank:
        items.append(item("  "))
    report = sync(False, True)
    assert "Removal disabled" in report
    assert "absent from Zebrunner, Zebrunner run is empty or has a blank case key" in report
    assert not kiwi.writes


@pytest.mark.parametrize("dry_run", [True, False])
def test_removal_candidates_are_reported_as_kept_by_default(setup_sync, dry_run):
    kiwi, _, items, _ = setup_sync
    kiwi.run()
    for n in (1, 2):
        kiwi.case(n, f"DEMO-{n}")
        kiwi.execution(n)
    items.append(item("DEMO-1"))
    report = sync(dry_run)
    assert "Removal candidates (permanent) (1)" in report
    assert "Removal candidates are kept. Permanent removal requires remove_missing=true and dry_run=false." in report
    assert not kiwi.writes


def test_failed_inline_file_write_explains_comment_link_repair(setup_sync, monkeypatch):
    kiwi, _, items, _ = setup_sync
    kiwi.run()
    kiwi.case(1, "DEMO-1")
    kiwi.execution(1)
    details = f"Screenshot: ![](/files/{UUID1})"
    items.append(item("DEMO-1", details=details))

    async def fail(*_args):
        raise zebrunner.ZebrunnerError("download failed")

    with monkeypatch.context() as patch:
        patch.setattr(tools, "fetch_image", fail)
        report = sync(False)
    assert "download failed" in report
    assert "After the file is attached, use import_test_run_from_zebrunner with the same URL" in report
    assert [row["comment"] for row in kiwi.db["ExecutionComment"]] == [details]
    assert "Files uploaded (1)" in sync(False)
    assert [row["comment"] for row in kiwi.db["ExecutionComment"]] == [details]


def test_rechecks_ownership_before_status_writes_and_removal(setup_sync, monkeypatch):
    kiwi, source, items, _ = setup_sync
    kiwi.run()
    kiwi.case(1, "DEMO-1")
    kiwi.case(2, "DEMO-2")
    kiwi.execution(1)
    kiwi.execution(2)
    source["environment"] = {"name": "Stage"}
    items.append(item("DEMO-1", "Passed"))
    dispatch = kiwi._dispatch

    def edit_after_comparison(method, *args):
        if method == "TestRun.add_property":
            for row in kiwi.db["TestExecution"]:
                row["stop_date"] = "2026-10-29 13:04:00"
        return dispatch(method, *args)

    monkeypatch.setattr(kiwi, "_dispatch", edit_after_comparison)
    report = sync(False, True)
    assert "Hand-edited skips (2)" in report
    assert [method for method, _ in kiwi.writes] == ["TestRun.add_property"]


@pytest.mark.parametrize("point", [
    ("TestExecution.update", True), ("TestExecution.update", False), "TestExecution.create",
    "TestExecution.add_comment", "TestExecution.add_attachment", "TestRun.add_property", "TestExecution.remove",
])
def test_retry_after_lost_write_finishes_without_duplicates(setup_sync, point):
    kiwi, source, items, _ = setup_sync
    kiwi.run()
    for n in range(1, 4):
        kiwi.case(n, f"DEMO-{n}")
    row_id = kiwi.execution(1, 6)
    kiwi.execution(3)
    source["environment"] = {"name": "Stage"}
    items[:] = [item("DEMO-1", details="new", attachments=[{"fileUuid": UUID1}]), item("DEMO-2")]
    kiwi.fail_after = point
    assert "sync incomplete" in sync(False, True)
    assert "sync complete" in sync(False, True)
    assert "No changes to apply." in sync(remove_missing=True)
    assert len(kiwi.db["TestExecution"]) == 2
    assert len(kiwi.db["ExecutionAttachment"]) == len(kiwi.db["ExecutionComment"]) == len(kiwi.db["RunProperty"]) == 1
    updated = next(row for row in kiwi.db["TestExecution"] if row["id"] == row_id)
    assert updated["assignee"] is None and updated["tested_by"] is None


def test_report_does_not_truncate_skips_failures_or_removal_candidates(setup_sync):
    kiwi, _, items, _ = setup_sync
    kiwi.run()
    for n in range(1, 70):
        kiwi.case(n, f"DEMO-{n}")
        if n <= 50:
            kiwi.execution(n, stop_date="edited" if n <= 17 else None)
        if n <= 35:
            items.append(item(f"DEMO-{n}", "Passed"))
        if n <= 17:
            kiwi.case(n + 100, f"DEMO-{n + 100}")
            kiwi.execution(n + 100)
    assert len(items) > tools.BACKGROUND_FROM
    report = asyncio.run(_job(tools.sync_test_run_from_zebrunner(None, URL, True, True)))
    assert "... and 3 more" in report
    assert all(f"DEMO-{n}: skipped, edited in Kiwi" in report for n in range(1, 18))
    assert all(f"DEMO-{n}: execution" in report for n in range(101, 118))
    kiwi.denied.add("TestExecution.update")
    report = asyncio.run(_job(tools.sync_test_run_from_zebrunner(None, URL, False)))
    assert "Failures (18)" in report and "DEMO-35: TestExecution.update" in report


async def _job(tool_call):
    queued = await tool_call
    job_id = queued.split(" as job ", 1)[1].split()[0].rstrip(".")
    while True:
        result = await get_import_status(None, job_id)
        if not result.startswith("running"):
            return result
        await asyncio.sleep(0.005)


def test_sync_shares_reservation_with_import_and_other_syncs(setup_sync, monkeypatch):
    kiwi, _, items, _ = setup_sync
    kiwi.run()
    kiwi.case(1, "DEMO-1")
    items.append(item("DEMO-1", "Passed"))
    entered, finished, release = Event(), Event(), Event()
    original = tools.syncer.sync_run

    def hold(*args):
        entered.set()
        try:
            assert release.wait(5)
            return original(*args)
        finally:
            finished.set()

    monkeypatch.setattr(tools.syncer, "sync_run", hold)

    async def scenario():
        task = asyncio.create_task(tools.sync_test_run_from_zebrunner(None, URL, False))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert "already in progress" in await backup.import_test_run_from_zebrunner(None, URL, False)
            assert "already in progress" in await tools.sync_test_run_from_zebrunner(None, URL)
        finally:
            release.set()
            assert await asyncio.to_thread(finished.wait, 5)
        assert "No changes to apply." in await tools.sync_test_run_from_zebrunner(None, URL)

    asyncio.run(scenario())


def test_sync_cannot_enter_while_import_is_fetching(setup_sync, monkeypatch):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def fetch(*args):
            entered.set()
            await release.wait()
            raise zebrunner.ZebrunnerError("synthetic read failure")

        monkeypatch.setattr(backup.zebrunner, "fetch_run", fetch)
        task = asyncio.create_task(backup.import_test_run_from_zebrunner(None, URL))
        await entered.wait()
        try:
            assert "already in progress" in await tools.sync_test_run_from_zebrunner(None, URL, False)
        finally:
            release.set()
            with pytest.raises(zebrunner.ZebrunnerError, match="synthetic read failure"):
                await task

    asyncio.run(scenario())


def test_sync_rejects_pagination_and_disallowed_host_before_login(setup_sync, monkeypatch):
    monkeypatch.setattr(backup.zebrunner, "fetch_run", fetch_run)

    class Session:
        async def call(self, method, **args):
            if method == "get_test_run":
                return {"data": {"title": "Run"}}
            assert method == "list_test_run_test_cases" and args == {"projectKey": "DEMO", "testRunId": 395}
            return {"items": [], "_meta": {"nextPageToken": "next"}}

    @asynccontextmanager
    async def connect(*_args):
        yield Session()

    monkeypatch.setattr(zebrunner, "open_session", connect)
    monkeypatch.setattr(tools, "_login", lambda _: pytest.fail("Kiwi login after incomplete source read"))
    with pytest.raises(config.ConfigError, match="allowed as Zebrunner host"):
        asyncio.run(tools.sync_test_run_from_zebrunner(None, URL.replace("sample", "wrong"), False, True))
    with pytest.raises(zebrunner.ZebrunnerError, match="next-page token"):
        sync(False, True)


def test_project_report_pages_compares_case_statuses_and_retries(setup_sync, monkeypatch):
    kiwi, _, _, _ = setup_sync
    for n in range(1, 7):
        kiwi.case(n, f"DEMO-{n}")
    kiwi.run(1)
    kiwi.run(2, f"{MARKER}{BASE}/projects/DEMO/test-runs/2\n{INCOMPLETE}")
    kiwi.run(3)
    kiwi.run(99, "Unmarked Kiwi run")
    large_run = kiwi.run(7)
    kiwi.execution(1, 6, run=1)
    kiwi.execution(2, 8, run=1)
    kiwi.execution(3, 6, run=1, stop_date="manual")
    kiwi.execution(4, run=1)
    kiwi.execution(5, run=3, tested_by=55)
    attempts, pages = Counter(), []
    results = {
        1: [item("DEMO-1", "Failed"), item("DEMO-2", "Passed"), item("DEMO-3"), item("DEMO-6")],
        3: [item("DEMO-5")], 4: [item("DEMO-1")], 6: [item("DEMO-1", "Passed")],
    }
    results[7] = []
    for n in range(874):
        key = f"DEMO-{n + 100}"
        kiwi.case(n + 100, key)
        kiwi.execution(n + 100, run=large_run)
        results[7].append(item(key, "Passed" if n == 873 else "Untested"))

    class Session(zebrunner._Session):
        async def call(self, tool, **args):
            assert args["projectKey"] == "DEMO"
            if tool == "list_test_runs":
                assert args["maxPageSize"] == 100
                page = args.get("pageToken")
                pages.append(page)
                ids = range(1, 4) if page is None else range(4, 8)
                entries = [{"id": i, "title": f"Run {i}"} for i in ids]
                return {"items": entries, "_meta": {"nextPageToken": "next" if page is None else None}}
            assert tool == "list_test_run_test_cases"
            run_id = args["testRunId"]
            attempts[run_id] += 1
            if run_id == 5 or (run_id == 4 and attempts[run_id] == 1):
                raise zebrunner.ZebrunnerError("failed with fake-token and fake-password")
            return {"items": results[run_id]}

    @asynccontextmanager
    async def connect(*_args):
        yield Session(None)

    monkeypatch.setattr(zebrunner, "open_session", connect)
    report = asyncio.run(_job(tools.list_test_run_changes(None, " demo ")))
    assert pages == [None, "next"] and attempts == {1: 1, 3: 1, 4: 2, 5: 2, 6: 1, 7: 1}
    assert "#1 Run 1: 2 status changes, 1 new cases, 1 cases gone, 1 hand-edited rows | Untested 2" in report
    assert "#2 Run 2: incomplete import" in report
    assert "Unchanged runs: 1" in report and "#3" not in report
    assert "#4 Run 4: not in Kiwi yet | Untested 1" in report
    assert "#5 Run 5: Zebrunner run unreadable after retry" in report
    assert "#6 Run 6: not in Kiwi yet | Untested 0" in report
    assert "#7 Run 7: 1 status changes, 0 new cases, 0 cases gone, 0 hand-edited rows | Untested 873" in report
    assert "Comment/screenshot-only changes are not detected" in report
    assert "[redacted]" in report and "fake-token" not in report and "fake-password" not in report
    assert not kiwi.writes


@contextmanager
def _loopback_server(app):
    import uvicorn

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        http_server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="error"))
        thread = Thread(target=http_server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while thread.is_alive() and not http_server.started and time.monotonic() < deadline:
                time.sleep(0.01)
            assert http_server.started
            yield f"http://{host}:{port}"
        finally:
            http_server.should_exit = True
            thread.join(timeout=5)


@pytest.mark.parametrize("transport_kind", ["asgi", "loopback"])
@pytest.mark.parametrize("target", ["second-run", "second-page"])
@pytest.mark.parametrize("failure_count", [1, 2])
def test_project_report_http_timeouts(setup_sync, monkeypatch, transport_kind, target, failure_count):
    from mcp.server.fastmcp import FastMCP

    kiwi, _, _, _ = setup_sync
    kiwi.case(1, "DEMO-1")
    kiwi.execution(1, run=kiwi.run(1))
    fake = FastMCP("fake-zebrunner", stateless_http=True, json_response=True, streamable_http_path="/api/mcp")
    received = []

    @fake.tool()
    def list_test_runs(projectKey: str, maxPageSize: int, pageToken: str = "") -> str:
        assert projectKey == "DEMO" and maxPageSize == 100
        ids = [2, 3] if pageToken else [1]
        return json.dumps({"items": [{"id": n, "title": f"Run {n}"} for n in ids],
                           "_meta": {} if pageToken else {"nextPageToken": "next"}})

    @fake.tool()
    def list_test_run_test_cases(projectKey: str, testRunId: int) -> str:
        assert projectKey == "DEMO"
        received.append(testRunId)
        return json.dumps({"items": [item("DEMO-1")]})

    app = fake.streamable_http_app()
    attempts = []
    sessions = 0
    injected = 0
    original_client = zebrunner.streamablehttp_client

    class TimeoutTransport(httpx.AsyncBaseTransport):
        def __init__(self, downstream, session):
            self.downstream = downstream
            self.session = session

        async def handle_async_request(self, request):
            nonlocal injected
            if request.method == "POST":
                payload = json.loads(request.content)
                if payload["method"] == "tools/call":
                    params = payload["params"]
                    args = params["arguments"]
                    name = params["name"]
                    attempt = args.get("pageToken", "") if name == "list_test_runs" else args["testRunId"]
                    attempts.append((name, attempt, self.session))
                    failing = ("list_test_run_test_cases", 2) if target == "second-run" else ("list_test_runs", "next")
                    if (name, attempt) == failing and injected < failure_count:
                        injected += 1
                        raise httpx.ConnectTimeout("injected connect timeout", request=request)
            return await self.downstream.handle_async_request(request)

        async def aclose(self):
            await self.downstream.aclose()

    def streamable_client(url, **kwargs):
        assert url == base + "/api/mcp"

        def client_factory(**options):
            nonlocal sessions
            sessions += 1
            downstream = (httpx.AsyncHTTPTransport(trust_env=False) if transport_kind == "loopback"
                          else httpx.ASGITransport(app=app))
            return httpx.AsyncClient(transport=TimeoutTransport(downstream, sessions), trust_env=False, **options)

        return original_client(url, httpx_client_factory=client_factory, **kwargs)

    def report_from(base_url):
        monkeypatch.setenv("ZEBRUNNER_URL", base_url)
        return asyncio.run(asyncio.wait_for(_job(tools.list_test_run_changes(None, "DEMO")), 10))

    monkeypatch.setattr(zebrunner, "streamablehttp_client", streamable_client)
    if transport_kind == "loopback":
        with _loopback_server(app) as base:
            report = report_from(base)
    else:
        # Start FastMCP's ASGI lifespan in the same event loop as the job worker.
        list_changes = tools.project_report.list_changes

        async def with_lifespan(*args):
            async with fake.session_manager.run():
                return await list_changes(*args)

        monkeypatch.setattr(tools.project_report, "list_changes", with_lifespan)
        base = "http://127.0.0.1:1"
        report = report_from(base)

    assert injected == failure_count
    if target == "second-page":
        pages = [(value, session) for name, value, session in attempts if name == "list_test_runs"]
        assert [value for value, _ in pages] == ["", "next", "", "next"]
        assert pages[0][1] == pages[1][1] != pages[2][1] == pages[3][1]
        if failure_count == 2:
            assert report.startswith("FAILED: Zebrunner run list unreadable after retry (injected connect timeout)")
            assert not received
            return
    else:
        reads = [(value, session) for name, value, session in attempts if name == "list_test_run_test_cases"]
        assert [value for value, _ in reads] == [1, 2, 2, 3]
        assert len({session for _, session in reads}) == len(reads)
    assert report.startswith("done\nRun changes | DEMO | 3/3 runs checked")
    assert "Unchanged runs: 1" in report
    if target == "second-run" and failure_count == 2:
        assert "#2 Run 2: Zebrunner run unreadable after retry (injected connect timeout)" in report
        assert received == [1, 3]
    else:
        assert "#2 Run 2: not in Kiwi yet | Untested 1" in report
        assert received == [1, 2, 3]
    assert "#3 Run 3: not in Kiwi yet | Untested 1" in report
