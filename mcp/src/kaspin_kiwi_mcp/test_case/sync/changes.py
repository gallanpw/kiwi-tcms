"""Compute comparison results without applying changes to either system."""
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ..backup.completeness import _case_fields, _parameters, _tag_names, tag_skip_reason
from ..backup.files import UUID, attachment_paths
from ..backup.zebrunner import to_pivot_case
from ..common.importer import PRIORITY, case_text, parameter_block
from .suites import clean

_TEXT_FIELDS = ("requirement", "notes")
_RELATIONS = {"priority": "value", "case_status": "name"}
_LABELS = {"summary": "title", "case_status": "draft status"}
_PARAMETERS = re.compile(r"(?:\A|\n\n)(\*\*Parameters\*\*\n\n(`{3,})\n(.*?)\n\2)(?=\n\n|\Z)", re.DOTALL)


@dataclass(frozen=True)
class CaseChange:
    key: str
    kind: str
    case_id: int | None = None
    suite_id: int | None = None
    fields: tuple = ()
    values: dict = field(default_factory=dict)
    moved: bool = False
    from_plan: int | None = None
    category_kind: str | None = None
    tags: tuple = ()
    files: tuple = ()
    problem: str = ""
    plan_id: int | None = None


@dataclass(frozen=True)
class FileAddition:
    uuid: str
    references: tuple


class ComparisonError(ValueError):
    pass


class TextComparison:
    def __init__(self, references, attachments):
        self.references = references
        paths = {path: uuid for uuid, paths in attachments.items() for path in paths}
        self.paths = paths
        self.pattern = None
        if paths:
            alternatives = "|".join(re.escape(path) for path in sorted(paths, key=len, reverse=True))
            self.pattern = re.compile(r"(?<![\w/.:?=&%+-])(?:" + alternatives + r")(?![\w/%+.-])")

    def normalize(self, text):
        text = clean(text)
        parameters = [match.span(1) for match in _PARAMETERS.finditer(text)]
        links = [(link.start(), link.end(), link["uuid"].lower()) for link in self.references.links(text)]
        if self.pattern:
            links.extend((link.start(), link.end(), self.paths[link[0]]) for link in self.pattern.finditer(text))
        for start, end, uuid in sorted(links, reverse=True):
            if not any(first <= start < last for first, last in parameters):
                text = text[:start] + f"\0file:{uuid}\0" + text[end:]
        return text


def _values(row, text):
    return {
        "summary": clean(row["summary"]),
        "text": text.normalize(row["text"]),
        "priority": clean(row["priority"]),
        "case_status": clean(row["case_status"]),
        **{name: clean(row.get(name)) for name in _TEXT_FIELDS},
    }


def _current(row):
    return {**row, **{name: row[f"{name}__{value}"] for name, value in _RELATIONS.items()}}


def _timestamp(value):
    # Python 3.10 only accepts three or six fractional digits.
    value = re.sub(r"\.(\d+)", lambda match: "." + match[1][:6].ljust(6, "0"), value, count=1)
    result = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    return result if result.tzinfo else result.replace(tzinfo=timezone.utc)


def _added_parameters(before, after):
    # Backfill inserts one exact renderer block at the end of Description.
    prefix = "**Description**\n\n"
    if not after.startswith(prefix):
        return False
    for match in _PARAMETERS.finditer(after):
        tail = after[match.end():]
        if (tail and not re.match(r"\n\n\*\*(?:Setup|Actions|Expected results|Teardown)\*\*\n\n", tail)
                or match[1] != parameter_block(match[3])):
            continue
        start = 0 if match.start(1) == len(prefix) else match.start()
        end = match.end() + (2 if not start else 0)
        if clean(after[:start] + after[end:]) == before or (not start and before == "(no steps)" and end >= len(after)):
            return True
    return False


def _history(kiwi, case_id):
    revisions = sorted(kiwi.call("TestCase.history", case_id),
                       key=lambda row: (_timestamp(row["history_date"]), row["history_id"]))
    if not revisions or revisions[0]["history_type"] != "+":
        raise ComparisonError("missing Kiwi creation history")
    return revisions


def _import_base(revisions, current_row, lookup, text, zeb):
    def related(row):
        return {
            **row,
            **{name: (current_row[f"{name}__{attr}"] if row[f"{name}_id"] == current_row[name]
                      else lookup(name, row[f"{name}_id"])) for name, attr in _RELATIONS.items()},
        }

    first = revisions[0]
    base = before = _values(related(first), text)
    base = base.copy()
    previous_category = first["category_id"]
    new_case = True
    for revision in revisions[1:]:
        after = _values(related(revision), text)
        changed = {name for name in base if before[name] != after[name]}
        additions = set()
        if "text" in changed and _added_parameters(before["text"], after["text"]):
            additions.add("text")
        if "notes" in changed and not before["notes"] and after["notes"].startswith("[Zebrunner]\n"):
            additions.add("notes")
        if "requirement" in changed and not before["requirement"]:
            # A standalone fill with a different value could be a QA edit.
            same_import = (
                new_case and first.get("history_user_id") is not None
                and revision.get("history_user_id") == first["history_user_id"]
                and _timestamp(revision["history_date"]) - _timestamp(first["history_date"]) <= timedelta(seconds=10)
            )
            if after["requirement"] == zeb["requirement"] or additions or same_import:
                additions.add("requirement")
        if changed <= additions and revision["category_id"] == previous_category:
            for name in additions:
                if base[name] == before[name]:
                    base[name] = after[name]
        if changed:
            new_case = False
        before = after
        previous_category = revision["category_id"]
    return base


def compare_case(kiwi, key, item, suite, row, tags, memberships, homes, match, references, lookup):
    case = to_pivot_case(item)
    sid, case_id = case["suite"], row["id"] if row else None
    values = {
        "summary": case["title"].strip(),
        "text": case_text(case, parameters=_parameters(case)),
        "priority": PRIORITY.get(case["priority"], PRIORITY["Not set"]),
        "case_status": "PROPOSED" if case["draft"] else "CONFIRMED",
        "category": clean(suite["title"]),
        **dict.fromkeys(_TEXT_FIELDS, ""),
        **_case_fields(case),
    }
    wanted_tags = tuple(name for name in _tag_names(case) if name not in tags and not tag_skip_reason(name))
    refs = references.for_case(case)
    files = tuple(FileAddition(uuid, tuple(sources)) for uuid, sources in refs.items() if UUID.fullmatch(uuid))
    if row is None:
        return CaseChange(key, "new", suite_id=sid, values=values, tags=wanted_tags, files=files, plan_id=match.plan_id)

    attached = {}
    raw_text_differs = clean(row["text"]) != clean(values["text"])
    if refs or raw_text_differs:
        attached = attachment_paths(kiwi, case_id)
    files = tuple(file for file in files if file.uuid not in attached)
    text = TextComparison(references, attached)
    cur = _values(_current(row), text)
    zeb = _values(values, text)
    category = clean(row["category__name"])

    # An existing link to the target always wins over extra links added in Kiwi.
    old = memberships & homes.keys() if match.plan_id not in memberships else set()
    if len(old) > 1:
        old = {pid for pid in old if clean(homes[pid]["name"]) == category}
        if len(old) != 1:
            return CaseChange(key, "ambiguous", case_id, sid, problem="multiple possible original suite plans")
    old_plan = next(iter(old), None)
    moved = old_plan is not None
    fields = tuple(name for name in zeb if cur[name] != zeb[name])
    category_differs = category != values["category"]
    kind = "unchanged"
    category_kind = None
    updates = {}
    if fields or category_differs:
        revisions = _history(kiwi, case_id)
        first = revisions[0]
        if fields:
            base = _import_base(revisions, row, lookup, text, zeb)
            source_changed = (zeb != base and _timestamp(item["lastModifiedAt"])
                              > _timestamp(first["history_date"]) - timedelta(hours=24))
            if cur == base:
                kind = "will update" if source_changed else "format difference"
            else:
                kind = "conflict" if source_changed else "edited in Kiwi"
            if kind == "will update":
                updates.update((name, values[name]) for name in fields)
        if category_differs:
            category_kind = "edited in Kiwi"
            origin = old_plan if moved else match.plan_id if match.plan_id in memberships else None
            # Case history has the category ID. The original suite plan name
            # supplies an additional check for in-place Kiwi category renames.
            if row["category"] == first["category_id"] and (
                origin is None or category == clean(homes[origin]["name"])
            ):
                category_kind = "will update"
                updates["category"] = values["category"]
            if kind == "unchanged":
                kind = category_kind
    return CaseChange(
        key, kind, case_id, sid, tuple(_LABELS.get(name, name) for name in fields),
        updates, moved=moved, from_plan=old_plan, category_kind=category_kind, tags=wanted_tags, files=files,
        plan_id=match.plan_id,
    )
