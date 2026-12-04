"""Background import jobs, so a 500-case import never hits the MCP client's tool timeout.

In memory only: a service restart loses running jobs. Imports are idempotent, so re-running
the same import just skips what already exists.
"""
import asyncio
import secrets
import threading
import time
from concurrent.futures import Future

JOB_TTL = 3600
_jobs = {}
_lock = threading.Lock()


class JobError(RuntimeError):
    pass


def _purge():
    cutoff = time.time() - JOB_TTL
    for job_id in [j for j, v in _jobs.items() if v["finished"] and v["finished"] < cutoff]:
        del _jobs[job_id]


def start(owner, report, work, *, formatter=None, requires_login=False, waitable=False):
    """Run work() in a thread. ``report`` is the live progress dict that work() fills."""
    job_id = secrets.token_hex(4)
    job = {"id": job_id, "owner": owner, "state": "running", "report": report, "error": None, "finished": None}
    if formatter is not None:
        job["formatter"] = formatter
    if requires_login:
        job["requires_login"] = True
    completion = Future() if waitable else None
    if completion is not None:
        completion.set_running_or_notify_cancel()  # A timed-out caller cannot cancel the shared future.
        job["completion"] = completion

    def run():
        try:
            work()
            job["state"] = "done"
        except Exception as exc:  # pylint: disable=broad-except
            job["state"], job["error"] = "failed", str(exc)
        finally:
            if formatter is not None:
                # Keep the rendered report without retaining credentials captured by the formatter.
                rendered = formatter(report)
                job["formatter"] = lambda _: rendered
            job["finished"] = time.time()
            if completion is not None:
                completion.set_result(None)
                job["completion"] = None

    with _lock:
        _purge()
        _jobs[job_id] = job
    threading.Thread(target=run, daemon=True, name=f"import-{job_id}").start()
    return job_id


def get(job_id, owner):
    job = _jobs.get(job_id)
    if not job or job["owner"] != owner:  # same message for both: do not reveal other users' jobs
        raise JobError(f"No import job {job_id} for this user (finished jobs expire after 1 hour)")
    return job


async def wait(job, timeout):
    completion = job["completion"]
    if completion is not None and timeout > 0:
        try:
            await asyncio.wait_for(asyncio.wrap_future(completion), timeout)
        except asyncio.TimeoutError:
            pass
