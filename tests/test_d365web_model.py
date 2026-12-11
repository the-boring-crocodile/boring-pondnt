"""The model backend: one viewmodel action per located control; the input path only when it did not act.

These tests drive WebClient._op_set/_op_press with a fake page route (_js) and a page that records
input events, so they show which backend acted and that no input event follows a model action.
Live behaviour against D365 is checked on a dev box."""
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from boring_pondnt import d365web_model
from boring_pondnt.d365web_client import Config, D365WebError, WebClient


class Page:
    def __init__(self):
        self.events = []

    def click(self, x, y):
        self.events.append(("click", x, y))

    def key(self, combo):
        self.events.append(("key", combo))

    def type_text(self, text):
        self.events.append(("type", text))


def client(monkeypatch, model_answer, role="Input", value="", check=False, backend="model"):
    web = WebClient(Config(url="https://example.test", backend=backend))
    page = Page()
    calls = []
    found = {"control": "Field1", "x": 10, "y": 20, "role": role, "value": value, "check": check}

    def js(op, *args):
        calls.append((op, args))
        if op.startswith("model:"):
            return model_answer
        if op == "locate":
            return {"value": "after"}
        return []

    monkeypatch.setattr(web, "_ensure", lambda: page)
    monkeypatch.setattr(web, "_locate", lambda *a: dict(found))
    monkeypatch.setattr(web, "_wait_idle", lambda timeout=None: True)
    monkeypatch.setattr(web, "_js", js)
    monkeypatch.setattr(web, "_after_step", lambda before, **kw: kw)
    monkeypatch.setattr(time, "sleep", lambda *a: None)
    return web, page, calls


def test_a_model_action_sends_no_input_events(monkeypatch):
    web, page, calls = client(monkeypatch, {"acted": "SetValue", "type": "Input"})
    result = web._op_set([("Field1", "after")])
    assert page.events == []
    assert result["applied"] == [{"field": "Field1", "value": "after", "via": "model", "now": "after"}]
    assert ("model:set", (10, 20, "Field1", "after", None, False)) in calls


@pytest.mark.parametrize("answer", [{"fallback": "no viewmodel at the control"}, None, {}, []])
def test_no_model_action_uses_the_input_path_and_says_so(monkeypatch, answer):
    web, page, _ = client(monkeypatch, answer)
    result = web._op_set([("Field1", "after")])
    assert ("type", "after") in page.events
    assert result["applied"][0]["via"] == "input"


def test_a_missing_combo_option_is_refused_with_the_options_and_no_input(monkeypatch):
    web, page, _ = client(monkeypatch, {"error": "no_option", "type": "ComboBox", "options": ["Pick", "Put"]},
                          role="ComboBox")
    with pytest.raises(D365WebError) as caught:
        web._op_set([("Field1", "Nothing")])
    assert caught.value.details["options"] == ["Pick", "Put"]
    assert page.events == []


def test_a_checkbox_passes_the_wanted_state(monkeypatch):
    web, page, calls = client(monkeypatch, {"acted": "toggleValue", "type": "CheckBox"}, check=True, value="No")
    web._op_set([("Field1", "yes")])
    assert ("model:set", (10, 20, "Field1", "yes", True, False)) in calls
    assert page.events == []


def test_press_through_the_model_does_not_click(monkeypatch):
    web, page, calls = client(monkeypatch, {"acted": "Clicked", "type": "CommandButton"})
    monkeypatch.setattr(web, "_locate", lambda *a: {"control": "Btn", "x": 1, "y": 2})
    result = web._op_press("Btn", 0)
    assert page.events == [] and result["via"] == "model"


def test_press_falls_back_to_a_click(monkeypatch):
    web, page, _ = client(monkeypatch, {"fallback": "no model command for X"})
    monkeypatch.setattr(web, "_locate", lambda *a: {"control": "Btn", "x": 1, "y": 2})
    result = web._op_press("Btn", 0)
    assert page.events == [("click", 1, 2)] and result["via"] == "input"


def test_the_input_backend_never_asks_the_model(monkeypatch):
    web, page, calls = client(monkeypatch, {"acted": "SetValue"}, backend="input")
    result = web._op_set([("Field1", "after")])
    assert not any(op.startswith("model:") for op, _ in calls)
    assert "via" not in result["applied"][0] and ("type", "after") in page.events


def test_config_rejects_an_unknown_backend():
    with pytest.raises(ValueError):
        Config(url="https://example.test", backend="magic").validate()
    assert d365web_model.BACKENDS == ("model", "input")


class FakeGrid:
    """A grid of `total` rows whose server sends blocks of `block`; the DOM shows `view` rows at the scroll offset."""

    def __init__(self, total=12, block=5, view=3, model=True):
        self.total, self.block, self.view, self.model = total, block, view, model
        self.cached, self.top = block, 0

    def js(self, op, *args):
        if op == "grid":
            rows = [{"key": str(i + 2), "values": [f"L{i}"]} for i in range(self.top, min(self.top + self.view, self.cached))]
            return {"name": "Grid", "columns": [{"name": "Loc", "label": "Location"}], "rows": rows, "rowcount_hint": self.total + 1}
        if op == "gridScroll":
            before = self.top
            self.top = 0 if args[1] == "top" else min(self.top + self.view, max(0, self.cached - self.view))
            return {"before": before, "after": self.top, "scrollable": True}
        if op == "model:loadPage":
            if not self.model:
                return {"fallback": "grid without LoadNextPage"}
            if self.cached >= self.total:
                return {"acted": "none", "has_next": False, "rows": self.cached}
            self.cached = min(self.total, self.cached + self.block)
            return {"acted": "LoadNextPage", "has_next": True, "rows": self.cached}
        if op == "model:hasNextPage":
            return {"has_next": self.cached < self.total, "rows": self.cached}
        if op == "scope":
            return {"scope": "form", "form": "WMSLocation"}
        raise AssertionError(f"unexpected op {op}")


def scanner(monkeypatch, grid, backend="model"):
    web = WebClient(Config(url="https://example.test", backend=backend))
    page = Page()
    monkeypatch.setattr(web, "_ensure", lambda: page)
    monkeypatch.setattr(web, "_wait_idle", lambda: True)
    monkeypatch.setattr(web, "_js", grid.js)
    monkeypatch.setattr(time, "sleep", lambda *a: None)
    return web, page


def test_model_grid_scan_loads_all_blocks_without_input(monkeypatch):
    grid = FakeGrid()
    web, page = scanner(monkeypatch, grid)
    result = web._scan_grid("Grid")
    assert [r["values"][0] for r in result["rows"]] == [f"L{i}" for i in range(12)]
    assert result["complete"] is True and "selection_moved" not in result  # scrolling moves no selection
    assert page.events == []


def test_model_grid_scan_without_a_viewmodel_stays_incomplete_and_sends_no_input(monkeypatch):
    grid = FakeGrid(model=False)
    web, page = scanner(monkeypatch, grid)
    result = web._scan_grid("Grid")
    assert len(result["rows"]) == 5
    assert result["complete"] is False
    assert page.events == []


def test_load_all_pages_stops_at_the_cap_and_the_deadline():
    grid = FakeGrid(total=100, block=10)
    assert d365web_model.load_all_pages(grid.js, "Grid", lambda: None, 30, lambda: True) == {"pages": 2, "complete": False, "rows": 30}
    grid = FakeGrid(total=100, block=10)
    assert d365web_model.load_all_pages(grid.js, "Grid", lambda: None, 1000, lambda: False) == {"pages": 0, "complete": False}
    assert d365web_model.load_all_pages(FakeGrid(model=False).js, "Grid", lambda: None, 1000, lambda: True) is None


@pytest.mark.parametrize("backend", ["model", "input"])
def test_filter_uses_the_bound_field_and_label_from_its_own_grid(monkeypatch, backend):
    web, page, calls = client(monkeypatch, {"acted": "ApplyFilter", "column": "Sales taker"}, backend=backend)
    fallback = web._js

    def js(op, *args):
        if op == "filterBinding":
            assert args == ("SalesTable_WorkerSalesTaker",)
            return {"field": "SalesTable_WorkerSalesTaker_DirPerson_FK_Name", "label": "Sales taker"}
        if op == "quickfilter":
            return True if args == ("focused",) else {"x": 1, "y": 2}
        if op == "filteroption":
            assert args == ("Sales taker",)
            return {"x": 3, "y": 4, "column": "Sales taker"}
        return fallback(op, *args)

    monkeypatch.setattr(web, "_js", js)
    result = web._op_filter("Example", "SalesTable_WorkerSalesTaker")
    assert result["filter"]["column"] == "Sales taker"
    if backend == "model":
        assert ("model:filter", ("Example", "SalesTable_WorkerSalesTaker_DirPerson_FK_Name", "")) in calls
        assert page.events == []
    else:
        assert page.events[-1] == ("click", 3, 4)
        assert not any(op.startswith("model:") for op, _ in calls)


def test_ambiguous_filter_binding_refuses_before_input(monkeypatch):
    web, page, calls = client(monkeypatch, {"acted": "ApplyFilter"})
    fallback = web._js
    binding = {"error": "ambiguous", "columns": ["Code", "Code"]}
    monkeypatch.setattr(web, "_js", lambda op, *args: binding if op == "filterBinding" else fallback(op, *args))
    with pytest.raises(D365WebError) as caught:
        web._op_filter("Example", "Code")
    assert caught.value.code == "ambiguous" and caught.value.details["columns"] == binding["columns"]
    assert page.events == [] and not any(op.startswith("model:") for op, _ in calls)


def test_model_quick_filter_sends_no_input(monkeypatch):
    web, page, calls = client(monkeypatch, {"acted": "ApplyFilter", "column": "Location", "field": "WMSLocation_WMSLocationId"})
    monkeypatch.setattr(web, "_after_step", lambda before, **kw: kw)
    result = web._op_filter("01", "Location")
    assert page.events == []
    assert result == {"filter": {"column": "Location", "value": "01"}, "via": "model"}
    assert ("model:filter", ("01", "Location", "")) in calls


def test_model_quick_filter_unknown_column_is_refused_with_the_columns(monkeypatch):
    web, page, calls = client(monkeypatch, {"error": "no_column", "columns": ["Warehouse", "Location"]})
    with pytest.raises(D365WebError) as raised:
        web._op_filter("01", "Nope")
    assert raised.value.code == "not_found" and raised.value.details["columns"] == ["Warehouse", "Location"]
    assert page.events == []


def test_model_quick_filter_clear(monkeypatch):
    web, page, calls = client(monkeypatch, {"acted": "callClearFilter", "cleared": True})
    result = web._op_filter("", None)
    assert result["filter"] == {"cleared": True} and page.events == []


def lookup_client(monkeypatch, pick_answers, row_missing=False):
    web, page, calls = client(monkeypatch, None)
    state = {"scope": "form"}
    answers = list(pick_answers)

    def js(op, *args):
        calls.append((op, args))
        if op == "lookupOwner":
            return True
        if op == "scope":
            return {"scope": state["scope"]}
        if op == "locate":
            return {"value": state.get("value", "")}
        if op == "model:openLookup":
            state["scope"] = "lookup"
            return {"acted": "openLookup"}
        if op == "model:lookupPick":
            state["value"] = args[0]
            return answers.pop(0)
        if op == "model:lookupCommit":
            state["scope"] = "form"
            return {"acted": "SelectionCompleted"}
        if op == "model:lookupCancel":
            state["scope"] = "form"
            return {"acted": "RequestCloseCancel"}
        if op == "row":
            return {"error": "not_found"} if row_missing else {"x": 5, "y": 6}
        if op == "grid":
            return {"rows": []}
        return []

    monkeypatch.setattr(web, "_js", js)
    return web, page, calls


def test_model_lookup_opens_picks_and_commits_without_input(monkeypatch):
    web, page, calls = lookup_client(monkeypatch, [{"loading": True}, {"acted": "changeRow", "index": 4}])
    result = web._op_lookup("WhenItem_ItemId", 0, "A0001")
    assert page.events == []
    assert result == {"picked": "A0001", "via": "model", "now": "A0001"}
    assert [op for op, _ in calls if op.startswith("model:")] == [
        "model:openLookup", "model:lookupPick", "model:lookupPick", "model:lookupCommit"]


def test_model_lookup_without_the_value_in_its_data_uses_the_input_path(monkeypatch):
    web, page, calls = lookup_client(monkeypatch, [{"fallback": "no row with that value in the lookup data"}])
    result = web._op_lookup("WhenItem_ItemId", 0, "Bulk location")
    assert page.events == [("click", 5, 6)]  # the input path clicks the rendered row with that text
    assert result == {"picked": "Bulk location", "now": "Bulk location"}


def test_model_lookup_open_only(monkeypatch):
    web, page, calls = lookup_client(monkeypatch, [])
    assert web._op_lookup("WhenItem_ItemId", 0, None) == {"via": "model"} and page.events == []


def test_model_lookup_miss_over_all_rows_is_refused_without_typing(monkeypatch):
    web, page, calls = lookup_client(monkeypatch, [{"fallback": "no row", "complete": True}], row_missing=True)
    with pytest.raises(D365WebError) as raised:
        web._op_lookup("WhenItem_ItemId", 0, "ZZNOSUCHITEM")
    assert raised.value.code == "not_found"
    assert page.events == []  # nothing typed into the field, no Escape
    assert ("model:lookupCancel", ()) in calls


def test_set_stops_when_a_field_opens_a_dialog(monkeypatch):
    web, page, calls = client(monkeypatch, {"acted": "SetValue", "type": "Input"})
    scopes = [{"scope": "form", "form": "CustTable"}, {"scope": "dialog", "form": "SysBoxForm"}]
    inner = web._js
    def js(op, *args):
        if op == "scope":
            return scopes.pop(0) if len(scopes) > 1 else scopes[0]
        return inner(op, *args)
    monkeypatch.setattr(web, "_js", js)
    result = web._op_set([("Posting_CustGroup", "10"), ("OrgDetailGroup_ABC", "B")])
    assert result["stopped_at"] == "Posting_CustGroup"
    assert [line["field"] for line in result["applied"]] == ["Posting_CustGroup"]


def test_unsaved_forms_are_read_safely():
    assert d365web_model.unsaved_forms(lambda op: {"unsaved": ["CustTable"]}) == ["CustTable"]
    assert d365web_model.unsaved_forms(lambda op: []) == []
    def broken(op):
        raise RuntimeError("page gone")
    assert d365web_model.unsaved_forms(broken) == []


def test_open_refuses_while_d365_reports_unsaved_changes(monkeypatch):
    web, page, calls = client(monkeypatch, {"unsaved": ["SalesTable"]})
    page.navigate = lambda url: page.events.append(("navigate", url))
    with pytest.raises(D365WebError) as raised:
        web._op_open("CustTable", "usmf", None)
    assert raised.value.code == "conflict" and raised.value.details["unsaved"] == ["SalesTable"]
    assert page.events == []


def test_open_navigates_when_nothing_is_unsaved(monkeypatch):
    web, page, calls = client(monkeypatch, {"unsaved": []})
    page.navigate = lambda url: page.events.append(("navigate", url))
    web._op_open("CustTable", "usmf", None)
    assert page.events == [("navigate", "https://example.test/?cmp=usmf&mi=CustTable")]


@pytest.mark.parametrize("menu,kind", [("SysClassRunner", None), ("display:SysClassRunner", None),
                                       ("sysclassrunner", "display")])
def test_sys_class_runner_uses_one_cls_query_parameter(monkeypatch, menu, kind):
    web, page, _ = client(monkeypatch, {"unsaved": []})
    page.navigate = lambda url: page.events.append(("navigate", url))
    web.open(menu, "usmf", kind, class_name="Tutorial_Apply")
    assert len(page.events) == 1 and page.events[0][0] == "navigate"
    assert parse_qs(urlsplit(page.events[0][1]).query) == {
        "cmp": ["usmf"], "mi": [menu], "cls": ["Tutorial_Apply"],
    }


@pytest.mark.parametrize("menu,kind,name", [
    ("CustTable", None, "Tutorial_Apply"),
    ("SysClassRunner", "action", "Tutorial_Apply"),
    ("output:SysClassRunner", None, "Tutorial_Apply"),
    ("SysClassRunner", None, ""),
    ("SysClassRunner", None, "Tutorial_Apply&cmp=demf"),
    ("SysClassRunner", None, "Demo_Apply%26mi"),
])
def test_sys_class_runner_rejects_invalid_class_arguments_before_calling_the_browser(monkeypatch, menu, kind, name):
    web, page, _ = client(monkeypatch, {"unsaved": []})
    monkeypatch.setattr(web, "_ensure", lambda: pytest.fail("invalid class argument touched the browser"))
    with pytest.raises(D365WebError) as direct:
        web.open(menu, "usmf", kind, class_name=name)
    assert direct.value.code == "invalid_request" and direct.value.status == "refused"
    with pytest.raises(D365WebError) as scenario:
        web.run_scenario([{"op": "press", "name": "Confirm"},
                          {"op": "open", "menu_item": menu, "kind": kind, "class_name": name}])
    assert scenario.value.code == "invalid_request" and "step 2" in scenario.value.message
    assert page.events == []


def test_scenario_refuses_unresolved_class_runner_menu_after_an_acting_step():
    from boring_pondnt.d365web_client import check_steps

    steps = [{"op": "press", "name": "Save", "save": {"menu": "field:Menu"}},
             {"op": "open", "menu_item": "${menu}", "class_name": "Tutorial_Apply"}]
    with pytest.raises(D365WebError, match="step 2: .*requires a known SysClassRunner"):
        check_steps(steps)
    check_steps([{"op": "press", "name": "Save"}, steps[1]], {"menu": "SysClassRunner"})


def test_scenario_checks_resolved_class_runner_scope_and_handles_valid_templates(monkeypatch):
    web, page, _ = client(monkeypatch, {"unsaved": []})
    page.navigate = lambda url: page.events.append(("navigate", url))
    source = {"menu": "CustTable"}
    monkeypatch.setattr(web, "_state", lambda **kw: {"fields": {"Menu": source["menu"]}})
    js = web._js
    monkeypatch.setattr(web, "_js", lambda op, *args: {} if op == "labels" else js(op, *args))
    steps = [{"op": "state", "save": {"menu": "field:Menu"}},
             {"op": "open", "menu_item": "${menu}", "company": "usmf", "class_name": "${class}"}]
    bad = web.run_scenario(steps, {"class": "Tutorial_Apply"})
    assert not bad["ok"] and bad["steps"][1]["error"] == "invalid_request" and page.events == []
    source["menu"] = "SysClassRunner"
    ok = web.run_scenario(steps, {"class": "Tutorial_Apply"})
    assert ok["ok"] and len(page.events) == 1
    assert parse_qs(urlsplit(page.events[0][1]).query)["cls"] == ["Tutorial_Apply"]


@pytest.mark.parametrize("after,can_open", [([], True), (["OtherForm"], False), (None, False)])
def test_open_rechecks_suspected_dirty_state_after_the_client_settles(monkeypatch, after, can_open):
    web, page, _ = client(monkeypatch, None)
    readings = iter([{"unsaved": ["DiscardedForm"]}, {} if after is None else {"unsaved": after}])
    checks = []

    def js(op, *args):
        if op == "markErrorBoxes":
            assert can_open and len(checks) == 2 and not page.events
            return None
        assert op == "model:dirty"
        checks.append(op)
        return next(readings)

    monkeypatch.setattr(web, "_js", js)
    monkeypatch.setattr(web, "_wait_idle", lambda timeout: timeout <= 1.2)
    page.navigate = lambda url: page.events.append(("navigate", url))
    if can_open:
        web._op_open("CustTable", "usmf", None)
        assert page.events == [("navigate", "https://example.test/?cmp=usmf&mi=CustTable")]
    else:
        with pytest.raises(D365WebError) as error:
            web._op_open("CustTable", "usmf", None)
        assert error.value.code == ("unavailable" if after is None else "conflict")
        assert page.events == []
    assert len(checks) == 2



def test_an_iso_date_through_the_model_is_compared_by_its_raw_value(monkeypatch):
    web, page, calls = client(monkeypatch, {"acted": "SetValue", "type": "Date", "raw": True}, role="Date")
    inner = web._js
    def js(op, *args):
        if op == "locate":
            return {"value": "11/20/2026"}
        if op == "model:rawValue":
            return {"value": "2026-11-20"}
        return inner(op, *args)
    monkeypatch.setattr(web, "_js", js)
    line = web._op_set([("Delivery_ShippingDateRequestedHeader", "2026-11-20")])["applied"][0]
    assert line["via"] == "model" and line["now"] == "11/20/2026" and "differs" not in line
    assert page.events == []


@pytest.mark.parametrize("empty,flag", [(True, "differs"), (False, "confirmed")])
def test_a_password_through_the_model_is_confirmed_by_d365s_own_state(monkeypatch, empty, flag):
    web, page, calls = client(monkeypatch, {"acted": "SetValue", "type": "Input"})
    inner = web._js
    def js(op, *args):
        if op == "model:secretState":
            return {"empty": empty}
        if op == "locate":
            return {"value": ""}  # a password input reads back empty
        return inner(op, *args)
    monkeypatch.setattr(web, "_js", js)
    line = web._op_set([("Password", "1")])["applied"][0]
    assert line["value"] != "1" and line.get(flag) is True
    assert page.events == []


# --- review fixes (rc7) -----------------------------------------------------------------------------

def test_an_unexpected_model_error_means_nothing_was_sent_and_input_acts(monkeypatch):
    web, page, _ = client(monkeypatch, {"error": "unknown op"})
    line = web._op_set([("Field1", "after")])["applied"][0]
    assert ("type", "after") in page.events and line["via"] == "input"


@pytest.mark.parametrize("active,via", [(False, "input"), (True, "model")])
def test_a_grid_row_is_acted_on_through_the_model_only_when_it_is_the_active_row(monkeypatch, active, via):
    # D365 applies a viewmodel command to the grid's current record: another row is clicked first.
    web, page, calls = client(monkeypatch, {"acted": "SetValue", "type": "Input"})
    monkeypatch.setattr(web, "_locate", lambda *a: {"control": "Field1", "x": 10, "y": 20, "role": "Input",
                                                    "value": "", "in_row": True, "active_row": active,
                                                    "row_binding": {"tracking": "1"}})
    original_js = web._js
    def read(op, *args):
        if op == "locate":
            return {**web._locate(), "value": "after"}
        if op == "focusedAt":
            return True
        return original_js(op, *args)
    monkeypatch.setattr(web, "_js", read)
    line = web._op_set([("Field1", "after")])["applied"][0]
    assert line["via"] == via and not line.get("unverified")
    assert any(op == "model:set" for op, _ in calls) is active
    assert (("type", "after") in page.events) is not active


def test_a_grid_row_button_other_than_the_active_row_is_clicked(monkeypatch):
    web, page, calls = client(monkeypatch, {"acted": "Clicked", "type": "CommandButton"})
    monkeypatch.setattr(web, "_locate", lambda *a: {"control": "Btn", "x": 1, "y": 2, "in_row": True, "active_row": False})
    assert web._op_press("Btn", 1)["via"] == "input" and page.events == [("click", 1, 2)]
    assert not any(op == "model:press" for op, _ in calls)


@pytest.mark.parametrize("raw,expected_reason", [("2", None), ("1", "unverified"), (None, "unverified")])
def test_a_model_combo_verifies_the_committed_enum_not_the_display_text(monkeypatch, raw, expected_reason):
    web, page, _ = client(monkeypatch, {"acted": "SetSelectedItem", "option_value": "2"},
                          role="ComboBox", value="Purchase discount")
    inner = web._js

    def js(op, *args):
        if op == "locate":
            return {"value": "Sales discount"}  # the visible label can get ahead of the model
        if op == "model:rawValue":
            return {"value": raw} if raw is not None else {"fallback": "no value"}
        return inner(op, *args)

    monkeypatch.setattr(web, "_js", js)
    result = web._op_set([("Field1", "2")])
    assert result.get("stop_reason") == expected_reason
    assert result["applied"][0]["now"] == "Sales discount"
    assert result["applied"][0].get("differs", False) == (raw == "1")
    assert result["applied"][0].get("unverified", False) == (raw is None)
    assert page.events == []


@pytest.mark.parametrize("returned", [{"value": "Sales-Other"}, {"error": "not_found"}])
def test_unconfirmed_field_stops_later_writes_and_scenario_actions(monkeypatch, returned):
    web, _, calls = client(monkeypatch, {"acted": "SetValue"}, role="ComboBox",
                           value="Purchase")
    inner = web._js
    monkeypatch.setattr(web, "_js", lambda op, *args: returned if op == "locate" else inner(op, *args))
    monkeypatch.setattr(web, "_op_press", lambda *args: pytest.fail("Post was dispatched"))
    steps = [{"op": "set", "values": [["Field1", "Sales"], ["Other", "x"]]},
             {"op": "press", "name": "Post"}]
    result = web._op_scenario(steps, None, stop_on_mismatch=False)
    assert result["ok"] is False
    assert len(result["steps"]) == 1
    assert result["steps"][0]["error"] == "set_incomplete"
    assert result["steps"][0]["stopped_at"] == "Field1"
    assert sum(op == "model:set" for op, _ in calls) == 1


def test_dialog_stops_a_scenario_before_post_even_with_optional_assertions(monkeypatch):
    web, _, calls = client(monkeypatch, {"acted": "SetValue"}, role="Input")
    scopes = iter([{"scope": "form", "form": "CustTable"}, {"scope": "dialog", "form": "SysBoxForm"}])
    inner = web._js
    monkeypatch.setattr(web, "_js", lambda op, *args: next(scopes) if op == "scope" else inner(op, *args))
    monkeypatch.setattr(web, "_op_press", lambda *args: pytest.fail("Post was dispatched"))
    result = web._op_scenario([{"op": "set", "values": {"Field1": "after"}},
                               {"op": "press", "name": "Post"}], None, stop_on_mismatch=False)
    assert result["ok"] is False and len(result["steps"]) == 1
    assert result["steps"][0]["stop_reason"] == "dialog"
    assert "now" not in result["steps"][0]["details"]["applied"][0]
    assert sum(op == "model:set" for op, _ in calls) == 1


@pytest.mark.parametrize("case,stop,result", [
    ("warning", True, "matched"),
    ("dialog", True, "matched"),
    ("invalid_editor", True, "matched"),
    ("wrong_message", False, "stopped"),
    ("extra_warning", False, "stopped"),
    ("wrong_field", False, "stopped"),
    ("same_only", False, "stopped"),
    ("no_readback", False, "stopped"),
    ("took_with_warning", False, "stopped"),
    ("accepted", True, "mismatch_stop"),
    ("accepted", False, "mismatch_continue"),
])
def test_expected_field_refusal_continues_only_with_fresh_field_evidence(monkeypatch, case, stop, result):
    web, _, _ = client(monkeypatch, {"acted": "SetValue"})
    warning = {"severity": "warning", "text": "Customer is stopped for All."}
    other = {"severity": "error", "text": "The currency is invalid."}
    field = "Other" if case == "wrong_field" else "Field1"
    before = {"scope": "dialog", "form": "SalesCreateOrder"}
    dialog = {"scope": "dialog", "form": "SysBoxForm", "message": warning} if case == "dialog" else None
    noticed = [other] if case == "wrong_message" else (
        [warning, other] if case == "extra_warning" else (
            [] if case in ("accepted", "same_only", "dialog") else [warning]))
    new = [m for m in noticed if case != "warning"]  # identical text re-issued via a DOM notice
    field_read = {"control": "Field1", "scope": "dialog", "form": "SalesCreateOrder", "value": ""}
    actual = "after" if case in ("accepted", "took_with_warning", "invalid_editor") else ""
    if case == "invalid_editor":
        field_read.update(value=actual, invalid=True)
    state = dict(before, messages=[warning] if case == "same_only" else [])
    if new:
        state["new_messages"] = new
    if dialog:
        state.update(scope="dialog", form="SysBoxForm")
    monkeypatch.setattr(web, "_after_step", lambda messages, **kw: dict(state, **kw))
    scope_reads = iter([before, state])
    def js(op, *args):
        if op == "scope":
            return next(scope_reads)
        if op == "messages":
            return [warning] if case == "same_only" else []
        if op == "setWatch":
            if args[0] == "start":
                return True
            return {"messages": noticed, "dialog": dialog, "field": None if case == "no_readback" else field_read}
        if op == "locate":
            return {"value": actual}
        if op == "model:set":
            return {"acted": "SetValue"}
        return {}
    monkeypatch.setattr(web, "_js", js)
    pressed = []
    def press(name, nth):
        pressed.append(name)
        return before
    monkeypatch.setattr(web, "_op_press", press)
    args = [{"op": "set", "values": {field: "after"}, "expect_refusal": "is stopped"},
            {"op": "press", "name": "Cancel"}]
    if case == "wrong_field":
        # Reject even if D365's report identifies an attempted field outside this step.
        run = web._op_set
        def wrong(values, **opts):
            changed = run(values, **opts)
            changed.update(stopped_at="OtherField", refusal_evidence={"field": "OtherField", "messages": [warning]})
            return changed
        monkeypatch.setattr(web, "_op_set", wrong)
    answer = web._op_scenario(args, None, stop)
    assert answer["ok"] is (result == "matched")
    assert pressed == (["Cancel"] if result in ("matched", "mismatch_continue") else [])
    step = answer["steps"][0]
    if result == "matched":
        assert step["expected_refusal_met"] is True and step["refused"] is True
        assert step["refusal"]["field"] == "Field1"
        assert step["refusal"]["messages"] == [warning]
        assert step["details"]["applied"][-1]["now"] == actual
        if case == "invalid_editor":
            assert step["details"]["applied"][-1]["invalid"] is True
        if dialog:
            assert step["refusal"]["dialog"] == {"scope": "dialog", "form": "SysBoxForm"}
    elif result.startswith("mismatch"):
        assert step["expected_refusal_met"] is False
        assert step["mismatch"] == ["expected refusal, value accepted"]
    else:
        assert step["error"] == "set_incomplete"


def test_reissued_warning_still_stops_an_ordinary_set_as_validation(monkeypatch):
    web, _, _ = client(monkeypatch, {"acted": "SetValue"})
    original = web._js
    warning = {"severity": "warning", "text": "Customer is stopped for All."}

    def js(op, *args):
        if op == "messages":
            return [warning]
        if op == "setWatch":
            return True if args[0] == "start" else {"messages": [warning]}
        if op == "locate":
            return {"value": ""}
        return original(op, *args)

    monkeypatch.setattr(web, "_js", js)
    result = web._op_scenario([{"op": "set", "values": {"Field1": "after"}},
                               {"op": "press", "name": "Post"}], None, False)
    assert not result["ok"] and len(result["steps"]) == 1
    assert result["steps"][0]["error"] == "set_incomplete"
    assert result["steps"][0]["stop_reason"] == "validation"


@pytest.mark.parametrize("key,explicit", [("Field1", False), ("Field1[0]", True), ("Field1[2]", True)])
def test_an_explicit_occurrence_is_passed_on_so_0_means_the_first_row(monkeypatch, key, explicit):
    web, page, calls = client(monkeypatch, {"acted": "SetValue", "type": "Input"})
    seen = []
    monkeypatch.setattr(web, "_locate", lambda name, nth, kind, ex=False: seen.append((nth, ex)) or
                        {"control": "Field1", "x": 10, "y": 20, "role": "Input", "value": ""})
    web._op_set([(key, "after")])
    assert seen[0][1] is explicit
    assert any(op == "locate" and args[3] is explicit for op, args in calls)


def test_raw_value_and_secret_state_are_read_at_the_written_control(monkeypatch):
    web, page, calls = client(monkeypatch, {"acted": "SetValue", "type": "Date", "raw": True}, role="Date")
    inner = web._js
    def js(op, *args):
        if op == "locate":
            return {"value": "11/20/2026", "x": 30, "y": 40}
        if op == "model:rawValue":
            calls.append((op, args))
            return {"value": "2026-11-20T00:00:00"}
        return inner(op, *args)
    monkeypatch.setattr(web, "_js", js)
    line = web._op_set([("Field1", "2026-11-20")])["applied"][0]
    assert "differs" not in line
    assert ("model:rawValue", (30, 40, "Field1")) in calls


@pytest.mark.parametrize("want,raw,ok", [
    ("2026-11-20", "2026-11-20", True), ("2026-11-20", "2026-11-20T00:00:00", True),
    ("2026-11-20", "2026-11-20T08:00:00", False), ("2026-11-2", "2026-11-20", False),
    ("2026-11-20T08:30", "2026-11-20T08:30:00", True), ("2026-11-20T08:30", "2026-11-20T08:31:00", False)])
def test_iso_values_compare_exactly(want, raw, ok):
    from boring_pondnt.d365web_client import iso_matches
    assert iso_matches(want, raw) is ok


def test_the_quick_filter_is_asked_for_the_scope_form_and_other_errors_fall_back():
    calls = []
    def js(op, *args):
        calls.append((op, args))
        return {"error": "something else"}
    assert d365web_model.filter_grid(js, "01", "Location", "Dialog1") is None
    assert calls == [("model:filter", ("01", "Location", "Dialog1"))]


def test_model_filter_sends_the_dialog_form(monkeypatch):
    web, page, calls = client(monkeypatch, {"acted": "ApplyFilter", "column": "Location"})
    inner = web._js
    monkeypatch.setattr(web, "_js", lambda op, *a: {"scope": "dialog", "form": "Dlg"} if op == "scope" else inner(op, *a))
    web._op_filter("01", "Location")
    assert ("model:filter", ("01", "Location", "Dlg")) in calls


def test_grid_paging_stops_when_pages_bring_no_rows():
    asked = []
    def js(op, *args):
        asked.append(op)
        if op == "model:loadPage":
            return {"acted": "LoadNextPage", "has_next": True, "rows": 50}
        return {"has_next": True, "rows": 50}
    result = d365web_model.load_all_pages(js, "Grid", lambda: True, 1000, lambda: True)
    assert result["stalled"] is True and asked.count("model:loadPage") == d365web_model.STALL_ROUNDS + 1


def test_lookup_paging_stops_when_pages_bring_no_rows():
    asked = []
    def js(op, *args):
        asked.append(op)
        return {"loading": True, "rows": 25}
    assert d365web_model.pick_lookup_row(js, "X", lambda: True, 1000, lambda: True) == {}
    assert len(asked) == d365web_model.STALL_ROUNDS + 1


@pytest.mark.parametrize("shown,differs", [("A0001", False), ("B0002", True)])
def test_a_model_lookup_pick_is_read_back(monkeypatch, shown, differs):
    web, page, calls = lookup_client(monkeypatch, [{"acted": "changeRow", "index": 0, "values": ["A0001", "Widget"]}])
    inner = web._js
    monkeypatch.setattr(web, "_js", lambda op, *a: {"value": shown, "x": 1, "y": 1} if op == "locate" else inner(op, *a))
    result = web._op_lookup("WhenItem_ItemId", None, "Widget")
    assert result["now"] == shown and result.get("differs", False) is differs


@pytest.mark.parametrize("given,explicit", [(None, False), (0, True)])
def test_a_lookup_without_nth_lets_the_active_row_choose(monkeypatch, given, explicit):
    web, page, calls = lookup_client(monkeypatch, [])
    seen = []
    monkeypatch.setattr(web, "_locate", lambda name, nth, kind, ex=False: seen.append((nth, ex)) or
                        {"control": "F", "x": 1, "y": 1})
    web._op_lookup("F", given, None)
    assert seen == [(0, explicit)]


# --- full-module review fixes ------------------------------------------------------------------------

@pytest.mark.parametrize("role,typed,now,differs", [
    ("Input", "ABC", "ABC1", True), ("SegmentedEntry", "618160", "618160-001---", False),
    ("Input", "ITEM", "ITEM-B", True), ("Input", "000123", "123", True),
    ("Int64", "9007199254740992", "9007199254740993", True), ("Real", "1,5", "15", True),
    ("Real", "1234.5", "1,234.50", False), ("Real", "125", "125.00", False), ("Input", "abc", "ABC", False)])
def test_value_differs_allows_only_d365s_own_formatting(role, typed, now, differs):
    from boring_pondnt.d365web_client import value_differs
    assert value_differs(typed, now, role) is differs


def test_punctuation_keys_get_their_own_virtual_keys():
    from boring_pondnt.d365web_browser import Page as BrowserPage
    sent = []
    page = object.__new__(BrowserPage)
    page.send = lambda method, params=None, **kw: sent.append(params)
    page.key("Alt+.")
    assert sent[0]["windowsVirtualKeyCode"] == 190 and sent[0]["modifiers"] == 1  # not 46 (Delete)
    with pytest.raises(Exception):
        page.key("§")


def test_the_unsaved_guard_refuses_to_open_when_it_cannot_read_the_page(monkeypatch):
    web, page, calls = client(monkeypatch, None)
    def js(op, *args):
        if op == "model:dirty":
            raise RuntimeError("CDP timeout")
        return []
    monkeypatch.setattr(web, "_js", js)
    page.navigate = lambda url: page.events.append(("navigate", url))
    with pytest.raises(D365WebError) as caught:
        web._op_open("CustTable", "usmf", None)
    assert caught.value.code == "unavailable" and not any(e[0] == "navigate" for e in page.events)


def test_the_idle_close_keeps_a_browser_with_unsaved_changes(monkeypatch):
    from types import SimpleNamespace
    web = WebClient(Config(url="https://example.test"))
    closed = []
    web.browser, web.page = SimpleNamespace(conn=SimpleNamespace(closed=False)), object()
    web.last_used = time.monotonic() - 3600
    monkeypatch.setattr(web, "_evaluate_lib", lambda op, *a: {"unsaved": ["SalesTable"]})
    monkeypatch.setattr(web, "_close_browser", lambda: closed.append(True))
    web._close_idle()
    assert closed == [] and time.monotonic() - web.last_used < 5
    web.last_used = time.monotonic() - 3600
    monkeypatch.setattr(web, "_evaluate_lib", lambda op, *a: {"unsaved": []})
    web._close_idle()
    assert closed == [True]
    # Repeated unreadable state keeps the live browser. A dead connection can be cleaned up.
    def broken(op, *a):
        raise RuntimeError("target gone")
    monkeypatch.setattr(web, "_evaluate_lib", broken)
    for _ in range(5):
        web.last_used = time.monotonic() - 3600
        web._close_idle()
        assert closed == [True]
    web.browser.conn.closed = True
    web.last_used = time.monotonic() - 3600
    web._close_idle()
    assert closed == [True, True]
    web.browser = None
    web.shutdown()


def test_an_ambiguous_model_lookup_pick_is_refused_without_the_input_path(monkeypatch):
    web, page, calls = lookup_client(monkeypatch, [{"fallback": "more than one", "ambiguous": 2, "rows": 9}])
    with pytest.raises(D365WebError) as caught:
        web._op_lookup("WhenItem_ItemId", None, "Bolt")
    assert caught.value.code == "ambiguous" and caught.value.details["matches"] == 2
    assert page.events == [] and not any(op == "row" for op, _ in calls)


def test_nothing_is_typed_when_the_clicked_field_has_no_focus(monkeypatch):
    web, page, calls = client(monkeypatch, None, backend="input")
    inner = web._js
    monkeypatch.setattr(web, "_js", lambda op, *a: False if op == "focusedAt" else inner(op, *a))
    with pytest.raises(D365WebError) as caught:
        web._op_set([("Field1", "after")])
    assert caught.value.code == "conflict" and page.events == [("click", 10, 20)]


def test_a_line_break_is_never_typed_into_a_one_line_field(monkeypatch):
    web, page, calls = client(monkeypatch, None, backend="input")
    with pytest.raises(D365WebError):
        web._op_set([("Field1", "a\nb")])
    assert page.events == []


@pytest.mark.parametrize("typed,now,differs", [("11/6/2026", "11/6/2026 12:00:00 am", False),
                                               ("10:00", "10:00 am", False), ("ABC", "ABC def", True)])
def test_value_differs_lets_d365_complete_a_date_or_a_time(typed, now, differs):
    from boring_pondnt.d365web_client import value_differs
    assert value_differs(typed, now, "DateTime") is differs


def test_a_confirm_is_cancelled_and_an_alert_or_leave_question_accepted():
    import threading
    from types import SimpleNamespace
    web = WebClient(Config(url="https://example.test"))
    sent = []
    web.page = SimpleNamespace(events_lock=threading.Lock(), send=lambda m, p: sent.append(p["accept"]),
                               dialogs=[{"type": "confirm", "message": "Delete?"}, {"type": "alert", "message": "Done"},
                                        {"type": "beforeunload", "message": ""}])
    web._accept_js_dialogs()
    assert sent == [False, True, True]
    assert web.js_dialogs_dismissed == ["confirm: Delete?"] and len(web.js_dialogs) == 2
    web.page = None
    web.shutdown()


def test_the_idle_close_waits_for_logged_in_form_workers(monkeypatch):
    from types import SimpleNamespace
    web = WebClient(Config(url="https://example.test"))
    closed = []
    web.browser, web.page = SimpleNamespace(conn=SimpleNamespace(closed=False)), object()
    monkeypatch.setattr(web, "_evaluate_lib", lambda op, *a: {"unsaved": []})
    monkeypatch.setattr(web, "_close_browser", lambda: closed.append(True))
    web.keep_open = lambda: True
    web.last_used = time.monotonic() - 3600
    web._close_idle()
    assert closed == []
    web.keep_open = lambda: False
    web.last_used = time.monotonic() - 3600
    web._close_idle()
    assert closed == [True]
    web.browser = None
    web.shutdown()
