"""Identify Zebrunner file references and validate images for Kiwi uploads."""
import base64
import re
from collections import defaultdict
from urllib.parse import unquote, urlsplit

from ..common.importer import case_text

MAX_FILE_SIZE = 5 * 1024 * 1024
_UUID_PATTERN = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
UUID = re.compile(_UUID_PATTERN, re.IGNORECASE | re.ASCII)
_FILE_URL = re.compile(
    r"""(?<![\w/.:?=&%+-])(?P<origin>https?://[^/\s<>()"']+)?/files/"""
    rf"(?P<uuid>{_UUID_PATTERN})(?![\w/%+.-])"
    r"""(?:[?#][^\s<>()"'\x60\[\]]*)?""",
    re.IGNORECASE | re.ASCII,
)


class FileReferences:
    def __init__(self, base):
        self.hostname = urlsplit(base).hostname

    def links(self, text):
        for match in _FILE_URL.finditer(text):
            origin = match["origin"]
            if origin:
                try:
                    if urlsplit(origin).hostname != self.hostname:
                        continue
                except ValueError:
                    continue
            yield match

    def for_case(self, case):
        refs = defaultdict(list)
        for attachment in case.get("file_references", ()):
            uuid = str(attachment.get("uuid") or "(missing UUID)")
            refs[uuid.lower()].append(attachment.get("step") or "file")
        for match in self.links(case_text(case)):
            refs[match["uuid"].lower()].append("img")
        return refs


def _extension(content_type):
    if not isinstance(content_type, str):
        raise ValueError("not an image")
    mime = content_type.split(";", 1)[0].strip().lower()
    match = re.fullmatch(r"image/([a-z0-9][a-z0-9.+-]*)", mime)
    if not match:
        raise ValueError("not an image")
    subtype = match[1]
    if "svg" in subtype:
        raise ValueError("SVG is unsupported")
    extension = {"jpeg": "jpg", "vnd.microsoft.icon": "ico", "x-icon": "ico"}.get(subtype, subtype)
    extension = re.sub(r"[.+]", "-", extension)[:12]
    return "x-exe" if extension == "exe" else extension


def file_size(uuid, metadata):
    if not UUID.fullmatch(uuid):
        raise ValueError("invalid file UUID")
    if metadata is None:
        raise ValueError("metadata missing")
    _extension(metadata.get("contentType") or "")
    size = metadata.get("sizeInBytes")
    if type(size) is not int or size < 0:
        raise ValueError("invalid size in metadata")
    if size > MAX_FILE_SIZE:
        raise ValueError("over 5 MB")
    return size


def upload_image(kiwi, object_id, uuid, refs, size, image, *, object_type="TestCase"):
    extension = _extension(image.mimeType)
    if len(image.data) > 4 * ((MAX_FILE_SIZE + 2) // 3):
        raise ValueError("download over 5 MB")
    try:
        length = len(base64.b64decode(image.data, validate=True))
    except ValueError as exc:
        raise ValueError("invalid base64 image") from exc
    if length != size:
        raise ValueError(f"size mismatch (expected {size} bytes, got {length})")
    step = next((ref for ref in refs if isinstance(ref, int)), None)
    prefix = f"step{step}" if step else "img" if "img" in refs else "file"
    kiwi.call(f"{object_type}.add_attachment", object_id, f"{prefix}-{uuid}.{extension}", image.data)


def attachment_paths(kiwi, object_id, *, object_type="TestCase"):
    paths = defaultdict(list)
    for attachment in kiwi.call(f"{object_type}.list_attachments", object_id):
        path = urlsplit(attachment["url"]).path
        if not path.startswith("/") or path.startswith("//"):
            continue
        for match in UUID.finditer(unquote(path.rsplit("/", 1)[-1])):
            paths[match[0].lower()].append(path)
    return paths
