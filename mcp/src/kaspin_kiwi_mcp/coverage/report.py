"""Match a Zebrunner snapshot to Kiwi and render the coverage report."""
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from heapq import nsmallest

from ..test_run.backup.importer import MARKER, _completed_notes, _marked_paths, _run_marker
from ..test_run.backup.zebrunner import run_path


@dataclass(slots=True)
class Counts:
    backed: int = 0
    cases: int = 0
    missing_plans: int = 0
    complete_suites: int = 0
    suites: int = 0

    @property
    def complete(self):
        return self.backed == self.cases and self.missing_plans == 0

    @property
    def status(self):
        if self.complete:
            return "lengkap"
        if not self.cases:
            return "belum (kosong di sumber)"
        if not self.backed:
            return "belum"
        if self.backed == self.cases:
            return f"sebagian ({self.missing_plans} plan belum ada)"
        return "sebagian"

    def add(self, other):
        self.backed += other.backed
        self.cases += other.cases
        self.missing_plans += other.missing_plans
        self.complete_suites += other.complete_suites
        self.suites += other.suites


def _plans_and_tags(kiwi, product, project):
    plans = {}
    for plan in kiwi.call("TestPlan.filter", {"product": product}):
        key = (plan["parent"], plan["name"].strip())
        plans[key] = min(plan["id"], plans.get(key, plan["id"]))
    # Tag.filter emits one row per matching case and can repeat it for other
    # tag relations. Only the decoded names of case tags are needed.
    tags = {
        tag["name"] for tag in kiwi.call(
            "Tag.filter", {"case__category__product": product, "name__startswith": project + "-"}
        )
    }
    return plans, tags


def _runs(kiwi, product, project, run_ids):
    paths = {run_path(project, run_id) for run_id in run_ids}
    complete, incomplete = set(), set()
    if paths and product is not None:
        marker = _run_marker(run_path(re.escape(project), r"[0-9]+"))
        for run in kiwi.call("TestRun.filter", {"plan__product": product, "notes__contains": MARKER}):
            matched = complete if _completed_notes(run) is None else incomplete
            matched.update(path for path in _marked_paths(run, marker) if path in paths)
    return len(complete), len(paths), len(incomplete - complete)


class ProjectCoverage:
    def __init__(self, kiwi, project, snapshot, *, include_runs):
        self.project = project
        self.snapshot = snapshot
        product = kiwi.first("Product.filter", {"name": project})
        product_id = product["id"] if product else None
        self.product_missing = product_id is None
        plans, self.tags = _plans_and_tags(kiwi, product_id, project) if product else ({}, set())
        self.runs = _runs(kiwi, product_id, project, snapshot.run_ids) if include_runs else None
        self.children = defaultdict(list)
        self.plans = {}
        self.totals = {}
        self.direct_cases = Counter(suite_id for _, suite_id in snapshot.cases)
        self.direct_backed = Counter(suite_id for key, suite_id in snapshot.cases if key in self.tags)

        for suite in snapshot.suites:
            self.children[suite.parent].append(suite)
            parent = self.plans.get(suite.parent)
            plan = plans.get((parent, suite.title.strip())) if suite.parent is None or parent is not None else None
            self.plans[suite.id] = plan
            self.totals[suite.id] = Counts(
                self.direct_backed[suite.id], self.direct_cases[suite.id], int(plan is None), suites=1
            )

        self.total = Counts()
        for suite in reversed(snapshot.suites):
            counts = self.totals[suite.id]
            counts.complete_suites += counts.complete
            parent_counts = self.total if suite.parent is None else self.totals[suite.parent]
            parent_counts.add(counts)

    def missing_keys(self, suite_id):
        return (key for key, sid in self.snapshot.cases if sid == suite_id and key not in self.tags)

    def summary(self):
        return ProjectSummary(self.total, self.runs, self.product_missing, self.snapshot.outside_tree)


@dataclass(frozen=True, slots=True)
class ProjectSummary:
    total: Counts
    runs: tuple[int, int, int]
    product_missing: bool
    outside_tree: int


def _percentage(backed, total):
    if not total:
        return "-"
    percent = 100 * backed // total
    return "<1%" if backed and not percent else f"{percent}%"


def _metric(label, backed, total, percent=True):
    count = f"{label} {backed}/{total}"
    return f"{count} ({_percentage(backed, total)})" if percent else count


def _summary(counts, runs=None):
    values = [
        _metric("case", counts.backed, counts.cases),
        _metric("suite", counts.complete_suites, counts.suites),
    ]
    if runs is not None:
        backed, total, incomplete = runs
        run = _metric("run", backed, total)
        values.append(f"{run}, {incomplete} terpotong" if incomplete else run)
    return values


def _widths(rows):
    return [max(map(len, column)) for column in zip(*rows)]


def _columns(row, widths):
    return "   ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip()


def _name(title):
    title = " ".join(title.strip().splitlines())
    return title if len(title) <= 60 else title[:59] + "…"


def _path(suite, suites):
    titles = [_name(suite.title)]
    while suite.parent is not None:
        suite = suites[suite.parent]
        titles.append(_name(suite.title))
    return " > ".join(reversed(titles))


def select_suite(project, suites, query):
    """Return a Suite or a message explaining why no single suite was selected."""
    if query.isdecimal():
        suite_id = int(query)
        return next((s for s in suites if s.id == suite_id), f"Suite {query} tidak ditemukan di {project}.")
    text = query.casefold()
    exact = sorted((s for s in suites if s.title.strip().casefold() == text), key=lambda s: s.id)
    if len(exact) == 1:
        return exact[0]
    if exact:
        heading = f'Ada {len(exact)} suite bernama "{query}" di {project}:'
        matches = exact
    else:
        matches = sorted((s for s in suites if text in s.title.casefold()), key=lambda s: s.id)[:10]
        heading = f'Tidak ada suite bernama "{query}" di {project}.'
        if matches:
            heading += "\nNama yang mengandung teks tersebut:"
    if not matches:
        return heading
    by_id = {s.id: s for s in suites}
    rows = [(str(s.id), _path(s, by_id)) for s in matches]
    widths = _widths(rows)
    return "\n".join([heading, *("  " + _columns(row, widths) for row in rows),
                      "Sebut nomornya atau tempel URL suite."])


def outside_note(count, project=""):
    detail = f"{count} case di luar pohon suite tidak dihitung."
    return f"{project}: {detail}" if project else detail


def all_projects(rows):
    summaries = {
        project: [project, *_summary(result.total, result.runs)]
        for project, result in rows if isinstance(result, ProjectSummary)
    }
    total_row = []
    if summaries:
        total = Counts()
        runs = []
        for _, result in rows:
            if isinstance(result, ProjectSummary):
                total.add(result.total)
                runs.append(result.runs)
        label = "TOTAL" if len(runs) == len(rows) else f"TOTAL ({len(runs)} dari {len(rows)} project)"
        total_row = [label, *_summary(total, tuple(map(sum, zip(*runs))))]
    widths = _widths([*summaries.values(), total_row]) if total_row else [0, 0, 0, 0]
    widths[0] = max(widths[0], max((len(project) for project, _ in rows), default=0))
    lines, notes = [], []
    for project, result in rows:
        if isinstance(result, str):
            lines.append(f"{project.ljust(widths[0])}   gagal: {result}")
            continue
        line = _columns(summaries[project], widths)
        if result.product_missing:
            line += "  (product belum ada di Kiwi)"
        lines.append(line)
        if result.outside_tree:
            notes.append(outside_note(result.outside_tree, project))
    if total_row:
        lines.append(_columns(total_row, widths))
    return "\n".join(lines + notes) if lines else "Tidak ada project Zebrunner."


def _suite_rows(rows, label, show_all):
    incomplete, complete = [], []
    for name, counts in rows:
        row = (name, _metric("case", counts.backed, counts.cases, counts.complete or bool(counts.backed)),
               counts.status)
        (complete if counts.complete else incomplete).append(row)
    widths = _widths(incomplete + complete if show_all else incomplete)
    if incomplete:
        lines = ["Belum selesai:", *("  " + _columns(row, widths) for row in incomplete)]
    else:
        lines = ["Semua suite lengkap."]
    if show_all and complete:
        lines.extend(["Lengkap:", *("  " + _columns(row, widths) for row in complete)])
    else:
        count = sum(counts.suites > 0 and counts.complete for _, counts in rows)
        hidden = " (disembunyikan, show_all=true untuk menampilkan)" if count and not show_all else ""
        lines.append(f"Lengkap: {count} {label}{hidden}")
    return lines


DIRECT = "(langsung di suite ini)"


def _key_order(key):
    suffix = key.rsplit("-", 1)[-1]
    return (int(suffix) if suffix.isdecimal() else float("inf"), key)


def _leaf_lines(coverage, suite, counts):
    plan = coverage.plans[suite.id]
    if counts.complete:
        return [f"  Lengkap. Plan Kiwi: TP-{plan}"]
    missing = counts.cases - counts.backed
    if missing:
        keys = nsmallest(15, coverage.missing_keys(suite.id), key=_key_order)
        suffix = " ..." if missing > len(keys) else ""
        lines = [f"  Belum dibackup ({missing}): " + ", ".join(keys) + suffix]
    else:
        lines = [f"  {counts.status}."]
    if plan is None:
        lines.append("  Plan Kiwi belum ada.")
    return lines


def detail(coverage, suite, show_all):
    if suite is None:
        header = [coverage.project, *_summary(coverage.total, coverage.runs)]
        rows = [(_name(s.title), coverage.totals[s.id]) for s in coverage.children[None]]
        lines = ["", *_suite_rows(rows, "suite akar", show_all)]
    else:
        by_id = {s.id: s for s in coverage.snapshot.suites}
        counts = coverage.totals[suite.id]
        header = [f"{coverage.project} > {_path(suite, by_id)} (suite {suite.id})", *_summary(counts)]
        children = coverage.children[suite.id]
        if not children:
            lines = _leaf_lines(coverage, suite, counts)
        else:
            rows = []
            direct = Counts(coverage.direct_backed[suite.id], coverage.direct_cases[suite.id])
            if direct.cases and (show_all or not direct.complete):
                rows.append((DIRECT, direct))
            rows.extend((_name(s.title), coverage.totals[s.id]) for s in children)
            lines = ["", *_suite_rows(rows, "sub-suite", show_all)]
            if counts.status.startswith("sebagian ("):
                lines.append(f"  {counts.status}.")
    if coverage.snapshot.outside_tree:
        lines.append(outside_note(coverage.snapshot.outside_tree))
    return "\n".join(["   ".join(header), *lines])
