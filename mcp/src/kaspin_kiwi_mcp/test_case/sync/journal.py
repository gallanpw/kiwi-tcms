"""Recover sync work from Kiwi without changing its schema or run properties."""
import hashlib
import json
from dataclasses import dataclass, field

PREFIX = "Zebrunner sync v1 "
PLAN_RENAME = "zebrunner-sync:rename:v1:"
RELATIONS = {"category", "priority", "case_status"}
FIELDS = RELATIONS | {"text", "summary", "requirement", "notes"}


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()[:32]


def rename_tag(before, after):
    return f"{PLAN_RENAME}{digest(before)}:{digest(after)}"


def renamed_from(kiwi, plan_id, before, after):
    links = {}
    for tag in kiwi.call("Tag.filter", {"plan": plan_id, "name__startswith": PLAN_RENAME}):
        if tag.get("plan") == plan_id and tag["name"].startswith(PLAN_RENAME):
            old, _, new = tag["name"][len(PLAN_RENAME):].partition(":")
            links.setdefault(new, set()).add(old)
    wanted = digest(before)
    seen = set()
    remaining = [digest(after)]
    while remaining:
        name = remaining.pop()
        if name == wanted:
            return True
        if name not in seen:
            seen.add(name)
            remaining.extend(links.get(name, ()))
    return False


def record(comment):
    return PREFIX + json.dumps(comment, separators=(",", ":"), sort_keys=True)


def revision_values(row):
    return {name: value for name, value in row.items() if not name.startswith("history_")}


@dataclass
class Journal:
    revisions: dict = field(default_factory=dict)
    applied: set = field(default_factory=set)
    source_suite: int | None = None
    category_name: str | None = None
    disabled_from: int | None = None
    move: dict | None = None


def read(kiwi, case_id, history, fingerprint):
    """Accept field intents only when the immediate successor matches the RPC.

    A failed RPC leaves an inert comment. If Kiwi committed and the response
    was lost, the matching history revision already advances the base.
    """
    result = Journal()
    disabled_at = None
    successors = {}
    for old, new in reversed(list(zip(history, history[1:]))):
        if revision_values(old) == revision_values(new):
            # Kiwi emits a redundant history row when it saves a comment.
            result.applied.add(new["history_id"])
            successors[old["history_id"]] = successors.get(new["history_id"])
        else:
            successors[old["history_id"]] = new
    for row in kiwi.call("TestCase.comments", case_id):
        if not row["comment"].startswith(PREFIX):
            continue
        try:
            data = json.loads(row["comment"][len(PREFIX):])
            if not isinstance(data, dict):
                continue
            fields = data.get("fields")
            move = data.get("move")
            if move:
                if (isinstance(move, dict) and all(type(move.get(k)) is int for k in ("from", "to", "suite"))
                        and isinstance(move.get("members"), list) and all(type(p) is int for p in move["members"])
                        and type(data.get("after")) is int):
                    result.move = {**move, "after": data["after"], "comment": row["id"]}
                continue
            if result.move and data.get("finished_move") == result.move["comment"]:
                result.source_suite = result.move["suite"]
                result.move = None
            if not isinstance(fields, dict) or not fields or fields.keys() - FIELDS:
                continue
            revision = successors.get(data["after"])
            if (revision is None or revision["history_type"] != "~"
                    or revision.get("history_user_id") != row.get("user_id", row.get("user"))
                    or not all(fingerprint(revision, name) == expected for name, expected in fields.items())):
                continue
            result.applied.add(revision["history_id"])
            for name in fields:
                if name != "case_status" or "status_action" not in data:
                    result.revisions[name] = revision
            if "category" in fields:
                result.category_name = data.get("category_name")
            result.source_suite = data.get("suite", result.source_suite)
            if "case_status" in fields:
                result.disabled_from = data.get("disabled_from")
                disabled_at = revision
        except (KeyError, TypeError, ValueError):
            continue
    if result.disabled_from is not None:
        subsequent = (row for row in history if row["history_id"] > disabled_at["history_id"])
        if any(row["case_status_id"] != disabled_at["case_status_id"] for row in subsequent):
            result.disabled_from = None
    return result
