"""MCP server "kaspin kiwi".

Two ways to run (same tools, same code):
  kaspin-kiwi-mcp --http     hosted next to Kiwi, behind nginx; credentials come as request headers
  kaspin-kiwi-mcp            local stdio on a laptop; credentials come from environment variables
"""
import argparse
import json
import logging
import os
import sys

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

from .core import config
from .coverage import tools as coverage_tools
from .test_case.backup import tools
from .test_case.backup.tools import register_upload as _register_upload
from .test_case.search import tools as search_tools
from .test_case.create import tools as create_tools
from .test_case.update import tools as update_tools
from .test_case.delete import tools as delete_tools
from .test_case.sync import tools as case_sync_tools
from .test_run.backup import tools as run_backup_tools
from .test_run.sync import tools as run_sync_tools

logging.getLogger("httpx").setLevel(logging.WARNING)  # request URLs are noise in the client log

mcp = FastMCP(
    "kaspin-kiwi",
    instructions=(
        "Imports test cases INTO Kiwi TCMS: copy them from Zebrunner (suite URL or single case URL), or from "
        "CSV/XLSX/JSON data. This server never runs tests and never creates test runs in Zebrunner. "
        "'dry run' here means a preview of the import: nothing is written. "
        "Always preview first (dry_run=true), show the report, and write (dry_run=false) only after the user agrees. "
        "Zebrunner case backups copy supported case and step images, rewrite inline image links, add qaseTags "
        "and testCategory tags, preserve qaseParameters in the description, and copy suite descriptions to plans. "
        "Requirements fill the Kiwi requirement field; severity, deprecated and automation states other than Manual "
        "or Not Automated become tags; other non-default custom fields go to the case notes. "
        "Filled requirement and notes fields are never overwritten. Reports list unsupported or failed files. "
        "Use backfill_from_zebrunner with a suiteId or caseId URL to complete older backups in place. "
        "Backfill preserves edited text and skips missing, ambiguous, and DISABLED cases. "
        "The Kiwi account needs attachments.add_attachment, attachments.view_attachment, testcases.add_testcasetag, "
        "testcases.change_testcase, testplans.change_testplan, management.view_tag, and management.add_tag "
        "for new tag names. With current web server configuration, uploaded files are served from the media path "
        "without login. Anyone with a file URL can fetch it. "
        "Call get_file_format before building case data from a user's spreadsheet."
        " To check what already exists use search_test_case; to add brand-new cases use create_test_case (preview first, drafts by default, never creates products)."
        " For a table of NEW cases (CSV, Excel, Google Sheets) call get_create_format first (not get_file_format, which describes the backup/import format) and then create_test_case_csv; the server never receives files or opens links, you send the table as text."
        " To edit one existing case, call get_test_case first, then preview update_test_case in its owning product and write with dry_run=false only after the user agrees."
        " Use delete_test_case to remove one test case (reversible disabling by default, permanent removal only when "
        "the user explicitly asks), preview first, and write with dry_run=false only after the user agrees."
        " To back up a Zebrunner test run with screenshots or repair missing screenshots in a Kiwi backup, use import_test_run_from_zebrunner, preview first, and write only after the user agrees. Explain that repair deletes a stale import comment once its replacement is stored."
        " To copy later Zebrunner results into a completed Kiwi backup, use sync_test_run_from_zebrunner. Preview first and write only after the user agrees. Set remove_missing=true only when the user explicitly asks. Explain that removal permanently deletes the execution, its comments, and its attachments."
        " Use the read-only list_test_run_changes to find project runs that need syncing. Poll get_import_status and show the report verbatim in a code block."
        " Use sync_test_cases_from_zebrunner to preview test case and suite changes for a Zebrunner project, suite, or case URL."
        " Preview first and use dry_run=false to write to Kiwi only after the user agrees."
        " Use overwrite_conflicts=true only for a single-case URL and only when the user explicitly requests replacing Kiwi edits."
        " Poll get_import_status for background jobs and show the report verbatim in a code block."
        " For backup progress across projects or in one project or suite, use the read-only backup_coverage tool and show its report verbatim in a code block."
    ),
    stateless_http=True,  # credentials ride on every request; restarts do not break client sessions
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", *config._csv("MCP_ALLOWED_HOSTS")],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", *config._csv("MCP_ALLOWED_ORIGINS")],
    ),
)


tools.register(mcp)
search_tools.register(mcp)
create_tools.register(mcp)
update_tools.register(mcp)
delete_tools.register(mcp)
case_sync_tools.register(mcp)
run_backup_tools.register(mcp)
run_sync_tools.register(mcp)
coverage_tools.register(mcp)


@mcp.custom_route("/mcp/health", methods=["GET"])
async def health(_request):
    return JSONResponse({"status": "ok", "service": "kaspin-kiwi"})


if tools.UPLOAD_ENABLED:
    _register_upload(mcp)


def _register_local_tools():
    """File-path tools read/write the disk of the machine running the server, so they exist
    only in local stdio mode. A hosted server must never expose them."""
    tools.register_local(mcp)


def client_config():
    """Config snippet for a local stdio client (Claude Code / Desktop, Cursor, Codex...).

    Uses this exact Python (absolute path), so it works for a GUI app whose PATH is minimal.
    """
    placeholders = {
        "KIWI_URL": "https://<domain-kiwi>",
        "KIWI_USERNAME": "<username kiwi>",
        "KIWI_PASSWORD": "<password kiwi>",
        "ZEBRUNNER_URL": "https://<workspace>.zebrunner.com",
        "ZEBRUNNER_USERNAME": "<username login zebrunner>",
        "ZEBRUNNER_API_TOKEN": "<api key zebrunner kamu>",
    }
    server = {"command": sys.executable, "args": ["-m", "kaspin_kiwi_mcp"], "env": placeholders}
    return {"mcpServers": {"kaspin-kiwi": server}}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="kaspin-kiwi-mcp", description=__doc__.split("\n\n")[0])
    parser.add_argument("--http", action="store_true", help="serve Streamable HTTP (hosted mode)")
    parser.add_argument("--host", default=os.environ.get("MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MCP_PORT", "8765")))
    parser.add_argument("--print-config", action="store_true", help="print a local stdio client config and exit")
    args = parser.parse_args(argv)
    if args.print_config:
        print(json.dumps(client_config(), indent=2))
        return
    if args.http:
        config.kiwi_url()  # fail at start, not on the first request
        mcp.settings.host, mcp.settings.port = args.host, args.port
        mcp.run("streamable-http")
    else:
        _register_local_tools()
        mcp.run()


if __name__ == "__main__":
    main()
