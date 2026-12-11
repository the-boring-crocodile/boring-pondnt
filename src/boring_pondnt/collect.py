"""Background runs whose answer belongs to whoever collects it.

A foreground call has a deadline; a browser step or a WHS scenario can take
minutes. `Runs.start` hands the work to an executor; `Runs.collect` waits up to a budget and either
returns the run's result, raises its error, or raises `StillRunning` and leaves the run open.

The contract, per key:
- While a run is open -- still running, or finished and not yet collected -- `start` on that key is
  refused with the owner's own `busy` error: a result is never lost, replaced unseen or interleaved
  with another step (review finding F3, 2026-10-25).
- A result or an error counts as collected once a collector receives it; only a wait that runs out
  leaves the run open.
- Collectors that waited for the same run at the same time all receive its outcome; closing removes
  only the run they waited for, never a newer one (review finding F2, 2026-10-25).

Users: d365web's WebClient (one key: its browser), d365whsapp's scenario runs (one key per worker)
and its form mode (the WebClient's run, which carries the worker that started it). Process jobs
(`jobs`, `d365.Jobs`) are records read many times, not answers collected once: `job_lifecycle.ProcessJobs`.
"""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable, Set
from concurrent.futures import Executor, Future, wait
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from boring_service_kit.pond import remaining_call_seconds

RECEIPT_STEPS = 80
RECEIPT_SCOPES = 128
RECEIPT_TTL = 24 * 60 * 60
_ERROR_CODES = {"invalid_request", "not_found", "conflict", "ambiguous", "covered", "browser", "timeout",
                "unavailable", "upstream_error", "signin_required", "no_session", "no_lookup", "unsupported",
                "row_changed", "set_incomplete", "row_unverified", "new_unverified", "save_unverified",
                "busy", "limit", "no_run", "open_failed", "press_failed", "dialog_unverified", "close_unverified", "close_interrupted",
                "details_unverified", "lookup_close_unverified", "tree_unverified", "unexpected_page",
                "focus_unverified", "tab_unverified", "lookup_owner_unverified", "lookup_unverified",
                "filter_unverified", "settle_timeout"}
_STOP_REASONS = {"validation", "dialog", "scope_changed", "unverified", "busy", "unsaved", "save_unconfirmed",
                 "new_row_unverified", "active_record_changed", "fresh_read_required", "fresh_form_unverified",
                 "fresh_read_incomplete", "persisted_key_unverified", "persisted_values_unverified",
                 "saved_selection_unverified"}
_RECEIPT_OPS = {"open", "state", "set", "press", "lookup", "filter", "select_row", "key", "tree", "focus", "submit"}


class ScenarioReceipt:
    """A repeatable execution summary. Keep only structured marks, never scenario values or prose."""

    def __init__(self, *, additional_error_codes: Set[str] = frozenset()) -> None:
        self._error_codes = _ERROR_CODES | additional_error_codes
        self.run_id = uuid4().hex
        self.started_at = datetime.now(UTC).isoformat(timespec="milliseconds")
        self.finished_at: str | None = None
        self.finished: float | None = None
        self._lock = threading.Lock()
        self._state = "running"
        self._ok: bool | None = None
        self._error: str | None = None
        self._steps_done = 0
        self._steps: list[dict[str, Any]] = []
        self._attempted: dict[str, Any] | None = None

    def identity(self) -> dict[str, str]:
        return {"run_id": self.run_id, "started_at": self.started_at}

    def attempt(self, step: int, op: str) -> None:
        with self._lock:
            self._attempted = {"step": step, "effect": "unknown"}
            if op in _RECEIPT_OPS:
                self._attempted["op"] = op

    def record(self, step: int, op: str, line: dict[str, Any], effect: str = "reported") -> None:
        entry: dict[str, Any] = {"step": step, "effect": effect}
        if op in _RECEIPT_OPS:
            entry["op"] = op
        code = line.get("error")
        if isinstance(code, str):
            entry["error"] = self.safe_error_code(code)
        reason = line.get("stop_reason")
        if isinstance(reason, str):
            entry["stop_reason"] = reason if reason in _STOP_REASONS else "upstream_error"
        if line.get("mismatch"):
            entry["mismatch"] = True
        for field in ("selection_verified", "dialog_verified", "close_verified", "details_verified", "recovered",
                      "refused", "expected_refusal_met"):
            if isinstance(line.get(field), bool):
                entry[field] = line[field]
        action = line.get("record_action")
        if isinstance(action, dict) and isinstance(action.get("verified"), bool):
            entry["record_verified"] = action["verified"]
        with self._lock:
            if len(self._steps) < RECEIPT_STEPS:
                self._steps.append(entry)
            self._steps_done += 1
            self._attempted = None

    def safe_error_code(self, code: object) -> str:
        return code if isinstance(code, str) and code in self._error_codes else "upstream_error"

    def finish(self, state: str, ok: bool | None, error: str | None = None) -> None:
        with self._lock:
            self._state, self._ok, self._error = state, ok, error
            self.finished_at = datetime.now(UTC).isoformat(timespec="milliseconds")
            self.finished = time.monotonic()

    def execute(self, fn: Callable[..., Any], args: tuple[Any, ...]) -> Any:
        try:
            result = fn(*args)
        except BaseException as error:
            # No arbitrary exception details in the receipt. The caller still receives the original error.
            code = getattr(error, "code", None)
            self.finish("failed", False, self.safe_error_code(code))
            raise
        ok = result.get("ok") if isinstance(result, dict) else None
        self.finish("completed", ok if isinstance(ok, bool) else None)
        return {**result, **self.identity()} if isinstance(result, dict) else result

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            result: dict[str, Any] = {**self.identity(), "run_state": self._state,
                                      "steps_done": self._steps_done, "steps": [dict(s) for s in self._steps]}
            if self.finished_at is not None:
                result.update(finished_at=self.finished_at, ok=self._ok)
            if self._error is not None:
                result["error"] = self._error
            if self._attempted is not None:
                result["attempted"] = dict(self._attempted)
            if self._steps_done > len(self._steps):
                result["truncated"] = True
            return result


class StillRunning(Exception):
    """The budget ran out; the run goes on and stays open for a later collect."""

    def __init__(self, operation: str, waited: float, receipt: ScenarioReceipt | None = None) -> None:
        super().__init__(operation)
        self.operation, self.waited, self.receipt = operation, waited, receipt

    def as_dict(self, hint: str) -> dict[str, Any]:
        result = {"status": "running", "operation": self.operation, "waited_seconds": round(self.waited, 1),
                  "hint": hint}
        if self.receipt is not None:
            result.update(self.receipt.identity())
        return result


@dataclass(eq=False)
class Run:
    label: str
    future: Future
    owner: Any = None  # what the caller keeps with the run (a worker name, a transcript)
    receipt: ScenarioReceipt | None = None
    context: Any = None  # optional caller-owned observation metadata


class Runs:
    def __init__(self, executor: Executor) -> None:
        self.executor = executor
        self.lock = threading.Lock()  # also held by callers that check `peek` with their own state
        self._open: dict[Hashable, Run] = {}
        self._receipts: OrderedDict[Hashable, ScenarioReceipt] = OrderedDict()

    def peek(self, key: Hashable) -> Run | None:
        """The key's open run. Hold `lock` when the answer must stay true for a following step."""
        return self._open.get(key)

    def get(self, key: Hashable) -> Run | None:
        with self.lock:
            return self._open.get(key)

    def start(self, key: Hashable, label: str, fn: Callable[..., Any], *args: Any,
              refuse: Callable[[Run], Exception], owner: Any = None,
              admit: Callable[[], None] | None = None, receipt: ScenarioReceipt | None = None,
              context: Any = None) -> Run:
        """Submit fn(*args) as the key's run. While the key has an open run, raise refuse(that run).
        `admit` runs under the same lock first (the caller's own reservations); it raises to refuse."""
        with self.lock:
            current = self._open.get(key)
            if current is not None:
                raise refuse(current)
            if admit is not None:
                admit()
            future = (self.executor.submit(receipt.execute, fn, args) if receipt is not None
                      else self.executor.submit(fn, *args))
            run = Run(label, future, owner, receipt, context)
            self._open[key] = run
        return run

    def receipt(self, key: Hashable, run_id: str | None = None) -> dict[str, Any] | None:
        """Read an active or latest completed scenario without collecting its legacy result."""
        with self.lock:
            run = self._open.get(key)
            active = run.receipt if run is not None else None
            if active is not None and (run_id is None or run_id == active.run_id):
                receipt = active
            else:
                receipt = self._retained_receipt(key, run_id)
        return receipt.snapshot() if receipt is not None else None

    def get_or_retained_receipt(self, key: Hashable) -> Run | dict[str, Any] | None:
        """Select one open run or the latest collected receipt under the admission lock."""
        with self.lock:
            run = self._open.get(key)
            if run is not None:
                return run
            receipt = self._retained_receipt(key)
        return receipt.snapshot() if receipt is not None else None

    def _retained_receipt(self, key: Hashable, run_id: str | None = None) -> ScenarioReceipt | None:
        """Look up a collected receipt while holding the admission lock."""
        receipt = self._receipts.get(key)
        if receipt is None or (run_id is not None and run_id != receipt.run_id):
            return None
        if receipt.finished is None or time.monotonic() - receipt.finished >= RECEIPT_TTL:
            self._receipts.pop(key)
            return None
        return receipt

    def collect(self, key: Hashable, run: Run, budget: float | None) -> Any:
        """The run's result, or its error raised here; either closes it. budget None: until it ends.
        A carried per-call budget can narrow either case. Waiting holds no lock."""
        started = time.monotonic()
        seconds = remaining_call_seconds(math.inf if budget is None else max(0.0, budget))
        wait([run.future], timeout=None if math.isinf(seconds) else seconds)
        if not run.future.done():
            raise StillRunning(run.label, time.monotonic() - started, run.receipt)
        with self.lock:
            if self._open.get(key) is run:
                del self._open[key]
                receipt = run.receipt
                if receipt is not None:
                    if run.future.cancelled():
                        receipt.finish("failed", False, "upstream_error")
                    self._receipts[key] = receipt
                    self._receipts.move_to_end(key)
                    if len(self._receipts) > RECEIPT_SCOPES:
                        self._receipts.popitem(last=False)
        return run.future.result()
