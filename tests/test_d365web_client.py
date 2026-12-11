"""d365web client: units without a browser, then the D365 layer against a fake page in a real Chromium/Edge.

The browser tests need a Chromium-family browser: D365WEB_TEST_BROWSER, else the Playwright Chromium or a
Chrome/Edge on PATH; without one they are skipped.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import http.server
import json
import os
import shutil
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from boring_pondnt.d365web_browser import Browser, BrowserError, launch_args
from boring_pondnt.d365web_client import (MENU_ITEM, Config, D365WebError, StillRunning, WebClient, as_bool,
                                          normalize_values, parse_field_key, value_differs)

FAKE = Path(__file__).parent / "d365web_fake"


# --- units -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("changed,visible", [(True, False), (False, False), (False, True)])
def test_message_details_checks_the_target_and_reads_the_pane(monkeypatch, changed, visible):
    from types import SimpleNamespace

    web = WebClient(Config(url="https://example.test", backend="model"))
    target = {"role": "MessageDetailsLink", "control": "MessageDetails", "message_id": -2, "form_id": "form_3", "x": 42, "y": 35}
    pane = {"title": "Message details", "messages": [{"severity": "Error", "text": "Missing account"}]}
    clicks = []
    page = SimpleNamespace(click=lambda x, y: clicks.append((x, y)))
    monkeypatch.setattr(web, "_ensure", lambda: page)
    monkeypatch.setattr(web, "_js", lambda op: [])
    targets = iter([target, {**target, "message_id": -3} if changed else target])
    monkeypatch.setattr(web, "_locate", lambda *args: next(targets))
    visible_state = {"message_details": pane} if visible else {}
    monkeypatch.setattr(web, "_after_step", lambda before, **extra: {**visible_state, **extra})
    try:
        if visible:
            result = web._op_press("MessageDetails", 0)
            assert result["message_details_verified"] and result["message_details"] == pane
            assert result["via"] == "input" and result["changed"] == ["pane"]
        else:
            with pytest.raises(D365WebError) as caught:
                web._op_press("MessageDetails", 0)
            assert caught.value.code == ("conflict" if changed else "details_unverified")
        assert clicks == ([] if changed else [(42, 35)])
    finally:
        web.shutdown()


@pytest.mark.parametrize("case", ["stable", "changed_menu", "changed_message", "still_open"])
def test_message_details_dismisses_only_the_focused_action_menu(monkeypatch, case):
    from types import SimpleNamespace

    web = WebClient(Config(url="https://example.test", backend="model"))
    link = {"role": "MessageDetailsLink", "control": "MessageDetails", "message_id": -2,
            "form_id": "form_3", "x": 42, "y": 35}
    menu = {**link, "message_menu": {"id": "validation_list", "trigger": "validation_button"}}
    again = {**link, "message_menu": {"id": "other_list", "trigger": "other_button"}} if case == "changed_menu" else menu
    after = menu if case == "still_open" else {**link, "message_id": -3} if case == "changed_message" else link
    targets = iter([menu, again, after])
    gestures = []
    page = SimpleNamespace(key=lambda key: gestures.append(key), click=lambda x, y: gestures.append((x, y)))
    monkeypatch.setattr(web, "_ensure", lambda: page)
    monkeypatch.setattr(web, "_js", lambda op: [])
    monkeypatch.setattr(web, "_locate", lambda *args: next(targets))
    monkeypatch.setattr(web, "_wait_idle", lambda: True)
    monkeypatch.setattr(web, "_after_step", lambda before, **extra: {"message_details": {"title": "Message details"}})
    try:
        if case == "stable":
            assert web._op_press("MessageDetails", 0)["message_details_verified"]
            assert gestures == ["Escape", (42, 35)]
        else:
            with pytest.raises(D365WebError) as exc:
                web._op_press("MessageDetails", 0)
            assert exc.value.code == "conflict"
            assert gestures == ([] if case == "changed_menu" else ["Escape"])
    finally:
        web.shutdown()


def test_signin_required_names_the_shipped_helper_and_tunnel_edge(monkeypatch):
    web = WebClient(Config(url="https://example.test"))
    monkeypatch.setattr(web, "_accept_js_dialogs", lambda: None)
    monkeypatch.setattr(web, "_js", lambda *args: "signin")
    monkeypatch.setattr(web, "_status", lambda: "refused")
    with pytest.raises(D365WebError) as caught:
        web._wait_idle()
    assert caught.value.code == "signin_required"
    assert caught.value.status == "refused"
    assert "browser-signin.cmd d365web" in str(caught.value)
    assert "Edge window this server opens" in str(caught.value)


@pytest.mark.parametrize("acted", [False, True])
def test_wait_reports_when_the_controlled_tab_left_d365(acted, monkeypatch):
    site = "https://onebox.example"
    web = WebClient(Config(url=site))
    monkeypatch.setattr(web, "_accept_js_dialogs", lambda: None)
    web._acted = acted

    def status(op, origin):
        assert (op, origin) == ("status", site)
        return "outside"

    monkeypatch.setattr(web, "_js", status)
    try:
        with pytest.raises(D365WebError) as caught:
            web._wait_idle()
        assert caught.value.code == "unexpected_page"
        assert caught.value.status == ("failed" if acted else "refused")
        assert caught.value.details.get("effects") == ("unknown" if acted else None)
    finally:
        web.shutdown()


def test_launch_args_keep_a_visible_window_rendering(tmp_path):
    """A visible Edge nobody sees must keep rendering (2026-10-30: clicks after open were lost on a test box)."""
    visible = launch_args(tmp_path, 9333, headless=False)
    headless = launch_args(tmp_path, 9333, headless=True)
    for args in (visible, headless):
        assert len([a for a in args if a.startswith("--disable-features=")]) == 1  # Chromium uses the last one
        assert "--remote-debugging-port=9333" in args and f"--user-data-dir={tmp_path}" in args
        assert "--hide-crash-restore-bubble" in args
    assert "--disable-features=msEdgeSidebarV2,msUndersideButton,CalculateNativeWinOcclusion" in visible
    assert {"--disable-background-timer-throttling", "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding"} <= set(visible)
    assert "--headless=new" not in visible
    assert "--headless=new" in headless and "--disable-features=msEdgeSidebarV2,msUndersideButton" in headless
    assert not any("backgrounding" in a for a in headless)


@pytest.mark.parametrize("command,mode", [
    ('msedge --headless --user-data-dir="/folder/with --headless=new in its name"', True),
    ('msedge --user-data-dir="/folder/with --headless=new in its name"', False),
])
def test_attach_reads_browser_mode_from_command_line(tmp_path, monkeypatch, command, mode):
    from boring_pondnt import d365web_browser
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    response = MagicMock()
    response.__enter__.return_value.read.return_value = b'{"webSocketDebuggerUrl":"ws://127.0.0.1:9333/devtools/browser/test"}'
    monkeypatch.setattr(d365web_browser.urllib.request, "urlopen", lambda *a, **kw: response)
    conn = SimpleNamespace(send=lambda method: {"commandLine": command})
    monkeypatch.setattr(d365web_browser, "Connection", lambda *a: conn)
    profile = "/folder/with --headless=new in its name" if "user-data-dir" in command else tmp_path
    attached = Browser.attach(9333, profile)
    assert attached.headless is mode


@pytest.mark.parametrize("command", ["", "msedge --headless", 'msedge --user-data-dir="C:/Users/me/Edge"'])
def test_attach_requires_the_expected_profile(tmp_path, monkeypatch, command):
    # someone's own Edge on the port: never driven, never closed by the idle close
    from boring_pondnt import d365web_browser
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    response = MagicMock()
    response.__enter__.return_value.read.return_value = b'{"webSocketDebuggerUrl":"ws://127.0.0.1:9333/devtools/browser/test"}'
    monkeypatch.setattr(d365web_browser.urllib.request, "urlopen", lambda *a, **kw: response)
    closed = []
    conn = SimpleNamespace(send=lambda method: {"commandLine": command},
                           close=lambda: closed.append(True))
    monkeypatch.setattr(d365web_browser, "Connection", lambda *a: conn)
    with pytest.raises(d365web_browser.BrowserError) as caught:
        Browser.attach(9333, tmp_path)
    assert caught.value.code == "foreign" and closed == [True]


@pytest.mark.parametrize("configured,actual,key", [(False, True, "browser_mode_mismatch"),
                                                  (True, False, "browser_mode_mismatch"),
                                                  (True, None, "browser_mode_unknown"),
                                                  (True, True, None)])
def test_browser_mode_report_is_shared_with_form_mode(monkeypatch, configured, actual, key):
    from types import SimpleNamespace
    from boring_pondnt.d365whsapp_backends import FormBackend
    from boring_pondnt.d365web_whsform import public
    web = WebClient(Config(url="https://example.test", headless=configured))
    web.browser = SimpleNamespace(headless=actual, conn=SimpleNamespace(closed=False))
    monkeypatch.setattr(web, "_ensure", lambda: SimpleNamespace(url=lambda: "https://example.test/"))
    monkeypatch.setattr(web, "_js", lambda op, *a: {"controls": [], "caption": "Menu"} if op == "whsform" else {})
    backend = object.__new__(FormBackend)
    backend.web = web
    try:
        state = web._state()
        form = public(backend._page())
        assert set(state) & {"browser_mode_mismatch", "browser_mode_unknown"} == ({key} if key else set())
        assert set(form) & {"browser_mode_mismatch", "browser_mode_unknown"} == ({key} if key else set())
        if key:
            assert state[key] == form[key]
    finally:
        web.browser = None
        web.shutdown()


def test_field_keys_and_booleans():
    assert parse_field_key("PurchLine_ItemId") == ("PurchLine_ItemId", 0)
    assert parse_field_key("PurchLine_ItemId[2]") == ("PurchLine_ItemId", 2)
    assert parse_field_key("Vendor account") == ("Vendor account", 0)
    assert as_bool("Yes") and as_bool("ja") and not as_bool("no") and not as_bool("")
    with pytest.raises(D365WebError):
        as_bool("maybe")


def test_values_keep_their_order():
    assert normalize_values({"b": 1, "a": 2}) == [("b", 1), ("a", 2)]
    assert normalize_values([["Site", "1"], ["Warehouse", "11"]]) == [("Site", "1"), ("Warehouse", "11")]
    assert normalize_values([{"field": "Site", "value": "1"}]) == [("Site", "1")]
    for bad in ([], {}, [["a"]], [[1, 2]], "a=b"):
        with pytest.raises(D365WebError):
            normalize_values(bad)


@pytest.mark.parametrize("name,password_control,readback", [
    ("Password", False, ""), ("WorkerPin", False, "**********"),
    ("LoginCode", True, ""), ("LoginCode", True, "typed-secret"),
])
def test_secret_fields_mask_applied_and_skip_readback(tmp_path, monkeypatch, name, password_control, readback):
    web = WebClient(Config(url="https://example.test", backend="input"))  # the input path's readback rules
    page = type("Page", (), {"click": lambda *a: None, "key": lambda *a: None,
                             "type_text": lambda *a: None})()
    monkeypatch.setattr(web, "_ensure", lambda: page)
    found = {"control": name, "x": 1, "y": 1, "password": password_control}
    monkeypatch.setattr(web, "_locate", lambda *a: found)
    monkeypatch.setattr(web, "_wait_idle", lambda: True)
    monkeypatch.setattr(web, "_js", lambda op, *a: {"value": readback} if op == "locate" else [])
    monkeypatch.setattr(web, "_after_step", lambda before, **kw: kw)
    monkeypatch.setattr(time, "sleep", lambda *a: None)
    try:
        from boring_pondnt.d365web_server import create_server
        from test_d365web_server import call
        server = create_server(web, state_dir=tmp_path, log_calls=True)
        error, result = call(server, "web_set", {"values": [{"field": name, "value": "typed-secret"}]})
        assert not error, result
        assert result["applied"] == [{"field": name, "value": "***", "now": "***"}]
        assert "typed-secret" not in (tmp_path / "calls-d365web.jsonl").read_text()
    finally:
        web.shutdown()


def test_value_differs_allows_d365_formatting():
    for typed, now in (("us-901", "US-901"), ("", ""), ("Net10 ", "Net10")):
        assert not value_differs(typed, now), (typed, now)
    for typed, now in (("BPT-001", ""), ("125", "12.50"), ("ABC", "XYZ"), ("", "x")):
        assert value_differs(typed, now), (typed, now)


def test_menu_items():
    for good in ("PurchTableListPage", "action:PurchFormLetter_Confirm", "output:x_1"):
        assert MENU_ITEM.match(good)
    for bad in ("../x", "Purch&mi=x", "javascript:alert(1)", ""):
        assert not MENU_ITEM.match(bad)


def test_config_load(tmp_path):
    path = tmp_path / "d365web.json"
    path.write_text(json.dumps({"url": "https://aos.example.com/namespaces/x", "profile": "alligator", "debug_port": 9333}))
    config = Config.load(path)
    assert config.url == "https://aos.example.com" and config.company == "" and config.headless
    assert config.profile_dir().name == "alligator"
    for bad in ({"url": "http://aos"}, {"url": "https://aos", "profile": "../x"}, {"url": "https://aos", "debug_port": 80},
                {"url": "https://aos", "password": "x"}, {"url": "https://aos", "company": "us mf"}):
        path.write_text(json.dumps(bad))
        with pytest.raises(ValueError):
            Config.load(path)


def test_budget_running_wait_and_busy():
    client = WebClient(Config(url="https://aos"), budget=0.3)
    release = threading.Event()
    with pytest.raises(StillRunning) as running:
        client.call("web_press", lambda: (release.wait(5), {"done": 1})[1])
    assert running.value.as_dict("")["status"] == "running" and running.value.operation == "web_press"
    with pytest.raises(D365WebError) as busy:
        client.call("web_set", lambda: {})
    assert busy.value.code == "busy" and "web_press" in busy.value.message
    release.set()
    assert client.wait(5) == {"done": 1}
    assert client.call("web_state", lambda: {"next": 2}) == {"next": 2}
    client.stop.set()


def test_errors_surface_from_the_worker():
    client = WebClient(Config(url="https://aos"))
    def fail():
        raise D365WebError("not_found", "no visible field 'X'", similar=["Y"], status='refused')
    with pytest.raises(D365WebError) as error:
        client.call("web_set", fail)
    assert error.value.details == {"similar": ["Y"]}
    client.stop.set()


def _finished_uncollected(client, label, fn):
    """Start fn so it answers running, then let it finish without collecting it."""
    release, finished = threading.Event(), threading.Event()

    def step():
        release.wait(5)
        try:
            return fn()
        finally:
            finished.set()
    with pytest.raises(StillRunning):
        client.call(label, step)
    release.set()
    assert finished.wait(5)
    time.sleep(0.05)  # the future settles after fn returns


@pytest.mark.parametrize("follow", ["web_state", "web_set"])
def test_a_finished_result_is_kept_until_web_wait(follow):
    """Review finding F3: a step that answered running and finished in the background is not replaced by
    the next call (a state read or an acting one); web_wait returns that step's own result."""
    client = WebClient(Config(url="https://aos"), budget=0.2)
    _finished_uncollected(client, "web_press", lambda: {"receipt": "PO-1 posted"})
    ran = []
    with pytest.raises(D365WebError) as busy:
        client.call(follow, lambda: ran.append(1) or {"state": 1})
    assert busy.value.code == "busy" and "web_press" in busy.value.message and "web_wait" in busy.value.message
    assert ran == []  # refused before it ran
    assert client.wait(1) == {"receipt": "PO-1 posted"}
    assert client.call(follow, lambda: {"state": 2}) == {"state": 2}  # collected: the next call runs
    client.stop.set()


def test_a_finished_error_is_kept_until_web_wait_and_collected_once():
    client = WebClient(Config(url="https://aos"), budget=0.2)

    def fail():
        raise D365WebError("browser", "posting outcome unknown", browser_code="closed", status='failed')
    _finished_uncollected(client, "web_press", fail)
    with pytest.raises(D365WebError) as busy:
        client.call("web_state", lambda: {"state": 1})
    assert busy.value.code == "busy"
    with pytest.raises(D365WebError) as error:
        client.wait(1)
    assert error.value.code == "browser" and "posting outcome unknown" in error.value.message
    assert client.call("web_state", lambda: {"state": 2}) == {"state": 2}  # the error counted as collected
    client.stop.set()


# --- against a fake D365 page --------------------------------------------------------------------------

def find_browser() -> str | None:
    if os.environ.get("D365WEB_TEST_BROWSER"):
        return os.environ["D365WEB_TEST_BROWSER"]
    for pattern in ("/opt/pw-browsers/chromium-*/chrome-linux/chrome", "/opt/pw-browsers/chromium"):
        hits = sorted(Path("/").glob(pattern.lstrip("/")))
        if hits and hits[-1].is_file():
            return str(hits[-1])
    # Windows: Edge is not on PATH (the release's run-tests.cmd skipped all 33 browser tests on the test box)
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        edge = Path(base or "", "Microsoft", "Edge", "Application", "msedge.exe")
        if base and edge.is_file():
            return str(edge)
    for name in ("chromium", "chromium-browser", "google-chrome", "msedge"):
        if shutil.which(name):
            return shutil.which(name)
    return None


BROWSER = find_browser()
needs_browser = pytest.mark.skipif(BROWSER is None, reason="no Chromium-family browser")


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):  # every path is the fake client, like D365's single page
        menu = parse_qs(urlsplit(self.path).query).get("mi", [""])[0]
        self.path = {"PaneFixture": "/action-pane.html", "TabFixture": "/tab-target.html"}.get(menu, "/fake.html")
        super().do_GET()


def _no_sandbox_args():
    return ("--no-sandbox",) if hasattr(os, "geteuid") and os.geteuid() == 0 else ()


@pytest.fixture(scope="module")
def warm_browser(tmp_path_factory):
    """Start and close the browser once, untimed: a fresh CI machine's first start also builds
    the browser's caches, which must not count against the 20 s budget of the first test."""
    if BROWSER is not None:
        try:
            Browser.launch(tmp_path_factory.mktemp("warm") / "profile", headless=True, edge=BROWSER,
                           extra_args=_no_sandbox_args()).close()
        except (BrowserError, OSError):
            pass  # the timed tests report a browser that cannot start


@pytest.fixture(scope="module")
def site(warm_browser):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(FAKE)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _fake_client(site, tmp_path, backend):
    def launch(config):
        return Browser.launch(tmp_path / "profile", headless=True, edge=BROWSER, extra_args=_no_sandbox_args())
    return WebClient(Config(url=site, step_timeout=10, backend=backend), browser_factory=launch, budget=20,
                     state_dir=tmp_path)


@pytest.fixture
def client(site, tmp_path):
    # The fake page has no D365 viewmodels: these tests pin the input path and its exact answers.
    # The model backend is checked against a real D365 on a dev box.
    web = _fake_client(site, tmp_path, "input")
    yield web
    web.shutdown()


@pytest.fixture
def model_client(site, tmp_path):
    web = _fake_client(site, tmp_path, "model")
    yield web
    web.shutdown()


@needs_browser
def test_secret_state_fields_and_grid_cells(client):
    client.open("PurchTableListPage")
    def add_controls():
        page = client._ensure()
        page.evaluate("""(() => {
            const form = document.querySelector('[data-dyn-form-name=PurchTable]');
            const fields = document.createElement('div');
            // Explicit sizes: the fixture form's layout gives appended blocks no box, and a control
            // without a box is invisible to the client, which would make the assertions below vacuous.
            fields.style.cssText = 'display:block;width:600px';
            fields.innerHTML = '<div style="display:block;width:300px;height:24px" data-dyn-role="Input" data-dyn-controlname="AccessCode"><input type="password" value="type-secret"></div>' +
                '<div style="display:block;width:300px;height:24px" data-dyn-role="Input" data-dyn-controlname="ConnectionPassword"><input value="name-secret"></div>' +
                '<div style="display:block;width:400px;height:60px" role="grid" data-dyn-role="Grid" data-dyn-controlname="SecretGrid">' +
                '<div role="row"><div role="columnheader" data-dyn-controlname="Password">Password</div></div>' +
                '<div role="row"><div role="gridcell"><div data-dyn-controlname="Password"><input value="grid-secret"></div></div></div></div>';
            form.prepend(fields);
        })()""")
    client.call("fixture", add_controls)
    for full in (False, True):
        state = client.state(full=full)
        text = json.dumps(state)
        assert "AccessCode" in text and "ConnectionPassword" in text  # the controls were read
        assert all(value not in text for value in ("type-secret", "name-secret", "grid-secret"))
    assert "grid-secret" not in json.dumps(client.grid("SecretGrid"))


@needs_browser
def test_open_and_state(client):
    state = client.open("PurchTableListPage")
    assert state["scope"] == "form" and "company" not in state  # no company anywhere: the user's default
    state = client.open("PurchTableListPage", "USMF")
    assert state["scope"] == "form" and state["form"] == "PurchTable" and state["company"] == "usmf"
    assert state["caption"] == "00000001 : 1001 - Acme" and state["title"] == "All purchase orders"
    assert state["fields"]["OrderAccount"] == "" and state["readonly"] == {"VendorName": ""}
    assert state["fields"]["OneTime"] == "No" and state["fields"]["GenerateLP"] == "Yes"
    assert "buttonConfirm" in state["buttons"] and state["disabled"] == ["buttonNever"]
    assert state["fields"]["QuickFilter"] == ""
    assert state["action_tabs"] == ["PurchOrder (Purchase order)"]
    (grid,) = state["grids"]
    assert grid["name"] == "LineSpec" and [c["name"] for c in grid["columns"]][:2] == ["PurchLine_LineNumber", "PurchLine_ItemId"]
    # visual order, not DOM order; the pooled row outside the viewport is not a row
    assert [r["values"] for r in grid["rows"]] == [["1", "A0001", "5"], ["2", "A0002", "7"]]
    full = client.state(full=True)
    controls = full.pop("controls")
    assert full == client.state()
    assert any(f["name"] == "OrderAccount" and f["label"] == "Vendor account" for f in controls["fields"])
    assert all("value" not in f for f in controls["fields"])
    legacy = client.state(full=True, format="legacy")
    assert legacy["fields"] == [dict(f, value=(full["readonly"] if f.get("readonly") else full["fields"])[
        f["name"] if not f.get("nth") else f"{f['name']}[{f['nth']}]"]) for f in controls["fields"]]
    assert all(legacy[k] == controls[k] for k in ("buttons", "action_tabs", "tabs", "other"))
    assert "controls" not in legacy and "readonly" not in legacy
    assert client.state(format="legacy") == full


@needs_browser
def test_refusal_watch_reads_the_original_field_while_the_message_box_is_open(client):
    client.open("PurchTableListPage")
    def proof():
        page = client._ensure()
        page.evaluate("""(() => {
            const root = document.createElement('div');
            root.setAttribute('role', 'dialog');
            root.setAttribute('data-dyn-form-name', 'OrderCreate');
            root.style.cssText = 'position:fixed;inset:30px;z-index:80;background:white';
            root.innerHTML = '<div data-dyn-role="Input" data-dyn-controlname="FixtureField"><input value=""></div>';
            document.body.appendChild(root);
        })()""")
        assert client._js("setWatch", "start", "FixtureField", 0, False) is True
        page.evaluate("""(() => {
            const alert = document.createElement('div');
            alert.setAttribute('role', 'alertdialog');
            alert.setAttribute('data-dyn-form-name', 'SysBoxForm');
            alert.style.cssText = 'position:fixed;top:30px;left:30px;width:300px;height:180px;z-index:100;background:white';
            alert.innerHTML = '<div data-dyn-role="MessageBox">'
                + '<span class="Warning-symbol" style="display:block;width:20px;height:20px"></span>'
                + '<p>Customer is stopped for All.</p></div>'
                + '<button data-dyn-role="CommandButton" data-dyn-controlname="Close">Close</button>';
            alert.querySelector('button').onclick = () => alert.remove();
            document.body.appendChild(alert);
        })()""")
        observed = client._js("setWatch", "finish")
        assert observed["field"] == {
            "control": "FixtureField", "scope": "dialog", "form": "OrderCreate", "value": "",
        }
        assert observed["dialog"] == {"scope": "dialog", "form": "SysBoxForm",
            "message": {"severity": "warning", "text": "Customer is stopped for All."}}
        return client._op_press("Close", 0)

    assert client.call("fixture", proof)["form"] == "OrderCreate"


@needs_browser
def test_sysoperation_query_fields_are_discoverable_and_addressable_by_table_and_label(client):
    client.open("PurchTableListPage")
    client.call("fixture", lambda: client._ensure().evaluate(r"""(() => {
      const dialog = document.createElement('div');
      dialog.setAttribute('role', 'dialog');
      dialog.setAttribute('data-dyn-form-name', 'SysOperationTemplateForm');
      dialog.innerHTML = `
        <section data-dyn-role="SectionPage" data-dyn-controlname="Query">
          <div data-dyn-role="Group" data-dyn-controlname="QueriesGroup">
            <div data-dyn-role="Group" data-dyn-controlname="QG__dataContract.parmQuery">
              <div data-dyn-role="Group" data-dyn-controlname="12347_InventValueReportTmpLine">
                <div data-dyn-role="Input" data-dyn-controlname="4269.65569.0">
                  <label>Resource</label><input value="">
                </div>
              </div>
              <div data-dyn-role="Group" data-dyn-controlname="12834_InventTable">
                <div data-dyn-role="Input" data-dyn-controlname="4218.65570.0">
                  <label>Resource</label><input value="Second">
                </div>
              </div>
              <div data-dyn-role="Input" data-dyn-controlname="4269.65587.1">
                <label>Ship date</label><input value="Today">
              </div>
              <div data-dyn-role="Input" data-dyn-controlname="9999.65564.1">
                <label>Other date</label><input value="Tomorrow">
              </div>
            </div>
          </div>
          <div data-dyn-role="Input" data-dyn-controlname="500.200.0">
            <label>External code</label><input value="Unrelated">
          </div>
        </section>`;
      dialog.style.cssText='position:fixed; inset:0; z-index:99; background:white';
      document.body.appendChild(dialog);
    })()"""))
    state = client.state()
    selectors = {item["name"]: item for item in state["query_fields"]}
    first = selectors["4269.65569.0"]
    assert first == {"name": "4269.65569.0", "label": "Resource", "section": "Query",
                     "table": "InventValueReportTmpLine", "selector": "InventValueReportTmpLine.Resource"}
    assert selectors["4218.65570.0"]["selector"] == "InventTable.Resource"
    assert selectors["4269.65587.1"]["selector"] == "InventValueReportTmpLine.Ship date"
    assert "table" not in selectors["9999.65564.1"]
    with pytest.raises(D365WebError) as err:
        client.set([("Resource", "Refused")])
    assert err.value.code == "ambiguous" and len(err.value.details["candidates"]) == 2
    assert client.state()["fields"]["4269.65569.0"] == ""
    selector = first["selector"]
    answer = client.run_scenario([
        {"op": "set", "values": [[selector, "Filter*"]]},
        {"op": "state", "expect": {"fields": {selector: "Filter*"}},
         "save": {"filter": "field:InventValueReportTmpLine.Resource"}},
    ], full_final=True)
    assert answer["ok"] and answer["variables"]["filter"] == "Filter*"
    assert answer["final"]["fields"]["4218.65570.0"] == "Second"
    assert "query_fields" not in client.state(full=True, format="legacy")


@needs_browser
def test_scenario_full_state_can_assert_and_save_fields(client):
    client.open("PurchTableListPage")
    answer = client.run_scenario([{
        "op": "state", "full": True, "expect": {"fields": {"GenerateLP": "Yes"}, "enabled": ["buttonConfirm"]},
        "save": {"lp": "field:GenerateLP"},
    }], full_final=True)
    assert answer["ok"] and answer["variables"] == {"lp": "Yes"}
    assert answer["final"]["fields"]["GenerateLP"] == "Yes"
    assert answer["final"]["controls"]["buttons"]


@needs_browser
@pytest.mark.parametrize("menu,verified", [
    ("DemoDropDialog", True), ("DemoDropDialogIgnored", False), ("DemoDropDialogWrong", False),
    ("DemoDropDialogAmbiguous", False),
])
def test_drop_dialog_requires_one_input_click_and_the_foreground_popup(model_client, menu, verified):
    client = model_client
    client.open(menu)
    if verified:
        state = client.press("VendorHold")
        assert state["via"] == "input" and state["dialog_verified"] is True
        assert state["scope"] == "dialog" and state["form"] == "VendOnHoldUpdate"
        assert "dialog" in state["changed"] and "unchanged" not in state
    else:
        result = client.run_scenario([
            {"op": "press", "name": "VendorHold"}, {"op": "state"},
        ], stop_on_mismatch=False)
        assert not result["ok"] and len(result["steps"]) == 1
        assert result["steps"][0]["error"] == "dialog_unverified" and result["steps"][0]["details"]["clicked"]
        assert client.scenario_receipt()["steps"][0]["effect"] == "unknown"
    counts = client.call("fixture counts", lambda: client.page.evaluate("([window.holdClicks, window.modelClicks])"))
    assert counts == [1, 0]


@needs_browser
def test_open_reports_a_foreground_menu_error_and_keeps_the_dialog(client):
    with pytest.raises(D365WebError) as refused:
        client.open("DemoMissingDisplay")
    error = refused.value
    assert error.code == "open_failed" and error.status == "failed"
    assert error.details["menu_item"] == "DemoMissingDisplay"
    assert error.details["dialog_form"] == "SysBoxForm" and "does not exist" in error.message
    state = client.state()
    assert state["scope"] == "dialog" and state["dialog_severity"] == "error"
    assert state["buttons"] == ["Close"]
    scenario = client.run_scenario([
        {"op": "open", "menu_item": "DemoMissingDisplay"},
        {"op": "press", "name": "Close"},
    ], stop_on_mismatch=False)
    assert not scenario["ok"] and len(scenario["steps"]) == 1 and scenario["steps"][0]["error"] == "open_failed"
    assert client.state()["dialog_severity"] == "error"
    client.press("Close")
    assert client.open("PurchTableListPage")["form"] == "PurchTable"
    prompt = client.open("DemoLaunchPrompt")
    assert prompt["scope"] == "dialog" and "dialog_severity" not in prompt


@needs_browser
@pytest.mark.parametrize("fixture,menu", [
    ("client", "DemoBusyPressError"), ("model_client", "DemoBusyPressError"),
    ("client", "DemoIdlePressError"),
])
def test_press_reports_the_new_foreground_error_without_waiting_for_idle(request, fixture, menu):
    client = request.getfixturevalue(fixture)
    client.open(menu)
    started = time.monotonic()
    with pytest.raises(D365WebError) as caught:
        client.press("OkButton")
    error = caught.value
    assert time.monotonic() - started < client.config.step_timeout / 2
    assert error.code == "press_failed" and error.status == "failed"
    assert error.details["effects"] == "unknown" and error.details["pressed"] == "OkButton"
    if fixture == "model_client":
        assert error.details["via"] == "model"
    assert error.details["dialog_form"] == "SysBoxForm" and error.details["buttons"] == ["Close"]
    assert "You've received multiple errors" in error.message
    assert "Menu item inventabcupdate could not be opened\nOperation canceled" in error.message
    assert "Collapsed internal detail" not in error.message and "lab-secret" not in error.message
    assert "rendered-secret" not in error.message and "***" in error.message
    assert client.state()["dialog_severity"] == "error"
    assert client.call("count", lambda: client.page.evaluate("window.errorPresses")) == 1
    assert client.press("Close")["form"] == "PurchTable"

    client.open(menu)
    scenario = client.run_scenario([
        {"op": "press", "name": "OkButton"},
        {"op": "press", "name": "Close"},
    ], stop_on_mismatch=False)
    assert not scenario["ok"] and len(scenario["steps"]) == 1
    step = scenario["steps"][0]
    assert step["error"] == "press_failed" and step["details"]["pressed"] == "OkButton"
    assert "Operation canceled" in step["message"]
    assert client.scenario_receipt()["steps"] == [
        {"step": 1, "op": "press", "effect": "unknown", "error": "press_failed"},
    ]
    assert client.state()["dialog_severity"] == "error"


@needs_browser
@pytest.mark.parametrize("menu,form", [("DemoHiddenPressError", "PurchTable"), ("DemoPressWarning", "SysBoxForm")])
def test_press_does_not_promote_hidden_errors_or_warning_dialogs(client, menu, form):
    client.open(menu)
    assert client.press("OkButton")["form"] == form


@needs_browser
@pytest.mark.parametrize("kind", ["existing", "covered"])
def test_press_ignores_an_existing_or_covered_error_box(client, kind):
    client.open("DemoIdlePressError")
    client.call("fixture arrangement", lambda: client.page.evaluate("""(() => {
        const run = document.querySelector('[data-dyn-formname=DemoRun]');
        if (KIND === 'existing') {
            run.dataset.dynFormname = 'SysBoxForm';
            run.insertAdjacentHTML('beforeend', '<div data-dyn-role="MessageBox"><span class="Error-symbol">Old error</span></div>');
            run.querySelector('button').onclick = () => {};
        } else {
            const cover = document.createElement('div');
            cover.style.cssText = 'position:fixed;left:540px;top:40px;width:300px;height:300px;z-index:10';
            document.body.append(cover);
        }
    })()""".replace("KIND", repr(kind))))
    state = client.press("OkButton")
    assert state["form"] == "SysBoxForm" and state["dialog_severity"] == "error"
    assert client.call("count", lambda: client.page.evaluate("window.errorPresses")) == (kind == "covered")


@needs_browser
@pytest.mark.parametrize("box_on_top", [True, False])
def test_lookup_does_not_hide_a_reachable_confirmation(client, box_on_top):
    client.open("PurchTableListPage")
    client.call("open lookup and a question", lambda: client.page.evaluate("""(() => {
        const lookup = document.createElement('div');
        lookup.className = 'lookup-popup';
        lookup.setAttribute('data-dyn-role', 'Popup');
        lookup.setAttribute('data-dyn-form-name', 'DimensionSelectAccountStructure');
        lookup.style.cssText = 'position:fixed;left:200px;top:80px;width:350px;height:200px;background:white;z-index:10';
        lookup.innerHTML = '<input aria-label="lookup filter">';
        document.body.append(lookup);
        lookup.firstElementChild.focus();
        const box = document.createElement('div');
        box.setAttribute('role', 'dialog');
        box.setAttribute('data-dyn-form-name', 'SysBoxForm');
        box.style.cssText = 'position:fixed;left:240px;top:110px;width:260px;height:100px;background:white;z-index:' +
            (BOX_ON_TOP ? 20 : 5);
        box.innerHTML = '<div data-dyn-role="MessageBox">Add the account structure now?</div>' +
            '<button data-dyn-role="Button" data-dyn-controlname="Yes">Yes</button>' +
            '<button data-dyn-role="Button" data-dyn-controlname="No">No</button>';
        document.body.prepend(box);
        box.querySelector('[data-dyn-controlname=Yes]').onclick = () => box.remove();
    })()""".replace("BOX_ON_TOP", str(box_on_top).lower())))
    state = client.state()
    if box_on_top:
        assert state["form"] == "SysBoxForm" and state["buttons"] == ["Yes", "No"]
        assert client.press("Yes")["form"] == "DimensionSelectAccountStructure"
    else:
        assert state["form"] == "DimensionSelectAccountStructure"
        assert "Yes" not in state["buttons"]
        with pytest.raises(D365WebError) as caught:
            client.press("Yes")
        assert caught.value.code == "not_found"


@needs_browser
def test_named_focus_reaches_a_draft_grid_cell_before_the_editor_exists(client):
    client.open("PurchTableListPage")
    client.call("insert a materialized blank grid row", lambda: client.page.evaluate("""(() => {
        const grid = document.createElement('div');
        grid.setAttribute('data-dyn-role', 'ReactList');
        grid.setAttribute('data-dyn-controlname', 'DraftGrid');
        grid.style.cssText = 'position:fixed;left:540px;top:200px;width:220px;height:65px;background:white';
        grid.innerHTML = '<div role="row" style="top:0"><div role="columnheader" aria-colindex="1" ' +
            'data-dyn-controlname="GroupCode">Group code</div></div>' +
            '<div role="row" aria-rowindex="2" style="top:24px"><div role="gridcell" aria-colindex="1" ' +
            'style="width:160px;height:24px;border:1px solid"></div></div>';
        document.querySelector('#main').append(grid);
        const cell = grid.querySelector('[role=gridcell]');
        cell.onmousedown = event => {
            if (cell.firstChild) return;
            event.preventDefault();
            cell.innerHTML = '<input data-dyn-controlname="GroupCode">';
            cell.firstChild.focus();
        };
    })()"""))
    state = client.run_scenario([{"op": "focus", "grid": "DraftGrid", "row": 0, "column": "Group code"}])
    assert state["ok"], state
    assert state["steps"][0]["focused"] == {"grid": "DraftGrid", "row": 0, "column": "Group code"}
    client.type("DRAFT")
    assert client.call("inspect the draft cell", lambda: client.page.evaluate(
        "document.querySelector('[role=gridcell] [data-dyn-controlname=GroupCode]').value"
    )) == "DRAFT"

    with pytest.raises(D365WebError) as caught:
        client.focus(grid="DraftGrid", row=1, column="Group code")
    assert caught.value.code == "not_found"
    assert client.focus(field="AccountNum")["focused"] == {"field": "AccountNum"}


@needs_browser
def test_segmented_entry_uses_a_focused_editor_in_model_mode(model_client):
    client = model_client
    client.open("PurchTableListPage")
    client.call("install a segmented-entry model", lambda: client.page.evaluate("""(() => {
        const input = document.querySelector('#acct');
        const field = input.closest('[data-dyn-controlname]');
        field.setAttribute('data-dyn-role', 'SegmentedEntry');
        const prior = $dyn.context;
        window.modelSets = 0;
        window.editorFocused = false;
        $dyn.callFunction = (fn, ctx, args) => fn.apply(ctx, args);
        input.addEventListener('focus', () => { window.editorFocused = true; });
        $dyn.context = n => n === field ? {_typeName:'Segmented', SetValue: value => {
            window.modelSets++;
            if (window.editorFocused) input.value = value;
        }} : prior(n);
    })()"""))
    state = client.set({"AccountNum": "US-123"})
    assert state["fields"]["AccountNum"] == "US-123", state
    assert state["applied"][0]["via"] == "model"
    assert client.call("verify focus preceded the model write", lambda: client.page.evaluate(
        "[window.editorFocused, window.modelSets]"
    )) == [True, 1]


@needs_browser
def test_vertical_tab_activates_when_the_first_click_only_focuses(model_client):
    client = model_client
    client.open("PurchTableListPage")
    client.call("install vertical pivot markup", lambda: client.page.evaluate("""(() => {
        document.documentElement.style.zoom = '0.75';
        const tabs = document.createElement('div');
        tabs.setAttribute('data-dyn-role','VerticalTabs');
        tabs.innerHTML = '<ul role="tablist"><li role="tab" id="ledgerTab" tabindex="0" ' +
            'aria-selected="false" data-dyn-controlname="TabLedgerVAT_header">Ledger and sales tax</li></ul>' +
            '<div id="ledgerPanel" role="tabpanel" data-dyn-role="PivotItem" data-dyn-controlname="TabLedgerVAT" ' +
            'aria-labelledby="ledgerTab" style="display:none;width:180px;height:40px">Ledger fields</div>';
        document.querySelector('#main').prepend(tabs);
        const header = tabs.querySelector('#ledgerTab');
        header.onclick = () => header.focus();
        header.onkeydown = event => {
            if (event.key !== ' ') return;
            event.preventDefault();
            header.setAttribute('aria-selected', 'true');
            tabs.querySelector('#ledgerPanel').style.display = 'block';
        };
    })()"""))
    state = client.press("TabLedgerVAT")
    assert state["pressed"] == "TabLedgerVAT" and not state.get("unchanged")
    assert client.call("verify the tab is selected", lambda: client.page.evaluate(
        "document.getElementById('ledgerTab').getAttribute('aria-selected')"
    )) == "true"


@needs_browser
def test_open_reports_foreground_error_while_d365_is_busy(client):
    client.open("PurchTableListPage")  # Exclude browser startup from the error detection deadline.
    started = time.monotonic()
    with pytest.raises(D365WebError) as caught:
        client.open("DemoBusyMissingDisplay")
    assert time.monotonic() - started < client.config.step_timeout / 2
    assert caught.value.code == "open_failed" and caught.value.status == "failed"
    assert client.state()["buttons"] == ["Close"]
    assert client.press("Close")["form"] == "PurchTable"


@needs_browser
def test_press_action_overlay_keeps_state_and_obeys_capture_visibility(client):
    client.open("PurchTableListPage")
    state_off = client.press("185")
    assert client.call("no overlay", lambda: client.page.evaluate("!!document.__pondntActionOverlay")) is False
    client.config.show_actions = "full"
    client.config.show_actions_lane = "w1"
    client.config.show_actions_dwell_ms = 25
    assert client.press("185") == state_off
    assert client.press("185") == state_off
    visual = client.call("inspect overlay", lambda: client.page.evaluate("""(() => {
        const {host, history, label, marker, tints} = document.__pondntActionOverlay;
        const banner = label.closest('aside').getBoundingClientRect();
        const button = tints[0].element;
        return {closed: host.shadowRoot === null, pointer: getComputedStyle(host).pointerEvents,
                lane: label.textContent, entries: history.children.length, marked: !marker.hidden,
                tag:button.tagName, color:getComputedStyle(button).backgroundColor,
                inset: [Math.round(innerWidth - banner.right), Math.round(innerHeight - banner.bottom)]};
    })()"""))
    assert visual == {"closed": True, "pointer": "none", "lane": "w1", "entries": 2, "marked": False,
                      "tag": "BUTTON", "color": "rgb(249, 218, 145)", "inset": [12, 12]}
    clean = client.screenshot(inline=True)
    visible = client.screenshot(inline=True, include_overlay=True)
    assert clean["sha256"] != visible["sha256"]
    assert client.screenshot(inline=True)["sha256"] == clean["sha256"]

    actor = "Crocodile · SA1 rehearsal on the D365 customer list · job sa1-w1-20261208"
    client.label_lane(actor)
    client.press("185")
    heading = client.call("inspect full actor label", lambda: client.page.evaluate("""(() => {
        const {label} = document.__pondntActionOverlay;
        return {text: label.textContent, fits: label.scrollWidth === label.clientWidth,
                wraps: label.offsetHeight > parseFloat(getComputedStyle(label).lineHeight)};
    })()"""))
    assert heading == {"text": "w1 · " + actor, "fits": True, "wraps": True}


@needs_browser
def test_ribbon_button_changes_its_background_and_clean_capture_hides_it(client, monkeypatch):
    client.open("PurchTableListPage")
    client.call("wire fixture ribbon tab", lambda: client.page.evaluate("""(() => {
        const button = document.querySelector('[data-dyn-controlname="PurchOrder"] button');
        button.style.cssText = 'background:white;color:#222';
        button.setAttribute('aria-expanded', 'false');
        button.onclick = () => {
            window.pressColor = getComputedStyle(button).backgroundColor;
            button.setAttribute('aria-expanded', 'true');
        };
    })()"""))
    state_off = client.press("PurchOrder")
    client.call("reset fixture tab", lambda: client.page.evaluate(
        """document.querySelector('[data-dyn-controlname="PurchOrder"] button').setAttribute('aria-expanded','false')"""
    ))
    client.config.show_actions = "full"
    client.config.show_actions_dwell_ms = 25
    assert client.press("PurchOrder") == state_off
    visual = client.call("read ribbon paint", lambda: client.page.evaluate("""(() => {
        const {tints, marker, caption} = document.__pondntActionOverlay;
        return {press:window.pressColor, after:getComputedStyle(tints[0].element).backgroundColor,
            framed:!marker.hidden, caption:caption.textContent};
    })()"""))
    assert visual == {"press": "rgb(249, 218, 145)", "after": "rgb(161, 225, 175)",
                      "framed": False, "caption": "Press Purchase order"}

    paints = []
    screenshot = client.page.screenshot

    def inspect_capture(path):
        paints.append(client.page.evaluate(
            "getComputedStyle(document.__pondntActionOverlay.tints[0].element).backgroundColor"
        ))
        return screenshot(path)

    monkeypatch.setattr(client.page, "screenshot", inspect_capture)
    client.screenshot()
    client.screenshot(include_overlay=True)
    assert paints == ["rgb(255, 255, 255)", "rgb(161, 225, 175)"]
    restored = client.call("wait for ribbon restoration", lambda: client.page.evaluate("""(async () => {
        const {element, animation} = document.__pondntActionOverlay.tints[0];
        await animation.finished;
        return getComputedStyle(element).backgroundColor;
    })()""", await_promise=True))
    assert restored == "rgb(255, 255, 255)"


@needs_browser
def test_control_tint_follows_fields_rows_and_clicks(client):
    client.config.show_actions = "full"
    client.config.show_actions_dwell_ms = 25
    client.open("PurchTableListPage")
    assert client.set({"AccountNum": "US-123"})["fields"]["AccountNum"] == "US-123"
    field = client.call("inspect painted field", lambda: client.page.evaluate("""(() => {
        const {tints, marker} = document.__pondntActionOverlay;
        const input = tints[0].element;
        return [input.id, input.tagName, getComputedStyle(input).backgroundColor, !marker.hidden];
    })()"""))
    assert field == ["acct", "INPUT", "rgb(161, 225, 175)", False]

    client.call("give the field an opaque background image", lambda: client.page.evaluate("""(() => {
        document.querySelector('#acct').style.cssText = 'background:linear-gradient(#333,#333);color:white';
    })()"""))
    client.set({"AccountNum": "US-124"})
    shadow = client.call("inspect the control's own inset highlight", lambda: client.page.evaluate(
        "getComputedStyle(document.querySelector('#acct')).boxShadow"
    ))
    assert "rgba(36, 90, 50, 0.6)" in shadow and "inset" in shadow

    client.select_row("LineSpec", match={"Item": "A0002"})
    row = client.call("inspect painted row", lambda: client.page.evaluate("""(() => {
        const {target, tints, marker} = document.__pondntActionOverlay;
        return {marked:!marker.hidden, cells:tints.filter(t=>t.element.matches('[role=gridcell]')).length,
            editors:tints.filter(t=>t.element.matches('input')).length,
            sameRow:tints.every(t=>t.element.closest('[role=row]') === target)};
    })()"""))
    assert row == {"marked": False, "cells": 3, "editors": 3, "sameRow": True}

    x, y = client.call("find fixture button", lambda: client.page.evaluate("""(() => {
        const r = document.querySelector('[data-dyn-controlname="185"] button').getBoundingClientRect();
        return [r.x + r.width / 2, r.y + r.height / 2];
    })()"""))
    client.click(x, y)
    assert client.call("paint recognized click", lambda: client.page.evaluate(
        "document.__pondntActionOverlay.tints[0].element.closest('[data-dyn-controlname]').dataset.dynControlname"
    )) == "185"

    client.click(890, 35)
    assert client.call("keep a point marker on empty space", lambda: client.page.evaluate(
        "!document.__pondntActionOverlay.marker.hidden && !document.__pondntActionOverlay.tints.length"
    )) is True


@needs_browser
def test_lane_label_and_safe_action_log_follow_a_running_scenario(client, tmp_path):
    from boring_pondnt.d365web_server import create_server
    from test_d365web_server import call

    client.config.show_actions = "full"
    client.config.show_actions_lane = "w1"
    client.config.show_actions_dwell_ms = 25
    server = create_server(client, tmp_path, log_calls=True)
    client.open("PurchTableListPage")
    client.call("fixture field", lambda: client.page.evaluate("""document.getElementById('main').insertAdjacentHTML(
        'afterbegin', '<div data-dyn-controlname="LabToken" data-dyn-role="Input"><input></div>')"""))
    error, label = call(server, "web_label", {"text": "terra-1 · O2C-012 · job 523d12a0"})
    assert not error
    client.budget = .01
    error, running = call(server, "web_run_scenario", {"steps": [
        {"op": "set", "values": [["OrderAccount", "1002"], ["LabToken", "Z"]], "note": "Set order inputs"},
        {"op": "lookup", "field": "OrderAccount", "pick": "1003", "note": "Pick the vendor"},
    ]})
    assert not error and running["status"] == "running"
    error, next_label = call(server, "web_label", {"text": "next-job", "show_actions": "off"})
    assert not error
    error, missing = call(server, "web_label", {"text": ""})
    assert error and missing["code"] == "conflict"
    error, stale = call(server, "web_label", {"text": "", "label_id": label["label_id"]})
    assert error and stale["code"] == "conflict"
    client.budget = 20
    error, result = call(server, "web_wait", {})
    assert not error and result["ok"] and result["run_id"] == running["run_id"]
    visible = client.call("new-job observation", lambda: client.page.evaluate("!!document.__pondntActionOverlay"))
    assert visible is False  # The successor's mode clears the old panel at the next browser operation.
    error, _ = call(server, "web_label", {"text": "", "label_id": next_label["label_id"]})
    assert not error

    lines = [json.loads(line) for line in (tmp_path / "calls-d365web.jsonl").read_text(encoding="utf-8").splitlines()]
    run = [line for line in lines if line.get("run_id") == result["run_id"]]
    assert len(run) == 4 and {line["actor"] for line in run} == {label["actor"]}
    steps = [line for line in run if line["record"] == "step"]
    assert [(line["step"], line["op"]) for line in steps] == [(1, "set"), (2, "lookup")]
    assert [(t["control"], t["value"]) for t in steps[0]["targets"]] == [
        ("OrderAccount", "1002"), ("LabToken", "••••"),
    ]
    assert steps[1]["targets"][0]["value"] == "1003"
    assert isinstance(steps[1]["targets"][0]["row"], int)
    assert '"value":"Z"' not in (tmp_path / "calls-d365web.jsonl").read_text(encoding="utf-8")


@needs_browser
def test_overlay_recovers_after_navigation_then_collapses_when_idle(client):
    client.config.show_actions = "full"
    client.config.show_actions_lane = "w2"
    assert client.open("PurchTableListPage")["form"] == "PurchTable"
    client.label_lane("temporary replay", ttl_seconds=1, show_actions="banner")
    client.config.show_actions_idle_minutes = .006
    assert client.open("DemoLaunchPrompt")["form"] == "SysBoxForm"
    state = client.call("recreated banner", lambda: client.page.evaluate("""(() => {
        const {label, history, marker} = document.__pondntActionOverlay;
        return [label.textContent, history.children.length, marker.hidden];
    })()"""))
    assert state == ["w2 · temporary replay", 2, True]
    idle = client.call("wait for idle banner", lambda: client.page.evaluate("""new Promise(resolve => {
        setTimeout(() => {
            const {label, history, status} = document.__pondntActionOverlay;
            resolve([label.textContent, history.hidden, status.dataset.result]);
        }, 600);
    })""", await_promise=True))
    assert idle == ["w2", True, "idle"]
    client.press("Close")
    header = client.call("label expired", lambda: client.page.evaluate("document.__pondntActionOverlay.label.textContent"))
    assert header == "w2"


@needs_browser
def test_action_preview_refuses_a_replaced_control_before_dispatch(client):
    client.config.show_actions = "full"
    client.config.show_actions_dwell_ms = 150
    client.open("PurchTableListPage")
    client.call("watch preview", lambda: client.page.evaluate("""(() => {
        const observer = setInterval(() => {
            if (!document.__pondntActionOverlay?.caption.textContent.startsWith('Press')) return;
            clearInterval(observer);
            const button = document.querySelector('[data-dyn-controlname="185"]');
            window.previewPressed = false;
            const replacement = button.cloneNode(true);
            replacement.addEventListener('click', () => { window.previewPressed = true; });
            button.replaceWith(replacement);
        }, 10);
    })()"""))
    with pytest.raises(D365WebError) as changed:
        client.press("185")
    assert changed.value.code == "conflict" and changed.value.status == "refused"
    assert client.call("click count", lambda: client.page.evaluate("window.previewPressed")) is False


@needs_browser
def test_set_reads_back_and_reports_new_messages(client):
    client.open("PurchTableListPage")
    state = client.set({"OrderAccount": "1002", "OneTime": "yes"})
    assert state["applied"] == [{"field": "OrderAccount", "value": "1002", "now": "1002"},
                                {"field": "OneTime", "value": "yes", "now": "Yes"}]
    assert state["readonly"]["VendorName"] == "Lande Packaging Supplies" and "new_messages" not in state
    state = client.set({"Vendor account": "ZZZZ", "OneTime": "no"})  # label works too
    assert state["stopped_at"] == "Vendor account" and state["fields"]["OneTime"] == "Yes"  # stopped before
    assert [a["field"] for a in state["applied"]] == ["Vendor account"]
    assert state["new_messages"][0]["severity"] == "warning" and "'ZZZZ'" in state["new_messages"][0]["text"]
    with pytest.raises(D365WebError) as error:
        client.set({"VendorName": "x"})
    assert error.value.code == "conflict" and "read-only" in error.value.message
    with pytest.raises(D365WebError) as error:
        client.set({"Vendor": "x"})
    assert error.value.code == "not_found" and "OrderAccount (Vendor account)" in error.value.details["similar"]


@needs_browser
@pytest.mark.parametrize("event", ["redraw", "rejection", "invalid_text", "new_notice", "error"])
def test_set_distinguishes_a_redrawn_warning_from_validation(client, event):
    client.open("PurchTableListPage")
    warning = "The example field does not exist."
    severity = "error" if event == "error" else "warning"
    client.call("fixture", lambda: client._ensure().evaluate("""(([event, severity, warning]) => {
        const input = document.getElementById('acct');
        input.setAttribute('aria-invalid', 'false');
        $dyn.messaging = {MessageType: {warning: 1}, MessageCenterManager: {messages: [
            {messageId: 31, type: 1, text: warning, isMessage: true},
        ]}};
        message(severity, warning);
        input.addEventListener('change', () => {
            const bar = document.getElementById('mbar');
            if (event !== 'new_notice') {
                bar.replaceChildren();
                message(severity, warning);
            }
            if (event === 'rejection') input.value = '';
            if (event === 'invalid_text') input.setAttribute('aria-invalid', 'true');
            if (event === 'new_notice') $dyn.messaging.MessageCenterManager.messages.push(
                {messageId: 32, type: 1, text: warning, isMessage: true});
        });
    })(""" + json.dumps([event, severity, warning]) + ")"))
    state = client.set({"AccountNum": "US-123", "OneTime": "yes"})
    if event == "redraw":
        assert state["fields"]["OneTime"] == "Yes"
        assert state["messages"] == [{"severity": "warning", "text": warning}]
        assert "new_messages" not in state
    else:
        assert state["fields"]["OneTime"] == "No"
        assert state["stop_reason"] == "validation"
        assert state["new_messages"] == [{"severity": severity, "text": warning}]
        if event == "invalid_text":
            assert state["applied"][0]["invalid"] is True


@needs_browser
def test_grid_cells_by_nth_and_row_selection(client):
    client.open("PurchTableListPage")
    state = client.set({"PurchLine_Qty[1]": "11"})
    assert state["grids"][0]["rows"][1]["values"] == ["2", "A0002", "11"]
    state = client.select_row("LineSpec", match={"Item": "A0002"})
    assert state["selected"] == {"grid": "LineSpec", "row": 1}
    assert state["grids"][0]["rows"][1].get("selected") is True
    with pytest.raises(D365WebError) as error:
        client.select_row("LineSpec", match={"PurchLine_ItemId": "GHOST"})
    assert error.value.code == "not_found"
    grid = client.grid("LineSpec")
    assert grid["visible_rows"] == 2


@needs_browser
@pytest.mark.parametrize("change", [
    "g.setAttribute('aria-rowcount', '5')",
    """const rows = g.querySelectorAll('[role=row][aria-rowindex]');
        rows[0].querySelectorAll('input').forEach((field, i) => {
            field.value = rows[1].querySelectorAll('input')[i].value;
        });""",
])
def test_select_row_without_unique_complete_grid_evidence_is_unverified(client, change):
    client.open("PurchTableListPage")
    client.call("grid-fixture", lambda: client._ensure().evaluate(
        "(() => {const g = document.getElementById('lines');" + change + "})()"))
    state = client.select_row("LineSpec", 1)
    assert state["selected"] == {"grid": "LineSpec", "row": 1}
    assert state["active"]["row"] == 1 and state["selection_verified"] is False


@needs_browser
def test_select_row_ignores_a_zero_recid_in_an_incomplete_grid(client):
    client.open("PurchTableListPage")
    client.call("grid-fixture", lambda: client._ensure().evaluate("""(() => {
        const g = document.getElementById('lines');
        g.setAttribute('aria-rowcount', '5');
        const vm = $dyn.context(g);
        vm.getActiveRowAriaNumber = () => 3;
        vm.ActiveRowTrackingId = 'active';
        vm.getRecIdFromTrackingId = () => '0';
    })()"""))
    state = client.select_row("LineSpec", 1)
    assert state["selection_verified"] is False and "recid" not in state["active"]


@needs_browser
@pytest.mark.parametrize("mapping", ["verified", "wrong_active", "duplicate_recid", "invalid_roundtrip"])
def test_select_row_uses_the_model_recid_in_a_virtualized_grid(client, mapping):
    client.open("PurchTableListPage")
    script = """(() => {
        const g = document.getElementById('lines');
        g.setAttribute('aria-rowcount', '81');
        const vm = $dyn.context(g);
        const tracking = ['track-first', 'track-second'];
        const recids = MODE === 'duplicate_recid' ? ['5637144588', '5637144588'] : ['5637144576', '5637144588'];
        vm.getRowIndexFromElement = row => Number(row.getAttribute('aria-rowindex')) - 2;
        vm.getTrackingIdFromRowIndex = index => tracking[index];
        vm.getRowIndexFromTrackingId = id => tracking.indexOf(id);
        vm.getRecIdFromTrackingId = id => recids[tracking.indexOf(id)];
        Object.defineProperty(vm, 'ActiveRowTrackingId', {
            get: () => tracking[vm.getActiveRowAriaNumber() - 2] || tracking[0]
        });
        if (MODE === 'wrong_active' || MODE === 'duplicate_recid') vm.getActiveRowAriaNumber = () => 2;
        if (MODE === 'invalid_roundtrip') vm.getRowIndexFromTrackingId = () => 0;
    })()""".replace("MODE", json.dumps(mapping))
    client.call("grid-fixture", lambda: client._ensure().evaluate(script))
    state = client.select_row("LineSpec", 1)
    assert state["selection_verified"] is (mapping == "verified")
    assert state["active"]["recid"] == ("5637144576" if mapping == "wrong_active" else "5637144588")
    assert state.get("active_differs", False) is (mapping == "wrong_active")


@needs_browser
@pytest.mark.parametrize("mode", ["space", "click", "rebound", "focus_lost", "no_tracking", "mixed", "warning"])
def test_grid_checkbox_set_stays_on_the_requested_row(client, mode):
    client.open("PurchTableListPage")
    script = """(() => {
        const g = document.getElementById('lines');
        const rows = [...g.querySelectorAll('[role=row][aria-rowindex]')]
            .sort((a, b) => Number(a.getAttribute('aria-rowindex')) - Number(b.getAttribute('aria-rowindex')));
        const vm = $dyn.context(g);
        const tracking = ['existing', MODE === 'no_tracking' ? '' : 'new'];
        vm.getActiveRowAriaNumber = () => 3;
        vm.getRowIndexFromElement = row => rows.indexOf(row);
        vm.getTrackingIdFromRowIndex = index => tracking[index];
        vm.getRowIndexFromTrackingId = id => tracking.indexOf(id);
        vm.getRecIdFromTrackingId = id => id === 'existing' ? '5637144588' : '0';
        const events = window.checkboxEvents = [];
        const boxes = rows.map((row, index) => {
            const cell = document.createElement('div');
            cell.setAttribute('role', 'gridcell');
            cell.setAttribute('data-dyn-controlname', 'Blocking');
            const box = document.createElement('span');
            box.className = 'box';
            box.setAttribute('role', 'checkbox');
            box.setAttribute('aria-checked', index === 1 && MODE === 'mixed' ? 'mixed' : 'false');
            box.tabIndex = 0;
            cell.append(box);
            row.append(cell);
            box.addEventListener('keydown', event => {
                if (event.key !== ' ') return;
                events.push('space:' + index);
                event.preventDefault();
                box.setAttribute('aria-checked', box.getAttribute('aria-checked') === 'true' ? 'false' : 'true');
            });
            box.addEventListener('click', event => {
                event.stopPropagation();
                events.push('click:' + index);
                box.focus();
                if (MODE === 'click') box.setAttribute('aria-checked', 'true');
                if (MODE === 'rebound') {
                    tracking[index] = 'replacement';
                    box.setAttribute('aria-checked', 'true');
                }
                if (MODE === 'focus_lost') boxes[0].focus();
                if (MODE === 'warning') {
                    const warning = document.createElement('div');
                    warning.setAttribute('data-dyn-role', 'MessageBarSection');
                    warning.className = 'messageBarSection-warning';
                    warning.textContent = 'Cannot change this row';
                    g.prepend(warning);
                }
            });
            return box;
        });
        window.checkBoxes = boxes;
    })()""".replace("MODE", json.dumps(mode))
    client.call("checkbox-fixture", lambda: client._ensure().evaluate(script))
    steps = [
        {"op": "set", "values": {"Blocking": "Yes"}},
        {"op": "set", "values": {"OneTime": "Yes"}},
    ]
    result = client.run_scenario(steps, stop_on_mismatch=False)

    expected_events = ["click:1", "space:1"] if mode == "space" else ["click:1"]
    if mode in ("space", "click"):
        assert result["ok"] and len(result["steps"]) == 2
        again = client.set({"Blocking": "Yes"})
        assert again["applied"] == [{"field": "Blocking", "value": "Yes", "now": "Yes"}]
    else:
        assert not result["ok"] and len(result["steps"]) == 1
        assert result["steps"][0]["error"] == "set_incomplete"
        assert result["steps"][0]["stop_reason"] == ("validation" if mode == "warning" else "unverified")
        if mode in ("no_tracking", "mixed"):
            expected_events = []
    assert client.call("checkbox-events", lambda: client._ensure().evaluate("window.checkboxEvents")) == expected_events
    states = client.call("checkbox-state", lambda: client._ensure().evaluate(
        "window.checkBoxes.map(box => box.getAttribute('aria-checked'))"))
    assert states == ["false", {
        "space": "true", "click": "true", "rebound": "true", "mixed": "mixed",
    }.get(mode, "false")]
    assert client.state()["fields"]["OneTime"] == ("Yes" if mode in ("space", "click") else "No")


@needs_browser
def test_state_and_open_report_dirty_sources_without_navigating(client):
    client.open("PurchTableListPage")
    def evaluate(expression):
        return client.call("fixture", lambda: client._ensure().evaluate(expression))
    evaluate("""(() => {
        const form = document.querySelector('[data-dyn-form-name=PurchTable]');
        window.editState = 'dirty';
        const model = {AreDataSourcesDirty: () => {
            if (editState === 'unknown') throw new Error('D365 state unavailable');
            return editState === 'dirty';
        }, DataSource: {_relatedCollections: {PurchTable: {IsDirty: true}, PurchLine: {IsDirty: false}}}};
        window.$dyn.context = el => el === form ? model : null;
    })()""")
    state = client.state()
    assert state["unsaved"] == ["PurchTable"]
    assert state["dirty_forms"] == [{"form": "PurchTable", "datasources": ["PurchTable"]}]
    with pytest.raises(D365WebError) as conflict:
        client.open("OtherForm")
    assert conflict.value.code == "conflict"
    assert conflict.value.details["dirty_forms"] == state["dirty_forms"]
    assert client.state()["url"] == state["url"]

    evaluate("window.editState = 'unknown'")
    assert client.state()["unsaved_unknown"] is True
    with pytest.raises(D365WebError) as unknown:
        client.open("OtherForm")
    assert unknown.value.code == "unavailable"
    assert client.state()["url"] == state["url"]

    evaluate("window.editState = 'clean'")
    assert not client.state().get("unsaved")
    assert "OtherForm" in client.open("OtherForm")["url"]


@needs_browser
def test_dialog_scope_and_lookup(client):
    client.open("PurchTableListPage")
    state = client.press("New")
    assert state["scope"] == "dialog" and state["form"] == "PurchCreateOrder"
    assert state["fields"] == {"OrderAccount": ""} and state["buttons"] == ["OK", "Cancel"]
    state = client.set({"OrderAccount": "1001"})  # the dialog's field, not the form's
    assert state["fields"] == {"OrderAccount": "1001"}
    state = client.press("Cancel")
    assert state["scope"] == "form" and state["fields"]["OrderAccount"] == ""
    state = client.lookup("OrderAccount")
    assert state["scope"] == "lookup" and state["form"] == "VendTableLookup"
    assert [r["values"][0] for r in state["grids"][0]["rows"]] == ["1001", "1002"]
    state = client.lookup("OrderAccount", pick="1003")  # not in view: typed to filter
    assert state["scope"] == "form" and state["fields"]["OrderAccount"] == "1003"
    assert state["readonly"]["VendorName"] == "Ade Supply Company"


@needs_browser
@pytest.mark.parametrize("mode", ["owned", "manual", "replacement_popup", "replacement_form", "inside_lookup"])
def test_set_only_dismisses_its_own_lookup_and_checks_the_original_form(client, mode):
    client.open("PurchTableListPage")
    if mode == "manual":
        client.call("fixture", lambda: client._ensure().evaluate("document.getElementById('vend').focus()"))
        assert client.key("Alt+ArrowDown")["scope"] == "lookup"
    else:
        assert client.lookup("OrderAccount")["scope"] == "lookup"

    if mode == "replacement_popup":
        client.call("fixture", lambda: client._ensure().evaluate("""(() => {
          const popup=document.querySelector('.lookup-popup');
          popup.id='original-popup';popup.replaceWith(popup.cloneNode(true));
        })()"""))
    elif mode == "replacement_form":
        client.call("fixture", lambda: client._ensure().evaluate("""(() => {
          document.addEventListener('keydown', ev => {
            if (ev.key === 'Escape') {
              const form=document.getElementById('main');
              form.replaceWith(form.cloneNode(true));
            }
          }, {capture:true, once:true});
        })()"""))
    elif mode == "inside_lookup":
        client.call("fixture", lambda: client._ensure().evaluate("""(() => {
          const inner=document.createElement('div');
          inner.setAttribute('data-dyn-controlname', 'AccountNum');
          inner.setAttribute('data-dyn-role','Input');
          inner.appendChild(document.createElement('input'));
          document.querySelector('.lookup-popup').prepend(inner);
        })()"""))

    if mode in ("owned", "inside_lookup"):
        answer = client.set({"AccountNum": "US-123"})
        assert answer["fields"]["AccountNum"] == "US-123"
        if mode == "owned":
            assert answer["scope"] == "form"
            assert answer["fields"]["OrderAccount"] == ""
            assert answer["dismissed"] == ["Lookup VendTableLookup"]
        else:
            assert answer["scope"] == "lookup" and "dismissed" not in answer
    else:
        with pytest.raises(D365WebError) as caught:
            client.set({"AccountNum": "US-123"})
        code = "lookup_close_unverified" if mode == "replacement_form" else "not_found"
        assert caught.value.code == code
        assert client.call("fixture", lambda: client._ensure().evaluate("document.getElementById('acct').value")) == ""
        assert client.state()["scope"] == ("form" if mode == "replacement_form" else "lookup")


@needs_browser
def test_press_and_select_row_say_what_moved(client):
    """The page library's context: a dialog that opens or closes, a press that moves nothing, the grid
    viewmodel's active row (stood in for here by a $dyn.context that follows aria-selected)."""
    client.open("PurchTableListPage")
    state = client.press("New")
    assert state["changed"][:2] == ["form", "dialog"] and "unchanged" not in state
    state = client.press("Cancel")
    assert "dialog" in state["changed"]
    client.call("stand-ins", lambda: client._ensure().evaluate("""(() => {
        const form = document.querySelector('[data-dyn-form-name=PurchTable]');
        const quiet = document.createElement('div');
        quiet.setAttribute('data-dyn-controlname', 'QuietButton'); quiet.setAttribute('data-dyn-role', 'CommandButton');
        quiet.innerHTML = '<button type="button">Quiet</button>';
        form.insertBefore(quiet, form.querySelector('#lines'));
        const grid = () => document.getElementById('lines');
        const model = {getActiveRowAriaNumber: () => { const r = grid().querySelector('[aria-selected=true]');
                         return r ? Number(r.getAttribute('aria-rowindex')) : 2; }};
        model.ActiveRowTrackingId = () => String(model.getActiveRowAriaNumber());
        window.$dyn.context = (e) => { if (e === grid()) return model; throw new Error('none'); };
        window.$dyn.isObservable = (v) => typeof v === 'function' && v === model.ActiveRowTrackingId;
        window.$dyn.peek = (v) => v();
    })()"""))
    state = client.press("QuietButton")
    assert state["unchanged"] is True and "inspect" in state["note"] and state["pressed"] == "QuietButton"
    state = client.select_row("LineSpec", match={"Item": "A0002"})
    assert state["selected"] == {"grid": "LineSpec", "row": 1}
    assert state["active"]["key"] == "3" and state["active"]["values"] == ["2", "A0002", "7"]
    assert state["selection_verified"] is True
    assert state["changed"] == ["record"] and "active_differs" not in state
    state = client.select_row("LineSpec", match={"Item": "A0002"})
    assert state["unchanged"] is True and "already the active record" in state["note"]


@needs_browser
def test_active_list_row_uses_tracking_when_model_and_dom_aria_numbers_differ(client):
    client.open("PurchTableListPage")
    client.call("list view fixture", lambda: client._ensure().evaluate("""(() => {
        const grid = document.getElementById('lines');
        const rows = () => [...grid.querySelectorAll('[role=row][aria-rowindex]:not([aria-rowindex="1"])')]
            .sort((a, b) => Number(a.getAttribute('aria-rowindex')) - Number(b.getAttribute('aria-rowindex')));
        const active = () => Math.max(0, rows().findIndex(row => row.getAttribute('aria-selected') === 'true'));
        const header = grid.querySelector('[role=row]:not([aria-rowindex])');
        header.classList.add('fixedDataTableLayout_header');
        header.setAttribute('aria-rowindex', '1');
        const model = {
            IsHeaderVisible: false,
            getActiveRowAriaNumber: () => active() + 1,
            getRowIndexFromElement: row => Number(row.getAttribute('aria-rowindex')) - 1,
            getTrackingIdFromRowIndex: index => index >= 0 && index < rows().length ? index + 11 : undefined,
            getRowIndexFromTrackingId: tracking => tracking - 11,
            getRecIdFromTrackingId: tracking => tracking + 100,
            get ActiveRowTrackingId() { return active() + 11; },
        };
        window.$dyn.context = element => element === grid ? model : null;
    })()"""))
    result = client.select_row("LineSpec", match={"Item": "A0002"})
    assert result["selection_verified"] is True
    assert result["active"]["key"] == "3"
    assert result["active"]["recid"] == "112"
    assert result["active"]["values"] == ["2", "A0002", "7"]


@needs_browser
def test_save_key_reads_complete_bound_pages_and_resolves_header_aliases(client):
    client.open("PurchTableListPage")
    client.call("save binding fixture", lambda: client._ensure().evaluate("""(() => {
        const grid = document.getElementById('lines');
        const form = document.getElementById('main');
        const key = document.createElement('div'), qty = document.createElement('div');
        key.setAttribute('data-dyn-controlname', 'DetailsItem');
        qty.setAttribute('data-dyn-controlname', 'DetailsQty');
        key.innerHTML = '<input value="A0002">';
        qty.innerHTML = '<input value="7">';
        form.append(key, qty);
        const model = {
            IsHeaderVisible: true,
            DisplayRowCount: 1,
            HasNextPage: true,
            getActiveRowAriaNumber: () => 3,
            getRowIndexFromElement: row => Number(row.getAttribute('aria-rowindex')) - 2,
            getTrackingIdFromRowIndex: index => String(10 + index),
            getRowIndexFromTrackingId: tracking => Number(tracking) - 10,
            getRecIdFromTrackingId: tracking => 1000 + Number(tracking),
            columnInfo: [
                {_name: 'PurchLine_ItemId', _typeName: 'Input', FieldName: 'ItemId', DataSourceName: 'PurchLine'},
            ],
            DataSource: {__array: [
                {_properties: {dataSourceName_internal: 'PurchLine_ds', MasterTrackingId: '10', ItemId: 'A0001'}},
                {_properties: {dataSourceName_internal: 'PurchLine_ds', MasterTrackingId: '11', ItemId: 'A0002'}},
            ]},
        };
        window.fixtureSaveGrid = model;
        window.fixtureDetailsQty = {_DataSourceName: 'PurchLine', _FieldName: 'Qty'};
        window.$dyn.context = el => el === grid ? model : el === key
            ? {_DataSourceName: 'PurchLine', _FieldName: 'ItemId'}
            : el === qty ? window.fixtureDetailsQty : null;
    })()"""))

    def read(op, *args):
        return client.call("read save evidence", lambda: client._js(op, *args))

    grid = "LineSpec"
    names = ["PurchLine_ItemId"]
    assert read("gridKeyRead", grid, names, 1000) == {
        "form_id": "main", "grid_id": "lines", "count": 1, "more": True,
    }
    client.call("last model page", lambda: client._ensure().evaluate("window.fixtureSaveGrid.HasNextPage = false"))
    assert read("gridKeyRead", grid, names, 1000)["incomplete"] is True
    client.call("model reports full count", lambda: client._ensure().evaluate("window.fixtureSaveGrid.DisplayRowCount = 2"))
    complete = read("gridKeyRead", grid, names, 1000)
    assert complete["values"] == [["A0001"], ["A0002"]]
    target = {"index": 1, "key": ["A0002"], "form_id": "main", "grid_id": "lines"}
    assert read("gridKeyRead", grid, names, 1000, {**target, "form_id": "different"}) is None
    assert read("gridKeyRead", grid, names, 1000, target)["recid"] == "1011"
    client.call("another row takes the same key", lambda: client._ensure().evaluate(
        "window.fixtureSaveGrid.DataSource.__array[0]._properties.ItemId = 'A0002'"))
    assert read("gridKeyRead", grid, names, 1000, target) is None
    details = read("saveDetails", ["DetailsItem"], ["DetailsQty"])
    assert details["route"] == {"grid": grid, "columns": names}
    assert details["values"] == {"DetailsItem": "A0002", "DetailsQty": "7"}
    client.call("different form data source", lambda: client._ensure().evaluate(
        "window.fixtureDetailsQty._DataSourceName = 'OtherLine'"))
    assert read("saveDetails", ["DetailsItem"], ["DetailsQty"]) is None


TREE_MARKUP = """(() => {
    // D365's tree markup (10.0.49): li[role=treeitem] with data-dyn-id, aria-level/-expanded/-selected, a
    // header with an expand button, a checkbox and the label span; children render once expanded
    const form = document.querySelector('[data-dyn-form-name=PurchTable]');
    const t = document.createElement('div');
    t.setAttribute('data-dyn-controlname', 'TreeKeys'); t.setAttribute('data-dyn-role', 'Tree');
    t.style.cssText = 'position:absolute;left:20px;top:420px;width:300px';
    const node = (id, label, level, kids) => `<li role="treeitem" data-dyn-id="${id}" aria-level="${level}" aria-selected="false"` +
      (kids ? ` aria-expanded="false"` : '') + ` aria-label="${label} mixed"><div class="treeView-treeItem-header">` +
      `<button type="button" class="treeView-treeExpandCollapse" style="width:12px;height:12px"></button>` +
      `<span role="checkbox" class="treeView-checkbox" aria-checked="${id === 29 ? 'mixed' : 'false'}" ` +
      `style="display:inline-block;width:14px;height:14px"></span><span class="treeView-treeItemLabel">${label}</span></div>` +
      (kids ? `<ul style="display:none">${kids}</ul>` : '') + `</li>`;
    t.innerHTML = '<ul role="tree">' + node(5, 'Activity', 1) + node(28, 'Bank', 1, node(29, 'Cheques', 2) + node(30, 'Fees', 2)) + '</ul>';
    form.appendChild(t);
    t.addEventListener('click', (ev) => {
      const li = ev.target.closest('li');
      const check = ev.target.closest('.treeView-checkbox');
      if (check) {
        window.checked = true;
        if (!window.ignoreTreeCheck) check.setAttribute('aria-checked', String(check.getAttribute('aria-checked') !== 'true'));
        return;
      }
      if (ev.target.closest('button')) {
        if (window.ignoreTreeExpand) return;
        const open = li.getAttribute('aria-expanded') !== 'true';
        li.setAttribute('aria-expanded', String(open)); li.querySelector('ul').style.display = open ? '' : 'none';
        return;
      }
      t.querySelectorAll('li').forEach(x => x.setAttribute('aria-selected', 'false'));
      li.setAttribute('aria-selected', 'true');
    });
})()"""


@needs_browser
def test_tree_nodes_are_read_and_selected_by_path(client):
    client.open("PurchTableListPage")
    client.call("tree", lambda: client._ensure().evaluate(TREE_MARKUP))
    state = client.state()
    assert state["trees"] == [{"name": "TreeKeys", "nodes": [
        {"label": "Activity", "level": 1, "check_state": "unchecked"},
        {"label": "Bank", "level": 1, "expanded": False, "check_state": "unchecked"}]}]
    state = client.tree(["Bank", "Fees"])
    assert state["tree"] == {"name": "TreeKeys", "selected": ["Bank", "Fees"]}
    assert state["trees"][0]["nodes"][1:] == [
        {"label": "Bank", "level": 1, "expanded": True, "check_state": "unchecked"},
        {"label": "Cheques", "level": 2, "check_state": "mixed"},
        {"label": "Fees", "level": 2, "selected": True, "check_state": "unchecked"},
    ]
    assert "record" in state["changed"] and "pane" in state["changed"]
    with pytest.raises(D365WebError) as error:
        client.tree(["Bank", "Loans"])
    assert error.value.code == "not_found" and error.value.details["options"] == ["Cheques", "Fees"]
    assert client.tree(["Bank", "Fees"])["unchanged"] is True
    assert client.call("checked", lambda: client._ensure().evaluate("!!window.checked")) is False


@needs_browser
def test_tree_checkbox_verifies_the_exact_node_after_expanding_parents(client):
    client.open("PurchTableListPage")
    client.call("tree", lambda: client._ensure().evaluate(TREE_MARKUP))
    client.call("duplicate label", lambda: client._ensure().evaluate("""(() => {
        const bank = document.querySelector('[data-dyn-id="28"]');
        const other = bank.cloneNode(true);
        other.setAttribute('data-dyn-id', '40');
        other.querySelector('.treeView-treeItemLabel').textContent = 'Other bank';
        Array.from(other.querySelectorAll('li')).forEach((li, i) => li.setAttribute('data-dyn-id', String(41 + i)));
        bank.after(other);
        window.ignoreTreeExpand = true;
    })()"""))

    with pytest.raises(D365WebError) as error:
        client.tree(["Other bank", "Cheques"], checked=True)
    assert error.value.code == "tree_unverified" and error.value.details["path"] == ["Other bank"]
    client.call("enable expand", lambda: client._ensure().evaluate("window.ignoreTreeExpand = false"))

    state = client.tree(["Other bank", "Cheques"], checked=True)
    assert state["tree"] == {"name": "TreeKeys", "path": ["Other bank", "Cheques"], "check_state": "checked"}
    assert "pane" in state["changed"]
    assert client.tree(["Other bank", "Cheques"], checked=True)["unchanged"] is True

    client.call("ignore checkbox", lambda: client._ensure().evaluate("window.ignoreTreeCheck = true"))
    with pytest.raises(D365WebError) as error:
        client.tree(["Other bank", "Cheques"], checked=False)
    assert error.value.code == "tree_unverified" and error.value.details["path"] == ["Other bank", "Cheques"]
    client.call("enable checkbox", lambda: client._ensure().evaluate("window.ignoreTreeCheck = false"))
    state = client.tree(["Other bank", "Cheques"], checked=False)
    assert state["tree"]["check_state"] == "unchecked" and "pane" in state["changed"]
    assert client.call("original", lambda: client._ensure().evaluate(
        """document.querySelector('[data-dyn-id="29"] [role=checkbox]').getAttribute('aria-checked')"""
    )) == "mixed"


@needs_browser
def test_a_reference_group_names_its_fields_and_is_not_clicked(client):
    client.open("PurchTableListPage")
    client.call("group", lambda: client._ensure().evaluate("""(() => {
        const form = document.querySelector('[data-dyn-form-name=PurchTable]');
        const g = document.createElement('div');
        g.setAttribute('data-dyn-controlname', 'Worker'); g.setAttribute('data-dyn-role', 'ReferenceGroup');
        g.innerHTML = '<label>Worker</label><div data-dyn-controlname="Worker_Name" data-dyn-role="Input"><input value="Julia" ' +
          'onclick="window.clicked = true"></div>';
        form.insertBefore(g, form.querySelector('#lines'));
    })()"""))
    assert client.state()["fields"]["Worker_Name"] == "Julia"
    with pytest.raises(D365WebError) as error:
        client.set({"Worker": "Lars"})
    assert error.value.code == "unsupported" and error.value.details["parts"] == ["Worker_Name"]
    assert client.call("clicked", lambda: client._ensure().evaluate("!!window.clicked")) is False


@needs_browser
def test_a_file_upload_is_listed_and_refused(client):
    client.open("PurchTableListPage")
    client.call("upload", lambda: client._ensure().evaluate("""(() => {
        // D365's \"Upload document\" dialog: a DocumentUpload control with Browse over input[type=file], and Cancel
        const d = document.createElement('div');
        d.className = 'dialog'; d.setAttribute('role', 'dialog'); d.setAttribute('data-dyn-form-name', 'DocumentUpload');
        d.innerHTML = '<div data-dyn-controlname="UploadControl" data-dyn-role="DocumentUpload">' +
          '<input type="file" style="display:none"><div data-dyn-controlname="UploadControlBrowseButton" data-dyn-role="Button">' +
          '<button type="button" onclick="window.browsed = true">Browse</button></div></div>' +
          '<div data-dyn-controlname="Cancel" data-dyn-role="CommandButton"><button type="button" onclick="document.querySelector(&quot;.dialog&quot;).remove()">Cancel</button></div>';
        document.body.appendChild(d);
    })()"""))
    state = client.state()
    assert state["scope"] == "dialog" and state["uploads"] == ["UploadControl"]
    with pytest.raises(D365WebError) as error:
        client.press("Browse")
    assert error.value.code == "unsupported" and error.value.details["upload"] == "UploadControl"
    assert client.call("browsed", lambda: client._ensure().evaluate("!!window.browsed")) is False
    assert client.press("Cancel")["scope"] == "form"


@needs_browser
def test_progress_dialog_counts_as_busy(client):
    client.open("PurchTableListPage")
    started = time.monotonic()
    state = client.press("buttonConfirm")
    assert time.monotonic() - started >= 1.9  # progress dialog, then aria-busy on the main area
    assert state["scope"] == "form" and state["new_messages"] == [{"severity": "info", "text": "Operation completed"}]
    assert state["messages"] == []  # not repeated
    with pytest.raises(D365WebError) as error:
        client.press("buttonNever")
    assert error.value.code == "conflict"


@needs_browser
def test_keys_screenshot_and_close(client):
    client.open("PurchTableListPage")
    client.lookup("OrderAccount")
    state = client.key("Escape")
    assert state["scope"] == "form"
    shot = client.screenshot()
    assert Path(shot["path"]).read_bytes()[:4] == b"\x89PNG"
    inline = client.screenshot(inline=True)
    data = base64.b64decode(inline["data"], validate=True)
    assert data.startswith(b"\x89PNG") and len(data) == inline["bytes"]
    assert hashlib.sha256(data).hexdigest() == inline["sha256"]
    assert client.close_browser() == {"closed": True}
    assert client.state()["form"] == ""  # a new browser on about:blank


@needs_browser
def test_radio_group_selects_one_exact_label_and_reads_checked_option(client):
    client.open("PurchTableListPage")
    client.call("fixture", lambda: client._ensure().evaluate("""(() => {
        const e = document.createElement('fieldset');
        e.id = 'testRadioGroup'; e.dataset.dynRole = 'RadioButton'; e.dataset.dynControlname = 'PostingType';
        e.style = 'position:fixed;top:10px;left:10px;background:white;z-index:10000';
        e.innerHTML = '<label><input type="radio" name="pt" checked>First</label>' +
          '<label><input type="radio" name="pt">Second</label>' +
          '<label><input type="radio" name="pt" disabled>Disabled</label>' +
          '<label><input type="radio" name="pt">Duplicate</label><label><input type="radio" name="pt">Duplicate</label>';
        document.querySelector('[data-dyn-form-name=PurchTable]').appendChild(e);
    })()"""))
    assert client.state()["fields"]["PostingType"] == "First"
    assert client.set({"PostingType": "Second"})["applied"][0]["now"] == "Second"
    for label, code in (("Duplicate", "ambiguous"), ("First half", "not_found"), ("Disabled", "disabled")):
        with pytest.raises(D365WebError) as error:
            client.set({"PostingType": label})
        assert error.value.code == code
        assert client.state()["fields"]["PostingType"] == "Second"


@needs_browser
def test_quick_filter(client):
    client.open("PurchTableListPage")
    state = client.filter("A0002", "Item")
    assert state["filter"] == {"column": "Item", "value": "A0002"}
    assert [r["values"][1] for r in state["grids"][0]["rows"]] == ["A0002"]
    state = client.filter("7", "PurchLine_Qty")  # a column name works too
    assert state["filter"]["column"] == "Quantity" and state["grids"][0]["rows"][0]["values"][1] == "A0002"
    with pytest.raises(D365WebError) as error:
        client.filter("x", "Colour")
    assert error.value.code == "not_found" and error.value.details["columns"] == ["Line", "Item", "Quantity"]
    state = client.filter("")
    assert len(state["grids"][0]["rows"]) == 2


@needs_browser
def test_quick_filter_uses_its_target_grid_and_refuses_duplicate_labels(client):
    client.open("PurchTableListPage")
    client.call("fixture", lambda: client._ensure().evaluate(r"""(() => {
      const target = document.getElementById('lines');
      const other = target.cloneNode(true);
      other.id = 'unrelated-grid';
      other.setAttribute('data-dyn-controlname', 'AnotherGrid');
      const header = other.querySelector('[role=columnheader] [data-dyn-controlname=PurchLine_ItemId]');
      header.textContent = 'Other item';
      target.before(other);
      const filter = {_typeName:'QuickFilter', TargetControlName:target.getAttribute('data-dyn-controlname'),
        FieldList:['PurchLine_LineNumber','PurchLine_ItemId_Related','PurchLine_Qty'],
        FieldLabels:['Line','Item','Quantity']};
      window.fixtureFilterModel = filter;
      const before = $dyn.context;
      $dyn.context = element => element.matches('[data-dyn-role=QuickFilter]') ? filter : before(element);
    })()"""))
    answer = client.filter("A0002", "PurchLine_ItemId")
    assert answer["filter"]["column"] == "Item"
    assert next(g for g in answer["grids"] if g["name"] != "AnotherGrid")["rows"][0]["values"][1] == "A0002"
    client.call("fixture", lambda: client._ensure().evaluate(
        "window.fixtureFilterModel.FieldLabels = ['Line','Item','Item']"))
    with pytest.raises(D365WebError) as caught:
        client.filter("A0001", "PurchLine_ItemId")
    assert caught.value.code == "ambiguous"
    assert "A0001" not in [r["values"][1] for r in next(
        g for g in client.state()["grids"] if g["name"] != "AnotherGrid")["rows"]]


@needs_browser
def test_message_box(client):
    client.open("PurchTableListPage")
    state = client.press("LineStripDelete")
    assert state["scope"] == "dialog" and state["buttons"] == ["Yes", "No"] and state["form"] == "SysBoxForm"
    assert state["caption"].endswith("Delete record?")
    state = client.press("No")
    assert state["scope"] == "form" and len(state["grids"][0]["rows"]) == 2
    client.press("LineStripDelete")
    state = client.press("Yes")
    assert [r["values"][1] for r in state["grids"][0]["rows"]] == ["A0001"]


@needs_browser
def test_combo_box_picks_from_its_list(client):
    client.open("PurchTableListPage")
    state = client.set([["Unitization", "None"]])
    assert state["applied"] == [{"field": "Unitization", "value": "None", "now": "None"}]
    with pytest.raises(D365WebError) as error:
        client.set({"Unitization": "Pallets"})
    assert error.value.code == "not_found" and error.value.details["options"] == ["None", "License plate grouping", "User defined"]
    assert client.state()["fields"]["Unitization"] == "None"


@needs_browser
@pytest.mark.parametrize("binding,expected", [("", True), ("data source", False), ("field", False)])
def test_save_view_requires_a_visible_unbound_combobox(client, binding, expected):
    client.open("PurchTableListPage")

    def check():
        client._ensure().evaluate("""(binding => {
            const control = document.querySelector('[data-dyn-controlname=Unitization]');
            const model = {_typeName: 'ComboBox'};
            if (binding === 'data source') model._DataSourceName = 'PurchTable';
            if (binding === 'field') model._FieldName = 'Unitization';
            window.$dyn.context = element => element === control ? model : null;
        })(""" + json.dumps(binding) + ")")
        return client._js("saveView", ["Unitization"])

    view = client.call("identify save view selector", check)
    if expected:
        assert view["form"] == "PurchTable" and view["values"] == {"Unitization": "License plate grouping"}
    else:
        assert view is None


@needs_browser
def test_state_lists_a_link_styled_action(client):
    client.open("PurchTableListPage")
    def add_action():
        client._ensure().evaluate("""(() => {
            const form = document.querySelector('[data-dyn-form-name=PurchTable]');
            const link = document.createElement('a');
            link.setAttribute('data-dyn-role', 'Hyperlink');
            link.setAttribute('data-dyn-controlname', 'LinkRecords');
            link.setAttribute('role', 'link');
            link.textContent = 'Link marked';
            link.style.cssText = 'display:block;width:130px;height:24px';
            form.appendChild(link);
        })()""")
    client.call("add named link action", add_action)
    assert "LinkRecords" in client.state()["buttons"]


@needs_browser
def test_action_center_messages_read_nested_leaves_without_opening_the_center(client):
    client.open("PurchTableListPage")
    def list_notices():
        client._ensure().evaluate("""(() => {
            const error = {messageId: 21, type: 3, text: 'An error', isMessage: true};
            const warning = {messageId: 22, type: 1, text: 'A warning', isMessage: true};
            $dyn.messaging = {MessageType: {information: 0, warning: 1, error: 3},
              MessageCenterManager: {messages: [
                {messageId: 21, type: 3, text: 'Group heading', isMessage: true,
                 prefixSection: {messages: [], sections: [{messages: [error, warning], sections: []}]}},
                {messageId: 23, type: 1, text: 'Notification', isMessage: false},
              ]}};
        })()""")
        return client._js("actionCenterMessages")
    assert client.call("read closed Action center messages", list_notices) == [
        {"id": "21", "severity": "error", "text": "An error"},
        {"id": "22", "severity": "warning", "text": "A warning"},
    ]


@needs_browser
def test_save_verification_closes_the_temporary_tab_and_keeps_the_working_tab(client):
    client.open("PurchTableListPage")

    def verify():
        original = client._ensure()
        browser = client.browser
        targets = lambda: {t["targetId"] for t in browser.conn.send("Target.getTargets")["targetInfos"]}
        before = targets()
        original.evaluate("window.verificationMarker = 'working'")
        state = {"scope": "form", "form": "PurchTable"}

        def read():
            fresh = client._ensure()
            assert fresh is not original and fresh.target_id in targets() - before
            fresh.evaluate("window.verificationMarker = 'verification'")
            return {"changed": ["filter"]}, None

        result = client._verify_save_in_new_tab(state, read)
        assert result == (state, None) and client._ensure() is original
        # Chromium acknowledges close before removing the target from the listing.
        deadline = time.monotonic() + 2
        while targets() - before and time.monotonic() < deadline:
            time.sleep(0.05)
        assert targets() == before and original.evaluate("window.verificationMarker") == "working"

    client.call("verify in temporary browser tab", verify)


@needs_browser
@pytest.mark.parametrize("layout", ["clickable", "keyboard", "no_highlight", "stalled", "changed_list"])
def test_a_grid_combobox_presented_as_an_input_uses_its_option_list(client, layout):
    client.open("PurchTableListPage")
    client.call("grid combobox fixture", lambda: client._ensure().evaluate("""((layout) => {
        const grid = document.getElementById('lines');
        const row = grid.querySelector('[aria-rowindex="2"]');
        const input = document.getElementById('unit');
        const control = input.parentElement;
        control.id = 'grid-policy';
        control.setAttribute('data-dyn-controlname', 'GridPolicy');
        control.removeAttribute('data-dyn-role');
        control.classList.add('dyn-combobox');
        input.setAttribute('role', 'combobox');
        window.committedGridChoices = [];
        input.addEventListener('keydown', ev => {
            const list = document.getElementById(input.getAttribute('aria-controls'));
            if (!list || layout === 'clickable') return;
            const options = [...list.children];
            const active = options.findIndex(e => e.id === input.getAttribute('aria-activedescendant'));
            if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
                ev.preventDefault();
                if (layout === 'stalled') return;
                if (layout === 'changed_list') options[2].textContent = 'Different';
                const next = active + (ev.key === 'ArrowDown' ? 1 : -1);
                if (options[next]) input.setAttribute('aria-activedescendant', options[next].id);
            } else if (ev.key === 'Enter') {
                ev.preventDefault();
                input.value = options[active].textContent;
                window.committedGridChoices.push(input.value);
                list.remove();
                input.removeAttribute('aria-activedescendant');
            }
        });
        const trigger = document.createElement('button');
        trigger.type = 'button';
        trigger.className = 'dyn-combobox-button';
        trigger.setAttribute('role', 'button');
        trigger.textContent = '∨';
        trigger.addEventListener('click', () => {
            input.focus();
            input.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowDown', altKey: true}));
            const list = document.querySelector('.comboBox-list');
            list.id = 'grid-policy-options';
            list.className += ' dyn-combobox-list';
            for (const [index, option] of [...list.children].entries()) {
                if (layout !== 'clickable') option.id = 'grid-option-' + index;
                option.classList.add('dyn-combobox-listitem');
            }
            if (layout !== 'clickable') {
                list.style.left = '-10000px';
                if (layout !== 'no_highlight') input.setAttribute('aria-activedescendant', list.children[1].id);
            }
            input.setAttribute('aria-controls', list.id);
            input.setAttribute('aria-expanded', 'true');
        });
        control.querySelector('label').remove();
        input.style.width = '120px';
        control.appendChild(trigger);
        row.firstElementChild.replaceChildren(control);
        const model = {
            ActiveRowTrackingId: '1',
            getActiveRowAriaNumber: () => 2,
            getRowIndexFromElement: e => Number(e.getAttribute('aria-rowindex')) - 2,
            getRowIndexFromTrackingId: id => Number(id) - 1,
            getTrackingIdFromRowIndex: index => String(index + 1),
            getRecIdFromTrackingId: () => '0',
        };
        window.$dyn.context = element => element === grid ? model : null;
    })(""" + json.dumps(layout) + ")"))
    with pytest.raises(D365WebError) as caught:
        client.set({"GridPolicy": "?"})
    assert caught.value.code == "not_found"
    assert caught.value.details["options"] == ["None", "License plate grouping", "User defined"]
    assert client.call("grid policy", lambda: client._ensure().evaluate("document.getElementById('unit').value")) == "License plate grouping"
    if layout in ("stalled", "changed_list"):
        with pytest.raises(D365WebError) as caught:
            client.set({"GridPolicy": "User defined"})
        assert caught.value.code == "combo_unverified"
        assert caught.value.details["reason"] == "highlight_unverified"
    else:
        result = client.set({"GridPolicy": "User defined"})
        assert result["applied"][0]["now"] == "User defined" and result.get("ok") is not False
    commits = client.call("grid choice commits", lambda: client._ensure().evaluate("window.committedGridChoices"))
    assert commits == (["User defined"] if layout in ("keyboard", "no_highlight") else [])


@needs_browser
@pytest.mark.parametrize("layout,error", [
    ("reveal", None),
    ("fully_covered", "covered"),
    ("untracked", "covered"),
    ("recycled", "conflict"),
])
def test_grid_field_repositions_beneath_a_sticky_peer_grid(client, layout, error):
    client.open("PurchTableListPage")
    assert client.call("sticky grid fixture", lambda: client._ensure().evaluate("""((layout) => {
        const form = document.querySelector('[data-dyn-form-name=PurchTable]');
        const pane = document.createElement('div');
        pane.style.cssText = 'position:absolute;top:240px;left:20px;width:400px;height:156px;overflow:auto;background:white';
        const blocked = layout === 'fully_covered';
        pane.innerHTML = '<div data-dyn-role="ReactList" data-dyn-controlname="GridHeader" ' +
            'style="position:sticky;top:0;z-index:50;height:' + (blocked ? 156 : 52) + 'px;background:#ccc">Header</div>' +
            '<div data-dyn-role="ReactList" data-dyn-controlname="GridDetails" style="height:330px;padding:14px">' +
            '<div role="row" aria-rowindex="2"><div data-dyn-role="Input" data-dyn-controlname="CoveredDetail">' +
            '<input id="covered-detail" value="old"></div></div></div>';
        form.appendChild(pane);
        const grid = pane.querySelector('[data-dyn-controlname=GridDetails]');
        const input = document.getElementById('covered-detail');
        let tracking = '1';
        if (layout !== 'untracked') {
            const originalContext = window.$dyn.context;
            const model = {
                get ActiveRowTrackingId() { return tracking; },
                getActiveRowAriaNumber: () => 2,
                getRowIndexFromElement: () => 0,
                getRowIndexFromTrackingId: id => id === tracking ? 0 : -1,
                getTrackingIdFromRowIndex: () => tracking,
                getRecIdFromTrackingId: id => Number(id),
            };
            window.$dyn.context = el => el === grid ? model : originalContext?.(el);
        }
        if (layout === 'recycled') {
            const scroll = input.scrollIntoView.bind(input);
            input.scrollIntoView = options => {
                scroll(options);
                if (options.block === 'center') tracking = '2';
            };
        }
        pane.scrollTop = blocked ? 120 : 45;
        const r = input.getBoundingClientRect();
        return document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)?.getAttribute('data-dyn-controlname');
    })(""" + json.dumps(layout) + ")")) == "GridHeader"
    if error:
        with pytest.raises(D365WebError) as caught:
            client.set({"CoveredDetail": "new"})
        assert caught.value.code == error
    else:
        assert client.set({"CoveredDetail": "new"}).get("ok") is not False
    assert client.call("read detail", lambda: client._ensure().evaluate(
        "document.getElementById('covered-detail').value")) == ("old" if error else "new")

@needs_browser
def test_combo_box_scrolls_to_an_option_below_the_fold(client):
    """A long enum list scrolls in its popup; an option outside the visible part was clicked at its
    clipped position, nothing was picked and the value stayed None (Activity code, test box, 2026-10-26)."""
    client.open("PurchTableListPage")
    state = client.set([["WorkActivity", "Demo receiving"]])
    assert state["applied"] == [{"field": "WorkActivity", "value": "Demo receiving", "now": "Demo receiving"}]


@needs_browser
def test_toggle(client):
    client.open("PurchTableListPage")
    state = client.set([["GenerateLP", "no"]])
    assert state["applied"] == [{"field": "GenerateLP", "value": "no", "now": "No"}]
    state = client.set([["GenerateLP", "no"]])  # already off: nothing clicked
    assert state["fields"]["GenerateLP"] == "No"


@needs_browser
def test_a_teaching_tip_over_a_control_is_acknowledged_other_covers_refuse(client):
    """A click must hit its control: D365's "What's new" tip over the Show resolved checkbox swallowed it
    (test box, 2026-10-26). The tip is acknowledged with its own button and reported; anything else
    lying over the control refuses, and nothing is clicked."""
    client.open("PurchTableListPage")
    client.press("TipButton")
    state = client.set([["GenerateLP", "no"]])
    assert state["applied"] == [{"field": "GenerateLP", "value": "no", "now": "No"}]
    assert state["dismissed"] == ["Save queries to these views (Got it!)"]
    assert client.call("help_clicked", lambda: client._ensure().evaluate("!!window.fixtureHelpClicked")) is False
    client.press("BlockButton")
    with pytest.raises(D365WebError) as error:
        client.set([["OneTime", "yes"]])
    assert error.value.code == "covered"
    assert client.state()["fields"]["OneTime"] == "No"


@needs_browser
def test_a_teaching_tip_without_an_acknowledgement_is_left_in_place(client):
    client.open("PurchTableListPage")
    client.press("TipButton")
    client.call("remove_acknowledgement", lambda: client._ensure().evaluate(
        "document.querySelector('#qtip-fake-whatsNewTip button').remove()"))
    with pytest.raises(D365WebError) as error:
        client.set([["GenerateLP", "no"]])
    assert error.value.code == "covered"
    assert client.state()["fields"]["GenerateLP"] == "Yes"
    assert client.call("tip_state", lambda: client._ensure().evaluate(
        "!!document.querySelector('#qtip-fake-whatsNewTip a') && !window.fixtureHelpClicked")) is True


@needs_browser
def test_a_scenario_reports_the_teaching_tip_it_acknowledged(client):
    result = client.run_scenario([
        {"op": "open", "menu_item": "PurchTableListPage"},
        {"op": "press", "name": "TipButton"},
        {"op": "set", "values": [["GenerateLP", "no"]], "expect": {"fields": {"GenerateLP": "No"}}},
    ])
    assert result["ok"], result
    assert "Save queries to these views" in result["steps"][2]["dismissed"][0]


@needs_browser
def test_required_fields_and_silently_dropped_values(client):
    state = client.open("PurchTableListPage")
    assert state["missing"] == ["AccountNum"] and "185" not in state["buttons"]
    state = client.set([["AccountNum", "BPT-001"]])
    assert state["applied"] == [{"field": "AccountNum", "value": "BPT-001", "now": "", "differs": True}]
    state = client.set([["AccountNum", "US-901"]])
    assert "differs" not in state["applied"][0] and "missing" not in state


@needs_browser
def test_menu_button_flyout_and_labels(client):
    state = client.open("PurchTableListPage")
    assert state["labels"]["LineStripDelete"] == "Remove" and state["labels"]["OneTime"] == "One-time supplier"
    assert "VendorName" not in state["labels"] and "SaveAndOpenButton" not in state["labels"]  # names say it
    state = client.press("SaveAndOpenButton")
    assert state["menu"] == ["saveAndOpenQuotation (Sales quotation)", "saveAndOpenSalesOrder (Sales order)"]
    state = client.press("Sales order")  # the open menu wins over the form's buttons
    assert state["pressed"] == "saveAndOpenSalesOrder" and "menu" not in state
    assert state["new_messages"] == [{"severity": "info", "text": "Opened Sales order"}]


@pytest.fixture
def pane_client(client):
    assert client.open("PaneFixture", "USMF")["form"] == "PaneForm"
    return client


@needs_browser
@pytest.mark.parametrize("name", ["ViewHistory", "Employment history"])
def test_pinned_and_detached_action_pane_share_discovery_and_targeting(pane_client, name):
    client = pane_client
    assert client.press(name)["readonly"]["Result"] == "history"  # pinned
    client.press("TogglePin")  # unpinned, collapsed
    client.call("fixture", lambda: client._ensure().evaluate("document.getElementById('result').value = ''"))
    assert "ViewHistory" not in client.state()["buttons"]
    with pytest.raises(D365WebError) as error:
        client.press(name)
    assert error.value.code == "not_found"  # no fallback into the other form's visible flyout
    client.press("WorkTab")  # temporary expansion
    full = client.state(full=True)
    assert [b["name"] for b in full["controls"]["buttons"]].count("ViewHistory") == 1
    assert "ForeignOnly" not in [b["name"] for b in full["controls"]["buttons"]]
    assert client.state()["labels"]["ViewHistory"] == "Employment history"
    assert client.press(name)["readonly"]["Result"] == "history"
    with pytest.raises(D365WebError) as error:
        client.press("ViewHistory", nth=1)
    assert error.value.code == "not_found"
    with pytest.raises(D365WebError) as error:
        client.press("DisabledAction")
    assert error.value.code == "conflict"
    client.press("TogglePin")
    client.call("fixture", lambda: client._ensure().evaluate("document.getElementById('result').value = ''"))
    assert client.state()["buttons"].count("ViewHistory") == 1  # moved back, no duplicate root
    assert client.press(name)["readonly"]["Result"] == "history"


@needs_browser
@pytest.mark.parametrize("kind", ["dialog", "lookup"])
def test_detached_action_pane_does_not_escape_modal_scope(pane_client, kind):
    client = pane_client
    client.press("TogglePin")
    client.press("WorkTab")
    assert client.press("Open" + kind.title())["scope"] == kind
    full = client.state(full=True)
    assert [b["name"] for b in full["controls"]["buttons"]] == ["ViewHistory"]
    state = client.press("Employment history")
    assert state["scope"] == "form" and state["readonly"]["Result"] == kind


@needs_browser
@pytest.mark.parametrize("change", [
    "document.getElementById('pane_WorkTab_flyout').style.display='none'",
    "document.getElementById('pane_WorkTab_flyout').setAttribute('aria-hidden','true')",
    "document.getElementById('work').setAttribute('aria-expanded','false')",
    "document.getElementById('pane_WorkTab_flyout').id='unassociated_flyout'",
])
def test_hidden_collapsed_or_unassociated_panes_are_not_candidates(pane_client, change):
    client = pane_client
    client.press("TogglePin")
    client.press("WorkTab")
    client.call("fixture", lambda: client._ensure().evaluate(change))
    assert "ViewHistory" not in client.state()["buttons"]
    with pytest.raises(D365WebError) as error:
        client.press("ViewHistory")
    assert error.value.code == "not_found"



@pytest.fixture
def tab_client(client):
    assert client.open("TabFixture", "USMF")["form"] == "TabFixture"
    return client


@needs_browser
@pytest.mark.parametrize("role", ["TabPage", "SectionPage", "AppBarTab", "Tab"])
@pytest.mark.parametrize("name", ["UsersTabPage", "User mappings"])
def test_named_tab_targets_its_header_instead_of_a_nested_link(tab_client, role, name):
    client = tab_client
    client.call("fixture", lambda: client._ensure().evaluate(
        "document.getElementById('tab').setAttribute('data-dyn-role'," + json.dumps(role) + ")"))
    state = client.press(name)
    assert state["form"] == "TabFixture"
    assert state["readonly"]["Result"] == "header"
    tabs = "tabs" if role != "AppBarTab" else "action_tabs"
    assert client.state(full=True)["controls"][tabs][0]["label"] == "User mappings"


@needs_browser
@pytest.mark.parametrize("change", [
    "document.getElementById('header').style.display='none'",
    "document.getElementById('header').remove()",
    "document.getElementById('tab').appendChild(document.getElementById('header').cloneNode(true))",
    "const h=document.getElementById('header'); const nested=document.createElement('div'); "
    "nested.setAttribute('data-dyn-role','SectionPage'); h.parentElement.appendChild(nested); nested.appendChild(h)",
])
def test_tab_with_no_unique_visible_own_header_refuses_without_clicking(tab_client, change):
    client = tab_client
    client.call("fixture", lambda: client._ensure().evaluate("(()=>{" + change + "})()"))
    with pytest.raises(D365WebError) as error:
        client.press("UsersTabPage")
    assert error.value.code == "ambiguous"
    assert error.value.details["reason"] == "tab_header_unavailable"
    assert client.state()["form"] == "TabFixture" and client.state()["readonly"]["Result"] == ""


@needs_browser
def test_disabled_tab_header_refuses_and_ordinary_nested_link_still_works(tab_client):
    client = tab_client
    client.call("fixture", lambda: client._ensure().evaluate("document.getElementById('header').disabled=true"))
    with pytest.raises(D365WebError) as error:
        client.press("UsersTabPage")
    assert error.value.code == "conflict" and client.state()["readonly"]["Result"] == ""
    state = client.press("LinkedUser")
    assert state["form"] == "LinkedUserForm" and state["readonly"]["Result"] == "linked-user"


@needs_browser
def test_a_tab_header_covered_by_its_own_content_is_not_a_valid_hit(tab_client):
    client = tab_client
    client.call("fixture", lambda: client._ensure().evaluate("""(()=>{
        const h=document.getElementById('header').getBoundingClientRect();
        const link=document.getElementById('linked');
        Object.assign(link.style,{position:'fixed',left:h.left+'px',top:h.top+'px',
            width:h.width+'px',height:h.height+'px',zIndex:9});
    })()"""))
    with pytest.raises(D365WebError) as error:
        client.press("UsersTabPage")
    assert error.value.code == "covered"
    assert client.state()["form"] == "TabFixture" and client.state()["readonly"]["Result"] == ""


@needs_browser
def test_a_named_tab_control_can_itself_be_the_header(tab_client):
    client = tab_client
    client.call("fixture", lambda: client._ensure().evaluate("""(()=>{
        const root=document.getElementById('tab'), h=document.getElementById('header');
        root.removeAttribute('data-dyn-role');root.removeAttribute('data-dyn-controlname');
        h.setAttribute('data-dyn-role','TabPage');h.setAttribute('data-dyn-controlname','UsersTabPage');
    })()"""))
    state = client.press("UsersTabPage")
    assert state["form"] == "TabFixture" and state["readonly"]["Result"] == "header"


@pytest.fixture
def pivot_client(tab_client):
    """D365 PivotItem: a possibly hidden panel and a sibling ARIA-associated header."""
    tab_client.call("fixture", lambda: tab_client._ensure().evaluate("""(()=>{
        const panel=document.getElementById('tab'), head=document.getElementById('header');
        panel.setAttribute('data-dyn-role','PivotItem');panel.setAttribute('role','tabpanel');
        panel.setAttribute('aria-labelledby','header');head.setAttribute('aria-controls','tab');
        head.setAttribute('data-dyn-controlname','UsersTabPage_header');
        head.removeAttribute('aria-expanded');head.setAttribute('aria-selected','true');
        panel.parentElement.insertBefore(head,panel);
        head.onclick=()=>{panel.style.display='block';head.setAttribute('aria-selected','true');
            document.getElementById('result').value='header';};
    })()"""))
    return tab_client


@needs_browser
@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("name", ["UsersTabPage", "User mappings"])
@pytest.mark.parametrize("reciprocal", [True, False])
def test_pivot_tab_targets_associated_header_even_when_panel_is_hidden(pivot_client, active, name, reciprocal):
    client = pivot_client
    if not reciprocal:
        client.call("fixture", lambda: client._ensure().evaluate(
            "document.getElementById('header').removeAttribute('aria-controls')"))
    if not active:
        client.call("fixture", lambda: client._ensure().evaluate(
            "document.getElementById('tab').style.display='none';"
            "document.getElementById('header').setAttribute('aria-selected','false')"))
    tabs = client.state(full=True)["controls"]["tabs"]
    assert len(tabs) == 1 and tabs[0]["name"] == "UsersTabPage"
    assert tabs[0]["label"] == "User mappings" and tabs[0]["selected"] is active
    state = client.press(name)
    assert state["form"] == "TabFixture" and state["readonly"]["Result"] == "header"
    assert client.state(full=True)["controls"]["tabs"][0]["selected"] is True


@needs_browser
@pytest.mark.parametrize("change", [
    "document.getElementById('tab').removeAttribute('aria-labelledby')",
    "document.getElementById('header').setAttribute('aria-controls','other')",
    "document.getElementById('header').removeAttribute('aria-controls');"
    "document.getElementById('header').setAttribute('data-dyn-controlname','OtherTab_header')",
    "document.getElementById('header').setAttribute('role','button')",
    "const second=document.getElementById('header').cloneNode(true);second.id='second-header';"
    "document.getElementById('header').after(second);"
    "document.getElementById('tab').setAttribute('aria-labelledby','header second-header')",
    "document.getElementById('header').style.display='none'",
    "const form=document.createElement('form');form.setAttribute('data-dyn-role','Form');"
    "document.body.appendChild(form);form.appendChild(document.getElementById('header'))",
])
def test_pivot_without_visible_same_scope_associated_header_refuses(pivot_client, change):
    client = pivot_client
    client.call("fixture", lambda: client._ensure().evaluate("(()=>{" + change + "})()"))
    with pytest.raises(D365WebError) as error:
        client.press("UsersTabPage")
    assert error.value.code == "ambiguous"
    assert error.value.details["reason"] == "tab_header_unavailable"
    assert client.state()["form"] == "TabFixture" and client.state()["readonly"]["Result"] == ""


@needs_browser
def test_disabled_pivot_header_refuses_and_explicit_record_link_still_works(pivot_client):
    client = pivot_client
    client.call("fixture", lambda: client._ensure().evaluate("document.getElementById('header').disabled=true"))
    with pytest.raises(D365WebError) as error:
        client.press("UsersTabPage")
    assert error.value.code == "conflict" and client.state()["readonly"]["Result"] == ""
    assert client.press("LinkedUser")["form"] == "LinkedUserForm"


# --- scenarios -------------------------------------------------------------------------------------

def test_substitute_check_steps_and_variables():
    from boring_pondnt.d365web_client import check_expectation, check_steps, extract_variable, substitute
    assert substitute({"values": [["PO", "${po}"]], "n": 1}, {"po": "DOC-1"}) == {"values": [["PO", "DOC-1"]], "n": 1}
    with pytest.raises(D365WebError):
        substitute("${nope}", {})
    for bad in ([], [{"op": "jump"}], [{"op": "press", "name": "OK", "value": 1}],
                [{"op": "press", "name": "OK", "expect": {"colour": "red"}}]):
        with pytest.raises(D365WebError):
            check_steps(bad)
    check_steps([{"op": "open", "menu_item": "X", "expect": {"form": "Y"}, "save": {"a": "caption"}, "note": "n"}])
    state = {"scope": "form", "form": "PurchTable", "caption": "00000273 : 1001 - Acme",
             "fields": {"Qty": "10.00"}, "readonly": {"PurchStatus": "Open order", "Proforma": "Yes"},
             "labels": {"Proforma": "Posting", "buttonUpdateConfirm": "Confirm now"},
             "buttons": ["buttonUpdateConfirm"], "disabled": ["buttonConfirm"],
             "new_messages": [{"severity": "info", "text": "Created PO DOC-00000287 for M1"}],
             "grids": [{"name": "Lines", "columns": [{"name": "ItemId", "label": "Item"}, {"name": "Qty", "label": "Quantity"}],
                        "rows": [{"row": 0, "values": ["A0001", "5.00"]}]}]}
    good = {"scope": "form", "caption": "00000273", "fields": {"Qty": 10, "Posting": "yes", "PurchStatus": "Open order"},
            "message": "doc-00000287", "no_errors": True, "enabled": ["Confirm now"], "disabled": ["buttonConfirm"],
            "grid": {"name": "Lines", "rows": 1, "contains": {"Item": "A0001", "Quantity": 5}}}
    assert check_expectation(state, good) == []
    bad = check_expectation(state, {"form": "SalesTable", "fields": {"Qty": "11", "Nope": "x"}, "message": "error",
                                    "enabled": ["buttonConfirm"], "grid": {"contains": {"Item": "B"}},
                                    "editable": ["PurchStatus"]})
    assert len(bad) == 7 and "editable: PurchStatus is read-only" in bad
    assert check_expectation(state, {"editable": ["Qty"]}) == []
    assert extract_variable(state, {"from": "message", "regex": r"PO (\S+)"}) == "DOC-00000287"
    assert extract_variable(state, {"from": "caption", "regex": r"^\S+"}) == "00000273"
    assert extract_variable(state, "field:Posting") == "Yes"
    assert extract_variable(state, {"from": "grid:Quantity", "grid": "Lines"}) == "5.00"
    assert extract_variable(state, "field:Missing") is None


def test_scenario_save_searches_second_grid_and_honours_explicit_grid():
    from boring_pondnt.d365web_client import extract_variable, _check_web_save
    state = {"grids": [
        {"name": "Workers", "columns": [{"name": "PersonnelNumber", "label": "Personnel number"}],
         "rows": [{"values": ["000123"]}]},
        {"name": "WorkUsers", "columns": [{"name": "WorkUser", "label": "Work user"}],
         "rows": [{"values": ["ZZS03A"]}, {"values": ["ZZS03B"]}]},
    ]}
    for column in ("WorkUser", "work user"):
        assert extract_variable(state, "grid:" + column) == "ZZS03A"
        assert extract_variable(state, {"from": "grid:" + column, "row": 1}) == "ZZS03B"
    assert extract_variable(state, {"from": "grid:WorkUser", "grid": "Workers"}) is None
    assert extract_variable(state, {"from": "grid:WorkUser", "grid": "WorkUsers",
                                    "regex": r"ZZS(.*)", "row": 1}) == "03B"
    assert extract_variable(state, {"from": "grid:WorkUser", "row": 10}) is None
    _check_web_save({"worker": {"from": "grid:WorkUser", "grid": "WorkUsers", "row": 1}})
    state["grids"].insert(0, {"name": "First", "columns": [{"name": "WorkUser"}],
                             "rows": [{"values": ["FIRST"]}]})
    assert extract_variable(state, "grid:WorkUser") == "FIRST"


def _scenario_result(client, steps, variables=None):
    """Both phases of a scenario can be observed through the normal direct tool interface."""
    try:
        return client.run_scenario(steps, variables)
    except StillRunning:
        return client.wait(90)


@needs_browser
def test_scenario_runs_expects_and_saves(client):
    steps = [
        {"op": "open", "menu_item": "PurchTableListPage", "expect": {"form": "PurchTable", "caption": "00000001"},
         "save": {"order": {"from": "caption", "regex": r"^\S+"}}},
        {"op": "lookup", "field": "OrderAccount", "pick": "${vendor}",
         "expect": {"fields": {"Name": "Lande Packaging Supplies"}, "no_errors": True}},
        {"op": "press", "name": "buttonConfirm", "expect": {"message": "operation completed"}},
        {"op": "select_row", "grid": "LineSpec", "match": {"Item": "A0002"},
         "expect": {"grid": {"name": "LineSpec", "rows": 2, "contains": {"Item": "A0002", "Quantity": "7"}}},
         "save": {"qty": {"from": "grid:Quantity", "grid": "LineSpec", "row": 1}}},
        {"op": "set", "values": [["Vendor account", "ZZZZ"]], "expect": {"no_errors": True}},
        {"op": "state"},
    ]
    result = _scenario_result(client, steps, {"vendor": "1002"})
    assert not result["ok"]
    assert [line["step"] for line in result["steps"]] == [1, 2, 3, 4, 5]
    assert result["variables"] == {"vendor": "1002", "order": "00000001", "qty": "7"}
    assert result["steps"][3]["selection_verified"] is True
    assert "mismatch" not in result["steps"][3] and result["steps"][2]["messages"] == ["info: Operation completed"]
    assert result["steps"][4]["error"] == "set_incomplete" and result["steps"][4]["stop_reason"] == "validation"
    assert result["final"]["form"] == "PurchTable"
    assert "fields" not in result["final"]  # a summary unless full_final
    result = client.run_scenario(steps[:1] + [{"op": "press", "name": "Nope"}])
    assert not result["ok"] and result["steps"][1]["error"] == "not_found"


@needs_browser
def test_hyperlink_cells_are_clicked_on_their_text(client):
    client.open("PurchTableListPage")
    state = client.press("PurchLine_LineNumber", 1)  # the second row's link: "2", a short text in a wide cell
    assert state["new_messages"] == [{"severity": "info", "text": "Opened 2"}]
    state = client.select_row("LineSpec", match={"Item": "A0001"})  # selecting a row avoids the link cell
    assert state["selected"]["row"] == 0 and "new_messages" not in state


@needs_browser
def test_a_row_of_only_hyperlinks_is_selected_beside_the_link_or_refused(client):
    """select_row on a list whose only column is a link clicked the link text and opened the record;
    the next Delete then hit that record (test box setup form, 2026-10-26). A free point of the row is
    clicked instead; a row the link covers completely refuses and clicks nothing."""
    client.open("DemoMenuLists")
    state = client.select_row("MenuList", match={"Menu item": "Demo receiving"})
    assert state["selected"] == {"grid": "MenuList", "row": 1}
    time.sleep(0.4)  # the fake opens a record 150 ms after the click
    assert not [m for m in client.state()["messages"] if m["text"].startswith("Opened")]
    assert client.state()["scope"] == "form"  # the pointer left the row: no hover preview in the way
    with pytest.raises(D365WebError) as error:
        client.select_row("WideLinkList", 0)
    assert error.value.code == "unsupported" and "only hyperlink cells" in error.value.message
    assert "new_messages" not in client.state()


@needs_browser
def test_a_grid_whose_next_block_comes_only_with_the_keyboard(client):
    """A custom receiving log on the test box (2026-10-26) keeps 30 rows in the DOM and fetches the next block
    only when the selection moves past the last one: the scroll scan stopped at 30 of 43 rows and three
    regression checks missed rows that were there. The scan pages on with the keyboard while the grid
    says it has more rows than were seen."""
    client.open("DemoKeyLog")
    grid = client.grid("KeyGrid", max_rows=50, all_rows=True)
    assert len(grid["rows"]) == 45 and grid["rows"][-1]["values"][0] == "ISO-000045"
    client.open("DemoKeyLog")
    state = client.select_row("KeyGrid", match={"Document": "ISO-000041"})
    assert state["selected"]["grid"] == "KeyGrid"
    result = client.run_scenario([{"op": "open", "menu_item": "DemoKeyLog"},
                                  {"op": "state", "expect": {"grid": {"name": "KeyGrid",
                                                                      "contains": {"Document": "ISO-000044"}}}}])
    assert result["ok"], result


@needs_browser
def test_launch_on_a_fixed_port(tmp_path):
    """Edge 155 writes no DevToolsActivePort for a fixed port; launch must find the port itself."""
    import socket
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    args = ("--no-sandbox",) if hasattr(os, "geteuid") and os.geteuid() == 0 else ()
    browser = Browser.launch(tmp_path / "fixed", headless=True, edge=BROWSER, extra_args=args, port=port)
    try:
        assert browser.version()["product"]
        again = Browser.attach(port, tmp_path / "fixed")  # what a restarted server does
        assert again.version()["product"]
        again.conn.close()
    finally:
        browser.close()


@needs_browser
def test_whs_form_mode_through_d365whsapp(client, tmp_path):
    """d365whsapp in form mode on this WebClient (D38): the worker's own tab, the same tools and steps,
    `mode` in every result, what the form cannot see in not_checked; the main tab stays untouched."""
    from boring_pondnt.d365whsapp_backends import FormBackend
    from boring_pondnt.d365whsapp_server import create_server
    from test_d365whsapp_server import call

    server = create_server(FormBackend(client), tmp_path / "state", log_calls=True, call_budget=30)
    client.open("PurchTableListPage")
    error, page = call(server, "whs_login", {"worker": "whsapp05", "password": "1", "company": "usmf"})
    assert not error and page["mode"] == "form" and page["worker"] == "WHSAPP05" and page["resumed"] is False
    assert page["page"] == "Menu" and page["title"] == "Main Menu" and "Log off" in page["buttons"]
    assert client.state()["form"] == "PurchTable"  # the main tab is untouched
    error, page = call(server, "whs_submit", {"worker": "WHSAPP05", "press": "Inbound"})
    assert not error and page["title"] == "Inbound" and "DemoReceiving" in page["buttons"]
    error, run = call(server, "whs_run_scenario", {"worker": "WHSAPP05", "variables": {"doc": "doc-00000001"}, "steps": [
        {"press": "DemoReceiving", "expect": {"step": "DemoPageS1", "title": "Demo receiving"}},
        {"values": {"DemoScanId": "NOPE"}, "press": "OK",
         "expect": {"step": "DemoPageS1", "message": "No inbound document", "message_kind": "error"}},
        {"values": {"DemoScanId": "${doc}"}, "press": "OK", "expect": {"step": "DemoPageS5"}},
    ]})
    assert not error and run["mode"] == "form" and run["ok"] is True, run
    assert run["not_checked"] == ["message_kind (the form shows info and error messages alike)"]
    assert run["steps"][1]["message"] == {"text": "No inbound document found"}
    error, screen = call(server, "whs_screen", {"worker": "WHSAPP05"})
    assert screen["fields"] == {"DemoItemScan": ""} and screen["labels"]["DemoPageS5"] == "Scan item or barcode"
    error, out = call(server, "whs_logoff", {"worker": "WHSAPP05"})  # S5 → Leave → confirm (not Back) → S1 → ... → Log off
    assert not error and out == {"mode": "form", "worker": "WHSAPP05", "logged_off": True}
    error, outcome = call(server, "whs_screen", {"worker": "WHSAPP05"})
    assert error and outcome["code"] == "no_session"
    error, outcome = call(server, "whs_run_scenario", {"worker": "WHSAPP05", "steps": [{"press": "OK"}]})
    assert error and outcome["code"] == "no_session"
    error, outcome = call(server, "whs_login", {"worker": "WHSAPP05", "password": "wrong", "company": "usmf"})
    assert error and outcome["code"] == "login_failed"
    error, log = call(server, "whs_log", {"worker": "WHSAPP05", "lines": 500})
    assert "(form)" in log["log"] and "press DemoReceiving" in log["log"] and "wrong" not in log["log"]


@needs_browser
def test_whs_form_mode_uses_the_start_tab(client, tmp_path):
    """Wald, watching: Edge's empty start tab sat next to the worker's tab and came back to the front after
    every step. The first worker now takes the start tab; logoff empties it rather than closing Edge's
    last tab."""
    from boring_pondnt.d365whsapp_backends import FormBackend
    from boring_pondnt.d365whsapp_server import create_server
    from test_d365whsapp_server import call

    def tabs():
        targets = client.executor.submit(lambda: client.browser.conn.send("Target.getTargets")).result(10)
        return [t["url"] for t in targets["targetInfos"] if t["type"] == "page"]

    server = create_server(FormBackend(client), tmp_path / "state", log_calls=False, call_budget=30)
    error, page = call(server, "whs_login", {"worker": "whsapp05", "password": "1", "company": "usmf"})
    assert not error and page["page"] == "Menu"
    assert len(tabs()) == 1 and "WHSWorkExecute" in tabs()[0]  # one tab: the worker's
    error, page = call(server, "whs_login", {"worker": "whsapp06", "password": "1", "company": "usmf"})
    assert not error and len(tabs()) == 2  # a second worker gets a tab of its own
    for worker in ("WHSAPP06", "WHSAPP05"):
        error, out = call(server, "whs_logoff", {"worker": worker})
        assert not error and out["logged_off"] is True
    for _ in range(50):  # the navigation to about:blank lands asynchronously
        if tabs() == ["about:blank"]:
            break
        time.sleep(0.1)
    assert tabs() == ["about:blank"]  # the start tab stays, emptied
    error, page = call(server, "whs_login", {"worker": "whsapp05", "password": "1", "company": "usmf"})
    assert not error and len(tabs()) == 1  # and is taken again


# --- a long, virtualized list: rows beyond the rendered ones are reached by scrolling --------------------

@needs_browser
def test_grid_pages_and_all_rows_by_scrolling(client):
    client.open("DemoLongLog")
    shown = client.grid("LogGrid")
    assert 0 < len(shown["rows"]) < 10 and all("key" in r for r in shown["rows"])  # only the rendered rows
    page = client.grid("LogGrid", max_rows=5, start_row=20)
    assert [r["values"][0] for r in page["rows"]] == [f"DOC-{n:08d}" for n in range(21, 26)] and page["more"]
    every = client.grid("LogGrid", all_rows=True)
    assert len(every["rows"]) == 40 and every["more"] is False and "truncated" not in every  # the next block loaded
    assert every["rows"][20]["values"] == ["DOC-00000021", "Batch mismatch", "Open"]


@needs_browser
def test_select_row_and_expect_search_beyond_the_rendered_rows(client):
    client.open("DemoLongLog")
    state = client.select_row("LogGrid", match={"Document": "DOC-00000021"})
    assert "selected" in state
    steps = [
        {"op": "open", "menu_item": "DemoLongLog",
         "expect": {"grid": {"name": "LogGrid", "contains": {"Document": "DOC-00000033", "Status": "Open"}}}},
        {"op": "open", "menu_item": "DemoLongLog",
         "expect": {"grid": {"name": "LogGrid", "contains": {"Document": "DOC-00000099"}}}}]
    result = _scenario_result(client, steps)
    lines = result["steps"]
    assert "mismatch" not in lines[0]
    assert any("searched 40 rows" in m for m in lines[1]["mismatch"])


@needs_browser
def test_model_backend_without_viewmodels_falls_back_per_step(model_client):
    """A page without D365 viewmodels (this fake): every set and press runs the input path and says so;
    a grid read never pages with the keyboard and reports the rows it could not load instead."""
    model_client.open("PurchTableListPage")
    state = model_client.set([["Unitization", "None"]])
    assert state["applied"] == [{"field": "Unitization", "value": "None", "via": "input", "now": "None"}]
    with pytest.raises(D365WebError) as error:
        model_client.set({"Unitization": "Pallets"})
    assert error.value.code == "not_found"
    model_client.open("DemoKeyLog")
    grid = model_client.grid("KeyGrid", max_rows=50, all_rows=True)
    assert len(grid["rows"]) == 30 and grid["more"] is True  # 45 exist: say so, never press PageDown


@pytest.mark.parametrize("form", ['--user-data-dir="{p}"', '"--user-data-dir={p}"', "--user-data-dir={p}/",
                                  "--user-data-dir={P}"])
def test_attach_accepts_our_own_edge_however_its_profile_is_written(tmp_path, monkeypatch, form):
    from boring_pondnt import d365web_browser
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    response = MagicMock()
    response.__enter__.return_value.read.return_value = b'{"webSocketDebuggerUrl":"ws://127.0.0.1:9333/devtools/browser/test"}'
    monkeypatch.setattr(d365web_browser.urllib.request, "urlopen", lambda *a, **kw: response)
    profile = tmp_path / "prof ile"
    profile.mkdir()
    text = form.format(p=profile, P=str(profile) if os.name != "nt" else str(profile).upper())
    conn = SimpleNamespace(send=lambda method: {"commandLine": "msedge " + text}, close=lambda: None)
    monkeypatch.setattr(d365web_browser, "Connection", lambda *a: conn)
    Browser.attach(9333, profile)  # no foreign refusal


def test_an_apostrophe_in_the_command_line_does_not_skip_the_profile_check(tmp_path, monkeypatch):
    from boring_pondnt import d365web_browser
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    response = MagicMock()
    response.__enter__.return_value.read.return_value = b'{"webSocketDebuggerUrl":"ws://127.0.0.1:9333/devtools/browser/test"}'
    monkeypatch.setattr(d365web_browser.urllib.request, "urlopen", lambda *a, **kw: response)
    conn = SimpleNamespace(send=lambda method: {"commandLine": "msedge --user-data-dir=C:/Users/O'Brien/Edge"},
                           close=lambda: None)
    monkeypatch.setattr(d365web_browser, "Connection", lambda *a: conn)
    with pytest.raises(d365web_browser.BrowserError):
        Browser.attach(9333, tmp_path)


def test_a_foreign_edge_on_the_configured_port_is_never_replaced_by_a_launch(tmp_path, monkeypatch):
    from boring_pondnt import d365web_browser
    web = WebClient(Config(url="https://example.test", debug_port=9333, profiles_dir=str(tmp_path)))
    def foreign(port, profile):
        raise d365web_browser.BrowserError("foreign", "another profile")
    monkeypatch.setattr(Browser, "attach", staticmethod(foreign))
    monkeypatch.setattr(Browser, "launch", staticmethod(lambda *a, **k: pytest.fail("launched")))
    with pytest.raises(D365WebError) as caught:
        web._connect()
    assert "debugging port 9333" in caught.value.message
    web.shutdown()


@needs_browser
def test_directive_new_observes_only_clean_cache_defaults_on_the_same_draft(client):
    client.open("PurchTableListPage")
    def evaluate(expr):
        return client.call("fixture", lambda: client._ensure().evaluate(expr))
    def probe(op, *args):
        return client.call("probe", lambda: client._js(op, *args))
    evaluate("""(() => {
        const el = document.querySelector('[data-dyn-form-name=PurchTable]');
        el.setAttribute('data-dyn-form-name','WHSLocDirTable');
        const row = (id, tracking) => ({_properties: {MasterTrackingId: tracking, RecId:id,
            WorkType:'1', LocDirName:'Example', InventLocationId:undefined}});
        window.oldHeader = row('31','a');
        window.draftHeader = row('0','b');
        window.directives = {items:[oldHeader], activeRecord_mastertrackingid:'a', IsDirty:false};
        const form = {AreDataSourcesDirty:()=>directives.IsDirty,
                      DataSource:{_relatedCollections:{WHSLocDirTable:directives}}};
        window.$dyn.context = element => element === el ? form : null;
    })()""")
    evaluate("directives.IsDirty=true")
    assert probe("directiveNew", "before") is False
    evaluate("directives.IsDirty=false")
    assert probe("directiveNew", "before") is True
    evaluate("""(() => {directives.items.unshift(draftHeader); directives.activeRecord_mastertrackingid='b';
        oldHeader._properties.WorkType='';})()""")
    assert probe("directiveNew", "after") is True
    evaluate("draftHeader._properties.RecId='32'")
    original = probe("directiveRecords", True)
    assert original["records"]["31"]["WorkType"] == "1"
    assert original["records"]["32"]["InventLocationId"] == ""
    assert probe("directiveRecords")["records"]["31"]["WorkType"] == ""
    evaluate("oldHeader._properties.WorkType='1'")
    restored = probe("directiveRecords", True)
    assert restored["records"] == original["records"] and restored != original
    evaluate("directives.items[0] = {_properties:{...draftHeader._properties}}")
    assert "newCacheDefaults" not in probe("directiveRecords", True)

@needs_browser
def test_grid_edit_does_not_verify_a_neighbour_after_redraw(client):
    client.open("PurchTableListPage")
    client.call("fixture", lambda: client.page.evaluate("""(() => {
        const input = document.querySelector('#lines [aria-rowindex="2"] [data-dyn-controlname=PurchLine_Qty] input');
        input.addEventListener('change', () => { LINES.reverse(); renderLines(null); });
    })()"""))
    result = client.run_scenario([{"op": "set", "values": {"PurchLine_Qty[0]": "7"}}, {"op": "state"}],
                                 stop_on_mismatch=False)
    assert not result["ok"] and len(result["steps"]) == 1
    assert result["steps"][0]["error"] == "set_incomplete"
    assert [r["values"] for r in client.grid("LineSpec")["rows"]] == [["2", "A0002", "7"], ["1", "A0001", "5"]]


@needs_browser
def test_lookup_rejects_another_opener_and_preserves_the_popup(client):
    client.open("PurchTableListPage")
    assert client.lookup("OrderAccount")["scope"] == "lookup"
    result = client.run_scenario([{"op": "lookup", "field": "AccountNum", "pick": "1002"}, {"op": "state"}])
    assert not result["ok"] and len(result["steps"]) == 1
    assert result["steps"][0]["error"] == "lookup_owner_unverified"
    assert client.state()["scope"] == "lookup"
    fields = client.key("Escape")["fields"]
    assert fields["AccountNum"] == fields["OrderAccount"] == ""


@needs_browser
def test_lookup_pick_requires_the_transferred_value(client):
    client.open("PurchTableListPage")
    client.call("fixture", lambda: client.page.evaluate(
        "vend.addEventListener('change', () => {if (vend.value === '1001') vend.value = '1002';})"))
    result = client.run_scenario([{"op": "lookup", "field": "OrderAccount", "pick": "1001"}, {"op": "state"}],
                                 stop_on_mismatch=False)
    assert not result["ok"] and len(result["steps"]) == 1
    assert result["steps"][0]["error"] == "lookup_unverified"
    assert client.state()["fields"]["OrderAccount"] == "1002"


@needs_browser
def test_filter_focus_transfer_preserves_neighbouring_text(client):
    client.open("PurchTableListPage")
    client.call("fixture", lambda: client.page.evaluate("""(() => {
        const filter = document.querySelector('#qf'), account = document.querySelector('#acct');
        account.value = 'US-123';
        filter.value = 'old filter';
        filter.addEventListener('focus', () => account.focus(), {once: true});
    })()"""))
    with pytest.raises(D365WebError) as error:
        client.filter("")
    assert error.value.code == "focus_unverified"
    assert client.call("fixture", lambda: client.page.evaluate("[qf.value, document.querySelector('#acct').value]")) == [
        "old filter", "US-123"]


@needs_browser
def test_busy_step_preserves_timeout_in_receipt_and_sends_no_next_key(client):
    client.open("PurchTableListPage")
    client.config.step_timeout = 0.4
    client.call("fixture", lambda: client.page.evaluate("""(() => {
        window.reviewKeys = [];
        document.addEventListener('keydown', e => reviewKeys.push(e.key));
        $dyn.clientBusy = () => true;
    })()"""))
    result = client.run_scenario([{"op": "key", "keys": "Tab"}, {"op": "key", "keys": "Tab"}], stop_on_mismatch=False)
    assert not result["ok"] and len(result["steps"]) == 1 and result["final"]["idle"] is False
    assert client.scenario_receipt(result["run_id"])["steps"][0]["error"] == "settle_timeout"
    assert client.call("fixture", lambda: client.page.evaluate("reviewKeys")) == ["Tab"]


def test_business_identifiers_survive_expectation_comparison():
    from boring_pondnt.d365web_client import same_value
    assert not same_value("000123", "123")
    assert not same_value("9007199254740992", "9007199254740993")
    assert not same_value(9007199254740992, "9007199254740993")
    assert same_value(125, "125.00")


def test_unreadable_last_row_reports_incomplete_grid(monkeypatch):
    web = WebClient(Config(url="https://example.test", backend="input"))
    page = {"name": "Lines", "columns": [{"name": "Code"}], "rows": [{"key": "1", "values": ["A"]}],
            "rowcount_hint": 11}
    monkeypatch.setattr(web, "_ensure", lambda: None)
    monkeypatch.setattr(web, "_js", lambda op, *a: {"grid": page, "row": {"error": "covered"},
                                                   "gridScroll": {"scrollable": False}}[op])
    try:
        result = web.grid("Lines", all_rows=True)
        assert result["rows"][0]["values"] == ["A"] and result["more"]
    finally:
        web.shutdown()


def test_inline_screenshot_has_no_local_copy_on_success_or_failure(tmp_path):
    from types import SimpleNamespace
    web = WebClient(Config(url="https://example.test"), state_dir=tmp_path)
    try:
        for size in (1, 640 * 1024 + 1):
            web._ensure = lambda: SimpleNamespace(screenshot_bytes=lambda: bytes(size))
            if size == 1:
                assert web.screenshot(inline=True)["bytes"] == size
            else:
                with pytest.raises(D365WebError, match="limit"):
                    web.screenshot(inline=True)
            assert not (tmp_path / "d365web-screens").exists()
    finally:
        web.shutdown()


@pytest.mark.parametrize("gesture,args", [("key", ("Tab",)), ("click", (10, 10)), ("type_text", ("abc",))])
def test_page_checks_origin_before_input(gesture, args):
    from boring_pondnt.d365web_browser import Page
    page = object.__new__(Page)
    page.input_site = "https://example.test"
    page.url = lambda: "https://other.example.test/"
    sent = []
    page.send = lambda *a: sent.append(a)
    with pytest.raises(BrowserError) as error:
        getattr(page, gesture)(*args)
    assert error.value.code == "unexpected_page" and error.value.before_action and not sent
