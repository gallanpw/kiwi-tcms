import asyncio
import json
import re
import time
from collections import Counter
from contextlib import asynccontextmanager
from copy import deepcopy
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from mcp.types import TextContent

from kaspin_kiwi_mcp import server
from kaspin_kiwi_mcp.core import config, jobs, zebrunner
from kaspin_kiwi_mcp.core.kiwi import KiwiClient
from kaspin_kiwi_mcp.coverage import report, source, tools
from kaspin_kiwi_mcp.test_case.backup.tools import get_import_status
from kaspin_kiwi_mcp.test_case.backup.zebrunner import build_tree, to_pivot_case
from kaspin_kiwi_mcp.test_case.common.importer import import_pivot
from kaspin_kiwi_mcp.test_run.backup.importer import INCOMPLETE, MARKER
from test_offline import FakeKiwi, _Ctx, _zcase

BASE = "https://example.zebrunner.com"
PROJECT = "KPWEB"
SPECIAL = """Quotes " ' & < > &amp;   """
PASSWORD = "sample & pass"
TOKEN = "sample & token"
FOOTER = "Data Zebrunner: diambil baru saja. refresh=true untuk ambil ulang. Data Kiwi dibaca langsung."


def _suite(sid, title, parent=None, position=0):
    return {"id": sid, "title": title, "parentSuiteId": parent, "relativePosition": position}


def _ctx(owner="qa", password=PASSWORD, user="zeb-user", token=TOKEN):
    return _Ctx({
        "x-kiwi-username": owner, "x-kiwi-password": password,
        "x-zebrunner-username": user, "x-zebrunner-api-token": token,
    })


class CoverageKiwi(FakeKiwi):
    def __init__(self):
        super().__init__()
        self.db["TestRun"] = []
        self.logins = []

    def _dispatch(self, method, *args):
        if method == "Auth.login":
            self.logins.append(args[0])
            if args[1] != PASSWORD:
                raise PermissionError(f"Invalid password {args[1]}")
        if method == "TestRun.filter":
            query = args[0]
            self.reads.append((method, query))
            plans = {p["id"] for p in self.db["TestPlan"] if p["product"] == query["plan__product"]}
            return [r for r in self.db["TestRun"] if r["plan"] in plans and query["notes__contains"] in r["notes"]]
        return super()._dispatch(method, *args)


class CoverageZebrunner:
    def __init__(self):
        self.calls = []
        self.projects = ["KPWEB", "KPAPI", "KPFAIL"]
        self.suites, self.cases, self.runs, self.errors = {}, {}, {}, {}
        self.block = None

    @asynccontextmanager
    async def connect(self, base, username, token):
        fake = self

        class Session:
            async def call_tool(self, tool, args):
                fake.calls.append((base, username, token, tool, args))
                if tool == "list_projects":
                    assert not args
                    payload = {"items": [{"key": key, "name": key} for key in fake.projects]}
                else:
                    project = args["projectKey"]
                    assert set(args) <= {"projectKey", "maxPageSize", "pageToken"}
                    assert args["maxPageSize"] == zebrunner.PAGE_SIZE
                    if fake.block and (tool, project) == fake.block[:2]:
                        started, release = fake.block[2:]
                        started.set()
                        assert await asyncio.to_thread(release.wait, 5)
                    if project in fake.errors:
                        return SimpleNamespace(isError=True, content=[TextContent(type="text", text=fake.errors[project])])
                    data = {
                        "list_test_suites": fake.suites, "list_test_cases": fake.cases, "list_test_runs": fake.runs,
                    }[tool].get(project, [])
                    start = int(args.get("pageToken", 0))
                    meta = {"nextPageToken": str(start + 2)} if start + 2 < len(data) else {}
                    payload = {"items": data[start:start + 2], "_meta": meta}
                return SimpleNamespace(isError=False, content=[TextContent(type="text", text=json.dumps(payload))])

        yield zebrunner._Session(Session())

    def crawls(self, tool, project=PROJECT):
        return sum(
            method == tool and args.get("projectKey") == project and "pageToken" not in args
            for _, _, _, method, args in self.calls
        )


@pytest.fixture
def coverage(monkeypatch):
    kiwi, zeb = CoverageKiwi(), CoverageZebrunner()
    monkeypatch.setenv("ZEBRUNNER_URL", BASE)
    monkeypatch.setenv("KIWI_URL", "https://kiwi.invalid")
    monkeypatch.setattr(zebrunner, "open_session", zeb.connect)
    monkeypatch.setattr(source, "_cache", type(source._cache)())

    def client(url, username, password):
        return KiwiClient(url, username, password, transport=httpx.MockTransport(kiwi._respond))

    monkeypatch.setattr("kaspin_kiwi_mcp.core.runtime.KiwiClient", client)
    return kiwi, zeb


def _invoke(ctx=None, **kwargs):
    return asyncio.run(tools.backup_coverage(ctx or _ctx(), **kwargs))


def _pivot(zeb, sid, keys=None):
    suites = build_tree(zeb.suites[PROJECT], sid)
    scope = {s["id"] for s in build_tree(zeb.suites[PROJECT], sid, with_ancestors=False)}
    cases = [
        to_pivot_case(case) for case in zeb.cases.get(PROJECT, [])
        if not case["deleted"] and case["testSuite"]["id"] in scope and (keys is None or case["key"] in keys)
    ]
    return {"product": PROJECT, "suites": suites, "cases": cases}


@pytest.fixture
def populated(coverage):
    kiwi, zeb = coverage
    zeb.suites[PROJECT] = [
        _suite(8, "Database", position=1), _suite(7, "Dashboard"),
        _suite(20, "Barang", 8, 2), _suite(21, "Pelanggan", 8, 1),
        _suite(22, "Kosong dengan plan", 8, 3), _suite(23, "Kosong tanpa plan", 8, 4),
        _suite(24, SPECIAL, 20), _suite(552, "Dashboard", 21),
    ]
    zeb.cases[PROJECT] = [
        _zcase(f"KPWEB-{key}", sid, deleted=key == 99)
        for key, sid in [(11, 8), (12, 8), (20, 20), (21, 24), (30, 552),
                         (31, 21), (7, 7), (98, 999), (99, 8)]
    ]
    zeb.runs[PROJECT] = [{"id": rid} for rid in (12, 123, 13, 14, 15, 16)]
    for sid, keys in [(7, None), (20, None), (22, None), (8, {"KPWEB-11"})]:
        pivot = _pivot(zeb, sid, keys)
        for suite in pivot["suites"]:
            if suite["id"] == 24:
                suite["title"] = SPECIAL.strip()
        if sid == 8:
            pivot["suites"] = pivot["suites"][:1]
        import_pivot(kiwi, pivot, dry_run=False)

    root_plan = kiwi.first("TestPlan.filter", {"name": "Database"})["id"]
    other = deepcopy(_pivot(zeb, 552))
    other["product"] = "OTHER"
    duplicate = {**other["cases"][0], "key": "KPWEB-20"}
    other["cases"].append(duplicate)
    import_pivot(kiwi, other, dry_run=False)
    other_plan = kiwi.first("TestPlan.filter", {"name": "Dashboard", "product": kiwi.db["Product"][-1]["id"]})["id"]
    kiwi.call("TestCase.add_tag", kiwi.db["TestCase"][0]["id"], "KPWEB-800")
    kiwi.db["TestCaseStatus"].append({"id": 3, "name": "DISABLED", "is_confirmed": False})
    case = kiwi.first("TestCase.filter", {"tag__name": "KPWEB-20", "category__product": kiwi.db["Product"][0]["id"]})
    kiwi.call("TestCase.update", case["id"], {"case_status": 3})
    kiwi.call("TestCase.add_tag", kiwi.db["TestCase"][0]["id"], "KPWEB-20")
    tag = next(tag for tag in kiwi.db["Tag"] if tag["name"] == "KPWEB-20")
    tag["plans"] = [root_plan, other_plan]
    rows = kiwi.call("Tag.filter", {"case__category__product": kiwi.db["Product"][0]["id"], "name__startswith": "KPWEB-"})
    assert sum(row["name"] == "KPWEB-20" for row in rows) == 4

    def marker(rid):
        return f"{MARKER}{BASE}/projects/KPWEB/test-runs/{rid}"

    kiwi.db["TestRun"] = [
        {"id": i, "plan": plan, "notes": notes} for i, (plan, notes) in enumerate([
            (root_plan, f"{marker(12)}\n{INCOMPLETE}"),
            (root_plan, f"Notes {SPECIAL}\n{marker(12)}"),
            (root_plan, f"{marker(123)}\r\n{INCOMPLETE}\r\n"),
            (root_plan, f"{marker(13)}?tab=cases"),
            (other_plan, marker(14)),
            (root_plan, f"  {MARKER}http://example.invalid/prefix/projects/KPWEB/test-runs/15/  "),
            (root_plan, f"prefix {marker(16)}"),
            (root_plan, marker(999)),
        ], 1)
    ]
    kiwi.writes.clear()
    kiwi.reads.clear()
    return kiwi, zeb


def test_registration():
    tool = server.mcp._tool_manager.get_tool("backup_coverage")
    assert set(tool.parameters["properties"]) == {"project", "suite", "show_all", "refresh"}
    assert "Read-only" in tool.description and "without re-summarising" in tool.description
    assert "backup_coverage" in server.mcp.instructions


def test_all_projects_bulk_reads_and_redaction(populated):
    kiwi, zeb = populated
    zeb.suites["KPAPI"] = [_suite(1, "API")]
    zeb.cases["KPAPI"] = [_zcase("KPAPI-1", 1)]
    zeb.errors["KPFAIL"] = "Forbidden sample &amp; token / sample%20%26%20pass"
    before = deepcopy(kiwi.db)
    text = _invoke()
    lines = text.splitlines()
    assert lines[:3] == [
        "KPAPI    case 0/1 (0%)    suite 0/1 (0%)    run 0/0 (-)  (product belum ada di Kiwi)",
        "KPFAIL   gagal: Zebrunner list_test_suites: Forbidden [redacted] / [redacted]",
        "KPWEB    case 4/7 (57%)   suite 4/8 (50%)   run 2/6 (33%), 1 terpotong",
    ]
    assert lines[3:] == ["KPWEB: 1 case di luar pohon suite tidak dihitung.", FOOTER]
    assert Counter(method for method, _ in kiwi.reads) == {
        "Product.filter": 2, "TestPlan.filter": 1, "Tag.filter": 1, "TestRun.filter": 1,
    }
    assert kiwi.db == before and kiwi.writes == []
    assert zeb.crawls("list_test_cases") == 1
    assert any(args.get("pageToken") for *_, args in zeb.calls)


def test_project_and_suite_views(populated):
    kiwi, zeb = populated
    project = _invoke(project=PROJECT)
    assert project.startswith("KPWEB   case 4/7 (57%)   suite 4/8 (50%)   run 2/6 (33%), 1 terpotong")
    assert re.search(r"Database +case 3/6 \(50%\) +sebagian", project)
    assert "Lengkap: 1 suite akar (disembunyikan, show_all=true untuk menampilkan)" in project
    kiwi.reads.clear()
    nested = _invoke(suite=f"{BASE}/projects/KPWEB/test-cases?suiteId=8")
    assert nested.startswith("KPWEB > Database (suite 8)   case 3/6 (50%)   suite 3/7 (42%)")
    assert re.search(r"\(langsung di suite ini\) +case 1/2 \(50%\) +sebagian", nested)
    assert re.search(r"Pelanggan +case 0/2 +belum", nested)
    assert re.search(r"Kosong tanpa plan +case 0/0 +belum \(kosong di sumber\)", nested)
    assert "Lengkap: 2 sub-suite" in nested
    assert all(method != "TestRun.filter" for method, _ in kiwi.reads)
    shown = _invoke(project=PROJECT, suite="8", show_all=True)
    assert re.search(r"Lengkap:\n  Barang +case 2/2 \(100%\) +lengkap", shown)
    assert re.search(r"Kosong dengan plan +case 0/0 \(-\) +lengkap", shown)
    assert "disembunyikan" not in shown
    assert zeb.crawls("list_test_runs") == 1
    assert kiwi.writes == []


def test_leaf_and_duplicate_name(populated):
    kiwi, zeb = populated
    ambiguous = _invoke(project=PROJECT, suite="  dASHBOARD ")
    assert ambiguous.splitlines() == [
        'Ada 2 suite bernama "dASHBOARD" di KPWEB:',
        "  7     Dashboard", "  552   Database > Pelanggan > Dashboard",
        "Sebut nomornya atau tempel URL suite.",
    ]
    assert "Nama yang mengandung teks tersebut:" in _invoke(project=PROJECT, suite="Dash")
    complete = _invoke(project=PROJECT, suite="7")
    assert re.search(r"suite 1/1 \(100%\)\n  Lengkap\. Plan Kiwi: TP-\d+", complete)
    special = _invoke(project=PROJECT, suite=SPECIAL)
    assert f"KPWEB > Database > Barang > {SPECIAL.strip()} (suite 24)" in special
    assert "case 1/1 (100%)   suite 1/1 (100%)" in special and "Lengkap. Plan Kiwi:" in special
    missing = _invoke(project=PROJECT, suite="552")
    assert "Database > Pelanggan > Dashboard (suite 552)" in missing
    assert "Belum dibackup (1): KPWEB-30\n  Plan Kiwi belum ada." in missing
    assert "run " not in missing and "TestRun.filter" not in dict(kiwi.reads)
    assert zeb.crawls("list_test_runs") == 0


def test_siblings_use_lowest_plan_id_and_require_matched_parent(coverage):
    kiwi, zeb = coverage
    zeb.suites[PROJECT] = [_suite(1, "Root"), _suite(2, "Twin", 1), _suite(3, "Twin", 1), _suite(4, "Leaf", 3)]
    zeb.cases[PROJECT] = [_zcase("KPWEB-2", 2), _zcase("KPWEB-3", 3)]
    import_pivot(kiwi, _pivot(zeb, 1), dry_run=False)
    plans = kiwi.db["TestPlan"]
    good_twin = next(p for p in plans if p["name"] == "Twin")
    twin_id = good_twin["id"]
    plans.insert(0, {**good_twin, "id": twin_id + 1000})
    assert f"Lengkap. Plan Kiwi: TP-{twin_id}" in _invoke(project=PROJECT, suite="2")
    leaf = next(p for p in plans if p["name"] == "Leaf")
    leaf["parent"] = twin_id + 1000
    text = _invoke(project=PROJECT, suite="1")
    assert "case 2/2 (100%)   suite 1/4 (25%)" in text
    assert "sebagian (1 plan belum ada)" in text
    assert "belum (kosong di sumber)" in _invoke(project=PROJECT, suite="4")


@pytest.mark.parametrize("phase", ["no product", "container", "all cases", "complete"])
def test_coverage_agrees_with_import_preview(coverage, phase):
    kiwi, zeb = coverage
    zeb.suites[PROJECT] = [_suite(1, "Parent"), _suite(2, "Child", 1), _suite(3, "Empty", 2)]
    zeb.cases[PROJECT] = [_zcase("KPWEB-1", 1), _zcase("KPWEB-2", 2), _zcase("KPWEB-3", 3, deleted=True)]
    if phase == "container":
        import_pivot(kiwi, _pivot(zeb, 2), dry_run=False)
    if phase in {"all cases", "complete"}:
        import_pivot(kiwi, _pivot(zeb, 1), dry_run=False)
        if phase == "all cases":
            kiwi.db["TestPlan"].pop()
    snapshot = source.get_snapshot(BASE, "u", TOKEN, PROJECT, include_runs=False, refresh=False)
    actual = report.ProjectCoverage(kiwi, PROJECT, snapshot, include_runs=False)
    for root in (1, 2, 3):
        pivot = _pivot(zeb, root)
        preview = import_pivot(kiwi, pivot, dry_run=True)
        missing = [key for sid in dict.fromkeys(c["suite"] for c in pivot["cases"]) for key in actual.missing_keys(sid)]
        assert missing == preview["cases_new"]
        assert actual.totals[root].complete == (not preview["cases_new"] and preview["plans_new"] == 0)


def test_leaf_key_order_limit_and_floor(coverage):
    kiwi, zeb = coverage
    zeb.suites[PROJECT] = [_suite(8, "A" * 61)]
    zeb.cases[PROJECT] = [_zcase(f"KPWEB-{i}", 8) for i in range(201, 0, -1)]
    import_pivot(kiwi, _pivot(zeb, 8, {"KPWEB-201"}), dry_run=False)
    leaf = _invoke(project=PROJECT, suite="8")
    assert f"{'A' * 59}… (suite 8)   case 1/201 (<1%)" in leaf
    assert "Belum dibackup (200): " + ", ".join(f"KPWEB-{i}" for i in range(1, 16)) + " ..." in leaf
    assert "KPWEB-16," not in leaf


def test_cache_ttl_refresh_credentials_and_fresh_kiwi(coverage, monkeypatch):
    kiwi, zeb = coverage
    zeb.suites[PROJECT] = [_suite(8, "Root")]
    zeb.cases[PROJECT] = [_zcase("KPWEB-1", 8)]
    clock = [0]

    fake_time = SimpleNamespace(monotonic=lambda: time.monotonic() + clock[0])
    monkeypatch.setattr(source, "time", fake_time)
    monkeypatch.setattr(tools, "time", fake_time)
    assert "case 0/1 (0%)" in _invoke(project=PROJECT)
    import_pivot(kiwi, _pivot(zeb, 8), dry_run=False)
    clock[0] += 61
    text = _invoke(project=PROJECT)
    assert "case 1/1 (100%)" in text and "Semua suite lengkap." in text
    assert "diambil 1 menit lalu." in text
    assert zeb.crawls("list_test_cases") == 1
    assert kiwi.logins == ["qa", "qa"]
    for ctx in (_ctx(user="other-zeb"), _ctx(token="other-token")):
        assert _invoke(ctx, project=PROJECT).endswith(FOOTER)
    assert zeb.crawls("list_test_cases") == 3
    assert _invoke(project=PROJECT, refresh=True).endswith(FOOTER)
    assert zeb.crawls("list_test_cases") == 4
    clock[0] += 600
    assert _invoke(project=PROJECT).endswith(FOOTER)
    assert zeb.crawls("list_test_cases") == 5
    with pytest.raises(RuntimeError, match=r"Invalid password \[redacted\]"):
        _invoke(_ctx(password="wrong & pass"), project=PROJECT)
    assert zeb.crawls("list_test_cases") == 5


def test_all_projects_shows_oldest_snapshot_age(coverage, monkeypatch):
    _, zeb = coverage
    zeb.projects = ["KPWEB", "KPAPI"]
    clock = [0]
    fake_time = SimpleNamespace(monotonic=lambda: time.monotonic() + clock[0])
    monkeypatch.setattr(source, "time", fake_time)
    monkeypatch.setattr(tools, "time", fake_time)
    assert _invoke(project=PROJECT).endswith(FOOTER)
    clock[0] = 125
    assert _invoke().splitlines()[-1] == FOOTER.replace("baru saja", "2 menit lalu")
    assert zeb.crawls("list_test_cases", "KPAPI") == zeb.crawls("list_test_cases") == 1


def test_jobs_single_flight_progress_privacy_and_failure(coverage, monkeypatch):
    kiwi, zeb = coverage
    zeb.projects = ["KPWEB", "KPAPI"]
    started, release = Event(), Event()
    zeb.block = ("list_test_suites", PROJECT, started, release)
    monkeypatch.setattr(tools, "WAIT_SECONDS", 0.1)

    async def terminal_status(job_id):
        while (status := await get_import_status(_ctx(), job_id)).startswith("running"):
            await asyncio.sleep(0.01)
        return status

    async def exercise():
        first = await tools.backup_coverage(_ctx())
        assert await asyncio.to_thread(started.wait, 1)
        second = await tools.backup_coverage(_ctx(), project=PROJECT, refresh=True)
        first_id, second_id = [re.search(r"job (\w+)", text)[1] for text in (first, second)]
        assert (await get_import_status(_ctx(), first_id)).startswith("running\nmemproses KPWEB (2/2)")
        with pytest.raises(jobs.JobError):
            await get_import_status(_ctx(owner="other"), first_id)
        with pytest.raises(RuntimeError, match=r"Invalid password \[redacted\]"):
            await get_import_status(_ctx(password="secret"), first_id)
        release.set()
        for job_id in (first_id, second_id):
            status = await asyncio.wait_for(terminal_status(job_id), 3)
            assert status.startswith("done\n") and status.endswith(FOOTER)
        assert zeb.crawls("list_test_suites") == 1
        assert kiwi.logins.count("qa") >= 6

        started.clear()
        release.clear()
        zeb.errors[PROJECT] = f"upstream echo {PASSWORD}, {TOKEN}"
        failed = await tools.backup_coverage(_ctx(), project=PROJECT, refresh=True)
        failed_id = re.search(r"job (\w+)", failed)[1]
        release.set()
        status = await asyncio.wait_for(terminal_status(failed_id), 3)
        assert status.startswith("FAILED: Zebrunner list_test_suites: upstream echo [redacted], [redacted]")

    try:
        asyncio.run(exercise())
    finally:
        release.set()
    assert kiwi.writes == []


def test_validation(coverage, monkeypatch):
    _, zeb = coverage
    with pytest.raises(RuntimeError, match="caseId tidak didukung"):
        _invoke(suite=f"{BASE}/projects/KPWEB/test-cases?caseId=3")
    with pytest.raises(RuntimeError, match="berbeda dengan project KPWEB"):
        _invoke(project="KPAPI", suite=f"{BASE}/projects/KPWEB/test-cases?suiteId=3")
    with pytest.raises(RuntimeError, match="allowed as Zebrunner host"):
        _invoke(suite="https://example.invalid/projects/KPWEB/test-cases?suiteId=3")
    with pytest.raises(RuntimeError, match="Isi project"):
        _invoke(suite="Dashboard")
    assert not zeb.calls
    assert "Key yang valid: KPAPI, KPFAIL, KPWEB" in _invoke(project="MISSING")
    monkeypatch.delenv("ZEBRUNNER_URL")
    with pytest.raises(RuntimeError, match="ZEBRUNNER_URL belum diatur"):
        _invoke()
    assert "Suite 3 tidak ditemukan di KPWEB." == _invoke(suite=f"{BASE}/projects/KPWEB/test-cases?suiteId=3")


def test_suite_id_without_project_fetches_cases_for_one_project(coverage):
    _, zeb = coverage
    zeb.suites[PROJECT] = [_suite(8, "Root")]
    zeb.suites["KPAPI"] = [_suite(9, "API")]
    text = _invoke(suite="8")
    assert text.startswith("KPWEB > Root (suite 8)")
    assert zeb.crawls("list_test_suites") == 1 and zeb.crawls("list_test_suites", "KPAPI") == 1
    assert zeb.crawls("list_test_cases") == 1 and zeb.crawls("list_test_cases", "KPAPI") == 0
    assert zeb.crawls("list_test_runs") == 0
    zeb.suites["KPAPI"].append(_suite(8, "Repeated ID"))
    assert "Suite 8 ada di beberapa project: KPAPI, KPWEB" in _invoke(suite="8", refresh=True)


def test_suite_id_uses_single_match_when_a_project_is_inaccessible(coverage):
    _, zeb = coverage
    zeb.suites[PROJECT] = [_suite(980, "Root")]
    zeb.errors["KPFAIL"] = "403 Forbidden"

    assert _invoke(suite="980").startswith("KPWEB > Root (suite 980)")
    assert zeb.crawls("list_test_suites", "KPFAIL") == 1


def test_missing_suite_id_names_failed_projects_with_one_auth_hint(coverage):
    _, zeb = coverage
    zeb.errors.update(KPAPI="401 Unauthorized", KPFAIL="403 Forbidden")

    text = _invoke(suite="980")

    assert text.startswith("FAILED: Pencarian suite 980 gagal")
    assert "KPAPI: Zebrunner list_test_suites: 401 Unauthorized" in text
    assert "KPFAIL: Zebrunner list_test_suites: 403 Forbidden" in text
    assert text.count("(check X-Zebrunner-Username / X-Zebrunner-Api-Token:") == 1


def test_project_keys_are_canonicalized_case_insensitively(populated):
    _, zeb = populated
    assert _invoke(project="kpweb") == _invoke(project=PROJECT)
    assert _invoke(project="kpweb", suite=f"{BASE}/projects/KpWeB/test-cases?suiteId=8") == _invoke(
        project=PROJECT, suite="8"
    )
    assert {args["projectKey"] for *_, args in zeb.calls if "projectKey" in args} == {PROJECT}


def test_zero_complete_suites_omit_hidden_hint(coverage):
    _, zeb = coverage
    zeb.suites[PROJECT] = [_suite(8, "Root"), _suite(9, "Child", 8)]

    assert _invoke(project=PROJECT).splitlines()[-2:] == ["Lengkap: 0 suite akar", FOOTER]
    assert _invoke(project=PROJECT, suite="8").splitlines()[-2:] == ["Lengkap: 0 sub-suite", FOOTER]
