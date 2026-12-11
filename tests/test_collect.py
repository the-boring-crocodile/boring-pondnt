"""collect.Runs: a background answer belongs to whoever collects it, once."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from boring_pondnt.collect import Runs, StillRunning


class Busy(Exception):
    pass


@pytest.fixture
def runs():
    executor = ThreadPoolExecutor(max_workers=4)
    try:
        yield Runs(executor)
    finally:
        executor.shutdown(wait=True)


def busy(run):
    return Busy(run.label, run.future.done())


def test_answers_within_budget_and_closes(runs):
    run = runs.start("k", "quick", lambda: 42, refuse=busy)
    assert runs.collect("k", run, 5) == 42
    assert runs.get("k") is None


def test_running_and_uncollected_runs_refuse_a_new_start(runs):
    go = threading.Event()
    run = runs.start("k", "slow", go.wait, 5, refuse=busy)
    with pytest.raises(StillRunning) as running:
        runs.collect("k", run, 0.05)
    assert running.value.operation == "slow" and running.value.as_dict("h")["status"] == "running"
    with pytest.raises(Busy) as refused:
        runs.start("k", "next", lambda: None, refuse=busy)
    assert refused.value.args == ("slow", False)
    go.set()
    run.future.result(timeout=5)
    with pytest.raises(Busy) as refused:  # finished, not collected: still refused
        runs.start("k", "next", lambda: None, refuse=busy)
    assert refused.value.args == ("slow", True)
    assert runs.collect("k", run, 5) is True
    assert runs.start("k", "next", lambda: 1, refuse=busy) is not None  # collected: free again
    assert runs.start("other", "x", lambda: 2, refuse=busy) is not None  # keys are independent


def test_an_error_is_the_result_and_is_collected_once(runs):
    def fail():
        raise TimeoutError("the step's own timeout, not the collector's")  # not mistaken for running
    run = runs.start("k", "failing", fail, refuse=busy)
    with pytest.raises(TimeoutError):
        runs.collect("k", run, 5)
    assert runs.get("k") is None


def test_admit_runs_under_the_lock_and_refuses_before_submitting(runs):
    ran = []
    with pytest.raises(Busy):
        runs.start("k", "x", lambda: ran.append(1), refuse=busy, admit=lambda: (_ for _ in ()).throw(Busy()))
    assert ran == [] and runs.get("k") is None


def test_collectors_of_one_run_share_it_and_never_close_a_newer_one(runs):
    go = threading.Event()
    first = runs.start("k", "a", go.wait, 5, refuse=busy, owner="W1")
    answers = []
    collectors = [threading.Thread(target=lambda: answers.append(runs.collect("k", first, 5))) for _ in range(2)]
    for thread in collectors:
        thread.start()
    go.set()
    for thread in collectors:
        thread.join(5)
    assert answers == [True, True] and runs.get("k") is None
    second = runs.start("k", "b", lambda: "B", refuse=busy)
    assert runs.collect("k", first, 5) is True  # a late collector of the first run
    assert runs.get("k") is second
    assert first.owner == "W1"

def test_receipt_recovers_a_lost_response_without_replaying_or_collecting(runs):
    from boring_pondnt.collect import ScenarioReceipt
    entered, release = threading.Event(), threading.Event()
    receipt = ScenarioReceipt()
    calls = []

    def work():
        calls.append("post")
        receipt.attempt(1, "press")
        entered.set()
        assert release.wait(5)
        receipt.record(1, "press", {"note": "secret prose", "details": {"Pin": "1234"}})
        return {"ok": True, "variables": {"Password": "plaintext"}}

    run = runs.start("k", "scenario", work, refuse=busy, receipt=receipt)
    assert entered.wait(5)
    try:
        with pytest.raises(StillRunning) as caught:
            runs.collect("k", run, 0.05)
        assert caught.value.as_dict("h")["run_id"] == receipt.run_id
        found = runs.receipt("k")  # the caller never received the first tool response
        assert found["attempted"] == {"step": 1, "op": "press", "effect": "unknown"}
        assert found["run_state"] == "running" and found["steps_done"] == 0 and runs.get("k") is run
        assert runs.receipt("other", receipt.run_id) is None
    finally:
        release.set()
    run.future.result(timeout=5)
    assert runs.get("k") is run
    terminal = runs.receipt("k", receipt.run_id)
    assert terminal["run_state"] == "completed" and terminal["ok"] is True
    assert terminal["steps"] == [{"step": 1, "op": "press", "effect": "reported"}]
    assert runs.collect("k", run, 5)["variables"] == {"Password": "plaintext"}
    terminal["steps"][0]["step"] = 99
    assert runs.receipt("k")["steps"][0]["step"] == 1
    retained = runs.get_or_retained_receipt("k")
    assert retained["run_id"] == receipt.run_id
    newer = ScenarioReceipt()
    second = runs.start("k", "scenario", lambda: {"ok": True}, refuse=busy, receipt=newer)
    assert runs.collect("k", run, 5)["run_id"] == receipt.run_id  # a concurrent late waiter
    assert runs.receipt("k", receipt.run_id)["run_state"] == "completed"
    assert runs.receipt("k")["run_id"] == newer.run_id
    assert runs.get_or_retained_receipt("k") is second
    assert retained["run_id"] == receipt.run_id
    assert runs.collect("k", second, 5)["run_id"] == newer.run_id
    assert runs.receipt("k", receipt.run_id) is None
    assert calls == ["post"]


def test_failed_receipt_retains_the_unknown_attempt_and_no_exception_text(runs):
    from boring_pondnt.collect import ScenarioReceipt
    receipt = ScenarioReceipt()

    def work():
        receipt.attempt(1, "set")
        receipt.record(1, "set", {"error": "privatecodedvalue", "message": "private exception"})
        receipt.attempt(2, "press")
        raise ValueError("unredacted transport details")

    run = runs.start("k", "scenario", work, refuse=busy, receipt=receipt)
    with pytest.raises(ValueError):
        runs.collect("k", run, 5)
    found = runs.receipt("k")
    assert found["run_state"] == "failed" and found["ok"] is False and found["error"] == "upstream_error"
    assert found["attempted"] == {"step": 2, "op": "press", "effect": "unknown"}
    assert found["steps"] == [{"step": 1, "op": "set", "effect": "reported", "error": "upstream_error"}]


def test_receipts_are_bounded_by_scope_step_count_and_age(runs, monkeypatch):
    from boring_pondnt import collect
    monkeypatch.setattr(collect, "RECEIPT_SCOPES", 1)
    monkeypatch.setattr(collect, "RECEIPT_STEPS", 1)
    first = collect.ScenarioReceipt()
    first.record(1, "press", {})
    first.record(2, "press", {})
    run = runs.start("k", "scenario", lambda: {"ok": True}, refuse=busy, receipt=first)
    runs.collect("k", run, 5)
    found = runs.receipt("k")
    assert found["steps_done"] == 2 and found["truncated"] and len(found["steps"]) == 1
    next_run = runs.start("other", "scenario", lambda: {"ok": True}, refuse=busy, receipt=collect.ScenarioReceipt())
    runs.collect("other", next_run, 5)
    assert runs.receipt("k") is None and runs.receipt("other") is not None
    monkeypatch.setattr(collect, "RECEIPT_TTL", 0)
    assert runs.get_or_retained_receipt("other") is None
    assert runs.receipt("other") is None


def test_explicit_foreground_budget_bounds_a_run_without_a_local_cap(runs, monkeypatch):
    from boring_pondnt import collect

    gate = threading.Event()
    operation = runs.start("key", "state", lambda: gate.wait(2), refuse=busy)
    monkeypatch.setattr(collect, "remaining_call_seconds", lambda cap: min(cap, 0.01))
    try:
        with pytest.raises(StillRunning):
            runs.collect("key", operation, None)
    finally:
        gate.set()
    operation.future.result(timeout=2)
    assert runs.collect("key", operation, None) is True
