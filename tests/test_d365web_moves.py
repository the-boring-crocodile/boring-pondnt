"""web_press and web_select_row say what moved, not only that they dispatched.

A press is followed by D365 going idle whether or not anything happened (a swallowed click, a
button whose command did nothing here). The client compares the page context before and after
(visible forms, the dialog in front, the active record, the pane, the scope's fields, messages,
address) and answers `changed: [...]` or `unchanged: true` with a note; it never retries. These
tests stub the page route (_js); the context op itself runs against the fake page in a browser
(test_d365web_client.py) and live on a dev box."""
import time
from types import SimpleNamespace

import pytest

from boring_pondnt.d365web_browser import BrowserError
from boring_pondnt.d365web_client import UNCHANGED_NOTE, Config, D365WebError, WebClient, context_moves

CTX = {"forms": ["CustTable"], "dialog": "", "record": {"caption": "US-001", "rows": {"Grid": "75"}},
       "pane": {"action_tab": "aptabCustomer", "tabs": [], "menu": False}, "fields": "abc"}


class Page:
    def __init__(self, url="/?mi=CustTable"):
        self.events, self.address = [], url

    def click(self, x, y):
        self.events.append(("click", x, y))

    def move(self, x, y):
        self.events.append(("move", x, y))

    def url(self):
        return self.address


def stub(monkeypatch, contexts, model=None, state=None, active=None, target=None, active_before=None,
         record_actions=None):
    """A WebClient whose page answers `contexts` in turn for the context op."""
    web = WebClient(Config(url="https://example.test", backend="model"))
    page = Page()
    seq = list(contexts)
    calls = []
    active_calls = iter([active if active_before is None else active_before, active])
    record_snapshots = list(record_actions or [])

    def js(op, *args):
        calls.append(op)
        if op == "context":
            return seq.pop(0) if len(seq) > 1 else seq[0]
        if op == "model:press":
            return model
        if op == "recordAction":
            return record_snapshots.pop(0) if len(record_snapshots) > 1 else record_snapshots[0]
        if op == "row":
            return target or {"x": 3, "y": 4, "grid": "Grid", "row": 1, "key": "3"}
        if op == "active":
            record = next(active_calls)
            return record if record is not None else {"error": "not_found"}
        if op == "restPoint":
            return {"error": "none"}
        return []

    monkeypatch.setattr(web, "_ensure", lambda: page)
    monkeypatch.setattr(web, "_locate", lambda *a: {"control": "Btn", "x": 1, "y": 2})
    monkeypatch.setattr(web, "_js", js)
    monkeypatch.setattr(web, "_after_step", lambda before, **kw: dict(state or {}, **kw))
    monkeypatch.setattr(time, "sleep", lambda *a: None)
    return web, page, calls


def changed(**parts):
    return dict(CTX, **parts)


@pytest.mark.parametrize("after,moved", [
    (CTX, []),
    (changed(forms=["CustTable", "SysBoxForm"], dialog="dialog:SysBoxForm"), ["form", "dialog"]),
    (changed(record={"caption": "US-002", "rows": {"Grid": "76"}}), ["record"]),
    (changed(pane={"action_tab": "aptabSell", "tabs": [], "menu": False}), ["pane"]),
    (changed(fields="abd"), ["fields"]),
])
def test_context_moves_names_each_part_that_moved(after, moved):
    assert context_moves(CTX, after) == moved


@pytest.mark.parametrize("before,after", [({"error": "x"}, CTX), (CTX, None), ([], CTX)])
def test_an_unreadable_context_says_nothing(before, after):
    assert context_moves(before, after) is None


def test_a_press_that_moved_nothing_says_unchanged_and_presses_once(monkeypatch):
    web, page, calls = stub(monkeypatch, [CTX], model={"acted": "Clicked"})
    result = web._op_press("Btn", 0)
    assert result["unchanged"] is True and result["note"] == UNCHANGED_NOTE and "changed" not in result
    assert calls.count("model:press") == 1 and page.events == []  # no retry, no click after the model


def test_a_press_that_opened_a_dialog_says_what_moved(monkeypatch):
    web, page, calls = stub(monkeypatch, [CTX, changed(forms=["CustTable", "Dlg"], dialog="dialog:Dlg")],
                            model={"acted": "Clicked"})
    result = web._op_press("Btn", 0)
    assert result["changed"] == ["form", "dialog"] and "unchanged" not in result


@pytest.mark.parametrize("state,moved", [
    ({"new_messages": [{"severity": "info", "text": "Done"}]}, ["messages"]),
    ({"browser_dialogs_accepted": ["alert: hi"]}, ["browser_dialog"]),
])
def test_messages_and_browser_dialogs_count_as_moves(monkeypatch, state, moved):
    web, page, calls = stub(monkeypatch, [CTX], model={"acted": "Clicked"}, state=state)
    assert web._op_press("Btn", 0)["changed"] == moved


def test_a_new_address_counts_as_a_move(monkeypatch):
    web, page, calls = stub(monkeypatch, [CTX], model=None)
    real = page.click
    page.click = lambda x, y: (real(x, y), setattr(page, "address", "/?mi=SalesTable"))
    assert web._op_press("Btn", 0)["changed"] == ["address"]


def test_nothing_is_claimed_while_d365_is_still_busy_or_the_page_unreadable(monkeypatch):
    web, page, calls = stub(monkeypatch, [CTX], model={"acted": "Clicked"}, state={"idle": False})
    result = web._op_press("Btn", 0)
    assert "unchanged" not in result and "changed" not in result
    web, page, calls = stub(monkeypatch, [None], model={"acted": "Clicked"})
    result = web._op_press("Btn", 0)
    assert "unchanged" not in result and "changed" not in result


TARGET = {"x": 3, "y": 4, "grid": "Grid", "row": 1, "key": "3", "row_signature": "US-002"}
BEFORE = {"grid": "Grid", "row": 0, "key": "2", "values": ["US-001"], "row_signature": "US-001"}
ACTIVE = {"grid": "Grid", "row": 1, "key": "3", "values": ["US-002", "Contoso"], "row_signature": "US-002"}


def test_select_row_reports_the_verified_record_even_if_the_page_comparison_missed_it(monkeypatch):
    web, page, _ = stub(monkeypatch, [CTX], active=ACTIVE, active_before=BEFORE,
                        target=TARGET, state={"caption": "US-002"})
    result = web._op_select_row("Grid", 1, None)
    assert result["selected"] == {"grid": "Grid", "row": 1}
    assert result["active"] == {"grid": "Grid", "row": 1, "key": "3", "values": ["US-002", "Contoso"],
                                "caption": "US-002"}
    assert result["ok"] is True and result["selection_verified"] is True
    assert result["changed"] == ["record"] and "unchanged" not in result
    assert page.events == [("click", 3, 4)]


def test_select_row_reports_a_different_record_even_at_the_same_rendered_position(monkeypatch):
    active = dict(BEFORE, key=TARGET["key"])
    web, _, _ = stub(monkeypatch, [CTX], active=active, active_before=BEFORE, target=TARGET)
    result = web._op_select_row("Grid", 1, None)
    assert result["active_differs"] is True and result["selection_verified"] is False
    assert result["ok"] is False


def test_select_row_on_the_already_active_recid_says_so(monkeypatch):
    active = {"grid": "Grid", "key": "3", "recid": "5637144576"}
    web, _, _ = stub(monkeypatch, [CTX], active=active, target=dict(TARGET, recid=active["recid"]))
    result = web._op_select_row("Grid", 1, None)
    assert result["selection_verified"] is True
    assert result["unchanged"] is True and "already the active record" in result["note"]


@pytest.mark.parametrize("active", [{"grid": "Grid", "unknown": True}, {"grid": "Grid", "key": "3"},
                                    dict(ACTIVE, form="DifferentForm"), BEFORE])
def test_scenario_stops_before_post_when_the_active_record_is_unverified(monkeypatch, active):
    web, page, _ = stub(monkeypatch, [CTX], active=active, active_before=BEFORE, target=TARGET)
    monkeypatch.setattr(web, "_op_press", lambda *args: pytest.fail("Post was dispatched"))
    result = web._op_scenario([{"op": "select_row", "grid": "Grid", "row": 1},
                               {"op": "press", "name": "Post"}], None, False)
    assert result["ok"] is False and len(result["steps"]) == 1
    assert result["steps"][0]["error"] == "row_unverified"
    assert result["steps"][0]["selection_verified"] is False
    assert result["steps"][0]["details"]["selected"] == {"grid": "Grid", "row": 1}
    assert page.events == [("click", 3, 4)]


@pytest.mark.parametrize("state", [{"idle": False}, {"ok": False},
                                   {"new_messages": [{"severity": "warning", "text": "Row rejected"}]}])
def test_select_row_does_not_confirm_while_busy_or_rejected(monkeypatch, state):
    web, _, _ = stub(monkeypatch, [CTX], active=ACTIVE, active_before=BEFORE, target=TARGET, state=state)
    result = web._op_select_row("Grid", 1, None)
    assert result["ok"] is False and result["selection_verified"] is False


@pytest.mark.parametrize("code", ["covered", "row_changed"])
def test_select_row_refuses_an_unsafe_target_without_clicking(monkeypatch, code):
    web, page, _ = stub(monkeypatch, [CTX], target={"error": code, "grid": "Grid", "row": 1})
    with pytest.raises(D365WebError) as error:
        web._op_select_row("Grid", 1, None)
    assert error.value.code == code
    assert page.events == []


def test_the_scenario_transcript_carries_unchanged(monkeypatch):
    web, page, calls = stub(monkeypatch, [CTX], model={"acted": "Clicked"},
                            state={"scope": "form", "form": "CustTable"})
    result = web._op_scenario([{"op": "press", "name": "Btn"}], None, True)
    assert result["steps"][0]["unchanged"] is True and result["steps"][0]["pressed"] == "Btn"

SYS_NEW, SYS_SAVE = "SystemDefinedNewButton", "SystemDefinedSaveButton"
KEY = {"grid": "Grid", "match": {"Aisle": "007"}}
COLUMNS = [{"name": "Aisle", "label": "Aisle"}, {"name": "Name", "label": "Name"}]


def edit_snapshot(*, tracking="draft", count=2, dirty=True, form="CustTable"):
    return {"scope": "form", "form": form, "form_id": "edit", "dirty": dirty, "grids": [
        {"grid": "Grid", "grid_id": "grid", "count": count, "tracking": tracking, "has_next": False,
         "columns": COLUMNS, "values": ["007", "Expected"], "editable": {"Name": "Expected"},
         "recid": "42"},
    ]}


def record_client(monkeypatch, snapshots, *, reply=None):
    web, page, calls = stub(monkeypatch, [CTX], state=reply or {"scope": "form", "form": "CustTable"},
                            record_actions=snapshots)
    page.address = "https://example.test/?cmp=usmf&mi=CustTable"
    monkeypatch.setattr(web, "_locate", lambda name, *args: {"control": name, "x": 1, "y": 2})
    return web, page, calls


def test_new_tracks_the_added_row_at_the_same_position(monkeypatch):
    web, page, _ = record_client(monkeypatch, [edit_snapshot(tracking="old", count=1, dirty=False),
                                              edit_snapshot(dirty=False)])
    result = web._op_press(SYS_NEW, 0)
    assert result["ok"] and result["changed"] == ["record"] and "unchanged" not in result
    assert result["record_action"] == {"action": "new", "effect": "row_added", "verified": True,
                                       "grid": "Grid", "tracking": "draft"}
    assert page.events == [("click", 1, 2)]



@pytest.mark.parametrize("fault", ["", "existing_record", "lost_tracking", "changed_route", "warning"])
def test_new_verifies_the_draft_in_same_form_details(monkeypatch, fault):
    before = {**edit_snapshot(tracking="existing"), "details": {
        "form": "CustTable", "id": "edit", "panel_id": "detail", "grid_id": "grid",
        "list_active": True, "tracking": "existing",
    }}
    target = {**before["details"], "active": True, "list_active": False, "draft": fault != "existing_record",
              "tracking": "existing" if fault == "lost_tracking" else "draft"}
    if fault == "changed_route":
        target["panel_id"] = "different"
    after = {**before, "grids": [], "details": target}
    reply = {"scope": "form", "form": "CustTable", "caption": "-",
             "new_messages": [{"severity": "warning", "text": "Blocked"}] if fault == "warning" else []}
    web, page, _ = record_client(monkeypatch, [before, after], reply=reply)
    state = web._op_press(SYS_NEW, 0)
    assert state["record_action"]["verified"] is (not fault)
    if not fault:
        assert state["record_action"]["effect"] == "editor_opened"
    assert page.events == [("click", 1, 2)]


def test_after_press_scenario_sees_action_center_error(monkeypatch):
    web, page, _ = stub(monkeypatch, [CTX], state={"scope": "form", "form": "DefaultDashboard", "messages": []})
    inner = web._js
    notice = {"severity": "error", "text": "A voucher is not available for reimbursement"}

    def js(op, *args):
        if op == "pressScope":
            return "dialog"
        if op == "pressScopeClosed":
            return True
        if op == "actionCenterMessages":
            old = {"id": "1", "severity": "warning", "text": "Previous warning"}
            return [old, {**notice, "id": "2"}] if page.events else [old]
        if op == "labels":
            return {}
        return inner(op, *args)

    monkeypatch.setattr(web, "_js", js)
    result = web._op_scenario([{"op": "press", "name": "Ok", "expect": {
        "no_errors": True, "message": "not available for reimbursement"}}, {"op": "press", "name": "Next"}],
        None, True)
    assert len(result["steps"]) == 1 and not result["ok"]
    assert "no_errors" in result["steps"][0]["mismatch"][0]
    assert result["steps"][0]["messages"] == ["error: " + notice["text"]]
    assert page.events == [("click", 1, 2)]


@pytest.mark.parametrize("resolved", [True, False])
def test_grid_checkbox_reads_the_original_record_after_a_resort(monkeypatch, resolved):
    web, _, _ = stub(monkeypatch, [CTX])
    binding = {"recid": "43", "tracking": "old", "grid_id": "grid", "form_id": "form"}
    original = {"check": True, "in_row": True, "control": "MarkTrans", "row_binding": binding, "x": 1, "y": 2}
    other = {"control": "MarkTrans", "check_state": True, "value": "Yes", "row_binding": {"recid": "44"}}

    def js(op, *args):
        if op == "locate":
            return other
        assert op == "gridCheckboxRead" and args == (binding, "MarkTrans")
        return {**other, "row_binding": binding} if resolved else None

    monkeypatch.setattr(web, "_js", js)
    result = web._readback("MarkTrans", "MarkTrans", (0, False), original, "Yes", "input", False, None, readable=True)
    if resolved:
        assert result["now"] == "Yes" and not result.get("differs")
    else:
        assert result["unverified"] and "now" not in result

@pytest.mark.parametrize("count,severity,draft,paged,ok,reason", [
    (2, "warning", True, False, True, None),
    (1, "warning", True, False, False, "validation"),
    (2, "warning", False, False, False, "validation"),
    (2, "error", True, False, False, "validation"),
    (2, None, True, True, True, None),
    (2, None, False, True, False, "new_row_unverified"),
])
def test_new_requires_draft_evidence_after_a_warning_or_with_more_pages(
        monkeypatch, count, severity, draft, paged, ok, reason):
    messages = [{"severity": severity, "text": "Invalid"}] if severity else []
    prior = edit_snapshot(count=1, tracking="old")
    added = edit_snapshot(count=count)
    prior["grids"][0]["has_next"] = paged
    added["grids"][0].update(draft=draft, has_next=paged)
    web, page, _ = record_client(monkeypatch, [prior, added, added],
                                 reply={"form": "CustTable", "scope": "form", "new_messages": messages})
    result = web._op_press(SYS_NEW, 0)
    assert result["ok"] is ok and result["record_action"].get("reason") == reason
    assert result["new_messages"] == messages
    assert page.events == [("click", 1, 2)]



@pytest.mark.parametrize("was_loaded,verified", [(False, True), (True, False)])
def test_new_accepts_a_new_draft_inserted_in_a_full_page(monkeypatch, was_loaded, verified):
    before = edit_snapshot(tracking="old", dirty=False)
    after = edit_snapshot(dirty=True)
    before["grids"][0].update(has_next=True, loaded=["old", "draft" if was_loaded else "last"])
    after["grids"][0].update(has_next=True, draft=True, loaded=["old", "draft"])
    web, _, _ = record_client(monkeypatch, [before, after])
    assert web._op_press(SYS_NEW, 0)["record_action"]["verified"] is verified

def test_unverified_new_stops_before_a_dependent_press(monkeypatch):
    web, page, _ = record_client(monkeypatch, [edit_snapshot(tracking="old"), edit_snapshot()])
    result = web._op_scenario([{"op": "press", "name": SYS_NEW}, {"op": "press", "name": "Delete"}],
                              None, False)
    assert not result["ok"] and len(result["steps"]) == 1
    assert result["steps"][0]["error"] == "new_unverified"
    assert page.events == [("click", 1, 2)]


@pytest.mark.parametrize("dirty,reply,reason", [
    (True, {}, "unsaved"),
    (False, {"new_messages": [{"severity": "warning", "text": "Save rejected"}]}, "validation"),
    (None, {}, "save_unconfirmed"),
    (False, {"browser_dialogs_dismissed": ["confirm: overwrite?"]}, "dialog"),
])
def test_save_without_persistence_evidence_stops_the_recipe(monkeypatch, dirty, reply, reason):
    web, page, _ = record_client(monkeypatch, [edit_snapshot(), edit_snapshot(dirty=dirty)], reply=reply)
    monkeypatch.setattr(web, "_op_open", lambda *args: pytest.fail("Unexpected navigation"))
    result = web._op_scenario([{"op": "press", "name": SYS_SAVE}, {"op": "press", "name": "Delete"}],
                              None, False)
    step = result["steps"][0]
    assert not result["ok"] and len(result["steps"]) == 1 and step["error"] == "save_unverified"
    assert step["stop_reason"] == reason and step["record_action"]["verified"] is False
    assert page.events == [("click", 1, 2)]


@pytest.mark.parametrize("dirty,reply,allow,continues,effect,reason", [
    (False, {}, False, True, "accepted", "fresh_read_required"),
    (None, {}, True, True, "unknown", "save_unconfirmed"),
    (True, {}, True, True, "unknown", "unsaved"),
    (False, {"new_messages": [{"severity": "warning", "text": "Save rejected"}]},
     True, False, "unknown", "validation"),
    (False, {"browser_dialogs_dismissed": ["confirm: overwrite?"]}, True, False, "unknown", "dialog"),
    (None, {"idle": False}, True, False, "unknown", "busy"),
])
def test_save_continuation_preserves_persistence_evidence(monkeypatch, dirty, reply, allow, continues, effect, reason):
    web, page, _ = record_client(monkeypatch, [edit_snapshot(), edit_snapshot(dirty=dirty)], reply=reply)
    monkeypatch.setattr(web, "_op_open", lambda *args: pytest.fail("Unexpected navigation"))
    result = web._op_scenario([{"op": "press", "name": SYS_SAVE, "allow_unverified": allow},
                               {"op": "press", "name": "Refresh"}], None, False)
    step = result["steps"][0]
    assert step["record_action"] == {"action": "save", "effect": effect, "verified": False, "reason": reason}
    assert result["ok"] is continues
    assert WebClient._observed_outcome(step) == ("unverified" if continues else "failed")
    assert len(page.events) == len(result["steps"]) == (2 if continues else 1)



@pytest.mark.parametrize("mode,refreshed", [
    ("no_changes", True), ("verified_save", False), ("pending_edits", False), ("other_dirty_source", False),
    ("refresh_prompt", False), ("form_changed", False), ("matched_buffer", True), ("matched_but_child_dirty", False),
])
def test_directive_reconciles_only_verified_or_save_generated_dirty_state(monkeypatch, mode, refreshed):
    form = "WHSLocDirTable"
    before = edit_snapshot(form=form, dirty=mode in ("verified_save", "pending_edits", "matched_buffer", "matched_but_child_dirty"))
    after = {**edit_snapshot(form=form), "dirty_sources": [form, "Line"] if mode in ("other_dirty_source", "matched_but_child_dirty") else [form]}
    state = {"scope": "form", "form": form, "unsaved": [form]}
    action = {"action": "save", "effect": "unknown", "verified": False, "reason": "unsaved"}
    if mode in ("verified_save", "matched_buffer", "matched_but_child_dirty"):
        action = {"action": "save", "effect": "accepted", "verified": True, "form_dirty": True}
    web, _, _ = record_client(monkeypatch, [before, after])
    calls = []
    refreshed_state = {"scope": "dialog", "form": "SysBoxForm"} if mode == "refresh_prompt" else {
        "scope": "form", "form": form,
    }
    monkeypatch.setattr(web, "_js", lambda *args: {**after, "form_id": "other"} if mode == "form_changed" else after)
    monkeypatch.setattr(web, "_op_press", lambda *args: calls.append(args) or refreshed_state)
    result = web._settle_directive_save(state, action, before, after, "",
                                        checked=mode in ("matched_buffer", "matched_but_child_dirty"))
    assert (action.get("refreshed") is True) is refreshed
    assert calls == ([("SystemDefinedRefreshButton", 0)] if refreshed or mode == "refresh_prompt" else [])
    if refreshed:
        assert not result.get("unsaved") and action["effect"] == "accepted"
    elif mode == "refresh_prompt":
        assert result["scope"] == "dialog" and not action["verified"]
    else:
        assert result["unsaved"] == [form]
        if mode == "verified_save":
            assert action["verified"] and action["form_dirty"]


@pytest.mark.parametrize("fault", ["", "unpersisted", "different_row", "dirty_child", "edited_header",
                                   "failed_readback", "validation", "missing_identity"])
def test_plain_save_independently_checks_new_directive_and_keeps_the_dirty_form(monkeypatch, fault):
    form, grid = "WHSLocDirTable", "LocationDirectivesGrid"
    name, work_type = "WHSLocDirTable_LocDirNameDetails", "WHSLocDirTable_WorkType"
    before = {**edit_snapshot(form=form), "dirty_sources": [form]}
    saved = {**edit_snapshot(form=form), "dirty_sources": [form]}
    before["grids"][0].update(grid=grid, draft=fault != "edited_header", recid=None)
    saved["grids"][0].update(grid=grid, recid=None if fault == "unpersisted" else "42")
    if fault == "different_row":
        saved["grids"][0]["tracking"] = "other"
    if fault == "dirty_child":
        before["dirty_sources"].append("WHSLocDirLine")
    reply = {"scope": "form", "form": form, "unsaved": [form]}
    if fault == "validation":
        reply["new_messages"] = [{"severity": "warning", "text": "Location is required"}]
    web, page, _ = record_client(monkeypatch, [before, saved, saved], reply=reply)
    page.address = "https://example.test/?cmp=usmf&mi=WHSLocDirTable"
    js = web._js
    checks = []

    def snapshots(op, *args):
        if op == "directiveRecords":
            return {"active": "42", "tracking": saved["grids"][0]["tracking"], "records": {"42": {"WorkType": "Put"}}}
        if op == "saveDetails":
            return {"form_id": "edit", "route": {"grid": grid}, "source": form,
                    "values": {name: "" if fault == "missing_identity" else "BK Test", work_type: "Put"}}
        if op == "saveView":
            return {"form_id": "edit", "values": {"WorkTransType": "Inventory movement"}}
        return js(op, *args)

    def verify(state, address, form_name, wanted, header, *, isolated):
        assert isolated and page.events == [("click", 1, 2)]
        checks.append((address, form_name, wanted, header["values"]))
        return state, "persisted_details_unverified" if fault == "failed_readback" else "persisted_buffer_mismatch"

    monkeypatch.setattr(web, "_js", snapshots)
    monkeypatch.setattr(web, "_verify_saved_details", verify)
    result = web._op_press(SYS_SAVE, 0)
    assert result["ok"] is (fault == "")
    assert result["unsaved"] == [form] and page.events == [("click", 1, 2)]
    action = result["record_action"]
    if fault in ("", "failed_readback"):
        assert checks == [(("WHSLocDirTable", "usmf"), form,
                           {"match": {name: "BK Test"}, "fields": [work_type],
                            "_view": {"WorkTransType": "Inventory movement"}, "_directive": snapshots("directiveRecords")},
                           {name: "BK Test", work_type: "Put"})]
    else:
        assert checks == []
    if fault == "":
        assert action == {"action": "save", "effect": "accepted", "verified": True, "form_dirty": True,
                          "verification_issue": "persisted_buffer_mismatch"}
    elif fault == "failed_readback":
        assert action.get("verification_issue") == "persisted_details_unverified"
    else:
        assert not action["verified"]


def test_save_only_opt_out_does_not_press_other_buttons(monkeypatch):
    web, page, _ = record_client(monkeypatch, [])
    with pytest.raises(D365WebError, match="only be used on the system Save button"):
        web._op_press(SYS_NEW, 0, allow_unverified=True)
    assert page.events == []



@pytest.mark.parametrize("mode,aging", [("insert", "11/30/2026"), ("existing", ""), ("lost_row", ""), ("named_field", "")])
def test_save_compares_defaults_from_a_new_persisted_draft(monkeypatch, mode, aging):
    before, after = edit_snapshot(), edit_snapshot(dirty=False)
    columns = [*COLUMNS, {"name": "AgingDate"}]
    before["grids"][0].update(draft=mode != "existing", recid=None, columns=columns,
                              values=["007", "Expected", ""], editable={"Name": "Expected", "AgingDate": ""})
    after["grids"][0].update(recid=None if mode == "lost_row" else "250",
                             columns=columns, values=["007", "Expected", "11/30/2026"])
    web, _, _ = record_client(monkeypatch, [before, after])

    def fresh(state, address, form, verify, expected):
        assert expected == {"Name": "Expected", "AgingDate": aging, "Aisle": "007"}
        return state, None

    monkeypatch.setattr(web, "_verify_saved_record", fresh)
    verify = {**KEY, "fields": ["Name", "AgingDate"]} if mode == "named_field" else KEY
    assert web._op_press(SYS_SAVE, 0, verify)["record_action"]["verified"]


@pytest.mark.parametrize("mode", ["yes", "no", "wrong_dialog", "failed_readback", "unsupported"])
def test_foreground_press_proves_batch_is_off_before_ok(monkeypatch, mode):
    web, _, _ = stub(monkeypatch, [CTX])
    actions = []
    view = {"id": "dialog", "form": "Run", "field": "Fld2_1", "value": "No" if mode == "no" else "Yes"}
    snapshots = iter([None if mode == "unsupported" else {**view, "tab": "TabPg_1"}, view, {
        **view, "id": "other" if mode == "wrong_dialog" else "dialog",
        "value": "Yes" if mode == "failed_readback" else "No",
    }])
    monkeypatch.setattr(web, "_locate", lambda *a: {"control": "OkButton", "enabled": True})
    monkeypatch.setattr(web, "_js", lambda *a: next(snapshots))
    monkeypatch.setattr(web, "_op_press", lambda name, nth: actions.append(name) or {})
    monkeypatch.setattr(web, "_op_set", lambda values: actions.append(values) or {})
    if mode in ("yes", "no"):
        result = web._dispatch("press", {"name": "Ok", "foreground": True})
        assert result["foreground"] and actions[-1] == "Ok" and actions[0] == "TabPg_1"
        assert ([("Fld2_1", "No")] in actions) is (mode == "yes")
    else:
        with pytest.raises(D365WebError):
            web._dispatch("press", {"name": "Ok", "foreground": True})
        assert "Ok" not in actions

def test_save_refuses_a_key_that_differs_only_by_leading_zeroes(monkeypatch):
    web, page, _ = record_client(monkeypatch, [edit_snapshot()])
    with pytest.raises(D365WebError, match="active edited row") as error:
        web._op_press(SYS_SAVE, 0, {"grid": "Grid", "match": {"Aisle": "7"}})
    assert error.value.code == "conflict" and error.value.details["reason"] == "active_key_mismatch"
    assert page.events == []


@pytest.mark.parametrize("rows,selected,reason", [
    (["007", "008"], True, None),
    (["007", "007"], True, "persisted_key_unverified"),
    (["008", "009"], True, "persisted_key_unverified"),
    (["007"], True, "fresh_read_incomplete"),
    (["007", "008"], False, "saved_selection_unverified"),
    (["007", "008"], True, "persisted_values_unverified"),
])
def test_save_reopens_and_verifies_one_business_key_before_continuing(monkeypatch, rows, selected, reason):
    # The InventTestInstrument form exposes the edited cell but reports a clean form.
    web, page, _ = record_client(monkeypatch, [edit_snapshot(dirty=False), edit_snapshot(dirty=False),
                                              edit_snapshot(dirty=False, tracking="reloaded")])
    order = []

    def fresh_open(menu, company, kind):
        assert page.events == [("click", 1, 2)]
        order.append(("open", menu, company, kind))
        return {"scope": "form", "form": "CustTable"}

    def scan(grid):
        order.append(("scan", grid))
        return {"complete": True, "columns": COLUMNS, "rows": [
            {"key": str(i), "values": [value, "Old" if reason == "persisted_values_unverified" else "Expected"]}
            for i, value in enumerate(rows, 2)
        ]}

    def select(grid, row, match):
        order.append(("select", grid, row, match))
        return {"scope": "form", "form": "CustTable", "selection_verified": selected,
                "active": {"values": ["007", "Expected"], "recid": "42"}}

    monkeypatch.setattr(web, "_op_open", fresh_open)
    monkeypatch.setattr(web, "_scan_grid", scan)
    monkeypatch.setattr(web, "_op_select_row", select)
    result = web._op_scenario([{"op": "press", "name": SYS_SAVE, "verify_save": KEY},
                               {"op": "press", "name": "Delete"}], None, False)
    assert result["ok"] is (reason is None)
    assert result["steps"][0]["record_action"]["verified"] is (reason is None)
    assert order[:2] == [("open", "CustTable", "usmf", None), ("scan", "Grid")]
    if reason is None:
        assert order[2] == ("select", "Grid", 0, KEY["match"])
        assert len(result["steps"]) == 2 and len(page.events) == 2
    else:
        assert len(result["steps"]) == 1 and result["steps"][0]["stop_reason"] == reason
        assert page.events == [("click", 1, 2)]


@pytest.mark.parametrize("fields,verified", [(["Name"], True), (None, False), (["Missing"], False)])
def test_grid_save_can_verify_only_requested_fields(monkeypatch, fields, verified):
    before = edit_snapshot()
    grid = before["grids"][0]
    grid["editable"]["DefaultDate"] = ""
    web, page, _ = record_client(monkeypatch, [before, edit_snapshot(dirty=False)])

    def fresh_read(state, address, form, verify, expected):
        fresh_columns = [*COLUMNS, {"name": "DefaultDate"}]
        fresh_values = ["007", "Expected", "11/30/2026"]
        issue = None if web._business_key_matches(fresh_columns, fresh_values, expected) else "persisted_values_unverified"
        return state, issue

    monkeypatch.setattr(web, "_verify_saved_record", fresh_read)
    verify = KEY if fields is None else {**KEY, "fields": fields}
    if fields == ["Missing"]:
        with pytest.raises(D365WebError, match="Save was not pressed"):
            web._op_press(SYS_SAVE, 0, verify)
        assert page.events == []
    else:
        action = web._op_press(SYS_SAVE, 0, verify)["record_action"]
        assert action["verified"] is verified
        assert page.events == [("click", 1, 2)]


@pytest.mark.parametrize("fault,reason", [
    ("", None), ("mismatch", "active_key_mismatch"), ("missing", "saved_parent_unverified"),
    ("changed", "saved_parent_changed"),
])
def test_grid_save_reselects_parent_before_verifying_child(monkeypatch, fault, reason):
    header = edit_snapshot()
    header["grids"][0].update(grid="Header", values=["007", "Parent"])
    other_header = edit_snapshot()
    other_header["grids"][0].update(grid="Header", values=["008", "Other"])
    web, page, _ = record_client(monkeypatch, [
        edit_snapshot(), other_header if fault == "mismatch" else header,
        edit_snapshot(dirty=False), other_header if fault == "changed" else header,
    ])
    fresh_reads = []
    monkeypatch.setattr(web, "_op_open", lambda *args: {"form": "CustTable", "scope": "form"})

    def verify_grid(state, form, grid, match, expected):
        fresh_reads.append((grid, match, expected))
        return state, "persisted_key_unverified" if fault == "missing" and grid == "Header" else None

    monkeypatch.setattr(web, "_verify_saved_grid", verify_grid)
    parent = {"grid": "Header", "match": {"Aisle": "007"}}
    verify = {**KEY, "parent": parent, "fields": ["Name"]}
    if fault == "mismatch":
        with pytest.raises(D365WebError, match="parent row") as caught:
            web._op_press(SYS_SAVE, 0, verify)
        assert caught.value.details["reason"] == reason and page.events == [] and fresh_reads == []
        return
    result = web._op_press(SYS_SAVE, 0, verify)
    assert result["record_action"].get("reason") == reason
    assert fresh_reads[0] == ("Header", {"Aisle": "007"}, {"Aisle": "007"})
    assert fresh_reads[1:] == ([] if fault == "missing" else [
        ("Grid", {"Aisle": "007"}, {"Aisle": "007", "Name": "Expected"}),
    ])


@pytest.mark.parametrize("mode,issue", [
    ("paged", None), ("paged", "persisted_values_unverified"),
    ("dirty", None), ("dirty", "persisted_values_unverified"),
    ("dirty", "fresh_tab_cleanup_failed"), ("dirty_without_fields", None), ("warning", None),
])
def test_grid_save_isolates_paged_and_dirty_readback(monkeypatch, mode, issue):
    is_dirty = mode.startswith("dirty")
    before = edit_snapshot()
    before["grids"][0]["has_next"] = mode == "paged"
    after = edit_snapshot(dirty=is_dirty)
    reply = {"scope": "form", "form": "CustTable", "fields": {"Filter": "user filter"}}
    if is_dirty:
        reply["unsaved"] = ["CustTable"]
    if mode == "warning":
        reply["new_messages"] = [{"severity": "warning", "text": "Save rejected"}]
    web, page, _ = record_client(monkeypatch, [before, after], reply=reply)
    web.page = page
    verification_tab = Page()
    events = []

    def new_page():
        events.append("new")
        return verification_tab

    def close_page(tab):
        assert tab is verification_tab and web.page is page
        events.append("close")
        if issue == "fresh_tab_cleanup_failed":
            raise BrowserError("cdp_error", "could not close")

    def fresh_read(state, address, form, verify, expected):
        assert web.page is verification_tab and expected == {"Aisle": "007", "Name": "Expected"}
        events.append("read")
        return {"fields": {"Filter": "verification key"}}, None if issue == "fresh_tab_cleanup_failed" else issue

    web.browser = SimpleNamespace(new_page=new_page, close_page=close_page)
    monkeypatch.setattr(web, "_verify_saved_record", fresh_read)
    verify = KEY if mode == "dirty_without_fields" else {**KEY, "fields": ["Name"]}
    result = web._op_press(SYS_SAVE, 0, verify)
    assert result["fields"] == {"Filter": "user filter"} and web.page is page
    action = result["record_action"]
    if mode in ("dirty_without_fields", "warning"):
        assert not result["ok"] and events == []
        assert action["reason"] == ("unsaved" if is_dirty else "validation")
        return
    assert events == ["new", "read", "close"]
    assert result["ok"] is (issue is None) and action["verified"] is (issue is None)
    if is_dirty:
        assert result["unsaved"] == ["CustTable"]
        if issue:
            assert action["reason"] == "unsaved" and action["verification_issue"] == issue
        else:
            assert action["form_dirty"] is True
    elif issue:
        assert action["reason"] == issue

@pytest.mark.parametrize("fault,issue", [
    ("", None),
    ("pending", "fresh_read_incomplete"),
    ("duplicate", "persisted_key_unverified"),
    ("wrong_record", "saved_selection_unverified"),
    ("stale_value", "persisted_values_unverified"),
])
def test_paged_save_reads_unique_bound_key_and_verifies_visible_record(monkeypatch, fault, issue):
    web, _, _ = record_client(monkeypatch, [edit_snapshot(dirty=False)])
    scope = {"form_id": "edit", "grid_id": "grid"}
    values = [["007"], ["007" if fault == "duplicate" else "008"]]
    next_page = {**scope, "more": True, "count": 1}
    final_page = next_page if fault == "pending" else {**scope, "values": values}
    reads = iter([next_page, final_page, {"recid": "42", "scrolled": True}])
    js = web._js
    monkeypatch.setattr(web, "_js", lambda op, *a: next(reads) if op == "gridKeyRead" else js(op, *a))
    loaded = []
    monkeypatch.setattr("boring_pondnt.d365web_client.d365web_model.load_all_pages",
                        lambda js, grid, wait, cap, within, form: loaded.append((grid, form, within())))
    monkeypatch.setattr(web, "_wait_idle", lambda: True)
    monkeypatch.setattr(web, "_scan_grid", lambda grid: pytest.fail("would scroll the complete grid"))
    selected = []

    def select(grid, row, match, *, required_recid):
        selected.append((grid, row, match, required_recid))
        return {"selection_verified": True, "active": {
            "recid": "43" if fault == "wrong_record" else "42",
            "values": ["007", "Old" if fault == "stale_value" else "Expected"],
        }}

    monkeypatch.setattr(web, "_op_select_row", select)
    _, result = web._verify_saved_grid({}, "CustTable", "Grid", {"Aisle": "007"}, {"Name": "Expected"})
    assert result == issue
    assert loaded == [("Grid", "CustTable", True)]
    assert selected == ([] if fault in ("pending", "duplicate") else [("Grid", 0, {"Aisle": "007"}, "42")])


def test_paged_save_uses_a_quick_filter_bound_to_the_key_and_grid(monkeypatch):
    web, _, _ = record_client(monkeypatch, [edit_snapshot(dirty=False)])
    identity = {"form_id": "edit", "grid_id": "grid"}
    reads = iter([{**identity, "more": True}, {**identity, "values": [["007"]]}, {"recid": "42"}])
    filters = []

    def js(op, *args):
        if op == "filterBinding":
            assert args == ("Aisle", "Grid")
            return {"field": "Aisle"}
        assert op == "gridKeyRead"
        return next(reads)

    def filtered(value, column):
        filters.append((value, column))
        return {"form": "CustTable", "scope": "form"}

    monkeypatch.setattr(web, "_js", js)
    monkeypatch.setattr(web, "_op_filter", filtered)
    monkeypatch.setattr("boring_pondnt.d365web_client.d365web_model.load_all_pages",
                        lambda *args: pytest.fail("the bound filter found a complete result"))
    assert web._seek_saved_key("CustTable", "Grid", {"Aisle": "007"}) == ("42", None)
    assert filters == [("007", "Aisle")]


@pytest.mark.parametrize("fault,reason", [
    ("", None),
    ("wrong_key_after_save", "details_changed_after_save"),
    ("stale_title", "persisted_details_unverified"),
    ("different_binding", "persisted_details_unverified"),
])
def test_verify_save_binds_details_key_to_readonly_navigation_grid(monkeypatch, fault, reason):
    form = "WHSRFMenuItem"
    snapshot = {**edit_snapshot(form=form, dirty=False), "grids": []}
    web, page, _ = record_client(monkeypatch, [snapshot, snapshot], reply={"scope": "form", "form": form})
    page.address = "https://example.test/?cmp=usmf&mi=WHSRFMenuItem"
    verify = {"match": {"NameDetails": "BK Move"}, "fields": ["TitleDetails"]}
    before = {"form_id": "edit", "source": "Menu", "bindings": {"NameDetails": "Name", "TitleDetails": "Title"},
              "route": {"grid": "MenuItems", "columns": ["Grid_Name"]},
              "values": {"NameDetails": "BK Move", "TitleDetails": "Expected"}}
    after = {**before, "values": {**before["values"], "NameDetails":
                                 "Other" if fault == "wrong_key_after_save" else "BK Move"}}
    fresh = {**before, "form_id": "fresh", "source": "OtherMenu" if fault == "different_binding" else "Menu",
             "values": {**before["values"], "TitleDetails": "Old" if fault == "stale_title" else "Expected"}}
    records = iter([before, after, fresh])
    js = web._js
    monkeypatch.setattr(web, "_js", lambda op, *a: next(records) if op == "saveDetails" else js(op, *a))
    monkeypatch.setattr(web, "_op_open", lambda menu, company, kind: {"scope": "form", "form": form})
    selected = []

    def read_grid(state, form, grid, match, expected):
        assert page.events == [("click", 1, 2)]
        selected.append((grid, match))
        return state, None

    monkeypatch.setattr(web, "_verify_saved_grid", read_grid)
    result = web._op_press(SYS_SAVE, 0, verify)
    assert result["ok"] is (reason is None)
    assert result["record_action"].get("reason") == reason
    assert selected == ([] if fault == "wrong_key_after_save" else [("MenuItems", {"Grid_Name": "BK Move"})])



@pytest.mark.parametrize("failure", ["", "bound_view", "dirty_view", "changed_view", "stale_saved_value"])
def test_dirty_details_save_replays_an_unbound_view_in_separate_tab(monkeypatch, failure):
    before = {**edit_snapshot(dirty=True), "grids": []}
    reply = {"form": "CustTable", "scope": "form", "unsaved": ["CustTable"]}
    web, working, _ = record_client(monkeypatch, [before, before, before], reply=reply)
    web.page = working
    fresh = Page()
    events = []
    web.browser = SimpleNamespace(new_page=lambda: fresh, close_page=lambda tab: events.append(("close", tab)))
    verify = {"match": {"NameDetails": "BK"}, "fields": ["TitleDetails"], "view": ["WorkTransType"]}
    details = {"form_id": "edit", "source": "Table", "route": {"grid": "Grid", "columns": ["Aisle"]},
               "bindings": {"NameDetails": "Key", "TitleDetails": "Title"},
               "values": {"NameDetails": "BK", "TitleDetails": "Expected"}}
    selected = False
    view_set = False
    js = web._js

    def models(op, *args):
        if op == "saveDetails":
            if web.page is working:
                return details
            assert selected
            return {**details, "form_id": "fresh",
                    "values": {"NameDetails": "BK", "TitleDetails": "Old" if failure == "stale_saved_value" else "Expected"}}
        if op == "saveView":
            assert args == (["WorkTransType"],)
            if web.page is working:
                return None if failure == "bound_view" else {
                    "form_id": "edit", "form": "CustTable", "values": {"WorkTransType": "Inventory movement"}}
            selected_view = "Inventory movement" if view_set and failure != "changed_view" else "Purchase orders"
            return {"form_id": "fresh", "form": "CustTable", "values": {"WorkTransType": selected_view}}
        return js(op, *args)

    def set_view(values):
        nonlocal view_set
        assert web.page is fresh and values == [("WorkTransType", "Inventory movement")]
        view_set = True
        return {"unsaved": ["CustTable"]} if failure == "dirty_view" else {}

    def select(state, form, grid, match, expected):
        nonlocal selected
        assert web.page is fresh and view_set and match == expected == {"Aisle": "BK"}
        selected = True
        return state, None

    monkeypatch.setattr(web, "_js", models)
    monkeypatch.setattr(web, "_op_open", lambda *args: {"scope": "form", "form": "CustTable"})
    monkeypatch.setattr(web, "_op_set", set_view)
    monkeypatch.setattr(web, "_verify_saved_grid", select)
    if failure == "bound_view":
        with pytest.raises(D365WebError, match="Save was not pressed") as caught:
            web._op_press(SYS_SAVE, 0, verify)
        assert caught.value.details["reason"] == "verify_view_unavailable"
        assert events == [] and working.events == []
        return
    result = web._op_press(SYS_SAVE, 0, verify)
    action = result["record_action"]
    assert events == [("close", fresh)] and web.page is working
    assert result["unsaved"] == ["CustTable"] and working.events == [("click", 1, 2)]
    if failure:
        assert not result["ok"] and action["reason"] == "unsaved"
        assert action["verification_issue"] == (
            "persisted_details_unverified" if failure == "stale_saved_value" else "fresh_view_unverified")
    else:
        assert result["ok"] and action["verified"] and action["form_dirty"]

def test_directive_save_rejects_a_fresh_match_with_a_different_record_id(monkeypatch):
    web, _, _ = stub(monkeypatch, [CTX])
    form = "WHSLocDirTable"
    header = {"form_id": "old", "source": form, "route": {"grid": "Grid", "columns": ["Key"]},
              "bindings": {"Name": "Key", "Type": "WorkType"}, "values": {"Name": "BK", "Type": "Put"}}
    monkeypatch.setattr(web, "_js", lambda op, *args: {"active": "old-record"} if op == "directiveRecords" else header)
    state = {"scope": "form", "form": form, "active": {"recid": "old-record"}}
    monkeypatch.setattr(web, "_verify_saved_record", lambda *_: (state, None))
    verify = {"match": {"Name": "BK"}, "fields": ["Type"], "_directive": {"active": "new-record"}}
    assert web._verify_saved_details(state, (form, "usmf"), form, verify, header) == (
        state, "persisted_record_mismatch")


def test_verify_save_refuses_unbound_details_without_pressing(monkeypatch):
    web, page, _ = record_client(monkeypatch, [edit_snapshot(dirty=False)])
    with pytest.raises(D365WebError) as error:
        web._op_press(SYS_SAVE, 0, {"match": {"NameDetails": "BK Move"}, "fields": ["TitleDetails"]})
    assert error.value.details["reason"] == "details_key_unverified"
    assert page.events == []


@pytest.mark.parametrize("still_covered", [False, True])
def test_press_moves_once_and_rechecks_the_hover_covered_target(monkeypatch, still_covered):
    web, page, _ = stub(monkeypatch, [CTX])
    scope = {"scope": "form", "form": "VendTable"}
    button = {"control": "FixtureSave", "scope": "form", "role": "CommandButton", "x": 3, "y": 4}
    tip = {"by": "qtip", "tip": "qtip-2", "text": "Contacts", "hover_tip": True}
    covered = dict(button, covered=tip)
    locate_calls = []

    def js(op, *args):
        if op == "scope":
            return scope
        if op == "restPoint":
            return {"x": 10, "y": 11}
        if op == "locate":
            assert page.events == [("move", 10, 11)]
            locate_calls.append(args)
            return covered if still_covered else button
        pytest.fail(f"Unexpected hover recovery action {op}")

    monkeypatch.setattr(web, "_js", js)
    monkeypatch.setattr(web, "_wait_idle", lambda timeout=None: True)
    if still_covered:
        with pytest.raises(D365WebError, match="covered") as error:
            web._uncover("FixtureSave", 0, "any", covered)
        assert error.value.status == "refused"
    else:
        assert web._uncover("FixtureSave", 0, "any", covered) == button
    assert locate_calls == [("FixtureSave", 0, "any", False)]
    assert page.events == [("move", 10, 11)]

BACK = "SystemDefinedCloseButton"
CHILD = {"id": "child", "form": "ProductVariants", "scope": "form"}
PARENT = {"id": "parent", "form": "ReleasedProducts", "scope": "form"}


def close_client(monkeypatch, observed, reply, *, parent=PARENT):
    web, page, calls = stub(monkeypatch, [CTX], model={"acted": "Clicked"}, state=reply)
    control = {"control": BACK, "close_owner": "child", "enabled": True, "x": 3, "y": 4}
    monkeypatch.setattr(web, "_locate", lambda *a: dict(control))
    inner = web._js

    def js(op, *args):
        if op == "navigation":
            if not args:
                return {"front": CHILD, "parent": parent, "root": parent is None}
            assert args == ("child",) and page.events == [("click", 3, 4)]
            return observed
        return inner(op, *args)

    monkeypatch.setattr(web, "_js", js)
    return web, page, calls


@pytest.mark.parametrize("parent,returned", [
    (PARENT, PARENT), (None, {"id": "home", "form": "DefaultDashboard", "scope": "form"}),
])
def test_back_verifies_the_original_instance_is_gone_and_parent_is_foreground(monkeypatch, parent, returned):
    web, page, calls = close_client(monkeypatch, {"front": returned, "old_visible": False}, returned, parent=parent)
    result = web._op_press(BACK, 0)
    assert result["close_verified"] is True and result["closed_form"] == "ProductVariants"
    assert result["via"] == "input" and result["changed"] == ["form"]
    assert "model:press" not in calls and page.events == [("click", 3, 4)]



def test_back_verifies_return_to_list_inside_same_form(monkeypatch):
    reply = {"scope": CHILD["scope"], "form": CHILD["form"]}
    route = {"id": CHILD["id"], "form": CHILD["form"], "grid_id": "grid", "panel_id": "detail"}
    web, page, _ = close_client(monkeypatch, {"front": CHILD, "old_visible": True,
                                            "details": {**route, "list_active": True}}, reply)
    inner = web._js

    def js(op, *args):
        result = inner(op, *args)
        if op == "navigation" and not args:
            return {**result, "details": {**route, "active": True}}
        return result

    monkeypatch.setattr(web, "_js", js)
    result = web._op_press(BACK, 0)
    assert result["close_verified"] and result["returned_to_list"] and result["changed"] == ["pane"]
    assert "closed_form" not in result and page.events == [("click", 3, 4)]

@pytest.mark.parametrize("actual,old_visible,error_code", [
    (CHILD, True, "close_unverified"),
    (dict(PARENT, id="replacement"), False, "close_unverified"),
    (PARENT, True, "close_unverified"),
    ({"id": "question", "form": "SysBoxForm", "scope": "dialog"}, True, "close_interrupted"),
])
def test_a_stalled_or_interrupted_back_stops_before_the_next_scenario_action(monkeypatch, actual, old_visible, error_code):
    reply = dict(actual, dialog_text="Save changes?", buttons=["Yes","No","Cancel"])
    web, page, _ = close_client(monkeypatch, {"front": actual, "old_visible": old_visible}, reply)
    monkeypatch.setattr(web, "_op_open", lambda *a: pytest.fail("navigation followed unverified Back"))
    result = web._op_scenario([{"op": "press", "name": BACK}, {"op": "open", "menu_item": "Other"}], None, False)
    assert not result["ok"] and len(result["steps"]) == 1
    step = result["steps"][0]
    assert step["error"] == error_code and step["details"]["clicked"]
    if error_code == "close_interrupted":
        assert step["message"] == "Save changes?" and "No" in step["details"]["buttons"]
    assert page.events == [("click", 3, 4)]


DETAILS = {"id": "batch", "form": "InventBatch", "panel_id": "details", "grid_id": "grid",
           "tracking": "tracking1", "recid": "123", "active": False, "loaded": False}
DETAILS_REPLY = {"scope": "form", "form": "InventBatch"}


def details_client(monkeypatch, target, fresh, observed, reply=DETAILS_REPLY):
    web, page, calls = stub(monkeypatch, [CTX], model={"acted": "Clicked"}, state=reply)
    monkeypatch.setattr(web, "_locate", lambda *a: {"control": "DetailsTab", "details_target": target})
    inner = web._js

    def js(op, *args):
        if op == "locate":
            assert not page.events and args == ("DetailsTab", 0, "any", False)
            return {"details_target": fresh}
        if op == "detailsView":
            return observed
        return inner(op, *args)

    monkeypatch.setattr(web, "_js", js)
    return web, page, calls


@pytest.mark.parametrize("active", [False, True])
def test_headerless_details_uses_the_active_record_link_and_verifies_the_pane(monkeypatch, active):
    before = dict(DETAILS, active=active, loaded=active)
    after = dict(DETAILS, active=True, loaded=True)
    web, page, calls = details_client(monkeypatch, before, dict(before, x=3, y=4), after)
    result = web._op_press("DetailsTab", 0)
    assert result["details_verified"]
    assert page.events == ([] if active else [("click", 3, 4)])
    assert "model:press" not in calls
    if not active:
        assert result["changed"] == ["pane"] and result["via"] == "input"


@pytest.mark.parametrize("target,fresh,observed,reply,code,actions", [
    ({"error": "covered"}, {}, None, DETAILS_REPLY, "covered", []),
    ({"error": "dirty"}, {}, None, DETAILS_REPLY, "conflict", []),
    ({"error": "link"}, {}, None, DETAILS_REPLY, "conflict", []),
    (DETAILS, dict(DETAILS, recid="456"), None, DETAILS_REPLY, "conflict", []),
    (DETAILS, dict(DETAILS, x=3, y=4), DETAILS, DETAILS_REPLY, "details_unverified", [("click", 3, 4)]),
    (DETAILS, dict(DETAILS, x=3, y=4), dict(DETAILS, active=True, loaded=False),
     DETAILS_REPLY, "details_unverified", [("click", 3, 4)]),
    (DETAILS, dict(DETAILS, x=3, y=4), dict(DETAILS, active=True, loaded=True, recid="456"),
     DETAILS_REPLY, "details_unverified", [("click", 3, 4)]),
    (DETAILS, dict(DETAILS, x=3, y=4), None, {"scope": "dialog", "form": "SysBoxForm"},
     "details_unverified", [("click", 3, 4)]),
])
def test_unverified_details_stops_the_scenario_before_another_action(monkeypatch, target, fresh, observed,
                                                                  reply, code, actions):
    web, page, _ = details_client(monkeypatch, target, fresh, observed, reply)
    monkeypatch.setattr(web, "_op_open", lambda *a: pytest.fail("navigation followed unverified Details"))
    result = web._op_scenario([{"op": "press", "name": "DetailsTab"},
                               {"op": "open", "menu_item": "Other"}], None, False)
    assert not result["ok"] and len(result["steps"]) == 1
    assert result["steps"][0]["error"] == code and page.events == actions
