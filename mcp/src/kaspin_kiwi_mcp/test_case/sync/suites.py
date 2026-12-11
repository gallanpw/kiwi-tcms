"""Match Zebrunner suite identities to Kiwi plans and describe structural changes."""
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from ...test_run.backup.importer import FALLBACK_PLAN
from ..common.importer import SUITE_MARKER

_MARKER = re.compile(re.escape(SUITE_MARKER) + r"([0-9]+)")


def clean(value):
    # Kiwi's web and RPC forms use Django CharField (strip=True).
    return (value or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def markers(plan):
    return {int(match[1]) for line in clean(plan.get("text")).split("\n")
            if (match := _MARKER.fullmatch(line))}


def suite_id(item):
    suite = item.get("testSuite")
    return suite.get("id") if isinstance(suite, dict) and type(suite.get("id")) is int else None


@dataclass(frozen=True)
class SuiteMatch:
    plan_id: int | None = None
    problem: str = ""
    shared_suites: tuple[int, ...] = ()


@dataclass(frozen=True)
class SuiteChange:
    suite_id: int
    title: str
    plan_id: int | None = None
    parent_suite: int | None = None
    parent_plan: int | None = None
    rename_from: str | None = None
    move_from: int | None = None
    moved: bool = False
    add_marker: bool = False
    fill_description: str = ""
    description_differs: bool = False
    kind: str = "unchanged"
    problem: str = ""
    deactivate: bool = False
    already_inactive: bool = False
    shared_suites: tuple[int, ...] = ()


def _case_overlap(items, case_ids, memberships):
    suite_sizes, plan_sizes = Counter(), Counter()
    overlaps = defaultdict(Counter)
    for key, rows in items.items():
        for item in rows:
            sid = suite_id(item)
            if sid is None or item.get("deleted"):
                continue
            suite_sizes[sid] += 1
            if len(rows) == 1 and len(case_ids.get(key, ())) == 1:
                cid, = case_ids[key]
                for pid in memberships.get(cid, ()):
                    overlaps[sid][pid] += 1
                    plan_sizes[pid] += 1
    return suite_sizes, plan_sizes, overlaps


def _match_shared_plans(groups, matches, by_name, plan_markers, used, evidence, suite_sizes, overlaps):
    """The importer reuses a plan for any siblings with the same name."""
    owners = defaultdict(set)
    for sid, match in matches.items():
        if match.plan_id is not None:
            owners[match.plan_id].add(sid)
    for (parent, name), siblings in groups.items():
        if len(siblings) < 2 or siblings <= matches.keys():
            continue
        if parent is not None and (parent not in matches or matches[parent].plan_id is None):
            continue
        parent_plan = matches[parent].plan_id if parent is not None else None
        candidates = by_name[parent_plan, name]
        if len(candidates) != 1:
            continue
        pid, = candidates
        if not plan_markers[pid] <= siblings or (pid in used and not owners[pid]):
            continue
        if not owners[pid] <= siblings or any(
            matches[sid].problem or matches[sid].plan_id not in (None, pid)
            for sid in siblings & matches.keys()
        ):
            continue
        # Preserve a credible separate plan for a sibling when the named plan
        # lacks most of that sibling's cases.
        if any(evidence.get(sid) and 2 * overlaps[sid][pid] <= suite_sizes[sid] for sid in siblings):
            continue
        shared = SuiteMatch(pid, shared_suites=tuple(sorted(siblings)))
        for sid in siblings:
            matches[sid] = shared
        used.add(pid)
        owners[pid].update(siblings)


def match_suites(tree, plans, items, case_ids, memberships, *, known=None, use_case_evidence=True):
    available = {pid: plan for pid, plan in plans.items() if plan["name"] != FALLBACK_PLAN}
    plan_markers = {pid: markers(plan) for pid, plan in available.items()}
    marked = defaultdict(set)
    unmarked = set()
    by_name = defaultdict(set)
    for pid, plan in available.items():
        ids = plan_markers[pid]
        by_name[plan["parent"], clean(plan["name"])].add(pid)
        if ids:
            for sid in ids:
                marked[sid].add(pid)
        else:
            unmarked.add(pid)

    matches = dict(known or ())
    used = {match.plan_id for match in matches.values() if match.plan_id is not None}

    def assign(candidates):
        claims = Counter(pid for pids in candidates.values() for pid in pids)
        used.update(claims)
        for sid, pids in candidates.items():
            if len(pids) == 1:
                pid = next(iter(pids))
                if claims[pid] == 1 and len(plan_markers[pid]) <= 1:
                    matches[sid] = SuiteMatch(pid)
                    continue
            matches[sid] = SuiteMatch(problem="multiple suite or plan matches")

    assign({s["id"]: marked[s["id"]] for s in tree if s["id"] not in matches and marked[s["id"]]})
    suite_sizes, plan_sizes, overlaps = _case_overlap(items, case_ids, memberships)
    # Each side must have a strict majority. A small number of moved cases or
    # links to a QA plan then cannot veto the old suite's identity.
    evidence = {
        sid: {pid for pid, count in votes.items()
              if pid in unmarked and 2 * count > suite_sizes[sid] and 2 * count > plan_sizes[pid]}
        for sid, votes in overlaps.items()
    } if use_case_evidence else {}

    children = defaultdict(list)
    siblings = defaultdict(set)
    for suite in tree:
        siblings[suite["parent"], clean(suite["title"])].add(suite["id"])
        if suite["parent"] is not None:
            children[suite["parent"]].append(suite["id"])

    # Strong evidence can unlock parent matches, which in turn let us resolve
    # ties between a suite plan and extra plans containing the same cases.
    while True:
        _match_shared_plans(siblings, matches, by_name, plan_markers, used, evidence, suite_sizes, overlaps)
        direct, tied, waiting_for_parent, inferred, names = {}, {}, {}, {}, {}
        for suite in tree:
            sid, parent = suite["id"], suite["parent"]
            if sid in matches:
                continue
            parent_match = matches.get(parent)
            named = set()
            if parent is None or (parent_match and parent_match.plan_id is not None):
                parent_id = parent_match.plan_id if parent_match else None
                named = (by_name[parent_id, clean(suite["title"])] & unmarked) - used
            if candidates := evidence.get(sid, set()) - used:
                choices = candidates & named or candidates
                scores = {pid: (overlaps[sid][pid], -plan_sizes[pid]) for pid in choices}
                best = max(scores.values())
                winners = {pid for pid, score in scores.items() if score == best}
                if len(candidates) > 1 and parent is not None and parent_match is None:
                    waiting_for_parent[sid] = winners
                else:
                    (direct if len(winners) == 1 else tied)[sid] = winners
                continue
            if sid not in suite_sizes:
                pids = {available[match.plan_id]["parent"] for child in children[sid]
                        if (match := matches.get(child)) and match.plan_id is not None}
                if candidates := (pids & unmarked) - used:
                    inferred[sid] = candidates
            if named:
                names[sid] = named
        if direct:
            assign(direct)
        elif inferred:
            assign(inferred)
        elif names:
            assign(names)
        elif waiting_for_parent:
            assign(waiting_for_parent)
        else:
            assign(tied)
            break

    for suite in reversed(tree):
        sid = suite["id"]
        if sid not in matches and sid not in suite_sizes and any(
            child in matches and matches[child].problem for child in children[sid]
        ):
            matches[sid] = SuiteMatch(problem="child suite matches are ambiguous")

    for suite in tree:
        sid, parent = suite["id"], suite["parent"]
        if parent is not None and matches[parent].problem:
            matches[sid] = SuiteMatch(problem=f"parent suite {parent} is ambiguous")
        else:
            matches.setdefault(sid, SuiteMatch())
            title = clean(suite["title"])
            if matches[sid] == SuiteMatch():
                if title == FALLBACK_PLAN:
                    matches[sid] = SuiteMatch(problem="title reserved for Kiwi test run backups")
                elif len(siblings[parent, title]) > 1:
                    matches[sid] = SuiteMatch(problem="missing plan with a repeated sibling title")
                elif parent is None or matches[parent].plan_id is not None:
                    parent_plan = matches[parent].plan_id if parent is not None else None
                    if by_name[parent_plan, title]:
                        matches[sid] = SuiteMatch(problem="name and parent already belong to another Kiwi plan")
    return matches


def suite_changes(tree, selected, matches, plans, *, gone=(), occupied=()):
    shared_plans = set()
    for suite in tree:
        sid, parent, title = suite["id"], suite["parent"], clean(suite["title"])
        if sid not in selected:
            continue
        match = matches[sid]
        parent_plan = matches[parent].plan_id if parent is not None else None
        if match.problem:
            yield SuiteChange(sid, title, kind="ambiguous", problem=match.problem)
        elif match.shared_suites:
            if match.plan_id not in shared_plans:
                shared_plans.add(match.plan_id)
                yield SuiteChange(sid, title, match.plan_id, kind="shared", shared_suites=match.shared_suites)
        elif match.plan_id is None:
            yield SuiteChange(sid, title, parent_suite=parent, parent_plan=parent_plan,
                              fill_description=suite.get("description", ""), kind="new")
        else:
            plan = plans[match.plan_id]
            marker = f"{SUITE_MARKER}{sid}"
            text = clean(plan.get("text"))
            description = clean("\n".join(line for line in text.split("\n") if line != marker))
            target = clean(suite.get("description"))
            # Marking an empty plan leaves only the marker, so its description
            # can be filled in the same update.
            fill = target and (text == marker or not text)
            renamed = clean(plan["name"]) != title
            moved = plan["parent"] != parent_plan or (parent is not None and parent_plan is None)
            differs = description != target and not fill
            add_marker = sid not in markers(plan)
            kind = "changed" if renamed or moved or differs or fill or add_marker else "unchanged"
            yield SuiteChange(
                sid, title, match.plan_id, parent, parent_plan,
                rename_from=plan["name"] if renamed else None, move_from=plan["parent"], moved=moved,
                add_marker=add_marker, fill_description=suite["description"] if fill else "",
                description_differs=differs, kind=kind,
            )

    by_marker = defaultdict(list)
    parents = {plan["parent"] for plan in plans.values()}
    for pid in gone:
        plan = plans[pid]
        if plan["name"] != FALLBACK_PLAN:
            for sid in markers(plan):
                by_marker[sid].append(plan)
    listed = {suite["id"] for suite in tree}
    for sid, candidates in sorted(by_marker.items()):
        if sid in listed:
            continue
        if len(candidates) > 1 or len(markers(candidates[0])) > 1:
            yield SuiteChange(sid, "", kind="ambiguous", problem="multiple suite or plan matches")
            continue
        plan, = candidates
        pid = plan["id"]
        empty = pid not in occupied and pid not in parents
        yield SuiteChange(sid, plan["name"], pid, kind="gone",
                          deactivate=empty and plan["is_active"], already_inactive=not plan["is_active"])
