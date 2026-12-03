"""Plan and write one Zebrunner backup through Kiwi's RPC API."""
import re
from collections import Counter
from datetime import datetime, timezone
from threading import Lock

from ...core.kiwi import KiwiError
from ...test_case.common.importer import PLAN_TYPE, VERSION

STATUS_MAP = {
    "passed": "PASSED",
    "passed with notes": "PASSED WITH NOTE",
    "failed": "FAILED",
    "retest": "RETEST",
    "blocked": "BLOCKED",
    "skipped": "WAIVED",
    "untested": "IDLE",
    "in progress": "RUNNING",
    "aborted / system error": "ERROR",
    "known issue": "KNOWN ISSUE",
    "invalid": "INVALID",
}
FALLBACK_PLAN = "Zebrunner Test Runs"
MARKER = "Imported from Zebrunner: "
INCOMPLETE = "Import incomplete. Run the same import again to finish it."
_fallback_lock = Lock()


class RunImportError(KiwiError):
    """A write error with retry guidance."""


def _status(item):
    name = ((item.get("result") or {}).get("status") or {}).get("name") or "(missing)"
    return name, STATUS_MAP.get(re.sub(r"\s*\([^()]*\)\s*$", "", name.strip()).casefold())


def _details(item):
    return (item.get("result") or {}).get("details") or ""


def _case_key(item):
    return (item["testCase"].get("key") or "").strip()


def _properties(run):
    pairs = [(c["group"]["name"], c["option"]["name"]) for c in run.get("configurations") or []]
    pairs.extend((field.title(), run[field]["name"]) for field in ("environment", "milestone") if run.get(field))
    # Preserve the source text while treating surrounding whitespace as equivalent on retry.
    return list({_property_key(*pair): pair for pair in pairs}.values())


def _property_key(name, value):
    return name.strip(), value.strip()


def new_report(url, run, items, dry_run, executor):
    results = [item.get("result") or {} for item in items]
    return {
        "mode": "dry run" if dry_run else "in progress",
        "product": url.project,
        "title": run["title"],
        "run_id": None,
        "plan": None,
        "plan_new": False,
        "build": None,
        "total": len(items),
        "processed": 0,
        "statuses": Counter(status for item in items if (status := _status(item)[1])),
        "executor": executor,
        "properties": _properties(run),
        "comments": sum(bool(_details(item).strip()) for item in items),
        "issues": sum(bool(result.get("issue")) for result in results),
        "attachments": sum(bool(result.get("attachments")) for result in results),
        "durations": sum(result.get("executionTimeInMillis") is not None for result in results),
        "non_confirmed": 0,
        "open": not run.get("closed"),
        "problems": [],
        "resume": False,
        "next": "Call get_import_status for progress.",
    }


def format_report(report):
    mode = report["mode"]
    if mode == "in progress":
        mode += f" {report['processed']}/{report['total']}"
    run_id = f" (Kiwi run #{report['run_id']})" if report["run_id"] is not None else ""
    plan = report["plan"] or "undetermined"
    if report["plan_new"]:
        plan += " (will be created)"
    statuses = ", ".join(f"{name} {count}" for name, count in sorted(report["statuses"].items())) or "none"
    properties = ", ".join(f"{name} = {value}" for name, value in report["properties"]) or "none"
    lines = [
        f"{mode} | Product {report['product']} | {report['title']}{run_id}",
        f"Plan: {plan} | Build: {report['build'] or 'undetermined'} | Executor: {report['executor']}",
        f"Executions: {report['total']} ({statuses}) | Non-CONFIRMED cases: {report['non_confirmed']}",
        f"Properties: {properties} | Comments to copy: {report['comments']}",
        f"Not copied: {report['issues']} executions with issues, {report['attachments']} with attachments, "
        f"{report['durations']} with durations.",
    ]
    if report["open"]:
        lines.append("Warning: The Zebrunner run is still open. Results are not re-synced later.")
    if report["resume"] and report["mode"] == "dry run":
        lines.append("An incomplete Kiwi import will be resumed.")
    if report["mode"] == "dry run" and report["executor"]:
        lines.append("Kiwi validates KIWI_TEST_RUN_USER when writing.")
    if report["problems"]:
        lines.append("Blocking problems:")
        lines.extend(f"- {problem}" for problem in report["problems"])
    lines.append(report["next"])
    return "\n".join(lines)


def _run_marker(path_pattern):
    return re.compile(re.escape(MARKER) + r"https?://[^/\s?#]+(?:/[^\s?#]*)?(" + path_pattern + r")/?")


def _marked_paths(run, marker):
    for line in run["notes"].splitlines():
        match = marker.fullmatch(line.strip())
        if match:
            yield match[1]


def _find_run(kiwi, product_id, url):
    path = url.path
    marker = _run_marker(re.escape(path))
    matches = [
        run for run in kiwi.call("TestRun.filter", {"plan__product": product_id, "notes__contains": path})
        if next(_marked_paths(run, marker), None) is not None
    ]
    # Prefer a complete backup if there are several manually marked runs.
    for run in matches:
        if _completed_notes(run) is None:
            return run
    return matches[0] if matches else None


def _completed_notes(run):
    notes, _, last = run["notes"].rstrip("\r\n").rpartition("\n")
    return notes.removesuffix("\r") if last.strip() == INCOMPLETE else None


def _plan_for_cases(kiwi, product_id, case_ids):
    if not case_ids:
        return None
    plans = {p["id"]: p for p in kiwi.call("TestPlan.filter", {"product": product_id})}
    memberships = [
        {p["id"] for p in kiwi.call("TestPlan.filter", {"product": product_id, "cases": case_id})}
        for case_id in case_ids
    ]

    def ancestors(plan_id):
        chain = set()
        while plan_id in plans and plan_id not in chain:
            chain.add(plan_id)
            plan_id = plans[plan_id]["parent"]
        return chain

    common = set.intersection(*memberships)
    if not common:
        common = set.intersection(*(set().union(*(ancestors(p) for p in group)) for group in memberships))
    if common:
        return plans[min(common, key=lambda p: (-len(ancestors(p)), p))]
    return None


def _fallback_query(product_id):
    return {"name": FALLBACK_PLAN, "product": product_id, "parent": None}


def _active_build(kiwi, plan, report):
    build = kiwi.first("Build.filter", {"version": plan["product_version"], "name": VERSION, "is_active": True})
    if not build:
        report["problems"].append(f"Plan {plan['name']} has no active build named {VERSION} for this import.")
    else:
        report["build"] = build["name"]
    return build


def _preflight_plan(kiwi, product_id, case_ids, report):
    plan = _plan_for_cases(kiwi, product_id, case_ids) or kiwi.first("TestPlan.filter", _fallback_query(product_id))
    problems = report["problems"]
    if plan:
        report["plan"] = plan["name"]
    else:
        report.update(plan=FALLBACK_PLAN, plan_new=True)
        version = kiwi.first("Version.filter", {"product": product_id, "value": VERSION})
        plan_type = kiwi.first("PlanType.filter", {"name": PLAN_TYPE})
        if not version:
            problems.append(f"Product version {VERSION} is missing in Kiwi.")
        if not plan_type:
            problems.append(f"Plan type {PLAN_TYPE} is missing in Kiwi.")
        plan = {
            "name": FALLBACK_PLAN, "product": product_id,
            "product_version": version["id"] if version else None, "type": plan_type["id"] if plan_type else None,
        }
    build = _active_build(kiwi, plan, report) if plan["product_version"] is not None else None
    return plan, build


def _match_cases(kiwi, product_id, items, report):
    matched = {}
    missing, ambiguous = [], []
    problems = report["problems"]
    keys = [_case_key(item) for item in items]
    repeated = [key for key, count in Counter(keys).items() if count > 1]
    if repeated:
        problems.append("Repeated Zebrunner case keys: " + ", ".join(repeated))
    for key in dict.fromkeys(keys):
        cases = kiwi.call("TestCase.filter", {"tag__name": key, "category__product": product_id}) if key else []
        if not cases:
            missing.append(key or "(blank)")
        elif len(cases) > 1:
            ambiguous.append(key)
        else:
            matched[key] = cases[0]
    if missing:
        problems.append("Missing case keys: " + ", ".join(missing) + ". Import them with import_from_zebrunner first.")
    if ambiguous:
        problems.append("Ambiguous case keys: " + ", ".join(ambiguous) + ". Resolve duplicate key tags in Kiwi.")
    aliases = {}
    for key, case in matched.items():
        aliases.setdefault(case["id"], []).append(key)
    for keys in aliases.values():
        if len(keys) > 1:
            problems.append("Case keys match the same Kiwi case: " + ", ".join(keys))
    report["non_confirmed"] = sum(case["case_status__name"] != "CONFIRMED" for case in matched.values())
    return matched


def _write(kiwi, method, *args, executor=None):
    try:
        return kiwi.call(method, *args)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, KiwiError) else f"{type(exc).__name__}: {exc}"
        setting = f" (KIWI_TEST_RUN_USER={executor!r})" if executor is not None else ""
        raise RunImportError(
            f"Kiwi {method} failed{setting}. {reason}\nRun the same import again to finish it."
        ) from None


def _create_plan(kiwi, plan):
    with _fallback_lock:
        existing = kiwi.first("TestPlan.filter", _fallback_query(plan["product"]))
        if existing:
            if existing["product_version"] != plan["product_version"]:
                raise RunImportError("The fallback plan changed during import. Preview the run again.")
            return existing
        return _write(kiwi, "TestPlan.create", plan)


def _start_date(run):
    timestamp = re.sub(r"(?<=:\d\d)[.,][0-9]+(?=Z$|[+-])", "", run["createdAt"])
    date = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if date.tzinfo is None:
        raise ValueError("Missing offset")
    # The notes-only update re-cleans disabled dates with a second-precision widget.
    return date.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def import_run(kiwi, url, source, items, dry_run, report):
    product = kiwi.first("Product.filter", {"name": url.project})
    existing = _find_run(kiwi, product["id"], url) if product else None
    problems = report["problems"]
    if existing:
        notes = _completed_notes(existing)
        report.update(run_id=existing["id"], plan=existing["plan__name"], build=existing["build__name"])
        if notes is None:
            query = {"run": existing["id"]}
            executions = kiwi.call("TestExecution.filter", query)
            properties = kiwi.call("TestRun.properties", query)
            cases = kiwi.call("TestCase.filter", {"executions__run": existing["id"]}) if executions else []
            report.update(
                mode="already in Kiwi", comments=0, next="No further action needed.", total=len(executions),
                executor=existing["default_tester__username"] or existing["manager__username"],
                statuses=Counter(row["status__name"] for row in executions),
                properties=[(row["name"], row["value"]) for row in properties],
                non_confirmed=sum(case["case_status__name"] != "CONFIRMED" for case in cases),
            )
            return
        report["resume"] = True

    matched = {}
    if product:
        matched = _match_cases(kiwi, product["id"], items, report)
    else:
        problems.append(f"Product {url.project} is missing in Kiwi.")

    executor = report["executor"]
    executor_value = int(executor) if executor.isdecimal() else executor
    if not executor:
        problems.append("KIWI_TEST_RUN_USER is empty.")

    executions = {}
    if existing:
        for execution in kiwi.call("TestExecution.filter", {"run": existing["id"]}):
            executions.setdefault(execution["case"], execution["id"])
    status_ids = {s["name"]: s["id"] for s in kiwi.call("TestExecutionStatus.filter", {})}
    unknown, missing = set(), set()
    for item in items:
        name, status = _status(item)
        case = matched.get(_case_key(item))
        if status is None:
            unknown.add(name)
        elif status not in status_ids and (case is None or case["id"] not in executions):
            missing.add(status)
    if unknown:
        problems.append("Unknown Zebrunner execution statuses: " + ", ".join(sorted(unknown)))
    if missing:
        problems.append("Missing Kiwi execution statuses: " + ", ".join(sorted(missing)) + ". Ask an administrator to add them.")

    if not source["title"].strip():
        problems.append("The Zebrunner run title is blank.")
    try:
        start_date = _start_date(source)
    except (KeyError, ValueError, TypeError, OverflowError):
        problems.append("The Zebrunner run has an invalid createdAt timestamp.")
    if any(len(value) > 255 for pair in report["properties"] for value in pair):
        problems.append("A run property name or value exceeds Kiwi's 255-character limit.")

    plan, build = None, None
    if not existing and product and all(_case_key(item) in matched for item in items):
        plan, build = _preflight_plan(kiwi, product["id"], [c["id"] for c in matched.values()], report)

    if problems:
        report.update(mode="dry run" if dry_run else "blocked", next="Resolve the listed problems and preview again.")
        return

    existing_properties = set()
    if existing:
        existing_properties = {
            _property_key(prop["name"], prop["value"]) for prop in kiwi.call("TestRun.properties", {"run": existing["id"]})
        }

    pending = []
    for sortkey, item in enumerate(items, start=1):
        case = matched[_case_key(item)]
        case_id = case["id"]
        execution_id = executions.get(case_id)
        details = _details(item)
        if not details.strip() or (
            execution_id is not None and any(
                row["comment"].strip() == details.strip()
                for row in kiwi.call("TestExecution.get_comments", execution_id)
            )
        ):
            details = None
        values = None
        if execution_id is None:
            # TestCase.history follows the historical model's newest-first ordering.
            history = kiwi.call("TestCase.history", case_id)
            if not history:
                problems.append(f"Kiwi case #{case_id} has no text history.")
                continue
            status = _status(item)[1]
            user = None if status == "IDLE" else executor_value
            values = {
                "case": case_id, "case_text_version": history[0]["history_id"], "status": status_ids[status],
                "assignee": user, "tested_by": user, "sortkey": sortkey * 10,
            }
        pending.append((execution_id, values, details))
    report["comments"] = sum(bool(details) for _, _, details in pending)
    if problems:
        report.update(mode="dry run" if dry_run else "blocked", next="Resolve the listed problems and preview again.")
        return
    if dry_run:
        report["next"] = "Run again with dry_run=false after the user agrees."
        return

    if existing:
        run_id = existing["id"]
        build_id = existing["build"]
    else:
        if report["plan_new"]:
            plan = _create_plan(kiwi, plan)
            report["plan_new"] = False
        sections = [f"{MARKER}{url.canonical}"]
        if source.get("closed"):
            sections.insert(0, "This run was closed in Zebrunner.")
        description = (source.get("description") or "").strip()
        if description:
            sections.insert(0, description + "\n")
        notes = "\n".join(sections)
        build_id = build["id"]
        run = _write(kiwi, "TestRun.create", {
            "summary": source["title"], "notes": f"{notes}\n{INCOMPLETE}", "start_date": start_date,
            "plan": plan["id"], "build": build_id, "manager": executor_value, "default_tester": executor_value,
        }, executor=executor)
        run_id = run["id"]
        report["run_id"] = run_id

    for name, value in report["properties"]:
        if _property_key(name, value) not in existing_properties:
            _write(kiwi, "TestRun.add_property", run_id, name, value)
    for execution_id, values, details in pending:
        if values is not None:
            execution_id = _write(
                kiwi, "TestExecution.create", {**values, "run": run_id, "build": build_id},
                executor=executor if values["assignee"] is not None else None,
            )["id"]
        if details:
            _write(kiwi, "TestExecution.add_comment", execution_id, details)
        report["processed"] += 1
    update = {"notes": notes}
    if existing:
        # Providing the unchanged plan bypasses the update form's active-build filter.
        update["plan"] = existing["plan"]
    _write(kiwi, "TestRun.update", run_id, update)
    report.update(mode="resumed" if existing else "imported", next=f"Open Kiwi run #{run_id} to review the backup.")
