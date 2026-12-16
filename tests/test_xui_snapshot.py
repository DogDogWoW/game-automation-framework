import pytest

from game_automation_framework.contracts import ApiFault
from game_automation_framework.xui.binding import binding_token
from game_automation_framework.xui.definition import parse_definition
from game_automation_framework.xui.snapshot import SnapshotStore, bind_snapshot


INVENTORY_LAYOUT = "ui/inventory/iteminventorywindow_2021.xui"


def record(identity, kind, role, *, parent=None, local=None, generation=1, **facts):
    return {"node": {"id": identity, "role": role}, "class": kind, "parent": parent,
            "localId": local, "generation": generation, **facts}


def instances(node):
    if "runtime" in node:
        yield node
    for child in node["children"]:
        yield from instances(child)


def capture(xml, records, *, epoch="one"):
    definition = parse_definition(INVENTORY_LAYOUT, xml)
    return bind_snapshot(definition, {"nodes": records, "consistency": "best_effort"},
                         client_epoch=epoch, scope=INVENTORY_LAYOUT, sampled_at="2026-12-09T00:00:00Z")


def test_presentation_finds_a_visible_list_by_its_heading_and_preserves_unread_rows():
    # The left control and the right heading deliberately render the same label.
    scope = {"scope": INVENTORY_LAYOUT, "client_epoch": "one", "view": "presentation"}
    records = [
        record("window", "ROOT", "window", visible=True, text="选择频道"),
        record("area", "CNCheckBox", "checkbox", parent="window", visible=True, checked=True),
        record("area-label", "CNUIControlText", "text", parent="area", visible=True, text="军团"),
        record("unrelated", "CNRadioButton", "radio_group", parent="window", visible=True),
        record("panel", "IControl", "control", parent="window", visible=True),
        record("heading-box", "CNUIControlImage", "image", parent="panel", visible=True),
        record("heading", "CNUIControlText", "text", parent="heading-box", visible=True, text="军团"),
        {**record("rows", "CNRadioButton", "radio_group", parent="panel", visible=True,
                  fields={"selected_index": {"status": "known", "sampled": True, "value": 0}}),
         "pagedChildren": 3},
        record("known-row", "CNCheckBox", "checkbox", parent="rows", visible=True, text="频道 A"),
        record("unread-row", "CNCheckBox", "checkbox", parent="rows", visible=True),
        record("hidden", "IControl", "control", parent="window", visible=False),
        record("old-heading", "CNUIControlText", "text", parent="hidden", visible=True, text="旧标题"),
        record("old-list", "CNRadioButton", "radio_group", parent="hidden", visible=True),
    ]
    store = SnapshotStore()
    ref = store.add(INVENTORY_LAYOUT, "context", capture(b"<ROOT/>", records), {"complete": False})
    left = store.page(ref, **scope, match={"role": "checkbox", "label": "军团", "checked": True})
    assert [row["node_ref"] for row in left["document"]["matches"]] == ["n2"]
    right = store.page(ref, **scope, match={"role": "radio_group", "scope_label": "军团"})
    group, = right["document"]["matches"]
    assert group["node_ref"] == "n8"
    assert group["scopes"] == [{"label": "军团", "label_ref": "n7", "container_ref": "n5"}]
    assert group["state"]["selected_index"]["value"] == 0
    assert group["child_count"] == 3 and not group["children_complete"]
    assert [row["label"] for row in group["children"]] == ["频道 A", None]
    assert right["coverage"]["total"] is None and not right["coverage"]["source_complete"]
    missing = store.page(ref, **scope, match={"role": "radio_group", "scope_label": "旧标题"})
    assert missing["document"]["matches"] == []


def test_presentation_duplicate_labels_and_continuation_stay_on_original_query():
    scope = {"scope": INVENTORY_LAYOUT, "client_epoch": "one", "view": "presentation", "max_items": 1}
    records = [
        record("window", "ROOT", "window", visible=True, text="商店"),
        record("first", "CNButton", "button", parent="window", visible=True, text=" 购买 "),
        record("second", "CNButton", "button", parent="window", visible=True, text="购买"),
    ]
    store = SnapshotStore()
    ref = store.add(INVENTORY_LAYOUT, "context", capture(b"<ROOT/>", records), {"complete": True})
    query = {"role": "button", "label": "购买", "scope_label": "商店"}
    first = store.page(ref, **scope, match=query)
    assert first["document"]["observed_matches"] == 2 and first["coverage"]["returned"] == 1
    assert first["document"]["matches"][0]["node_ref"] == "n2"
    second = store.page(ref, **scope, match=query, cursor=first["next_cursor"])
    assert second["document"]["matches"][0]["node_ref"] == "n3"
    with pytest.raises(ApiFault, match="different query"):
        store.page(ref, **scope, match={**query, "label": "出售"}, cursor=first["next_cursor"])


def test_xui_snapshot_scoped_repeat_definition_and_dynamic_instances():
    xml = b"""<ROOT><CONTROL>
    <IControl ID="STR:left"><CNCheckBox ID="STR:0" IsCheck="BOOL:false"/></IControl>
    <IControl ID="STR:right"><CNCheckBox ID="STR:0"/><CNCheckBox ID="STR:0"/></IControl>
    <CNList ID="STR:list" LineXui="STR:ui/row.xui"/>
    </CONTROL></ROOT>"""
    data = [
        record("root", "ROOT", "window", visible=True),
        record("left", "IControl", "container", parent="root", local="left", visible=False),
        record("right", "IControl", "container", parent="root", local="right", visible=True),
        record("check-a", "CNCheckBox", "checkbox", parent="left", local="0", checked=True, visible=True),
        record("check-b", "CNCheckBox", "checkbox", parent="left", local="0", checked=False),
        record("check-c", "CNCheckBox", "checkbox", parent="right", local="0", checked=None),
        record("list", "CNList", "list", parent="root", local="list",
               coverage={"total": None, "returned": 1, "complete": False}),
        record("row", "CNButton", "button", parent="list", local="created", generation=7),
    ]
    result = capture(xml, data)
    found = {node["native_node_id"]: node for node in instances(result["root"])}
    a, b, c = (found[f"check-{label}"] for label in "abc")
    assert a["definition_ref"] == b["definition_ref"] and a["node_ref"] != b["node_ref"]
    assert a["source_ref_status"] == b["source_ref_status"] == "derived"
    assert c["source_ref_status"] == "ambiguous" and len(c["definition_candidates"]) == 2
    assert [attr["value"] for attr in a["attributes"] if attr["name"] == "IsCheck"] == [False]
    assert a["runtime"]["checked"]["value"] is True
    assert b["runtime"]["checked"]["value"] is False
    assert c["runtime"]["checked"]["status"] == "unavailable"
    assert "sampled_at" not in c["runtime"]["checked"]
    assert a["runtime"]["self_visible"]["value"] is True
    assert a["runtime"]["effective_visible"]["value"] is False
    assert a["runtime"]["occluded"]["status"] == "unsupported"
    rows = found["list"]
    template, = [attribute for attribute in rows["attributes"] if attribute["name"] == "LineXui"]
    assert template["semantic"] == "xui_template_path" and template["source_ref"] == "ui/row.xui"
    assert rows["children"] == [found["row"]]
    assert found["row"]["source_ref_status"] == "unbound"
    assert found["row"]["parent_ref"] == rows["node_ref"]
    assert rows["runtime"]["coverage"] == {"total": None, "returned": 1, "complete": False}


def test_retained_virtual_row_replacement_rejects_previous_generation():
    xml = b'<ROOT><CNList ID="STR:list" LineXui="STR:ui/row.xui"/></ROOT>'
    prefix = [record("root", "ROOT", "window"), record("list", "CNList", "list", parent="root", local="list")]
    store = SnapshotStore()
    refs = []
    for generation in (11, 12):
        row = record("slot", "CNButton", "button", parent="list", local="slot", generation=generation)
        refs.append(store.add(INVENTORY_LAYOUT, "context", capture(xml, [*prefix, row]), {"complete": True}))
    scope = {"scope": INVENTORY_LAYOUT, "client_epoch": "one"}
    assert store.delta(*refs, **scope)["changed_refs"] == ["n3"]
    before, after = [store.page(ref, **scope)["document"]["root"]["children"][0]["children"][0] for ref in refs]
    assert before["node_ref"] == after["node_ref"] == "n3"
    assert [row["binding_generation"] for row in (before, after)] == [11, 12]
    with pytest.raises(ApiFault) as stale:
        store.action(refs[1], client_epoch="one", context="context", node_ref="n3", binding_generation=11,
                     expected_binding=binding_token("slot", 11))
    assert stale.value.code == "STALE_CONTEXT"
    with pytest.raises(ApiFault) as unsupported:
        store.action(refs[1], client_epoch="one", context="context", node_ref="n3", binding_generation=12,
                     expected_binding=binding_token("slot", 12))
    assert unsupported.value.code == "UNSUPPORTED_CAPABILITY"


def test_xui_snapshot_known_null_differs_from_failed_read_and_default():
    xml = b'<ROOT><CNRadioButton ID="STR:r"/><CNRadioButton ID="STR:s"/></ROOT>'
    data = [
        record("root", "ROOT", "window"),
        record("r", "CNRadioButton", "radio_group", parent="root", local="r",
               fields={"selected_index": {"value": None, "status": "known", "sampled": True}}),
        record("s", "CNRadioButton", "radio_group", parent="root", local="s",
               fields={"selected_index": {"value": None, "status": "error", "sampled": False,
                                          "diagnostic": "selection_not_readable"}}),
    ]
    result = capture(xml, data)
    r, s = result["root"]["children"]
    assert r["runtime"]["selected_index"] == {
        "status": "known", "value": None, "source": "native", "sampled_at": "2026-12-09T00:00:00Z",
    }
    assert s["runtime"]["selected_index"] == {
        "status": "error", "value": None, "source": "native", "diagnostic": "selection_not_readable",
    }


def inventory_tabs(*, selected=False, generation=1, epoch="one"):
    xml = b"""<ROOT><CONTROL><CNTabGroup ID="STR:0" selectTabIndex="NUM:0">
    <CNTab ButtonName="STR:&lt;20::inventory_main_tab01&gt;"/>
    <CNTab ButtonName="STR:&lt;20::inventory_main_tab03&gt;"/>
    </CNTabGroup></CONTROL></ROOT>"""
    data = [
        record("root", "ROOT", "window", generation=generation, visible=True),
        record("group", "CNTabGroup", "tab_list", parent="root", local="0", generation=generation),
        record("equipment", "CNTab", "tab", parent="group", definitionKey="inventory_main_tab01",
               selected=not selected, generation=generation, guarded=True),
        record("pet", "CNTab", "tab", parent="group", definitionKey="inventory_main_tab03",
               selected=selected, generation=generation, guarded=True),
    ]
    return capture(xml, data, epoch=epoch)


def test_xui_snapshot_continuation_uses_frozen_capture_and_query():
    store = SnapshotStore()
    old = inventory_tabs()
    scope = {"scope": INVENTORY_LAYOUT, "client_epoch": "one"}
    ref = store.add(INVENTORY_LAYOUT, "context", old, {"complete": True})
    first = store.page(ref, **scope, max_items=2)
    cursor = first["next_cursor"]
    old["root"]["children"].clear()
    fresh = store.add(INVENTORY_LAYOUT, "context", inventory_tabs(selected=True), {"complete": True})
    second = store.page(ref, **scope, max_items=2, cursor=cursor)
    assert second["snapshot_ref"] == ref != fresh
    pet = next(n for n in instances(second["document"]["root"]) if n["native_node_id"] == "pet")
    assert pet["runtime"]["selected"]["value"] is False
    assert second["next_cursor"] is None and second["coverage"]["source_complete"]
    assert not second["coverage"]["complete"] and second["coverage"]["offset"] == 2
    with pytest.raises(ApiFault, match="different query"):
        store.page(ref, **scope, max_items=2, cursor=cursor, fields=("selected",))
    full = store.page(ref, **scope, view="full", fields=("selected", "price"), max_items=200)
    assert "diagnostics" in full["document"]
    assert full["document"]["schema_revision"] == 1
    assert full["coverage"]["missing_fields"] == ["price"]
    group = next(n for n in instances(full["document"]["root"]) if n["native_node_id"] == "group")
    assert next(a["value"] for a in group["attributes"] if a["name"] == "selectTabIndex") == 0


def test_xui_snapshot_generation_expiry_and_delta_require_fresh_capture():
    store = SnapshotStore(limit=2)
    scope = {"scope": INVENTORY_LAYOUT, "client_epoch": "one"}
    old = store.add(INVENTORY_LAYOUT, "context", inventory_tabs(), {"complete": True})
    expected = {"client_epoch": "one", "context": "context", "node_ref": "n4"}
    assert store.action(old, **expected, binding_generation=1, expected_binding=binding_token("pet", 1)) == {
        "kind": "click", "node": "xui_guarded:pet",
    }
    with pytest.raises(ApiFault, match="action identity changed") as wrong_node:
        store.action(old, **expected, binding_generation=1, expected_binding=binding_token("other-tab", 1))
    assert wrong_node.value.code == "STALE_CONTEXT"
    newer = store.add(INVENTORY_LAYOUT, "context", inventory_tabs(generation=2), {"complete": True})
    with pytest.raises(ApiFault) as failure:
        store.action(newer, **expected, binding_generation=1, expected_binding=binding_token("pet", 1))
    assert failure.value.code == "STALE_CONTEXT"
    assert store.delta(old, newer, **scope)["changed_refs"]
    third = store.add(INVENTORY_LAYOUT, "context", inventory_tabs(epoch="two"), {"complete": True})
    assert store.delta(newer, third, **{**scope, "client_epoch": "two"})["rebuild_required"]
    with pytest.raises(ApiFault) as failure:
        store.page(old, **scope)
    assert failure.value.code == "SNAPSHOT_EXPIRED"


def test_xui_delta_uses_native_coverage_and_retained_sequences():
    store = SnapshotStore()
    scope = {"scope": INVENTORY_LAYOUT, "client_epoch": "one"}
    first = store.add(INVENTORY_LAYOUT, "context", inventory_tabs(), {"complete": True})
    same = store.add(INVENTORY_LAYOUT, "context", inventory_tabs(), {"complete": True})
    after = store.add(INVENTORY_LAYOUT, "context", inventory_tabs(selected=True), {"complete": True})
    assert store.delta(first, same, **scope)["changed_refs"] == []
    assert store.delta(same, after, **scope)["changed_refs"] == ["n3", "n4"]
    assert store.delta(first, after, **scope)["event_gap"]
    partial = store.add(INVENTORY_LAYOUT, "context", inventory_tabs(), {"complete": False})
    delta = store.delta(after, partial, **scope)
    assert delta["rebuild_required"] and not delta["event_gap"] and not delta["removed_refs"]
    store.invalidate()
    recovered = store.add(INVENTORY_LAYOUT, "context", inventory_tabs(), {"complete": True})
    delta = store.delta(partial, recovered, **scope)
    assert delta["event_gap"] and delta["rebuild_required"] and delta["sequence"] == 5
