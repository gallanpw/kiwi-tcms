"""Read-only status and membership comparison across a Zebrunner project."""
import re
from collections import Counter
from functools import partial

from ...core import zebrunner
from ..backup.importer import MARKER, _case_key, _completed_notes, _marked_paths, _run_marker, _status
from ..backup.zebrunner import RunUrl, fetch_items, run_path
from .changes import CaseTags, compare_cases, hand_edited


def format_report(report):
    lines = [f"Run changes | {report['project']} | {report['processed']}/{report['total']} runs checked"]
    lines.extend(report["runs"][:])
    lines.append(f"Unchanged runs: {report['unchanged']}")
    lines.append("Compares case membership and statuses. Comment/screenshot-only changes are not detected.")
    return "\n".join(lines)


def _kiwi_runs(kiwi, product_id, project):
    marker = _run_marker(run_path(re.escape(project), r"[0-9]+"))
    by_path = {}
    for run in kiwi.call("TestRun.filter", {"plan__product": product_id, "notes__contains": MARKER}):
        for path in _marked_paths(run, marker):
            previous = by_path.get(path)
            if previous is None or (_completed_notes(previous) is not None and _completed_notes(run) is None):
                by_path[path] = run
    return by_path


async def _results(session, url):
    items = await fetch_items(session, url, require_complete=True)
    for item in items:
        _case_key(item)
    return items, [_status(item) for item in items]


async def _runs(session, project):
    return [run async for run in session.pages("list_test_runs", projectKey=project)]


async def _read_with_retry(connect, read, *args):
    for attempt in range(2):
        try:
            # A transport error cancels the MCP session's task group. Catch it
            # after the session has exited so the retry gets a fresh task group.
            async with connect() as session:
                return await read(session, *args)
        except Exception:
            if attempt:
                raise


def _diff(items, statuses, executions, tags, executor):
    matches, absent = compare_cases(items, executions, tags)
    counts = Counter()
    gone = {row["case"] for row in absent if tags.keys[row["case"]]}
    counts["cases gone"] = len(gone)
    counts["hand-edited rows"] = sum(hand_edited(row, executor) for row in absent if row["case"] in gone)
    pending = set()
    for match, (_, status) in zip(matches, statuses):
        if match.new_case:
            counts["new cases"] += 1
        if match.problem or status is None:
            pending.add(match.key)
        if match.execution and status is not None and match.execution["status__name"] != status:
            category = "hand-edited rows" if hand_edited(match.execution, executor) else "status changes"
            counts[category] += 1
    counts["items to check"] = len(pending)
    return counts


async def list_changes(kiwi, base, username, token, project, executor, report):
    product = kiwi.first("Product.filter", {"name": project})
    backups = _kiwi_runs(kiwi, product["id"], project) if product else {}
    tags = CaseTags(kiwi, product["id"], project) if backups else None
    connect = partial(zebrunner.open_session, base, username, token)
    try:
        runs = await _read_with_retry(connect, _runs, project)
    except Exception as exc:
        raise zebrunner.ZebrunnerError(
            f"Zebrunner run list unreadable after retry ({zebrunner._explain(exc)})"
        ) from None
    report["total"] = len(runs)
    for run in runs:
        url = RunUrl(base, project, run["id"])
        label = f"#{url.id} {run.get('title') or ''}".rstrip()
        backup = backups.get(url.path)
        try:
            if backup and _completed_notes(backup) is not None:
                report["runs"].append(f"{label}: incomplete import")
                continue
            try:
                items, statuses = await _read_with_retry(connect, _results, url)
            except Exception as exc:
                report["runs"].append(f"{label}: Zebrunner run unreadable after retry ({zebrunner._explain(exc)})")
                continue
            untested = sum(status == "IDLE" for _, status in statuses)
            if backup is None:
                report["runs"].append(f"{label}: not in Kiwi yet | Untested {untested}")
                continue
            executions = kiwi.call("TestExecution.filter", {"run": backup["id"]})
            counts = _diff(items, statuses, executions, tags, executor)
            if any(counts.values()):
                changes = ", ".join(f"{counts[name]} {name}" for name in
                                    ("status changes", "new cases", "cases gone", "hand-edited rows"))
                if counts["items to check"]:
                    changes += f", {counts['items to check']} items to check"
                report["runs"].append(f"{label}: {changes} | Untested {untested}")
            else:
                report["unchanged"] += 1
        finally:
            report["processed"] += 1
