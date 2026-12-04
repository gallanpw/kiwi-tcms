"""MCP entry point for backup coverage."""
import asyncio
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from urllib.parse import parse_qs, urlsplit

from mcp.server.fastmcp import Context

from ..core import config, jobs, zebrunner
from ..core.runtime import _login, _redact_secrets, _thread
from . import report, source

WAIT_SECONDS = 20
SUITE_PATH = re.compile(r"/projects/([^/\s]+)/test-cases/?")


def _target(project, suite):
    if "://" in suite:
        try:
            url = urlsplit(suite)
            match = SUITE_PATH.fullmatch(url.path)
            valid = (
                url.scheme == "https" and url.hostname and url.port != 0 and
                url.username is None and url.password is None and not re.search(r"[\s\\]", url.netloc)
            )
        except ValueError:
            valid = False
        if not valid or not match:
            raise ValueError("Gunakan URL suite Zebrunner dengan HTTPS dan parameter suiteId.")
        query = parse_qs(url.query, keep_blank_values=True)
        if "caseId" in query:
            raise ValueError("URL caseId tidak didukung. Gunakan URL suite dengan suiteId.")
        ids = query.get("suiteId", [])
        if len(ids) != 1 or not re.fullmatch(r"[0-9]+", ids[0]):
            raise ValueError("URL suite Zebrunner harus berisi satu suiteId numerik.")
        if project and project.casefold() != match[1].casefold():
            raise ValueError(f"Project {project} berbeda dengan project {match[1]} pada URL suite.")
        return config.check_zebrunner_host(f"{url.scheme}://{url.netloc}"), match[1], ids[0]
    if suite and not project and not suite.isdecimal():
        raise ValueError("Isi project untuk mencari suite berdasarkan nama.")
    base = config.zebrunner_url()
    if not base:
        raise config.ConfigError("ZEBRUNNER_URL belum diatur. Tempel URL suite Zebrunner atau atur ZEBRUNNER_URL.")
    return config.check_zebrunner_host(base), project, suite


def _footer(fetched_at):
    hours, minutes = divmod(int((time.monotonic() - fetched_at) // 60), 60)
    parts = [f"{hours} jam"] if hours else []
    if minutes:
        parts.append(f"{minutes} menit")
    age = " ".join(parts) + " lalu" if parts else "baru saja"
    return f"Data Zebrunner: diambil {age}. refresh=true untuk ambil ulang. Data Kiwi dibaca langsung."


def _find_project(base, username, token, projects, suite, refresh, progress, redact):
    matches, failures = [], []
    suite_id = int(suite)
    for index, key in enumerate(projects, 1):
        progress["text"] = redact(f"mencari suite {suite} di {key} ({index}/{len(projects)})")
        try:
            snapshot = source.get_snapshot(base, username, token, key, include_runs=False,
                                           refresh=refresh, include_cases=False)
            if any(node.id == suite_id for node in snapshot.suites):
                matches.append(key)
        except Exception as exc:
            failures.append(f"{key}: {zebrunner._explain(exc, auth_hint=False)}")
    if len(matches) > 1:
        raise ValueError(f"Suite {suite} ada di beberapa project: {', '.join(matches)}. Isi project atau tempel URL suite.")
    if matches:
        return matches[0]
    if failures:
        raise ValueError(f"Pencarian suite {suite} gagal di {', '.join(failures)}. Isi project atau tempel URL suite.")
    raise ValueError(f"Suite {suite} tidak ditemukan di project Zebrunner.")


def _fetch_projects(base, username, token, projects, refresh, progress, redact):
    def fetch(key):
        try:
            return source.get_snapshot(base, username, token, key, include_runs=True, refresh=refresh)
        except Exception as exc:
            return exc

    results = {}
    progress["text"] = f"mengambil data Zebrunner (0/{len(projects)} project)"
    with ThreadPoolExecutor(max_workers=source.MAX_CRAWLS) as pool:
        pending = {pool.submit(fetch, key): key for key in projects}
        for future in as_completed(pending):
            results[pending[future]] = future.result()
            progress["text"] = f"mengambil data Zebrunner ({len(results)}/{len(projects)} project)"

    for key in projects:
        result = results[key]
        if isinstance(result, Exception) and source.is_transient(result):
            progress["text"] = redact(f"mengambil ulang data Zebrunner untuk {key}")
            results[key] = fetch(key)
    return results


def _report(kiwi, base, username, token, project, suite, show_all, refresh, progress, redact):
    projects = source.list_projects(base, username, token)
    catalog_time = time.monotonic()
    if project and project not in projects:
        folded = project.casefold()
        canonical_key = next((key for key in projects if key.casefold() == folded), None)
        if canonical_key is None:
            raise ValueError(f"Project {project} tidak ditemukan. Key yang valid: {', '.join(projects) or '(tidak ada)'}.")
        project = canonical_key
    if suite and not project:
        project = _find_project(base, username, token, projects, suite, refresh, progress, redact)
        refresh = False  # The search has already refreshed the selected project's suite tree.

    rows, timestamps = [], []
    selected = [project] if project else projects
    snapshots = {} if project else _fetch_projects(base, username, token, projects, refresh, progress, redact)
    for index, key in enumerate(selected, 1):
        progress["text"] = redact(f"memproses {key} ({index}/{len(selected)})")
        try:
            if project:
                snapshot = source.get_snapshot(base, username, token, key, include_runs=not suite, refresh=refresh)
            else:
                snapshot = snapshots.pop(key)
                if isinstance(snapshot, Exception):
                    raise snapshot
            target = report.select_suite(key, snapshot.suites, suite) if suite else None
            if isinstance(target, str):
                return target
            coverage = report.ProjectCoverage(kiwi, key, snapshot, include_runs=not suite)
            if project:
                return report.detail(coverage, target, show_all) + "\n" + _footer(snapshot.fetched_at)
            rows.append((key, coverage.summary()))
            timestamps.append(snapshot.fetched_at)
        except Exception as exc:
            if project:
                raise
            rows.append((key, " ".join(redact(zebrunner._explain(exc)).splitlines())))
    return report.all_projects(rows) + "\n" + _footer(min(timestamps, default=catalog_time))


async def backup_coverage(
    ctx: Context, project: str = "", suite: str = "", show_all: bool = False, refresh: bool = False
) -> str:
    """Read-only Zebrunner backup coverage in Kiwi TCMS. Use for "berapa persen sudah dibackup"
    or "backup progress". Omit arguments for all projects. Set project to a Zebrunner key
    for root suites and run totals. Set suite to an ID, a name with project, or a Zebrunner
    suite URL. show_all includes complete suites. refresh fetches fresh Zebrunner data.
    Zebrunner data may be up to 2 hours old unless refresh=true.
    If a job ID is returned, poll get_import_status. Show the report exactly as returned in
    a code block, without re-summarising or recomputing it.
    """
    creds = config.creds_from_context(ctx)
    deadline = time.monotonic() + WAIT_SECONDS

    def redact(text):
        return _redact_secrets(text, creds.values.get("kiwi_password"), creds.values.get("zebrunner_token"))

    try:
        base, project, suite = _target(project.strip(), suite.strip())
        owner, _ = creds.kiwi
        username, token = creds.zebrunner
        kiwi = await asyncio.wait_for(_login(creds), timeout=WAIT_SECONDS)
    except asyncio.TimeoutError:
        raise RuntimeError("Login Kiwi melewati batas waktu. Coba lagi.") from None
    except Exception as exc:
        raise RuntimeError(redact(str(exc))) from None

    progress = {"text": "Menyiapkan laporan coverage."}

    def work():
        try:
            with closing(kiwi.http):
                progress["text"] = redact(
                    _report(kiwi, base, username, token, project, suite, show_all, refresh, progress, redact)
                )
        except Exception as exc:
            raise RuntimeError(redact(zebrunner._explain(exc))) from None

    try:
        job_id = jobs.start(owner, progress, work, formatter=lambda r: r["text"], requires_login=True, waitable=True)
    except Exception:
        await _thread(kiwi.http.close)
        raise
    job = jobs.get(job_id, owner)
    await jobs.wait(job, deadline - time.monotonic())
    if job["finished"] is None:
        return redact(f"Laporan coverage sedang diproses sebagai job {job_id}. "
                      f"Panggil get_import_status('{job_id}').")
    if job["state"] == "failed":
        return f"FAILED: {job['error']}"
    return progress["text"]


def register(mcp):
    mcp.tool()(backup_coverage)
