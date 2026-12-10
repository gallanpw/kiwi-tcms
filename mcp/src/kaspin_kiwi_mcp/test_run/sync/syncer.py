"""Preview or apply changes to one completed Kiwi backup."""
from collections import Counter

from ..backup.files import FILES_TO_UPLOAD
from ..backup.importer import (
    FILE_EVENT_LIMIT, _completed_notes, _execution_values, _find_run, _properties, _property_key, _status,
)
from .changes import CaseTags, compare_cases, executor_assigned, hand_edited, removable

STATUS_CHANGES = "Status changes"
NEW_EXECUTIONS = "New executions"
NEW_COMMENTS = "New comments"
IDLE_USERS = "IDLE users to clear"
RUN_PROPERTIES = "New run properties"
REMOVALS = "Removal candidates (permanent)"
HAND_EDITS = "Hand-edited skips"
KEPT = "Executions kept"
SKIPPED = "Skipped items"
FAILURES = "Failures"
BLOCKERS = "Blocking problems"
UNCAPPED = {REMOVALS, HAND_EDITS, FAILURES, BLOCKERS, "File failures", "Comment failures", "Unsupported files"}


def format_report(report):
    mode = report["mode"]
    if mode == "in progress":
        mode += f" {report['processed']}/{report['total']} executions"
    run_id = f" | Kiwi run #{report['run_id']}" if report["run_id"] is not None else ""
    lines = [f"{mode} | {report['project']} | {report['title']}{run_id}"]
    lines.extend(report["notes"][:])
    events = report["events"].copy()
    for heading, entries in events.items():
        total = len(entries)
        if not total:
            continue
        shown = total if heading in UNCAPPED else min(total, FILE_EVENT_LIMIT)
        lines.append(f"{heading} ({total}):")
        lines.extend(f"- {entry}" for entry in entries[:shown])
        if shown < total:
            lines.append(f"- ... and {total - shown} more")
    if events.get(REMOVALS) and not report["remove_missing"]:
        lines.append("Removal candidates are kept. Permanent removal requires remove_missing=true and dry_run=false.")
    changes = (STATUS_CHANGES, NEW_EXECUTIONS, NEW_COMMENTS, IDLE_USERS, RUN_PROPERTIES,
               FILES_TO_UPLOAD, "Files uploaded")
    if report["mode"] == "preview":
        if any(events.get(label) for label in changes) or (report["remove_missing"] and events.get(REMOVALS)):
            lines.append("Run again with dry_run=false after the user agrees.")
        elif not any(events.get(label) for label in (FAILURES, "File failures", "Comment failures")):
            lines.append("No changes to apply.")
    return "\n".join(lines)


def _validate_statuses(kiwi, statuses, events):
    status_ids = {row["name"]: row["id"] for row in kiwi.call("TestExecutionStatus.filter", {})}
    unknown = sorted({name for name, status in statuses if status is None})
    missing = sorted({status for _, status in statuses if status is not None and status not in status_ids})
    if unknown:
        events[BLOCKERS].append("Unknown Zebrunner execution statuses: " + ", ".join(unknown))
    if missing:
        events[BLOCKERS].append("Missing Kiwi execution statuses: " + ", ".join(missing) +
                                ". Ask an administrator to add them.")
    return status_ids


def _sync_execution(kiwi, row, key, status, status_id, executor, files, source, dry_run):
    events = files.events
    execution_id = row["id"]
    current = row["status__name"]
    paths = files.paths(kiwi, execution_id, source, key)
    comments = []
    try:
        if source.details.strip():
            comments = kiwi.call("TestExecution.get_comments", execution_id)
    except Exception as exc:
        events["Comment failures"].append(f"{key}: {exc}")
        comments = None

    def needs_comment(known_paths):
        if not source.details.strip() or comments is None:
            return False
        if known_paths is None:
            return not comments
        return not source.matching_comments(comments, known_paths)

    if not dry_run and not hand_edited(row, executor) and (
        current != status or (status == "IDLE" and executor_assigned(row, executor))
        or needs_comment(paths) or (paths is not None and any(not paths.get(uuid) for uuid in source.refs))
    ):
        # Other executions and metadata can take time to process. Check the latest
        # ownership before writing to this execution.
        rows = kiwi.call("TestExecution.filter", {"run": row["run"], "case": row["case"]})
        if len(rows) != 1 or rows[0]["id"] != execution_id:
            events[SKIPPED].append(f"{key}: skipped, executions changed during sync")
            return
        row = rows[0]
        current = row["status__name"]

    if hand_edited(row, executor):
        differences = []
        if current != status:
            differences.append(f"Kiwi {current}, Zebrunner {status}")
        if needs_comment(paths):
            differences.append("new comment")
        if paths is not None:
            differences.extend(f"new file {uuid}" for uuid in source.refs if not paths.get(uuid))
        if differences:
            events[HAND_EDITS].append(f"{key}: skipped, edited in Kiwi ({', '.join(differences)})")
        return

    if current != status:
        if not dry_run:
            # Pass the existing build as well. Kiwi defaults to the run build on status updates.
            kiwi.call("TestExecution.update", execution_id, {
                "status": status_id, "assignee": executor, "tested_by": executor, "build": row["build"],
            })
        events[STATUS_CHANGES].append(f"{key}: {current} -> {status}")
    if status == "IDLE" and (current != status or executor_assigned(row, executor)):
        if not dry_run:
            # Without a status field, Kiwi's UpdateExecutionForm accepts both empty user fields.
            cleared = kiwi.call("TestExecution.update", execution_id, {"assignee": None, "tested_by": None})
            if cleared["assignee"] is not None or cleared["tested_by"] is not None:
                raise ValueError("Kiwi did not clear the IDLE assignee and tester.")
        events[IDLE_USERS].append(f"{key}: clear assignee and tester")
    stored = files.copy(kiwi, execution_id, source, key, paths, dry_run)
    if needs_comment(stored if paths is not None else None):
        if not dry_run:
            kiwi.call("TestExecution.add_comment", execution_id, source.rewrite(stored))
        events[NEW_COMMENTS].append(f"{key}: new comment")


def _remove_missing(kiwi, url, run_id, product_id, items, absent, executions, tags, executor,
                    dry_run, remove_missing, report):
    events = report["events"]
    enabled = bool(items) and all((item["testCase"].get("key") or "").strip() for item in items)
    if not enabled:
        report["notes"].append("Removal disabled because the Zebrunner run is empty or has a blank case key.")
    counts = Counter(row["case"] for row in executions)
    candidates = []
    for row in absent:
        case_id = row["case"]
        keys = tags.keys[case_id]
        key = ", ".join(sorted(keys)) if keys else f"Kiwi case #{case_id}"
        label = f"{key}: execution #{row['id']} absent from Zebrunner"
        if hand_edited(row, executor):
            events[HAND_EDITS].append(f"{label}, skipped, edited in Kiwi (Kiwi {row['status__name']})")
        elif counts[case_id] > 1:
            events[KEPT].append(f"{label}, multiple executions of this case in Kiwi")
        elif not keys:
            events[KEPT].append(f"{key}: execution #{row['id']} has no {url.project} case key tag")
        elif not removable(row, executor):
            events[KEPT].append(f"{label}, differs from importer/sync output")
        elif not enabled:
            events[KEPT].append(f"{label}, Zebrunner run is empty or has a blank case key")
        else:
            events[REMOVALS].append(label)
            candidates.append((label, row))
    if not candidates or dry_run or not remove_missing:
        return

    # Re-read the candidate rows and tags after other writes. The remove RPC cannot
    # atomically check ownership, so keep rows that changed since the comparison.
    latest = kiwi.call("TestExecution.filter", {"run": run_id})
    latest_counts = Counter(row["case"] for row in latest)
    latest_tags = CaseTags(kiwi, product_id, url.project)
    _, still_absent = compare_cases(items, latest, latest_tags)
    by_id = {row["id"]: row for row in still_absent}
    for label, row in candidates:
        execution_id, case_id = row["id"], row["case"]
        current = by_id.get(execution_id)
        if current and hand_edited(current, executor):
            events[HAND_EDITS].append(f"{label}, skipped, edited in Kiwi (Kiwi {current['status__name']})")
            continue
        if current != row or latest_counts[case_id] != 1 or not latest_tags.keys[case_id]:
            events[KEPT].append(f"{label}, changed during sync")
            continue
        if type(execution_id) is not int or execution_id <= 0 or type(run_id) is not int or run_id <= 0:
            events[FAILURES].append(f"{label}, invalid Kiwi execution or run ID")
            continue
        try:
            kiwi.call("TestExecution.remove", {"pk": execution_id, "run": run_id})
        except Exception as exc:
            events[FAILURES].append(f"{label}, TestExecution.remove failed: {exc}")
        else:
            events["Executions removed"].append(label)


def sync_run(kiwi, url, source, items, dry_run, remove_missing, executor, report, files, load_metadata):
    product = kiwi.first("Product.filter", {"name": url.project})
    run = _find_run(kiwi, product["id"], url) if product else None
    if not run:
        report.update(mode="blocked")
        report["notes"].append("Import this run first with import_test_run_from_zebrunner.")
        return
    run_id = run["id"]
    report["run_id"] = run_id
    if _completed_notes(run) is not None:
        report.update(mode="blocked")
        report["notes"].append("Finish the incomplete import first with import_test_run_from_zebrunner.")
        return

    events = files.events
    statuses = [_status(item) for item in items]
    status_ids = _validate_statuses(kiwi, statuses, events)
    if executor == "":
        events[BLOCKERS].append("KIWI_TEST_RUN_USER is empty.")
    properties = _properties(source)
    if any(len(value) > 255 for pair in properties for value in pair):
        events[BLOCKERS].append("A run property name or value exceeds Kiwi's 255-character limit.")
    if events.get(BLOCKERS):
        report.update(mode="blocked")
        return

    if run["summary"] != source["title"].strip():
        report["notes"].append(f"Title differs. Kiwi: {run['summary']!r}. Zebrunner: {source['title']!r}.")
    executions = kiwi.call("TestExecution.filter", {"run": run_id})
    tags = CaseTags(kiwi, product["id"], url.project)
    matches, absent = compare_cases(items, executions, tags)
    existing = {_property_key(row["name"], row["value"]) for row in
                kiwi.call("TestRun.properties", {"run": run_id})}
    if files.count:
        files.metadata = load_metadata()
    for name, value in properties:
        if _property_key(name, value) not in existing:
            try:
                if not dry_run:
                    kiwi.call("TestRun.add_property", run_id, name, value)
                events[RUN_PROPERTIES].append(f"{name} = {value}")
            except Exception as exc:
                events[FAILURES].append(f"Run property {name} = {value}: {exc}")

    sortkey = max((row["sortkey"] or 0 for row in executions), default=0)
    for match, (_, status), result_files in zip(matches, statuses, files.executions):
        key = match.key or "(blank)"
        try:
            if match.problem:
                events[SKIPPED].append(f"{key}: skipped, {match.problem}")
                continue
            row = match.execution
            if row is None:
                history = kiwi.call("TestCase.history", match.case_id)
                if not history:
                    raise ValueError(f"Kiwi case #{match.case_id} has no text history.")
                sortkey += 10
                values = _execution_values(match.case_id, history, status_ids[status], status, executor, sortkey)
                if not dry_run:
                    row = kiwi.call("TestExecution.create", {**values, "run": run_id, "build": run["build"]})
                events[NEW_EXECUTIONS].append(f"{key}: new execution {status}")
                paths = files.copy(kiwi, row["id"] if row else None, result_files, key, {}, dry_run)
                if result_files.details.strip():
                    if not dry_run:
                        kiwi.call("TestExecution.add_comment", row["id"], result_files.rewrite(paths))
                    events[NEW_COMMENTS].append(f"{key}: new comment")
            else:
                _sync_execution(kiwi, row, key, status, status_ids[status], executor, files, result_files, dry_run)
        except Exception as exc:
            events[FAILURES].append(f"{key}: {exc}")
        finally:
            report["processed"] += 1

    _remove_missing(kiwi, url, run_id, product["id"], items, absent, executions, tags,
                    executor, dry_run, remove_missing, report)
    failed = any(events.get(label) for label in (FAILURES, "File failures", "Comment failures"))
    report["mode"] = "preview" if dry_run else ("sync incomplete" if failed else "sync complete")
    if failed and not dry_run:
        report["notes"].append("Run the same sync again to retry failures.")
        if events.get("File failures"):
            report["notes"].append(
                "After the file is attached, use import_test_run_from_zebrunner with the same URL "
                "to repair any original Zebrunner links in new comments."
            )
