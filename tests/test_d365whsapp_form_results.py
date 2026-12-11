"""Form adapter regression tests with the real executor/setter and synthetic browser responses."""
from contextlib import contextmanager
import threading

import pytest

from boring_pondnt.d365web_client import BROWSER, Config, D365WebError, WebClient
from boring_pondnt.d365whsapp_backends import FormBackend
from boring_pondnt.d365whsapp_server import create_server
from boring_pondnt.d365web_whsform import page_from_form
from test_d365whsapp_server import call, FORM_S1


@pytest.fixture
def web():
    client = WebClient(Config(url="https://fixture.invalid", backend="input"), budget=0.1)  # input path
    try:
        yield client
    finally:
        client.shutdown()


@pytest.mark.parametrize("fails", [False, True])
def test_only_owning_screen_collects_delayed_step(web, tmp_path, fails):
    release = threading.Event()
    invoked = []
    page = page_from_form(FORM_S1)

    def delayed(*args):
        assert release.wait(5)
        if fails:
            raise D365WebError("browser", "synthetic failure; outcome unknown", status='failed')
        return {**page, "title": "Original completion"}

    backend = FormBackend(web)
    backend._op_submit = delayed
    backend._op_screen = lambda worker: invoked.append(worker) or page
    server = create_server(backend, tmp_path, log_calls=True)
    try:
        error, first = call(server, "whs_submit", {"worker": "w1", "press": "OK"})
        assert error and first["code"] == "step_running"
        pending = web.runs.get(BROWSER).future
        # Another worker cannot consume even a still-running operation.
        error, busy = call(server, "whs_screen", {"worker": "W2"})
        assert error and busy["code"] == "busy"
        error, running = call(server, "whs_screen", {"worker": "W1"})
        assert error and running["code"] == "step_running"
        release.set()
        try:
            pending.result(timeout=5)
        except D365WebError:
            assert fails
        # Nor a completed one. New effects by either worker must wait for collection.
        for worker, tool in [("W2", "whs_screen"), ("W2", "whs_submit"), ("W1", "whs_submit")]:
            error, busy = call(server, tool, {"worker": worker})
            assert error and busy["code"] == "busy"
            assert web.runs.get(BROWSER).future is pending
        error, result = call(server, "whs_screen", {"worker": "W1"})
        assert error == fails
        if fails:
            assert result["code"] == "browser" and "outcome unknown" in result["message"]
            assert "synthetic failure" in (tmp_path / "whs-steps/steps-W1.log").read_text()
        else:
            assert result["title"] == "Original completion"
        assert invoked == []  # collection reports the original result, without rereading/replacing
        error, result = call(server, "whs_screen", {"worker": "W2"})
        assert not error and invoked == ["W2"]
    finally:
        release.set()


def setting_fixture(web, backend, outcome):
    typed, pressed = [], []
    warning = {"severity": "warning", "text": "The batch was rejected"}

    class Page:
        def click(self, *args): pass
        def key(self, *args): pass
        def type_text(self, text): typed.append(text)

    page = Page()

    @contextmanager
    def tab(worker, create=False):
        yield page

    backend._tab = tab
    web._ensure = lambda: page
    web._locate = lambda *args: {"x": 1, "y": 1, "value": "", "role": "Input"}
    web._wait_idle = lambda *args: True

    def js(op, *args):
        if op == "messages":
            return [warning] if typed and outcome == "warning" else []
        if op == "locate":
            if outcome == "password_blank":  # D365's password input reads back empty (live, 10.0.49)
                return {"value": "" if args[0] == "Password" else typed[-1]}
            return {"value": "" if outcome in ("warning", "differs") else typed[-1]}
        if op == "whsform":
            return FORM_S1
        if op == "scope":  # web_set checks whether a field opened a dialog; the form stays put
            return {"scope": "dialog", "form": "WHSWorkExecute"}
        if op == "model:dirty":
            return {"unsaved": []}
        if op == "focusedAt":  # the clicked field has the focus
            return True
        raise AssertionError(op)

    web._js = js
    web._after_step = lambda before, **extra: {
        "scope": "dialog", "form": "WHSWorkExecute",
        "new_messages": [warning] if outcome == "warning" else [], **extra}
    backend._press = pressed.append
    backend._page = lambda: page_from_form(FORM_S1)
    backend._walk_out = lambda: None
    return typed, pressed


@pytest.mark.parametrize("outcome", ["warning", "differs", "valid"])
@pytest.mark.parametrize("budget", [0.1, 2])
def test_submit_respects_actual_setter_result(web, tmp_path, outcome, budget):
    web.budget = budget
    backend = FormBackend(web)
    typed, pressed = setting_fixture(web, backend, outcome)
    server = create_server(backend, tmp_path, log_calls=True)
    error, result = call(server, "whs_submit", {
        "worker": "W1", "values": {"Batch": "B1", "Quantity": "7"}, "press": "OK"})
    # The real setter may take longer than this test's public call budget.
    if error and result["code"] == "step_running":
        web.runs.get(BROWSER).future.exception(timeout=5)
        error, result = call(server, "whs_screen", {"worker": "W1"})
    if outcome == "valid":
        assert not error and pressed == ["OK"]
        assert typed == ["B1", "7"]
    else:
        assert error and result["code"] == "set_incomplete"
        assert pressed == []
        assert result["applied"][0]["differs"] is True
        assert typed == ["B1"]
        assert result["stopped_at"] == "Batch"
        assert result["stop_reason"] == ("validation" if outcome == "warning" else "unverified")
        if outcome == "warning":
            assert result["new_messages"][0]["severity"] == "warning"


def test_login_stops_before_typing_password_if_the_worker_did_not_take(web, tmp_path):
    backend = FormBackend(web)
    typed, pressed = setting_fixture(web, backend, "differs")
    server = create_server(backend, tmp_path, log_calls=True)
    error, result = call(server, "whs_login", {"worker": "W1", "password": "s3cret"})
    if error and result["code"] == "step_running":
        web.runs.get(BROWSER).future.exception(timeout=5)
        error, result = call(server, "whs_screen", {"worker": "W1"})
    assert error and result["code"] == "set_incomplete"
    assert typed == ["W1"] and pressed == []
    assert [item["field"] for item in result["applied"]] == ["UserId"]
    assert "s3cret" not in str(result)
    assert "s3cret" not in (tmp_path / "whs-steps/steps-W1.log").read_text()


def test_valid_login_presses_once(web, tmp_path):
    web.budget = 2
    backend = FormBackend(web)
    typed, pressed = setting_fixture(web, backend, "valid")
    server = create_server(backend, tmp_path, log_calls=True)
    error, result = call(server, "whs_login", {"worker": "W1", "password": "s3cret"})
    assert not error and pressed == ["Login"]
    assert typed == ["W1", "s3cret"]


def warehouse_fixture(web, monkeypatch, current="24", *, restore=True):
    backend = FormBackend(web)
    menu = {"page": "Menu", "title": "Main Menu", "buttons": ["Change Warehouse", "Log off"]}
    picker = {"page": "work", "title": "Change warehouse", "buttons": ["OK", "CancelExitProcess"],
              "fields": {"InventLocation": current}}
    pages = iter((picker, menu.copy() if restore else picker))
    monkeypatch.setattr(backend, "_op_login", lambda *args: menu.copy())
    monkeypatch.setattr(backend, "_page", lambda: next(pages))
    pressed = []
    monkeypatch.setattr(backend, "_press", pressed.append)

    @contextmanager
    def tab(worker):
        yield None

    monkeypatch.setattr(backend, "_tab", tab)
    return backend, pressed


@pytest.mark.parametrize("restore", [True, False])
def test_form_login_checks_the_warehouse_only_after_restoring_the_menu(web, tmp_path, monkeypatch, restore):
    web.budget = 2
    backend, pressed = warehouse_fixture(web, monkeypatch, restore=restore)
    server = create_server(backend, tmp_path)
    error, result = call(server, "whs_login", {"worker": "W1", "password": "1", "expected_warehouse": "24"})
    assert pressed == ["Change Warehouse", "CancelExitProcess"]
    if restore:
        assert not error and result["warehouse"] == "24" and result["warehouse_verified"] is True
        assert result["title"] == "Main Menu"
    else:
        assert error and result["reason"] == "warehouse_unverified"
        assert result["page"]["title"] == "Change warehouse"


def test_form_login_collected_by_screen_still_checks_the_warehouse(web, tmp_path, monkeypatch):
    backend, pressed = warehouse_fixture(web, monkeypatch, current="24")
    release = threading.Event()

    def delayed_press(name):
        if name == "Change Warehouse":
            assert release.wait(5)
        pressed.append(name)

    monkeypatch.setattr(backend, "_press", delayed_press)
    server = create_server(backend, tmp_path)
    try:
        error, result = call(server, "whs_login", {"worker": "W1", "password": "1", "expected_warehouse": "99"})
        assert error and result["code"] == "step_running"
        release.set()
        assert web.runs.get(BROWSER).future.exception(timeout=5) is not None
        error, result = call(server, "whs_screen", {"worker": "W1"})
        assert error and result["reason"] == "warehouse_mismatch"
        assert result["actual_warehouse"] == "24" and result["page"]["title"] == "Main Menu"
        assert pressed == ["Change Warehouse", "CancelExitProcess"]
    finally:
        release.set()


def test_form_login_does_not_walk_out_of_a_resumed_work_page_to_check_warehouse(web, tmp_path, monkeypatch):
    web.budget = 2
    backend = FormBackend(web)
    resumed = {**page_from_form(FORM_S1), "resumed": True}
    monkeypatch.setattr(backend, "_op_login", lambda *args: resumed)
    server = create_server(backend, tmp_path)
    error, result = call(server, "whs_login", {"worker": "W1", "password": "1", "expected_warehouse": "24"})
    assert error and result["reason"] == "warehouse_unverified" and result["logged_in"] is True
    assert result["page"]["title"] == "Demo receiving"


def test_form_public_page_masks_secret_fields():
    from boring_pondnt.d365web_whsform import public
    raw = {"page": "Login", "fields": {"UserId": "W1", "Password": "s3cret", "Pin": "42"}}
    assert public(raw)["fields"] == {"UserId": "W1", "Password": "***", "Pin": "***"}
    assert raw["fields"]["Password"] == "s3cret"  # browser state is not mutated


def test_login_presses_when_only_the_password_reads_back_empty(web, tmp_path):
    """D365 keeps a typed password outside the input; readback cannot confirm it. The page after
    Login decides (login_failed on the Login page), so the login must not stop before pressing."""
    backend = FormBackend(web)
    typed, pressed = setting_fixture(web, backend, "password_blank")
    server = create_server(backend, tmp_path, log_calls=True)
    error, result = call(server, "whs_login", {"worker": "W1", "password": "s3cret"})
    if error and result["code"] == "step_running":
        web.runs.get(BROWSER).future.exception(timeout=5)
        error, result = call(server, "whs_screen", {"worker": "W1"})
    assert typed == ["W1", "s3cret"] and pressed == ["Login"]
    assert "s3cret" not in str(result)


def test_submit_still_stops_when_a_plain_field_reads_back_empty(web, tmp_path):
    backend = FormBackend(web)
    typed, pressed = setting_fixture(web, backend, "differs")
    server = create_server(backend, tmp_path, log_calls=True)
    error, result = call(server, "whs_submit", {"worker": "W1", "values": {"Password": "x", "Batch": "B1"},
                                                 "press": "OK"})
    if error and result["code"] == "step_running":
        web.runs.get(BROWSER).future.exception(timeout=5)
        error, result = call(server, "whs_screen", {"worker": "W1"})
    assert error and result["code"] == "set_incomplete" and pressed == []
    assert result["applied"][0]["value"] == "***"


def _login_backend(web, monkeypatch, press_error=None, set_error=None):
    backend = FormBackend(web)
    closed = []

    @contextmanager
    def tab(worker, create=False):
        yield None
    monkeypatch.setattr(backend, "_tab", tab)
    monkeypatch.setattr(web, "_js", lambda op, *a: {"controls": []} if op == "whsform" else None)
    monkeypatch.setattr(backend, "_walk_out", lambda: {"page": "Login"})
    def set_values(values):
        if set_error:
            raise set_error
    monkeypatch.setattr(backend, "_set", set_values)
    def press(name):
        if press_error:
            raise press_error
    monkeypatch.setattr(backend, "_press", press)
    monkeypatch.setattr(backend, "_close_tab", closed.append)
    return backend, closed


def test_an_error_after_pressing_login_says_not_to_retry_the_password(web, monkeypatch):
    backend, closed = _login_backend(web, monkeypatch, press_error=D365WebError("unexpected", "an infolog box", status='failed'))
    with pytest.raises(D365WebError) as caught:
        backend._op_login("W1", "pw", None)
    assert caught.value.code == "login_outcome_unknown" and "do not retry the password" in caught.value.message
    assert closed == []  # the tab stays for whs_screen


def test_a_login_that_failed_before_the_press_drops_the_tab_it_made(web, monkeypatch):
    backend, closed = _login_backend(web, monkeypatch, set_error=D365WebError("set_incomplete", "did not take", status='failed'))
    with pytest.raises(D365WebError) as caught:
        backend._op_login("W1", "pw", None)
    assert caught.value.code == "set_incomplete" and closed == ["W1"]


def test_login_on_a_tab_with_a_session_resumes_it_without_typing(web, monkeypatch):
    backend, closed = _login_backend(web, monkeypatch, press_error=AssertionError("nothing is pressed"),
                                     set_error=AssertionError("nothing is typed"))
    backend.tabs["W1"] = object()  # the worker's tab exists
    work = {"page": "work", "title": "Item inquiry", "fields": {"ItemId": ""}}
    monkeypatch.setattr(backend, "_page", lambda: dict(work))
    page = backend._op_login("W1", "pw", None)
    assert page["title"] == "Item inquiry" and page["resumed"] is True and closed == []
