"""MCP entry points for syncing completed run backups."""
import asyncio
import os

from mcp.server.fastmcp import Context

from ...core import config, jobs
from ...core.kiwi import KiwiError
from ...core.runtime import _login, _redact_secrets, _thread
from ...core.zebrunner import ZebrunnerError, _explain
from ...test_case.backup.tools import BACKGROUND_FROM, MAX_CASES
from ...test_case.backup.zebrunner import fetch_image
from ..backup import zebrunner
from ..backup.files import RunFiles
from ..operations import RunOperation
from . import project as project_report, syncer


def _executor():
    value = os.environ.get("KIWI_TEST_RUN_USER", "admin").strip()
    return int(value) if value.isdecimal() else value


async def sync_test_run_from_zebrunner(
    ctx: Context, url: str, dry_run: bool = True, remove_missing: bool = False,
) -> str:
    """Sync Zebrunner results into a completed Kiwi run backup.

    Use a URL like https://<workspace>/projects/KEY/test-runs/395. The default
    dry_run=true previews changes without writing to either system. Write only
    after the user agrees. Kiwi executions edited by hand are preserved.
    remove_missing=true permanently deletes eligible executions, their comments
    and their attachments when writing. Use it only if the user explicitly asks.
    For large runs, poll get_import_status with the returned job ID.
    """
    parsed = zebrunner.parse_url(url)
    base = config.check_zebrunner_host(parsed.base)
    creds = config.creds_from_context(ctx)
    owner, password = creds.kiwi
    username, token = creds.zebrunner
    operation = RunOperation(parsed, sync=True)
    if operation.reserve() is not None:
        return "An import or sync of this Zebrunner run is already in progress. Try again after it finishes."

    def redact(value):
        return _redact_secrets(value, password, token)

    background = False
    try:
        source, items = await zebrunner.fetch_run(base, username, token, parsed, require_complete=True)
        count = len(items)
        if count > MAX_CASES:
            raise ValueError(f"This Zebrunner run has {count} cases. The sync limit is {MAX_CASES} cases.")
        files = RunFiles(parsed.base, items)
        kiwi = await _login(creds)
        executor = _executor()
        report = {
            "mode": "in progress", "processed": 0, "total": count, "project": parsed.project,
            "title": source["title"], "run_id": None, "notes": [], "events": files.events,
            "remove_missing": remove_missing,
        }

        def render(state):
            return redact(syncer.format_report(state))

        def load_metadata():
            uuids = [uuid for result in files.executions for uuid in result.refs]
            return asyncio.run(zebrunner.fetch_file_metadata(base, username, token, uuids))

        def work():
            try:
                if files.count and not dry_run:
                    files.download = lambda uuid: asyncio.run(fetch_image(base, username, token, uuid))
                syncer.sync_run(kiwi, parsed, source, items, dry_run, remove_missing, executor,
                                report, files, load_metadata)
            except Exception as exc:
                report.update(mode="failed")
                report["notes"].append("Preview the run again before retrying.")
                raise KiwiError(redact(f"Could not sync the Kiwi test run ({type(exc).__name__}): {exc}")) from None

        def run_worker():
            operation.run(work)

        if count + files.count <= BACKGROUND_FROM:
            await _thread(run_worker)
            return render(report)
        job_id = jobs.start(owner, report, run_worker, formatter=render)
        background = True
        workload = f"{count} executions and {files.count} files" if files.count else f"{count} cases"
        return (
            f"{workload}: running in the background as job {job_id} "
            f"({'dry run' if dry_run else 'writing to Kiwi'}). "
            f"Call get_import_status('{job_id}') about every 15 seconds until it reports done."
        )
    except (ZebrunnerError, KiwiError, ValueError) as exc:
        raise type(exc)(redact(str(exc))) from None
    except config.ConfigError:
        raise
    except Exception as exc:
        raise KiwiError(redact(f"Could not prepare the Kiwi test run sync ({type(exc).__name__}): {exc}")) from None
    finally:
        if not background:
            operation.cancel_pending()


async def list_test_run_changes(ctx: Context, project: str) -> str:
    """Read-only comparison of Zebrunner run statuses and case membership with Kiwi.

    Give one Zebrunner project key. Poll get_import_status and show the report
    verbatim. Comment/screenshot-only changes are not detected.
    """
    project = project.strip().upper()
    if not project:
        raise ValueError("Enter a Zebrunner project key.")
    base = config.zebrunner_url()
    if not base:
        raise config.ConfigError("Server setting ZEBRUNNER_URL is not set.")
    base = config.check_zebrunner_host(base)
    creds = config.creds_from_context(ctx)
    owner, password = creds.kiwi
    username, token = creds.zebrunner
    executor = _executor()
    if executor == "":
        raise config.ConfigError("KIWI_TEST_RUN_USER is empty.")
    report = {"project": project, "runs": [], "processed": 0, "total": "?", "unchanged": 0}

    def redact(value):
        return _redact_secrets(value, password, token)

    def render(state):
        return redact(project_report.format_report(state))

    def work():
        try:
            kiwi = asyncio.run(_login(creds))
            try:
                asyncio.run(project_report.list_changes(kiwi, base, username, token, project, executor, report))
            finally:
                kiwi.http.close()
        except Exception as exc:
            raise KiwiError(redact(_explain(exc))) from None

    job_id = jobs.start(owner, report, work, formatter=render)
    return f"Checking {redact(project)} in the background as job {job_id}. Call get_import_status('{job_id}')."


def register(mcp):
    mcp.tool()(sync_test_run_from_zebrunner)
    mcp.tool()(list_test_run_changes)
