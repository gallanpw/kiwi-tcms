"""Plan and apply the Zebrunner-only additions to a case backup."""
import json
import re
from collections import defaultdict
from contextlib import nullcontext
from threading import Lock
from weakref import WeakValueDictionary

from ..common.importer import SUITE_MARKER, case_text, format_report, parameter_block
from .files import FileReferences, attachment_paths, file_size, upload_image

_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*-\d+")
_DEFAULTS = {"", "No", "Not set", "Other", "Normal", "Actual"}
_COPIED_FIELDS = {"qaseTags", "testCategory", "qaseParameters"}
_SEVERITY_FIELDS = ("severity", "qaseSeverity")
_REQUIREMENT_LIMIT = 255  # max_length of Kiwi's TestCase.requirement
_WRITE_LOCKS = WeakValueDictionary()
_WRITE_LOCKS_GUARD = Lock()


def _parameters(case):
    raw = (case.get("customField") or {}).get("qaseParameters")
    return raw if isinstance(raw, str) and raw.strip() else None


def _is_set(value):
    return value not in (None, [], {}) and str(value).strip() not in _DEFAULTS


def _shown(value):
    if isinstance(value, list):
        return ", ".join(_shown(item) for item in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value).strip()


def _tag_names(case):
    fields = case.get("customField") or {}
    tags = (fields.get("qaseTags") or "").splitlines()
    tags.append(fields.get("testCategory") or "")
    tags.extend(f"severity:{_shown(fields[name])}" for name in _SEVERITY_FIELDS if _is_set(fields.get(name)))
    if case.get("deprecated"):
        tags.append("deprecated")
    state = case.get("automationState")
    if isinstance(state, dict):
        state = state.get("name")
    if state and state not in ("Manual", "Not Automated"):
        tags.append(f"automation:{state}")
    return dict.fromkeys(name.strip() for name in tags if name.strip())


def tag_skip_reason(name):
    if len(name) > 255:
        return "over 255 characters"
    if _KEY.fullmatch(name):
        return "looks like a case key"
    return None


def _case_fields(case):
    """Values for Kiwi's requirement and notes fields; empty ones are left out."""
    requirements = []
    for item in case.get("requirements") or ():
        if isinstance(item, dict):
            parts = [str(item[name]) for name in ("source", "reference") if item.get(name)]
            requirements.append(" ".join(parts).strip() or _shown(item))
        else:
            requirements.append(str(item).strip())

    fitting = []
    for entry in requirements:
        if len(", ".join([*fitting, entry])) > _REQUIREMENT_LIMIT:
            break
        fitting.append(entry)

    # Sorted so that a repeated run renders the same text whatever order the source uses.
    notes = [
        f"{name}: {_shown(value)}" for name, value in sorted((case.get("customField") or {}).items())
        if name not in _COPIED_FIELDS and name not in _SEVERITY_FIELDS and _is_set(value)
    ]
    if len(fitting) < len(requirements):
        notes.append("requirements: " + ", ".join(requirements))
    values = {
        "requirement": ", ".join(fitting).strip(),
        # Kiwi shows notes as one paragraph, so the separator must survive without line breaks.
        "notes": ("[Zebrunner]\n" + ";\n".join(notes)).strip() if notes else "",
    }
    return {name: value for name, value in values.items() if value}


class CaseText:
    """Match exact importer output, allowing either URL at each original reference."""

    def __init__(self, case, refs, parameters):
        self.text = case_text(case, parameters=parameters).rstrip()
        start = end = 0
        if parameters:
            desc = case.get("desc")
            start = len("**Description**\n\n") + (len(desc) + 2 if desc else 0)
            end = start + len(parameter_block(parameters))
        self.links = [link for link in refs.links(self.text) if not start <= link.start() < end]

    def match(self, stored, paths):
        chunks = []
        offset = 0
        for link in self.links:
            chunks.append(re.escape(self.text[offset:link.start()]))
            alternatives = [link[0], *paths.get(link["uuid"].lower(), ())]
            chunks.append("(" + "|".join(map(re.escape, dict.fromkeys(alternatives))) + ")")
            offset = link.end()
        if not chunks:
            return () if self.text == stored else None
        chunks.append(re.escape(self.text[offset:]))
        match = re.fullmatch("".join(chunks), stored)
        return match.groups() if match else None

    def render(self, urls):
        chunks = []
        offset = 0
        for link, url in zip(self.links, urls):
            chunks.extend((self.text[offset:link.start()], url))
            offset = link.end()
        chunks.append(self.text[offset:])
        return "".join(chunks)


class Backup:
    def __init__(self, pivot, report, base, download=None, redact=str, *, backfill=False):
        self.dry_run = report["dry_run"]
        self.refs = FileReferences(base)
        self.metadata = pivot.get("file_metadata", {})
        self.download = download
        self.redact = redact
        self.planned = defaultdict(list)
        self.written = defaultdict(list)
        self.skipped = defaultdict(list)
        self.unsupported = defaultdict(list)
        self.files = []
        self.failures = []
        self.preview_changes = defaultdict(list)
        report["backup"] = {
            "backfill": backfill, "planned": self.planned, "written": self.written,
            "files": self.files, "failures": self.failures, "unsupported": self.unsupported,
            "skipped": self.skipped,
            "preview_changes": self.preview_changes,
        }

    def _failed(self, item, exc):
        self.failures.append(f"{item}: {self.redact(str(exc) or type(exc).__name__)}")

    def write_lock(self, product_id, kind, identifier):
        if self.dry_run:
            return nullcontext()
        # Only retain locks while a worker holds or waits for them.
        with _WRITE_LOCKS_GUARD:
            return _WRITE_LOCKS.setdefault((product_id, kind, identifier), Lock())

    def parameters(self, case):
        parameters = _parameters(case)
        if parameters:
            self.planned["parameters"].append(case["key"])
        return parameters

    def plan_description(self, suite):
        description = suite.get("description") or ""
        if description.strip():
            self.planned["suite descriptions"].append(suite["title"])
            return description
        return ""

    def _tags(self, kiwi, case, case_id, new):
        key = case["key"]
        tags = []
        for name in _tag_names(case):
            if reason := tag_skip_reason(name):
                self.skipped[f"tag {name!r} skipped ({reason})"].append(key)
            else:
                tags.append(name)
        if not tags:
            return
        existing = set()
        if case_id is not None and not new:
            try:
                existing = {row["name"] for row in kiwi.call("Tag.filter", {"case": case_id})}
            except Exception as exc:
                for name in tags:
                    self._failed(f"{key} tag {name!r} (checking existing tags)", exc)
                return
        for name in tags:
            if name in existing:
                continue
            self.planned["tags"].append(key)
            if self.dry_run:
                self.preview_changes[key].append(f"add tag {name!r}")
            else:
                try:
                    kiwi.call("TestCase.add_tag", case_id, name)
                    self.written["tags"].append(key)
                except Exception as exc:
                    self._failed(f"{key} tag {name!r}", exc)

    def _fields(self, kiwi, case, current):
        """Fill Kiwi's empty requirement and notes fields; never overwrite a filled one."""
        key = case["key"]
        values = {}
        for name, value in _case_fields(case).items():
            stored = ((current or {}).get(name) or "").strip()
            if not stored:
                values[name] = value
            elif stored != value:
                self.skipped[f"{name} left as is (already filled in Kiwi)"].append(key)
        if not values:
            return
        for name in values:
            self.planned[name].append(key)
        if self.dry_run:
            self.preview_changes[key].extend(f"set {name}" for name in values)
            return
        label = " and ".join(values)
        try:
            latest = kiwi.first("TestCase.filter", {"id": current["id"]})
            if (not latest or latest["case_status__name"] == "DISABLED"
                    or any((latest.get(name) or "").strip() for name in values)):
                self.skipped[f"{label} left as is (changed during backup)"].append(key)
                return
            kiwi.call("TestCase.update", current["id"], values)
            for name in values:
                self.written[name].append(key)
        except Exception as exc:
            self._failed(f"{key} {label}", exc)

    def _files(self, kiwi, key, case_id, refs):
        paths, planned, listing_error = {}, set(), None
        if refs and case_id is not None:
            try:
                paths = attachment_paths(kiwi, case_id)
            except Exception as exc:
                listing_error = exc
        for uuid, sources in refs.items():
            if paths.get(uuid):
                continue
            metadata = self.metadata.get(uuid)
            if metadata and metadata.get("error"):
                self._failed(f"{key} file {uuid} (metadata)", metadata["error"])
                continue
            try:
                size = file_size(uuid, metadata)
            except ValueError as exc:
                self.unsupported[(uuid, str(exc))].append(key)
                continue
            if listing_error is not None:
                self._failed(f"{key} file {uuid} (checking existing attachments)", listing_error)
                continue
            self.files.append((key, uuid, len(sources), size))
            planned.add(uuid)
            if self.dry_run:
                self.preview_changes[key].append(f"upload {uuid}")
                continue
            try:
                upload_image(kiwi, case_id, uuid, sources, size, self.download(uuid))
                confirmed = attachment_paths(kiwi, case_id).get(uuid)
                if not confirmed:
                    raise RuntimeError("upload could not be confirmed by Kiwi")
                paths[uuid] = confirmed
                self.written["files"].append(key)
            except Exception as exc:
                self._failed(f"{key} file {uuid}", exc)
        return paths, planned

    def _text(self, kiwi, case, current, paths, planned):
        key = case["key"]
        parameters = _parameters(case)
        target = CaseText(case, self.refs, parameters)
        if not parameters and not target.links:
            return
        match = target.match(current["text"].rstrip(), paths)
        append_parameters = False
        if match is None and parameters:
            old = CaseText(case, self.refs, None)
            match = old.match(current["text"].rstrip(), paths)
            append_parameters = match is not None
        if match is None:
            self.skipped["case text left as is (edited in Kiwi or source changed)"].append(key)
            return

        urls, eligible_links, rewritten = [], 0, 0
        for link, url in zip(target.links, match):
            uuid = link["uuid"].lower()
            if url == link[0]:
                if paths.get(uuid):
                    url = paths[uuid][0]
                    rewritten += 1
                if url != link[0] or uuid in planned:
                    eligible_links += 1
                    if self.dry_run:
                        self.preview_changes[key].append(f"rewrite inline link for {uuid}")
            urls.append(url)
        if append_parameters:
            self.planned["parameters"].append(key)
            if self.dry_run:
                self.preview_changes[key].append("append parameters")
        if eligible_links:
            self.planned["inline links"].extend([key] * eligible_links)
        if self.dry_run or not (append_parameters or rewritten):
            return
        case_id = current["id"]
        try:
            latest = kiwi.first("TestCase.filter", {"id": case_id})
            if (not latest or latest["text"].rstrip() != current["text"].rstrip()
                    or latest["case_status__name"] == "DISABLED"):
                self.skipped["case text left as is (changed during backup)"].append(key)
                return
            kiwi.call("TestCase.update", case_id, {"text": target.render(urls)})
            if append_parameters:
                self.written["parameters"].append(key)
            if rewritten:
                self.written["inline links"].extend([key] * rewritten)
        except Exception as exc:
            if append_parameters:
                self._failed(f"{key} parameters", exc)
            if rewritten:
                self._failed(f"{key} inline links ({rewritten})", exc)

    def complete_case(self, kiwi, case, current=None, *, new=False):
        case_id = current["id"] if current is not None else None
        self._tags(kiwi, case, case_id, new)
        self._fields(kiwi, case, current)
        paths, planned = self._files(kiwi, case["key"], case_id, self.refs.for_case(case))
        if current is None:
            current = {"text": case_text(case, parameters=_parameters(case))}
        self._text(kiwi, case, current, paths, planned)

    def backfill(self, kiwi, pivot, report):
        product = kiwi.first("Product.filter", {"name": pivot["product"].strip()})
        product_id = product["id"] if product else None
        for suite in pivot["suites"]:
            self._backfill_plan(kiwi, product_id, suite)
        for case in pivot["cases"]:
            key = case["key"]
            try:
                with self.write_lock(product_id, "case", key):
                    matches = kiwi.call("TestCase.filter", {
                        "tag__name": key, "category__product": product_id,
                    }) if product_id is not None else []
                    if not matches:
                        self.skipped["cases not in Kiwi"].append(key)
                    elif len(matches) > 1:
                        self.skipped["cases with more than one match"].append(key)
                    elif matches[0]["case_status__name"] == "DISABLED":
                        self.skipped["cases with status DISABLED"].append(key)
                    else:
                        self.complete_case(kiwi, case, matches[0])
            except Exception as exc:
                self._failed(f"{key} backfill", exc)
            finally:
                report["processed"] += 1

    def _backfill_plan(self, kiwi, product_id, suite):
        description = suite.get("description") or ""
        if not description.strip():
            return
        label = suite["title"]
        marker = f"{SUITE_MARKER}{suite['id']}"
        text = f"{description}\n\n{marker}".strip()
        try:
            with self.write_lock(product_id, "plan", suite["id"]):
                plans = kiwi.call("TestPlan.filter", {
                    "product": product_id, "text__in": [marker, text],
                }) if product_id is not None else []
                matches = [plan for plan in plans if plan["text"] in (marker, text)]
                if len(matches) != 1:
                    reason = "missing or edited" if not matches else "more than one match"
                    self.skipped[f"suite descriptions skipped (plan {reason})"].append(label)
                elif matches[0]["text"] == marker:
                    self.planned["suite descriptions"].append(label)
                    if not self.dry_run:
                        kiwi.call("TestPlan.update", matches[0]["id"], {"text": text})
                        self.written["suite descriptions"].append(label)
        except Exception as exc:
            self._failed(f"suite {label!r} description", exc)


def _labels(labels):
    unique = list(dict.fromkeys(labels))
    return ", ".join(unique[:15]) + (" ..." if len(unique) > 15 else "")


def format_backup_report(report):
    backup = report["backup"]
    if backup["backfill"]:
        mode = "DRY RUN (nothing written)" if report["dry_run"] else "BACKFILLED"
        if report["processed"] < report["total"]:
            mode += f" - in progress {report['processed']}/{report['total']}"
        lines = [f"{mode} - product {report['product']}"]
    else:
        lines = [format_report(report)]

    files = list(backup["files"])
    planned = backup["planned"].copy()
    if files:
        sizes = {uuid: size for _, uuid, _, size in files}
        lines.append(
            f"files to copy: {sum(refs for _, _, refs, _ in files)} references, "
            f"{len(sizes)} unique files, {sum(sizes.values())} total bytes, {len(files)} uploads "
            f"({_labels(key for key, _, _, _ in files)})"
        )
    for feature, label in (("tags", "tags to add"), ("parameters", "cases with parameters"),
                           ("requirement", "requirements to set"), ("notes", "notes to write"),
                           ("suite descriptions", "suite descriptions"), ("inline links", "inline links to rewrite")):
        if labels := planned.get(feature):
            lines.append(f"{label}: {len(labels)} ({_labels(labels)})")
    if backup["backfill"] and report["dry_run"]:
        changes = backup["preview_changes"].copy()
        for key, items in list(changes.items())[:15]:
            lines.append(f"  {key}: {', '.join(items)}")
    unsupported = backup["unsupported"].copy()
    if unsupported:
        lines.append(f"files that cannot be copied: {len(unsupported)}")
        for (uuid, reason), labels in unsupported.items():
            lines.append(f"  {uuid}: {reason} ({len(labels)} cases: {_labels(labels)})")
    for label, keys in backup["skipped"].copy().items():
        lines.append(f"{label}: {len(keys)} ({_labels(keys)})")
    if not report["dry_run"]:
        for feature, labels in backup["written"].copy().items():
            lines.append(f"{feature} written: {len(labels)} ({_labels(labels)})")
    failures = list(backup["failures"])
    if failures:
        lines.append(f"failures: {len(failures)}")
        lines.extend(f"  {item}" for item in failures)
    if backup["backfill"] and report["processed"] == report["total"]:
        if report["dry_run"] and (files or any(planned.values())):
            lines.append("Run again with dry_run=false to write these to Kiwi.")
        elif not files and not any(planned.values()) and not failures:
            lines.append("Nothing to do.")
    return "\n".join(lines)
