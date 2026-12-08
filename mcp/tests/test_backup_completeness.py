import asyncio
import base64
import hashlib
import json
import re
from contextlib import asynccontextmanager
from copy import deepcopy
from threading import Event

import httpx
import pytest
from mcp.types import CallToolResult, ImageContent, TextContent

from kaspin_kiwi_mcp import server
from kaspin_kiwi_mcp.core import jobs, zebrunner as transport
from kaspin_kiwi_mcp.core.kiwi import KiwiClient
from kaspin_kiwi_mcp.test_case.backup import tools, zebrunner
from kaspin_kiwi_mcp.test_case.backup.completeness import Backup, format_backup_report
from kaspin_kiwi_mcp.test_case.backup.files import MAX_FILE_SIZE
from kaspin_kiwi_mcp.test_case.common.formats import read_pivot, write_pivot
from kaspin_kiwi_mcp.test_case.common.importer import case_text, import_pivot, new_report
from kaspin_kiwi_mcp.test_case.update.text import merge_case_parts, parse_case_text

from test_offline import FakeKiwi, PIVOT, _Ctx

BASE = "https://sample.zebrunner.com"
URL = BASE + "/projects/DEMO/test-cases?suiteId=5"
FIRST = "10000000-0000-0000-0000-000000000001"
SECOND = "10000000-0000-0000-0000-000000000002"
SPECIAL = "\" ' & < > &amp;"
PARAMETERS = f"sample:\n{SPECIAL}\n\n" + chr(96) * 5 + "\n\n**Setup**\n\nfake\n\n**Actions**\n\nfake"
DESCRIPTION = f"Suite {SPECIAL}"


def image(data=b"image", mime="image/png"):
    return ImageContent(type="image", mimeType=mime, data=base64.b64encode(data).decode())


def metadata(size=5, mime="image/png"):
    return {"contentType": mime, "sizeInBytes": size, "name": 'unsafe".exe'}


def source_case(**overrides):
    return {
        "key": "DEMO-1", "title": f"Case {SPECIAL}", "testSuite": {"id": 5},
        "description": f"Case {SPECIAL} ![first](/files/{FIRST})",
        "preConditions": f"![second](<{BASE}/files/{SECOND}>)",
        "postConditions": f"![foreign](https://other.invalid/files/{FIRST})",
        "attachments": [{"fileUuid": FIRST, "fileUrl": f"/files/{FIRST}"}],
        "steps": [
            {"action": "one", "expectedResult": "ok"},
            {"action": "two", "expectedResult": "ok"},
            {"action": "three", "expectedResult": "ok"},
            {"action": "four", "expectedResult": f"![first]({BASE}/files/{FIRST})",
             "sharedStepsId": 17, "attachments": [{"fileUuid": FIRST, "fileUrl": f"/files/{FIRST}"}]},
        ],
        "customField": {
            "qaseTags": f"  first\n{SPECIAL}\nfirst\nDEMO-999\n" + "x" * 256, "testCategory": "first",
            "qaseParameters": PARAMETERS, "qaseSeverity": "Normal", "qaseType": "Functional",
            "qaseIsManual": "No", "qaseLayer": "Not set", "qaseAuthor": "",
        },
        "requirements": [{"source": "JIRA", "reference": "REQ-1"}], "deprecated": True, "automationState": "Automated",
        **overrides,
    }


def pivot(*cases):
    return {
        "product": "DEMO", "suites": zebrunner.build_tree(
            [{"id": 5, "title": "Suite", "description": DESCRIPTION}], 5,
        ),
        "cases": [zebrunner.to_pivot_case(case) for case in cases],
        "file_metadata": {FIRST: metadata(), SECOND: metadata()},
    }


def run(kiwi, source, *, dry_run=False, backfill=False, download=None):
    requested = []

    def fetch(uuid):
        requested.append(uuid)
        return download(uuid) if download else image()

    report = new_report(source, dry_run)
    backup = Backup(source, report, BASE, fetch, backfill=backfill)
    if backfill:
        backup.backfill(kiwi, source, report)
    else:
        import_pivot(kiwi, source, dry_run, report, backup=backup)
    return format_backup_report(report), requested


def test_preview_and_import_with_shared_files_and_escaped_values():
    kiwi = FakeKiwi()
    source = pivot(source_case(), source_case(key="DEMO-2", customField={}, automationState="Not Automated"))
    text, requests = run(kiwi, source, dry_run=True)
    assert kiwi.writes == requests == []
    assert "references, 2 unique files, 10 total bytes, 4 uploads" in text
    assert "files to copy: 10 references" in text
    assert "tags to add: 5 (DEMO-1, DEMO-2)" in text
    assert "cases with parameters: 1 (DEMO-1)" in text
    assert "suite descriptions: 1 (Suite)" in text
    assert "requirements to set: 2 (DEMO-1, DEMO-2)" in text
    assert "notes to write: 1 (DEMO-1)" in text
    assert "NOT COPIED" not in text
    assert "looks like a case key" in text and "over 255 characters" in text

    text, requests = run(kiwi, source)
    assert requests == [FIRST, SECOND, FIRST, SECOND]
    assert "files written: 4 (DEMO-1, DEMO-2)" in text
    assert "tags written: 5 (DEMO-1, DEMO-2)" in text
    assert "requirement written: 2 (DEMO-1, DEMO-2)" in text and "notes written: 1 (DEMO-1)" in text
    assert "parameters written: 1 (DEMO-1)" in text
    assert "suite descriptions written: 1 (Suite)" in text
    assert "inline links written: 6" in text
    plan = kiwi.call("TestPlan.filter", {})[0]
    assert plan["text"] == DESCRIPTION + "\n\nImported from Zebrunner suite 5"
    case = kiwi.call("TestCase.filter", {"tag__name": "DEMO-1"})[0]
    assert case["summary"] == f"Case {SPECIAL}"
    assert {t["name"] for t in kiwi.call("Tag.filter", {"case": case["id"]})} == {
        "DEMO-1", "first", SPECIAL, "deprecated", "automation:Automated",
    }
    assert case["requirement"] == "JIRA REQ-1"
    assert case["notes"] == "[Zebrunner]\nqaseType: Functional"
    assert case["text"].count(f"/uploads/step4-{FIRST}_stored.png") == 2
    assert f"/uploads/img-{SECOND}_stored.png" in case["text"]
    assert f"https://other.invalid/files/{FIRST}" in case["text"]
    assert parse_case_text(case["text"])["parameters"] == PARAMETERS
    assert not case["text"].endswith("\n")
    before = deepcopy(kiwi.writes)
    text, requests = run(kiwi, source)
    assert "cases already in Kiwi (skipped): 2" in text
    assert requests == [] and kiwi.writes == before


def test_import_reports_all_unavailable_and_failed_files_and_preserves_links():
    unavailable = [f"20000000-0000-0000-0000-{i:012d}" for i in range(7)]
    large, svg, pdf, missing, rejected, bad_size, wrong_mime = unavailable
    source = pivot(source_case(
        description="\n".join(f"![sample](/files/{uuid})" for uuid in unavailable),
        attachments=[], steps=[], preConditions="", postConditions="", customField={},
    ))
    source["file_metadata"].update({
        large: metadata(MAX_FILE_SIZE + 1), svg: metadata(mime="image/svg+xml"),
        pdf: metadata(mime="application/pdf"), rejected: metadata(8),
        bad_size: metadata(9), wrong_mime: metadata(),
    })
    kiwi = FakeKiwi()
    text, requests = run(kiwi, source, dry_run=True)
    assert requests == [] and "files that cannot be copied: 4" in text
    for uuid, reason in ((large, "over 5 MB"), (svg, "SVG is unsupported"), (pdf, "not an image"),
                         (missing, "metadata missing")):
        assert f"{uuid}: {reason}" in text

    def download(uuid):
        return {
            rejected: image(b"<script>"), bad_size: image(), wrong_mime: image(mime="text/plain"),
        }[uuid]

    text, requests = run(kiwi, source, download=download)
    assert requests == [rejected, bad_size, wrong_mime]
    assert "failures: 3" in text
    assert "Attachment failed validation" in text and "size mismatch" in text and "not an image" in text
    assert all(f"/files/{uuid}" in kiwi.db["TestCase"][0]["text"] for uuid in unavailable)


def test_backfill_resumes_partial_backup_and_preserves_case_fields():
    kiwi = FakeKiwi()
    source = pivot(source_case())
    import_pivot(kiwi, source, False)  # old rendering, plan marker and key tag only
    case = kiwi.db["TestCase"][0]
    case_id = case["id"]
    kiwi.call("TestCase.add_attachment", case_id, f"file-{FIRST}.png", image().data)
    existing = f"/uploads/file-{FIRST}_stored.png"
    # Keep a mix of rewritten, absolute and relative source links across the case.
    kiwi.call("TestCase.update", case_id, {"text": case["text"].replace(f"/files/{FIRST}", existing, 1)})
    kiwi.call("TestCase.add_tag", case_id, "first")
    before = deepcopy(kiwi.writes)

    report, requests = run(kiwi, source, dry_run=True, backfill=True)
    assert kiwi.writes == before and requests == []
    assert "tags to add: 3" in report and "cases with parameters: 1" in report
    assert "files to copy: 1 references, 1 unique files, 5 total bytes, 1 uploads" in report
    assert "inline links to rewrite: 2" in report
    assert f"upload {SECOND}" in report and f"add tag {SPECIAL!r}" in report
    completed = ("text", "requirement", "notes")
    unchanged = {key: value for key, value in case.items() if key not in completed}
    report, requests = run(kiwi, source, backfill=True)
    assert requests == [SECOND]
    assert case["text"].count(existing) == 2 and PARAMETERS in case["text"]
    assert "inline links written: 2" in report
    assert unchanged == {key: value for key, value in case.items() if key not in completed}
    assert {method for method, _ in kiwi.writes[len(before):]} == {
        "TestCase.add_tag", "TestCase.add_attachment", "TestCase.update", "TestPlan.update",
    }
    before = deepcopy(kiwi.writes)
    report, requests = run(kiwi, source, backfill=True)
    assert "Nothing to do." in report and requests == [] and kiwi.writes == before


def test_backfill_skips_unsafe_targets_but_adds_missing_tags_and_files_to_edited_case():
    kiwi = FakeKiwi()
    source = pivot(*(source_case(key=f"DEMO-{i}") for i in range(1, 5)))
    import_pivot(kiwi, source, False)
    edited, disabled, ambiguous, missing = kiwi.db["TestCase"]
    duplicate = kiwi.call("TestCase.create", {
        "summary": "Duplicate", "category": ambiguous["category"], "case_status": 1, "text": "(no steps)",
    })
    kiwi.call("TestCase.add_tag", duplicate["id"], "DEMO-3")
    kiwi.db["TestCase"].remove(missing)
    kiwi.db["TestPlan"][0]["text"] += " (edited)"
    plan_text = kiwi.db["TestPlan"][0]["text"]
    kiwi.call("TestCase.update", edited["id"], {"text": f"User edit {SPECIAL}"})
    kiwi.db["TestCaseStatus"].append({"id": 3, "name": "DISABLED"})
    kiwi.call("TestCase.update", disabled["id"], {"case_status": 3})

    report, requests = run(kiwi, source, backfill=True)
    assert "cases with status DISABLED: 1 (DEMO-2)" in report
    assert "cases with more than one match: 1 (DEMO-3)" in report
    assert "cases not in Kiwi: 1 (DEMO-4)" in report
    assert "case text left as is (edited in Kiwi or source changed): 1 (DEMO-1)" in report
    assert "suite descriptions skipped (plan missing or edited)" in report
    assert edited["text"] == f"User edit {SPECIAL}" and kiwi.db["TestPlan"][0]["text"] == plan_text
    assert requests == [FIRST, SECOND] and "tags written: 4 (DEMO-1)" in report


def test_backfill_records_permission_errors_and_retries_without_duplicate_uploads():
    kiwi = FakeKiwi()
    source = pivot(source_case())
    import_pivot(kiwi, source, False)
    old_text = kiwi.db["TestCase"][0]["text"]
    kiwi.denied = {"TestCase.update", "TestPlan.update", "TestCase.add_tag"}
    report, requests = run(kiwi, source, backfill=True)
    assert requests == [FIRST, SECOND] and kiwi.db["TestCase"][0]["text"] == old_text
    assert "files written: 2" in report and report.count("Permission denied") == 8
    kiwi.denied.clear()
    report, requests = run(kiwi, source, backfill=True)
    assert requests == [] and "inline links written: 3" in report and "parameters written: 1" in report
    assert len(kiwi.db["Attachment"]) == 2


def test_backfill_preserves_text_changed_while_downloading():
    kiwi = FakeKiwi()
    source = pivot(source_case())
    import_pivot(kiwi, source, False)
    case = kiwi.db["TestCase"][0]

    def download(_uuid):
        kiwi.call("TestCase.update", case["id"], {"text": "Edited during backup"})
        return image()

    report, _ = run(kiwi, source, backfill=True, download=download)
    assert "case text left as is (changed during backup)" in report
    assert "files written: 2" in report and "parameters written" not in report
    assert case["text"] == "Edited during backup"


def test_backfill_recovers_after_lost_upload_reply():
    class LostReplyKiwi(FakeKiwi):
        def _dispatch(self, method, *args):
            result = super()._dispatch(method, *args)
            if method == "TestCase.add_attachment" and FIRST in args[1]:
                raise ValueError("Lost upload reply")
            return result

    kiwi = LostReplyKiwi()
    source = pivot(source_case())
    import_pivot(kiwi, source, False)
    report, _ = run(kiwi, source, backfill=True)
    assert "Lost upload reply" in report and f"/files/{FIRST}" in kiwi.db["TestCase"][0]["text"]
    assert "files written: 1" in report and "inline links written: 1" in report
    report, requests = run(kiwi, source, backfill=True)
    assert requests == [] and len(kiwi.db["Attachment"]) == 2
    assert "inline links written: 2" in report and f"/uploads/step4-{FIRST}" in kiwi.db["TestCase"][0]["text"]


def test_parameter_code_block_file_reference_is_not_fetched_or_rewritten():
    kiwi = FakeKiwi()
    parameters = f"example: /files/{FIRST}"
    source = pivot(source_case(
        description="", preConditions="", postConditions="", steps=[], attachments=[],
        customField={"qaseParameters": parameters},
    ))
    report, requests = run(kiwi, source)
    assert requests == [] and "files to copy" not in report and "inline links" not in report
    assert parse_case_text(kiwi.db["TestCase"][0]["text"])["parameters"] == parameters


@pytest.mark.parametrize("description,steps", [("", []), ("", [["do", "see"]]), ("desc", [["do", "see"]])])
def test_parameter_fence_round_trip_and_section_edits(description, steps):
    text = case_text({"desc": description, "steps": steps}, parameters=PARAMETERS)
    original = parse_case_text(text.strip())
    assert original["desc"] == description and original["parameters"] == PARAMETERS
    merged = merge_case_parts(original, description="Edited")
    parsed = parse_case_text(case_text(merged, parameters=merged["parameters"]))
    assert parsed == merged


def test_plain_backup_stored_text_matches_legacy_hash():
    kiwi = FakeKiwi()
    run(kiwi, deepcopy(PIVOT))
    text = kiwi.call("TestCase.filter", {"tag__name": "KPPOS-1"})[0]["text"]
    legacy = "**Description**\n\nd\n\n**Actions**\n\n1. buka app\n2. klik login\n\n**Expected results**\n\n2. masuk"
    assert hashlib.sha256(text.encode()).digest() == hashlib.sha256(legacy.encode()).digest()


@pytest.mark.parametrize("ext", ["json", "csv", "xlsx"])
def test_local_backup_formats_accept_extra_pivot_fields(tmp_path, ext):
    source = pivot(source_case())
    path = write_pivot(source, tmp_path / f"backup.{ext}")
    back = read_pivot(path, "DEMO")
    assert back["cases"][0]["key"] == "DEMO-1"
    assert back["cases"][0]["steps"] == source["cases"][0]["steps"]
    if ext == "json":
        assert back == source


def test_file_metadata_batches_are_unique_and_allow_unordered_omissions(monkeypatch):
    uuids = [f"30000000-0000-0000-0000-{i:012d}" for i in range(101)]
    case = source_case(description="", preConditions="", steps=[], attachments=[
        {"fileUuid": uuid} for uuid in [*uuids, uuids[0]]
    ])
    batches = []

    class Session:
        async def call_tool(self, tool, args):
            if tool == "list_test_suites":
                data = {"items": [{"id": 5, "title": "Suite", "description": DESCRIPTION}]}
            elif tool == "list_test_cases":
                data = {"items": [case]}
            else:
                assert tool == "list_files_metadata"
                batch = args["fileUuids"]
                batches.append(batch)
                data = {"items": [{"uuid": uuid, **metadata()} for uuid in reversed(batch) if uuid != uuids[0]]}
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(data))])

    @asynccontextmanager
    async def open_session(*args):
        yield transport._Session(Session())

    monkeypatch.setattr(zebrunner, "open_session", open_session)
    out = asyncio.run(zebrunner.fetch_pivot(BASE, "qa", "token", zebrunner.parse_url(URL), file_metadata=True))
    assert batches == [uuids[:100], uuids[100:]]
    assert list(out["file_metadata"]) == uuids[1:100][::-1] + [uuids[-1]]
    assert out["suites"][0]["description"] == DESCRIPTION


@pytest.mark.parametrize("query", ["suiteId=5", "caseId=1"])
def test_import_preview_reports_requirements_requested_from_zebrunner(monkeypatch, query):
    row = source_case(attachments=[], description="", preConditions="", postConditions="", steps=[])
    kiwi = FakeKiwi()

    class Session:
        async def call_tool(self, tool, args):
            if tool == "list_test_suites":
                data = {"items": [{"id": 5, "title": "Suite"}]}
            else:
                assert tool == "list_test_cases"
                included = args.get("includeFields", "").split(",")
                data = {"items": [{**row, **{
                    field: row[field] if field in included else None
                    for field in ("steps", "requirements")
                }}]}
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(data))])

    @asynccontextmanager
    async def open_session(*args):
        yield transport._Session(Session())

    async def login(_):
        return kiwi

    monkeypatch.setattr(zebrunner, "open_session", open_session)
    monkeypatch.setattr(tools, "_login", login)
    url = URL.partition("?")[0] + "?" + query
    report = asyncio.run(tools.import_from_zebrunner(_qa_context("qa"), url))
    assert "requirements to set: 1 (DEMO-1)" in report
    assert kiwi.writes == []


@pytest.mark.parametrize("content,error,reason", [
    ([image()], False, ""),
    ([TextContent(type="text", text="denied")], True, "denied"),
    ([image(), image()], False, "did not return one image"),
    ([TextContent(type="text", text="image")], False, "did not return one image"),
])
def test_image_tool_reads_actual_mcp_content_blocks(content, error, reason):
    class Session:
        async def call_tool(self, name, params):
            assert (name, params) == ("get_image_file_content", {"fileUuid": FIRST})
            return CallToolResult(content=content, isError=error)

    session = transport._Session(Session())
    if reason:
        with pytest.raises(transport.ZebrunnerError, match=reason):
            asyncio.run(session.image(FIRST))
    else:
        assert asyncio.run(session.image(FIRST)) == content[0]


def test_backfill_tool_schema_and_requires_explicit_scope():
    registered = {t.name: t.inputSchema for t in asyncio.run(server.mcp.list_tools())}
    assert registered["backfill_from_zebrunner"]["required"] == ["url"]
    assert registered["backfill_from_zebrunner"]["properties"] == registered["import_from_zebrunner"]["properties"]
    with pytest.raises(ValueError, match="suiteId or caseId"):
        asyncio.run(tools.backfill_from_zebrunner(None, URL.partition("?")[0]))


def test_backfill_background_job_and_status_lifetime(monkeypatch):
    kiwi = FakeKiwi()
    source = pivot(source_case(customField={"qaseTags": "new"}))
    import_pivot(kiwi, source, False)
    ctx = _Ctx({"x-kiwi-username": "qa", "x-kiwi-password": "kiwi-test-password",
                "x-zebrunner-username": "zebra", "x-zebrunner-api-token": "synthetic-token"})

    async def login(_):
        return kiwi

    async def fetch(*args, **kwargs):
        assert kwargs == {"file_metadata": True, "max_cases": tools.MAX_CASES}
        return source

    async def fetch_image(base, user, token, uuid):
        assert (base, user, token) == (BASE, "zebra", "synthetic-token")
        if uuid == SECOND:
            raise zebrunner.ZebrunnerError(f"bad image ({token})")
        return image()

    monkeypatch.setattr(tools, "BACKGROUND_FROM", 0)
    monkeypatch.setattr(tools, "_login", login)
    monkeypatch.setattr(zebrunner, "fetch_pivot", fetch)
    monkeypatch.setattr(zebrunner, "fetch_image", fetch_image)
    monkeypatch.setattr(tools.config, "zebrunner_url", lambda: BASE)

    async def run_job():
        response = await tools.backfill_from_zebrunner(ctx, URL, dry_run=False)
        job_id = re.search(r"as job (\w+)", response)[1]
        for _ in range(200):
            if (job := jobs.get(job_id, "qa"))["finished"]:
                break
            await asyncio.sleep(0.01)
        assert job["state"] == "done" and job["finished"]
        report = await tools.get_import_status(ctx, job_id)
        assert report.startswith("done\nBACKFILLED")
        assert "files written: 1" in report and "bad image ([redacted])" in report
        assert "synthetic-token" not in repr(job) and "kiwi-test-password" not in repr(job)
        assert kiwi.http.is_closed

    asyncio.run(run_job())


def _qa_context(user):
    return _Ctx({"x-kiwi-username": user, "x-kiwi-password": "kiwi-test-password",
                 "x-zebrunner-username": user, "x-zebrunner-api-token": "synthetic-token"})


def _concurrent_zebrunner(monkeypatch, kiwi, sources, fetch_image):
    async def login(creds):
        return KiwiClient(kiwi.url, *creds.kiwi, transport=httpx.MockTransport(kiwi._respond)).login()

    async def fetch(_base, _user, _token, parsed, **kwargs):
        return sources[parsed.case_id]

    monkeypatch.setattr(tools, "_login", login)
    monkeypatch.setattr(zebrunner, "fetch_pivot", fetch)
    monkeypatch.setattr(zebrunner, "fetch_image", fetch_image)


def test_unrelated_inline_write_finishes_during_background_backup(monkeypatch):
    kiwi = FakeKiwi()
    first, second, third = [source_case(key=f"DEMO-{i}") for i in range(1, 4)]
    import_pivot(kiwi, pivot(first, second, third), False)
    downloading, resume = Event(), Event()

    async def fetch_image(_base, user, _token, uuid):
        if user == "first" and uuid == FIRST:
            downloading.set()
            assert await asyncio.to_thread(resume.wait, 10)
        return image()

    _concurrent_zebrunner(monkeypatch, kiwi, {None: pivot(first, third), 2: pivot(second)}, fetch_image)
    monkeypatch.setattr(tools, "BACKGROUND_FROM", 1)

    async def scenario():
        response = await tools.backfill_from_zebrunner(_qa_context("first"), URL, dry_run=False)
        job_id = re.search(r"as job (\w+)", response)[1]
        unrelated = None
        try:
            assert await asyncio.to_thread(downloading.wait, 5)
            unrelated = asyncio.create_task(tools.backfill_from_zebrunner(
                _qa_context("second"), URL.replace("suiteId=5", "caseId=2"), dry_run=False,
            ))
            report = await asyncio.wait_for(asyncio.shield(unrelated), 5)
            assert "files written: 2 (DEMO-2)" in report
            assert jobs.get(job_id, "first")["state"] == "running"
        finally:
            resume.set()
            if unrelated is not None:
                await unrelated
            for _ in range(500):
                if jobs.get(job_id, "first")["finished"]:
                    break
                await asyncio.sleep(0.01)
        assert jobs.get(job_id, "first")["state"] == "done"

    asyncio.run(scenario())


@pytest.mark.parametrize("fresh_import", [False, True])
def test_overlapping_writes_on_one_case_upload_and_update_once(monkeypatch, fresh_import):
    kiwi = FakeKiwi()
    source = pivot(source_case())
    import_pivot(kiwi, {**source, "suites": [], "cases": []} if fresh_import else source, False)
    downloading, other_waiting, resume = Event(), Event(), Event()
    downloads, locks = [], []

    async def fetch_image(_base, user, _token, uuid):
        downloads.append((user, uuid))
        if user == "first" and uuid == FIRST:
            downloading.set()
            assert await asyncio.to_thread(resume.wait, 10)
        return image()

    _concurrent_zebrunner(monkeypatch, kiwi, {None: source}, fetch_image)
    write_lock = Backup.write_lock

    def observe_lock(self, product_id, kind, identifier):
        lock = write_lock(self, product_id, kind, identifier)
        if kind == "case":
            locks.append(lock)
            if len(locks) == 2:
                other_waiting.set()
        return lock

    monkeypatch.setattr(Backup, "write_lock", observe_lock)

    async def scenario():
        start = tools.import_from_zebrunner if fresh_import else tools.backfill_from_zebrunner
        first = asyncio.create_task(start(_qa_context("first"), URL, dry_run=False))
        second = None
        try:
            assert await asyncio.to_thread(downloading.wait, 5)
            second = asyncio.create_task(tools.backfill_from_zebrunner(_qa_context("second"), URL, dry_run=False))
            assert await asyncio.to_thread(other_waiting.wait, 5)
            assert locks[0] is locks[1] and locks[0].locked()
        finally:
            resume.set()
            reports = await asyncio.gather(first, *([second] if second is not None else []))
        assert "files written: 2" in reports[0] and "Nothing to do." in reports[1]
        assert downloads == [("first", FIRST), ("first", SECOND)]
        assert len(kiwi.db["Attachment"]) == 2
        assert sum(method == "TestCase.update" for method, _ in kiwi.writes) == 2  # fields once, text once

    asyncio.run(scenario())


def test_backfill_fills_fields_once_and_never_overwrites_them():
    kiwi = FakeKiwi()
    long = [{"source": "JIRA", "reference": f"TASK-{i:03d}-" + "x" * 20} for i in range(12)]
    source = pivot(source_case(
        description="", preConditions="", postConditions="", attachments=[], steps=[], requirements=long,
        deprecated=False, automationState="Manual",
        customField={"severity": "Medium", "qaseSeverity": "Major", "qaseId": "584", "qaseAuthor": SPECIAL,
                     "multi": ["a", "b"], "empty": [], "qaseStatus": "Actual"},
    ))
    import_pivot(kiwi, source, False)  # an older backup: case and key tag only
    before = deepcopy(kiwi.writes)

    report, _ = run(kiwi, source, dry_run=True, backfill=True)
    assert kiwi.writes == before
    assert "DEMO-1: add tag 'severity:Medium', add tag 'severity:Major', set requirement, set notes" in report

    run(kiwi, source, backfill=True)
    case = kiwi.call("TestCase.filter", {"tag__name": "DEMO-1"})[0]
    full = [f"JIRA {item['reference']}" for item in long]
    assert len(case["requirement"]) <= 255 and ", ".join(full).startswith(case["requirement"])
    assert case["requirement"].endswith("x")  # whole entries only
    assert case["notes"] == (
        "[Zebrunner]\nmulti: a, b;\n" + f"qaseAuthor: {SPECIAL};\nqaseId: 584;\n"
        + "requirements: " + ", ".join(full)
    )
    assert {"severity:Medium", "severity:Major"} <= {
        t["name"] for t in kiwi.call("Tag.filter", {"case": case["id"]})
    }
    before = deepcopy(kiwi.writes)
    report, _ = run(kiwi, source, backfill=True)
    assert kiwi.writes == before and "Nothing to do." in report

    kiwi.call("TestCase.update", case["id"], {"notes": "written by QA"})
    before = deepcopy(kiwi.writes)
    report, _ = run(kiwi, source, backfill=True)
    assert kiwi.writes == before
    assert "notes left as is (already filled in Kiwi): 1 (DEMO-1)" in report
