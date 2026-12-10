"""The admin config load: one batched read for all rows, slow look-ups side by side, per-task errors reported not lost."""
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT))

from service.config_loading import admin_gate, batch_get_items, run_parallel  # noqa: E402

TABLE = "admin"


class FakeDynamo:
    def __init__(self, rows, unprocessed_rounds=0):
        self.rows, self.calls, self.unprocessed_rounds = rows, [], unprocessed_rounds

    def batch_get_item(self, RequestItems):
        keys = [k["config_id"] for k in RequestItems[TABLE]["Keys"]]
        self.calls.append(keys)
        if self.unprocessed_rounds > 0:   # throttled: the first key is read, the rest are handed back
            self.unprocessed_rounds -= 1
            kept, left = keys[:1], keys[1:]
            return {"Responses": {TABLE: [self.rows[k] for k in kept if k in self.rows]},
                    "UnprocessedKeys": {TABLE: {"Keys": [{"config_id": k} for k in left]}} if left else {}}
        return {"Responses": {TABLE: [self.rows[k] for k in keys if k in self.rows]}}


def row(name):
    return {"config_id": name, "data": name}


def test_all_rows_come_back_in_one_call_and_missing_rows_are_absent():
    fake = FakeDynamo({n: row(n) for n in ("a", "b")})
    found = batch_get_items(fake, TABLE, "config_id", ["a", "b", "missing"])
    assert set(found) == {"a", "b"}
    assert len(fake.calls) == 1


def test_duplicate_keys_are_read_once():
    fake = FakeDynamo({"a": row("a")})
    batch_get_items(fake, TABLE, "config_id", ["a", "a"])
    assert fake.calls == [["a"]]


def test_more_than_100_keys_are_split_into_calls():
    names = [f"k{i}" for i in range(250)]
    fake = FakeDynamo({n: row(n) for n in names})
    found = batch_get_items(fake, TABLE, "config_id", names)
    assert [len(c) for c in fake.calls] == [100, 100, 50]
    assert len(found) == 250


def test_unprocessed_keys_are_retried_until_read():
    fake = FakeDynamo({n: row(n) for n in ("a", "b", "c")}, unprocessed_rounds=2)
    found = batch_get_items(fake, TABLE, "config_id", ["a", "b", "c"])
    assert set(found) == {"a", "b", "c"}


def test_keys_that_stay_unprocessed_fail_loudly():
    names = [f"k{i}" for i in range(20)]
    fake = FakeDynamo({n: row(n) for n in names}, unprocessed_rounds=99)   # each round reads one key: never finishes
    with pytest.raises(RuntimeError, match="unprocessed"):
        batch_get_items(fake, TABLE, "config_id", names)


def test_tasks_run_side_by_side_and_keep_their_order():
    started, release = [], threading.Event()

    def slow(name):
        def task():
            started.append(name)
            if len(started) == 3:
                release.set()
            assert release.wait(2), "tasks did not run concurrently"
            return name.upper()
        return task

    results = run_parallel({n: slow(n) for n in ("x", "y", "z")})
    assert list(results) == ["x", "y", "z"]
    assert [results[n][0] for n in results] == ["X", "Y", "Z"]


def test_total_time_is_the_slowest_task_not_the_sum():
    start = time.monotonic()
    run_parallel({i: (lambda: time.sleep(0.2)) for i in range(5)})
    assert time.monotonic() - start < 0.8


def test_a_failing_task_is_reported_and_does_not_stop_the_others():
    def boom():
        raise ValueError("nope")

    results = run_parallel({"ok": lambda: 1, "bad": boom, "ok2": lambda: 2})
    assert results["ok"] == (1, None) and results["ok2"] == (2, None)
    assert isinstance(results["bad"][1], ValueError)


def test_no_tasks_is_fine():
    assert run_parallel({}) == {}


def test_gated_work_runs_only_when_the_check_passes():
    ran = []
    check, gated, passed = admin_gate(lambda: True)
    results = run_parallel({"check": check, "secret": gated(lambda: ran.append(1) or "s")})
    assert passed() and results["secret"] == ("s", None) and ran == [1]


def test_gated_work_never_runs_for_a_non_admin_or_a_failing_check():
    for check_fn in (lambda: False, lambda: (_ for _ in ()).throw(RuntimeError("db down"))):
        ran = []
        check, gated, passed = admin_gate(check_fn)
        results = run_parallel({"check": check, "secret": gated(lambda: ran.append(1))})
        assert not passed() and ran == []
        assert isinstance(results["secret"][1], PermissionError)


def test_ungated_work_does_not_wait_for_the_check():
    release = threading.Event()
    check, gated, passed = admin_gate(lambda: release.wait(2))
    started = time.monotonic()
    results = run_parallel({"check": check, "free": lambda: release.set() or "done"})   # free work finishes first and releases the check
    assert results["free"] == ("done", None) and passed()
    assert time.monotonic() - started < 1
