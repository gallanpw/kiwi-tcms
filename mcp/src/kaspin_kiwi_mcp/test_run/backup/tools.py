"""MCP entry point for a single-run backup."""
import asyncio
import os
from threading import Lock

from mcp.server.fastmcp import Context

from ...core import config, jobs
from ...core.kiwi import KiwiError
from ...core.runtime import _login, _redact_secrets, _thread
from ...core.zebrunner import ZebrunnerError
from ...test_case.backup.zebrunner import fetch_image
from ...test_case.backup.tools import BACKGROUND_FROM, MAX_CASES
from . import zebrunner
from .files import RunFiles
from .importer import RunImportError, format_report, import_run, new_report

_writing = set()
_lock = Lock()


async def import_test_run_from_zebrunner(ctx: Context, url: str, dry_run: bool = True) -> str:
    """Copy (back up) a Zebrunner test run and its results INTO Kiwi TCMS.

    This tool never runs tests and never writes to Zebrunner.
    Provide a run URL like https://<workspace>/projects/KEY/test-runs/395.
    Copies inline screenshots and image attachments to the corresponding execution.
    Repeat the same URL to resume an incomplete import or repair a completed one.
    Repair adds a corrected import comment, confirms it is stored, then deletes the old
    comment. The repairing account becomes the author and gets a new date unless it is
    a superuser, in which case Kiwi preserves the original author and date.
    Copying images requires attachments.add_attachment and attachments.view_attachment.
    Replacing comments requires django_comments.add_comment, django_comments.view_comment
    and django_comments.delete_comment.
    dry_run=true (default) is a metadata-only preview where nothing is written.
    Use dry_run=false only after the user agrees.
    """
    parsed = zebrunner.parse_url(url)
    base = config.check_zebrunner_host(parsed.base)
    creds = config.creds_from_context(ctx)
    key = (parsed.project, parsed.id)

    if not dry_run:
        with _lock:
            if key in _writing:
                return "An import of this Zebrunner run is already in progress. Try again after it finishes."
            _writing.add(key)

    background = started = abandoned = False
    try:
        username, token = creds.zebrunner
        owner, password = creds.kiwi

        def redact(text):
            return _redact_secrets(text, password, token)

        def render(report):
            return redact(format_report(report))

        try:
            source, items = await zebrunner.fetch_run(base, username, token, parsed)
        except ZebrunnerError as exc:
            raise ZebrunnerError(redact(str(exc))) from None
        count = len(items)
        if count > MAX_CASES:
            raise ValueError(f"This Zebrunner run has {count} cases. The backup limit is {MAX_CASES} cases.")
        try:
            kiwi = await _login(creds)
        except config.ConfigError:
            raise
        except KiwiError as exc:
            raise KiwiError(redact(str(exc))) from None
        except Exception as exc:
            raise KiwiError(redact(f"Kiwi login failed ({type(exc).__name__}): {exc}")) from None

        executor = os.environ.get("KIWI_TEST_RUN_USER", "admin").strip()
        try:
            report = new_report(parsed, source, items, dry_run, executor)
            files = RunFiles(parsed.base, items)
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"Zebrunner returned invalid test run data ({type(exc).__name__}).") from None

        def work():
            nonlocal started
            if not dry_run:
                with _lock:
                    if abandoned:
                        return  # Cancelled before this worker could take ownership.
                    started = True
            try:
                if files.count and not dry_run:
                    files.download = download
                import_run(kiwi, parsed, source, items, dry_run, report, files, load_metadata)
            except RunImportError as exc:
                report.update(mode="interrupted", next="Run the same import again to finish it.")
                raise RunImportError(redact(str(exc))) from None
            except KiwiError as exc:
                report.update(mode="failed", next="Preview the run again.")
                raise KiwiError(redact(str(exc))) from None
            except Exception as exc:
                report.update(mode="failed", next="Preview the run again.")
                raise KiwiError(redact(f"Could not prepare the Kiwi test run backup ({type(exc).__name__}): {exc}")) from None
            finally:
                if not dry_run:
                    with _lock:
                        _writing.discard(key)

        def load_metadata():
            uuids = [uuid for result in files.executions for uuid in result.refs]
            return asyncio.run(zebrunner.fetch_file_metadata(base, username, token, uuids))

        def download(uuid):
            return asyncio.run(fetch_image(base, username, token, uuid))

        try:
            if count + files.count <= BACKGROUND_FROM:
                await _thread(work)
            else:
                job_id = jobs.start(owner, report, work, formatter=render)
                background = True
        except KiwiError:
            raise
        except Exception as exc:
            raise KiwiError(redact(f"Could not start Kiwi backup worker ({type(exc).__name__}): {exc}")) from None
        if not background:
            return render(report)

        workload = f"{count} executions and {files.count} files" if files.count else f"{count} cases"
        return (
            f"{workload}: running in the background as job {job_id} "
            f"({'dry run' if dry_run else 'writing to Kiwi'}). "
            f"Call get_import_status('{job_id}') about every 15 seconds until it reports done."
        )
    finally:
        if not dry_run and not background:
            with _lock:
                if not started:
                    abandoned = True
                    _writing.discard(key)


def register(mcp):
    mcp.tool()(import_test_run_from_zebrunner)
