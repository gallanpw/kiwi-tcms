"""Case-key matching and execution ownership shared by sync and its project report."""
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from ..backup.importer import _case_key


class CaseTags:
    def __init__(self, kiwi, product_id, project):
        self.cases = defaultdict(set)
        self.keys = defaultdict(set)
        key_tag = re.compile(re.escape(project) + r"-[0-9]+")
        for tag in kiwi.call("Tag.filter", {"case__category__product": product_id}):
            name, case_id = tag["name"], tag["case"]
            if case_id is None:
                continue
            self.cases[name].add(case_id)
            if key_tag.fullmatch(name):
                self.keys[case_id].add(name)


@dataclass(frozen=True)
class Match:
    key: str
    case_id: int | None = None
    execution: dict | None = None
    problem: str | None = None
    new_case: bool = False


def compare_cases(items, executions, tags):
    keys = [_case_key(item) for item in items]
    repeats = Counter(keys)
    by_case = defaultdict(list)
    for row in executions:
        by_case[row["case"]].append(row)
    # Even an ambiguous source key protects every case it could match.
    targets = Counter(case_id for key in repeats if key for case_id in tags.cases.get(key, ()))
    absent = [row for row in executions if row["case"] not in targets]
    matches = []
    for key in keys:
        case_ids = tags.cases.get(key, ())
        if repeats[key] > 1:
            match = Match(key, problem="repeated Zebrunner case key")
        elif not key or not case_ids:
            match = Match(key, problem="case key missing in Kiwi. Import the case first with import_from_zebrunner.",
                          new_case=bool(key))
        elif len(case_ids) > 1:
            match = Match(key, problem="case key ambiguous in Kiwi. Resolve duplicate key tags before syncing.")
        else:
            case_id = next(iter(case_ids))
            rows = by_case[case_id]
            if targets[case_id] > 1:
                match = Match(key, problem="several Zebrunner keys match the same Kiwi case")
            elif len(rows) > 1:
                match = Match(key, problem="multiple executions of this case in Kiwi")
            else:
                match = Match(key, case_id, rows[0] if rows else None, new_case=not rows)
        matches.append(match)
    return matches, absent


def _executor_field(row, field, executor):
    value = row[field]
    identity = value if isinstance(executor, int) else row.get(f"{field}__username")
    return value is not None and identity == executor


def _has_dates(row):
    return bool(row["start_date"] or row["stop_date"])


def hand_edited(row, executor):
    return _has_dates(row) or any(
        row[field] is not None and not _executor_field(row, field, executor)
        for field in ("assignee", "tested_by")
    )


def executor_assigned(row, executor):
    return all(_executor_field(row, field, executor) for field in ("assignee", "tested_by"))


def removable(row, executor):
    if _has_dates(row):
        return False
    if row["status__name"] == "IDLE":
        return row["assignee"] is None and row["tested_by"] is None
    return executor_assigned(row, executor)
