"""Read one Zebrunner test run and its execution list."""
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from ...core import zebrunner
from ...core.runtime import _redact_secrets
from ...test_case.backup.files import UUID

RUN_PATH = re.compile(r"/projects/([^/\s]+)/test-runs/([0-9]+)/?")


def run_path(project, run_id):
    return f"/projects/{project}/test-runs/{run_id}"


@dataclass(frozen=True)
class RunUrl:
    base: str
    project: str
    id: int

    @property
    def path(self):
        return run_path(self.project, self.id)

    @property
    def canonical(self):
        return self.base + self.path


def parse_url(url):
    try:
        parsed = urlsplit(url.strip())
        match = RUN_PATH.fullmatch(parsed.path)
        if (
            parsed.scheme == "https"
            and parsed.hostname
            and parsed.port != 0
            and not re.search(r"[\s\\]", parsed.netloc)
            and parsed.username is None
            and parsed.password is None
            and match
        ):
            return RunUrl(f"{parsed.scheme}://{parsed.netloc}", match[1], int(match[2]))
    except ValueError:
        pass
    raise zebrunner.ZebrunnerError("Expected a Zebrunner test run URL: https://<workspace>/projects/{KEY}/test-runs/{id}")


async def fetch_items(session, url, *, require_complete=False):
    # list_test_run_test_cases takes no paging arguments and returns the full run.
    result = await session.call("list_test_run_test_cases", projectKey=url.project, testRunId=url.id)
    if require_complete and ((result.get("_meta") or {}).get("nextPageToken") or result.get("nextPageToken")):
        raise zebrunner.ZebrunnerError("Zebrunner returned a next-page token for the execution list; the run is incomplete.")
    items = result["items"]
    if not isinstance(items, list):
        raise TypeError("Zebrunner returned an invalid execution list.")
    return items


async def fetch_run(base, username, token, url, *, require_complete=False):
    try:
        async with zebrunner.open_session(base, username, token) as session:
            run = await session.call("get_test_run", projectKey=url.project, id=url.id)
            items = await fetch_items(session, url, require_complete=require_complete)
        source = run["data"]
        if not isinstance(source, dict):
            raise TypeError("Zebrunner returned an invalid run.")
        return source, items
    except Exception as exc:
        reason = zebrunner._explain(exc)
        if not isinstance(exc, zebrunner.ZebrunnerError):
            reason = f"{type(exc).__name__}: {reason}"
        raise zebrunner.ZebrunnerError(_redact_secrets(reason, token)) from None


async def fetch_file_metadata(base, username, token, uuids):
    uuids = list(dict.fromkeys(uuid for uuid in uuids if UUID.fullmatch(uuid)))
    metadata = {}
    if not uuids:
        return metadata
    try:
        async with zebrunner.open_session(base, username, token) as session:
            for start in range(0, len(uuids), zebrunner.PAGE_SIZE):
                batch = uuids[start:start + zebrunner.PAGE_SIZE]
                try:
                    data = await session.call("list_files_metadata", fileUuids=batch)
                    metadata.update((item["uuid"].lower(), item) for item in data.get("items", ()))
                except Exception as exc:
                    metadata.update((uuid, {"error": zebrunner._explain(exc)}) for uuid in batch)
    except Exception as exc:
        for uuid in uuids:
            metadata.setdefault(uuid, {"error": zebrunner._explain(exc)})
    return metadata
