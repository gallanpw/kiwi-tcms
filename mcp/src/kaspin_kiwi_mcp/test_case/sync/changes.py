"""Compute comparison results without applying changes to either system."""
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ..backup.completeness import _case_fields, _parameters, _tag_names, tag_skip_reason
from ..backup.files import UUID, attachment_paths
from ..backup.zebrunner import to_pivot_case
from ..common.importer import PRIORITY, case_text, parameter_block, pending_sync_case
from . import journal
from .suites import clean, markers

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
    pending: bool = False
    rewrite_links: bool = False
    move_intent: dict | None = None
    move_kept: bool = False
    restored: bool = False
    attachments: dict | None = None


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

    def source_links(self, text):
        parameters = [match.span(1) for match in _PARAMETERS.finditer(text)]
        return [link for link in self.references.links(text)
                if not any(first <= link.start() < last for first, last in parameters)]

    def normalize(self, text):
        text = clean(text)
        parameters = [match.span(1) for match in _PARAMETERS.finditer(text)]
        links = [(link.start(), link.end(), link["uuid"].lower()) for link in self.source_links(text)]
        if self.pattern:
            links.extend((link.start(), link.end(), self.paths[link[0]]) for link in self.pattern.finditer(text))
        for start, end, uuid in sorted(links, reverse=True):
            if not any(first <= start < last for first, last in parameters):
                text = text[:start] + f"\0file:{uuid}\0" + text[end:]
        return text

    def render(self, value, attached):
        for link in reversed(self.source_links(value)):
            if paths := attached.get(link["uuid"].lower()):
                value = value[:link.start()] + paths[0] + value[link.end():]
        return value


def fingerprint(row, name, text):
    if name in journal.RELATIONS:
        value = row.get(f"{name}_id", row.get(name))
    else:
        value = text.normalize(row[name]) if name == "text" else clean(row.get(name))
    return journal.digest(value)


def _category_matches_plan(kiwi, plan, category):
    name = clean(plan["name"])
    return category == name or journal.renamed_from(kiwi, plan["id"], category, name)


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


def _related(row, current, lookup):
    return {
        **row,
        **{name: (current[f"{name}__{attr}"] if row[f"{name}_id"] == current[name]
                  else lookup(name, row[f"{name}_id"])) for name, attr in _RELATIONS.items()},
    }


def _import_base(revisions, current_row, lookup, text, zeb):
    first = revisions[0]
    base = before = _values(_related(first, current_row, lookup), text)
    base = base.copy()
    previous_category = first["category_id"]
    new_case = True
    for revision in revisions[1:]:
        after = _values(_related(revision, current_row, lookup), text)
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


def compare_case(kiwi, key, item, suite, row, tags, memberships, homes, match, references, lookup,
                 *, overwrite=False, restore_status=None):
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

    attached = None
    raw_text_differs = clean(row["text"]) != clean(values["text"])
    if refs or raw_text_differs:
        attached = attachment_paths(kiwi, case_id)
    files = tuple(file for file in files if file.uuid not in (attached or {}))
    text = TextComparison(references, attached or {})
    pending = row.get("extra_link") == pending_sync_case(key)
    rewrite_links = any(
        link["uuid"].lower() in refs and UUID.fullmatch(link["uuid"])
        for link in text.source_links(clean(row["text"]))
    )
    cur = _values(_current(row), text)
    zeb = _values(values, text)
    category = clean(row["category__name"])

    # An existing link to the target always wins over extra links added in Kiwi.
    linked_homes = memberships & homes.keys()
    old = linked_homes if match.plan_id not in memberships else set()
    if len(old) > 1:
        old = {pid for pid in old if clean(homes[pid]["name"]) == category}
        if len(old) != 1:
            return CaseChange(key, "ambiguous", case_id, sid, problem="multiple possible original suite plans")
    compared_fields = tuple(name for name in zeb if name != "case_status" or restore_status is None)
    fields = tuple(name for name in compared_fields if cur[name] != zeb[name])
    category_differs = category != values["category"]
    kind = "unchanged"
    category_kind = None
    updates = {}
    move_intent = None
    problem = ""
    move_kept = bool(not pending and memberships and match.plan_id not in memberships and not linked_homes)
    if fields or category_differs or linked_homes - {match.plan_id}:
        revisions = _history(kiwi, case_id)
        first = revisions[0]
        state = journal.read(kiwi, case_id, revisions, lambda r, name: fingerprint(r, name, text))
        intent = state.move
        if (intent and intent["suite"] == sid and intent["to"] == match.plan_id
                and memberships in (set(intent["members"]), set(intent["members"]) | {match.plan_id})
                and intent["from"] in memberships and intent["from"] in homes
                and all(r["history_id"] in state.applied for r in revisions if r["history_id"] > intent["after"])):
            old = {intent["from"]}
            move_intent = intent
        old_plan = next(iter(old), None)
        origin = old_plan if old_plan is not None else match.plan_id if match.plan_id in linked_homes else None
        category_base = state.revisions.get("category", first)["category_id"]
        category_is_base = row["category"] == category_base and (
            state.category_name is None or state.category_name == journal.digest(category)
        )
        if category_is_base and origin is not None and state.category_name is None:
            category_is_base = _category_matches_plan(kiwi, homes[origin], category)
        if old_plan is not None and move_intent is None:
            origin_plan = homes[old_plan]
            source_moved = category == clean(origin_plan["name"]) or category_is_base and category_differs
            if state.source_suite is not None:
                source_moved = state.source_suite != sid and (
                    source_moved or state.source_suite in markers(origin_plan)
                )
            elif row["category"] != category_base:
                imported_name = lookup("category", category_base)
                source_moved = imported_name is not None and _category_matches_plan(kiwi, origin_plan, clean(imported_name))
            if not source_moved:
                move_kept, old_plan = True, None
        if fields:
            base = _import_base(revisions, row, lookup, text, zeb)
            for name, revision in state.revisions.items():
                if name in compared_fields:
                    base[name] = _values(_related(revision, row, lookup), text)[name]
            source_changed = any(zeb[name] != base[name] for name in compared_fields if name in state.revisions)
            source_changed = source_changed or (
                any(zeb[name] != base[name] for name in compared_fields) and _timestamp(item["lastModifiedAt"])
                > _timestamp(first["history_date"]) - timedelta(hours=24)
            )
            if all(cur[name] == base[name] for name in compared_fields):
                kind = "will update" if source_changed else "format difference"
            else:
                kind = "conflict" if source_changed else "edited in Kiwi"
            if overwrite and kind in {"conflict", "edited in Kiwi"}:
                problem = "Kiwi edits will be overwritten"
                kind = "will update"
            if kind == "will update":
                updates.update((name, values[name]) for name in fields)
        if category_differs:
            category_kind = "edited in Kiwi"
            if (category_is_base and not move_kept) or overwrite:
                category_kind = "will update"
                updates["category"] = values["category"]
            if kind == "unchanged":
                kind = category_kind
    else:
        old_plan = None
    if restore_status is not None:
        updates["case_status"] = restore_status
        if kind == "unchanged":
            kind = "restored"
    return CaseChange(
        key, kind, case_id, sid, tuple(_LABELS.get(name, name) for name in fields),
        updates, moved=old_plan is not None, from_plan=old_plan, category_kind=category_kind,
        tags=wanted_tags, files=files, plan_id=match.plan_id, problem=problem, pending=pending,
        rewrite_links=rewrite_links and "text" not in fields, move_intent=move_intent, move_kept=move_kept,
        restored=restore_status is not None, attachments=attached,
    )
