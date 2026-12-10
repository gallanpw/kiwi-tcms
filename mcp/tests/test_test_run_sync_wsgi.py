"""Run sync against Kiwi's WSGI app when Kiwi sources and dependencies are on PYTHONPATH."""
import asyncio
import importlib.util
import json
from copy import deepcopy
from pathlib import Path

import httpx
import pytest

import kaspin_kiwi_mcp
from kaspin_kiwi_mcp.core.kiwi import KiwiClient
from kaspin_kiwi_mcp.test_run.backup import tools as backup
from kaspin_kiwi_mcp.test_run.sync import tools as sync
from test_test_run import PNG, PNG_METADATA, URL, UUID1, UUID2

pytestmark = pytest.mark.skipif(
    not all(importlib.util.find_spec(module) for module in ("django", "tcms")),
    reason="Kiwi sources and Django dependencies are required on PYTHONPATH",
)


def test_sync_through_real_kiwi_wsgi(tmp_path, monkeypatch):
    from django.conf import settings
    from django.core.management import call_command

    from tcms.settings import common

    database = tmp_path / "kiwi.sqlite3"
    media = tmp_path / "uploads"
    overrides = {name: getattr(common, name) for name in vars(common) if name.isupper()}
    overrides.update(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": str(database)}},
        TEMP_DIR=tmp_path, MEDIA_ROOT=str(media), ALLOWED_HOSTS=["kiwi.invalid"], ANONYMOUS_ANALYTICS=False,
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
        MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}},
        PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    )
    settings.configure(**overrides)
    from tcms.wsgi import application

    from attachments.models import Attachment
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Permission
    from django_comments.models import Comment
    from tcms.management.models import Build, Classification, Priority, Product, Tag, Version
    from tcms.testcases.models import Category, TestCase, TestCaseStatus
    from tcms.testplans.models import PlanType, TestPlan
    from tcms.testruns.models import TestExecution

    assert Path(kaspin_kiwi_mcp.__file__).resolve().is_relative_to(Path(__file__).resolve().parents[1])
    call_command("migrate", verbosity=0, interactive=False)
    assert database.is_file()
    users = get_user_model()
    executor = users.objects.create_user(username="executor", password="executor-test-password")
    qa = users.objects.create_user(username="qa", password="qa-test-password")
    for app, codenames in {
        "management": "view_product view_tag view_version view_build",
        "testplans": "view_testplan",
        "testcases": "view_testcase",
        "testruns": "view_testrun add_testrun change_testrun view_testexecutionstatus view_testexecution "
                    "add_testexecution change_testexecution delete_testexecution view_property add_property",
        "django_comments": "view_comment add_comment",
        "attachments": "view_attachment add_attachment",
    }.items():
        qa.user_permissions.add(*Permission.objects.filter(content_type__app_label=app, codename__in=codenames.split()))

    classification = Classification.objects.create(name="Test classification")
    product = Product.objects.create(name="DEMO", classification=classification)
    version, _ = Version.objects.get_or_create(product=product, value="unspecified")
    plan = TestPlan.objects.create(name="Imported suite", product=product, product_version=version, author=qa,
                                   type=PlanType.objects.first())
    Build.objects.get_or_create(version=version, name="unspecified", defaults={"is_active": True})
    category = Category.objects.create(product=product, name="Suite")
    confirmed = TestCaseStatus.objects.get(name="CONFIRMED")

    def make_case(name, tag=True):
        case = TestCase.objects.create(summary=name, category=category, case_status=confirmed, author=qa,
                                       priority=Priority.objects.first())
        plan.add_case(case)
        if tag:
            case.add_tag(Tag.objects.create(name=name))
        return case

    cases = {i: make_case(f"DEMO-{i}", tag=i != 8) for i in range(1, 10)}
    foreign_product = Product.objects.create(name="FOREIGN", classification=classification)
    foreign_category = Category.objects.create(product=foreign_product, name="Foreign suite")
    foreign = TestCase.objects.create(summary="Foreign", category=foreign_category, case_status=confirmed, author=qa,
                                      priority=Priority.objects.first())
    foreign.add_tag(Tag.objects.get(name="DEMO-1"))
    source = {"title": "QA run", "createdAt": "2026-10-22T17:16:26Z", "closed": True}
    status_args = {"1": "Passed", "2": "Untested", "3": "Passed", "4": "Untested", "6": "Untested"}

    def item(i, status, **result):
        return {"testCase": {"key": f"DEMO-{i}"}, "result": {"status": {"name": status}, **result}}

    items = [item(i, status) for i, status in status_args.items()]
    requests = []

    def inspect_request(request):
        assert request.url.host == "kiwi.invalid"
        payload = json.loads(request.content)
        requests.append((payload["method"], payload["params"]))

    def client():
        kiwi = KiwiClient("https://kiwi.invalid", "qa", "qa-test-password", transport=httpx.WSGITransport(app=application))
        kiwi.http.event_hooks["request"].append(inspect_request)
        return kiwi.login()

    async def login(_creds):
        return await asyncio.to_thread(client)

    async def fetch(*_args, **_kwargs):
        return deepcopy((source, items))

    async def metadata(*_args):
        return {uuid: PNG_METADATA for uuid in (UUID1, UUID2)}

    async def image(*_args):
        return PNG

    for key, value in {
        "KIWI_USERNAME": "qa", "KIWI_PASSWORD": "qa-test-password", "KIWI_TEST_RUN_USER": executor.username,
        "ZEBRUNNER_URL": "https://sample.zebrunner.com", "ZEBRUNNER_USERNAME": "zeb",
        "ZEBRUNNER_API_TOKEN": "fake-zebrunner-token",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(backup, "_login", login)
    monkeypatch.setattr(sync, "_login", login)
    monkeypatch.setattr(backup.zebrunner, "fetch_run", fetch)
    monkeypatch.setattr(backup.zebrunner, "fetch_file_metadata", metadata)
    monkeypatch.setattr(sync, "fetch_image", image)

    assert "imported" in asyncio.run(backup.import_test_run_from_zebrunner(None, URL, False))
    kiwi = client()
    run, = kiwi.call("TestRun.filter", {"plan__product": product.pk, "notes__contains": "/test-runs/395"})
    rows = {row["case"]: row for row in kiwi.call("TestExecution.filter", {"run": run["id"]})}
    to_delete = rows[cases[3].pk]["id"]
    kiwi.call("TestExecution.add_comment", to_delete, "old result")
    kiwi.call("TestExecution.add_attachment", to_delete, "old.png", PNG.data)
    old_file = next(path for path in media.rglob("old.png"))
    assert old_file.is_file()

    # Same parameters as testExecutionUpdateArgs in testruns/static/testruns/js/get.js.
    passed = rows[cases[1].pk]["status"]
    hand = rows[cases[2].pk]["id"]
    kiwi.call("TestExecution.update", hand, {"status": passed, "stop_date": "2026-10-29 13:04:00"})
    manual, = kiwi.call("TestRun.add_case", run["id"], cases[7].pk)
    untagged, = kiwi.call("TestRun.add_case", run["id"], cases[8].pk)
    # An unrelated run may contain the same case.
    other = kiwi.call("TestRun.create", {"summary": "Local", "plan": plan.pk, "build": run["build"],
                                        "manager": qa.pk, "default_tester": qa.pk})
    other_row, = kiwi.call("TestRun.add_case", other["id"], cases[3].pk)
    before = {row["id"]: row for row in kiwi.call("TestExecution.filter", {"run": run["id"]})}
    assert before[hand]["tested_by"] == qa.pk and before[hand]["stop_date"]
    assert before[manual["id"]]["assignee"] == executor.pk and before[manual["id"]]["tested_by"] is None

    source["title"] = "New Zebrunner title"
    source["environment"] = {"name": "Staging"}
    screenshot = f"![screenshot](https://sample.zebrunner.com/files/{UUID1})"
    items[:] = [
        item(1, "Untested"), item(2, "Untested", details="Do not copy onto a hand edit",
                                  attachments=[{"fileUuid": UUID2}]),
        item(4, "Failed", details=screenshot, attachments=[{"fileUuid": UUID2}]),
        item(5, "Untested"), item(6, "Untested"),
    ]

    def call(dry=True, remove=False):
        return asyncio.run(sync.sync_test_run_from_zebrunner(None, URL, dry, remove))

    start = len(requests)
    preview = call(remove=True)
    assert all(method.split(".")[1] in {"login", "filter", "properties", "history", "get_comments", "list_attachments"}
               for method, _ in requests[start:])
    assert all(text in preview for text in ("DEMO-1: PASSED -> IDLE", "DEMO-2: skipped, edited in Kiwi",
                                           "DEMO-4: IDLE -> FAILED", "DEMO-5: new execution IDLE",
                                           "DEMO-3: execution", "Title differs", "DEMO-7", "has no DEMO case key tag"))
    assert "sync complete" in call(False)
    assert TestExecution.objects.filter(pk=to_delete).exists()
    second = call(remove=True)
    assert "Removal candidates (permanent) (1)" in second, second
    assert "Status changes" not in second and "New comments" not in second, second
    start = len(requests)
    assert "Executions removed (1)" in call(False, True)
    assert [args for method, args in requests[start:] if method == "TestExecution.remove"] == [
        [{"pk": to_delete, "run": run["id"]}],
    ]
    assert not TestExecution.objects.filter(pk=to_delete).exists()
    assert not Comment.objects.filter(object_pk=str(to_delete), comment="old result").exists()
    assert not Attachment.objects.filter(object_id=str(to_delete), content_type__model="testexecution").exists()
    assert not old_file.exists()
    assert TestExecution.objects.filter(pk=other_row["id"], run=other["id"]).exists()

    after = {row["case"]: row for row in kiwi.call("TestExecution.filter", {"run": run["id"]})}
    idle = after[cases[1].pk]
    assert idle["status__name"] == "IDLE" and idle["assignee"] is None and idle["tested_by"] is None
    failed = after[cases[4].pk]
    assert failed["status__name"] == "FAILED" and failed["assignee"] == failed["tested_by"] == executor.pk
    assert failed["build"] == run["build"] and failed["start_date"] is None and failed["stop_date"] is None
    new = after[cases[5].pk]
    assert new["sortkey"] > max(row["sortkey"] for row in before.values())
    assert new["case_text_version"] == cases[5].history.latest().history_id
    assert new["assignee"] is None and new["tested_by"] is None
    assert after[cases[2].pk] == before[hand] and kiwi.call("TestExecution.get_comments", hand) == []
    assert kiwi.call("TestExecution.list_attachments", hand) == []
    assert after[cases[7].pk] == before[manual["id"]]
    assert after[cases[8].pk] == before[untagged["id"]]
    assert len(kiwi.call("TestExecution.get_comments", failed["id"])) == 1
    assert len(kiwi.call("TestExecution.list_attachments", failed["id"])) == 2
    assert [(p["name"], p["value"]) for p in kiwi.call("TestRun.properties", {"run": run["id"]})] == [
        ("Environment", "Staging"),
    ]
    assert kiwi.call("TestRun.filter", {"pk": run["id"]}) == [run]
    assert "No changes to apply." in call(remove=True)
    start = len(requests)
    assert "sync complete" in call(False, True)
    assert not [method for method, _ in requests[start:] if method.endswith(
        (".update", ".create", ".remove", ".add_comment", ".add_attachment", ".add_property")
    )]
