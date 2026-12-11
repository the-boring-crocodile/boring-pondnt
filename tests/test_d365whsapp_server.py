"""d365whsapp MCP tools over a fake AOS (recorded pages)."""

from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET

import pytest

from boring_pondnt.d365_entra import Response
from boring_pondnt.d365whsapp_client import WhsClient
from boring_pondnt.d365whsapp_protocol import parse_page
from boring_pondnt.d365whsapp_server import create_server
from test_d365whsapp_client import CONFIG, FakeAos, match_expectation, sample


def call(server, name, args=None):
    result = asyncio.run(server.call_tool(name, args or {}))
    blocks = result[0] if isinstance(result, tuple) else result
    content = blocks.content if hasattr(blocks, "content") else blocks
    text = content[0].text
    assert "s3cret" not in text
    return getattr(blocks, "is_error", False), json.loads(text)


def server_for(fake, tmp_path, **kw):
    from dataclasses import replace
    client = WhsClient(replace(CONFIG), transport=fake, secret=lambda: "s3cret")
    return create_server(client, tmp_path, log_calls=True, **kw)


def test_tools_published(tmp_path):
    server = server_for(FakeAos(), tmp_path)
    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}
    listed = json.dumps([t.model_dump(by_alias=True, exclude_none=True) for t in tools],
                        ensure_ascii=False, separators=(",", ":"))
    assert len(listed) <= 4_979  # 3,979 + 1,000
    assert names == {"whs_login", "whs_screen", "whs_submit", "whs_logoff", "whs_run_scenario",
                     "whs_wait", "whs_log", "whs_scenario_receipt"}


def test_login_submit_screen(tmp_path):
    server = server_for(FakeAos("login.xml", "menu-main.xml", "menu-inbound.xml"), tmp_path)
    error, page = call(server, "whs_login", {"worker": "whsapp01", "password": "1"})
    assert not error and page["page"] == "Menu" and page["worker"] == "WHSAPP01" and not page["resumed"]
    error, page = call(server, "whs_submit", {"worker": "WHSAPP01", "press": "Inbound"})
    assert not error and page["title"] == "Inbound" and "Purchase Receive" in page["buttons"]
    error, screen = call(server, "whs_screen", {"worker": "WHSAPP01"})
    assert not error and screen == page
    log = (tmp_path / "calls-d365whsapp.jsonl").read_text()
    assert '"1"' not in log and "password" not in log  # argument text is never logged


@pytest.mark.parametrize("expected", [" 24 ", "99", " "])
def test_native_login_checks_reported_warehouse(tmp_path, expected):
    fake = FakeAos("login.xml", "menu-main.xml")
    server = server_for(fake, tmp_path)
    who = {"worker": "WHSAPP01"}
    error, out = call(server, "whs_login", {**who, "password": "1", "expected_warehouse": expected})
    if not expected.strip():
        assert error and out["code"] == "invalid_request" and not fake.requests
    elif expected.strip() == "24":
        assert not error and out["warehouse"] == "24" and out["warehouse_verified"] is True
        assert len(fake.requests) == 2
    else:
        assert error and out["code"] == "conflict" and out["reason"] == "warehouse_mismatch"
        assert out["actual_warehouse"] == "24" and out["expected_warehouse"] == "99"
        assert out["logged_in"] is True and out["warehouse_verified"] is False
        error, current = call(server, "whs_screen", who)
        assert not error and current["warehouse"] == "24"
        assert len(fake.requests) == 2


def test_native_login_without_reported_warehouse_fails_the_check(tmp_path):
    current = parse_page(sample("menu-main.xml")).root
    warehouse = current.find("Warehouse")
    assert warehouse is not None
    current.remove(warehouse)
    fake = FakeAos("login.xml", (200, json.dumps(ET.tostring(current, encoding="unicode"))))
    server = server_for(fake, tmp_path)
    error, out = call(server, "whs_login", {"worker": "WHSAPP01", "password": "1", "expected_warehouse": "24"})
    assert error and out["reason"] == "warehouse_unverified" and out["logged_in"] is True
    assert len(fake.requests) == 2


def test_unusable_token_reply_maps_to_d365whsapp_failure(tmp_path):
    requests = []

    def transport(url, *args):
        requests.append(url)
        return Response(200, "{}")

    server = server_for(transport, tmp_path)
    error, outcome = call(server, "whs_login", {"worker": "whsapp01", "password": "1"})
    assert error and outcome["status"] == "failed" and outcome["code"] == "token_failed"
    assert outcome["message"] == "Entra returned an unusable token reply"
    assert requests == ["https://login.microsoftonline.com/tenant.example/oauth2/v2.0/token"]


def test_refusals_and_failures(tmp_path):
    status, body = sample("error-tampering.txt").split(" ", 2)[1:]
    server = server_for(FakeAos("login.xml", "menu-main.xml", (int(status), body)), tmp_path)
    error, outcome = call(server, "whs_screen", {"worker": "WHSAPP01"})
    assert error and outcome["status"] == "refused" and outcome["code"] == "no_session"
    call(server, "whs_login", {"worker": "WHSAPP01", "password": "1"})
    error, outcome = call(server, "whs_submit", {"worker": "WHSAPP01", "values": {"Main": "x"}})
    assert error and outcome["status"] == "refused" and "not an input field" in outcome["message"]
    assert outcome["page"]["page"] == "Menu"
    error, outcome = call(server, "whs_submit", {"worker": "WHSAPP01", "press": "Inbound"})
    assert error and outcome["status"] == "failed" and outcome["code"] == "upstream_error"
    assert outcome["vendor_code"] == "REQUEST_XML_TAMPERING"


def test_scenario_with_expectations(tmp_path):
    fake = FakeAos("login.xml", "menu-main.xml", "menu-inbound.xml", "poreceive-ponum.xml", "poreceive-ponum-error.xml")
    server = server_for(fake, tmp_path)
    call(server, "whs_login", {"worker": "WHSAPP01", "password": "1"})
    error, run = call(server, "whs_run_scenario", {"worker": "WHSAPP01", "steps": [
        {"press": "Inbound", "expect": {"page": "Menu", "title": "Inbound"}},
        {"press": "Purchase Receive", "expect": {"step": "PONum"}},
        {"values": {"PONum": "00000050"}, "press": "OK", "expect": {"step": "ItemId"}},
        {"press": "Cancel"},
    ]})
    assert not error and run["ok"] is False
    assert [s.get("mismatch") is None for s in run["steps"]] == [True, True, False]  # stopped at step 3
    assert run["steps"][2]["message"]["kind"] == "error"
    assert run["final"]["step"]["id"] == "PONum"


def test_secret_field_expectations_use_internal_values(tmp_path):
    page = parse_page(sample("poreceive-confirm.xml"))
    ET.SubElement(page.root.find("Controls"), "Control", name="SessionToken", controlType="text",
                  enabled="1", data="fixture-server-value", selected="fixture-selected-value")
    fixture = ET.tostring(page.root, encoding="unicode")
    server = server_for(FakeAos("login.xml", (200, json.dumps(fixture))), tmp_path)
    who = {"worker": "WHSAPP01"}
    assert not call(server, "whs_login", {**who, "password": "1"})[0]

    error, run = call(server, "whs_run_scenario", {**who, "steps": [
        {"values": {"SessionToken": "fixture-staged-value"},
         "expect": {"fields": {"SessionToken": "fixture-staged-value"}}},
        {"expect": {"fields": {"SessionToken": "fixture-different-value"}}},
    ]})
    assert not error and not run["ok"]
    assert "mismatch" not in run["steps"][0]
    assert run["steps"][1]["mismatch"] == ["field SessionToken: value differs (redacted)"]
    assert run["final"]["staged_values"] == {"SessionToken": "***"}
    error, outcome = call(server, "whs_submit", {**who, "press": "MissingButton"})
    assert error
    field = next(c for c in outcome["page"]["controls"] if c["name"] == "SessionToken")
    assert field["data"] == field["selected"] == "***"
    error, log = call(server, "whs_log", who)
    assert not error
    for value in ("server", "selected", "staged", "different"):
        assert f"fixture-{value}-value" not in json.dumps([run, outcome, log])


def test_native_staged_choices_are_local_until_pressed(tmp_path):
    page = parse_page(sample("poreceive-confirm.xml"))
    uom = page.root.find("./Controls/Control[@name='UOM']")
    assert uom is not None
    uom.set("data", "pcs||box")
    uom.set("selected", "pcs")
    fixture = ET.tostring(page.root, encoding="unicode")
    fake = FakeAos("login.xml", (200, json.dumps(fixture)), (200, json.dumps(fixture)))
    server = server_for(fake, tmp_path)
    who = {"worker": "WHSAPP01"}
    assert not call(server, "whs_login", {**who, "password": "1"})[0]

    error, before = call(server, "whs_submit", {**who, "values": {"Qty": "3"}})
    assert not error and before["staged_values"] == {"Qty": "3"}
    error, refusal = call(server, "whs_submit", {**who, "values": {"UOM": "bo"}})
    assert error and refusal["code"] == "not_found"
    error, run = call(server, "whs_run_scenario", {**who, "steps": [
        {"values": {"UOM": "box"}, "expect": {"fields": {"UOM": "box", "Qty": "3"}}},
    ]})
    assert not error and run["ok"] and set(run["steps"][0]["staged_fields"]) == {"UOM", "Qty"}
    assert len(fake.requests) == 2
    error, receipt = call(server, "whs_scenario_receipt", who)
    assert not error and receipt["steps"][0]["effect"] == "none"

    error, current = call(server, "whs_screen", who)
    assert not error and current["staged_values"] == {"Qty": "3", "UOM": "box"}
    uom = next(c for c in current["controls"] if c["name"] == "UOM")
    assert uom["data"] == "pcs||box" and uom["selected"] == "pcs"

    error, next_page = call(server, "whs_submit", {**who, "press": "OK", "values": {"Qty": "4"}})
    assert not error and "staged_values" not in next_page and len(fake.requests) == 3
    choices = {"UOM": {"requested": "box", "selected": "pcs", "state": "different"}}
    assert next_page["choice_readback"] == choices
    error, reread = call(server, "whs_screen", who)
    assert not error and reread["choice_readback"] == choices
    error, draft = call(server, "whs_submit", {**who, "values": {"UOM": "pcs"}})
    assert not error and "choice_readback" not in draft and draft["staged_values"] == {"UOM": "pcs"}
    request = parse_page(fake.requests[-1]["_xml"])
    assert request.control("Qty").data == "4" and request.control("OK").data == "1"
    assert request.control("UOM").data == "box" and request.control("UOM").selected == "pcs"
    assert match_expectation(parse_page(fixture), {"fields": {"UOM": "pcs"}}) == []


def test_scenario_refuses_bad_steps_before_running(tmp_path):
    fake = FakeAos("login.xml", "menu-main.xml")
    server = server_for(fake, tmp_path)
    call(server, "whs_login", {"worker": "WHSAPP01", "password": "1"})
    error, outcome = call(server, "whs_run_scenario", {"worker": "WHSAPP01", "steps": [{"press": "Inbound", "click": 1}]})
    assert error and outcome["status"] == "refused" and "unknown keys" in outcome["message"]
    assert len(fake.requests) == 2


def test_call_budget_caps_single_calls_but_not_a_runs_steps(tmp_path):
    server = server_for(FakeAos(), tmp_path, call_budget=60.0)
    client = server._d365whsapp_client
    assert client.call_timeout == 55.0 and client.config.step_timeout == 300.0


def test_scenario_variables_and_notes(tmp_path):
    fake = FakeAos("login.xml", "menu-main.xml", "menu-inbound.xml")
    server = server_for(fake, tmp_path)
    call(server, "whs_login", {"worker": "WHSAPP01", "password": "1"})
    error, result = call(server, "whs_run_scenario", {"worker": "WHSAPP01", "variables": {"menu": "Inbound"},
                                                       "steps": [{"press": "${menu}", "note": "to Inbound",
                                                                  "expect": {"title": "${menu}"}}]})
    assert not error and result["ok"] and result["steps"][0]["page"] == "Menu"
    error, outcome = call(server, "whs_run_scenario", {"worker": "WHSAPP01", "variables": {"a": "1"},
                                                        "steps": [{"press": "${b}"}]})
    assert error and outcome["status"] == "refused" and "unknown variable" in outcome["message"]


class SlowAos(FakeAos):
    def __call__(self, url, headers, body, timeout):
        import time
        if "login.microsoftonline.com" not in url and self.requests:  # login is quick, steps are slow
            time.sleep(0.25)
        return super().__call__(url, headers, body, timeout)


def test_long_scenario_answers_running_and_is_collected(tmp_path):
    fake = SlowAos("login.xml", "menu-main.xml", "menu-inbound.xml", "poreceive-ponum.xml", "poreceive-ponum.xml")
    server = server_for(fake, tmp_path, call_budget=5.3)  # 0.3 s to answer within, like 25 s of a 30 s Pond call
    call(server, "whs_login", {"worker": "WHSAPP01", "password": "1"})
    error, run = call(server, "whs_run_scenario", {"worker": "WHSAPP01", "steps": [
        {"press": "Inbound", "note": "n1"}, {"press": "Purchase Receive"}, {"press": "Cancel"}]})
    assert not error and run["status"] == "running" and run["worker"] == "WHSAPP01" and run["steps_done"] <= 2
    error, outcome = call(server, "whs_submit", {"worker": "WHSAPP01", "press": "OK"})
    assert error and outcome["code"] == "busy" and "whs_wait" in outcome["message"]
    error, outcome = call(server, "whs_run_scenario", {"worker": "WHSAPP01", "steps": [{"press": "OK"}]})
    assert error and outcome["code"] == "busy"
    result = run
    for _ in range(20):
        error, result = call(server, "whs_wait", {"worker": "WHSAPP01", "seconds": 0.5})
        if result.get("status") != "running":
            break
    assert not error and result["ok"] is True and len(result["steps"]) == 3 and result["steps"][0]["note"] == "n1"
    assert result["run_id"] == run["run_id"]
    error, receipt = call(server, "whs_scenario_receipt", {"worker": "whsapp01", "run_id": run["run_id"]})
    assert not error and receipt["ok"] is True and receipt["steps_done"] == 3 and receipt["run_state"] == "completed"
    assert "n1" not in json.dumps(receipt["steps"])
    assert call(server, "whs_scenario_receipt", {"worker": "WHSAPP01"}) == (False, receipt)
    error, isolated = call(server, "whs_scenario_receipt", {"worker": "WHSAPP02", "run_id": run["run_id"]})
    assert error and isolated["code"] == "not_found"
    assert call(server, "whs_wait", {"worker": "WHSAPP01"}) == (False, receipt)


@pytest.mark.parametrize("vendor_cause, live_code, receipt_code", [
    ("ERROR_SESSION_BUSY", "step_running", "step_running"),
    ("ERROR_OTHER_FIXTURE", "ERROR_OTHER_FIXTURE", "upstream_error"),
])
def test_scenario_receipt_keeps_safe_step_causes(tmp_path, vendor_cause, live_code, receipt_code):
    fake = FakeAos("login.xml", "menu-main.xml", (500, f"Fixture error {vendor_cause}"))
    server = server_for(fake, tmp_path)
    who = {"worker": "WHSAPP01"}
    assert not call(server, "whs_login", {**who, "password": "1"})[0]

    error, run = call(server, "whs_run_scenario", {**who, "steps": [{"press": "Inbound"}]})
    assert not error and not run["ok"] and run["steps"][0]["error"] == live_code
    error, receipt = call(server, "whs_wait", who)
    assert not error and receipt["run_id"] == run["run_id"]
    assert receipt["steps"] == [{"step": 1, "op": "submit", "effect": "unknown", "error": receipt_code}]
    assert vendor_cause not in json.dumps(receipt)


def test_short_scenario_answers_directly(tmp_path):
    fake = FakeAos("login.xml", "menu-main.xml", "menu-inbound.xml")
    server = server_for(fake, tmp_path, call_budget=30)
    call(server, "whs_login", {"worker": "WHSAPP01", "password": "1"})
    error, run = call(server, "whs_run_scenario", {"worker": "WHSAPP01", "steps": [{"press": "Inbound"}]})
    assert not error and run["ok"] is True and "status" not in run
    error, recovered = call(server, "whs_scenario_receipt", {"worker": "whsapp01"})
    assert not error and recovered["run_id"] == run["run_id"] and recovered["steps_done"] == 1
    assert len(fake.requests) == 3  # login token, login, one submitted step
    assert call(server, "whs_wait", {"worker": "WHSAPP01"}) == (False, recovered)
    error, outcome = call(server, "whs_wait", {"worker": "WHSAPP02"})
    assert error and outcome["code"] == "no_run"


# --- Review finding F2: collectors and admission ---------------------------------------------------------------

def test_an_old_collector_does_not_remove_a_newer_run():
    """Two collectors wait for run A; one collects it, run B starts; the late collector of A
    returns A and leaves B registered (the worker stays busy for B)."""
    import threading
    from boring_pondnt.d365whsapp_server import ScenarioRuns
    from boring_service_kit.outcomes import Refused
    runs = ScenarioRuns(budget=None)
    a_go, b_go = threading.Event(), threading.Event()
    entry_started = threading.Event()

    def run_a(transcript):
        entry_started.set()
        a_go.wait(5)
        return {"run": "A"}
    first = {}
    t1 = threading.Thread(target=lambda: first.update(r=runs.start("w1", run_a)))
    t1.start()
    assert entry_started.wait(5)
    with runs.runs.lock:
        entry_a = runs.runs.peek("W1")
    late = {}
    late_gate = threading.Event()
    original = runs._answer

    def slow_answer(key, entry, limit):  # a collector that took A's reference, delayed until B runs
        entry.future.result(timeout=5)
        late_gate.wait(5)
        return original(key, entry, limit)
    t2 = threading.Thread(target=lambda: late.update(r=slow_answer("W1", entry_a, 5)))
    t2.start()
    a_go.set()
    t1.join(5)
    assert first["r"] == {"run": "A"}
    b_started = threading.Event()

    def run_b(transcript):
        b_started.set()
        b_go.wait(5)
        return {"run": "B"}
    runs.budget = 0.05
    assert runs.start("w1", run_b)["status"] == "running"
    late_gate.set()
    t2.join(5)
    assert late["r"] == {"run": "A"}  # the same result for a collector of the same run
    assert runs.runs.get("W1") not in (None, entry_a)  # B is still registered
    try:
        with runs.acting("w1"):
            raise AssertionError("acting while B runs")
    except Refused as refused:
        assert refused.code == "busy"
    b_go.set()
    runs.budget = None
    assert runs.wait("w1", 5) == {"run": "B"}


def test_a_scenario_cannot_start_while_an_acting_call_runs():
    import threading
    from boring_pondnt.d365whsapp_server import ScenarioRuns
    from boring_service_kit.outcomes import Refused
    runs = ScenarioRuns(budget=None)
    inside, leave = threading.Event(), threading.Event()

    def manual():
        with runs.acting("w1"):
            inside.set()
            leave.wait(5)
    t = threading.Thread(target=manual)
    t.start()
    assert inside.wait(5)
    try:
        runs.start("w1", lambda transcript: {"ok": True})
        raise AssertionError("scenario admitted during a manual step")
    except Refused as refused:
        assert refused.code == "busy" and "step in progress" in refused.message
    leave.set()
    t.join(5)
    assert runs.start("w1", lambda transcript: {"ok": True}) == {"ok": True}
    assert not runs.active


def test_tool_schemas_are_strict_for_copilot(tmp_path):
    from strict_schema import assert_copilot_accepts
    assert_copilot_accepts(asyncio.run(server_for(FakeAos(), tmp_path).list_tools()))


# --- mode form (D38): the same tools over the in-form simulator, through d365web's WebClient ----------

class FakeWeb:
    """Stands in for WebClient and the form backend's browser operations: form pages as
    d365web_whsform reads them (form_server binds them in place of FormBackend's _op_*)."""

    def __init__(self, *pages):
        from types import SimpleNamespace
        from boring_pondnt import d365web_whsform as whsform
        self.pages = [whsform.page_from_form(p) for p in pages]
        self.whs_tabs: dict = {}
        self.runs = SimpleNamespace(get=lambda key: None)  # every fake step answers at once
        self.config = SimpleNamespace(step_timeout=600.0)
        self.budget = 25.0
        self.calls: list = []

    def settle(self):
        pass

    def call(self, label, fn, budget=None, owner=None):
        self.budget_given = budget
        return fn()

    def _next(self, *call):
        self.calls.append(call)
        return self.pages.pop(0)

    def whs_login(self, worker, password, company=None):
        if password == "wrong":
            from boring_pondnt.d365web_client import D365WebError
            raise D365WebError("login_failed", "login refused", status='failed')
        self.whs_tabs[worker.upper()] = object()
        return self._next("login", worker, company)

    def whs_submit(self, worker, values=None, press=None):
        return self._next("submit", worker, values, press, self.budget_given)

    def whs_screen(self, worker):
        return self._next("screen", worker)

    def whs_logoff(self, worker):
        self.whs_tabs.pop(worker.upper(), None)
        return self._next("logoff", worker)


FORM_MENU = {"caption": "Menu", "controls": [{"name": "MenuLabel", "role": "Label", "text": "Main Menu"},
                                             {"name": "Inbound", "role": "CommandButton", "text": "Inbound"},
                                             {"name": "Log off", "role": "CommandButton", "text": "Log off"}]}
FORM_S1 = {"caption": "Demo receiving", "controls": [
    {"name": "error", "role": "Label", "text": "No inbound document found"},
    {"name": "DemoPageS1", "role": "Label", "text": "Scan document or license plate"},
    {"name": "DemoScanId", "role": "Input", "value": "", "label": "Scan document or license plate"},
    {"name": "OK", "role": "CommandButton", "text": "OK"}]}
FORM_LOGIN = {"caption": "Login", "controls": [{"name": "UserId", "role": "Input", "value": ""},
                                               {"name": "Password", "role": "Input", "value": ""}]}


def form_server(tmp_path, *pages, **kw):
    from boring_pondnt.d365whsapp_backends import FormBackend
    web = FakeWeb(*pages)
    backend = FormBackend(web)
    backend.tabs = web.whs_tabs
    backend._op_login, backend._op_submit = web.whs_login, web.whs_submit
    backend._op_screen, backend._op_logoff = web.whs_screen, web.whs_logoff
    return web, create_server(backend, tmp_path, log_calls=True, **kw)


def test_both_modes_publish_the_same_tools_and_say_which_answers(tmp_path):
    app = server_for(FakeAos(), tmp_path / "app")
    _, form = form_server(tmp_path / "form")
    tools = lambda s: {t.name: t.input_schema for t in asyncio.run(s.list_tools())}
    assert tools(app) == tools(form)
    assert "Mode app" in app.instructions and "Mode form" in form.instructions and "not_checked" in form.instructions


def test_form_mode_results_carry_mode_and_not_checked(tmp_path):
    web, server = form_server(tmp_path, FORM_MENU, FORM_S1, FORM_S1, FORM_LOGIN, call_budget=30)
    error, page = call(server, "whs_login", {"worker": "whsapp05", "password": "1"})
    assert not error and page == {"mode": "form", "worker": "WHSAPP05", "resumed": False, "page": "Menu",
                                  "caption": "Menu", "title": "Main Menu", "buttons": ["Inbound", "Log off"],
                                  "labels": {"MenuLabel": "Main Menu"}}
    error, run = call(server, "whs_run_scenario", {"worker": "WHSAPP05", "steps": [
        {"press": "Inbound", "expect": {"page": "Default", "step": "DemoPageS1", "message_kind": "error"}},
        {"values": {"DemoScanId": "X"}, "press": "OK", "expect": {"message": "no inbound", "message_kind": "info"}}]})
    assert not error and run["mode"] == "form" and run["ok"] is True
    assert run["not_checked"] == ["message_kind (the form shows info and error messages alike)",
                                  "page (pattern of work pages)"]
    assert run["steps"][0] == {"step": 1, "page": "work", "title": "Demo receiving",
                               "message": {"text": "No inbound document found"}}
    assert web.calls[1][-1] == 600.0  # a run's step waits as long as the form may take, in its own thread
    error, out = call(server, "whs_logoff", {"worker": "WHSAPP05"})
    assert not error and out == {"mode": "form", "worker": "WHSAPP05", "logged_off": True}
    error, outcome = call(server, "whs_run_scenario", {"worker": "WHSAPP05", "steps": [{"press": "OK"}]})
    assert error and outcome["code"] == "no_session"
    error, outcome = call(server, "whs_login", {"worker": "WHSAPP05", "password": "wrong"})
    assert error and outcome["code"] == "login_failed"
    log = (tmp_path / "whs-steps" / "steps-WHSAPP05.log").read_text()
    assert '-> work "Demo receiving" (form)' in log and "[DemoScanId]: X" in log and "error login_failed" in log


def test_app_mode_results_carry_mode(tmp_path):
    server = server_for(FakeAos("login.xml", "menu-main.xml"), tmp_path)
    error, page = call(server, "whs_login", {"worker": "whsapp01", "password": "1"})
    assert not error and page["mode"] == "app"


def test_config_chooses_the_mode(tmp_path):
    from boring_pondnt.d365whsapp_backends import AppBackend, FormBackend, load_backend
    path = tmp_path / "d365whsapp.json"
    path.write_text('{"aos_url": "https://aos.example", "tenant": "t", "client_id": "c",'
                    ' "form": {"url": "https://aos.example"}}', encoding="utf-8-sig")
    assert isinstance(load_backend(path), AppBackend)  # app is the default, a form block alone changes nothing
    path.write_text('{"mode": "form", "form": {"url": "https://aos.example/x", "debug_port": 9334}}')
    backend = load_backend(path)
    assert isinstance(backend, FormBackend) and backend.web.config.profile == "d365whsapp-form"
    assert backend.web.config.url == "https://aos.example"
    backend.web.shutdown()
    for text, why in (('{"mode": "html"}', "mode must be one of"), ('{"mode": "form"}', "needs a form block"),
                      ('{"mode": "form", "form": {"url": "https://a.example", "nope": 1}}', "unknown keys"),
                      ('{"mode": "form", "form": {"url": "http://a.example"}}', "https")):
        path.write_text(text)
        with pytest.raises(ValueError, match=why):
            load_backend(path)


def test_form_mode_single_call_does_not_wait_past_its_budget_for_the_browser(tmp_path):
    web, server = form_server(tmp_path, FORM_MENU)
    call(server, "whs_login", {"worker": "WHSAPP05", "password": "1"})
    backend = server._d365whsapp_backend
    web.budget = 0.2
    with backend.lock:  # another worker's step holds the browser
        error, outcome = call(server, "whs_submit", {"worker": "WHSAPP05", "press": "Inbound"})
    assert error and outcome["code"] == "busy" and "another worker" in outcome["message"]


def test_a_second_acting_call_for_a_worker_is_refused_while_one_runs():
    import pytest as _pytest
    from boring_service_kit.outcomes import Refused as _Refused
    from boring_pondnt.d365whsapp_server import ScenarioRuns
    runs = ScenarioRuns(None)
    with runs.acting("w1"):
        with _pytest.raises(_Refused) as caught:
            with runs.acting(" W1 "):  # the same worker, spelled differently
                pass
        assert caught.value.code == "busy"
        with runs.acting("W2"):
            pass
    with runs.acting("W1"):
        pass


def test_step_log_files_keep_workers_apart_and_entries_on_one_line(tmp_path):
    from boring_pondnt.d365whsapp_steplog import StepLog, _file_name
    assert _file_name("A B") != _file_name("A_B")
    log = StepLog(tmp_path)
    log.record("W1", "press OK\n2026-01-01 00:00:00  W1  forged")
    text = log.path("W1").read_text()
    assert text.count("\n2026-01-01") == 0
