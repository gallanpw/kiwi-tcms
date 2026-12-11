"""Exercise the importer and case sync through Kiwi's WSGI JSON-RPC endpoint."""
import asyncio
import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

import kaspin_kiwi_mcp
from kaspin_kiwi_mcp.core.kiwi import KiwiClient
from kaspin_kiwi_mcp.test_case.backup.completeness import Backup
from kaspin_kiwi_mcp.test_case.backup.zebrunner import build_tree, to_pivot_case
from kaspin_kiwi_mcp.test_case.common import importer
from kaspin_kiwi_mcp.test_case.common.importer import import_pivot, new_report
from kaspin_kiwi_mcp.test_case.sync import tools

from test_backup_completeness import BASE, FIRST, PARAMETERS, SPECIAL, image, metadata
from test_test_case_sync import Source, install, run_preview, source_case, suite

PROJECT = "CAS"
URL = BASE + f"/projects/{PROJECT}/test-cases"


def test_real_kiwi_case_preview(kiwi_wsgi, monkeypatch):
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Permission
    from django.utils import timezone
    from tcms.management.models import Priority
    from tcms.testcases.forms import TestCaseForm
    from tcms.testcases.models import Category, TestCase, TestCaseStatus
    from tcms.testplans.models import TestPlan

    application, media = kiwi_wsgi
    assert Path(kaspin_kiwi_mcp.__file__).resolve().is_relative_to(Path(__file__).resolve().parents[1])
    users = get_user_model()
    users.objects.create_superuser(username="case-importer", password="import-pass")
    reader = users.objects.create_user(username="reader", password="kiwi-pass")
    for permission in (
        "management.view_product", "management.view_tag", "management.view_priority",
        "testplans.view_testplan", "testcases.view_testcase", "testcases.view_testcasestatus",
        "attachments.view_attachment", "django_comments.view_comment", "testcases.view_category",
    ):
        app, codename = permission.split(".")
        reader.user_permissions.add(Permission.objects.get(content_type__app_label=app, codename=codename))

    calls = []

    def client(name, password):
        kiwi = KiwiClient("https://kiwi.invalid", name, password, transport=httpx.WSGITransport(app=application))

        def record(request):
            assert request.url.host == "kiwi.invalid"
            payload = json.loads(request.content)
            calls.extend((entry["method"], entry["params"]) for entry in
                         (payload if isinstance(payload, list) else [payload]))

        kiwi.http.event_hooks["request"].append(record)
        return kiwi.login()

    now = timezone.now()
    original = (now - timedelta(days=4)).isoformat()

    def source(n, sid=15, **fields):
        return source_case(n, sid, key=f"{PROJECT}-{n}", lastModifiedAt=original, **fields)

    rich = {
        "title": f"  Title {SPECIAL} 🧪  ",
        "description": f"First line\r\nSecond line {SPECIAL} 🙂 ![image](<{BASE}/files/{FIRST}>)",
        "preConditions": f"Setup {SPECIAL}\r\nNext",
        "steps": [
            {"action": "Start\r\nContinue", "expectedResult": "First", "attachments": [{"fileUuid": FIRST}]},
            {"action": "", "expectedResult": ""},
            {"action": "Finish", "expectedResult": f"Result {SPECIAL}😀"},
        ],
        "requirements": [{"source": "JIRA", "reference": f"REQ {SPECIAL}"}],
        "customField": {"qaseParameters": PARAMETERS, "qaseTags": f"positive\n{SPECIAL}", "qaseType": f"Type {SPECIAL}"},
        "postConditions": "Clean up\r\nDone  ",
        "priority": {"name": "High"},
        "draft": True,
    }
    items = [source(1, **rich), *[source(n) for n in range(2, 8)], source(9, **rich), source(10), source(12),
             source(13, requirements=["Original requirement"]), source(14, 19)]
    suites = [suite(15, "Core"), suite(150, "Old parent"), suite(16, "Old child", 150),
              suite(17, "Destination"), suite(18, "Marker description"), suite(19, "Category suite"), suite(20, "Gone suite")]
    zeb = Source(suites, items, PROJECT)
    admin = client("case-importer", "import-pass")
    install(monkeypatch, admin, zeb)

    async def login(_creds):
        return await asyncio.to_thread(client, "reader", "kiwi-pass")

    monkeypatch.setattr(tools, "_login", login)

    def pivot(cases):
        return {"product": PROJECT, "suites": build_tree(suites, None),
                "cases": [to_pivot_case(item) for item in cases], "file_metadata": {FIRST: metadata()}}

    def read():
        start = len(calls)
        report = asyncio.run(run_preview(URL))
        assert all(method == "Auth.login" or method in tools.ReadOnlyKiwi.allowed for method, _ in calls[start:])
        return report, calls[start:]

    def imported_case(n):
        return TestCase.objects.get(tag__name=f"{PROJECT}-{n}")

    current_pivot = pivot([item for item in items if item["id"] != 9])
    report = new_report(current_pivot, False)
    features = Backup(current_pivot, report, BASE, lambda _: image())
    import_pivot(admin, current_pivot, False, report, backup=features)
    assert not features.failures and features.written["inline links"]
    assert FIRST in imported_case(1).text and "/files/" not in imported_case(1).text
    assert any(media.rglob(f"*{FIRST}*"))

    # Use real importer without the newer backup features, then real backfill.
    old_pivot = pivot([items[7]])
    import_pivot(admin, old_pivot, False)
    legacy = imported_case(9)
    legacy.history.all().update(history_date=now - timedelta(days=3))
    assert "**Parameters**" not in legacy.text and not legacy.requirement
    report = new_report(old_pivot, False)
    backfill = Backup(old_pivot, report, BASE, lambda _: image(), backfill=True)
    backfill.backfill(admin, old_pivot, report)
    assert not backfill.failures and backfill.written["parameters"] == [f"{PROJECT}-9"]
    legacy.refresh_from_db()
    assert "**Parameters**" in legacy.text and "/files/" not in legacy.text and legacy.requirement

    report, reads = read()
    assert "Unchanged cases (12)" in report and "Unchanged suites (7)" in report, report
    assert [args[0] for method, args in reads if method == "TestCase.list_attachments"] == [
        imported_case(1).pk, legacy.pk,
    ]
    assert not [method for method, _ in reads if method == "TestCase.history"]

    # Actual web edit form uses Django's CharField cleaning. Submit as a browser
    # textarea would, with CRLF; keep HTML entities and emoji literal.
    first = imported_case(1)
    form = TestCaseForm(instance=first)
    data = {name: form.initial.get(name) for name in form.fields}
    data.update(product=first.category.product_id, text="  " + first.text.replace("\r\n", "\n").replace("\n", "\r\n") + "  ",
                notes=(first.notes or "").replace("\n", "\r\n"))
    form = TestCaseForm(data, instance=first)
    form.populate(first.category.product_id)
    assert form.is_valid(), form.errors
    form.save()
    first.refresh_from_db()
    assert "\r\n" in first.text and "&amp;" in first.text
    assert "Unchanged cases (12)" in read()[0]

    # Force history comparison after the form re-save. The re-save and original
    # importer attachment rewrite belong to the base; only the source title changes.
    items[0].update(title="Title from Zebrunner", lastModifiedAt=now.isoformat())
    items[1].update(title="Source update", lastModifiedAt=now.isoformat())
    items[2].update(description="Source conflict", lastModifiedAt=now.isoformat())
    admin.call("TestCase.update", imported_case(3).pk, {"text": "Kiwi conflict"})
    admin.call("TestCase.update", imported_case(4).pk, {"summary": "Kiwi edit"})
    items[4]["deleted"] = True
    items[5].update(testSuite={"id": 17}, lastModifiedAt=now.isoformat())
    items.pop(6)
    items[6].update(title="Backfilled case update", requirements=["Changed after backfill"], lastModifiedAt=now.isoformat())
    items[-2].update(requirements=["Changed after import"], lastModifiedAt=now.isoformat())
    # Older imports omit Parameters. An old source timestamp keeps this format difference.
    old_format = source(11, customField={"qaseParameters": "example"})
    import_pivot(admin, pivot([old_format]), False)
    items.append(old_format)
    disabled = imported_case(10)
    admin.call("TestCase.update", disabled.pk, {"case_status": TestCaseStatus.objects.get(name="DISABLED").pk})
    admin.call("TestCase.update", imported_case(12).pk, {"priority": Priority.objects.get(value="P2").pk})
    qa_category = Category.objects.create(product_id=first.category.product_id, name="Only in Kiwi")
    # TestCase.filter reads historical snapshots, so exercise a real category save.
    admin.call("TestCase.update", imported_case(4).pk, {"category": qa_category.pk})
    category = imported_case(14).category
    category.name = "Renamed by QA"
    category.save()
    suites[2].update(title="Renamed child", parentSuiteId=17)
    suites[4]["description"] = "Description from source"
    suites.pop()
    extra_plan = TestPlan.objects.get(product_id=first.category.product_id, name="Destination")
    extra_plan.add_case(imported_case(2))  # Extra plan link must be ignored.

    before = list(TestCase.history.values())
    plan_before = list(TestPlan.objects.values())
    report, reads = read()
    for line in (
        "CAS-1: will update (title)", "CAS-2: will update (title)", "CAS-3: conflict (text)",
        "CAS-4: edited in Kiwi, kept (title, category)", "CAS-5: trashed in Zebrunner, would be set DISABLED",
        "CAS-6: will update (category) | moved to suite 17", "CAS-7: gone, report only",
        "CAS-9: will update (title, requirement)", "CAS-10: DISABLED in Kiwi, left as is",
        "CAS-11: format difference, kept (text)", "CAS-12: edited in Kiwi, kept (priority)",
        "CAS-13: will update (requirement)", "CAS-14: edited in Kiwi, kept (category)",
        'suite 16 "Renamed child": renamed from "Old child" | moved to suite 17',
        'suite 18 "Marker description": description would be filled', 'suite 20 "Gone suite": gone (would be deactivated)',
    ):
        assert line in report, report
    assert "CAS-2: will update (title) | moved" not in report
    assert any(method == "Priority.filter" for method, _ in reads)
    assert list(TestCase.history.values()) == before and list(TestPlan.objects.values()) == plan_before
    admin.http.close()


@pytest.fixture
def imported_suites(kiwi_wsgi, monkeypatch):
    from django.contrib.auth import get_user_model
    from django.utils import timezone
    from tcms.testplans.models import TestPlan

    application, _ = kiwi_wsgi
    user, _ = get_user_model().objects.get_or_create(
        username="suite-reviewer", defaults={"is_staff": True, "is_superuser": True},
    )
    user.set_password("review-pass")
    user.save()

    def client():
        return KiwiClient("https://kiwi.invalid", user.username, "review-pass",
                          transport=httpx.WSGITransport(app=application)).login()

    admin = client()

    async def login(_creds):
        return await asyncio.to_thread(client)

    def setup(project, suites, membership, *, markerless=False):
        original = (timezone.now() - timedelta(days=4)).isoformat()
        items = [source_case(n, sid, key=f"{project}-{n}", lastModifiedAt=original) for n, sid in membership]
        zeb = Source(suites, items, project)
        install(monkeypatch, admin, zeb)
        monkeypatch.setattr(tools, "_login", login)
        pivot = {"product": project, "suites": build_tree(suites, None),
                 "cases": [to_pivot_case(item) for item in items]}
        report = new_report(pivot, False)
        import_pivot(admin, pivot, False, report, backup=Backup(pivot, report, BASE))
        plans = TestPlan.objects.filter(product__name=project)
        if markerless:
            plans.update(text="")
        url = BASE + f"/projects/{project}/test-cases"
        return zeb, plans, url

    yield setup, admin
    admin.http.close()


def test_markerless_suite_matching_ignores_qa_plan(imported_suites):
    from tcms.testcases.models import TestCase
    from tcms.testplans.models import TestPlan

    setup, _ = imported_suites
    suites = [suite(1, "Login"), suite(2, "Checkout"), suite(3, "Account")]
    zeb, plans, url = setup("QAEXTRA", suites, [(1, 1), (2, 1), (3, 1), (4, 2), (5, 2)], markerless=True)
    assert "Unchanged cases (5)" in asyncio.run(run_preview(url))
    login = plans.get(name="Login")
    extra = TestPlan.objects.create(
        name="Regression by QA", product=login.product, product_version=login.product_version,
        type=login.type, author=login.author, text="",
    )
    for n in (1, 2, 3, 4):
        extra.add_case(TestCase.objects.get(tag__name=f"QAEXTRA-{n}"))

    report = asyncio.run(run_preview(url))
    assert "Unchanged cases (5)" in report and "Ambiguous cases (" not in report, report
    assert 'suite 1 "Login": matched without a marker' in report
    assert 'suite 2 "Checkout": matched without a marker' in report
    assert "Regression by QA" not in report

    zeb.suites[0].update(title="Login V2", parentSuiteId=3)
    report = asyncio.run(run_preview(url))
    assert 'suite 1 "Login V2": renamed from "Login" | moved to suite 3 | matched without a marker' in report
    assert "QAEXTRA-1: will update (category)" in report and "Unchanged cases (2)" in report


@pytest.mark.parametrize("single_case", [False, True], ids=["project", "case-url"])
def test_markerless_move_uses_destination_plan(imported_suites, single_case):
    setup, _ = imported_suites
    project = "ONEMOVE" if single_case else "PROJMOVE"
    membership = [(1, 1), (2, 1), (4, 2)] if single_case else [(1, 1), (2, 1), (3, 1), (4, 2), (5, 2)]
    zeb, plans, url = setup(project, [suite(1, "Login"), suite(2, "Checkout")], membership, markerless=True)
    assert f"Unchanged cases ({len(membership)})" in asyncio.run(run_preview(url))
    moved = 1 if single_case else 3
    item = next(item for item in zeb.items if item["id"] == moved)
    item["testSuite"] = {"id": 2}  # Zebrunner can move a case without changing lastModifiedAt.
    login_plan = plans.get(name="Login")
    zeb.reads.clear()
    report = asyncio.run(run_preview(f"{url}?caseId={moved}" if single_case else url))
    assert (f'{project}-{moved}: will update (category) | moved to suite 2 from Kiwi plan {login_plan.pk}, '
            'category "Checkout"') in report, report
    if single_case:
        assert [expression for _, method, expression in zeb.reads if method == "list_test_cases"] == ["id = 1"]
        assert "1/1 cases checked" in report
    else:
        assert "Unchanged cases (4)" in report
        assert 'suite 1 "Login": matched without a marker' in report
        assert 'suite 2 "Checkout": matched without a marker' in report


def test_category_follows_renamed_suite_with_kiwi_edits(imported_suites):
    from tcms.testcases.models import Category, TestCase

    setup, admin = imported_suites
    suites = [suite(1, "Promo"), suite(2, "Returning")]
    _, plans, url = setup("RENAMED", suites, [(1, 1), (2, 1), (3, 1), (4, 2)])
    assert "Unchanged cases (4)" in asyncio.run(run_preview(url))
    suites[0]["title"] = "Promosi"
    suites[1]["title"] = "Returning V2"
    admin.call("TestCase.update", TestCase.objects.get(tag__name="RENAMED-2").pk, {"summary": "QA title"})
    category = Category.objects.create(product=plans.get(name="Promo").product, name="Assigned by QA")
    admin.call("TestCase.update", TestCase.objects.get(tag__name="RENAMED-3").pk, {"category": category.pk})
    Category.objects.filter(pk=TestCase.objects.get(tag__name="RENAMED-4").category_id).update(name="Renamed by QA")
    report = asyncio.run(run_preview(url))
    assert "RENAMED-1: will update (category)" in report
    assert "RENAMED-2: edited in Kiwi, kept (title) | will update (category)" in report
    assert "RENAMED-3: edited in Kiwi, kept (category)" in report
    assert "RENAMED-4: edited in Kiwi, kept (category)" in report
    assert "Conflicts (" not in report and "Format differences (" not in report


def test_same_named_siblings_share_one_plan(imported_suites):
    setup, _ = imported_suites
    suites = [suite(1, "Root"), suite(2, "Negative", 1), suite(3, "Negative", 1),
              suite(4, "Separate"), suite(5, "Negative", 4)]
    _, plans, url = setup("SHARED", suites, [(1, 2), (2, 2), (3, 3), (4, 3), (5, 5)])
    shared = plans.get(parent__name="Root", name="Negative")
    assert shared.cases.count() == 4 and plans.get(parent__name="Separate", name="Negative").cases.count() == 1
    line = f'suites 2, 3 "Negative": share Kiwi plan {shared.pk} (report only)'
    for unmark in (False, True):
        if unmark:
            plans.update(text="")
        report = asyncio.run(run_preview(url))
        assert report.count(line) == 1 and "Unchanged cases (5)" in report, report
        assert "New suites (" not in report and "Case moves (" not in report
        assert 'suite 2 "Negative":' not in report and 'suite 3 "Negative":' not in report
        assert ('suite 5 "Negative": matched without a marker' in report) == unmark
    assert "Write failures (0)" in write(url)
    shared.refresh_from_db()
    assert shared.text == "" and shared.cases.count() == 4


def sync(url, **options):
    return asyncio.run(run_preview(url, **options))


def write(url, **options):
    return sync(url, dry_run=False, **options)


def enable_images(monkeypatch, zeb):
    async def call(method, **args):
        assert method == "list_files_metadata" and args["fileUuids"] == [FIRST]
        return {"items": [{"uuid": FIRST, **metadata()}]}

    async def download(uuid):
        assert uuid == FIRST
        return image()

    monkeypatch.setattr(zeb, "call", call, raising=False)
    monkeypatch.setattr(zeb, "image", download, raising=False)


def test_write_suite_and_case_changes_and_preserve_execution(imported_suites, monkeypatch):
    from django.utils import timezone
    from tcms.management.models import Build
    from tcms.testcases.models import TestCase, TestCaseStatus
    from tcms.testplans.models import TestPlan
    from tcms.testruns.models import TestExecution, TestRun

    setup, admin = imported_suites
    project = "WRITES"
    suites = [suite(1, "Root"), suite(2, "Child", 1), suite(3, "Gone"),
              suite(4, "Markerless"), suite(5, "Fill")]
    zeb, plans, url = setup(project, suites, [(1, 1), (2, 1), (3, 1), (4, 4)])
    enable_images(monkeypatch, zeb)
    root, child = plans.get(name="Root"), plans.get(name="Child")
    plans.filter(name="Fill").update(text="")
    markerless = plans.get(name="Markerless")
    markerless.text = "QA plan text"
    markerless.save()

    def case(n):
        return TestCase.objects.get(tag__name=f"{project}-{n}")

    old_case = case(1)
    old_text = old_case.text
    extra = TestPlan.objects.create(name="QA extras", product=root.product, product_version=root.product_version,
                                    author=root.author, type=root.type)
    extra.add_case(old_case)
    build = Build.objects.filter(version=root.product_version).first()
    run = admin.call("TestRun.create", {"summary": "Existing run", "plan": root.pk, "build": build.pk,
                                       "manager": root.author_id})
    admin.call("TestRun.add_case", run["id"], old_case.pk)
    execution = TestExecution.objects.get(run_id=run["id"], case=old_case)
    version = execution.case_text_version

    suites[0].update(title="Root renamed", parentSuiteId=2)
    suites[1]["parentSuiteId"] = None  # Swap: old child must be detached first.
    suites.remove(suites[2])
    suites[-1]["description"] = "New description"
    suites.extend([suite(6, "New parent", 2), suite(7, "New child", 6)])
    now = timezone.now().isoformat()
    zeb.items[0].update(testSuite={"id": 2}, title="Updated", priority={"name": "High"},
                        description=f"New ![]({BASE}/files/{FIRST})", lastModifiedAt=now)
    zeb.items[1]["deleted"] = True
    admin.call("TestCase.update", case(2).pk, {"case_status": TestCaseStatus.objects.get(name="PROPOSED").pk})
    admin.call("TestCase.update", case(3).pk, {"case_status": TestCaseStatus.objects.get(name="DISABLED").pk})
    zeb.items.append(source_case(5, 7, key=f"{project}-5", lastModifiedAt=now,
                                 description=f"New ![]({BASE}/files/{FIRST})", requirements=["REQ-5"],
                                 customField={"qaseTags": "new-tag", "qaseType": "Custom"}))
    preview = sync(url)
    assert "will update (title, text, priority, category)" in preview
    assert "matched without a marker" in preview and "would be deactivated" in preview
    report = write(url)
    assert "Write failures (0)" in report, report
    assert "moved to project root" in report and "added marker" in report and "deactivated" in report
    root.refresh_from_db()
    child.refresh_from_db()
    markerless.refresh_from_db()
    assert root.parent_id == child.pk and child.parent_id is None and root.name == "Root renamed"
    assert not plans.get(name="Gone").is_active
    assert "New description" in plans.get(name="Fill").text
    assert markerless.text == "QA plan text\n\nImported from Zebrunner suite 4"
    new = case(5)
    assert new.requirement == "REQ-5" and new.notes == "[Zebrunner]\nqaseType: Custom"
    assert new.tag.filter(name="new-tag").exists() and new.extra_link is None
    assert new.plan.get().parent.parent_id == child.pk
    updated = case(1)
    assert set(updated.plan.values_list("id", flat=True)) == {child.pk, extra.pk}
    assert updated.category.name == "Child" and updated.priority.value == "P1"
    assert BASE not in updated.text and BASE not in new.text and FIRST in updated.text and FIRST in new.text
    execution.refresh_from_db()
    assert execution.case_text_version == version
    assert updated.get_text_with_version(version) == old_text != updated.text
    assert TestRun.objects.filter(pk=run["id"]).exists()
    assert case(2).case_status.name == "DISABLED"
    assert "Nothing to write." in sync(url)

    zeb.items[1].update(deleted=False, title="Updated while disabled", lastModifiedAt=timezone.now().isoformat())
    assert "would regain previous Kiwi status" in sync(url)
    assert "Write failures (0)" in write(url)
    assert case(2).case_status.name == "PROPOSED" and case(2).summary == "Updated while disabled"
    assert case(3).case_status.name == "DISABLED"
    admin.call("TestCase.update", case(2).pk, {"case_status": TestCaseStatus.objects.get(name="DISABLED").pk})
    assert "WRITES-2: DISABLED in Kiwi, left as is" in sync(url)


def test_case_base_advances_and_conflict_override(imported_suites):
    from django.utils import timezone
    from tcms.testcases.models import Category, TestCase

    setup, admin = imported_suites
    zeb, plans, url = setup("BASE", [suite(1, "Name"), suite(2, "Other")], [(1, 1), (2, 1)])
    record = TestCase.objects.get(tag__name="BASE-1")
    qa_category = Category.objects.create(product=record.category.product, name="QA category")
    admin.call("TestCase.update", record.pk, {"category": qa_category.pk})
    item = zeb.items[0]
    item.update(title="First update", lastModifiedAt=timezone.now().isoformat())
    first = write(url)
    assert "BASE-1: set summary" in first and "Kiwi category kept" in first, first
    item.update(title="Second update", lastModifiedAt=timezone.now().isoformat())
    assert "BASE-1: will update (title)" in sync(url)
    assert "Write failures (0)" in write(url)
    clean = sync(url)
    assert "Nothing to write." in clean and "edited in Kiwi, kept (category)" in clean
    record.refresh_from_db()
    assert record.summary == "Second update" and record.category_id == qa_category.pk

    admin.call("TestCase.update", record.pk, {"summary": "QA title"})
    assert "BASE-1: edited in Kiwi, kept (title, category)" in sync(url)
    item.update(title="Third update", lastModifiedAt=timezone.now().isoformat())
    assert "BASE-1: conflict (title)" in sync(url)
    assert "Written (0)" in write(url)
    one = url + "?caseId=1"
    assert "Kiwi edits will be overwritten" in sync(one, overwrite_conflicts=True)
    assert "Write failures (0)" in write(one, overwrite_conflicts=True)
    record.refresh_from_db()
    assert record.summary == "Third update" and record.category.name == "Name"
    item.update(testSuite={"id": 2})
    assert "Write failures (0)" in write(one)
    record.refresh_from_db()
    assert record.category.name == "Other" and record.plan.get().name == "Other"
    item.update(testSuite={"id": 1})
    assert "BASE-1: will update (category)" in sync(one)

    second = TestCase.objects.get(tag__name="BASE-2")
    admin.call("TestCase.update", second.pk, {"category": qa_category.pk})
    zeb.items[1]["testSuite"] = {"id": 2}
    report = write(url + "?caseId=2")
    assert "BASE-2: edited in Kiwi, kept (category) | moved to suite 2" in report, report
    second.refresh_from_db()
    assert second.category_id == qa_category.pk and second.plan.get().name == "Other"


def test_manual_case_move_and_stale_snapshots(imported_suites, monkeypatch):
    from django.utils import timezone
    from tcms.testcases.models import TestCase

    setup, admin = imported_suites
    suites = [suite(1, "Original"), suite(2, "Manual")]
    zeb, plans, url = setup("STALE", suites, [(1, 1), (2, 1), (3, 2)])
    first = TestCase.objects.get(tag__name="STALE-1")
    original, manual = plans.get(name="Original"), plans.get(name="Manual")
    admin.call("TestPlan.add_case", manual.pk, first.pk)
    admin.call("TestPlan.remove_case", original.pk, first.pk)
    assert "Kiwi suite move kept" in sync(url)
    assert "Kiwi suite move kept" in write(url)
    assert first.plan.get().pk == manual.pk

    suites[0]["description"] = "Fill after compare"
    for item in zeb.items[1:]:
        item.update(title="Source changed", lastModifiedAt=timezone.now().isoformat())
    apply = tools.Writer.apply

    def concurrent_edit(writer, items):
        admin.call("TestPlan.update", original.pk, {"text": original.text + "\n\nQA text"})
        third = TestCase.objects.get(tag__name="STALE-3")
        admin.call("TestCase.update", third.pk, {"summary": "QA text"})
        apply(writer, items)

    monkeypatch.setattr(tools.Writer, "apply", concurrent_edit)
    report = write(url)
    assert "changed after comparison" in report and "suite 1 was skipped" in report, report
    assert TestCase.objects.get(tag__name="STALE-3").summary == "QA text"
    assert TestCase.objects.get(tag__name="STALE-2").summary == "Case 2"
    assert plans.get(pk=original.pk).text.endswith("QA text")


@pytest.mark.parametrize("lose_response", [False, True], ids=["before-rpc", "after-rpc"])
def test_retry_each_mutation_in_real_kiwi(imported_suites, monkeypatch, lose_response):
    from django.utils import timezone
    from tcms.testcases.models import TestCase

    setup, admin = imported_suites
    call = tools.WriteKiwi.call
    writes = []
    fail_at = None

    def injected(client, method, *args):
        if method not in client.writes:
            return call(client, method, *args)
        writes.append(method)
        fail = len(writes) == fail_at
        if fail and not lose_response:
            raise ConnectionError(f"injected failure before {method}")
        result = call(client, method, *args)
        if fail:
            raise ConnectionError(f"injected failure after {method}")
        return result

    monkeypatch.setattr(tools.WriteKiwi, "call", injected)

    def prepare(index):
        project = f"RETRY{int(lose_response)}_{index}"
        suites = [suite(1, "Old"), suite(2, "Destination"), suite(3, "Retired")]
        zeb, plans, url = setup(project, suites, [(1, 1), (2, 1), (3, 1)])
        enable_images(monkeypatch, zeb)
        suites[0]["title"] = "Renamed"
        suites.pop()
        suites.extend([suite(4, "Added", 2), suite(5, "Nested", 4)])
        now = timezone.now().isoformat()
        zeb.items[0].update(title="Updated", testSuite={"id": 2},
                            description=f"![]({BASE}/files/{FIRST})", lastModifiedAt=now)
        zeb.items[2]["deleted"] = True
        zeb.items.append(source_case(4, 5, key=f"{project}-4", lastModifiedAt=now,
                                     customField={"qaseTags": "extra tag"}, requirements=["REQ"]))
        return zeb, plans, url

    def assert_converged(zeb, plans, url):
        assert plans.count() == 5
        assert plans.get(name="Nested").parent_id == plans.get(name="Added").pk
        assert not plans.get(name="Retired").is_active
        cases = TestCase.objects.filter(category__product__name=zeb.project)
        assert cases.count() == 4
        moved, renamed, trashed, created = [
            cases.get(tag__name=f"{zeb.project}-{n}") for n in (1, 2, 3, 4)
        ]
        assert moved.plan.get().name == moved.category.name == "Destination"
        assert moved.summary == "Updated" and FIRST in moved.text and BASE not in moved.text
        assert len(admin.call("TestCase.list_attachments", moved.pk)) == 1
        assert moved.tag.count() == 1
        assert renamed.plan.get().name == renamed.category.name == "Renamed"
        assert trashed.case_status.name == "DISABLED"
        assert created.requirement == "REQ" and created.tag.filter(name="extra tag").exists()
        assert created.plan.get().name == "Nested" and not created.extra_link
        assert "Nothing to write." in sync(url)

    zeb, plans, url = prepare(0)
    assert "Write failures (0)" in write(url)
    normal_writes = writes.copy()
    assert {"TestPlan.create", "TestPlan.update", "TestPlan.add_tag", "TestPlan.add_case", "TestPlan.remove_case",
            "TestCase.create", "TestCase.update", "TestCase.add_tag", "TestCase.add_attachment",
            "TestCase.add_comment", "Category.create"} == set(normal_writes)
    assert_converged(zeb, plans, url)

    for index, method in enumerate(normal_writes, 1):
        zeb, plans, url = prepare(index)
        writes.clear()
        fail_at = index
        report = write(url)
        assert f"injected failure {'after' if lose_response else 'before'} {method}" in report, (index, report)
        fail_at = None
        if lose_response and method == "TestCase.create":
            pivot = {"product": zeb.project, "suites": build_tree(zeb.suites, None),
                     "cases": [to_pivot_case(zeb.items[-1])]}
            imported = new_report(pivot, False)
            import_pivot(admin, pivot, False, imported, backup=Backup(pivot, imported, BASE))
            assert imported["cases_existing"] == [zeb.items[-1]["key"]]
        recovered = write(url)
        assert "Write failures (0)" in recovered, (index, method, recovered)
        assert "injected failure" not in recovered
        assert_converged(zeb, plans, url)
        zeb.items[0].update(title="Post-recovery edit", lastModifiedAt=timezone.now().isoformat())
        assert f"{zeb.project}-1: will update (title)" in sync(url), (index, method, recovered)


def test_single_case_creation_uses_matched_plan_id(imported_suites):
    from tcms.testcases.models import TestCase
    from tcms.testplans.models import TestPlan

    setup, _ = imported_suites
    zeb, plans, url = setup("MATCHID", [suite(1, "Home")], [])
    target = plans.get(name="Home")
    TestPlan.objects.create(name=target.name, product=target.product, product_version=target.product_version,
                            author=target.author, type=target.type)
    zeb.items.append(source_case(1, 1, key="MATCHID-1"))
    assert "Write failures (0)" in write(url + "?caseId=1")
    assert TestCase.objects.get(tag__name="MATCHID-1").plan.get().pk == target.pk
    assert plans.count() == 2


def test_single_case_can_create_its_missing_suite_chain(imported_suites):
    from tcms.testcases.models import TestCase

    setup, _ = imported_suites
    zeb, plans, url = setup("CHAIN", [], [])
    zeb.suites.extend([suite(1, "Parent"), suite(2, "Child", 1), suite(3, "Outside scope")])
    zeb.items.append(source_case(1, 2, key="CHAIN-1"))
    assert "New suites (2)" in sync(url + "?caseId=1")
    assert "Write failures (0)" in write(url + "?caseId=1")
    assert set(plans.values_list("name", flat=True)) == {"Parent", "Child"}
    assert TestCase.objects.get(tag__name="CHAIN-1").plan.get().parent.name == "Parent"


@pytest.mark.parametrize("method", ["Classification.create", "Product.create", "Version.create"])
@pytest.mark.parametrize("lose_response", [False, True], ids=["before-rpc", "after-rpc"])
def test_retry_missing_kiwi_product_or_version(imported_suites, monkeypatch, method, lose_response):
    from tcms.management.models import Classification, Product
    from tcms.testcases.models import TestCase
    from tcms.testplans.models import TestPlan

    setup, _ = imported_suites
    project = f"DEFAULT{method.split('.')[0].upper()}{int(lose_response)}"
    classification = f"Classification for {project}"
    monkeypatch.setattr(importer, "CLASSIFICATION", classification)
    if method == "Version.create":
        zeb, _, url = setup(project, [], [])
        Product.objects.get(name=project).version.filter(value="unspecified").update(value="Other")
    else:
        zeb, _, _ = setup(project + "_SEED", [], [])
        zeb.project = project
        # Leave the target product missing, and use a fresh importer classification.
        classification += " sync"
        monkeypatch.setattr(importer, "CLASSIFICATION", classification)
        url = BASE + f"/projects/{project}/test-cases"
    zeb.suites.append(suite(1, "Home"))
    zeb.items.append(source_case(1, 1, key=f"{project}-1"))
    call = tools.WriteKiwi.call
    armed = True

    def inject(client, rpc, *args):
        nonlocal armed
        fail = armed and rpc == method
        if fail:
            armed = False
            if not lose_response:
                raise ConnectionError(f"injected {method}")
        result = call(client, rpc, *args)
        if fail:
            raise ConnectionError(f"injected {method}")
        return result

    monkeypatch.setattr(tools.WriteKiwi, "call", inject)
    assert f"injected {method}" in write(url + "?caseId=1")
    recovered = write(url + "?caseId=1")
    assert "Write failures (0)" in recovered, recovered
    assert Classification.objects.filter(name=classification).count() == 1
    product = Product.objects.get(name=project)
    plan = TestPlan.objects.get(product=product, name="Home")
    assert product.version.filter(value="unspecified").count() == 1
    assert TestCase.objects.get(tag__name=f"{project}-1").plan.get().pk == plan.pk
    assert "Nothing to write." in sync(url)
