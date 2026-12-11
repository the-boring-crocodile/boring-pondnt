"""d365web's D365 layer: drive the Finance and Operations web client like a person, through d365web_browser.

Everything is found through the client's own markup: every control carries data-dyn-controlname and
data-dyn-role, forms carry data-dyn-form-name, lookups are [data-dyn-role=Popup].lookup-popup, dialogs and
message boxes are [role=dialog], and messages are [data-dyn-role=MessageBarSection] (severity in the class).
"Idle" is $dyn.clientBusy() false for a moment (the client keeps a long-poll open, so network idle is useless).

Scope rule: hidden forms stay in the DOM, so every lookup by name happens in the top-most visible container:
lookup/popup, else the last visible dialog, else the largest visible form, including the detached
action flyout of an expanded tab in that container. `nth` counts matches in visual
order (top to bottom, then left to right); grid cells count only rows inside the grid's viewport.

All browser work runs on one worker thread. A call waits up to `budget` seconds; a step that takes longer
keeps running and the call answers {"status": "running"}; web_wait collects the result.
"""

from __future__ import annotations

import base64
import hashlib
import json
from importlib import resources
import os
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, fields
from decimal import Decimal, InvalidOperation
from functools import partial
from pathlib import Path
from typing import Any, Callable, Literal, NoReturn
from urllib.parse import parse_qs, quote, urlsplit
from uuid import uuid4

from . import scenario_values
from .d365whsapp_steplog import SECRET_NAME_PATTERN, MASK, secret
from .collect import Run, Runs, ScenarioReceipt, StillRunning  # noqa: F401 -- StillRunning: d365web's callers catch it here
from . import d365web_model
from .d365web_browser import Browser, BrowserError, Page, same_origin
from .d365web_activity import BrowserActivity, CallContext, D365WebCallLog, LaneLabel, MODES, Mode, bounded_text, display_value

PROFILE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
MENU_KINDS = ("display", "action", "output")
MENU_ITEM = re.compile(r"^(?:(?:display|action|output):)?[A-Za-z0-9_]{1,81}$")
CLASS_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,80}$")
FIELD_KEY = re.compile(r"^(?P<name>.+?)(?:\[(?P<nth>\d{1,3})\])?$")
SETTLE_SECONDS = 0.4
GRID_SCAN_CAP = 1000  # rows a grid scan collects at most (web_grid all_rows, select_row match, expect grid)
READONLY_GRACE = 3.0  # D365 enables dependent fields (warehouse after site) a moment later
TRUE_WORDS = {"yes", "true", "1", "on", "ja"}
FALSE_WORDS = {"no", "false", "0", "off", "nein", ""}


class D365WebError(Exception):
    """Explicit status plus a cause: signin_required, not_found, invalid_request, conflict, unavailable, unsupported, ambiguous, busy, no_lookup, browser, config."""

    def __init__(self, code: str, message: str, *, status: Literal["refused", "failed"], **details: Any) -> None:
        super().__init__(f"{code}: {message}")
        if status not in ("refused", "failed"):
            raise ValueError("status must be refused or failed")
        self.code, self.message, self.details, self.status = code, message, details, status
        if status == "failed":
            self.details.setdefault("effects", "unknown")


def default_profiles_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "boring-pondnt" / "d365web" / "profiles"


@dataclass
class Config:
    url: str
    company: str = ""  # empty: D365 opens the user's default company
    profile: str = "default"
    profiles_dir: str | None = None
    headless: bool = True
    edge: str | None = None
    idle_minutes: float = 30.0
    step_timeout: float = 600.0  # D365 forms and postings can run for minutes; web_wait collects
    debug_port: int = 0  # fixed loopback port: an Edge that outlives the server is found again
    backend: str = "model"  # model: D365's control viewmodels; input: synthetic clicks and keys (d365web_model)
    show_actions: Mode = "off"
    show_actions_dwell_ms: int = 400
    show_actions_in_screenshots: bool = False
    show_actions_lane: str = ""
    show_actions_idle_minutes: float = 2

    @classmethod
    def load(cls, path: Path) -> "Config":
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"{path}: unknown keys {unknown}")
        config = cls(**data)
        config.validate()
        return config

    def validate(self) -> None:
        parts = urlsplit(self.url)
        if parts.scheme != "https" or not parts.hostname:
            raise ValueError(f"url must be https://<host>: {self.url!r}")
        if self.debug_port and not 1024 <= int(self.debug_port) <= 65535:
            raise ValueError(f"debug_port must be 1024..65535: {self.debug_port!r}")
        if self.company and not re.match(r"^[A-Za-z0-9]{1,8}$", self.company):
            raise ValueError(f"company must be a D365 company id: {self.company!r}")
        if self.backend not in d365web_model.BACKENDS:
            raise ValueError(f"backend must be one of {list(d365web_model.BACKENDS)}: {self.backend!r}")
        if self.show_actions not in MODES:
            raise ValueError("show_actions must be off, banner or full")
        if type(self.show_actions_dwell_ms) is not int or not 0 <= self.show_actions_dwell_ms <= 5000:
            raise ValueError("show_actions_dwell_ms must be an integer from 0 to 5000")
        if type(self.show_actions_in_screenshots) is not bool:
            raise ValueError("show_actions_in_screenshots must be a boolean")
        if not isinstance(self.show_actions_lane, str) or len(self.show_actions_lane) > 40:
            raise ValueError("show_actions_lane must be a string of up to 40 characters")
        if type(self.show_actions_idle_minutes) not in (float, int) or not 0 < self.show_actions_idle_minutes <= 1440:
            raise ValueError("show_actions_idle_minutes must be greater than zero and at most 1440")
        if not PROFILE_NAME.match(self.profile):
            raise ValueError(f"profile must match {PROFILE_NAME.pattern}: {self.profile!r}")
        self.url = f"https://{parts.netloc}"

    def profile_dir(self) -> Path:
        return Path(self.profiles_dir) if self.profiles_dir else default_profiles_dir() / self.profile


# --- the page-side library --------------------------------------------------------------------------
# Called as (LIB)(op, args). Returns plain JSON. Kept free of D365 globals except $dyn.clientBusy.

# The page-side library: one expression, called as (LIB)(op, args, secretNamePattern); returns plain JSON.
# Kept in its own file (d365web_lib.js) so it reads, diffs and lints as JavaScript.
LIB = (resources.files(__package__) / "d365web_lib.js").read_text(encoding="utf-8").strip()
OVERLAY_LIB = (resources.files(__package__) / "d365web_overlay.js").read_text(encoding="utf-8").strip()


def iso_matches(want: str, raw: str) -> bool:
    """D365's raw value of a date (2026-11-20, 2026-11-20T00:00:00) or date-time holds the ISO value set."""
    raw = raw.strip()
    if raw == want:
        return True
    if not raw.startswith(want):
        return False
    rest = raw[len(want):]
    # a date may carry a midnight time; a date-time given to the minute may carry zero seconds
    return rest[:1] in (("T",) if "T" not in want else (":", ".", "Z")) and not rest[1:].strip("0:.Z")


def field_key_explicit(key: str) -> bool:
    """Whether a field key names its occurrence ('Name[0]'): then no active-row choice is made."""
    match = FIELD_KEY.match(key.strip())
    return bool(match and match.group("nth") is not None)


def parse_field_key(key: str, *, acted: bool = False) -> tuple[str, int]:
    match = FIELD_KEY.match(key.strip())
    if not match or not match.group("name"):
        raise D365WebError("invalid_request", f"bad field name {key!r}", status="failed" if acted else "refused")
    return match.group("name"), int(match.group("nth") or 0)


def normalize_values(values: Any) -> list[tuple[str, Any]]:
    if isinstance(values, dict):
        pairs = list(values.items())
    elif isinstance(values, list):
        pairs = []
        for item in values:
            if isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[0], str):
                pairs.append((item[0], item[1]))
            elif isinstance(item, dict) and set(item) == {"field", "value"} and isinstance(item["field"], str):
                pairs.append((item["field"], item["value"]))
            else:
                raise D365WebError("invalid_request", f"values: expected [name, value] pairs, got {item!r}", status='refused')
    else:
        raise D365WebError("invalid_request", "values must be an object or a list of [name, value] pairs", status='refused')
    if not pairs:
        raise D365WebError("invalid_request", "values is empty", status='refused')
    return pairs


_DATE_OR_TIME = re.compile(r"^\d{1,4}[/.:]\d")
_THOUSANDS = re.compile(r"^[+-]?\d{1,3}(,\d{3})+(\.\d+)?$")


def _number(text: str) -> Decimal | None:
    """A number as the en-US client shows it; '1,5' is not 15 (a decimal comma is compared as text)."""
    text = text.strip()
    if "," in text:
        if not _THOUSANDS.match(text):
            return None
        text = text.replace(",", "")
    try:
        number = Decimal(text)
        return number if number.is_finite() else None
    except InvalidOperation:
        return None


def value_differs(typed: str, now: str, role: str = "Input") -> bool:
    """True when a field does not hold what was typed, allowing D365's own formatting:
    125 -> 125.00, 618160 -> 618160-001--- (segments), case and spacing."""
    a, b = typed.strip(), now.strip()
    if a.lower() == b.lower():
        return False
    if not a:
        return bool(b)
    if not b:
        return True
    if role in ("Real", "Integer", "Int64"):
        x, y = _number(a), _number(b)
        return x is None or y is None or x != y
    # a segmented entry fills its remaining segments (618160 -> 618160-001---); any other longer value is
    # a different value (D365 completed ABC to ABC1)
    if not b.lower().startswith(a.lower()):
        return True
    rest = b[len(a):]
    # 11/6/2026 -> "11/6/2026 12:00:00 am", 10:00 -> "10:00 am": D365 completes a date or a time
    return not ((role == "SegmentedEntry" and rest.startswith("-"))
                or (role in ("Date", "Time", "DateTime") and rest.startswith(" ") and _DATE_OR_TIME.match(a)))


SCENARIO_STEPS_MAX = 80
STEP_ARGS = {
    "open": {"menu_item", "company", "kind", "class_name"}, "state": {"full", "max_rows"}, "set": {"values", "expect_refusal"},
    "press": {"name", "nth", "verify_save", "allow_unverified", "foreground"}, "lookup": {"field", "pick", "nth"}, "filter": {"value", "column"},
    "select_row": {"grid", "row", "match"}, "focus": {"field", "grid", "row", "column"},
    "key": {"keys"}, "tree": {"tree", "path", "checked"},
}
TREE_DEPTH_MAX = 20
STEP_REQUIRED = {"open": "menu_item", "set": "values", "press": "name", "lookup": "field",
                 "key": "keys", "tree": "path"}
STEP_KEYS = {"op", "expect", "save", "note"}
EXPECT_KEYS = {"scope", "form", "caption", "fields", "editable", "message", "no_errors", "enabled", "disabled", "grid"}
RECORD_BUTTONS = {"SystemDefinedNewButton": "new", "SystemDefinedSaveButton": "save"}
DIRECTIVE_FORM = "WHSLocDirTable"
DIRECTIVE_GRID = "LocationDirectivesGrid"
DIRECTIVE_NAME = "WHSLocDirTable_LocDirNameDetails"
DIRECTIVE_TYPE = "WHSLocDirTable_WorkType"


def _refused(message: str) -> D365WebError:
    return D365WebError("invalid_request", message, status='refused')


substitute = partial(scenario_values.substitute, refuse=_refused)


def _step_text(value: Any, name: str, *, empty: bool = False) -> None:
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise D365WebError("invalid_request", f"{name}: expected {'text' if empty else 'nonempty text'}", status='refused')


def _step_int(value: Any, name: str, minimum: int = 0, *, templates: bool = False) -> None:
    if isinstance(value, str):
        if templates and scenario_values.VARIABLE.fullmatch(value):
            return  # the page-dependent saved value is checked again before its step
        if re.fullmatch(r"[+-]?[0-9]+", value):
            value = int(value)
    if type(value) is not int or value < minimum:
        raise D365WebError("invalid_request", f"{name}: expected an integer >= {minimum}", status='refused')


def _step_map(value: Any, name: str) -> None:
    scenario_values.check_scalar_map(value, name, _refused)


def _check_open_class(menu: str, class_name: Any, *, templates: bool = False, dynamic_menu: bool = False) -> None:
    if class_name is None:
        return
    _step_text(class_name, "class_name")
    name = scenario_values.VARIABLE.sub("X", class_name) if templates else class_name
    if not CLASS_NAME.fullmatch(name):
        raise _refused("class_name: expected a technical X++ class name")
    if not dynamic_menu and menu.casefold() not in ("sysclassrunner", "display:sysclassrunner"):
        raise _refused("class_name is only accepted for the SysClassRunner display menu")


def check_operation(op: str, args: dict[str, Any], *, templates: bool = False) -> None:
    """Static operation arguments, shared by scenario admission and direct entry points.
    Browser-dependent names/availability remain runtime checks."""
    if op in STEP_REQUIRED and STEP_REQUIRED[op] not in args:
        raise _refused(f"{op}: missing {STEP_REQUIRED[op]}; {_step_parameters(op)}")
    for name in ("menu_item", "name", "field", "keys"):
        if name in args:
            _step_text(args[name], name)
    if op == "tree":
        path = args["path"]
        if not isinstance(path, list) or not 1 <= len(path) <= TREE_DEPTH_MAX:
            raise D365WebError("invalid_request", f"path: expected a list of 1-{TREE_DEPTH_MAX} node labels, root first", status='refused')
        for label in path:
            _step_text(label, "path")
        checked = args.get("checked")
        if checked is not None and not isinstance(checked, bool):
            raise D365WebError("invalid_request", "checked: expected true or false", status="refused")
    for name in ("company", "kind", "pick", "column", "grid", "tree"):
        if name in args and args[name] is not None:
            _step_text(args[name], name, empty=name != "kind")
    if op == "open":
        menu = args["menu_item"]
        company, kind = args.get("company"), args.get("kind")
        dynamic_menu = templates and scenario_values.VARIABLE.search(menu) is not None
        if templates:
            menu = scenario_values.VARIABLE.sub("X", menu)
            company = scenario_values.VARIABLE.sub("X", company) if company else company
            kind = scenario_values.VARIABLE.sub("display", kind) if kind else kind
        menu = f"{kind}:{menu}" if kind and kind != "display" else menu
        if not MENU_ITEM.fullmatch(menu):
            raise D365WebError("invalid_request", "menu_item: invalid menu item", status='refused')
        if company and not re.fullmatch(r"[a-zA-Z0-9]{1,8}", company):
            raise D365WebError("invalid_request", "company: expected 1-8 letters or digits", status='refused')
        if kind is not None and kind not in MENU_KINDS:
            raise D365WebError("invalid_request", "kind: expected display, action or output", status='refused')
        _check_open_class(menu, args.get("class_name"), templates=templates, dynamic_menu=dynamic_menu)
    for name in ("nth", "row", "max_rows"):
        if name in args:
            _step_int(args[name], name, 1 if name == "max_rows" else 0, templates=templates)
    if "full" in args and type(args["full"]) is not bool:
        raise D365WebError("invalid_request", "full: expected a boolean", status='refused')
    if "value" in args:
        _step_text(args["value"], "value", empty=True)
    if op == "focus":
        field, grid, column = (args.get(key) for key in ("field", "grid", "column"))
        if field is not None:
            if grid is not None or column is not None or args.get("row", 0) != 0:
                raise _refused("focus: choose a field or a grid cell")
            parse_field_key(field)
        else:
            _step_text(grid, "grid")
            _step_text(column, "column")
    if op == "set":
        if "expect_refusal" in args:
            _step_text(args["expect_refusal"], "expect_refusal")
        for name, value in normalize_values(args["values"]):
            _step_text(name, "field")
            parse_field_key(name)
            _step_map({name: value}, "values")
    if args.get("match") is not None:
        _step_map(args["match"], "match")
    verify = args.get("verify_save")
    if op == "press" and "allow_unverified" in args:
        if type(args["allow_unverified"]) is not bool:
            raise _refused("allow_unverified: expected a boolean")
        if args["allow_unverified"] and verify is not None:
            raise _refused("allow_unverified and verify_save cannot be combined")
    if op == "press" and "foreground" in args:
        if type(args["foreground"]) is not bool:
            raise _refused("foreground: expected a boolean")
        if args["foreground"] and (verify is not None or args.get("allow_unverified")):
            raise _refused("foreground cannot be combined with Save verification options")
    if op == "press" and verify is not None:
        _check_verify_save(verify)


def _check_save_key(match: Any, name: str) -> None:
    if not isinstance(match, dict) or not match:
        raise _refused(f"{name}: expected a nonempty business key")
    for column, value in match.items():
        _step_text(column, f"{name} column")
        _step_text(value, f"{name} value")
        if column == "*" or secret(column) or value.strip() == MASK:
            raise _refused(f"{name}: use named, readable key columns")


def _check_verify_save(verify: Any) -> None:
    if (not isinstance(verify, dict) or "match" not in verify
            or set(verify) - {"grid", "match", "fields", "parent", "view"}):
        raise _refused("verify_save: expected grid and match, or fields and match for details")
    if "grid" in verify:
        _step_text(verify["grid"], "verify_save.grid")
    elif "fields" not in verify or "parent" in verify:
        raise _refused("verify_save: details verification requires fields and match")
    for key, maximum in (("fields", 40), ("view", 5)):
        if key not in verify:
            continue
        controls = verify[key]
        if not isinstance(controls, list) or not 1 <= len(controls) <= maximum:
            raise _refused(f"verify_save.{key}: expected 1–{maximum} control names")
        for control in controls:
            _step_text(control, f"verify_save.{key} control")
            if control == "*" or secret(control):
                raise _refused(f"verify_save.{key}: use named, readable controls")
        if len(set(controls)) != len(controls):
            raise _refused(f"verify_save.{key}: controls must be distinct")
    _check_save_key(verify["match"], "verify_save.match")
    if "parent" in verify:
        parent = verify["parent"]
        if not isinstance(parent, dict) or set(parent) != {"grid", "match"}:
            raise _refused("verify_save.parent: expected grid and match")
        _step_text(parent["grid"], "verify_save.parent.grid")
        if parent["grid"] == verify["grid"]:
            raise _refused("verify_save.parent.grid: expected a different grid")
        _check_save_key(parent["match"], "verify_save.parent.match")


def _check_web_expect(expect: Any, *, templates: bool = False) -> None:
    if not isinstance(expect, dict):
        raise D365WebError("invalid_request", "expect must be an object", status='refused')
    bad = set(expect) - EXPECT_KEYS
    if bad:
        raise D365WebError("invalid_request", f"unknown expect keys {sorted(bad)}; use {sorted(EXPECT_KEYS)}", status='refused')
    for name in ("scope", "form", "caption", "message"):
        if name in expect:
            _step_text(expect[name], name, empty=True)
    if "fields" in expect:
        _step_map(expect["fields"], "expect.fields")
    for name in ("editable", "enabled", "disabled"):
        if name in expect:
            if not isinstance(expect[name], list):
                raise D365WebError("invalid_request", f"expect.{name}: expected a list of names", status='refused')
            for item in expect[name]:
                _step_text(item, f"expect.{name}")
    if "no_errors" in expect and type(expect["no_errors"]) is not bool:
        raise D365WebError("invalid_request", "expect.no_errors: expected a boolean", status='refused')
    if "grid" in expect:
        grid = expect["grid"]
        if not isinstance(grid, dict) or set(grid) - {"name", "rows", "contains"}:
            raise D365WebError("invalid_request", "expect.grid: expected an object with name/rows/contains", status='refused')
        if "name" in grid:
            _step_text(grid["name"], "expect.grid.name", empty=True)
        if "rows" in grid:
            _step_int(grid["rows"], "expect.grid.rows", templates=templates)
        if "contains" in grid:
            _step_map(grid["contains"], "expect.grid.contains")


def _check_web_save(save: Any) -> None:
    if not isinstance(save, dict):
        raise D365WebError("invalid_request", "save must be an object", status='refused')
    for name, spec in save.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise D365WebError("invalid_request", "save: invalid variable name", status='refused')
        if isinstance(spec, str):
            spec = {"from": spec}
        if not isinstance(spec, dict) or set(spec) - {"from", "regex", "row", "grid"}:
            raise D365WebError("invalid_request", "save specification: expected from/regex/row/grid", status='refused')
        source = spec.get("from")
        if not isinstance(source, str) or not (
                source in ("caption", "message") or re.fullmatch(r"(field|grid):.+", source)):
            raise D365WebError("invalid_request", "save.from: expected caption, message, field:NAME or grid:COLUMN", status='refused')
        if "row" in spec:
            _step_int(spec["row"], "save.row")
        if "grid" in spec:
            _step_text(spec["grid"], "save.grid", empty=True)
        if "regex" in spec:
            _step_text(spec["regex"], "save.regex", empty=True)
            try:
                re.compile(spec["regex"])
            except re.error:
                raise D365WebError("invalid_request", "save.regex: invalid regular expression", status='refused') from None


def _step_parameters(op: str) -> str:
    required = STEP_REQUIRED.get(op)
    optional = ", ".join(sorted(STEP_ARGS[op] - ({required} if required else set()))) or "none"
    return f"required: {required or 'none'}; optional: {optional}"


def check_steps(steps: Any, variables: dict[str, Any] | None = None) -> None:
    if not isinstance(steps, list) or not steps:
        raise D365WebError("invalid_request", "steps is empty", status='refused')
    if len(steps) > SCENARIO_STEPS_MAX:
        raise D365WebError("limit", f"at most {SCENARIO_STEPS_MAX} steps per scenario", status='refused')
    available = {k: str(v) for k, v in (variables or {}).items()}
    may_have_acted = False
    for index, step in enumerate(steps, 1):
        try:
            if not isinstance(step, dict) or not isinstance(step.get("op"), str) or step["op"] not in STEP_ARGS:
                raise D365WebError("invalid_request", f"op must be one of {sorted(STEP_ARGS)}", status='refused')
            op = step["op"]
            unknown = set(step) - STEP_KEYS - STEP_ARGS[op]
            if unknown:
                raise _refused(f"{op}: unknown keys {sorted(unknown)}; {_step_parameters(op)}")
            args = {k: v for k, v in step.items() if k in STEP_ARGS[op]}
            args, expect = substitute([args, step.get("expect", {})], available)
            check_operation(op, args, templates=True)
            if op == "open" and args.get("class_name") is not None and may_have_acted:
                if any(scenario_values.VARIABLE.search(args.get(key) or "") for key in ("menu_item", "kind")):
                    raise _refused("a class_name open after an acting step requires a known SysClassRunner menu")
            may_have_acted = may_have_acted or op not in ("state", "grid", "screenshot")
            _check_web_expect(expect, templates=True)
            _check_web_save(step.get("save", {}))
            if "note" in step:
                _step_text(step["note"], "note", empty=True)
            # Saved page data is not known yet; preserve its placeholder for shape checks.
            available.update({name: "${" + name + "}" for name in step.get("save", {})})
        except D365WebError as error:
            raise D365WebError(error.code, f"step {index}: {error.message}", status=error.status) from None


def same_value(expected: Any, actual: str, *, numeric: bool = False) -> bool:
    a, b = str(expected).strip(), str(actual).strip()
    if a.lower() == b.lower():
        return True
    if not numeric and type(expected) not in (int, float):
        return False
    x, y = _number(a), _number(b)
    return x is not None and y is not None and x == y


def _field_value(state: dict[str, Any], name: str) -> str | None:
    """A field by control name or label, editable or read-only."""
    for group in ("fields", "readonly"):
        if name in state.get(group, {}):
            return state[group][name]
    folded = name.strip().casefold()
    labels = state.get("labels") or {}
    query = [f["name"] for f in state.get("query_fields", [])
             if folded in (f["label"].casefold(), f.get("selector", "").casefold())]
    if query:
        if len(query) != 1:
            return None
        fields = {**state.get("fields", {}), **state.get("readonly", {})}
        if any(key != query[0] and key in fields and label.strip().casefold() == folded
               for key, label in labels.items()):
            return None
        return fields.get(query[0])
    for key, label in labels.items():
        if label.strip().casefold() == folded:
            for group in ("fields", "readonly"):
                if key in state.get(group, {}):
                    return state[group][key]
    return None


def _grid_rows(state: dict[str, Any], grid_name: str | None) -> tuple[list[dict], list[dict]] | None:
    grids = state.get("grids") or []
    grid = next((g for g in grids if g.get("name") == grid_name), None) if grid_name else (grids[0] if grids else None)
    if grid is None:
        return None
    return grid.get("columns", []), grid.get("rows", [])


def _row_matches(columns: list[dict], row: dict, match: dict[str, Any], numeric: tuple | list = ()) -> bool:
    for column, wanted in match.items():
        index = next((i for i, c in enumerate(columns)
                      if c.get("name") == column or (c.get("label") or "").lower() == column.lower()), None)
        if index is None or index >= len(row["values"]) or not same_value(
                wanted, row["values"][index], numeric=columns[index].get("name") in numeric):
            return False
    return True


def check_expectation(state: dict[str, Any], expect: dict[str, Any]) -> list[str]:
    misses: list[str] = []
    for key in ("scope", "form"):
        if key in expect and str(state.get(key, "")) != str(expect[key]):
            misses.append(f"{key}: expected {expect[key]!r}, got {state.get(key, '')!r}")
    if "caption" in expect and str(expect["caption"]).lower() not in str(state.get("caption", "")).lower():
        misses.append(f"caption: expected to contain {expect['caption']!r}, got {state.get('caption', '')!r}")
    for name, wanted in (expect.get("fields") or {}).items():
        actual = _field_value(state, name)
        if actual is None:
            misses.append(f"field {name}: not on the page")
        elif not same_value(wanted, actual, numeric=name in state.get("numeric_fields", ())):
            misses.append(f"field {name}: expected {wanted!r}, got {actual!r}")
    for name in expect.get("editable") or []:
        if name not in (state.get("fields") or {}):
            where = "read-only" if name in (state.get("readonly") or {}) else "not on the page"
            misses.append(f"editable: {name} is {where}")
    new = state.get("new_messages") or []
    if "message" in expect:
        texts = [m["text"] for m in new] or [m["text"] for m in state.get("messages") or []]
        if not any(str(expect["message"]).lower() in t.lower() for t in texts):
            misses.append(f"message: none contains {expect['message']!r} (got {texts[:3]})")
    if expect.get("no_errors"):
        bad = [m["text"] for m in new if m["severity"] in ("error", "warning")]
        if bad:
            misses.append(f"no_errors: {bad[:3]}")
    for key, group in (("enabled", "buttons"), ("disabled", "disabled")):
        names = set(state.get(group) or []) | set(state.get("menu") or [])
        for name in expect.get(key) or []:
            labels = {v.lower(): k for k, v in (state.get("labels") or {}).items()}
            if name not in names and labels.get(name.lower()) not in names:
                misses.append(f"{key}: {name!r} is not {key}")
    if "grid" in expect:
        spec = expect["grid"] or {}
        found = _grid_rows(state, spec.get("name"))
        if found is None:
            misses.append(f"grid {spec.get('name') or '(first)'}: not on the page")
        else:
            columns, rows = found
            if "rows" in spec and len(rows) != int(spec["rows"]):
                misses.append(f"grid rows: expected {spec['rows']}, got {len(rows)}")
            if spec.get("contains") and not any(
                    _row_matches(columns, r, spec["contains"], state.get("numeric_columns", ())) for r in rows):
                misses.append(f"grid: no row with {spec['contains']}")
    return misses


def _expected_set_refusal(state: dict[str, Any], values: Any, wanted: str) -> dict[str, Any] | None:
    """Match only a fresh validation notice paired with a rejected write on this field."""
    evidence = state.get("refusal_evidence") or {}
    applied = state.get("applied") or []
    stopped = state.get("stopped_at")
    if (state.get("idle") is False or state.get("stop_reason") not in ("validation", "dialog")
            or state.get("browser_dialogs_accepted") or state.get("browser_dialogs_dismissed")
            or stopped != evidence.get("field") or stopped not in dict(normalize_values(values))
            or not applied or applied[-1].get("field") != stopped
            or not (applied[-1].get("differs") or applied[-1].get("invalid"))
            or applied[-1].get("unverified") or applied[-1].get("now") in (None, MASK)):
        return None
    dialog = evidence.get("dialog")
    if state["stop_reason"] == "dialog" and (
            not dialog or state.get("scope") != dialog["scope"] or state.get("form") != dialog["form"]):
        return None
    new = [m for m in state.get("new_messages", []) if m["severity"] in ("warning", "error")]
    observed = [*evidence.get("messages", []), *([dialog["message"]] if dialog else [])]
    messages = list({(m["severity"], m["text"]): m for m in observed + new}.values())
    if not observed or any(wanted.casefold() not in m["text"].casefold() for m in messages):
        return None
    return {"field": stopped, "messages": messages,
            **({"dialog": {k: dialog[k] for k in ("scope", "form")}} if dialog else {})}


def extract_variable(state: dict[str, Any], spec: Any) -> str | None:
    """save spec: "caption" | "field:NAME" | "message" | "grid:COLUMN" or {"from": ..., "regex": ..., "row": n}."""
    if isinstance(spec, str):
        spec = {"from": spec}
    source, pattern = str(spec.get("from", "")), spec.get("regex")
    text: str | None = None
    if source == "caption":
        text = state.get("caption")
    elif source.startswith("field:"):
        text = _field_value(state, source[6:])
    elif source == "message":
        text = "\n".join(m["text"] for m in (state.get("new_messages") or state.get("messages") or []))
    elif source.startswith("grid:"):
        for grid in state.get("grids") or []:
            if spec.get("grid") and grid.get("name") != spec["grid"]:
                continue
            columns, rows = grid.get("columns", []), grid.get("rows", [])
            index = next((i for i, c in enumerate(columns) if c.get("name") == source[5:]
                          or (c.get("label") or "").lower() == source[5:].lower()), None)
            if index is None:
                continue
            row = int(spec.get("row", 0))
            if 0 <= row < len(rows) and index < len(rows[row]["values"]):
                text = rows[row]["values"][index]
            break
    if text is None:
        return None
    if pattern:
        match = re.search(pattern, text)
        if not match:
            return None
        return match.group(1) if match.groups() else match.group(0)
    return text


def as_bool(value: str, *, acted: bool = False) -> bool:
    word = str(value).strip().lower()
    if word in TRUE_WORDS:
        return True
    if word in FALSE_WORDS:
        return False
    raise D365WebError("invalid_request", f"checkbox value must be yes/no, got {value!r}", status="failed" if acted else "refused")


def context_moves(before: Any, after: Any) -> list[str] | None:
    """What moved between two page contexts (the page library's `context`): form (the visible forms),
    dialog (the one in front), record (caption or a grid's active row), pane (action tab, menu, FastTabs,
    selected tabs), fields (values or read-only state in the scope). None: a context was unreadable,
    so nothing can be said either way."""
    if not isinstance(before, dict) or not isinstance(after, dict) or "error" in before or "error" in after:
        return None
    moved = ["form"] if before.get("forms") != after.get("forms") else []
    return moved + [key for key in ("dialog", "record", "pane", "fields") if before.get(key) != after.get(key)]


UNCHANGED_NOTE = ("nothing visible moved (form, dialog, active record, pane, fields, messages, address): D365 "
                  "may have done nothing, or work that shows nowhere here; inspect (web_state) before "
                  "pressing again: a business action is never retried for you")


BROWSER = "browser"  # WebClient's one run key: one browser, one step at a time


def _busy(run: Run) -> D365WebError:
    if not run.future.done():
        return D365WebError("busy", f"{run.label} is still running; call web_wait first", status='refused')
    return D365WebError("busy", f"{run.label} has finished and its result has not been collected; "
                                "call web_wait for it first", status='refused')


@dataclass
class WebClient:
    config: Config
    browser_factory: Callable[[Config], Browser] | None = None
    budget: float = 25.0
    state_dir: Path | None = None
    browser: Browser | None = field(default=None, init=False)
    page: Page | None = field(default=None, init=False)
    _activity: BrowserActivity | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="d365web")
        self.runs = Runs(self.executor)  # one key: the browser (collect: answered once, by its collector)
        self.last_used = time.monotonic()
        self.action_log: D365WebCallLog | None = None
        self._lane_label: LaneLabel | None = None  # owned by runs.lock
        self._overlay_visible = False
        self._action_history: deque[str] = deque(maxlen=5)
        self.js_dialogs: list[str] = []
        self.js_dialogs_dismissed: list[str] = []  # confirm/prompt dialogs cancelled during the step
        self.dismissed: list[str] = []  # teaching tips acknowledged during the current step (see _uncover)
        self.keep_open: Callable[[], bool] | None = None  # true: the idle close waits (another owner's tabs)
        self._acted = False  # owned by the single browser executor, reset for each admitted operation
        self.stop = threading.Event()
        self.reaper = threading.Thread(target=self._reap_idle, name="d365web-idle", daemon=True)
        self.reaper.start()

    # --- the worker -------------------------------------------------------------------------------
    def call(self, label: str, fn: Callable[[], Any], budget: float | None = None, owner: Any = None,
             receipt: ScenarioReceipt | None = None) -> Any:
        """Run fn on the worker; wait up to budget, else StillRunning. Refused (busy) while an earlier
        step is open: still running, or finished and not collected by web_wait (collect.Runs).
        `owner` stays with the run (form mode: the worker whose step it is)."""
        context = self._log_context() or CallContext()
        activity = BrowserActivity(context, self.config.show_actions, label)
        def admit() -> None:
            current = self._lane_label
            if current is not None and current.expires > time.monotonic():
                context.actor = current.text
                activity.mode = current.mode or activity.mode
            if receipt is not None:
                context.run_id = receipt.run_id
        run = self.runs.start(BROWSER, label, self._guarded, fn, activity, refuse=_busy, owner=owner,
                              admit=admit, receipt=receipt, context=context)
        return self._collect(run, budget if budget is not None else self.budget)

    def wait(self, seconds: float | None = None, *, authorize: Callable[[str], None] | None = None) -> Any:
        """The open step's result (waits up to seconds), or the current state when nothing is open."""
        run = self.runs.get(BROWSER)
        if run is None:
            return self.call("web_wait", lambda: self._settle_and_state(), seconds)
        if authorize is not None:
            authorize(run.label)
        request = self._log_context()
        if request is not None and isinstance(run.context, CallContext):
            request.actor, request.run_id, request.call_id = run.context.actor, run.context.run_id, run.context.call_id
        return self._collect(run, seconds if seconds is not None else self.budget)

    def _log_context(self) -> CallContext | None:
        return self.action_log.request.get() if self.action_log is not None else None

    def _collect(self, run: Run, budget: float | None) -> Any:
        try:
            return self.runs.collect(BROWSER, run, budget)
        except D365WebError as error:
            if run.receipt is None:
                raise
            raise D365WebError(error.code, error.message, status=error.status,
                               **{**error.details, **run.receipt.identity()}) from None
        finally:
            self.last_used = time.monotonic()

    def _guarded(self, fn: Callable[[], Any], activity: BrowserActivity | None = None) -> Any:
        self._acted = False
        self._activity = activity
        if activity is not None:
            activity.started = time.monotonic()
        try:
            if activity is not None and activity.mode == "off" and self._overlay_visible:
                if self.page is not None:
                    self._draw_action("clear")
                self._overlay_visible = False
                self._action_history.clear()
            result = fn()
            self._complete_activity(self._observed_outcome(result), result.get("error") if isinstance(result, dict) else None)
            return result
        except D365WebError as error:
            self._complete_activity(error.status, error.code)
            raise
        except BrowserError as error:
            if self.browser is not None and self.browser.conn.closed:
                self.browser, self.page = None, None
            status = "refused" if error.before_action and self._status() == "refused" else "failed"
            self._complete_activity(status, "browser")
            code = error.code if error.code in ("unexpected_page", "close_unverified") else "browser"
            raise D365WebError(code, error.message, browser_code=error.code, status=status) from None
        finally:
            self._activity = None
            self.last_used = time.monotonic()

    def _complete_activity(self, outcome: str, code: str | None = None) -> None:
        activity = self._activity
        if activity is None:
            return
        self._finish_preview("failed" if outcome == "refused" else outcome)
        if activity.targets:
            self._record_activity(activity.tool.removeprefix("web_"), outcome, code)

    def _record_activity(self, op: str, outcome: str, code: str | None = None) -> None:
        if self._activity is not None and self.action_log is not None:
            self.action_log.record_action(self._activity, op, outcome, code)

    @staticmethod
    def _observed_outcome(result: Any) -> str:
        if not isinstance(result, dict):
            return "completed"
        if result.get("error") or result.get("ok") is False or result.get("dialog_severity") == "error" or any(
                message.get("severity") == "error" for message in result.get("new_messages", [])):
            return "failed"
        action = result.get("record_action")
        unverified_save = (isinstance(action, dict) and action.get("action") == "save"
                           and action.get("verified") is False)
        if (unverified_save or result.get("mismatch") or result.get("unchanged")
                or result.get("differs") or result.get("idle") is False):
            return "unverified"
        return "completed"

    def _status(self) -> Literal["refused", "failed"]:
        """The raising site asks whether this operation has already attempted an action."""
        return "failed" if getattr(self, "_acted", False) else "refused"

    def _action(self, send: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        # Mark before dispatch: a lost reply cannot prove the action did not happen.
        previous = getattr(self, "_acted", False)
        self._acted = True
        try:
            return send(*args, **kwargs)
        except BrowserError as error:
            if error.before_action:
                self._acted = previous  # earlier input in this operation still counts
            raise

    def _model_js(self, op: str, *args: Any) -> Any:
        result = self._js(op, *args)
        # The page-side model reports what it did. Fallback/no_option/acted:none
        # are pre-action answers; loading means a model request was dispatched.
        if isinstance(result, dict) and (result.get("acted") not in (None, "", "none")
                                         or result.get("loading")):
            self._acted = True
        return result

    def _scroll_grid(self, grid: str, direction: str) -> Any:
        result = self._js("gridScroll", grid, direction)
        if isinstance(result, dict) and result.get("after", 0) != result.get("before", 0):
            self._acted = True
        return result

    def _reap_idle(self) -> None:
        while not self.stop.wait(30.0):
            idle = time.monotonic() - self.last_used
            if self.browser is not None and idle > self.config.idle_minutes * 60:
                run = self.runs.get(BROWSER)
                if run is None or run.future.done():
                    self.executor.submit(self._close_idle)

    def shutdown(self) -> None:
        self.stop.set()
        self.executor.submit(self._close_browser).result(timeout=30)
        self.executor.shutdown(wait=False)

    # --- browser lifetime (worker thread only) ----------------------------------------------------
    def _connect(self) -> Browser:
        if self.browser_factory is not None:
            return self.browser_factory(self.config)
        profile = self.config.profile_dir()
        ports = [self.config.debug_port] if self.config.debug_port else []
        try:
            ports.append(int((profile / "DevToolsActivePort").read_text(encoding="utf-8").split()[0]))
        except (OSError, ValueError, IndexError):
            pass
        for port in ports:
            try:
                return Browser.attach(port, profile)
            except BrowserError as error:
                if error.code == "foreign" and port == self.config.debug_port:
                    # launching on that port would end up talking to the same foreign Edge
                    raise D365WebError("browser", f"another Edge (another profile) uses debugging port {port}; "
                                       "close it or configure another debug_port", status=self._status()) from None
                continue
            except (OSError, ValueError, KeyError):
                continue
        return self._action(Browser.launch, profile, headless=self.config.headless, edge=self.config.edge,
                              port=self.config.debug_port)

    def _ensure(self) -> Page:
        if self.browser is None or self.browser.conn.closed:
            self.browser, self.page = self._connect(), None
        if self.page is None:
            targets = self.browser.conn.send("Target.getTargets")["targetInfos"]
            pages = [t for t in targets if t["type"] == "page" and not t.get("url", "").startswith(("edge://", "devtools://", "chrome://"))
                     and "WHSWorkExecute" not in t.get("url", "")]  # the form tabs belong to d365whsapp (D38)
            # an attached headed Edge may hold other tabs: prefer the one on this D365
            ours = [t for t in pages if same_origin(t.get("url", ""), self.config.url)]
            blank = [t for t in pages if t.get("url") == "about:blank"]
            chosen = (ours or blank)[:1]
            self.page = Page(self.browser.conn, chosen[0]["targetId"]) if chosen else self._action(self.browser.new_page)
        self.page.input_site = self.config.url
        return self.page

    def _close_idle(self) -> None:
        """The idle close: never while a form holds unsaved changes (they would be lost without a word).
        An unreadable form is checked again on the next idle interval."""
        if self.browser is None or time.monotonic() - self.last_used <= self.config.idle_minutes * 60:
            return
        if self.keep_open is not None and not self.browser.conn.closed and self.keep_open():
            self.last_used = time.monotonic()  # a tab holds a logged-in session (d365whsapp form mode)
            return
        if self.page is not None and not self.browser.conn.closed:
            try:
                unsaved = d365web_model.unsaved_forms(lambda op, *a: self._evaluate_lib(op, *a), strict=True)
            except Exception:  # noqa: BLE001 -- unreadable: as below
                unsaved = None
            if unsaved is None or unsaved:
                self.last_used = time.monotonic()  # look again in idle_minutes
                return
        self._close_browser()

    def _close_browser(self) -> dict[str, Any]:
        browser = self.browser
        if browser is None:
            return {"closed": False, "reason": "no browser"}
        # the profile is d365web's own: an Edge attached on it (left from an earlier start) is closed too
        self._action(browser.close)
        self.browser, self.page = None, None
        return {"closed": True}

    # --- page helpers (worker thread only) --------------------------------------------------------
    def _js(self, op: str, *args: Any) -> Any:
        page = self._ensure()
        if op.startswith("model:"):  # the model backend's library (d365web_model); same route to the page
            return page.evaluate(f"({d365web_model.MODEL_LIB})({json.dumps(op[6:])}, {json.dumps(list(args))})")
        if op == "locate" and self._observing():
            args = (*args, *([False] * (4 - len(args))), True)
        return page.evaluate(f"({LIB})({json.dumps(op)}, {json.dumps(list(args))}, {json.dumps(SECRET_NAME_PATTERN)})")

    def _evaluate_lib(self, op: str, *args: Any) -> Any:
        """_js on the current page only: never launches or attaches a browser (the idle close asks)."""
        if self.page is None:
            raise BrowserError("no_page", "no page")
        library = d365web_model.MODEL_LIB if op.startswith("model:") else LIB
        name = op[6:] if op.startswith("model:") else op
        extra = "" if op.startswith("model:") else f", {json.dumps(SECRET_NAME_PATTERN)}"
        return self.page.evaluate(f"({library})({json.dumps(name)}, {json.dumps(list(args))}{extra})")

    def _action_overlay(self, op: str, *args: Any, await_promise: bool = False) -> Any:
        if self.page is None:
            return None
        expression = f"({OVERLAY_LIB})({json.dumps(op)}, {json.dumps(args)}, {json.dumps(self.config.url)})"
        return self.page.evaluate(expression, await_promise=await_promise)

    def _draw_action(self, op: str, *args: Any) -> Any:
        # The display observes the operation. A rendering failure does not alter its result.
        try:
            return self._action_overlay(op, *args)
        except BrowserError:
            return None

    def _observing(self) -> bool:
        activity = self._activity
        return activity is not None and (activity.mode != "off" or self.action_log is not None)

    def _preview_control(self, verb: str, name: str, found: dict[str, Any] | None,
                         where: tuple[Any, ...] | None = None, value: str | None = None) -> None:
        activity = self._activity
        if activity is None or not self._observing():
            return
        control = str(found.get("control") or name) if found else name
        label = str(found.get("label") or control) if found else control
        details = {key: found[key] for key in ("form", "grid", "row") if found is not None and key in found}
        if found is not None:
            details.update(control=bounded_text(control, 100), label=bounded_text(label, 80))
        elif value is None:
            details["label"] = bounded_text(name, 80)
        safe = None if value is None else display_value(value, name + " " + control,
                                                       password=found is None or bool(found.get("password")))
        if safe is not None:
            details["value"] = safe
        if self.action_log is not None and len(activity.targets) < 80:
            activity.targets.append({"action": verb, **details})
        if activity.mode == "off":
            return

        frame = self._action_frame(found) if activity.mode == "full" else None
        separator = " = " if verb == "set" else " → "
        caption = f"{verb.capitalize()} {bounded_text(label, 72)}" + (separator + safe if safe is not None else "")
        payload = self._overlay_context(activity)
        framed = self._draw_action("start", payload, caption, frame, list(self._action_history))
        self._action_history.append(caption)
        activity.shown = True
        activity.frame = frame
        self._overlay_visible = self._overlay_visible or framed is not None
        # A recycled grid cell needs a stable record binding before we introduce a pause.
        if framed and found and where:
            self._pause_before_dispatch(frame, found, where)

    def _pause_before_dispatch(self, frame: dict[str, Any] | None, found: dict[str, Any],
                               where: tuple[Any, ...]) -> None:
        dwell = self.config.show_actions_dwell_ms
        if not dwell or (found.get("in_row") and not (found.get("row_binding") or found.get("recid")
                                                      or found.get("row_signature"))):
            return
        time.sleep(dwell / 1000)
        current = self._js(*where)
        identity = ("control", "scope", "form", "x", "y", "row_binding", "readonly",
                    "grid_id", "row", "key", "recid", "tracking", "row_signature", "id")
        if (not isinstance(current, dict) or current.get("error") or current.get("covered")
                or current.get("enabled") is False or self._draw_action("sameTarget", frame) is False
                or any(key in found and found[key] != current.get(key) for key in identity)):
            target = found.get("control") or found.get("label") or found.get("grid") or "Target"
            raise D365WebError("conflict", f"{target!r} changed during the action preview", status=self._status())

    def _preview_lookup_row(self, target: dict[str, Any], pick: str) -> None:
        activity = self._activity
        if not self._observing() or activity is None:
            return
        if activity.targets:
            activity.targets[-1].update({k: target[k] for k in ("grid", "row") if k in target})
        if activity.mode == "full":
            activity.frame = self._action_frame({**target, "kind": "row"})
            if self._draw_action("retarget", activity.frame):
                self._pause_before_dispatch(activity.frame, {**target, "in_row": True},
                                            ("row", "", 0, {"*": pick}))

    @staticmethod
    def _action_frame(found: dict[str, Any] | None) -> dict[str, Any] | None:
        if found is None or "x" not in found or "y" not in found:
            return None
        return {key: found[key] for key in ("x", "y", "control", "kind", "id") if key in found}

    def _overlay_context(self, activity: BrowserActivity) -> dict[str, Any]:
        progress = f"Step {activity.step}/{activity.total}" if activity.step is not None else ""
        return {"lane": self.config.show_actions_lane or self.config.profile, "actor": activity.context.actor,
                "progress": progress, "note": activity.note, "idleSeconds": self.config.show_actions_idle_minutes * 60}

    def _finish_preview(self, outcome: str) -> None:
        activity = self._activity
        if activity is None or not activity.shown:
            return
        result, description = {
            "completed": ("ok", "Completed"), "unverified": ("unverified", "Unverified"),
            "failed": ("failed", "Failed"),
        }[outcome]
        self._overlay_visible = self._draw_action("finish", self._overlay_context(activity), result, description,
                                                 activity.frame, list(self._action_history)) is not None

    def _accept_js_dialogs(self) -> None:
        page = self.page
        if page is None:
            return
        with page.events_lock:
            dialogs, page.dialogs = page.dialogs, []
        for dialog in dialogs:
            kind = dialog.get("type", "")
            # A confirm (or prompt) may approve something nobody asked for: cancel it (Wald, 2026-11-07).
            # An alert only informs; a leave-page question is answered yes, as web_open already refuses
            # while a form holds unsaved changes.
            accept = kind not in ("confirm", "prompt")
            (self.js_dialogs if accept else self.js_dialogs_dismissed).append(
                f"{kind}: {dialog.get('message', '')}"[:300])
            try:
                self._action(page.send, "Page.handleJavaScriptDialog", {"accept": accept})
            except BrowserError:
                pass

    def _wait_idle(self, timeout: float | None = None, *,
                   dialog_error: tuple[str, dict[str, Any]] | None = None) -> bool:
        deadline = time.monotonic() + (timeout if timeout is not None else self.config.step_timeout)
        calm: float | None = None
        while time.monotonic() < deadline:
            self._accept_js_dialogs()
            status = (self._js("status", self.config.url, True) if dialog_error
                      else self._js("status", self.config.url))
            if dialog_error and isinstance(status, dict):
                self._raise_dialog_error(dialog_error, status)
            if status == "signin":
                raise D365WebError("signin_required",
                                   "Run browser-signin.cmd d365web in the release folder; for a tunnel copy, sign in inside the Edge window this server opens.", status=self._status())
            if status == "outside":
                raise D365WebError("unexpected_page",
                                   "The controlled tab left the configured D365 site. Inspect the tab before retrying.",
                                   status=self._status())
            if status == "idle":
                calm = calm or time.monotonic()
                if time.monotonic() - calm >= SETTLE_SECONDS:
                    return True
            else:
                calm = None
            time.sleep(0.1)
        return False

    def _raise_dialog_error(self, error: tuple[str, dict[str, Any]], dialog: dict[str, Any]) -> NoReturn:
        code, details = error
        message = dialog["message"] or "D365 showed a foreground error dialog"
        raise D365WebError(code, message, status=self._status(), dialog_form=dialog["dialog_form"],
                           buttons=dialog["buttons"], **details)

    def browser_mode(self) -> dict[str, Any]:
        actual = self.browser.headless if self.browser is not None else None
        if actual is None:
            return {"browser_mode_unknown": True}
        if actual != self.config.headless:
            return {"browser_mode_mismatch": {
                "configured_headless": self.config.headless, "running_headless": actual,
                "hint": "Finish and collect the current operation, close the service browser, then relaunch.",
            }}
        return {}

    def _state(self, full: bool = False, max_rows: int = 20, idle: bool = True,
               *, format: str = "stable") -> dict[str, Any]:
        page = self._ensure()
        result: dict[str, Any] = {}
        result.update(self._js("state", full, max_rows, format))
        result.update(d365web_model.dirty_state(self._model_js))
        result.update(self.browser_mode())
        href = page.url()
        parts = urlsplit(href)
        query = parse_qs(parts.query)
        result["url"] = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        if query.get("cmp"):
            result["company"] = query["cmp"][0]
        if not idle:
            result["idle"] = False
            result["note"] = f"the client was still busy after {self.config.step_timeout:.0f} s; call web_wait"
        if self.js_dialogs:
            result["browser_dialogs_accepted"], self.js_dialogs = self.js_dialogs, []
        if self.js_dialogs_dismissed:
            result["browser_dialogs_dismissed"], self.js_dialogs_dismissed = self.js_dialogs_dismissed, []
        return result

    def _settle_and_state(self, **kwargs: Any) -> dict[str, Any]:
        self._ensure()
        return self._state(idle=self._wait_idle(), **kwargs)

    def _after_step(self, before: list[dict[str, Any]], *,
                    dialog_error: tuple[str, dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
        idle = self._wait_idle(dialog_error=dialog_error) if dialog_error else self._wait_idle()
        state = self._state(idle=idle)
        if dialog_error and state.get("dialog_severity") == "error":
            # The dialog can appear after the last idle poll, while reading state.
            status = self._js("status", self.config.url, True)
            if isinstance(status, dict):
                self._raise_dialog_error(dialog_error, status)
        seen = {(m["severity"], m["text"]) for m in before}
        new = [m for m in state.get("messages", []) if (m["severity"], m["text"]) not in seen]
        if new:  # each message once: messages keeps the older ones still shown
            state["new_messages"] = new
            state["messages"] = [m for m in state["messages"] if (m["severity"], m["text"]) in seen]
        state.update(extra)
        if state.get("idle") is False:
            state.update(ok=False, error="settle_timeout")
        if self.dismissed:
            state["dismissed"], self.dismissed = list(self.dismissed), []
        return state

    def _context(self) -> dict[str, Any]:
        """The page context a press or row selection may move (see context_moves), with the address."""
        found = self._js("context")
        if not isinstance(found, dict):
            return {"error": "unreadable"}
        return dict(found, url=self._ensure().url())

    def _report_moves(self, state: dict[str, Any], before: dict[str, Any]) -> None:
        """`changed` lists what moved since `before`; `unchanged: true` when nothing did (with a note).
        Not said while D365 is still busy, nor when a context could not be read."""
        if state.get("idle") is False:
            return
        after = self._context()
        moved = context_moves(before, after)
        if moved is None:
            return
        if before.get("url") != after.get("url"):
            moved.append("address")
        if state.get("new_messages"):
            moved.append("messages")
        if state.get("browser_dialogs_accepted") or state.get("browser_dialogs_dismissed"):
            moved.append("browser_dialog")
        if moved:
            state["changed"] = moved
        else:
            state["unchanged"] = True
            state["note"] = UNCHANGED_NOTE

    def _locate(self, name: str, nth: int, kind: str, explicit: bool = False) -> dict[str, Any]:
        found = self._js("locate", name, nth, kind, explicit)
        if found.get("error"):
            details = {k: v for k, v in found.items() if k != "error" and v not in (None, [], 0)}
            if found.get("reason") == "query_field":
                raise D365WebError("ambiguous", f"more than one field matches {name!r}; use a qualified query selector or "
                                   "the exact control name", status=self._status(), **details)
            if found.get("reason") == "tab_header_unavailable":
                raise D365WebError("ambiguous", f"no unique visible header for tab {name!r}; nothing was clicked", status=self._status(), **details)
            if found.get("error") == "row_changed":
                raise D365WebError("conflict", f"the grid row for {name!r} changed while positioning",
                                   status=self._status(), **details)
            hint = ""
            if found.get("hidden_matches"):
                hint = " (it exists but is hidden: open its action tab or FastTab first)"
            raise D365WebError("not_found", f"no visible {'field' if kind == 'field' else 'control'} {name!r}"
                               f"{f' #{nth}' if nth else ''} in the current {found.get('scope', 'page')}{hint}", status=self._status(), **details)
        if found.get("covered"):
            found = self._uncover(name, nth, kind, found, explicit)
        return found

    def _refuse_upload(self, found: dict[str, Any], name: str, applied: list[dict[str, Any]] | None = None) -> None:
        """A file upload control is not driven: its Browse opens the operating system's file picker, and which
        files of the server machine may be sent to D365 is not d365web's decision."""
        if found.get("upload"):
            raise D365WebError("unsupported", f"{name!r} belongs to the file upload control {found['upload']!r}: d365web "
                               "does not upload files (Browse opens the operating system's file picker); nothing "
                               "was pressed. Cancel the dialog, or upload the file by hand", upload=found["upload"],
                               status=self._status(), **({"applied": list(applied)} if applied is not None else {}))

    def _model_may_act(self, found: dict[str, Any]) -> bool:
        """The model backend acts on this control: not on a grid row other than the active one, whose
        viewmodel command D365 would apply to the active record (the input path clicks that row first)."""
        return self.config.backend == "model" and not (found.get("in_row") and not found.get("active_row"))

    def _uncover(self, name: str, nth: int, kind: str, found: dict[str, Any], explicit: bool = False) -> dict[str, Any]:
        """A click at the control's centre would land on something lying over it. D365's "What's new"
        teaching tips (qtip, e.g. "Save queries to these views" after a filter changed the view) are
        acknowledged with their own button and noted in the result (`dismissed`). For a read-only
        hover tip over a toolbar button, park the pointer and hit-test the button again."""
        cover = found["covered"]
        if cover.get("hover_tip") and kind == "any" and not found.get("in_row"):
            scope = self._js("scope")
            rest = self._js("restPoint")
            if not rest.get("error"):
                self._ensure().move(rest["x"], rest["y"])
                idle = self._wait_idle(timeout=min(self.config.step_timeout, 1.0))
                fresh = self._js("locate", name, nth, kind, explicit)
                if (idle and not fresh.get("error") and not fresh.get("covered")
                        and self._js("scope") == scope
                        and all(fresh.get(k) == found.get(k) for k in ("scope", "control", "role"))):
                    return fresh
                cover = fresh.get("covered") or cover
        elif cover.get("tip"):
            button = self._js("tipButton", cover["tip"])
            if not button.get("error"):
                page = self._ensure()
                self._action(page.click, button["x"], button["y"])
                self._wait_idle()
                self.dismissed.append(f"{button.get('text', '')} ({button.get('label', '')})".strip())
            found = self._js("locate", name, nth, kind, explicit)
            if found.get("error"):
                raise D365WebError("not_found", f"{name!r} is gone after dismissing a tip", status=self._status(), **found)
            if not found.get("covered"):
                return found
            cover = found["covered"]
        raise D365WebError("covered", f"{name!r} is covered by {cover.get('by')!r}"
                           f"{(': ' + cover['text']) if cover.get('text') else ''}; nothing was clicked",
                           covered=cover, status=self._status())

    # --- operations (worker thread only) ----------------------------------------------------------
    def _op_open(self, menu_item: str, company: str | None, kind: str | None, guard: bool = True,
                 *, class_name: str | None = None) -> dict[str, Any]:
        mi = f"{kind}:{menu_item}" if kind and kind != "display" else menu_item
        _check_open_class(mi, class_name)
        page = self._ensure()
        if not MENU_ITEM.fullmatch(mi):
            raise D365WebError("invalid_request", f"bad menu item {mi!r}", status=self._status())
        cmp = (company or self.config.company).lower()
        if cmp and not re.match(r"^[a-z0-9]{1,8}$", cmp):
            raise D365WebError("invalid_request", f"bad company {cmp!r}", status=self._status())
        query = f"cmp={quote(cmp)}&mi={quote(mi)}" if cmp else f"mi={quote(mi)}"  # no cmp: the user's default
        if class_name is not None:
            query += f"&cls={quote(class_name, safe='')}"
        dirty = d365web_model.dirty_state(self._model_js) if guard else {}
        if dirty.get("unsaved") and self._wait_idle(timeout=min(self.config.step_timeout, 1.2)):
            # Close/discard can settle its data sources shortly after the dialog disappears.
            dirty = d365web_model.dirty_state(self._model_js)
        if forms := dirty.get("unsaved"):
            summary = ", ".join(forms)
            sources = [name for form in dirty.get("dirty_forms", []) for name in form.get("datasources", [])]
            if sources:
                summary += " (datasources: " + ", ".join(dict.fromkeys(sources)) + ")"
            raise D365WebError("conflict", f"unsaved changes in {summary}. Inspect the pending edits on this lane "
                               "before opening another page.", **dirty, status=self._status())
        if dirty.get("unsaved_unknown"):
            raise D365WebError("unavailable", "cannot tell whether the page holds unsaved changes (D365 did not "
                               "answer); nothing was opened: check with web_state, then try again",
                               **dirty, status=self._status())
        self._js("markErrorBoxes")
        if self._observing():
            self._preview_control("open", mi, None)
        self._action(page.navigate, f"{self.config.url}/?{query}")
        time.sleep(0.5)
        return self._after_step([], dialog_error=("open_failed", {"menu_item": mi}))

    def _op_set(self, values: list[tuple[str, Any]], *, watch_refusal: bool = False) -> dict[str, Any]:
        """Set fields in order: each through the model where it can act, else by input; read back;
        stop when a write is interrupted or its result cannot be confirmed."""
        page = self._ensure()
        before = self._js("messages")
        start = self._js("scope")
        watch_validation = watch_refusal or any(m["severity"] in ("error", "warning") for m in before)
        applied: list[dict[str, Any]] = []
        for key, raw in values:
            name, nth = parse_field_key(key, acted=getattr(self, "_acted", False))
            explicit = field_key_explicit(key)
            value = "" if raw is None else str(raw)
            if not applied and isinstance(start, dict) and start.get("scope") == "lookup":
                start = self._resume_set_from_lookup(page, name, nth, explicit, before) or start
            found = self._writable(name, nth, explicit, applied)
            grid_check = found.get("check") and found.get("in_row")
            want = as_bool(value, acted=getattr(self, "_acted", False)) if grid_check else None
            resolved = (not found.get("in_row") or bool(found.get("row_binding"))) and (
                not grid_check or isinstance(found.get("check_state"), bool))
            via, raw_value, option_value = None, False, None
            if self._observing():
                self._preview_control("set", name, found, ("locate", name, nth, "field", explicit), value)
            watch = watch_validation and self._js("setWatch", "start", name, nth, explicit) is True
            try:
                if resolved and (not grid_check or found["check_state"] != want):
                    segmented = found.get("role") == "SegmentedEntry"
                    if segmented:
                        original = found
                        self._focus_segmented_editor(page, name, nth, explicit, applied)
                        found = self._writable(name, nth, explicit, applied)
                        if any(found.get(key) != original.get(key) for key in ("control", "scope", "form", "row_binding")):
                            raise D365WebError("focus_unverified", f"segmented field {name!r} changed after focus",
                                               applied=list(applied), status=self._status())
                    via, raw_value, option_value = self._model_set(found, name, value, applied)
                    if via == "input":
                        if grid_check:
                            self._input_grid_checkbox(page, found, (name, nth, explicit), want, before, start)
                        else:
                            self._input_set(page, found, name, (nth, explicit), value, applied,
                                            already_focused=segmented)
                idle = self._wait_idle()
                reason = self._set_interruption(before, start)
            finally:
                observed = (self._js("setWatch", "finish") or {}) if watch else {}
            dialog = observed.get("dialog") if watch_refusal else None
            field = observed.get("field") or {}
            noticed = observed.get("messages") or []
            if dialog:
                reason = "dialog"
            kwargs = {"dialog_field": field or None} if dialog else {}
            line = self._readback(key, name, (nth, explicit), found, value, via, raw_value, option_value,
                                  readable=bool(resolved) and idle is not False and reason != "dialog", **kwargs)
            if field.get("invalid") or (not watch_refusal and observed.get("field_invalid")):
                line["invalid"] = True  # D365 can leave rejected text in a grid editor.
            now = line.get("now")
            # A matching editor change can survive a D365 redraw of a warning already on screen.
            # Keep genuine rejections, new messages and repeated errors on the stopping path.
            if (not watch_refusal and noticed and not reason and field
                    and not any(line.get(flag) for flag in ("differs", "unverified", "invalid"))
                    and isinstance(now, str) and isinstance(found.get("value"), str)
                    and now != found["value"] and now == field.get("value")):
                reissued = observed.get("reissued") or []
                noticed = [message for message in noticed if message["severity"] != "warning"
                           or message not in before or message in reissued]
            if not reason and (noticed or line.get("invalid")):
                reason = "validation"
            applied.append(line)
            incomplete = reason or line.get("differs") or line.get("unverified") or line.get("invalid")
            if self._observing():
                self._finish_preview("unverified" if incomplete else "completed")
            if incomplete:
                state = self._after_step(before, ok=False, applied=applied, stopped_at=key,
                                         stop_reason=reason or "unverified")
                if noticed:
                    new = state.get("new_messages", [])
                    state["new_messages"] = list({(m["severity"], m["text"]): m for m in new + noticed}.values())
                if watch_refusal and idle is not False and via and observed.get("field"):
                    state["refusal_evidence"] = {"field": key, "messages": noticed, "dialog": dialog}
                return state
        return self._after_step(before, applied=applied)

    def _resume_set_from_lookup(self, page: Page, name: str, nth: int, explicit: bool,
                                before: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Cancel a lookup we opened when the requested field belongs to its opener."""
        tracked = self._js("lookupResume", False, name, nth, explicit)
        if not tracked:
            return None
        self._action(page.key, "Escape")
        idle = self._wait_idle()
        restored = self._js("lookupResume", True, name, nth, explicit)
        reason = self._set_interruption(before, restored) if restored else "scope_changed"
        if idle is False or not restored or reason:
            raise D365WebError("lookup_close_unverified", f"could not verify lookup closure and the original target "
                               f"for {name!r}; inspect web_state before retrying", status=self._status(),
                               lookup=tracked["lookup"], reason=reason or "busy")
        self.dismissed.append(f"Lookup {tracked['lookup']}")
        return restored

    def _writable(self, name: str, nth: int, explicit: bool, applied: list[dict[str, Any]]) -> dict[str, Any]:
        """The field, once it is writable: an earlier field may enable it (READONLY_GRACE)."""
        found = self._locate(name, nth, "field", explicit)
        self._refuse_upload(found, name, applied)
        if found.get("role") == "ReferenceGroup":
            parts = found.get("parts") or []
            raise D365WebError("unsupported", f"{name!r} is a reference group: set its field "
                               f"{' or '.join(repr(p) for p in parts) or '(see web_state fields)'} instead; nothing was "
                               "typed (a click on the group can open the referenced record)", parts=parts,
                               applied=list(applied), status=self._status())
        deadline = time.monotonic() + READONLY_GRACE
        while found.get("readonly") and time.monotonic() < deadline:  # enabled by an earlier field?
            time.sleep(0.25)
            found = self._locate(name, nth, "field", explicit)
        if found.get("readonly"):
            hint = " (a grid line other than the current one: select that line first, web_select_row)" \
                if found.get("in_row") and not found.get("active_row") else ""
            raise D365WebError("conflict", f"field {name!r} is read-only here{hint}", applied=list(applied), status=self._status())
        return found

    def _model_set(self, found: dict[str, Any], name: str, value: str,
                   applied: list[dict[str, Any]]) -> tuple[str, bool, str | None]:
        """Return the backend, ISO readback flag and resolved enum value for the model action."""
        if found.get("role") == "RadioButton" or found.get("grid_combo") or not self._model_may_act(found):
            return "input", False, None
        acted = d365web_model.set_value(self._model_js, found, value, as_bool(value, acted=getattr(self, "_acted", False)) if found.get("check") else None)
        if acted is None:
            return "input", False, None
        if acted.get("error") in ("no_option", "ambiguous_option"):
            ambiguous = acted["error"] == "ambiguous_option"
            raise D365WebError("ambiguous" if ambiguous else "not_found",
                               f"{name!r} has {'more than one' if ambiguous else 'no'} option matching {value!r}",
                               options=acted.get("options", []), applied=list(applied), status=self._status())
        return "model", bool(acted.get("raw")), acted.get("option_value")

    @staticmethod
    def _same_grid_field(found: dict[str, Any], now: dict[str, Any]) -> bool:
        return (bool(found.get("row_binding")) and found["row_binding"] == now.get("row_binding")
                and found.get("control") == now.get("control"))

    @classmethod
    def _same_checkbox_row(cls, found: dict[str, Any], now: dict[str, Any]) -> bool:
        return cls._same_grid_field(found, now) and isinstance(now.get("check_state"), bool)

    def _input_grid_checkbox(self, page: Page, found: dict[str, Any], target: tuple[str, int, bool],
                             want: bool, before: list[dict[str, Any]], start: Any) -> None:
        """Some D365 grid checkboxes use a click to focus. Press Space only in that same checkbox."""
        self._action(page.click, found["x"], found["y"])
        if self._wait_idle() is False or self._set_interruption(before, start):
            return
        name, nth, explicit = target
        now = self._js("locate", name, nth, "field", explicit)
        if (isinstance(now, dict) and self._same_checkbox_row(found, now)
                and now["check_state"] != want and now.get("active_row")
                and now.get("check_focused") and not now.get("readonly") and not now.get("covered")):
            self._action(page.key, "Space")

    def _focus_segmented_editor(self, page: Page, name: str, nth: int, explicit: bool,
                                applied: list[dict[str, Any]]) -> None:
        target = self._js("focusPlan", name, nth, explicit, None, 0, None)
        if issue := target.get("error"):
            raise D365WebError(issue, f"could not focus segmented field {name!r}: {target['what']}",
                               applied=list(applied), status=self._status())
        if not target["focused"]:
            self._action(page.click, target["x"], target["y"])
        if (self._wait_idle(timeout=min(self.config.step_timeout, 2.0)) is False
                or not self._js("focusReady", True).get("focused")):
            raise D365WebError("focus_unverified", f"segmented field {name!r} did not take editable focus",
                               applied=list(applied), status=self._status())

    def _input_set(self, page: Page, found: dict[str, Any], name: str, where: tuple[int, bool], value: str,
                   applied: list[dict[str, Any]], *, already_focused: bool = False) -> None:
        """The input path: a checkbox is clicked (twice at most), a combo picked from its list, any other
        field clicked, selected, typed and left with Tab."""
        nth, explicit = where
        if found.get("check"):
            if as_bool(value, acted=getattr(self, "_acted", False)) != (found.get("value") == "Yes"):
                self._action(page.click, found["x"], found["y"])
                self._wait_idle()
                again = self._js("locate", name, nth, "field", explicit)
                if not again.get("error") and (again.get("value") == "Yes") != as_bool(value, acted=getattr(self, "_acted", False)):
                    # the click was swallowed (a re-query, a popup): once more, through _locate's checks
                    again = self._locate(name, nth, "field", explicit)
                    if (again.get("value") == "Yes") != as_bool(value, acted=getattr(self, "_acted", False)):
                        self._action(page.click, again["x"], again["y"])
            return
        if found.get("role") == "RadioButton":
            option = self._js("radioOption", name, nth, explicit, value, found["radio_id"])
            if reason := option.get("error"):
                raise D365WebError(reason, f"{name!r}: could not select option {value!r} ({reason})",
                                   options=option.get("options", []), applied=list(applied), status=self._status())
            if not option["selected"]:
                self._action(page.click, option["x"], option["y"])
            return
        if binding := found.get("grid_combo"):
            self._pick_grid_combo(page, binding, name, value, applied)
            return
        if found.get("role") == "ComboBox":  # check the exact option even if the field shows that label
            self._pick_combo(page, found, name, value, applied)
            return
        if found.get("role") != "MultilineInput" and any(c in value for c in "\r\n\t"):
            # typed, a line break or tab is a key: Enter presses the default button, Tab moves on
            raise D365WebError("invalid_request", f"{name!r} is a one-line field: the value holds a line "
                               "break or tab; nothing was typed", applied=list(applied), status=self._status())
        if not already_focused:
            self._action(page.click, found["x"], found["y"])
            time.sleep(0.15)
            self._require_focus(found, name, applied, where)
        self._action(page.key, "Ctrl+a")
        if value:
            self._action(page.type_text, value)
        else:
            self._action(page.key, "Delete")
        self._action(page.key, "Tab")

    def _readback(self, key: str, name: str, where: tuple[int, bool], found: dict[str, Any], value: str,
                  via: str | None, raw_value: bool, option_value: str | None, *, readable: bool,
                  dialog_field: dict[str, Any] | None = None) -> dict[str, Any]:
        """Read the written control, preserving a mismatch or missing evidence in the applied line."""
        hidden = secret(name) or secret(found.get("control", ""), found.get("password", False))
        line = {"field": key, "value": MASK if hidden else value}
        if self.config.backend == "model" and via is not None:
            line["via"] = via  # which backend acted; input = the model could not act on this control
        now = self._js("locate", name, *where[:1], "field", where[1]) if readable else dialog_field
        if (readable and found.get("check") and found.get("in_row") and found["row_binding"].get("recid")
                and (not isinstance(now, dict) or not self._same_checkbox_row(found, now))):
            now = self._js("gridCheckboxRead", found["row_binding"], found["control"])
        if (not isinstance(now, dict) or now.get("error") or not isinstance(now.get("value"), str)
                or any(k in now and k in found and now[k] != found[k] for k in ("form", "scope", "control"))):
            line["unverified"] = True
            return line
        if found.get("in_row") and not self._same_grid_field(found, now):
            line["unverified"] = True
            return line
        if found.get("radio_id") and found["radio_id"] != now.get("radio_id"):
            line["unverified"] = True
            return line
        if found.get("grid_combo") and found["grid_combo"] != now.get("grid_combo"):
            line["unverified"] = True
            return line
        if found.get("check") and found.get("in_row"):
            if not self._same_checkbox_row(found, now):
                line["unverified"] = True
                return line
            line["now"] = MASK if hidden else ("Yes" if now["check_state"] else "No")
        else:
            line["now"] = MASK if hidden else now["value"]
        at = now if "x" in now and "y" in now else found
        position = (at["x"], at["y"], found.get("control", name))
        if hidden:
            # A password placeholder cannot tell whether a write took. D365's own empty flag can
            # confirm that it now holds a value, while a login response confirms the credential.
            state = self._js("model:secretState", *position) if via == "model" else None
            if isinstance(state, dict) and "empty" in state:
                line["differs" if state["empty"] == bool(value) else "confirmed"] = True
        elif found.get("check"):
            if (line["now"] == "Yes") != as_bool(value, acted=getattr(self, "_acted", False)):
                line["differs"] = True
        elif option_value is not None:
            raw = self._js("model:rawValue", *position) if readable else None
            if not isinstance(raw, dict) or not isinstance(raw.get("value"), str):
                line["unverified"] = True
            elif raw["value"] != option_value:
                line["differs"] = True
        elif found.get("role") in ("ComboBox", "RadioButton"):
            if line["now"].strip().lower() != value.strip().lower():
                line["differs"] = True
        elif value_differs(value, line["now"], found.get("role", "Input")):
            # An ISO date set through the model shows in the user's format: compare D365's own value.
            raw = self._js("model:rawValue", *position) if raw_value and readable else None
            if raw_value and not readable:
                line["unverified"] = True
            elif not (isinstance(raw, dict) and iso_matches(value, str(raw.get("value", "")))):
                line["differs"] = True  # D365 changed or silently dropped the value
        return line

    def _set_interruption(self, before: list[dict[str, Any]], start: Any) -> str | None:
        """Identify a new foreground dialog or validation message before setting another field."""
        scope = self._js("scope")
        if (isinstance(scope, dict) and isinstance(start, dict) and scope.get("scope") == "dialog"
                and (scope.get("scope"), scope.get("form")) != (start.get("scope"), start.get("form"))):
            return "dialog"
        if any(m["severity"] in ("error", "warning") and m not in before for m in self._js("messages")):
            return "validation"
        return None

    def _require_focus(self, found: dict[str, Any], name: str, applied: list[dict[str, Any]],
                       where: tuple[int, bool] = (0, False)) -> None:
        """Keys go wherever the focus is: type only into the clicked field (a grid row change, a popup
        that came up after the click can take it elsewhere)."""
        if found.get("in_row"):
            current = self._js("locate", name, where[0], "field", where[1])
            if (not isinstance(current, dict) or not self._same_grid_field(found, current)
                    or current.get("covered") or self._js("focusedAt", current["x"], current["y"]) is not True):
                raise D365WebError("focus_unverified", f"could not confirm keyboard focus on the original {name!r} row",
                                   applied=list(applied), status=self._status())
            return
        if self._js("focusedAt", found["x"], found["y"]) is not False:  # True, or a page that cannot say
            return
        self._wait_idle()
        # the click may have scrolled the grid or form: look at the field where it is now
        again = self._js("locate", name, where[0], "field", where[1])
        at = again if isinstance(again, dict) and "x" in again and "y" in again else found
        if self._js("focusedAt", at["x"], at["y"]) is not False:
            return
        raise D365WebError("conflict", f"{name!r} did not take the keyboard focus after the click; nothing was "
                           "typed (check web_state for a dialog or the active line)", applied=list(applied), status=self._status())

    def _wait_list(self, kind: str) -> bool:
        """Let a click open its list before considering a keyboard toggle."""
        for _ in range(4):
            if self._js("listOpen", kind) is True:
                return True
            time.sleep(0.05)
        return self._js("listOpen", kind) is True

    def _dismiss_list(self, page: Page, kind: str) -> bool:
        # Escape on a form can mean Back; only send it to an observed open list.
        if self._js("listOpen", kind) is not True:
            return False
        self._action(page.key, "Escape")
        return True

    def _pick_grid_combo(self, page: Page, binding: dict[str, Any], name: str, value: str,
                         applied: list[dict[str, Any]]) -> None:
        trigger = self._js("gridCombo", binding, None)
        if trigger.get("error"):
            raise D365WebError("combo_unverified", f"{name!r}: cannot open the bound grid combobox",
                               reason=trigger["error"], applied=list(applied), status=self._status())
        if not trigger.get("open"):
            self._action(page.click, trigger["x"], trigger["y"])
        option = self._js("gridCombo", binding, value)
        for _ in range(12):
            if option.get("error") not in ("list_unavailable", "list_position_pending"):
                break
            time.sleep(0.1)
            option = self._js("gridCombo", binding, value)
        if "active" in option:
            options, target = option["options"], option["target"]
            for _ in range(min(len(options) + 1, 101)):
                active = option["active"]
                if active == target:
                    self._action(page.key, "Enter")
                    return
                self._action(page.key, "ArrowDown" if active < target else "ArrowUp")
                for _ in range(5):
                    time.sleep(0.05)
                    option = self._js("gridCombo", binding, value)
                    if option.get("active") != active:
                        break
                if (option.get("active", -1) < 0 or option["active"] == active
                        or option.get("options") != options or option.get("target") != target):
                    break
            option = {"error": "highlight_unverified", "options": options}
        if issue := option.get("error"):
            current = self._js("gridCombo", binding, None)
            if current.get("open") and current.get("focused"):
                self._action(page.key, "Escape")
            code = issue if issue in ("not_found", "ambiguous", "covered") else "combo_unverified"
            raise D365WebError(code, f"{name!r}: could not select the exact option {value!r}",
                               reason=issue, options=option.get("options", []),
                               applied=list(applied), status=self._status())
        self._action(page.click, option["x"], option["y"])

    def _pick_combo(self, page: Page, found: dict[str, Any], name: str, value: str,
                    applied: list[dict[str, Any]]) -> None:
        self._action(page.click, found["x"], found["y"])
        time.sleep(0.15)
        if not self._wait_list("combo"):
            self._action(page.key, "Alt+ArrowDown")
        option: dict[str, Any] = {}
        for _ in range(12):
            time.sleep(0.25)
            option = self._js("comboOption", value)
            if not option.get("error") or option.get("options"):
                break
        if option.get("error"):
            self._dismiss_list(page, "combo")
            if option["error"] == "covered":  # scrolled to, but something else lies over it: click nothing
                raise D365WebError("covered", f"{name!r}: option {value!r} is covered in its list",
                                   applied=list(applied), status=self._status())
            ambiguous = option["error"] == "ambiguous"
            raise D365WebError("ambiguous" if ambiguous else "not_found",
                               f"{name!r} has {'more than one' if ambiguous else 'no'} option matching {value!r}",
                               options=option.get("options", []), applied=list(applied), status=self._status())
        if str(found.get("value", "")).strip().lower() == value.strip().lower():
            # Keep the current exact choice without re-running modified().
            self._dismiss_list(page, "combo")
            if self._wait_list("combo"):
                raise D365WebError("conflict", f"{name!r}: the option list stayed open",
                                   applied=list(applied), status=self._status())
        else:
            self._action(page.click, option["x"], option["y"])

    def _op_run_foreground(self, name: str, nth: int) -> dict[str, Any]:
        found = self._locate(name, nth, "any")
        control = found.get("control", name)
        origin = self._js("batchDialog", control)
        if not origin or found.get("enabled") is not True:
            raise _refused("foreground requires a Run dialog OK button and a named Batch processing toggle")
        current = origin
        if origin.get("tab"):
            result = self._op_press(origin["tab"], 0)
            current = self._js("batchDialog", control)
            if result.get("idle") is False:
                current = None
        identity = ("id", "form")
        if (not current or not current.get("field") or current.get("value") not in ("Yes", "No")
                or any(current[k] != origin[k] for k in identity)):
            raise D365WebError("batch_unverified", "could not read Batch processing in the same Run dialog",
                               status=self._status())
        if current["value"] == "Yes":
            result = self._op_set([(current["field"], "No")])
            after = self._js("batchDialog", control)
            if (result.get("stopped_at") or result.get("idle") is False or not after
                    or any(after.get(k) != current[k] for k in (*identity, "field")) or after.get("value") != "No"):
                raise D365WebError("batch_unverified", "Batch processing could not be confirmed as No; OK was not pressed",
                                   status=self._status())
        return dict(self._op_press(name, nth), foreground=True)

    def _op_press(self, name: str, nth: int, verify_save: dict[str, Any] | None = None,
                  *, allow_unverified: bool = False) -> dict[str, Any]:
        page = self._ensure()
        before = self._js("messages")
        found = self._locate(name, nth, "any")
        control = found.get("control", name)
        if allow_unverified and RECORD_BUTTONS.get(control) != "save":
            raise _refused("allow_unverified can only be used on the system Save button")
        if target := found.get("details_target"):
            if verify_save:
                raise _refused("verify_save can only be used on the system Save button")
            if self._observing():
                self._preview_control("press", name, found)
            return self._op_details(page, name, nth, found["control"], target, before)
        if found.get("role") in ("MessageDetailsLink", "ActionCenterTrigger"):
            if verify_save:
                raise _refused("verify_save can only be used on the system Save button")
            if self._observing():
                self._preview_control("press", name, found)
            return self._op_message_action(page, name, nth, found, before)
        self._refuse_upload(found, name)
        if found.get("enabled") is False:
            raise D365WebError("conflict", f"{name!r} is disabled", status=self._status())
        drop = found.get("role") == "DropDialogButton"
        action = RECORD_BUTTONS.get(control)
        if drop and action:
            raise D365WebError("conflict", f"ambiguous record and drop-dialog action for {control!r}",
                               status=self._status())
        grid = verify_save.get("grid", "") if verify_save else ""
        record = self._js("recordAction", grid) if action else None
        if verify_save and action != "save":
            raise _refused("verify_save can only be used on the system Save button")
        if control == "SystemDefinedCloseButton":
            if self._observing():
                self._preview_control("press", name, found)
            return self._op_system_close(page, name, nth, before)
        address = self._save_address(page.url(), record, verify_save) if verify_save else None
        details = self._check_save_details(record, verify_save) if verify_save and not grid else None
        expected = self._grid_save_values(record, verify_save) if verify_save and grid else None
        if verify_save and "view" in verify_save:
            verify_save = {**verify_save, "_view": self._check_save_view(record, verify_save["view"])}
        directive = None
        if action == "save" and verify_save is None and record.get("form") == DIRECTIVE_FORM:
            directive = self._directive_save_proof(page, record)
        context = self._context()  # dispatch and idle are not proof that anything happened: compare after
        if drop:
            trigger = found.get("drop_trigger")
            # The detached flyout may have moved while reading context. Revalidate the same hit point.
            found = self._js("locate", name, nth, "any", False)
            if (not trigger or found.get("drop_trigger") != trigger or found.get("drop_expanded") != "false"
                    or found.get("enabled") is not True or found.get("covered")):
                raise D365WebError("conflict", f"could not identify a closed drop-dialog trigger for {control!r}",
                                   status=self._status())
        # Open drop dialogs by one input gesture and verify the foreground before continuing.
        new_directive = (action == "new" and record.get("form") == DIRECTIVE_FORM
                         and self._js("directiveNew", "before"))
        ordinary = not (action or drop)
        if self._observing():
            self._preview_control("press", name, found, ("locate", name, nth, "any", False) if ordinary else None)
        pivot = found.get("vertical_pivot")
        state, extra = self._press_and_read(page, found, control, before, input_only=drop or bool(pivot),
                                            watch_error=ordinary)
        if pivot:
            state = self._verify_vertical_pivot(page, pivot, control, before, state, extra)
        if new_directive and state.get("idle") is not False:
            self._js("directiveNew", "after")
        if not action:
            self._report_moves(state, context)
            if drop:
                popup = self._js("dropDialog", found["drop_trigger"], control, found["drop_before"])
                if (not popup or not popup.get("form") or state.get("idle") is False
                        or state.get("dialog_severity") == "error"
                        or (popup["scope"], popup["form"]) != (state.get("scope"), state.get("form"))):
                    raise D365WebError("dialog_unverified",
                                       f"{control!r} was clicked; inspect the page before retrying the unverified open",
                                       status=self._status(), pressed=control, clicked=True,
                                       scope=state.get("scope"), form=state.get("form"))
                state["dialog_verified"] = True
                if state.pop("unchanged", None):
                    state.pop("note", None)
                changed = state.setdefault("changed", [])
                if "dialog" not in changed:
                    changed.append("dialog")
            return state
        after = self._js("recordAction", grid)
        outcome = self._record_effect(action, record, after, state, grid, details=details is not None)
        if outcome.get("reason") in ("new_row_unverified", "unsaved"):
            # Some list models update after the client first reports idle. Read once more, without pressing again.
            state = self._after_step(before, pressed=control, **extra)
            after = self._js("recordAction", grid)
            outcome = self._record_effect(action, record, after, state, grid, details=details is not None)
        self._report_moves(state, context)
        if action == "save":
            checked_buffer = False
            if address and verify_save:
                state = self._verify_save_outcome(state, outcome, address, record, after, verify_save, expected, details)
            elif directive and outcome.get("reason") == "unsaved":
                saved = self._record_grid(after, DIRECTIVE_GRID)
                draft = self._record_grid(record, DIRECTIVE_GRID)
                if (after.get("dirty_sources") == [DIRECTIVE_FORM] and saved and saved.get("recid")
                        and all(saved.get(k) == draft[k] for k in ("grid_id", "tracking"))):
                    route, verification, header = directive
                    inserted = draft.get("draft") is True and not draft.get("recid")
                    buffer = self._js("directiveRecords", inserted)
                    if buffer and buffer.get("tracking") == saved["tracking"]:
                        state = self._verify_save_outcome(state, outcome, route, record, after,
                                                          dict(verification, _directive=buffer), None, header)
                        checked_buffer = (outcome["verified"] and not outcome.get("verification_issue")
                                          and not state.get("new_messages")
                                          and self._js("directiveRecords", inserted) == buffer)
            state = self._settle_directive_save(state, outcome, record, after, grid, checked=checked_buffer)
            state = dict(state, pressed=control, **extra)
        state["record_action"] = outcome
        state["ok"] = outcome["verified"] or (
            action == "save" and verify_save is None and (
                outcome["effect"] == "accepted" or
                (allow_unverified and outcome.get("reason") in ("save_unconfirmed", "unsaved"))
            )
        )
        if outcome["effect"] in ("row_added", "accepted"):
            state.pop("unchanged", None)
            state.pop("note", None)
            movement = "record" if action == "new" else ("save" if outcome["verified"] else "edit_state")
            changed = state.setdefault("changed", [])
            if movement not in changed:
                changed.append(movement)
        return state

    def _directive_save_proof(
        self, page: Page, record: dict[str, Any],
    ) -> tuple[tuple[str, str], dict[str, Any], dict[str, Any]] | None:
        draft = self._record_grid(record, DIRECTIVE_GRID)
        if (not draft or not draft.get("tracking") or not draft.get("grid_id")
                or not (draft.get("draft") or draft.get("recid")) or record.get("dirty_sources") != [DIRECTIVE_FORM]):
            return None
        fields = [DIRECTIVE_TYPE]
        header = self._js("saveDetails", [DIRECTIVE_NAME], fields)
        if (not isinstance(header, dict) or header.get("form_id") != record.get("form_id")
                or header.get("source") != DIRECTIVE_FORM or header.get("route", {}).get("grid") != DIRECTIVE_GRID):
            return None
        values = header.get("values", {})
        name, work_type = values.get(DIRECTIVE_NAME), values.get(DIRECTIVE_TYPE)
        if not all(isinstance(value, str) and value.strip() and value != MASK for value in (name, work_type)):
            return None
        verify = {"match": {DIRECTIVE_NAME: name}, "fields": fields}
        try:
            address = self._save_address(page.url(), record, verify)
            if address[0].casefold() != DIRECTIVE_FORM.casefold():
                return None
            view = self._check_save_view(record, ["WorkTransType"])
        except D365WebError:
            return None
        return address, dict(verify, _view=view), header

    def _settle_directive_save(self, state: dict[str, Any], outcome: dict[str, Any], before: dict[str, Any],
                               after: dict[str, Any], grid: str, *, checked: bool = False) -> dict[str, Any]:
        # WHSLocDirTable.write sets LocDirQuery after the write returns. The
        # browser flags that datasource dirty even when there is no user edit.
        # Refresh after a clean Save or after matching the complete loaded header buffer
        # against a fresh view. Verifying a key and a subset of fields alone is insufficient.
        form = DIRECTIVE_FORM
        clean_before_save = outcome.get("reason") == "unsaved" and before.get("dirty") is False
        if (not (clean_before_save or checked)
                or after.get("form") != form or after.get("dirty_sources") != [form]
                or state.get("unsaved") != [form] or self._js("recordAction", grid) != after):
            return state
        try:
            refreshed = self._op_press("SystemDefinedRefreshButton", 0)
        except D365WebError as error:
            outcome["refresh_issue"] = error.code
            return state
        if (refreshed.get("idle") is False or refreshed.get("scope") != "form" or refreshed.get("form") != form
                or refreshed.get("unsaved") or refreshed.get("browser_dialogs_accepted")
                or refreshed.get("browser_dialogs_dismissed") or "record" in refreshed.get("changed", [])
                or any(m["severity"] in ("warning", "error") for m in refreshed.get("new_messages", []))):
            outcome["refresh_issue"] = "refresh_unverified"
        else:
            outcome.update(effect="accepted", refreshed=True)
            if checked:
                outcome.pop("form_dirty", None)
            else:
                outcome["reason"] = "fresh_read_required"
        for kind in ("messages", "new_messages"):
            if state.get(kind):
                refreshed[kind] = list({(m["severity"], m["text"]): m
                                        for m in (*state[kind], *refreshed.get(kind, []))}.values())
        return refreshed

    def _op_message_action(self, page: Page, name: str, nth: int, target: dict[str, Any],
                           before: list[dict[str, Any]]) -> dict[str, Any]:
        center = target["role"] == "ActionCenterTrigger"
        caption = "Action center" if center else "Message details"
        fresh = self._locate(name, nth, "any")
        identity = ("role", "scope", "form_id", "message_id", "trigger_id", "center_open")
        if any(fresh.get(key) != target.get(key) for key in (*identity, "message_menu")):
            raise D365WebError("conflict", f"the {caption} target changed before pressing", status=self._status())
        if fresh.get("message_menu"):
            self._action(page.key, "Escape")
            if not self._wait_idle():
                raise D365WebError("details_unverified", "D365 did not settle after dismissing the action menu",
                                   status=self._status())
            fresh = self._locate(name, nth, "any")
            if fresh.get("message_menu") or any(fresh.get(key) != target.get(key) for key in identity):
                raise D365WebError("conflict", "the menu or Message details target changed after Escape",
                                   status=self._status())
        self._action(page.click, fresh["x"], fresh["y"])
        state = self._after_step(before, pressed=target["control"])
        if center:
            verified = state.get("action_center", {}).get("open") is (not target["center_open"])
            result, code = "action_center_verified", "action_center_unverified"
        else:
            verified = bool(state.get("message_details"))
            result, code = "message_details_verified", "details_unverified"
        if state.get("idle") is False or not verified:
            raise D365WebError(code, f"D365 did not show the expected {caption} state",
                               status=self._status(), clicked=True)
        state[result] = True
        state["changed"] = ["pane"]
        if self.config.backend == "model":
            state["via"] = "input"
        return state

    def _op_details(self, page: Page, name: str, nth: int, control: str, target: dict[str, Any],
                    before: list[dict[str, Any]]) -> dict[str, Any]:
        reason = target.get("error")
        if reason == "covered":
            raise D365WebError("covered", f"the active record's Details link is covered", status=self._status())
        if reason:
            why = {
                "dirty": "the form has unsaved changes or its edit state is unknown",
                "record": "there is no verified active record in the list",
                "link": "the active record has no unique Details link",
            }[reason]
            raise D365WebError("conflict", f"cannot open {control!r}: {why}", status=self._status())

        keys = ("id", "panel_id", "grid_id", "form", "tracking", "recid")
        wanted = tuple(target[k] for k in keys)
        active = target["active"]
        context = self._context()
        fresh = self._js("locate", name, nth, "any", False).get("details_target", {})
        if (fresh.get("error") or tuple(fresh.get(k) for k in keys) != wanted
                or fresh.get("active") is not active or (active and not fresh.get("loaded"))):
            raise D365WebError("conflict", "the Details target changed before navigation", status=self._status())

        extra: dict[str, Any] = {}
        if not active:
            self._action(page.click, fresh["x"], fresh["y"])
            if self.config.backend == "model":
                extra["via"] = "input"
        state = self._after_step(before, pressed=control, **extra)
        observed = self._js("detailsView") or {}
        if (tuple(observed.get(k) for k in keys) != wanted or not observed.get("active")
                or not observed.get("loaded") or state.get("idle") is False
                or state.get("scope") != "form" or state.get("form") != target["form"]
                or state.get("browser_dialogs_dismissed") or state.get("browser_dialogs_accepted")):
            raise D365WebError("details_unverified", f"{control!r} could not be verified on the original record",
                               status=self._status(), clicked=not active, form=state.get("form"),
                               scope=state.get("scope"), buttons=state.get("buttons", []))
        self._report_moves(state, context)
        if not active:
            state.pop("unchanged", None)
            state.pop("note", None)
            changed = state.setdefault("changed", [])
            if "pane" not in changed:
                changed.append("pane")
        state["details_verified"] = True
        return state

    def _press_and_read(self, page: Page, found: dict[str, Any], control: str, before: list[dict[str, Any]],
                        *, input_only: bool, watch_error: bool = False) -> tuple[dict[str, Any], dict[str, str]]:
        origin = self._js("pressScope")
        center_before = self._js("actionCenterMessages") if origin else []
        if watch_error:
            self._js("markErrorBoxes")
        acted = d365web_model.press(self._model_js, found) if not input_only and self._model_may_act(found) else None
        if acted is None:
            self._action(page.click, found["x"], found["y"])
            time.sleep(0.2)
        extra = {"via": "model" if acted is not None else "input"} if self.config.backend == "model" else {}
        settle: dict[str, Any] = dict(extra)
        if watch_error:
            settle["dialog_error"] = ("press_failed", {"pressed": control, **extra})
        state = self._after_step(before, pressed=control, **settle)
        if origin and self._js("pressScopeClosed") is True:
            self._report_action_center(state, center_before)
        return state, extra

    def _verify_vertical_pivot(self, page: Page, pivot: dict[str, Any], control: str,
                               before: list[dict[str, Any]], state: dict[str, Any],
                               extra: dict[str, str]) -> dict[str, Any]:
        current = self._js("verticalPivot", pivot) if state.get("idle") is not False else None
        if current and not current["selected"] and current["focused"]:
            # Some vertical headers take focus on a click and activate on the keyboard.
            self._action(page.key, "Space")
            state = self._after_step(before, pressed=control, dialog_error=("press_failed", {"pressed": control, **extra}),
                                     **extra)
            current = self._js("verticalPivot", pivot) if state.get("idle") is not False else None
        if not current or not current["selected"]:
            raise D365WebError("tab_unverified", f"could not verify that {control!r} became the selected tab",
                               pressed=control, status=self._status())
        return state

    def _report_action_center(self, state: dict[str, Any], previous: list[dict[str, str]]) -> None:
        seen = {(m["id"], m["severity"], m["text"]) for m in previous}
        notices = [{"severity": m["severity"], "text": m["text"]} for m in self._js("actionCenterMessages")
                   if (m["id"], m["severity"], m["text"]) not in seen]
        if notices:
            for key in ("messages", "new_messages"):
                state[key] = list({(m["severity"], m["text"]): m for m in (*state.get(key, []), *notices)}.values())

    def _op_system_close(self, page: Page, name: str, nth: int, before: list[dict[str, Any]]) -> dict[str, Any]:
        """The system Back control must actually close the foreground form and reveal its parent."""
        control = "SystemDefinedCloseButton"
        navigation = self._js("navigation")
        front, parent = navigation.get("front"), navigation.get("parent")
        if not front or (not parent and not navigation.get("root")):
            raise D365WebError("conflict", "could not identify the foreground form and its return target",
                               status=self._status())
        context = self._context()
        found = self._locate(name, nth, "any")
        if (found.get("control") != control or found.get("close_owner") != front["id"]
                or found.get("enabled") is not True):
            raise D365WebError("conflict", "could not locate Back on the same foreground form", status=self._status())
        # Click once. D365's model Clicked can do nothing on nested forms.
        state, extra = self._press_and_read(page, found, control, before, input_only=True)
        # A delayed return may settle on a second observation. Never repeat the click.
        native_dialog = state.get("browser_dialogs_dismissed") or state.get("browser_dialogs_accepted")
        if (not native_dialog and state.get("scope") == front["scope"]
                and state.get("form") == front["form"] and state.get("idle") is not False):
            state = self._after_step(before, pressed=control, **extra)
            native_dialog = state.get("browser_dialogs_dismissed") or state.get("browser_dialogs_accepted")
        observed = self._js("navigation", front["id"])
        current = observed.get("front")
        details = {"clicked": True, "pressed": control, "scope": state.get("scope"),
                   "form": state.get("form"), "closed_from": front["form"]}
        if parent:
            details["expected_parent"] = parent["form"]
        if native_dialog or (state.get("scope") == "dialog" and current != front):
            raise D365WebError("close_interrupted", state.get("dialog_text") or "D365 opened a dialog during Back",
                               status=self._status(), buttons=state.get("buttons", []),
                               browser_dialogs=native_dialog or [], **details)
        opened, now = navigation.get("details") or {}, observed.get("details") or {}
        to_list = (current == front and opened.get("active") is True and now.get("list_active") is True
                   and self._same_detail_route(opened, now))
        returned = current == parent if parent else bool(
            current and current["scope"] == "form" and current["form"] == "DefaultDashboard")
        if ((not to_list and (not returned or observed.get("old_visible") is not False))
                or state.get("idle") is False
                or (state.get("scope"), state.get("form")) != (current["scope"], current["form"])):
            raise D365WebError("close_unverified", "Back was clicked without a confirmed return; inspect the page before retrying",
                               status=self._status(), **details)
        self._report_moves(state, context)
        if state.pop("unchanged", None):
            state.pop("note", None)
        changed = state.setdefault("changed", [])
        movement = "pane" if to_list else "form"
        if movement not in changed:
            changed.append(movement)
        state["close_verified"] = True
        if to_list:
            state["returned_to_list"] = True
        else:
            state["closed_form"] = front["form"]
        return state

    @staticmethod
    def _same_detail_route(before: dict[str, Any], after: dict[str, Any]) -> bool:
        return all(before.get(k) and before[k] == after.get(k) for k in ("id", "form", "grid_id", "panel_id"))

    @staticmethod
    def _record_grid(snapshot: dict[str, Any], name: str) -> dict[str, Any] | None:
        matches = [g for g in snapshot.get("grids", []) if g["grid"] == name]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _business_key_matches(columns: list[dict], values: list[str], match: dict[str, str]) -> bool:
        """Business keys use exact control names and text. Numeric equivalence can collapse distinct IDs."""
        for column, wanted in match.items():
            positions = [i for i, item in enumerate(columns) if item.get("name") == column]
            if len(positions) != 1 or positions[0] >= len(values):
                return False
            actual = values[positions[0]].strip()
            if actual == MASK or actual != wanted.strip():
                return False
        return True

    def _save_address(self, url: str, snapshot: dict[str, Any],
                      verify: dict[str, Any]) -> tuple[str, str]:
        parts = urlsplit(url)
        configured = urlsplit(self.config.url)
        query = parse_qs(parts.query, keep_blank_values=True)
        menu, company = query.get("mi", []), query.get("cmp", [])
        if ((parts.scheme, parts.netloc, parts.path.rstrip("/")) !=
                (configured.scheme, configured.netloc, configured.path.rstrip("/"))
                or set(query) != {"mi", "cmp"} or len(menu) != 1 or len(company) != 1
                or not re.fullmatch(r"[A-Za-z0-9_]{1,81}", menu[0])
                or not re.fullmatch(r"[A-Za-z0-9]{1,8}", company[0])
                or parts.fragment or snapshot.get("scope") != "form"):
            raise _refused("verify_save needs a form opened directly by its display menu item and company")
        if "grid" not in verify:
            return menu[0], company[0]
        self._check_active_save_grid(snapshot, verify)
        if parent := verify.get("parent"):
            self._check_active_save_grid(self._js("recordAction", parent["grid"]), parent, parent=True)
        return menu[0], company[0]

    def _active_save_grid_issue(self, snapshot: dict[str, Any], verify: dict[str, Any]) -> str | None:
        target = self._record_grid(snapshot, verify["grid"])
        if not target:
            return "grid_missing_or_ambiguous"
        if not target.get("tracking"):
            return "active_tracking_unavailable"
        if not self._business_key_matches(target.get("columns", []), target.get("values", []), verify["match"]):
            return "active_key_mismatch"
        return None

    def _check_active_save_grid(self, snapshot: dict[str, Any], verify: dict[str, Any], *, parent: bool = False) -> None:
        if reason := self._active_save_grid_issue(snapshot, verify):
            row = "parent row" if parent else "active edited row"
            raise D365WebError("conflict", f"verify_save could not verify the {row}; Save was not pressed",
                               status=self._status(), reason=reason, grid=verify["grid"])

    def _grid_save_values(self, snapshot: dict[str, Any], verify: dict[str, Any]) -> dict[str, str]:
        target = self._record_grid(snapshot, verify["grid"])
        editable = target.get("editable", {})
        fields = verify.get("fields")
        if fields is not None:
            missing = [field for field in fields if field not in editable and field not in verify["match"]]
            if missing:
                raise D365WebError("conflict", "verify_save fields must be visible and editable on the active row; "
                                   "Save was not pressed", status=self._status(), fields=missing,
                                   reason="verify_fields_unavailable")
            editable = {field: editable[field] for field in fields if field in editable}
        return {**editable, **verify["match"]}

    def _record_effect(self, action: str, before: dict[str, Any], after: dict[str, Any],
                       state: dict[str, Any], grid: str, *, details: bool = False) -> dict[str, Any]:
        observed = {"action": action, "effect": "unknown", "verified": False}
        severities = {m.get("severity") for m in state.get("new_messages", [])}
        warned = "warning" in severities
        if "error" in severities or (warned and action != "new"):
            return dict(observed, reason="validation")
        if state.get("browser_dialogs_accepted") or state.get("browser_dialogs_dismissed"):
            return dict(observed, reason="dialog")
        if state.get("idle") is False:
            return dict(observed, reason="busy")
        same_scope = all(before.get(k) == after.get(k) for k in ("scope", "form", "form_id"))
        if action == "new":
            if not same_scope:
                if warned:
                    return dict(observed, reason="validation")
                if (after.get("scope") in ("form", "dialog") and after.get("form") not in (None, "", "SysBoxForm")
                        and after.get("form") != before.get("form") and state.get("fields")):
                    return dict(observed, effect="editor_opened", verified=True)
                return dict(observed, reason="scope_changed")
            previous_view, active_view = before.get("details") or {}, after.get("details") or {}
            if (not warned and previous_view.get("list_active") is True and active_view.get("active") is True
                    and active_view.get("draft") is True and self._same_detail_route(previous_view, active_view)
                    and active_view.get("tracking") and active_view["tracking"] != previous_view.get("tracking")):
                return dict(observed, effect="editor_opened", verified=True)
            added = []
            for g in after.get("grids", []):
                prior = self._record_grid(before, g["grid"])
                if not prior or self._record_grid(after, g["grid"]) is not g:
                    continue
                paged = prior.get("has_next") is True and g.get("has_next") is True
                complete = prior.get("has_next") is False and g.get("has_next") is False
                count = prior.get("count")
                extended = type(count) is int and g.get("count") == count + 1
                # A full page can retain its fixed size when a draft is inserted
                # inside it. Verify the new tracking ID in the loaded record set.
                inserted = (paged and g.get("draft") is True and count == g.get("count")
                            and "loaded" in prior and g.get("tracking") in g.get("loaded", [])
                            and g["tracking"] not in prior["loaded"])
                if (prior["grid_id"] == g["grid_id"] and (extended or inserted) and g.get("tracking")
                        and (complete or paged) and (not (paged or warned) or g.get("draft") is True)
                        and (prior["count"] == 0 or prior.get("tracking"))
                        and g["tracking"] != prior.get("tracking")):
                    added.append(g)
            if len(added) == 1:
                return dict(observed, effect="row_added", verified=True, grid=added[0]["grid"],
                            tracking=added[0]["tracking"])
            return dict(observed, reason="validation" if warned else "new_row_unverified")
        if not same_scope:
            return dict(observed, reason="scope_changed")
        if after.get("dirty") is True:
            return dict(observed, reason="unsaved")
        # Some editors leave a changed grid cell while the form reports clean.
        # An exact active key and a fresh persistence read can confirm that Save.
        if after.get("dirty") is not False or (not grid and not details and before.get("dirty") is not True):
            return dict(observed, reason="save_unconfirmed")
        if grid:
            prior = self._record_grid(before, grid)
            current = self._record_grid(after, grid)
            if not current or not prior or any(current.get(k) != prior.get(k) for k in ("grid_id", "tracking")):
                return dict(observed, reason="active_record_changed")
        return dict(observed, effect="accepted", reason="fresh_read_required")

    @staticmethod
    def _same_details_values(actual: dict[str, str], expected: dict[str, str]) -> bool:
        return all(isinstance(actual.get(name), str) and actual[name] != MASK
                   and actual[name].strip() == value.strip() for name, value in expected.items())

    def _check_save_details(self, record: dict[str, Any], verify: dict[str, Any]) -> dict[str, Any]:
        details = self._js("saveDetails", list(verify["match"]), verify["fields"])
        if (not isinstance(details, dict) or details.get("form_id") != record.get("form_id")
                or not self._same_details_values(details.get("values", {}), verify["match"])):
            raise D365WebError("conflict", "verify_save could not bind the details key to the active form; "
                               "Save was not pressed", status=self._status(), reason="details_key_unverified")
        return details

    def _check_save_view(self, record: dict[str, Any], controls: list[str]) -> dict[str, str]:
        view = self._js("saveView", controls)
        if (not isinstance(view, dict) or view.get("form_id") != record["form_id"]
                or set(view.get("values", {})) != set(controls)):
            raise D365WebError("conflict", "verify_save view requires visible unbound filter comboboxes; "
                               "Save was not pressed", status=self._status(), reason="verify_view_unavailable")
        return view["values"]

    def _verify_save_outcome(self, state: dict[str, Any], outcome: dict[str, Any], address: tuple[str, str],
                             record: dict[str, Any], after: dict[str, Any], verify: dict[str, Any],
                             expected: dict[str, str] | None, details: dict[str, Any] | None) -> dict[str, Any]:
        grid, form = verify.get("grid"), record["form"]
        dirty = outcome.get("reason") == "unsaved"
        if dirty:
            values = details["values"] if details is not None else expected
            if not values or not verify.get("fields") or not (set(values) - set(verify["match"])):
                return state
        elif outcome["effect"] != "accepted":
            return state

        # Keep the working tab when verification needs its own filter or D365
        # has kept the post-Save form dirty.
        original = self._record_grid(record, grid) if grid else None
        isolated = dirty or "_view" in verify or bool(original and original.get("has_next") is True)
        if grid and isolated:
            current = self._record_grid(after, grid)
            if (not current or any(current.get(k) != original.get(k) for k in ("grid_id", "tracking"))
                    or self._active_save_grid_issue(after, verify)):
                if not dirty:
                    outcome["reason"] = "active_record_changed"
                return state
            if parent := verify.get("parent"):
                parent_record = self._js("recordAction", parent["grid"])
                if (parent_record.get("form_id") != record["form_id"]
                        or self._active_save_grid_issue(parent_record, parent)):
                    outcome["verification_issue" if dirty else "reason"] = "active_parent_changed"
                    return state

        if grid and expected and "fields" not in verify:
            expected = self._saved_draft_defaults(record, after, verify, expected)

        if details is not None:
            state, issue = self._verify_saved_details(state, address, form, verify, details, isolated=isolated)
        else:
            read = partial(self._verify_saved_record, state, address, form, verify, expected)
            state, issue = self._verify_save_in_new_tab(state, read) if isolated else read()

        if issue == "persisted_buffer_mismatch" and dirty:
            outcome.update(effect="accepted", verified=True, form_dirty=True, verification_issue=issue)
            outcome.pop("reason", None)
        elif issue:
            outcome["verification_issue" if dirty else "reason"] = issue
        else:
            outcome.update(effect="accepted", verified=True)
            outcome.pop("reason", None)
            if dirty:
                outcome["form_dirty"] = True
        return state

    def _saved_draft_defaults(self, before: dict[str, Any], after: dict[str, Any], verify: dict[str, Any],
                              expected: dict[str, str]) -> dict[str, str]:
        # A nonempty key and the same draft acquiring a RecId distinguish an
        # insert from an existing edit. Keep strict expectations for named or
        # nonempty draft fields; reread any server-populated blank from storage.
        grid = verify["grid"]
        draft, saved = self._record_grid(before, grid), self._record_grid(after, grid)
        if (not draft or draft.get("draft") is not True or not saved or not saved.get("recid")
                or not draft.get("tracking") or saved.get("tracking") != draft["tracking"]
                or saved.get("grid_id") != draft.get("grid_id")):
            return expected
        displayed = dict(zip((c["name"] for c in saved.get("columns", [])), saved.get("values", [])))
        return {
            name: displayed[name] if (not value.strip() and name not in verify["match"]
                                       and displayed.get(name) not in (None, MASK)) else value
            for name, value in expected.items()
        }

    def _verify_saved_details(self, state: dict[str, Any], address: tuple[str, str], form: str,
                              verify: dict[str, Any], details: dict[str, Any], *,
                              isolated: bool = False) -> tuple[dict[str, Any], str | None]:
        keys = list(verify["match"])
        route = details["route"]
        columns = dict(zip(route["columns"], verify["match"].values(), strict=True))
        expected = {**details["values"], **verify["match"]}
        identity = ("form_id", "source", "bindings", "route")
        before_open = self._js("saveDetails", keys, verify["fields"])
        if (not isinstance(before_open, dict) or any(before_open.get(k) != details[k] for k in identity)
                or not self._same_details_values(before_open.get("values", {}), verify["match"])):
            return state, "details_changed_after_save"

        def read():
            grid = {"grid": route["grid"], "match": columns}
            if "_view" in verify:
                grid["_view"] = verify["_view"]
            fresh_state, issue = self._verify_saved_record(state, address, form, grid, columns)
            if issue:
                return fresh_state, issue
            if "_directive" in verify:
                original = verify["_directive"]
                fresh_buffer = self._js("directiveRecords")
                if not fresh_buffer or fresh_buffer["active"] != original["active"]:
                    return fresh_state, "persisted_record_mismatch"
            fresh = self._js("saveDetails", keys, verify["fields"])
            if (not isinstance(fresh, dict) or any(fresh.get(k) != details[k] for k in identity[1:])
                    or not self._same_details_values(fresh.get("values", {}), expected)):
                return fresh_state, "persisted_details_unverified"
            if "_directive" in verify and original["records"] != fresh_buffer["records"]:
                return fresh_state, "persisted_buffer_mismatch"
            return fresh_state, None

        try:
            return self._verify_save_in_new_tab(state, read) if isolated else read()
        except D365WebError as error:
            return state, f"fresh_read_{error.code}"

    def _verify_save_in_new_tab(
        self, state: dict[str, Any], read: Callable[[], tuple[dict[str, Any], str | None]]
    ) -> tuple[dict[str, Any], str | None]:
        """Read persistence without applying the verification filter to the working tab."""
        original = self._ensure()
        browser = self.browser
        try:
            fresh = self._action(browser.new_page)
        except BrowserError:
            return state, "fresh_tab_unavailable"
        try:
            self.page = fresh
            _, issue = read()
        except BrowserError:
            issue = "fresh_tab_unavailable"
        finally:
            self.page = original
            try:
                self._action(browser.close_page, fresh)
            except BrowserError:
                issue = "fresh_tab_cleanup_failed"
        return state, issue

    def _restore_save_view(self, view: dict[str, str], form: str) -> bool:
        controls = list(view)
        active = self._js("saveView", controls)
        if not isinstance(active, dict) or active.get("form") != form:
            return False
        current = active["values"]
        updates = [(name, value) for name, value in view.items() if current.get(name) != value]
        if updates:
            changed = self._op_set(updates)
            if (changed.get("ok") is False or changed.get("idle") is False
                    or changed.get("stopped_at") or changed.get("unsaved")
                    or any(m["severity"] in ("warning", "error") for m in changed.get("new_messages", []))):
                return False
            return self._js("saveView", controls) == {**active, "values": view}
        return current == view

    def _verify_saved_record(self, save_state: dict[str, Any], address: tuple[str, str], form: str,
                             verify: dict[str, Any], expected: dict[str, str]) -> tuple[dict[str, Any], str | None]:
        """Reload a clean display form, read the unique business key, then make that record active."""
        state = save_state
        grid, match = verify["grid"], verify["match"]
        try:
            menu, company = address
            state = self._op_open(menu, company, None)
            if state.get("form") != form or state.get("scope") != "form" or state.get("idle") is False:
                return state, "fresh_form_unverified"
            if "_view" in verify and not self._restore_save_view(verify["_view"], form):
                return state, "fresh_view_unverified"
            parent = verify.get("parent")
            if parent:
                state, issue = self._verify_saved_grid(state, form, parent["grid"], parent["match"], parent["match"])
                if issue:
                    return state, "saved_parent_unverified"
            state, issue = self._verify_saved_grid(state, form, grid, match, expected)
            if parent and not issue and self._active_save_grid_issue(self._js("recordAction", parent["grid"]), parent):
                return state, "saved_parent_changed"
            return state, issue
        except D365WebError as error:
            return state, f"fresh_read_{error.code}"

    def _seek_saved_key(self, form: str, grid: str, match: dict[str, str]) -> tuple[str | None, str | None]:
        """Prove uniqueness in a complete bound model, then position its record for a rendered read."""
        if self.config.backend != "model":
            return None, None
        names = list(match)
        read = self._js("gridKeyRead", grid, names, GRID_SCAN_CAP)
        if not isinstance(read, dict) or not read:
            return None, None
        identity = ("form_id", "grid_id")
        if read.get("more") is True:
            # A bound text filter can narrow even a grid with more than the
            # scan cap. Exact key comparison still runs on every result.
            for column, value in match.items():
                literal = value.strip()
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,127}", literal):
                    continue
                binding = self._js("filterBinding", column, grid)
                if not isinstance(binding, dict) or binding.get("field") != column:
                    continue
                state = self._op_filter(literal, column)
                if (state.get("form") != form or state.get("scope") != "form" or state.get("idle") is False
                        or any(m.get("severity") in ("warning", "error") for m in state.get("new_messages", []))):
                    return None, "fresh_read_incomplete"
                filtered = self._js("gridKeyRead", grid, names, GRID_SCAN_CAP)
                if not isinstance(filtered, dict) or any(filtered.get(k) != read.get(k) for k in identity):
                    return None, "fresh_read_incomplete"
                read = filtered
                break
        if read.get("more") is True:
            deadline = time.monotonic() + self.config.step_timeout
            d365web_model.load_all_pages(self._model_js, grid, self._wait_idle, GRID_SCAN_CAP,
                                         lambda: time.monotonic() < deadline, form)
            loaded = self._js("gridKeyRead", grid, names, GRID_SCAN_CAP)
            if not isinstance(loaded, dict) or any(loaded.get(k) != read.get(k) for k in identity):
                return None, "fresh_read_incomplete"
            read = loaded
        if read.get("more") or read.get("incomplete"):
            return None, "fresh_read_incomplete"
        values = read.get("values")
        if not isinstance(values, list):
            return None, None
        columns = [{"name": name} for name in names]
        hits = [(i, row) for i, row in enumerate(values) if self._business_key_matches(columns, row, match)]
        if len(hits) != 1:
            return None, "persisted_key_unverified"
        index, key = hits[0]
        positioned = self._js("gridKeyRead", grid, names, GRID_SCAN_CAP,
                              {"index": index, "key": key, "form_id": read["form_id"], "grid_id": read["grid_id"]})
        if not isinstance(positioned, dict) or not positioned.get("recid"):
            return None, None
        if positioned.get("scrolled") and not self._wait_idle():
            return None, "fresh_read_incomplete"
        return positioned["recid"], None

    def _verify_saved_grid(self, state: dict[str, Any], form: str, grid: str, match: dict[str, str],
                           expected: dict[str, str]) -> tuple[dict[str, Any], str | None]:
        recid, issue = self._seek_saved_key(form, grid, match)
        if issue:
            return state, issue
        scan = None if recid else self._scan_grid(grid)
        snapshot = self._js("recordAction", grid)
        current = self._record_grid(snapshot, grid)
        if (snapshot.get("scope") != "form" or snapshot.get("form") != form or snapshot.get("dirty") is not False
                or not current or current.get("has_next") is not False):
            return state, "fresh_read_incomplete"
        columns = current.get("columns", [])
        if scan is not None:
            rows, columns = scan["rows"], scan["columns"]
            if current.get("count") != len(rows) or not scan["complete"] or any(not row.get("key") for row in rows):
                return state, "fresh_read_incomplete"
            hits = [row for row in rows if self._business_key_matches(columns, row["values"], match)]
            if len(hits) != 1:
                return state, "persisted_key_unverified"
            if not self._business_key_matches(columns, hits[0]["values"], expected):
                return state, "persisted_values_unverified"
        options = {"required_recid": recid} if recid else {}
        state = self._op_select_row(grid, 0, match, **options)
        active = state.get("active", {})
        if not state.get("selection_verified") or (recid and active.get("recid") != recid):
            return state, "saved_selection_unverified"
        if not self._business_key_matches(columns, active.get("values", []), expected):
            return state, "persisted_values_unverified" if recid else "saved_selection_unverified"
        return state, None

    def _op_key(self, keys: str) -> dict[str, Any]:
        page = self._ensure()
        before = self._js("messages")
        new_directive = keys.strip().casefold() == "alt+n" and self._js("directiveNew", "before")
        if self._observing():
            where = ("focusTarget", self.config.url)
            found = self._js(*where)
            text = (display_value(keys, str(found.get("control", "")), password=bool(found.get("password")))
                    if found else display_value(keys, "", password=any(len(key) == 1 for key in keys.split())))
            target = dict(found, label=text) if found else None
            self._preview_control("key", bounded_text(text), target, where if found else None)
        for combo in keys.split():
            self._action(page.key, combo)
            time.sleep(0.1)
        state = self._after_step(before)
        if new_directive and state.get("idle") is not False:
            self._js("directiveNew", "after")
        return state

    def _op_lookup(self, name: str, given: int | None, pick: str | None) -> dict[str, Any]:
        page = self._ensure()
        before = self._js("messages")
        nth, explicit = given or 0, given is not None
        request = {"name": name, "nth": nth, "explicit": explicit, "picking": pick is not None}
        model = self.config.backend == "model"
        if self._js("scope")["scope"] != "lookup":
            located = self._locate(name, nth, "field", explicit)
            if self._js("lookupOwner", "begin", request) is not True:
                raise D365WebError("lookup_owner_unverified", f"could not bind the lookup to {name!r}", status=self._status())
            if self._observing():
                owner = {key: located[key] for key in ("control", "label", "form", "password") if key in located}
                self._js("lookupOwner", "bind-activity", {**request, "owner": owner})
                self._preview_control("lookup", name, located, ("locate", name, nth, "field", explicit), pick)
            model = self._model_may_act(located) and d365web_model.open_lookup(self._model_js, located)
            if model:
                if self._wait_idle() is False:
                    raise D365WebError("settle_timeout", "D365 stayed busy after opening the lookup", status=self._status())
            else:
                self._open_lookup(page, name, nth, None, explicit, located=located)
            self._js("lookupOwner", "opened")
        elif self._observing():
            owner = self._js("lookupOwner", "activity", request)
            self._preview_control("lookup", name, owner, None, pick)
        if self._js("lookupOwner", "owns", request) is not True:
            raise D365WebError("lookup_owner_unverified", f"the open lookup is not verified for {name!r}",
                               status=self._status())
        if pick is None:
            return self._after_step(before, **({"via": "model"} if model else {}))
        if model:
            deadline = time.monotonic() + self.config.step_timeout
            found = d365web_model.pick_lookup_row(self._model_js, pick, self._wait_idle, GRID_SCAN_CAP,
                                                  lambda: time.monotonic() < deadline)
            if found.get("error"):
                raise D365WebError(found["error"], "D365 could not confirm the lookup selection", status=self._status())
            if found.get("ambiguous"):
                self._refuse_ambiguous_pick(page, pick, {"matches": found["ambiguous"]})
            if found.get("picked"):
                self._wait_idle()
                return self._after_step(before, picked=pick, via="model",
                                        **self._lookup_readback(request, found.get("values") or [pick]))
            shown = self._js("row", "", 0, {"*": pick}) if found.get("complete") else {}
            if shown.get("error") == "ambiguous":
                self._refuse_ambiguous_pick(page, pick, shown)
            if found.get("complete") and shown.get("error"):
                rows = self._js("grid", "", 10)
                if d365web_model.cancel_lookup(self._model_js):
                    self._wait_idle()
                raise D365WebError("not_found", f"no lookup row with a value {pick!r}", lookup=rows, status=self._status())
        target = self._js("row", "", 0, {"*": pick})
        if target.get("error") == "ambiguous":
            self._refuse_ambiguous_pick(page, pick, target)
        if target.get("error"):
            self._dismiss_list(page, "lookup")
            self._wait_idle()
            if (self._js("lookupOwner", "returned", request) is not True
                    or self._js("lookupOwner", "begin", request) is not True):
                raise D365WebError("lookup_owner_unverified", "the lookup opener changed before filtering", status=self._status())
            self._open_lookup(page, name, nth, pick, explicit)
            self._js("lookupOwner", "opened")
            if self._js("lookupOwner", "owns", request) is not True:
                raise D365WebError("lookup_owner_unverified", "the filtered lookup changed owner", status=self._status())
            target = self._js("row", "", 0, {"*": pick})
            if target.get("error") == "ambiguous":
                self._refuse_ambiguous_pick(page, pick, target, (name, nth, explicit))
            if target.get("error"):
                rows = self._js("grid", "", 10)
                self._dismiss_list(page, "lookup")
                self._wait_idle()
                # The text typed to filter the lookup stays in the field (D365 validates it): say what it holds.
                now = self._js("locate", name, nth, "field", explicit)
                shown = now.get("value") if isinstance(now, dict) and not now.get("error") else None
                raise D365WebError("not_found", f"no lookup row with a value {pick!r}" + (
                    f"; the field now holds {shown!r} (the filter text typed into it): check or set it" if shown else ""),
                    lookup=rows, status=self._status(), **({"now": shown} if shown is not None else {}))
        self._preview_lookup_row(target, pick)
        self._action(page.click, target["x"], target["y"])
        self._wait_idle()
        return self._after_step(before, picked=pick, **self._lookup_readback(request, target.get("values") or [pick]))

    def _refuse_ambiguous_pick(self, page: Page, pick: str, target: dict[str, Any],
                               field: tuple[str, int, bool] | None = None) -> None:
        rows = self._js("grid", "", 10)
        if not d365web_model.cancel_lookup(self._model_js):
            self._dismiss_list(page, "lookup")
        self._wait_idle()
        now: dict[str, Any] = {}
        if field is not None:  # the filter text was typed into the field: it stays there, D365 validates it
            found = self._js("locate", *field[:2], "field", field[2])
            if isinstance(found, dict) and not found.get("error") and not found.get("password"):
                now = {"now": found.get("value", "")}
        raise D365WebError("ambiguous", f"{target.get('matches', 'several')} lookup rows hold {pick!r}; nothing was "
                           "picked: give a value only one row holds (the key column)" +
                           (f"; the field now holds {now['now']!r} (the filter text): check or set it" if now else ""),
                           lookup=rows, matches=target.get("matches"), status=self._status(), **now)

    def _lookup_readback(self, request: dict[str, Any], values: list[str]) -> dict[str, Any]:
        """D365 can display the selected key when the caller matched its description."""
        if self._js("lookupOwner", "returned", request) is True:
            now = self._js("locate", request["name"], request["nth"], "field", request["explicit"])
            if isinstance(now, dict) and not now.get("error") and not now.get("password"):
                shown = now.get("value")
                if isinstance(shown, str) and shown.strip():
                    if any(same_value(v, shown) for v in values if v.strip() and v != MASK):
                        return {"now": shown}
                    return {"now": shown, "differs": True, "ok": False, "error": "lookup_unverified"}
        return {"ok": False, "error": "lookup_unverified", "unverified": True}

    def _open_lookup(self, page: Page, name: str, nth: int, typed: str | None, explicit: bool = False,
                     *, located: dict[str, Any] | None = None) -> None:
        found = located if located is not None else self._locate(name, nth, "field", explicit)
        self._action(page.click, found["x"], found["y"])
        time.sleep(0.15)
        if typed is not None:
            # A click may already have opened it; return focus to the field before filtering.
            if self._dismiss_list(page, "lookup"):
                self._wait_idle()
            self._require_focus(found, name, [], (nth, explicit))
            self._action(page.key, "Ctrl+a")
            self._action(page.type_text, typed)
        if not self._wait_list("lookup"):
            self._action(page.key, "Alt+ArrowDown")
        time.sleep(0.2)
        self._wait_idle()
        if self._js("scope")["scope"] != "lookup":
            raise D365WebError("no_lookup", f"{name!r} did not open a lookup (Alt+Down)", status=self._status())

    def _op_scenario(self, steps: list[dict[str, Any]], variables: dict[str, Any] | None,
                     stop_on_mismatch: bool, full_final: bool = False,
                     receipt: ScenarioReceipt | None = None) -> dict[str, Any]:
        values = {k: str(v) for k, v in (variables or {}).items()}
        transcript: list[dict[str, Any]] = []
        activity = self._activity if self._observing() else None

        def record(line: dict[str, Any], effect: str = "reported") -> None:
            transcript.append(line)
            if receipt is not None:
                receipt.record(line["step"], line["op"], line, effect)
            if activity is not None:
                outcome = self._observed_outcome(line)
                self._finish_preview(outcome)
                self._record_activity(line["op"], outcome, line.get("error"))
                activity.targets.clear()
                activity.step = None
                activity.shown = False

        state: dict[str, Any] | None = None
        ok = True
        for index, step in enumerate(steps, 1):
            op = step["op"]
            line: dict[str, Any] = {"step": index, "op": op}
            misses: list[str] = []
            if step.get("note"):
                line["note"] = step["note"]
            if activity is not None:
                activity.step, activity.total = index, len(steps)
                activity.started = time.monotonic()
                note = step.get("note", "")
                activity.note = display_value(note, note) if note else ""
            self._acted = False  # a receipt describes the effect of this step
            try:
                args = substitute({k: v for k, v in step.items() if k in STEP_ARGS[op]}, values)
                expect = substitute(step.get("expect") or {}, values)
                _check_web_expect(expect)
                if receipt is not None:
                    receipt.attempt(index, op)
                state = self._dispatch(op, args)
            except D365WebError as error:
                line.update(error=error.code, message=error.message)
                if error.details:
                    line["details"] = error.details
                record(line, "none" if error.status == "refused" else "unknown")
                ok = False
                break
            line["at"] = f"{state.get('scope')}:{state.get('form')}"
            if state.get("caption"):
                line["caption"] = state["caption"]
            if state.get("new_messages"):
                shown = state["new_messages"][:5]
                line["messages"] = [f"{m['severity']}: {m['text'][:300]}" for m in shown]
                if len(state["new_messages"]) > len(shown):
                    line["messages"].append(f"(+{len(state['new_messages']) - len(shown)} more)")
            if state.get("pressed"):
                line["pressed"] = state["pressed"]
            for key in ("unchanged", "changed", "active_differs", "dialog_verified", "close_verified", "closed_form",
                        "details_verified", "returned_to_list", "foreground", "focused"):
                if state.get(key):
                    line[key] = state[key]
            if state.get("dismissed"):
                line["dismissed"] = state["dismissed"]
            applied = state.get("applied", [])
            differs = [a["field"] for a in applied if a.get("differs")]
            if differs:
                line["differs"] = differs
            if state.get("error"):
                line.update(error=state["error"], message=state.get("note") or "D365 could not verify the action")
                record(line, "unknown")
                ok = False
                break
            if op == "set":
                wanted = args.get("expect_refusal")
                stopped = state.get("stopped_at")
                if stopped:
                    line.update(stopped_at=stopped, stop_reason=state["stop_reason"], details={"applied": applied})
                    refusal = _expected_set_refusal(state, args["values"], wanted) if wanted else None
                    if refusal is None:
                        line.update(error="set_incomplete", message="the field write was interrupted or could not be confirmed")
                        record(line, "unknown")
                        ok = False
                        break
                    line.update(refused=True, expected_refusal_met=True, refusal=refusal)
                    state = {**state, "new_messages": refusal["messages"]}
                elif wanted:
                    line.update(expected_refusal_met=False, details={"applied": applied})
                    misses.append("expected refusal, value accepted")
            if op == "select_row":
                line["selection_verified"] = state.get("selection_verified") is True
                if not line["selection_verified"]:
                    line.update(error="row_unverified",
                                message=state.get("note", "D365 did not confirm the active record"),
                                details={k: state[k] for k in ("selected", "active") if k in state})
                    record(line, "unknown")
                    ok = False
                    break
            action = state.get("record_action") if op == "press" else None
            if action:
                line["record_action"] = action
                if not state["ok"]:
                    line.update(error=f"{action['action']}_unverified",
                                message="D365 could not confirm the system record action",
                                stop_reason=action["reason"])
                    record(line, "unknown")
                    ok = False
                    break
            checked = state
            if step.get("expect") or step.get("save"):  # labels of every control, not only the compact ones
                checked = dict(state, labels={**self._js("labels"), **(state.get("labels") or {})})
            if expect.get("fields") or (expect.get("grid") or {}).get("contains"):
                types = self._js("expectNumeric", list(expect.get("fields", {})), (expect.get("grid") or {}).get("name"))
                if isinstance(types, dict):
                    checked = {**checked, **types}
            misses.extend(check_expectation(checked, expect))
            misses = self._grid_misses_beyond_screen(misses, expect, checked.get("numeric_columns", ()))
            for name, spec in (step.get("save") or {}).items():
                value = extract_variable(checked, spec)
                if value is None:
                    misses.append(f"save {name}: nothing found for {spec}")
                else:
                    values[name] = value
                    line.setdefault("saved", {})[name] = value
            if misses:
                line["mismatch"] = misses
                ok = False
            record(line, "unknown" if action and action["effect"] == "unknown" else "reported")
            if misses and stop_on_mismatch:
                break
        result: dict[str, Any] = {"ok": ok, "steps": transcript, "variables": values}
        if state is not None:  # the whole page on request; web_state shows it later as well
            result["final"] = state if full_final else {
                k: state[k] for k in ("scope", "form", "caption", "messages", "missing", "url", "idle", "error")
                if state.get(k) or (k == "idle" and state.get(k) is False)}
        return result

    def _dispatch(self, op: str, args: dict[str, Any]) -> dict[str, Any]:
        check_operation(op, args)
        if op == "open":
            options = {"class_name": args["class_name"]} if args.get("class_name") is not None else {}
            return self._op_open(args["menu_item"], args.get("company"), args.get("kind"), **options)
        if op == "state":
            if self._observing():
                self._preview_control("read", "state", None)
            return self._state(full=bool(args.get("full")), max_rows=int(args.get("max_rows", 20)))
        if op == "set":
            values = normalize_values(args["values"])
            if args.get("expect_refusal"):
                return self._op_set(values, watch_refusal=True)
            return self._op_set(values)
        if op == "press":
            press_args = (args["name"], int(args.get("nth", 0)))
            if args.get("foreground"):
                return self._op_run_foreground(*press_args)
            if args.get("allow_unverified"):
                return self._op_press(*press_args, allow_unverified=True)
            if args.get("verify_save"):
                return self._op_press(*press_args, args["verify_save"])
            return self._op_press(*press_args)
        if op == "lookup":
            return self._op_lookup(args["field"], int(args["nth"]) if "nth" in args else None, args.get("pick"))
        if op == "filter":
            return self._op_filter(str(args.get("value", "")), args.get("column"))
        if op == "select_row":
            return self._op_select_row(args.get("grid", ""), int(args.get("row", 0)), args.get("match"))
        if op == "focus":
            return self._op_focus(args.get("field"), args.get("grid"), int(args.get("row", 0)), args.get("column"))
        if op == "key":
            return self._op_key(args["keys"])
        if op == "tree":
            return self._op_tree(args.get("tree") or "", list(args["path"]), checked=args.get("checked"))
        raise D365WebError("invalid_request", f"unknown op {op!r}", status=self._status())

    def _op_filter(self, value: str, column: str | None) -> dict[str, Any]:
        page = self._ensure()
        before = self._js("messages")
        bound = (self._js("filterBinding", column) or {}) if value and column else {}
        if bound.get("error"):
            code = bound["error"]
            advice = "has more than one match for" if code == "ambiguous" else "offers no column matching"
            raise D365WebError(code, f"the quick filter {advice} {column!r}",
                               columns=bound.get("columns", []), status=self._status())
        if self._observing():
            target = self._js("quickfilter", True)
            if target.get("error"):
                target = None
            elif bound:
                target.update(label=bound["label"], password=secret(bound["field"]))
            self._preview_control("filter", str(bound.get("field") or column or "Quick filter"), target,
                                  ("quickfilter", True) if target else None, value)
        if self.config.backend == "model":
            sc = self._js("scope")
            form = sc.get("form", "") if isinstance(sc, dict) and sc.get("scope") != "page" else ""
            done = d365web_model.filter_grid(self._model_js, value, bound.get("field", column), form)
            if done and done.get("error") == "no_column":
                raise D365WebError("not_found", f"the quick filter offers no column {column!r}", columns=done.get("columns", []), status=self._status())
            if done:
                info = {"cleared": True} if done.get("cleared") else {"column": done.get("column", column), "value": value}
                return self._after_step(before, filter=info, via="model")
        box = self._js("quickfilter", "capture")
        if box.get("error"):
            raise D365WebError(box["error"], "could not identify one quick filter in the current scope",
                               status=self._status(), **{k: v for k, v in box.items() if k != "error"})
        self._action(page.click, box["x"], box["y"])
        time.sleep(0.15)

        def require_filter_focus() -> None:
            if self._js("quickfilter", "focused") is not True:
                raise D365WebError("focus_unverified", "the quick filter lost keyboard focus", status=self._status())

        require_filter_focus()
        self._action(page.key, "Ctrl+a")
        require_filter_focus()
        if not value:
            self._action(page.key, "Delete")
            require_filter_focus()
            self._action(page.key, "Enter")
            state = self._after_step(before)
            if self._js("quickfilter", "cleared") is not True:
                return {**state, "ok": False, "error": "filter_unverified"}
            return {**state, "filter": {"cleared": True}}
        self._action(page.type_text, value)
        option: dict[str, Any] = {}
        filter_label = bound.get("label") or self._column_label(column)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            time.sleep(0.25)
            option = self._js("filteroption", filter_label)
            if not option.get("error") or option.get("columns"):
                break
        if option.get("error"):
            self._dismiss_list(page, "filter")
            code = option["error"]
            why = "offers ambiguous matches for" if code == "ambiguous" else "offers no column"
            raise D365WebError(code, f"the quick filter {why} {column!r}",
                               columns=option.get("columns", []), status=self._status())
        self._action(page.click, option["x"], option["y"])
        return self._after_step(before, filter={"column": option["column"], "value": value})

    def _column_label(self, column: str | None) -> str:
        """A grid column name (WHSWorkTable_OrderNum) to its header label (Order number); labels pass."""
        if not column:
            return ""
        grid = self._js("grid", "", 1)
        for col in grid.get("columns", []) if isinstance(grid, dict) else []:
            if col.get("name") == column and col.get("label"):
                return col["label"]
        return column

    def _grid_misses_beyond_screen(self, misses: list[str], expect: dict[str, Any], numeric: tuple | list = ()) -> list[str]:
        """An expected grid row that is not among the rendered rows is searched in the whole grid
        (scrolling, up to GRID_SCAN_CAP rows) before it counts as missing."""
        spec = expect.get("grid") or {}
        contains = spec.get("contains")
        miss = f"grid: no row with {contains}"
        if not contains or miss not in misses:
            return misses
        scan = self._scan_grid(spec.get("name") or "",
                               stop=lambda rows, columns: any(_row_matches(columns, r, contains, numeric) for r in rows))
        if any(_row_matches(scan["columns"], r, contains, numeric) for r in scan["rows"]):
            return [m for m in misses if m != miss]
        detail = f"searched {len(scan['rows'])} rows" + (", stopped at the cap" if scan["truncated"] else "")
        return [f"{m} ({detail})" if m == miss else m for m in misses]

    def _scan_grid(self, grid: str, stop: Any = None) -> dict[str, Any]:
        """Scroll a grid from the top like a person, collecting rows (by aria-rowindex, else by their
        values) until the end, GRID_SCAN_CAP rows, or stop(rows, columns) is true. complete: the end was reached."""
        first = self._js("grid", grid, 200)
        if first.get("error"):
            raise D365WebError("not_found", f"no visible grid {grid!r}", status=self._status(), **{k: v for k, v in first.items() if k != "error"})
        rows: dict[str, dict[str, Any]] = {}

        def add(result: dict[str, Any]) -> int:
            before = len(rows)
            for row in result.get("rows", []):
                key = str(row.get("key") or json.dumps(row.get("values")))
                if key not in rows and len(rows) < GRID_SCAN_CAP:
                    rows[key] = row
            return len(rows) - before

        top = self._scroll_grid(grid, "top")
        if top.get("scrollable"):
            self._wait_idle()
            first = self._js("grid", grid, 200)
        add(first)
        columns = first.get("columns", [])
        stopped = lambda: bool(stop and stop(list(rows.values()), columns))  # noqa: E731
        complete = not top.get("scrollable") or self._scroll_collect(grid, add, rows, stopped)
        hint = first.get("rowcount_hint") or 0  # aria-rowcount, the header row included
        moved = False
        if complete and hint and len(rows) < hint - 1 and not stopped():
            if self.config.backend == "model":
                complete, hint = self._load_by_model(grid, first.get("name") or grid, add, rows, stopped, hint)
            else:
                complete, moved = self._load_by_keyboard(grid, add, rows, stopped, hint)
        listed = [dict(row, row=i) for i, row in enumerate(rows.values())]
        result = {"name": first.get("name"), "columns": first.get("columns", []), "rows": listed,
                  "complete": complete, "truncated": len(rows) >= GRID_SCAN_CAP and not complete}
        if moved:
            result["selection_moved"] = True  # the input backend clicked the last row and paged down to load more
        return result

    def _scroll_collect(self, grid: str, add: Callable[[dict[str, Any]], int], rows: dict[str, Any],
                        stopped: Callable[[], bool]) -> bool:
        """Scroll down, collecting, until the bottom (no scroll and no new rows twice: D365 may still be
        loading the next block), the cap or stop. True: the bottom was reached."""
        still = 0
        while len(rows) < GRID_SCAN_CAP and not stopped():
            step = self._scroll_grid(grid, "down")
            self._wait_idle()
            gained = add(self._js("grid", grid, 200))
            if step.get("after", 0) <= step.get("before", 0) and not gained:
                still += 1
                if still >= 2:
                    return True
            else:
                still = 0
        return False

    def _load_by_model(self, grid: str, name: str, add: Callable[[dict[str, Any]], int], rows: dict[str, Any],
                       stopped: Callable[[], bool], hint: int) -> tuple[bool, int]:
        """Model backend: a read never sends input. Ask the grid's viewmodel for its remaining blocks
        (LoadNextPage, only the scope's grid), then scroll again; no selection click, no PageDown."""
        deadline = time.monotonic() + self.config.step_timeout
        sc = self._js("scope")
        form = sc.get("form", "") if isinstance(sc, dict) and sc.get("scope") != "page" else ""
        pages = d365web_model.load_all_pages(self._model_js, name, self._wait_idle, GRID_SCAN_CAP,
                                             lambda: time.monotonic() < deadline, form)
        complete = True
        if pages and pages.get("pages"):
            self._scroll_grid(grid, "top")
            self._wait_idle()
            complete = self._scroll_collect(grid, add, rows, stopped)
            hint = self._js("grid", grid, 200).get("rowcount_hint") or hint
        return complete and not (hint and len(rows) < hint - 1), hint

    def _load_by_keyboard(self, grid: str, add: Callable[[dict[str, Any]], int], rows: dict[str, Any],
                          stopped: Callable[[], bool], hint: int) -> tuple[bool, bool]:
        """Input backend: some grids keep one data block in the DOM, all of it in view, and fetch the next
        block only when the selection moves past its last row with the keyboard (a custom receiving log
        on the test box, 2026-10-26: 30 of 43 rows). Select the last rendered row, then page down like a
        person. This moves the grid's selection, which a scroll does not. (complete, selection moved)"""
        last = self._js("row", grid, max(0, len(self._js("grid", grid, 200).get("rows", [])) - 1), None)
        if last.get("error"):
            return False, False
        page = self._ensure()
        self._action(page.click, last["x"], last["y"])
        rest = self._js("restPoint")
        if not rest.get("error"):
            page.move(rest["x"], rest["y"])
        self._wait_idle()
        still = 0
        while not stopped():  # also after the last block came
            if len(rows) >= min(hint - 1, GRID_SCAN_CAP):
                break
            self._action(page.key, "PageDown")
            time.sleep(0.2)
            self._wait_idle()
            if add(self._js("grid", grid, 200)):
                still = 0
            else:
                still += 1  # the next block may still be loading: look again before giving up
                if still >= 3:
                    break
        return len(rows) >= hint - 1, True

    def _op_select_row(self, grid: str, row: int, match: dict[str, Any] | None, *,
                       required_recid: str | None = None) -> dict[str, Any]:
        page = self._ensure()
        before = self._js("messages")
        identity = (required_recid,) if required_recid else ()
        target = self._js("row", grid, row, match, *identity)
        searched = None
        if target.get("error") == "not_found" and target.get("what") == "row" and match:
            found: dict[str, Any] = {}
            deadline = time.monotonic() + self.config.step_timeout

            def hit(rows: list[dict[str, Any]], columns: list[dict[str, Any]]) -> bool:  # rendered now
                result = self._js("row", grid, 0, match, *identity)
                if not result.get("error") or result.get("error") in ("links_only", "ambiguous", "covered", "row_changed"):
                    found.update(result)
                return bool(found) or bool(required_recid and time.monotonic() >= deadline)
            scan = self._scan_grid(grid, stop=hit)
            searched = len(scan["rows"])
            if found:
                target = found
            else:
                target = dict(target, searched_rows=searched, truncated=scan["truncated"])
        if target.get("error") == "ambiguous" and target.get("what") == "grid":
            raise D365WebError("ambiguous", f"more than one visible grid is named {grid!r}",
                               status=self._status(), grid=grid)
        if target.get("error") == "ambiguous":
            raise D365WebError("ambiguous", f"{target.get('matches')} rows of grid {target.get('grid')!r} match; "
                               "nothing was selected: narrow the match", status=self._status(), **{k: v for k, v in target.items() if k != "error"})
        if target.get("error") == "row_changed":
            raise D365WebError("row_changed", f"row {target['row']} of grid {target['grid']!r} changed while positioning",
                               status=self._status(), grid=target["grid"], row=target["row"])
        if target.get("error") == "covered":
            raise D365WebError("covered", f"row {target['row']} of grid {target['grid']!r} has no safe click point",
                               status=self._status(), grid=target["grid"], row=target["row"])
        if target.get("error") == "links_only":
            raise D365WebError("unsupported", f"row {target['row']} of grid {target['grid']!r} has only hyperlink cells: "
                               "a click would open the record, not select the row; filter the list to it instead",
                               status=self._status(), **{k: v for k, v in target.items() if k != "error"})
        if target.get("error"):
            raise D365WebError("not_found", f"no {'matching ' if match else ''}row in grid {grid or '(largest)'!r}"
                               + (f" (searched {searched} rows, scrolling)" if searched is not None else ""),
                               status=self._status(), **{k: v for k, v in target.items() if k != "error"})
        previous = self._js("active", target["grid"], target.get("grid_id"))
        context = self._context()
        if self._observing():
            label = f"{target['grid']} row {target['row']}"
            self._preview_control("select", label, {**target, "label": label, "kind": "row", "in_row": True},
                                  ("row", grid, row, match, *identity))
        self._action(page.click, target["x"], target["y"])
        # the pointer leaves the row for an inert spot of the form: resting on a linked record opens D365's
        # hover preview over the form (test box, 2026-10-26: the setup form's menu list); the page corner is
        # no good either, its Office 365 launcher shows a tooltip over the action pane
        rest = self._js("restPoint")
        if not rest.get("error"):
            page.move(rest["x"], rest["y"])
        state = self._after_step(before, selected={"grid": target["grid"], "row": target["row"]})
        self._report_moves(state, context)
        self._report_active(state, target, previous)
        return state

    @staticmethod
    def _same_grid(left: dict[str, Any], right: dict[str, Any]) -> bool:
        return bool(left.get("grid")) and all(left.get(k) == right.get(k)
                                               for k in ("scope", "form", "grid", "grid_id"))

    @classmethod
    def _same_record(cls, left: dict[str, Any], right: dict[str, Any]) -> bool | None:
        """Compare record identity in one grid. A rendered position alone supplies no identity."""
        if not cls._same_grid(left, right):
            return None
        if left.get("recid") and right.get("recid"):
            if left["recid"] != right["recid"]:
                return False
            if left.get("tracking") and right.get("tracking") and left["tracking"] != right["tracking"]:
                return None
            return True
        if left.get("row_signature") and right.get("row_signature"):
            return left["row_signature"] == right["row_signature"]
        return None

    def _report_active(self, state: dict[str, Any], target: dict[str, Any], previous: Any) -> None:
        """Report the actual active record and verify it against the pre-click target."""
        active = self._js("active", target["grid"], target.get("grid_id"))
        previous = previous if isinstance(previous, dict) else {}
        verified = None
        rejected = state.get("ok") is False or any(m.get("severity") in ("warning", "error")
                                                  for m in state.get("new_messages", []))
        if isinstance(active, dict) and not active.get("error") and not active.get("unknown"):
            state["active"] = {k: active[k] for k in ("grid", "row", "key", "recid", "values") if k in active}
            if state.get("caption"):
                state["active"]["caption"] = state["caption"]
            if state.get("idle") is not False and not rejected:
                verified = self._same_record(target, active)
        state["selection_verified"] = state["ok"] = verified is True
        if verified is not True:
            if verified is False:
                state["active_differs"] = True
                state["note"] = "D365's active record differs from the requested row"
            else:
                state["note"] = "D365 could not confirm the requested active record; inspect the grid before acting"
            return
        already_active = self._same_record(previous, active)
        if already_active is False:
            state.pop("unchanged", None)
            if state.get("note") == UNCHANGED_NOTE:
                state.pop("note")
            changed = state.setdefault("changed", [])
            if "record" not in changed:
                changed.append("record")
        elif already_active is True and state.get("unchanged"):
            state["note"] = "the row was already the active record: nothing moved"

    def _op_tree(self, tree: str, path: list[str], *, checked: bool | None = None) -> dict[str, Any]:
        """Expand each parent and either select the last node or set its checkbox."""
        page = self._ensure()
        before = self._js("messages")
        context = self._context()
        identity = ("tree", "tree_id", "form_id", "form", "scope")
        anchor = None
        parent: str | None = None
        acted = False
        check_changed = False
        for depth, label in enumerate(path):
            node = self._tree_node(tree, parent, label, path[:depth])
            tree = node["tree"]
            branch = tuple(node.get(key) for key in identity)
            if (anchor is not None and branch != anchor) or not node.get("id"):
                raise D365WebError("tree_unverified", f"could not identify tree node {label!r} on the original form",
                                   tree=tree, path=path[:depth + 1], status=self._status())
            anchor = branch
            last = depth == len(path) - 1
            if not last:
                field, expected, prefix = "expanded", True, "b"
                if node.get(field) is None:
                    raise D365WebError("not_found", f"tree node {label!r} has no children",
                                       tree=tree, path=path[:depth + 1], status=self._status())
            elif checked is not None:
                field, expected, prefix = "check_state", "checked" if checked else "unchecked", "c"
                if node.get(field) not in ("checked", "unchecked", "mixed"):
                    raise D365WebError("unsupported", f"tree node {label!r} has no readable checkbox",
                                       tree=tree, path=path[:depth + 1], status=self._status())
            else:
                field, expected, prefix = "selected", True, ""
            if node.get(field) != expected:
                x, y = node.get(prefix + "x"), node.get(prefix + "y")
                if x is None or y is None:
                    raise D365WebError("unsupported", f"tree node {label!r} has no clickable control for {field}",
                                       tree=tree, path=path[:depth + 1], status=self._status())
                if self._observing():
                    # Expansion and checkbox clicks have their own point within the tree node.
                    where = ("treeNode", tree, parent, label) if not prefix else None
                    self._preview_control("tree", label, {**node, "kind": "tree", "x": x, "y": y}, where)
                self._action(page.click, x, y)
                acted = True
                idle = self._wait_idle()
                observed = self._js("treeNode", tree, parent, label)
                if (not idle or not isinstance(observed, dict) or observed.get(field) != expected
                        or observed.get("id") != node["id"]
                        or tuple(observed.get(key) for key in identity) != anchor):
                    raise D365WebError("tree_unverified", f"could not verify {field} for tree node {label!r}",
                                       tree=tree, path=path[:depth + 1], status=self._status())
                check_changed = field == "check_state"
            parent = node["id"]
        result = {"name": tree, "selected": path}
        if checked is not None:
            result = {"name": tree, "path": path, "check_state": "checked" if checked else "unchecked"}
        extra: dict[str, Any] = {"tree": result}
        if self.config.backend == "model" and acted:
            extra["via"] = "input"
        state = self._after_step(before, **extra)
        self._report_moves(state, context)
        if check_changed:
            state.pop("unchanged", None)
            state.pop("note", None)
            if "pane" not in state.setdefault("changed", []):
                state["changed"].append("pane")
        return state

    def _tree_node(self, tree: str, parent: str | None, label: str, above: list[str]) -> dict[str, Any]:
        """The node, once rendered: children appear a moment after their parent was expanded."""
        deadline = time.monotonic() + READONLY_GRACE
        while True:
            node = self._js("treeNode", tree, parent, label)
            if not isinstance(node, dict):
                raise D365WebError("not_found", "the page did not answer for the tree", status=self._status())
            if not node.get("error"):
                return node
            if node.get("error") == "ambiguous" or node.get("what") == "tree" or time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        where = " under " + " / ".join(above) if above else ""
        details = {k: v for k, v in node.items() if k in ("tree", "trees", "options")}
        if node.get("what") == "tree":
            message = ("more than one tree here: name one (tree)" if node["error"] == "ambiguous"
                       else f"no visible tree {tree!r} in the current {node.get('scope', 'page')}")
            raise D365WebError("ambiguous" if node["error"] == "ambiguous" else "not_found", message, status=self._status(), **details)
        if node["error"] == "ambiguous":
            raise D365WebError("ambiguous", f"more than one tree node {label!r}{where}; nothing was selected", status=self._status(), **details)
        raise D365WebError("not_found", f"no tree node {label!r}{where}", status=self._status(), **details)

    def _op_grid(self, grid: str, max_rows: int, start_row: int = 0, all_rows: bool = False) -> dict[str, Any]:
        self._ensure()
        if not all_rows and start_row == 0:
            result = self._js("grid", grid, max_rows)
            if result.get("error"):
                raise D365WebError("not_found", f"no visible grid {grid!r}", status=self._status(), **{k: v for k, v in result.items() if k != "error"})
            return result
        want = None if all_rows else start_row + max_rows + 1
        scan = self._scan_grid(grid, stop=(lambda rows, columns: len(rows) >= want) if want else None)
        rows = scan["rows"] if all_rows else scan["rows"][start_row:start_row + max_rows]
        out = {"name": scan["name"], "columns": scan["columns"], "rows": rows, "start_row": 0 if all_rows else start_row,
               "more": (not scan["complete"]) if all_rows else (len(scan["rows"]) > start_row + max_rows or not scan["complete"]),
               "scrolled": True}
        if scan["truncated"]:
            out["truncated"] = True
            out["note"] = f"stopped at {GRID_SCAN_CAP} rows; filter the grid to narrow it"
        if scan.get("selection_moved"):
            out["selection_moved"] = True  # (input backend) the read selected the last row to load more
        return out

    def _op_focus(self, field: str | None, grid: str | None, row: int, column: str | None) -> dict[str, Any]:
        page = self._ensure()
        before = self._js("messages")
        name, nth = parse_field_key(field, acted=getattr(self, "_acted", False)) if field is not None else ("", 0)
        explicit = field is not None and field_key_explicit(field)
        label = field if field is not None else f"{grid} row {row} / {column}"
        ready = ("focusReady", False)
        target = self._js("focusPlan", name, nth, explicit, grid, row, column)
        if issue := target.get("error"):
            raise D365WebError(issue, f"could not resolve focus for {label!r}: {target['what']}",
                               status=self._status())
        if self._observing():
            self._preview_control("focus", label, target, ready)
        current = self._js(*ready)
        if issue := current.get("error"):
            raise D365WebError(issue, f"could not focus {label!r}: {current['what']}",
                               status=self._status())
        if not current.get("focused"):
            self._action(page.click, current["x"], current["y"])
        state = self._after_step(before)
        result = self._js("focusReady", True)
        if state.get("idle") is False or not result.get("focused"):
            raise D365WebError("focus_unverified", f"{label!r} did not take editable focus",
                               status=self._status())
        state["focused"] = ({"field": result["control"]} if field is not None
                            else {"grid": grid, "row": row, "column": column})
        return state

    def _op_click(self, x: float, y: float) -> dict[str, Any]:
        page = self._ensure()
        before = self._js("messages")
        if self._observing():
            where = ("clickForm", self.config.url, x, y)
            self._preview_control("click", f"{x:g}, {y:g}", self._js(*where), where)
        self._action(page.click, x, y)
        return self._after_step(before)

    def _op_type(self, text: str) -> dict[str, Any]:
        page = self._ensure()
        before = self._js("messages")
        if self._observing():
            where = ("focusTarget", self.config.url)
            found = self._js(*where)
            self._preview_control("type", "focused control", found, where if found else None, text)
        self._action(page.type_text, text)
        return self._after_step(before)

    def _op_screenshot(self, inline: bool = False, include_overlay: bool | None = None) -> dict[str, Any]:
        page = self._ensure()
        folder = (self.state_dir or Path.cwd()) / "d365web-screens"
        path = folder / (time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}.png")  # two in a second
        show = self._overlay_visible
        include = self.config.show_actions_in_screenshots if include_overlay is None else include_overlay
        try:
            if show and not include:
                self._action_overlay("capture", False, await_promise=True)
            if inline:
                data = page.screenshot_bytes()
            else:
                folder.mkdir(parents=True, exist_ok=True)
                page.screenshot(path)
        finally:
            if show and not include:
                self._draw_action("restore")
        if inline:
            if len(data) > 640 * 1024:
                raise D365WebError("limit", "PNG exceeds the inline screenshot limit of 640 KiB",
                                   status="failed", bytes=len(data))
            return {"mime_type": "image/png", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                    "data": base64.b64encode(data).decode("ascii")}
        return {"path": str(path), "bytes": path.stat().st_size}

    # --- public API (any thread) ------------------------------------------------------------------
    def open(self, menu_item: str, company: str | None = None, kind: str | None = None,
             *, class_name: str | None = None) -> dict[str, Any]:
        check_operation("open", {"menu_item": menu_item, "company": company, "kind": kind, "class_name": class_name})
        options = {"class_name": class_name} if class_name is not None else {}
        return self.call("web_open", lambda: self._op_open(menu_item, company, kind, **options))

    def state(self, full: bool = False, max_rows: int = 20, *, format: str = "stable") -> dict[str, Any]:
        check_operation("state", {"full": full, "max_rows": max_rows})
        if format not in ("stable", "legacy"):
            raise _refused("format: expected stable or legacy")
        return self.call("web_state", lambda: self._state(full=full, max_rows=max_rows, format=format))

    def set(self, values: dict[str, Any] | list[Any]) -> dict[str, Any]:
        """values: {name: value}, or [[name, value], ...] when the order matters (JSON objects that
        pass through other services may arrive with their keys sorted)."""
        check_operation("set", {"values": values})
        pairs = normalize_values(values)
        return self.call("web_set", lambda: self._op_set(pairs))

    def press(self, name: str, nth: int = 0, verify_save: dict[str, Any] | None = None,
              *, allow_unverified: bool = False) -> dict[str, Any]:
        args = {"name": name, "nth": nth, "verify_save": verify_save, "allow_unverified": allow_unverified}
        check_operation("press", args)
        return self.call("web_press", lambda: self._dispatch("press", args))

    def key(self, keys: str) -> dict[str, Any]:
        check_operation("key", {"keys": keys})
        return self.call("web_key", lambda: self._op_key(keys))

    def lookup(self, name: str, pick: str | None = None, nth: int | None = None) -> dict[str, Any]:
        check_operation("lookup", {"field": name, "pick": pick, **({} if nth is None else {"nth": nth})})
        return self.call("web_lookup", lambda: self._op_lookup(name, nth, pick))

    def focus(self, field: str | None = None, grid: str | None = None, row: int = 0,
              column: str | None = None) -> dict[str, Any]:
        args = {"grid": grid, "row": row, "column": column}
        if field is not None:
            args["field"] = field
        check_operation("focus", args)
        return self.call("web_focus", lambda: self._op_focus(field, grid, row, column))

    def select_row(self, grid: str = "", row: int = 0, match: dict[str, Any] | None = None) -> dict[str, Any]:
        check_operation("select_row", {"grid": grid, "row": row, "match": match})
        return self.call("web_select_row", lambda: self._op_select_row(grid, row, match))

    def tree(self, path: list[str], tree: str = "", *, checked: bool | None = None) -> dict[str, Any]:
        check_operation("tree", {"path": path, "tree": tree, "checked": checked})
        return self.call("web_tree", lambda: self._op_tree(tree, list(path), checked=checked))

    def run_scenario(self, steps: list[dict[str, Any]], variables: dict[str, Any] | None = None,
                     stop_on_mismatch: bool = True, full_final: bool = False) -> dict[str, Any]:
        check_steps(steps, variables)
        receipt = ScenarioReceipt()
        return self.call("web_run_scenario",
                         lambda: self._op_scenario(steps, variables, stop_on_mismatch, full_final, receipt),
                         receipt=receipt)

    def scenario_receipt(self, run_id: str | None = None) -> dict[str, Any]:
        result = self.runs.receipt(BROWSER, run_id)
        if result is None:
            raise D365WebError("not_found", "no retained browser scenario receipt", status="refused")
        return result

    def filter(self, value: str, column: str | None = None) -> dict[str, Any]:
        check_operation("filter", {"value": value, "column": column})
        return self.call("web_filter", lambda: self._op_filter(value, column))

    def grid(self, grid: str = "", max_rows: int = 50, start_row: int = 0, all_rows: bool = False) -> dict[str, Any]:
        if start_row < 0:
            raise D365WebError("invalid_request", "start_row must be 0 or more", status='refused')
        return self.call("web_grid", lambda: self._op_grid(grid, max_rows, start_row, all_rows))

    def click(self, x: float, y: float) -> dict[str, Any]:
        return self.call("web_click", lambda: self._op_click(x, y))

    def type(self, text: str) -> dict[str, Any]:
        return self.call("web_type", lambda: self._op_type(text))

    def screenshot(self, inline: bool = False, include_overlay: bool | None = None) -> dict[str, Any]:
        return self.call("web_screenshot", partial(self._op_screenshot, inline, include_overlay))

    def close_browser(self) -> dict[str, Any]:
        return self.call("web_close", self._close_browser)

    def label_lane(self, text: str, ttl_seconds: int = 1800, *, label_id: str | None = None,
                   show_actions: Mode | None = None) -> dict[str, Any]:
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400:
            raise _refused("ttl_seconds must be an integer from 1 to 86400")
        if show_actions is not None and show_actions not in MODES:
            raise _refused("show_actions must be off, banner or full")
        visible = bounded_text(text, 160)
        if show_actions is not None and not visible:
            raise _refused("a display override needs a non-empty job label")
        with self.runs.lock:
            current = self._lane_label
            request = self._log_context()
            if request is not None and current is not None and current.expires > time.monotonic():
                request.actor = current.text
            if not visible and current is not None and current.expires > time.monotonic() and label_id is None:
                raise D365WebError("conflict", "clearing an active lane label requires its label_id", status="refused")
            if label_id is not None and (current is None or label_id != current.id):
                raise D365WebError("conflict", "the lane label belongs to another job", status="refused")
            label = (LaneLabel(uuid4().hex, visible, time.monotonic() + ttl_seconds, show_actions)
                     if visible else None)
            self._lane_label = label
            if label is not None:
                if request is not None:
                    request.actor = label.text
                return {"actor": label.text, "label_id": label.id, "ttl_seconds": ttl_seconds,
                        "show_actions": show_actions or self.config.show_actions}
        return {"actor": "", "show_actions": self.config.show_actions}
