"""Format a case sync plan without exposing case bodies."""
import json
from collections import Counter, defaultdict

from .writer import case_work, suite_work

_CASE_KINDS = {
    "new": "new in Zebrunner", "will update": "will update", "format difference": "format difference, kept",
    "edited in Kiwi": "edited in Kiwi, kept", "conflict": "conflict",
    "trashed": "trashed in Zebrunner, would be set DISABLED", "gone": "gone, report only",
    "restored": "restored in Zebrunner, would regain previous Kiwi status",
    "disabled": "DISABLED in Kiwi, left as is", "ambiguous": "ambiguous, skipped",
    "failure": "could not compare", "unchanged": "unchanged",
}
_CASE_SECTIONS = {
    "new": "New cases", "will update": "Case updates", "format difference": "Format differences",
    "edited in Kiwi": "Kiwi edits kept", "conflict": "Conflicts", "trashed": "Trashed cases",
    "gone": "Gone cases", "disabled": "DISABLED cases left as is", "ambiguous": "Ambiguous cases",
    "restored": "Restored cases", "failure": "Case failures", "moved": "Case moves", "additions": "Case additions",
    "kept": "Kiwi moves kept", "pending": "Case creations to finish",
    "unchanged": "Unchanged cases",
}
_SUITE_SECTIONS = {
    "new": "New suites", "changed": "Suite changes", "gone": "Gone suites",
    "ambiguous": "Ambiguous suites", "shared": "Shared suite plans", "unchanged": "Unchanged suites",
}


def _quote(value):
    return json.dumps(value, ensure_ascii=False)


def _line(value):
    return " ".join(value.splitlines())


def _case_line(change):
    status = _CASE_KINDS[change.kind]
    fields = change.fields + (("category",) if change.category_kind == change.kind else ())
    if fields:
        status += f" ({', '.join(fields)})"
    if change.problem:
        status += f" ({_line(change.problem)})"
    if change.kind == "conflict":
        status += " | conflicting fields kept"
    if change.restored and change.kind != "restored":
        status += " | " + _CASE_KINDS["restored"]
    if change.category_kind and change.category_kind != change.kind:
        status += f" | {_CASE_KINDS[change.category_kind]} (category)"
    if change.moved:
        status += f" | moved to suite {change.suite_id} from Kiwi plan {change.from_plan}"
        if change.category_kind == "will update":
            status += f", category {_quote(change.values['category'])}"
    if change.move_kept:
        status += " | Kiwi suite move kept"
    if change.tags:
        status += " | add tags " + ", ".join(map(_quote, change.tags))
    if change.files:
        status += " | add files " + ", ".join(file.uuid for file in change.files)
    if change.rewrite_links:
        status += " | rewrite Kiwi attachment links"
    if change.pending:
        status += " | finish case creation"
    return f"{_line(change.key)}: {status}"


def _suite_line(change):
    if change.kind == "shared":
        ids = ", ".join(map(str, change.shared_suites))
        return f"suites {ids} {_quote(change.title)}: share Kiwi plan {change.plan_id} (report only)"
    label = f"suite {change.suite_id}"
    if change.title:
        label += " " + _quote(change.title)
    if change.kind == "ambiguous":
        return f"{label}: ambiguous ({change.problem})"
    if change.kind == "gone":
        status = ("would be deactivated" if change.deactivate else
                  "already inactive" if change.already_inactive else "has cases or child plans, report only")
        return f"{label}: gone ({status})"
    if change.kind == "new":
        parent = f" under suite {change.parent_suite}" if change.parent_suite is not None else ""
        return f"{label}: new{parent}"
    actions = []
    if change.rename_from is not None:
        actions.append(f"renamed from {_quote(change.rename_from)}")
    if change.moved:
        parent = f"suite {change.parent_suite}" if change.parent_suite is not None else "project root"
        actions.append(f"moved to {parent}")
    if change.add_marker:
        actions.append("matched without a marker")
    if change.fill_description:
        actions.append("description would be filled")
    if change.description_differs:
        actions.append("description differs, report only")
    return f"{label}: " + (" | ".join(actions) or "unchanged")


def _sections(lines, groups, labels, render):
    for kind, label in labels.items():
        entries = groups[kind]
        if entries:
            lines.extend(("", f"{label} ({len(entries)})"))
            if kind != "unchanged":
                lines.extend(map(render, entries))


def format_report(report):
    cases, suites, failures = list(report["cases"]), list(report["suites"]), list(report["failures"])
    by_case, by_suite = defaultdict(list), defaultdict(list)
    case_counts = Counter(change.kind for change in cases)
    case_counts["moved"] = sum(change.moved for change in cases)
    case_counts["additions"] = sum(bool(change.tags or change.files or change.rewrite_links) for change in cases)
    case_counts["kept"] = sum(change.move_kept for change in cases)
    case_counts["restored"] = sum(change.restored for change in cases)
    case_counts["pending"] = sum(change.pending for change in cases)
    suite_counts = Counter(change.kind for change in suites)
    for change in cases:
        kind = change.kind
        if kind == "unchanged":
            if change.move_kept:
                kind = "kept"
            elif change.pending:
                kind = "pending"
            elif change.moved:
                kind = "moved"
            elif change.tags or change.files or change.rewrite_links:
                kind = "additions"
        by_case[kind].append(change)
    for change in suites:
        by_suite[change.kind].append(change)

    dry_run = report.get("dry_run", True)
    mode = "preview" if dry_run else "write"
    scope = "writes nothing to Kiwi or Zebrunner" if dry_run else "changes apply to Kiwi only"
    lines = [
        f"Case sync {mode} | {_line(report['project'])} | {scope}",
        "Cases — " + ", ".join(f"{label.lower()} {case_counts[kind]}" for kind, label in _CASE_SECTIONS.items()),
        "Suites — " + ", ".join(f"{label.lower()} {suite_counts[kind]}" for kind, label in _SUITE_SECTIONS.items()),
        f"Source failures: {len(failures)}",
        f"{report['phase']} | {report['processed']}/{report['total']} cases checked",
    ]
    if report.get("product_new"):
        lines.append("New Kiwi product required for new suites.")
    _sections(lines, by_case, _CASE_SECTIONS, _case_line)
    _sections(lines, by_suite, _SUITE_SECTIONS, _suite_line)
    if failures:
        lines.extend(("", f"Source failures ({len(failures)})", *map(_line, failures)))
    if not dry_run:
        for field, title in (("written", "Written"), ("skipped", "Skipped"), ("write_failures", "Write failures")):
            entries = list(report[field])
            lines.extend(("", f"{title} ({len(entries)})", *map(_line, entries)))
    if report["phase"] == "Complete" and not failures and not (
        any(map(case_work, cases)) or any(map(suite_work, suites))
    ):
        lines.append("Nothing to write.")
    return "\n".join(lines)
