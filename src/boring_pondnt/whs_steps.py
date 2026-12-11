"""WHS app steps and their expectations, for both d365whsapp backends (D38).

The one implementation of: the step format (`values`, `press`, `expect`, `note`), the expectation
check and the way out of a page (logoff). Each backend reads its page into a `View`: the mobile app
protocol (`d365whsapp_client.view_of`, sees everything) or the in-form simulator
(`d365web_whsform.view_of`, cannot see the pattern of work pages, a step id without a control named
after it, or whether a message is an error or an info). What a view cannot see is reported as not
checked, never as passed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .scenario_values import check_scalar_map
from .whs_secrets import secret

STEP_KEYS = {"values", "press", "expect", "note"}
EXPECT_KEYS = {"page", "step", "title", "message_kind", "message", "fields", "labels"}


class StepError(ValueError):
    """A step list the runner refuses before running anything."""


@dataclass
class View:
    """What a backend can tell about one page. None: this backend cannot see it."""
    page: str | None  # Login, Menu or the protocol pattern; None: a work page in the form
    step: str | None  # the Process Guide step id ("" when none); None: not shown (see step_names)
    title: str = ""
    message_text: str = ""
    message_kind: str | None = ""  # None: there is a message but its kind is not visible
    fields: dict[str, Any] = field(default_factory=dict)  # name -> value
    labels: dict[str, str] = field(default_factory=dict)  # name -> label text
    buttons: list[tuple[str, str]] = field(default_factory=list)  # enabled buttons: (name, label)
    step_names: list[str] = field(default_factory=list)  # control names, to find a step when step is None
    password_fields: set[str] = field(default_factory=set)


def _text(value: Any, name: str) -> None:
    if not isinstance(value, str):
        raise StepError(f"{name}: expected text")


def _values(value: Any, name: str) -> None:
    check_scalar_map(value, name, StepError)


def check_steps(steps: Any) -> None:
    if not isinstance(steps, list) or not steps:
        raise StepError("steps is empty")
    for index, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            raise StepError(f"step {index}: an object with values/press/expect/note")
        unknown = set(step) - STEP_KEYS
        if unknown:
            raise StepError(f"step {index}: unknown keys {sorted(unknown)}")
        try:
            for name in ("press", "note"):
                if name in step and not (name == "press" and step[name] is None):
                    _text(step[name], name)
            if step.get("values") is not None:
                _values(step["values"], "values")
            expect = step.get("expect", {})
            if not isinstance(expect, dict):
                raise StepError("expect must be an object")
            unknown = set(expect) - EXPECT_KEYS
            if unknown:
                raise StepError(f"unknown expectations {sorted(unknown)}")
            for name in EXPECT_KEYS - {"fields", "labels"}:
                if name in expect:
                    _text(expect[name], f"expect.{name}")
            for name in ("fields", "labels"):
                if name in expect:
                    _values(expect[name], f"expect.{name}")
        except StepError as error:
            raise StepError(f"step {index}: {error}") from None



def check(view: View, expect: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(misses, expectations this view cannot show)."""
    misses: list[str] = []
    unseen: list[str] = []

    def differ(key: str, want: Any, got: Any) -> None:
        if want != got:
            misses.append(f"{key}: expected {want!r}, got {got!r}")

    if "page" in expect:
        if view.page is not None:
            differ("page", expect["page"], view.page)
        elif expect["page"] in ("Login", "Menu"):
            misses.append(f"page: expected {expect['page']!r}, got a work page")
        else:
            unseen.append("page (pattern of work pages)")
    if "step" in expect:
        want = str(expect["step"])
        if view.step is not None:
            differ("step", want, view.step)
        elif want not in view.step_names:
            prefix = re.sub(r"\d+$", "", want)
            others = [n for n in view.step_names if prefix and prefix != want and n.startswith(prefix)]
            if others:
                misses.append(f"step: expected {want!r}, the page has {others}")
            else:
                unseen.append("step (no control named after the step)")
    if "title" in expect:
        differ("title", expect["title"], view.title)
    if "message_kind" in expect:
        if view.message_kind is not None:
            differ("message_kind", expect["message_kind"], view.message_kind)
        elif not view.message_text:
            differ("message_kind", expect["message_kind"], "")
        else:
            unseen.append("message_kind (the form shows info and error messages alike)")
    if "message" in expect and str(expect["message"]).lower() not in view.message_text.lower():
        misses.append(f"message: expected to contain {expect['message']!r}, got {view.message_text!r}")
    for name, value in (expect.get("fields") or {}).items():
        actual = view.fields.get(name)
        if secret(name, name in view.password_fields):
            if value != actual:
                misses.append(f"field {name}: value differs (redacted)")
        else:
            differ(f"field {name}", value, actual)
    for name, value in (expect.get("labels") or {}).items():
        actual = view.labels.get(name)  # label controls carry their text in the label (S12 reason, S3 question)
        if actual is None or str(value).lower() not in actual.lower():
            if secret(name, name in view.password_fields):
                misses.append(f"label {name}: text differs (redacted)")
            else:
                misses.append(f"label {name}: expected to contain {value!r}, got {actual!r}")
    return misses, unseen


LOGOFF_STEPS_MAX = 12  # presses on the way out to the login page, in both modes
ACKNOWLEDGE = frozenset({"ok", "close"})  # an information page's only button, by name or label


def blocked_cancel(view: View, pressed: str) -> str | None:
    """A Cancel returned the same work page with a D365 message. Called only after comparing pages."""
    if view.page in ("Menu", "Login") or not view.message_text or view.message_kind not in ("error", None):
        return None
    if not any(name == pressed and (name.casefold().startswith("cancel") or label.casefold() == "cancel")
               for name, label in view.buttons):
        return None
    return (f"D365 returned the same work page after {pressed!r}: {view.message_text} "
            "Stop retrying this worker. Use another worker or have an operator review the work user session.")


def error_recovery_button(buttons: list[tuple[str, str]], menu: bool) -> str | None:
    """The standard Process Guide Cancel and menu exits observed after a WHS error."""
    for wanted in (("log off", "back") if menu else ("cancelexitprocess",)):
        matches = [name for name, _ in buttons if name.strip().casefold() == wanted]
        if matches:
            return matches[0] if len(matches) == 1 else None
    return None


def discards_staged_input(name: str, label: str, logoff_buttons: list[str]) -> bool:
    """Identify a direct Back, Cancel or Log off action during ordinary submission."""
    exit_names = {"back", "cancel", "cancelexitprocess", "cancelresetprocess", "log off"}
    exit_names.update(button.strip().casefold() for button in logoff_buttons)
    return not exit_names.isdisjoint((name.strip().casefold(), label.strip().casefold()))


def exit_button(buttons: list[tuple[str, str]], logoff_names: tuple[str, ...] = (),
                acknowledge: bool = False) -> str | None:
    """Prefer the discovered/configured logoff names; otherwise the English exit order.
    The button that leads out, by name or label: Log off, else Cancel (also process-guide
    CancelExitProcess / CancelResetProcess, labelled Cancel), else a "Leave ..." button (Verified
    Inbound's Leave document, the only way out of its scan pages, and the confirming button of its
    "Leave anyway?" page), else Done (a custom flow's S11 after a receipt: the receipt is already
    registered, Done only returns to S1), else Back. Leave before Back: on that confirmation page Back returns to the
    document (logoff went round in circles there, 2026-10-23). With `acknowledge` (the page has no
    input), the only button of an information page such as About is the way out when nothing matched,
    and only when it is labelled OK or Close: a lone menu entry, Continue or a custom "Confirm"/"Post"
    acts, it does not leave."""
    known = {name.strip().casefold() for name in logoff_names}
    for name, label in buttons:
        if known.intersection((name.strip().casefold(), label.strip().casefold())):
            return name
    plain = [(name, name.strip().lower(), label.strip().lower()) for name, label in buttons]
    for wanted in ("log off", "cancel"):
        for name, low, label in plain:
            if wanted in (low, label):
                return name
    for name, low, label in plain:
        if low.startswith("cancel") or label.startswith(("log off", "cancel")):
            return name
    for name, _, label in plain:
        if label.startswith("leave"):
            return name
    for name, low, label in plain:  # a custom flow's last page offers only Done (2026-10-27)
        if label == "done" or low.endswith("done"):
            return name
    back = next((name for name, low, label in plain if "back" in (low, label)), None)
    if back is None and acknowledge and len(buttons) == 1 and ACKNOWLEDGE.intersection(plain[0][1:]):
        # An information page (About: version, user, AOS) with no input and one button, OK: the
        # button only acknowledges it and returns to the menu (live, 2026-11-06: logoff was stuck).
        return buttons[0][0]
    return back
