"""Plan and write one Zebrunner backup through Kiwi's RPC API."""
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from threading import Lock

from ...core.kiwi import KiwiError
from ...test_case.common.importer import PLAN_TYPE, VERSION
from .files import COMMENTS_TO_REPLACE, FILES_TO_UPLOAD, STALE_COMMENTS_TO_DELETE, RunFiles

STATUS_MAP = {
    "passed": "PASSED",
    "passed with notes": "PASSED WITH NOTE",
    "pass with note": "PASSED WITH NOTE",
    "passed w/note": "PASSED WITH NOTE",
    "failed": "FAILED",
    "retest": "RETEST",
    "blocked": "BLOCKED",
    "skipped": "WAIVED",
    "untested": "IDLE",
    "in progress": "RUNNING",
    "aborted / system error": "ERROR",
    "known issue": "KNOWN ISSUE",
    "invalid": "INVALID",
    "to be discuss": "TO BE DISCUSS",
}
FALLBACK_PLAN = "Zebrunner Test Runs"
MARKER = "Imported from Zebrunner: "
INCOMPLETE = "Import incomplete. Run the same import again to finish it."
FILE_EVENT_LIMIT = 15
FAILURE_SECTIONS = ("File failures", "Comment failures")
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
        "durations": sum(result.get("executionTimeInMillis") is not None for result in results),
        "non_confirmed": 0,
        "open": not run.get("closed"),
        "problems": [],
        "resume": False,
        "next": "Call get_import_status for progress.",
    }


def format_report(report):
    report = report.copy()
    mode = report["mode"]
    if mode.endswith("in progress"):
        mode += f" {report['processed']}/{report.get('repair_total', report['total'])}"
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
        f"Not copied: {report['issues']} executions with issues, {report['durations']} with durations.",
    ]
    if report["open"]:
        lines.append("Warning: The Zebrunner run is still open. Use sync_test_run_from_zebrunner to copy later results.")
    if report["resume"] and report["mode"] == "dry run":
        lines.append("An incomplete Kiwi import will be resumed.")
    if report["mode"] == "dry run" and report["executor"]:
        lines.append("Kiwi validates KIWI_TEST_RUN_USER when writing.")
    if report["problems"]:
        lines.append("Blocking problems:")
        lines.extend(f"- {problem}" for problem in report["problems"])
    for label, entries in report.get("file_events", {}).copy().items():
        total = len(entries)
        if total:
            shown = total if label in FAILURE_SECTIONS else min(total, FILE_EVENT_LIMIT)
            lines.append(f"{label} ({total}):")
            lines.extend(f"- {entry}" for entry in entries[:shown])
            if shown < total:
                lines.append(f"- ... and {total - shown} more")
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


def _cases_for_key(kiwi, product_id, key):
    return kiwi.call("TestCase.filter", {"tag__name": key, "category__product": product_id}) if key else []


def _match_cases(kiwi, product_id, items, report):
    matched = {}
    missing, ambiguous = [], []
    problems = report["problems"]
    keys = [_case_key(item) for item in items]
    repeated = [key for key, count in Counter(keys).items() if count > 1]
    if repeated:
        problems.append("Repeated Zebrunner case keys: " + ", ".join(repeated))
    for key in dict.fromkeys(keys):
        cases = _cases_for_key(kiwi, product_id, key)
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


def _execution_values(case_id, history, status_id, status, executor, sortkey):
    user = None if status == "IDLE" else executor
    return {
        "case": case_id, "case_text_version": history[0]["history_id"], "status": status_id,
        "assignee": user, "tested_by": user, "sortkey": sortkey,
    }


def _repair_run(kiwi, product_id, repair_items, executions, dry_run, report, files):
    by_case = defaultdict(list)
    for execution in executions:
        by_case[execution["case"]].append(execution["id"])
    pending = []
    for item, source in repair_items:
        key = _case_key(item)
        cases = _cases_for_key(kiwi, product_id, key)
        if len(cases) != 1:
            reason = "case key is ambiguous" if cases else "case key is missing in Kiwi"
            files.events["Skipped items"].append(f"{key or '(blank)'}: {reason}")
            report["processed"] += 1
            continue
        case_id = cases[0]["id"]
        execution_ids = by_case[case_id]
        if len(execution_ids) != 1:
            reason = "multiple executions in this run" if execution_ids else "no execution in this run"
            files.events["Skipped items"].append(f"{key}: {reason}")
            report["processed"] += 1
            continue
        pending.append((key, execution_ids[0], source))

    targets = Counter(execution_id for _, execution_id, _ in pending)
    for key, execution_id, source in pending:
        try:
            if targets[execution_id] > 1:
                files.events["Skipped items"].append(f"{key}: multiple source results match this execution")
                continue
            paths = files.paths(kiwi, execution_id, source, key)
            if paths is None:
                files.events["Skipped items"].append(f"{key}: could not read the execution's attachments")
                continue
            paths = files.copy(kiwi, execution_id, source, key, paths, dry_run)
            try:
                comments = kiwi.call("TestExecution.get_comments", execution_id)
            except Exception as exc:
                files.events["Comment failures"].append(f"{key}: {exc}")
                continue
            files.repair_comments(kiwi, execution_id, source, key, comments, paths, dry_run)
        finally:
            report["processed"] += 1

    mode, next_step = "already in Kiwi", "No further action needed."
    if dry_run:
        if any(files.events.get(label) for label in (FILES_TO_UPLOAD, COMMENTS_TO_REPLACE, STALE_COMMENTS_TO_DELETE)):
            mode, next_step = "repair dry run", "Run again with dry_run=false after the user agrees."
        elif any(files.events.get(label) for label in FAILURE_SECTIONS):
            mode, next_step = "repair dry run", "Preview the run again."
    else:
        if any(files.events.get(label) for label in ("Files uploaded", "Replacement comments stored", "Stale comments deleted")):
            mode, next_step = "repaired", f"Open Kiwi run #{report['run_id']} to review the repairs."
        if any(files.events.get(label) for label in (*FAILURE_SECTIONS, "Comments still to repair")):
            next_step = "Run the same backup again to retry pending files or comments."
    report.update(mode=mode, next=next_step)


def import_run(kiwi, url, source, items, dry_run, report, files=None, load_metadata=None):
    files = files if files is not None else RunFiles(url.base, items)
    if files.count:
        report["file_events"] = files.events
    product = kiwi.first("Product.filter", {"name": url.project})
    existing = _find_run(kiwi, product["id"], url) if product else None
    notes = _completed_notes(existing) if existing else None
    repair_items = []
    if existing:
        report.update(run_id=existing["id"], plan=existing["plan__name"], build=existing["build__name"])
        if notes is None and files.count:
            repair_items = [(item, result) for item, result in zip(items, files.executions) if result.refs]
            report.update(mode="repair check in progress" if dry_run else "repair in progress",
                          repair_total=len(repair_items), comments=0)
    if files.count and load_metadata is not None:
        files.metadata = load_metadata()
    problems = report["problems"]
    if existing:
        if notes is None:
            query = {"run": existing["id"]}
            executions = kiwi.call("TestExecution.filter", query)
            properties = kiwi.call("TestRun.properties", query)
            cases = kiwi.call("TestCase.filter", {"executions__run": existing["id"]}) if executions else []
            report.update(
                comments=0, total=len(executions),
                executor=existing["default_tester__username"] or existing["manager__username"],
                statuses=Counter(row["status__name"] for row in executions),
                properties=[(row["name"], row["value"]) for row in properties],
                non_confirmed=sum(case["case_status__name"] != "CONFIRMED" for case in cases),
            )
            if repair_items:
                _repair_run(kiwi, product["id"], repair_items, executions, dry_run, report, files)
            else:
                report.update(mode="already in Kiwi", next="No further action needed.")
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
    for sortkey, (item, result_files) in enumerate(zip(items, files.executions), start=1):
        key = _case_key(item)
        case = matched[key]
        case_id = case["id"]
        execution_id = executions.get(case_id)
        paths = files.paths(kiwi, execution_id, result_files, key)
        comments = (kiwi.call("TestExecution.get_comments", execution_id)
                    if execution_id is not None and result_files.details.strip() else [])
        copy_comment = bool(result_files.details.strip()) and not (
            result_files.matching_comments(comments, paths or {}) or (paths is None and comments)
        )
        values = None
        if execution_id is None:
            # TestCase.history follows the historical model's newest-first ordering.
            history = kiwi.call("TestCase.history", case_id)
            if not history:
                problems.append(f"Kiwi case #{case_id} has no text history.")
                continue
            status = _status(item)[1]
            values = _execution_values(case_id, history, status_ids[status], status, executor_value, sortkey * 10)
        pending.append((key, execution_id, values, result_files, paths, comments, copy_comment))
    report["comments"] = sum(copy_comment for *_, copy_comment in pending)
    if problems:
        report.update(mode="dry run" if dry_run else "blocked", next="Resolve the listed problems and preview again.")
        return
    if dry_run:
        for key, execution_id, _, result_files, paths, comments, copy_comment in pending:
            files.copy(kiwi, execution_id, result_files, key, paths, dry_run=True)
            if result_files.refs and paths is not None and comments and not copy_comment:
                files.repair_comments(kiwi, execution_id, result_files, key, comments, paths, dry_run=True,
                                      report_unmatched=False)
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
    for key, execution_id, values, result_files, paths, comments, copy_comment in pending:
        if values is not None:
            execution_id = _write(
                kiwi, "TestExecution.create", {**values, "run": run_id, "build": build_id},
                executor=executor if values["assignee"] is not None else None,
            )["id"]
            paths = files.paths(kiwi, execution_id, result_files, key)
        stored_paths = files.copy(kiwi, execution_id, result_files, key, paths, dry_run=False)
        if copy_comment:
            _write(kiwi, "TestExecution.add_comment", execution_id, result_files.rewrite(stored_paths))
        elif result_files.refs and paths is not None and comments:
            comments = kiwi.call("TestExecution.get_comments", execution_id)
            files.repair_comments(kiwi, execution_id, result_files, key, comments, stored_paths, dry_run=False,
                                  report_unmatched=False)
        report["processed"] += 1
    update = {"notes": notes}
    if existing:
        # Providing the unchanged plan bypasses the update form's active-build filter.
        update["plan"] = existing["plan"]
    _write(kiwi, "TestRun.update", run_id, update)
    report.update(mode="resumed" if existing else "imported", next=f"Open Kiwi run #{run_id} to review the backup.")
    if any(files.events.get(label) for label in ("File failures", "Comment failures", "Comments still to repair")):
        report["next"] += " Run the same backup again to retry pending files or comments."
