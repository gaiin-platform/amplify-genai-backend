"""Helpers that make the admin config load fast: one DynamoDB round trip for every config row, and the slow
look-ups (SNS, SSM, Secrets Manager, other services) running side by side instead of one after another."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from pycommon.logger import getLogger

logger = getLogger("admin")

MAX_WORKERS = 12              # the slow load runs 7 tasks at once; none may queue behind another
BATCH_GET_LIMIT = 100          # DynamoDB BatchGetItem accepts at most 100 keys per call
MAX_BATCH_ATTEMPTS = 5


def batch_get_items(dynamodb_resource, table_name, key_name, key_values):
    """Items for all `key_values` using as few round trips as DynamoDB allows -> {key value: item}.
    Missing rows are simply absent. Keys DynamoDB leaves unprocessed (throttling) are retried, and an error is raised
    if they still are not read, so a row is never silently treated as missing."""
    found = {}
    unique = list(dict.fromkeys(key_values))
    for start in range(0, len(unique), BATCH_GET_LIMIT):
        pending = {table_name: {"Keys": [{key_name: value} for value in unique[start:start + BATCH_GET_LIMIT]]}}
        for _ in range(MAX_BATCH_ATTEMPTS):
            response = dynamodb_resource.batch_get_item(RequestItems=pending)
            for item in response.get("Responses", {}).get(table_name, []):
                found[item[key_name]] = item
            pending = response.get("UnprocessedKeys") or {}
            if not pending:
                break
        else:
            raise RuntimeError(f"DynamoDB left {len(pending[table_name]['Keys'])} admin config row(s) unprocessed")
    return found


def run_parallel(tasks, label="parallel load"):
    """Runs {name: zero-arg callable} concurrently -> {name: (result, error)} in the same order as `tasks`.
    A task that raises never stops the others; its error is returned for the caller to report.
    How long each task took is logged, so the slowest one is visible in the logs."""
    if not tasks:
        return {}
    durations = {}

    def run(name, task):
        started = time.monotonic()
        try:
            return task(), None
        except Exception as error:  # reported per task by the caller
            return None, error
        finally:
            durations[name] = round((time.monotonic() - started) * 1000)

    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(tasks))) as pool:
        futures = {name: pool.submit(run, name, task) for name, task in tasks.items()}
        results = {name: future.result() for name, future in futures.items()}
    slowest = sorted(durations.items(), key=lambda item: -item[1])[:5]
    logger.info("%s: %d tasks, slowest (ms): %s", label, len(tasks), ", ".join(f"{getattr(n, 'value', n)}={ms}" for n, ms in slowest))
    return results


def admin_gate(check):
    """For running an admin check side by side with the work it protects.
    -> (check_task, gated): put `check_task` in the same run_parallel as the work; wrap every task that must not run for
    a non-admin in `gated(task)`. A gated task waits for the check and refuses to run unless it passed (a failed or
    erroring check counts as not admin). `passed()` tells the caller the verdict afterwards."""
    done = threading.Event()
    verdict = {"ok": False}

    def check_task():
        try:
            verdict["ok"] = bool(check())
        finally:
            done.set()

    def gated(task):
        def run():
            done.wait()
            if not verdict["ok"]:
                raise PermissionError("not an authorized admin")
            return task()
        return run

    return check_task, gated, (lambda: verdict["ok"])
