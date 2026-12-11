"""Apply a case sync comparison using Kiwi's RPCs and backup write locks."""
import asyncio
from contextlib import ExitStack

from ...core.zebrunner import read_with_retry
from ...test_run.backup.importer import FALLBACK_PLAN
from ..backup import zebrunner
from ..backup.completeness import Backup, _parameters
from ..backup.files import attachment_paths
from ..common.importer import (
    PLAN_TYPE, category_id, create_case, ensure_product, pending_sync_case, plan_text_with_marker, product_version,
)
from . import journal
from .changes import TextComparison, _history, fingerprint
from .suites import clean, markers


class SkipWrite(RuntimeError):
    pass


def case_work(change):
    return (change.kind == "new" or change.values or change.moved or change.tags or change.files
            or change.pending or change.rewrite_links)


def suite_work(change):
    return (change.kind == "new" or change.rename_from is not None or change.moved or change.add_marker
            or change.fill_description or change.deactivate)


def _plan_fields(row):
    return {key: value for key, value in row.items() if key != "children__count"}


class Writer:
    def __init__(self, kiwi, url, tree, inventory, matches, report, connect, base, download, redact):
        self.kiwi, self.url, self.report = kiwi, url, report
        self.connect, self.redact = connect, redact
        self.tree = {suite["id"]: suite for suite in tree}
        self.inventory = inventory
        self.product = inventory.product_id
        self.plans = {pid: row.copy() for pid, row in inventory.plans.items()}
        self.suite_plans = {sid: match.plan_id for sid, match in matches.items()}
        self.blocked = {sid for sid, match in matches.items() if match.problem}
        self.failed_plans = set()
        self.backup = Backup({}, {"dry_run": False}, base, download, redact)
        self.defaults = {}

    def event(self, kind, label, detail):
        self.report[kind].append(f"{label}: {detail}")

    def written(self, label, detail):
        self.event("written", label, detail)

    def lock(self, kind, identifier):
        return self.backup.write_lock(self.product, kind, identifier)

    def lookup(self, method, query):
        row = self.kiwi.first(method, query)
        if row is None:
            raise ValueError(f"{method} found no match for {query}")
        return row["id"]

    def category(self, name):
        with self.lock("category", name):
            return category_id(self.kiwi, self.product, name)

    def plan(self, pid):
        current = self.kiwi.first("TestPlan.filter", {"id": pid})
        if not current or _plan_fields(current) != _plan_fields(self.plans[pid]):
            raise SkipWrite(f"Kiwi plan {pid} changed after comparison")
        return current

    def plan_defaults(self):
        if not self.defaults:
            plan_type = self.lookup("PlanType.filter", {"name": PLAN_TYPE})
            name = self.url.project.strip()
            with self.backup.write_lock(None, "product", name):
                if self.product is None:
                    if self.kiwi.first("Product.filter", {"name": name}):
                        raise SkipWrite("Kiwi product appeared after comparison")
                    self.product = ensure_product(self.kiwi, name)["id"]
                    self.written(f"product {name}", "created")
                version = product_version(self.kiwi, self.product)
            self.defaults = {"product": self.product, "product_version": version["id"], "type": plan_type}
        return self.defaults

    def suite_locked(self, change, label):
        sid, pid, parent = change.suite_id, change.plan_id, change.parent_suite
        if change.kind != "gone" and parent in self.blocked:
            raise SkipWrite(f"parent suite {parent} was skipped or failed")
        parent_id = self.suite_plans[parent] if parent is not None else None
        if parent_id is not None:
            self.plan(parent_id)
        if change.kind == "new":
            same_name = self.kiwi.call("TestPlan.filter", {
                "product": self.product, "parent": parent_id, "name": change.title,
            })
            marked = self.kiwi.call("TestPlan.filter", {
                "product": self.product, "text__contains": plan_text_with_marker(sid, ""),
            })
            if same_name or any(sid in markers(plan) for plan in marked):
                raise SkipWrite("a matching Kiwi plan appeared after comparison")
            row = self.kiwi.call("TestPlan.create", {
                **self.defaults, "name": change.title, "parent": parent_id,
                "text": plan_text_with_marker(sid, change.fill_description),
            })
            pid = row["id"]
            self.plans[pid] = self.kiwi.first("TestPlan.filter", {"id": pid})
            self.suite_plans[sid] = pid
            self.written(label, f"created Kiwi plan {pid}")
            return

        current = self.plan(pid)
        values, actions = {}, []
        if change.deactivate:
            if current["children__count"] or self.kiwi.call("TestPlan.filter", {"id": pid, "cases__isnull": False}):
                raise SkipWrite("Kiwi plan gained cases or child plans after comparison")
            values["is_active"] = False
            actions.append("deactivated")
        if change.moved:
            ancestor = parent_id
            seen = {pid}
            while ancestor is not None:
                if ancestor in seen:
                    raise SkipWrite("plan move would make a parent cycle")
                seen.add(ancestor)
                ancestor = self.plan(ancestor)["parent"]
            values["parent"] = parent_id
            actions.append(f"moved to plan {parent_id}" if parent_id is not None else "moved to project root")
        if change.rename_from is not None:
            tag = journal.rename_tag(clean(change.rename_from), change.title)
            # A case may still need its old category after a suite rename
            # succeeds. Keep that name's digest on the plan across retries.
            if not self.kiwi.call("Tag.filter", {"plan": pid, "name": tag}):
                self.plan(pid)
                self.kiwi.call("TestPlan.add_tag", pid, tag)
            values["name"] = change.title
            actions.append(f"renamed to {change.title!r}")
        if change.fill_description or change.add_marker:
            description = change.fill_description or current["text"]
            values["text"] = plan_text_with_marker(sid, description).strip()
            if change.add_marker:
                actions.append("added marker")
            if change.fill_description:
                actions.append("filled description")
        self.plan(pid)
        self.kiwi.call("TestPlan.update", pid, values)
        self.plans[pid].update(values)
        self.written(label, ", ".join(actions))

    def suite(self, change):
        label = f"suite {change.suite_id} {change.title!r}"
        if change.description_differs:
            self.event("skipped", label, "Kiwi description kept")
        if not suite_work(change):
            if change.kind in {"ambiguous", "shared", "gone"}:
                self.event("skipped", label, change.problem or "report only")
            return
        try:
            if change.kind == "new":
                self.plan_defaults()
            with self.lock("plan", change.suite_id):
                self.suite_locked(change, label)
        except SkipWrite as exc:
            self.blocked.add(change.suite_id)
            self.failed_plans.add(change.plan_id)
            self.event("skipped", label, str(exc))
        except Exception as exc:
            self.blocked.add(change.suite_id)
            self.failed_plans.add(change.plan_id)
            self.event("write_failures", label, str(exc) or type(exc).__name__)

    def _key_rows(self, key, *, pending=False):
        product = {"category__product": self.product}
        rows = self.kiwi.call("TestCase.filter", {**product, "tag__name": key})
        result = {row["id"]: row for row in rows}
        if pending:
            rows = self.kiwi.call("TestCase.filter", {**product, "extra_link": pending_sync_case(key)})
            result.update((row["id"], row) for row in rows)
        return result

    def _members(self, cid):
        return {plan["id"] for plan in self.kiwi.call(
            "TestPlan.filter", {"cases": cid, "product": self.product}
        ) if plan["name"] != FALLBACK_PLAN}

    def _tags(self, cid):
        return {row["name"] for row in self.kiwi.call("Tag.filter", {"case": cid}) if row["case"] == cid}

    def _case(self, cid, expected):
        row = self.kiwi.first("TestCase.filter", {"id": cid})
        if row != expected:
            raise SkipWrite("Kiwi case changed after comparison")
        return row

    def _copy_files(self, change, cid, check):
        if not change.files:
            return set(), False
        refs = {file.uuid: file.references for file in change.files}
        try:
            self.backup.metadata = asyncio.run(read_with_retry(self.connect, zebrunner.file_metadata_for, list(refs)))
        except Exception as exc:
            self.backup.metadata = dict.fromkeys(refs, {"error": str(exc)})
        # Backups confirm each upload by listing attachments. Check the case
        # again after downloading so a slow fetch cannot hide a Kiwi edit.
        download = self.backup.download

        def guarded_download(uuid):
            data = download(uuid)
            check()
            return data

        failures = len(self.backup.failures)
        self.backup.unsupported.clear()
        self.backup.download = guarded_download
        try:
            paths, _ = self.backup._files(self.kiwi, change.key, cid, refs)
        finally:
            self.backup.download = download
        for uuid in refs.keys() & paths.keys():
            self.written(change.key, f"copied file {uuid}")
        unsupported = set()
        for uuid, reason in self.backup.unsupported:
            unsupported.add(uuid)
            self.event("skipped", change.key, f"file {uuid} ({reason})")
        for failure in self.backup.failures[failures:]:
            self.report["write_failures"].append(failure)
        return refs.keys() - paths.keys() - unsupported, len(self.backup.failures) > failures

    def _values(self, change):
        values = change.values.copy() if change.kind != "new" else {}
        if "category" in values:
            values["category"] = self.category(values["category"])
        if "priority" in values:
            values["priority"] = self.lookup("Priority.filter", {"value": values["priority"]})
        if isinstance(values.get("case_status"), str):
            values["case_status"] = self.lookup("TestCaseStatus.filter", {"name": values["case_status"]})
        return values

    def _start_move(self, change, destination, revisions, memberships, comment):
        if change.move_intent:
            return change.move_intent["comment"]
        result = comment({
            "after": revisions[-1]["history_id"],
            "move": {
                "from": change.from_plan, "to": destination, "suite": change.suite_id,
                "members": sorted(memberships),
            },
        })
        return result["id"]

    def _update(self, change, item, cid, row, values, text, check, comment):
        latest = _history(self.kiwi, cid)[-1]
        fields = {name: fingerprint(values, name, text) for name in values.keys() & journal.FIELDS}
        if fields:
            entry = {"after": latest["history_id"], "fields": fields, "source": item.get("lastModifiedAt", "")}
            if "category" in fields:
                entry["category_name"] = journal.digest(change.values["category"])
            if change.moved or change.plan_id in self.inventory.memberships[cid]:
                entry["suite"] = change.suite_id
            if change.restored or change.kind == "trashed":
                entry["status_action"] = "restored" if change.restored else "trashed"
            if change.kind == "trashed":
                entry["disabled_from"] = row["case_status"]
            comment(entry)
        check()
        self.kiwi.call("TestCase.update", cid, values)
        detail = "set " + ", ".join(values)
        if change.kind == "trashed":
            detail += " (DISABLED)"
        elif change.restored:
            detail += " (restored previous Kiwi status)"
        self.written(change.key, detail)

    def _confirmed_update(self, cid, row, values):
        latest = self.kiwi.first("TestCase.filter", {"id": cid})
        expected = {**row, **values}
        relations = {"priority": "value", "case_status": "name", "category": "name"}
        ignored = {"history_date", *(f"{name}__{attr}" for name, attr in relations.items() if name in values)}
        text_fields = {"text", "summary", "requirement", "notes"} & values.keys()

        def comparable(snapshot):
            return {name: clean(value) if name in text_fields else value
                    for name, value in snapshot.items() if name not in ignored}

        if latest is None or comparable(latest) != comparable(expected):
            raise SkipWrite("Kiwi case changed while applying the update")
        return latest

    def case_locked(self, change, item, destination):
        key, cid = change.key, change.case_id
        row = self.inventory.cases.get(cid)
        pending_row = row is not None and row.get("extra_link") == pending_sync_case(key)
        rows = self._key_rows(key, pending=cid is None or pending_row)
        members, tags = self.inventory.memberships[cid].copy(), self.inventory.names[cid].copy()
        if cid is None:
            if rows:
                raise SkipWrite("a matching Kiwi case appeared after comparison")
            case = zebrunner.to_pivot_case(item)
            category = self.category(change.values["category"])
            priority = self.lookup("Priority.filter", {"value": change.values["priority"]})
            status = self.lookup("TestCaseStatus.filter", {"name": change.values["case_status"]})
            self.plan(destination)
            if self._key_rows(key, pending=True):
                raise SkipWrite("a matching Kiwi case appeared after comparison")
            created = create_case(
                self.kiwi, case, self.product, category, priority, status, _parameters(case),
                extra_link=pending_sync_case(key),
                requirement=change.values["requirement"], notes=change.values["notes"],
            )
            cid = created["id"]
            row = self.kiwi.first("TestCase.filter", {"id": cid})
            self.written(key, f"created Kiwi case {cid}")
        elif rows != {cid: row} or self._members(cid) != members or self._tags(cid) != tags:
            raise SkipWrite("Kiwi case, tags or plan links changed after comparison")
        elif change.attachments is not None and attachment_paths(self.kiwi, cid) != change.attachments:
            raise SkipWrite("Kiwi case attachments changed after comparison")

        def check():
            self._case(cid, row)
            if self._members(cid) != members or self._tags(cid) != tags:
                raise SkipWrite("Kiwi case tags or plan links changed after comparison")

        def comment(entry):
            nonlocal row
            check()
            result = self.kiwi.call("TestCase.add_comment", cid, journal.record(entry))
            latest = self.kiwi.first("TestCase.filter", {"id": cid})
            if latest is None or {**latest, "history_date": row["history_date"]} != row:
                raise SkipWrite("Kiwi case changed while recording sync state")
            row = latest
            return result

        pending = change.pending or change.kind == "new"
        if pending and key not in tags:
            check()
            self.kiwi.call("TestCase.add_tag", cid, key)
            tags.add(key)
            self.written(key, "added case key tag")
        for tag in change.tags:
            check()
            self.kiwi.call("TestCase.add_tag", cid, tag)
            tags.add(tag)
            self.written(key, f"added tag {tag!r}")
        missing, file_failed = self._copy_files(change, cid, check)
        if "category" in change.values and change.kind != "new":
            check()
        values = self._values(change)
        refs = self.backup.refs
        text = TextComparison(refs, {})
        if "text" in values or change.rewrite_links or change.kind == "new":
            paths = attachment_paths(self.kiwi, cid)
            text = TextComparison(refs, paths)
            original = values.get("text", row["text"])
            if missing and any(link["uuid"].lower() in missing for link in text.source_links(clean(original))):
                values.pop("text", None)
                self.event("skipped", key, "case text needs a file that was not copied")
            else:
                rendered = text.render(original, paths)
                if "text" in values or rendered != original:
                    values["text"] = rendered
        move = None
        if change.moved:
            move = self._start_move(change, destination, _history(self.kiwi, cid), members, comment)
        if values:
            self._update(change, item, cid, row, values, text, check, comment)
            if pending or change.moved:
                row = self._confirmed_update(cid, row, values)
        if change.moved and file_failed:
            raise SkipWrite("plan move deferred until files can be copied")
        if (pending or change.moved) and destination not in members:
            self.plan(destination)
            check()
            self.kiwi.call("TestPlan.add_case", destination, cid)
            members.add(destination)
            self.written(key, f"linked to plan {destination}")
        if change.moved:
            self.plan(change.from_plan)
            check()
            self.kiwi.call("TestPlan.remove_case", change.from_plan, cid)
            members.remove(change.from_plan)
            self.written(key, f"unlinked from plan {change.from_plan}")
            comment({"finished_move": move})
        if pending:
            check()
            self.kiwi.call("TestCase.update", cid, {"extra_link": ""})
            self.written(key, "completed case creation")

    def case(self, change, rows):
        key, sid = change.key, change.suite_id
        if (change.kind in {"conflict", "edited in Kiwi", "format difference", "disabled", "ambiguous", "gone", "failure"}
                or change.category_kind == "edited in Kiwi" or change.move_kept):
            parts = [change.kind] if change.kind != "unchanged" else []
            if change.category_kind == "edited in Kiwi" and change.kind != "edited in Kiwi":
                parts.append("Kiwi category kept")
            if change.move_kept:
                parts.append("Kiwi suite move kept")
            if change.problem:
                parts.append(change.problem)
            self.event("skipped", key, ", ".join(parts))
        if not case_work(change):
            return
        try:
            current = sid
            while current is not None and current in self.tree:
                if current in self.blocked:
                    raise SkipWrite(f"suite {current} was skipped or failed")
                current = self.tree[current]["parent"]
            destination = self.suite_plans.get(sid)
            if self.product is None or ((change.kind == "new" or change.pending or change.moved) and destination is None):
                raise SkipWrite("no matched destination plan in Kiwi")
            if change.moved and change.from_plan in self.failed_plans:
                raise SkipWrite(f"old suite plan {change.from_plan} was skipped or failed")
            # Keep importer/backfill out of both suite plans for the duration of
            # link changes, then take the same key lock they use for case writes.
            plan_ids = {pid for pid in (destination, change.from_plan) if pid is not None}
            suite_ids = {sid for sid, pid in self.suite_plans.items() if pid in plan_ids}
            suite_ids.update(sid for pid in plan_ids for sid in markers(self.plans[pid]))
            with ExitStack() as stack:
                for suite in sorted(suite_ids):
                    stack.enter_context(self.lock("plan", suite))
                stack.enter_context(self.lock("case", key))
                for pid in plan_ids:
                    self.plan(pid)
                self.case_locked(change, rows[0], destination)
        except SkipWrite as exc:
            self.event("skipped", key, str(exc))
        except Exception as exc:
            self.event("write_failures", key, str(exc) or type(exc).__name__)

    def apply(self, items):
        name = self.url.project.strip()
        with self.backup.write_lock(None, "sync", name):
            self.report["phase"] = "Writing suites"
            for change in self.report["suites"]:
                self.suite(change)
            self.report["phase"] = "Writing cases"
            for change in self.report["cases"]:
                self.case(change, items.get(change.key, ()))
            self.report["phase"] = "Complete"
