"""Pivot dict -> Kiwi TCMS through JSON-RPC. Mapping ported from scripts/import_zebrunner_suite.py.

project -> Product, suite -> TestPlan (nested via parent), suite title -> Category,
case key -> Tag (also the duplicate check), draft -> status PROPOSED.
Safe to re-run: existing plans, categories and cases (found by key tag) are left alone.
"""
import re
from contextlib import nullcontext
from urllib.parse import quote

PRIORITY = {"High": "P1", "Medium": "P3", "Low": "P4", "Trivial": "P5", "Not set": "P3"}
CLASSIFICATION = "Zebrunner Import"
VERSION = "unspecified"
PLAN_TYPE = "Function"
SUITE_MARKER = "Imported from Zebrunner suite "


def pending_sync_case(key):
    # Sync reserves the key in the creation RPC before adding the key tag.
    return "https://zebrunner-sync.invalid/pending/" + quote(key, safe="")


def numbered(items):
    """Markdown ordered list; a single item stays plain text.

    Numbers follow the step position, so skipped empty items leave gaps.
    """
    items = [(i, t) for i, t in items if t]
    if len(items) == 1 and items[0][0] == 1:
        return items[0][1]
    return "\n".join(f"{i}. " + t.replace("\n", "\n   ") for i, t in items)


def parameter_block(raw):
    longest = max((len(run) for run in re.findall(r"`+", raw)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"**Parameters**\n\n{fence}\n{raw}\n{fence}"


def case_text(case, *, parameters=None):
    steps = case["steps"]
    sections = []
    description = case.get("desc") or ""
    if parameters:
        description += ("\n\n" if description else "") + parameter_block(parameters)
    if description:
        sections.append(f"**Description**\n\n{description}")
    if case.get("pre"):
        sections.append(f"**Setup**\n\n{case['pre']}")
    if any(a for a, _ in steps):
        sections.append("**Actions**\n\n" + numbered((i, a) for i, (a, _) in enumerate(steps, 1)))
    if any(e for _, e in steps):
        sections.append(
            "**Expected results**\n\n" + numbered((i, e) for i, (_, e) in enumerate(steps, 1))
        )
    if case.get("post"):
        sections.append(f"**Teardown**\n\n{case['post']}")
    return "\n\n".join(sections) + "\n" if sections else "(no steps)\n"


def new_report(pivot, dry_run):
    return {"product": pivot["product"], "dry_run": dry_run, "product_new": False, "plans_new": 0, "cases_new": [],
            "cases_existing": [], "total": len(pivot["cases"]), "processed": 0}  # fmt: skip


def category_id(kiwi, product_id, name):
    query = {"product": product_id, "name": name}
    return (kiwi.first("Category.filter", query) or kiwi.call("Category.create", query))["id"]


def create_case(kiwi, case, product_id, category, priority, status, parameters, **extra):
    return kiwi.call("TestCase.create", {
        "summary": case["title"].strip(), "product": product_id, "category": category,
        "priority": priority, "case_status": status,
        "text": case_text(case, parameters=parameters), "is_automated": False, **extra,
    })


def plan_text_with_marker(suite_id, description):
    marker = f"{SUITE_MARKER}{suite_id}"
    return f"{description}\n\n{marker}" if description else marker


def ensure_product(kiwi, name):
    product = kiwi.first("Product.filter", {"name": name})
    if product is None:
        classification = kiwi.first("Classification.filter", {"name": CLASSIFICATION}) or kiwi.call(
            "Classification.create", {"name": CLASSIFICATION}
        )
        product = kiwi.call("Product.create", {"name": name, "classification": classification["id"]})
    return product


def product_version(kiwi, product_id, dry_run=False):
    query = {"product": product_id, "value": VERSION}
    version = kiwi.first("Version.filter", query)
    return kiwi.call("Version.create", query) if not version and not dry_run else version


def import_pivot(kiwi, pivot, dry_run=True, report=None, *, create_product=True, plan_text=None, backup=None):
    """Create everything missing in Kiwi. With dry_run only reads, never writes.

    ``report`` may be passed in (and read by another thread) to follow progress.
    """
    report = report if report is not None else new_report(pivot, dry_run)

    def lookup(method, query, what):
        item = kiwi.first(method, query)
        if not item:
            raise RuntimeError(f"{what} {query} does not exist in Kiwi")
        return item["id"]

    plan_type = lookup("PlanType.filter", {"name": PLAN_TYPE}, "Plan type")
    status = {n: lookup("TestCaseStatus.filter", {"name": n}, "Status") for n in ("CONFIRMED", "PROPOSED")}
    priority = {p: lookup("Priority.filter", {"value": v}, "Priority") for p, v in PRIORITY.items()}

    # Kiwi's Django CharField uses str.strip() before saving form values.
    product_name = pivot["product"].strip()
    product = kiwi.first("Product.filter", {"name": product_name})
    report["product_new"] = product is None  # a typo in the name would silently create a product
    if not product and not create_product:
        raise RuntimeError(
            f"Product '{pivot['product']}' does not exist in Kiwi; this tool never creates products. Check the spelling."
        )
    # Kiwi itself adds an "unspecified" version to every new product, so look before creating.
    if product or not dry_run:
        with backup.write_lock(None, "product", product_name) if backup else nullcontext():
            if not product:
                product = ensure_product(kiwi, product_name)
            version = product_version(kiwi, product["id"], dry_run)
    else:
        version = None
    product_id = product["id"] if product else None

    plans, categories = {}, {}
    suite_names = {suite["id"]: suite["title"].strip() for suite in pivot["suites"]}
    for suite in pivot["suites"]:  # parents come before children
        with backup.write_lock(product_id, "plan", suite["id"]) if backup else nullcontext():
            name = suite_names[suite["id"]]
            parent_id = plans.get(suite["parent"])
            # parent plan not created yet (dry run) -> this plan cannot exist either
            parent_missing = suite["parent"] is not None and parent_id is None
            plan = None
            if product_id and not parent_missing:
                # same title under different parents must stay separate plans
                plan = kiwi.first("TestPlan.filter", {"name": name, "product": product_id, "parent": parent_id})
            if not plan:
                report["plans_new"] += 1
                description = backup.plan_description(suite) if backup else ""
                if not dry_run:
                    text = plan_text_with_marker(suite["id"], description)
                    if plan_text is not None:
                        text = plan_text.format(title=suite["title"])
                    values = {
                        "name": name, "product": product_id, "product_version": version["id"],
                        "type": plan_type, "text": text,
                    }  # fmt: skip
                    if suite["parent"] is not None:
                        values["parent"] = plans[suite["parent"]]
                    plan = kiwi.call("TestPlan.create", values)
                    if description:
                        backup.written["suite descriptions"].append(suite["title"])
            plans[suite["id"]] = plan["id"] if plan else None

    for case in pivot["cases"]:
        report["processed"] += 1
        with backup.write_lock(product_id, "case", case["key"]) if backup else nullcontext():
            summary = case["title"].strip()
            existing = None
            if product_id:
                if case["key"]:
                    existing = kiwi.first("TestCase.filter", {"tag__name": case["key"], "category__product": product_id})
                    if backup and not existing:
                        existing = kiwi.first("TestCase.filter", {
                            "extra_link": pending_sync_case(case["key"]), "category__product": product_id,
                        })
                else:
                    plan_id = plans.get(case["suite"])
                    if plan_id is not None:
                        existing = kiwi.first(
                            "TestCase.filter", {"plan": plan_id, "summary__iexact": summary}
                        )
            label = case["key"] or case["title"]
            if existing:
                report["cases_existing"].append(label)
                continue
            report["cases_new"].append(label)
            parameters = backup.parameters(case) if backup else None
            if dry_run:
                if backup:
                    backup.complete_case(kiwi, case)
                continue
            name = suite_names[case["suite"]]
            if name not in categories:
                with backup.write_lock(product_id, "category", name) if backup else nullcontext():
                    categories[name] = category_id(kiwi, product_id, name)
            created = create_case(
                kiwi, case, product_id, categories[name], priority.get(case["priority"], priority["Not set"]),
                status["PROPOSED" if case.get("draft") else "CONFIRMED"], parameters,
            )
            if case["key"]:
                kiwi.call("TestCase.add_tag", created["id"], case["key"])
            kiwi.call("TestPlan.add_case", plans[case["suite"]], created["id"])
            if backup:
                if parameters:
                    backup.written["parameters"].append(label)
                backup.complete_case(kiwi, case, created, new=True)
    return report


def format_report(report):
    mode = "DRY RUN (nothing written)" if report["dry_run"] else "IMPORTED"
    if report["processed"] < report["total"]:
        mode += f" - in progress {report['processed']}/{report['total']}"
    new, old = report["cases_new"], report["cases_existing"]
    lines = [
        f"{mode} - product {report['product']}",
        f"test plans to create: {report['plans_new']}",
        f"cases {'to create' if report['dry_run'] else 'created'}: {len(new)}",
        f"cases already in Kiwi (skipped): {len(old)}",
    ]
    if report["product_new"]:
        verb = "will be CREATED" if report["dry_run"] else "was CREATED"
        lines.insert(1, f"WARNING: product '{report['product']}' does not exist in Kiwi and {verb}. Check the spelling.")
    if new:
        lines.append("new: " + ", ".join(new[:15]) + (" ..." if len(new) > 15 else ""))
    if report["dry_run"] and new:
        lines.append("Run again with dry_run=false to write these to Kiwi.")
    return "\n".join(lines)
