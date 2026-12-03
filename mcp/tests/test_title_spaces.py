import asyncio

import pytest

from kaspin_kiwi_mcp.coverage.report import ProjectCoverage
from kaspin_kiwi_mcp.coverage.source import Snapshot, Suite
from kaspin_kiwi_mcp.test_case.backup import tools as backup_tools
from kaspin_kiwi_mcp.test_case.common.importer import import_pivot
from kaspin_kiwi_mcp.test_case.create import tools as create_tools
from kaspin_kiwi_mcp.test_case.search import tools as search_tools
from kaspin_kiwi_mcp.test_case.update import tools as update_tools

from test_offline import FakeKiwi, _Ctx


class StrippingKiwi(FakeKiwi):
    """Model the RPC forms and exact filters for the fields under test."""

    def _dispatch(self, method, *args):
        if method == "Product.create":
            values = {**args[0], "name": args[0]["name"].strip()}
            if any(row["name"] == values["name"] for row in self.db["Product"]):
                raise ValueError("Internal error: [('name', ['Product with this Name already exists.'])]")
            args = (values,)
        if method == "Category.create":
            values = args[0]
            if any(row["product"] == values["product"] and row["name"] == values["name"].strip()
                   for row in self.db["Category"]):
                raise ValueError("Internal error: [('__all__', ['Category with this Product and Name already exists.'])]")
        return super()._dispatch(method, *args)

    def _save_case(self, row, values):
        if "summary" in values:
            values = {**values, "summary": values["summary"].strip()}
        super()._save_case(row, values)


def case(key="DEMO-1", title="First case"):
    return {"key": key, "suite": 5, "title": title, "priority": "High", "steps": []}


def pivot(title="Suite", *, product="DEMO"):
    return {"product": product, "suites": [{"id": 5, "parent": None, "title": title}], "cases": [case()]}


@pytest.mark.parametrize(("title", "stored"), [
    ("Ujung Spasi ", "Ujung Spasi"),
    (" Awal Spasi", "Awal Spasi"),
    ("\u2003\tSuite  \ufeffName\n\xa0", "Suite  \ufeffName"),
])
def test_padded_suite_reimport_and_coverage_agree(title, stored):
    kiwi = StrippingKiwi()
    source = pivot(title)
    assert import_pivot(kiwi, source, dry_run=False)["plans_new"] == 1
    plan, = kiwi.db["TestPlan"]
    assert plan["name"] == stored
    assert plan["text"] == "Imported from Zebrunner suite 5"

    snapshot = Snapshot((Suite(5, None, title, 0),), (("DEMO-1", 5),), 0, 0)
    coverage = ProjectCoverage(kiwi, "DEMO", snapshot, include_runs=False)
    assert coverage.totals[5].complete
    kiwi.writes.clear()
    preview = import_pivot(kiwi, source)
    assert preview["plans_new"] == 0
    assert preview["cases_new"] == []
    assert list(coverage.missing_keys(5)) == preview["cases_new"]
    assert kiwi.writes == []
    assert import_pivot(kiwi, source, dry_run=False)["plans_new"] == 0
    assert kiwi.writes == []


def test_reimport_adds_new_cases_to_existing_category_and_first_plan():
    kiwi = StrippingKiwi()
    source = pivot()
    import_pivot(kiwi, source, dry_run=False)
    first, = kiwi.db["TestPlan"]
    duplicate = {**first, "id": first["id"] + 1000}
    kiwi.db["TestPlan"].insert(0, duplicate)

    source["suites"][0]["title"] = "\xa0Suite "
    source["cases"].extend([case("DEMO-2", "Second case"), case("DEMO-3", "Third case")])
    result = import_pivot(kiwi, source, dry_run=False)
    assert result["plans_new"] == 0
    assert result["cases_new"] == ["DEMO-2", "DEMO-3"]
    assert kiwi.db["TestPlan"] == [duplicate, first]
    assert [row["name"] for row in kiwi.db["Category"]] == ["Suite"]
    assert [row["plans"] for row in kiwi.db["TestCase"]] == [[first["id"]]] * 3


def test_keyless_summary_lookup_uses_kiwi_form_value():
    kiwi = StrippingKiwi()
    source = pivot()
    source["cases"] = [case(None, "\xa0First  case\t")]
    import_pivot(kiwi, source, dry_run=False)
    assert kiwi.db["TestCase"][0]["summary"] == "First  case"

    source["cases"][0]["title"] = "\tFIRST  CASE\u2003"
    kiwi.writes.clear()
    for dry_run in (True, False):
        result = import_pivot(kiwi, source, dry_run=dry_run)
        assert result["cases_new"] == []
        assert result["cases_existing"] == ["\tFIRST  CASE\u2003"]
    assert kiwi.writes == []


def test_padded_product_creates_once_and_matches_on_reimport():
    kiwi = StrippingKiwi()
    source = pivot(product="\tDEMO\u2003")
    assert import_pivot(kiwi, source, dry_run=False)["product_new"]
    assert [row["name"] for row in kiwi.db["Product"]] == ["DEMO"]
    kiwi.writes.clear()
    for dry_run in (True, False):
        result = import_pivot(kiwi, source, dry_run=dry_run)
        assert result["product"] == source["product"]
        assert not result["product_new"]
        assert result["plans_new"] == 0
        assert result["cases_new"] == []
    assert kiwi.writes == []


@pytest.fixture
def tools_kiwi(monkeypatch):
    kiwi = StrippingKiwi()
    ctx = _Ctx({
        "x-kiwi-username": "qa", "x-kiwi-password": "pw",
        "x-zebrunner-username": "qa", "x-zebrunner-api-token": "token",
    })

    async def login(_creds):
        return kiwi.login()

    for module in (backup_tools, create_tools, search_tools, update_tools):
        monkeypatch.setattr(module, "_login", login)
    return kiwi, ctx


@pytest.mark.parametrize(("tool", "cases"), [
    (create_tools.create_test_case, [{"suite_path": " Suite ", "title": "\u2003First case "}]),
    (create_tools.create_test_case_csv, "suite_path,title\n Suite , First case \n"),
])
def test_create_tools_find_existing_product_with_padding(tools_kiwi, tool, cases):
    kiwi, ctx = tools_kiwi
    kiwi.db["Product"].append({"id": 10, "name": "DEMO"})
    created = asyncio.run(tool(ctx, "\tDEMO\xa0", cases, dry_run=False))
    assert "cases created: 1" in created
    assert [row["name"] for row in kiwi.db["Product"]] == ["DEMO"]
    assert kiwi.db["TestCase"][0]["summary"] == "First case"
    preview = asyncio.run(tool(ctx, "DEMO", cases))
    assert "cases to create: 0" in preview


def test_backfill_matches_padded_product_and_plan_marker(tools_kiwi, monkeypatch):
    kiwi, ctx = tools_kiwi
    source = pivot("Suite ")
    import_pivot(kiwi, source, dry_run=False)
    source["product"] = " DEMO\xa0"
    source["suites"][0]["description"] = "Suite description"
    source["cases"][0]["customField"] = {"qaseTags": "\t smoke \xa0"}
    base = "https://example.invalid"

    async def fetch(*_args, **_kwargs):
        return source

    monkeypatch.setenv("ZEBRUNNER_URL", base)
    monkeypatch.setattr(backup_tools.zebrunner, "fetch_pivot", fetch)
    asyncio.run(backup_tools.backfill_from_zebrunner(ctx, base + "/projects/DEMO/test-cases?suiteId=5", dry_run=False))
    assert [row["text"] for row in kiwi.db["TestPlan"]] == ["Suite description\n\nImported from Zebrunner suite 5"]
    assert [row["name"] for row in kiwi.db["Tag"]] == ["DEMO-1", "smoke"]


def test_update_finds_padded_product_and_uses_trimmed_summary(tools_kiwi):
    kiwi, ctx = tools_kiwi
    import_pivot(kiwi, pivot(), dry_run=False)
    case_id = kiwi.db["TestCase"][0]["id"]
    result = asyncio.run(update_tools.update_test_case(ctx, "\xa0DEMO ", case_id, title="\tChanged\xa0", dry_run=False))
    assert "UPDATED" in result
    assert kiwi.db["TestCase"][0]["summary"] == "Changed"


@pytest.mark.parametrize("filters", [{"product": "\xa0DEMO "}, {"category": " Suite\u2003"}, {"status": " CONFIRMED "}])
def test_search_exact_form_names_with_padding(tools_kiwi, filters):
    kiwi, ctx = tools_kiwi
    import_pivot(kiwi, pivot(), dry_run=False)
    args = {"product": "DEMO", **filters}
    assert "Found 1 case(s)" in asyncio.run(search_tools.search_test_case(ctx, **args))
