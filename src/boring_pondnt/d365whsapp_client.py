"""d365whsapp client: Entra token, the mobile app service, one session per worker.

One worker has one server session (WHSWorkUserSession is keyed by user), so a
test run uses its own worker. Each worker gets a stable device id derived from
its name: a second device would take the session over.

Recovery (P0): when a reply is lost (timeout) or the server rejects the token,
the step may or may not have run. Never resend blindly: log in again, and the
server resumes the session at its last processed page. The result says so.
Failed logins are never retried: repeated failures disable the worker.
"""

from __future__ import annotations

import json
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Literal

from .d365_entra import EntraError, Response, TokenSource, Transport, read_dpapi_secret, urllib_transport
from .d365whsapp_protocol import (BUTTON_TYPES, Page, ProtocolError, ServiceError, build_request,
                                 parse_page, parse_service_error, validate_submission)
from .whs_steps import LOGOFF_STEPS_MAX, View, blocked_cancel, discards_staged_input, error_recovery_button, exit_button
from .whs_logoff import Items, LogoffItems, LookupError, LookupPending, LOOKUP_SECONDS, MAX_BYTES, configured_buttons, lookup_path, names_from_reply

SERVICE_PATH = "/api/services/WHSMobileAppServices/WHSMobileAppService"
STEP_TIMEOUT_DEFAULT = 300.0  # a confirm with work creation took > 28 s live
DEVICE_NAMESPACE = uuid.UUID("6f1c1d0e-3a52-4b8e-9f0b-776873617070")


class WhsError(Exception):
    """A failure the tool reports. `code`: a stable reason; `page`: the page, if any."""

    def __init__(self, code: str, message: str, page: Page | None = None, *,
                 status: Literal["refused", "failed"], **details: Any) -> None:
        super().__init__(message)
        if status not in ("refused", "failed"):
            raise ValueError("status must be refused or failed")
        self.code, self.message, self.page, self.status = code, message, page, status
        self.details = details
        if status == "failed":
            self.details.setdefault("effects", "unknown")


SESSION_BUSY = "ERROR_SESSION_BUSY"  # the server still runs an earlier request of this worker


def step_running(seconds: float | None = None) -> WhsError:
    waited = f"no reply within {seconds:.0f} s and " if seconds else ""
    return WhsError("step_running",
                    f"{waited}a step of this worker is still running in D365; call whs_login for this worker "
                    "again in a few seconds: the session resumes at the step's result", status='failed')


@dataclass
class Config:
    aos_url: str
    tenant: str
    client_id: str
    secret_file: str = ""
    company: str = ""  # no built-in company: whs_login(company=...) or this default
    step_timeout: float = STEP_TIMEOUT_DEFAULT
    logoff_buttons: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.logoff_buttons = configured_buttons(self.logoff_buttons)
        if not str(self.aos_url).lower().startswith("https://"):
            raise ValueError("aos_url must be an https:// URL (the bearer token goes there)")

    @classmethod
    def load(cls, path: Path) -> "Config":
        data = json.loads(path.read_text(encoding="utf-8-sig"))  # PowerShell 5 Set-Content writes a BOM
        known = {k: data[k] for k in ("aos_url", "tenant", "client_id", "secret_file", "company", "step_timeout", "logoff_buttons")
                 if k in data}
        return cls(**known)



def device_id_for(worker: str) -> str:
    return "{" + str(uuid.uuid5(DEVICE_NAMESPACE, f"d365whsapp:{worker.upper()}")).upper() + "}"


@dataclass
class WorkerSession:
    worker: str
    company: str
    device_id: str
    password: str = field(repr=False, default="")
    page: Page | None = None
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


class WhsClient:
    def __init__(self, config: Config, transport: Transport = urllib_transport,
                 secret: Callable[[], str] | None = None) -> None:
        self.config, self.transport = config, transport
        credentials = secret or (lambda: read_dpapi_secret(config.secret_file))
        self.tokens = TokenSource(config.tenant, config.client_id, f"{config.client_id}/.default", transport, credentials)
        self.data_tokens = TokenSource(config.tenant, config.client_id, config.aos_url.rstrip("/") + "/.default",
                                       transport, credentials)
        self.logoff_items = LogoffItems(config.logoff_buttons)
        self.sessions: dict[str, WorkerSession] = {}
        self._lock = threading.Lock()
        self.call_timeout: float | None = None  # a single call's limit (the Pond's budget); a run's step: step_timeout

    # --- the service -------------------------------------------------------
    def call(self, method: str, payload: dict[str, Any], timeout: float | None = None) -> str:
        url = self.config.aos_url.rstrip("/") + f"{SERVICE_PATH}/{method}"
        try:
            token = self.tokens.get()
        except EntraError as error:
            raise WhsError(error.code, error.message,
                           status="refused" if error.dispatch_started is False else "failed",
                           **error.details) from None
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        limit = timeout or self.call_timeout or self.config.step_timeout
        try:
            response = self.transport(url, headers, json.dumps(payload).encode(), limit)
        except (socket.timeout, TimeoutError) as exc:
            raise WhsError("timeout", f"no reply within {limit:.0f} s: {exc}", status='failed') from None
        except OSError as exc:
            raise WhsError("unreachable", f"AOS not reachable: {exc}", status='failed') from None
        if response.status == 401:
            self.tokens.invalidate(token)  # never sent again; a step is not repeated (it may have run)
        if response.status != 200:
            error = parse_service_error(response.status, response.text)
            raise WhsError(error.code or f"http_{response.status}", error.message, status='failed')
        try:
            value = json.loads(response.text)
        except ValueError:
            raise WhsError("bad_reply", f"reply is not JSON: {response.text[:200]}", status='failed') from None
        return value

    def exchange(self, xml: str, company: str, timeout: float | None = None) -> Page:
        reply = self.call("getNextFormHandHeld", {"_xml": xml, "_dataAreaId": company}, timeout)
        if not isinstance(reply, str):
            raise WhsError("bad_reply", "getNextFormHandHeld did not return a string", status='failed')
        try:
            return parse_page(reply)
        except ProtocolError as exc:
            raise WhsError("bad_reply", str(exc), status='failed') from None

    def companies(self) -> list[dict[str, str]]:
        reply = self.call("getCompanies", {}, timeout=60)
        return [{"id": c.get("dataArea", ""), "name": c.get("name", "")} for c in reply or []]

    # --- sessions ----------------------------------------------------------
    def session(self, worker: str) -> WorkerSession:
        with self._lock:
            found = self.sessions.get(worker.strip().upper())
        if found is None:
            raise WhsError("no_session", f"worker {worker} is not logged in here; call whs_login first", status='refused')
        return found

    def login(self, worker: str, password: str, company: str | None = None) -> tuple[Page, bool]:
        """Log in; returns the page and whether the server resumed an existing session."""
        company = (company or self.config.company).strip()
        if not company:
            raise WhsError("no_company", "no company: pass company to whs_login or set \"company\" in d365whsapp.json", status='refused')
        key = worker.strip().upper()
        with self._lock:
            session = self.sessions.get(key)
            if session is None or session.company != company:
                session = WorkerSession(worker=worker, company=company, device_id=device_id_for(worker))
                self.sessions[key] = session
        with session.lock:
            page = self._login(session, password)
            session.password = password
            return page, not page.is_login and page.pattern != "Menu"

    def _login(self, session: WorkerSession, password: str) -> Page:
        try:
            return self._login_once(session, password)
        except WhsError as exc:
            if exc.code == SESSION_BUSY:
                raise step_running() from None
            raise

    def _login_once(self, session: WorkerSession, password: str) -> Page:
        if session.page is not None and session.page.staged_values:
            session.page = replace(session.page, staged_values={})
        login_page = self.exchange("", session.company)
        if not login_page.is_login:
            raise WhsError("unexpected_page", f"expected the login page, got {login_page.pattern}", login_page, status='failed')
        try:
            request = build_request(login_page, {"UserId": session.worker, "Password": password}, "Login",
                                    device_id=session.device_id)
        except ProtocolError as exc:
            raise WhsError(exc.code, str(exc), login_page, status='failed') from None
        page = self.exchange(request, session.company)
        if page.is_login:
            session.page = None
            text = page.message["text"] if page.message else "login refused"
            raise WhsError("login_failed", f"{text} (not retried: repeated failures disable the worker)", page, status='failed')
        session.page = page
        return page

    def submit(self, worker: str, values: dict[str, str] | None, press: str | None,
               timeout: float | None = None, *, include_staged: bool = True) -> tuple[Page, bool]:
        """Stage inputs locally, or send one button press with the inputs on its page."""
        session = self.session(worker)
        with session.lock:
            current = session.page
            if current is None:
                raise WhsError("no_session", f"worker {worker} has no current page; call whs_login", status='refused')
            try:
                if press is None and (values or current.staged_values):
                    staged = current.staged_values | (values or {})
                    validate_submission(current, staged)
                    session.page = replace(current, staged_values=staged, choice_readback={})
                    return session.page, False
                button = current.control(press) if press is not None else None
                leaving = button is not None and discards_staged_input(
                    button.name, button.label, self.logoff_items.buttons)
                pending = current.staged_values if include_staged and not leaving else {}
                submitted = pending | (values or {})
                request = build_request(current, submitted, press, device_id=session.device_id)
            except ProtocolError as exc:
                raise WhsError(exc.code, str(exc), current, status='refused') from None
            if current.staged_values:
                # A sent request may have run even if its reply is missing.
                session.page = replace(current, staged_values={}, choice_readback={})
            try:
                page = self.exchange(request, session.company, timeout)
            except WhsError as exc:
                if exc.status == "refused":
                    session.page = current  # the request was refused before dispatch
                if exc.code == "REQUEST_XML_TAMPERING":
                    raise  # the session is intact; the current page still holds
                if exc.code == SESSION_BUSY:
                    raise step_running() from None
                if exc.code == "MULTI_DEVICE_USER_LOGIN":
                    # another device (a person's handheld, another host) now holds this worker: never take it back
                    with self._lock:
                        if self.sessions.get(worker.strip().upper()) is session:
                            self.sessions.pop(worker.strip().upper(), None)
                    raise WhsError("session_taken", f"another device holds worker {worker}'s session; nothing was "
                                   "retried. whs_login explicitly if this one should take it over", status='failed') from None
                if exc.code in ("timeout", "REQUEST_SESSION_TOKEN_ERROR") and session.password:
                    try:
                        page = self._login(session, session.password)
                    except WhsError as again:
                        if again.code == "step_running" and exc.code == "timeout":
                            raise step_running(self.config.step_timeout) from None
                        raise
                    return page, True
                raise
            page.choice_readback = _choice_readback(current, page, submitted)
            session.page = page
            if page.is_login:  # the server ended the session (log off, or an unreadable request)
                with self._lock:
                    self.sessions.pop(worker.strip().upper(), None)
            return page, False

    def _logoff_names(self, company: str) -> tuple[str, ...]:
        path = lookup_path(company)
        deadline = time.monotonic() + LOOKUP_SECONDS
        try:
            token = self.data_tokens.get(deadline=deadline)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LookupError("OData lookup deadline expired")
            response = self.transport(
                self.config.aos_url.rstrip("/") + path,
                {"Authorization": f"Bearer {token}", "Accept": "application/json"}, None,
                remaining, method="GET", max_bytes=MAX_BYTES,
                allow_redirects=False)
        except EntraError as error:
            raise LookupError(f"Entra {error.code}") from None
        except (OSError, TimeoutError):
            raise LookupError("OData request failed or timed out") from None
        return names_from_reply(response.status, response.text, response.truncated)

    def logoff(self, worker: str) -> Page | None:
        """Cancel/Back to the main menu and press Log off. Ends the local session either way, except while
        discovery is pending or the same exit returned the same page."""
        session = self.session(worker)
        page = session.page
        recovering = (page is not None and page.pattern not in ("Menu", "Login")
                      and (page.message or {}).get("kind") == "error")
        items = None
        keep = False
        last = None
        try:
            for _ in range(LOGOFF_STEPS_MAX):
                if page is None or page.is_login:
                    return page
                buttons = view_of(page).buttons
                direct = error_recovery_button(buttons, page.pattern == "Menu") if recovering else None
                if items is None and direct is None:
                    try:
                        items = self.logoff_items.get(session.company, worker, self._logoff_names)
                    except LookupPending as pending:
                        keep = True
                        raise WhsError("retry_later", pending.during_exit(last is not None), page,
                                       status="refused" if last is None else "failed") from None
                evidence = items or Items(failure="discovery deferred while using the visible exit")
                press = direct or exit_button(buttons, evidence.names + tuple(self.logoff_items.buttons),
                                    acknowledge=page.pattern not in ("Menu", "Login") and not page.inputs()
                                    and "?" not in str(page.summary().get("title", "")) + str((page.message or {}).get("text", "")))
                # never a menu entry, never the OK that answers a question ("Complete work?")
                if press is None:
                    raise WhsError("stuck", items.stuck(buttons, self.logoff_items.buttons) +
                                   "; the server session stays there and resumes at the next whs_login", page, status='failed')
                seen = (page.pattern, page.step.get("id", ""), str(page.summary().get("title", "")), tuple(buttons), press)
                if seen == last:  # the same button on the same page again: it does not lead out
                    keep = True
                    reason = blocked_cancel(view_of(page), press)
                    if reason:
                        raise WhsError("stuck_server_state", reason, page, status="failed")
                    raise WhsError("stuck", f"{press!r} did not leave this page; not pressed again. " +
                                   evidence.stuck(buttons, self.logoff_items.buttons) +
                                   "; the session stays there", page, status='failed')
                last = seen
                page, _ = self.submit(worker, None, press, include_staged=False)
            raise WhsError("stuck", f"not logged off after {LOGOFF_STEPS_MAX} steps; " +
                           evidence.stuck(view_of(page).buttons, self.logoff_items.buttons), page, status='failed')
        except WhsError as error:
            if error.status == "refused" and not keep:
                # This call still ends the local session in finally. A safe inner
                # refusal cannot claim the whole logoff changed nothing.
                raise WhsError(error.code, error.message, error.page,
                               status="failed", **error.details) from None
            raise
        finally:
            if not keep:
                with self._lock:
                    if self.sessions.get(worker.strip().upper()) is session:  # not one a new whs_login made
                        self.sessions.pop(worker.strip().upper(), None)


def _choice_readback(before: Page, after: Page, submitted: dict[str, str]) -> dict[str, dict[str, str | None]]:
    """Report only the returned selection of a uniquely identified combobox on the same workflow."""
    same_workflow = (before.pattern, before.menu_item, before.title) == (after.pattern, after.menu_item, after.title)
    if (before.control("Quarantine") and before.step.get("id") in ("UOM", "Confirmation")
            and after.step.get("id") == "LocOrLP"):
        same_workflow = False  # the scan page shows defaults for the next license plate
    report: dict[str, dict[str, str | None]] = {}
    for name, requested in submitted.items():
        original = before.control(name)
        if original is None or original.type != "combobox":
            continue
        matches = [control for control in after.controls if control.name == name] if same_workflow else []
        selected = (matches[0].selected or None) if len(matches) == 1 and matches[0].type == "combobox" else None
        state = "unavailable" if selected is None else ("matched" if selected == requested else "different")
        report[name] = {"requested": requested, "selected": selected, "state": state}
    return report


def view_of(page: Page) -> View:
    """The protocol page as whs_steps sees it: everything is visible."""
    return View(
        page=page.pattern,
        step=page.step.get("id", ""),
        title=str(page.summary().get("title", "")),
        message_text=(page.message or {}).get("text", ""),
        message_kind=(page.message or {}).get("kind", ""),
        fields={c.name: c.selected if c.type == "combobox" else c.data for c in page.controls} | page.staged_values,
        password_fields={c.name for c in page.controls if c.type == "password"},
        labels={c.name: c.label for c in page.controls},
        buttons=[(c.name, c.label) for c in page.controls if c.enabled and c.type in BUTTON_TYPES],
    )
