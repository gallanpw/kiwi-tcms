"""Copy execution images and repair comments whose text matches the source result."""
import re
from collections import defaultdict

from ...test_case.backup.files import FileReferences, attachment_paths, file_size, upload_image

FILES_TO_UPLOAD = "Files to upload"
COMMENTS_TO_REPLACE = "Comments to replace (old comment deleted after the new one is stored and confirmed)"
STALE_COMMENTS_TO_DELETE = "Stale comments to delete (replacement already stored)"


class ExecutionFiles:
    def __init__(self, references, result):
        self.details = result.get("details") or ""
        self.links = tuple(references.links(self.details))
        self.refs = {link["uuid"].lower(): "img" for link in self.links}
        for attachment in result.get("attachments") or ():
            uuid = str(attachment.get("fileUuid") or "(missing UUID)").lower()
            self.refs.setdefault(uuid, "file")

    def rewrite(self, paths):
        parts, start = [], 0
        for link in self.links:
            parts.append(self.details[start:link.start()])
            urls = paths.get(link["uuid"].lower())
            parts.append(urls[0] if urls else link[0])
            start = link.end()
        return "".join(parts) + self.details[start:]

    def matching_comments(self, comments, paths):
        if not comments or not self.details.strip():
            return []
        if not self.links:
            return [(row, set()) for row in comments if row["comment"].strip() == self.details.strip()]

        parts, start = [], 0
        for link in self.links:
            text = self.details[start:link.start()]
            parts.append(re.escape(text if start else text.lstrip()))
            options = [link[0], *paths.get(link["uuid"].lower(), ())]
            parts.append("(" + "|".join(map(re.escape, options)) + ")")
            start = link.end()
        parts.append(re.escape(self.details[start:].rstrip()))
        pattern = re.compile("".join(parts))
        matches = []
        for row in comments:
            match = pattern.fullmatch(row["comment"].strip())
            if match:
                resolved = {i for i, (value, link) in enumerate(zip(match.groups(), self.links)) if value != link[0]}
                matches.append((row, resolved))
        return matches


def _comment_id(row):
    value = row.get("id")
    return value if type(value) is int and value > 0 else None


def _comment_label(key, row):
    comment_id = _comment_id(row)
    return f"{key} comment #{comment_id}" if comment_id else f"{key} comment (invalid ID)"


class RunFiles:
    def __init__(self, base, items):
        references = FileReferences(base)
        self.executions = [ExecutionFiles(references, item.get("result") or {}) for item in items]
        self.count = sum(len(source.refs) for source in self.executions)
        self.events = defaultdict(list)
        self.metadata = {}
        self.download = None
        self.delete_failed = False

    def paths(self, kiwi, execution_id, source, key):
        if execution_id is None or not source.refs:
            return {}
        try:
            return attachment_paths(kiwi, execution_id, object_type="TestExecution")
        except Exception as exc:
            for uuid in source.refs:
                self.events["File failures"].append(f"{key} file {uuid}: {exc}")
            return None

    def copy(self, kiwi, execution_id, source, key, paths, dry_run):
        if paths is None:
            return {}
        for uuid, prefix in source.refs.items():
            if paths.get(uuid):
                continue
            label = f"{key} file {uuid}"
            metadata = self.metadata.get(uuid)
            if metadata and metadata.get("error"):
                self.events["File failures"].append(f"{label}: {metadata['error']}")
                continue
            try:
                size = file_size(uuid, metadata)
            except ValueError as exc:
                self.events["Unsupported files"].append(f"{label}: {exc}")
                continue
            if dry_run:
                self.events[FILES_TO_UPLOAD].append(label)
                continue
            try:
                upload_image(kiwi, execution_id, uuid, (prefix,), size, self.download(uuid), object_type="TestExecution")
                paths = attachment_paths(kiwi, execution_id, object_type="TestExecution")
                if not paths.get(uuid):
                    raise ValueError("Upload was not confirmed by TestExecution.list_attachments")
            except Exception as exc:
                self.events["File failures"].append(f"{label}: {exc}")
            else:
                self.events["Files uploaded"].append(label)
        return paths

    def _remove_superseded(self, kiwi, execution_id, matches, key, dry_run):
        found_stale = False
        for old, resolved in matches:
            old_id = _comment_id(old)
            keeper_id = next((kept_id for kept, kept_links in matches if resolved < kept_links
                              and (kept_id := _comment_id(kept)) is not None and kept_id != old_id), None)
            if keeper_id is None:
                continue
            label = _comment_label(key, old)
            if old_id is None:
                self.events["Comments left as is"].append(label)
                continue
            found_stale = True
            if dry_run:
                self.events[STALE_COMMENTS_TO_DELETE].append(label)
            else:
                try:
                    # Kiwi deletes every comment when the ID is falsy. Both IDs above came from get_comments.
                    kiwi.call("TestExecution.remove_comment", execution_id, old_id)
                except Exception as exc:
                    self.delete_failed = True
                    self.events["Comment failures"].append(f"{label}: deletion failed ({exc}). Further replacements paused.")
                    break
                self.events["Stale comments deleted"].append(label)
        return found_stale

    def repair_comments(self, kiwi, execution_id, source, key, comments, paths, dry_run, *, report_unmatched=True):
        matches = source.matching_comments(comments, paths)
        if report_unmatched:
            for row in comments:
                if not any(row is matched for matched, _ in matches):
                    self.events["Comments left as is"].append(f"{_comment_label(key, row)}: text differs from the import")
        found_stale = self._remove_superseded(kiwi, execution_id, matches, key, dry_run)

        available = {i for i, link in enumerate(source.links) if paths.get(link["uuid"].lower())}
        if dry_run:
            for i, link in enumerate(source.links):
                uuid = link["uuid"].lower()
                try:
                    file_size(uuid, self.metadata.get(uuid))
                except ValueError:
                    continue
                available.add(i)
        if not available or any(available == resolved for _, resolved in matches):
            return
        if found_stale:
            self.events["Comments still to repair"].append(f"{key}: more links can be resolved on the next backup")
            return

        candidates = [(old, resolved) for old, resolved in matches if _comment_id(old) is not None]
        if not candidates:
            self.events["Comments left as is"].extend(_comment_label(key, old) for old, _ in matches)
            return
        old, _ = max(candidates, key=lambda pair: len(pair[1]))
        label = _comment_label(key, old)
        if dry_run:
            self.events[COMMENTS_TO_REPLACE].append(label)
            return
        if self.delete_failed:
            self.events["Comments left as is"].append(f"{label}: a previous deletion failed")
            return

        text = source.rewrite(paths)
        prior_ids = {_comment_id(row) for row in comments}
        try:
            added = kiwi.call("TestExecution.add_comment", execution_id, text, old.get("user_id"), old.get("submit_date"))
            refreshed = kiwi.call("TestExecution.get_comments", execution_id)
            new_id = _comment_id(added)
            if new_id is None or new_id in prior_ids or not any(
                _comment_id(row) == new_id and row["comment"] == text for row in refreshed
            ):
                raise ValueError("Replacement comment was not confirmed by TestExecution.get_comments")
        except Exception as exc:
            self.events["Comment failures"].append(f"{label}: {exc}")
            return
        self.events["Replacement comments stored"].append(label)
        self._remove_superseded(kiwi, execution_id, source.matching_comments(refreshed, paths), key, dry_run=False)
