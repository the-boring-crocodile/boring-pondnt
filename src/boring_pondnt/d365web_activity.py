"""Lane attribution and bounded diagnostics for d365web. Only resolved targets reach this log."""

from __future__ import annotations

import json
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from boring_service_kit.calllog import ROTATE_BYTES, summarize

from .d365whsapp_steplog import secret

Mode = Literal["off", "banner", "full"]
MODES = ("off", "banner", "full")
DISPLAY_MASK = "••••"


def bounded_text(value: str, limit: int = 60) -> str:
    text = " ".join(value[: limit * 8].split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def display_value(value: str, control: str, *, password: bool = False) -> str:
    if secret(control, password):
        return DISPLAY_MASK
    return bounded_text(value)


@dataclass(frozen=True)
class LaneLabel:
    id: str
    text: str
    expires: float
    mode: Mode | None


@dataclass
class CallContext:
    actor: str = ""
    run_id: str | None = None
    call_id: str | None = None


@dataclass
class BrowserActivity:
    """One worker's snapshot. A label change cannot rewrite a running action."""

    context: CallContext
    mode: Mode
    tool: str
    step: int | None = None
    total: int | None = None
    note: str = ""
    targets: list[dict[str, Any]] = field(default_factory=list)
    started: float = 0
    shown: bool = False
    frame: dict[str, Any] | None = None


class D365WebCallLog:
    """Use the service-kit argument summary and the same rotation boundary for both record types."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.request: ContextVar[CallContext | None] = ContextVar("d365web_call_context", default=None)
        self.lock = threading.Lock()

    @staticmethod
    def _context(context: CallContext | None) -> dict[str, Any]:
        if context is None:
            return {"actor": ""}
        return {"actor": context.actor, **({"run_id": context.run_id} if context.run_id else {}),
                **({"call_id": context.call_id} if context.call_id else {})}

    def record(self, tool: str, arguments: dict[str, Any], outcome: str, code: str | None,
               started: float, result_bytes: int) -> None:
        self._write({
            "record": "call", "tool": tool, "outcome": outcome, "code": code,
            "ms": round((time.monotonic() - started) * 1000), "result_bytes": result_bytes,
            "args": summarize(arguments), **self._context(self.request.get()),
        })

    def record_action(self, activity: BrowserActivity, op: str, outcome: str, code: str | None) -> None:
        self._write({
            "record": "step" if activity.step is not None else "action",
            "op": op, "outcome": outcome, "code": code, "targets": activity.targets,
            "ms": round((time.monotonic() - activity.started) * 1000),
            **({"step": activity.step, "total": activity.total} if activity.step is not None else {}),
            **self._context(activity.context),
        })

    def _write(self, record: dict[str, Any]) -> None:
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        line = json.dumps({"ts": stamp, **record}, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self.lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size > ROTATE_BYTES:
                    self.path.replace(self.path.with_suffix(".1.jsonl"))
            except OSError:
                pass  # Keep appending if Windows has the old file open.
            try:
                with self.path.open("a", encoding="utf-8", errors="backslashreplace") as handle:
                    handle.write(line)
            except OSError:
                pass
