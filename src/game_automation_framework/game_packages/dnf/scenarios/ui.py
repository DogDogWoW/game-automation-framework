"""Scoped UI discovery and native control operations."""

from dataclasses import replace

from game_automation_framework.contracts import ApiFault
from game_automation_framework.runtime.registry import Registration
from game_automation_framework.runtime.service import action_result, goal_result
from game_automation_framework.xui import observation as xui
from game_automation_framework.xui.binding import guarded_click_matches
from game_automation_framework.xui.plugin import requires_scope
from .xui_profiles import INVENTORY_PROFILE, PET_BEHAVIOR, actionable, active_inventory_scope, inventory_presentation


PATH = "client_business_entry"
SCREEN = ("/scene", "/character", "/modal")
TEXT = {"type": "string", "minLength": 1, "maxLength": 256}
INDEX = {"type": "integer", "minimum": 0, "maximum": 2**32 - 1}
BOOL = {"type": "boolean"}
MISSING = object()
TREE_IDENTITY = {"index": INDEX, "expected_text": TEXT,
                 "expected_path": {"type": "array", "items": INDEX, "minItems": 1, "maxItems": 64}}


def record(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


SELECTOR = {
    **record({**dict.fromkeys(("id", "name", "role", "parent"), TEXT),
              **dict.fromkeys(("visible", "enabled", "selected"), BOOL)}),
    "anyOf": [{"required": [key]} for key in ("id", "name", "role", "parent")],
}
OPERATIONS = {
    "click": {}, "set_text": {"text": {"type": "string", "maxLength": 4096}},
    "select_entry": {"index": INDEX}, "select_entry_text": {"text": TEXT},
    "set_entry_selected": {"index": INDEX, "selected": BOOL}, "set_checked": {"checked": BOOL},
    "set_value": {"value": {"type": "integer", "minimum": -(2**31), "maximum": 2**31 - 1}},
    "select_tree_entry": TREE_IDENTITY, "set_tree_entry_expanded": {**TREE_IDENTITY, "expanded": BOOL},
}
PANEL_SCHEMA = record({"panel": {"const": "inventory"}, "open": BOOL}, ("panel", "open"))
OPERATE_SCHEMA = record({
    "selector": SELECTOR,
    "context_ref": TEXT,
    "operation": {"oneOf": [record({"kind": {"const": kind}, **fields}, ("kind", *fields))
                             for kind, fields in OPERATIONS.items()]},
    "expect": {"oneOf": [record({"selector": SELECTOR, "present": BOOL}, ("selector", "present")),
                         record({"path": {"type": "string", "pattern": r"^/(?:node|value|checked|range|panel|slot)(?:/|$)",
                                           "maxLength": 256}, "equals": {}}, ("path", "equals"))]},
}, ("selector", "operation"))
PAGE_LIMIT = {"type": "integer", "minimum": 1, "maximum": 32}
INSPECT_SCHEMA = {"oneOf": [
    record({"selector": SELECTOR, "context_ref": TEXT,
            "entries": record({"offset": INDEX, "limit": PAGE_LIMIT}, ("offset", "limit"))},
           ("selector",)),
    record({"tree": {
        **record({"parent": TEXT, "offset": INDEX, "limit": PAGE_LIMIT, "paged_children": BOOL}),
        "if": {"properties": {"paged_children": {"const": True}}, "required": ["paged_children"]},
        "then": {"required": ["parent"]},
    }, "context_ref": TEXT}, ("tree",)),
]}


def result(ctx, status, effect, receipt=None):
    stages = ["client_dispatched"] if receipt else []
    if status == "succeeded":
        stages.append("client_observed")
    return action_result(ctx.root_operation_id, status, stages=stages,
                         path=PATH if receipt else None, effects=[effect], refs=ctx.refs)


def read_path(content, path):
    for part in path.split("/")[1:]:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(content, dict) and part in content:
            content = content[part]
        elif isinstance(content, list) and part.isascii() and part.isdigit() and int(part) < len(content):
            content = content[int(part)]
        else:
            return MISSING
    return content


def checked_nodes(nodes):
    if not isinstance(nodes, list) or any(not isinstance(node, dict) or not isinstance(node.get("id"), str)
                                          or not node["id"] or not isinstance(node.get("role"), str) for node in nodes):
        raise ApiFault("EVIDENCE_GAP", "Driver UI query did not return a node list")
    return nodes


async def find(ctx, selector):
    nodes, _ = await ctx.native_query("ui.find", selector)
    # A Driver may match names loosely. Mutations use exact display names and IDs.
    fields = {"name": "text", "id": "id", "role": "role", "visible": "visible",
              "enabled": "enabled", "selected": "selected"}
    return [node for node in checked_nodes(nodes)
            if all(node.get(fields[key]) == value for key, value in selector.items() if key in fields)]


async def read(ctx, node, entries=None):
    params = {"nodeId": node["id"]}
    if entries is not None:
        params["entries"] = entries
    content, _ = await ctx.native_query("ui.read", params)
    if read_path(content, "/node/id") != node["id"]:
        raise ApiFault("EVIDENCE_GAP", "Driver UI read did not identify the requested node")
    return content


def describe_nodes(ctx, nodes):
    scene = ctx.target_description.get("scene")
    supported = OPERATIONS.keys() & set(ctx.target_description["actions"])
    supported -= {cap["kind"] for cap in ctx.target_description.get("action_capabilities", ())
                  if cap.get("scenes") and scene not in cap["scenes"]}
    return [{**node, "supported_operations": sorted(supported.intersection(node.get("actions") or []))}
            for node in nodes]


def require_context(ctx, p):
    if "context_ref" in p and p["context_ref"] != ctx.context_ref:
        raise ApiFault("STALE_CONTEXT", "UI context changed since the previous inspection")


async def inspect_tree(ctx, tree):
    methods = ctx.target_description.get("native_queries", ())
    if "ui.tree" not in methods:
        raise ApiFault("UNSUPPORTED_CAPABILITY", "Driver does not advertise UI tree discovery")
    parent = tree.get("parent")
    offset, limit = tree.get("offset", 0), tree.get("limit", 32)
    paged = tree.get("paged_children", False)
    params = {"parent": parent} if parent is not None else {}
    if paged:
        if "ui.tree.entries" not in methods:
            raise ApiFault("UNSUPPORTED_CAPABILITY", "Driver does not advertise native child paging")
        params["entries"] = {"offset": offset, "limit": limit}
    rows, _ = await ctx.native_query("ui.tree", params)
    nodes = checked_nodes(rows)
    if paged:
        if len(nodes) > limit:
            raise ApiFault("EVIDENCE_GAP", "Driver returned more UI children than requested")
        page, count, more = nodes, None, len(nodes) == limit
    else:
        page, count, more = nodes[offset:offset + limit], len(nodes), offset + limit < len(nodes)
    end = offset + len(page)
    return {"kind": "ui_tree", "parent": parent, "nodes": describe_nodes(ctx, page),
            "matching_count": count, "offset": offset, "next_offset": end if more and end <= INDEX["maximum"] else None,
            "paged_children": paged}


async def inspect(ctx, p):
    require_context(ctx, p)
    if "tree" in p:
        effect = await inspect_tree(ctx, p["tree"])
    else:
        nodes = await find(ctx, p["selector"])
        effect = {"kind": "ui_inspection", "matching_count": len(nodes), "nodes": describe_nodes(ctx, nodes[:16])}
        if len(nodes) == 1:
            effect["content"] = await read(ctx, nodes[0], p.get("entries"))
    await ctx.describe()
    effect["context_ref"] = ctx.context_ref
    return result(ctx, "succeeded", effect)


def check_action_scope(ctx, sample, action_kind):
    target = ctx.target_description
    if action_kind not in target["actions"]:
        raise ApiFault("UNSUPPORTED_CAPABILITY", "Driver does not advertise this UI action", {"action": action_kind})
    for capability in target.get("action_capabilities", ()):
        if capability.get("kind") == action_kind and capability.get("scenes"):
            if sample["values"].get("/scene") not in capability["scenes"]:
                raise ApiFault("PRECONDITION_FAILED", "UI action is unavailable in the current scene")
            break


async def dispatch(ctx, registration, sample, action):
    check_action_scope(ctx, sample, action["kind"])
    native = await ctx.native_action(action, registration=registration,
                                     sample_valid_until=sample["_received_perf_counter"] + 1)
    if native is None:
        raise ApiFault("EVIDENCE_GAP", "UI action admission sample expired")
    return native.receipt


async def sample_screen(ctx):
    sample, _ = await ctx.scene_state(SCREEN)
    if sample.get("context_ref") != ctx.context_ref:
        raise ApiFault("STALE_CONTEXT", "UI sample is outside the active context")
    return sample


async def panel_event(ctx, kind, data, sample):
    if kind not in ctx.target_description.get("event_kinds", ()) or type(sample.get("cursor")) is not int:
        return None
    character = sample["values"].get("/character")
    if not character:
        return None
    # Include the pipe round trip and queued event delivery within the run deadline.
    event, _ = await ctx.wait_scene_event(kind, {**data, "character": character}, sample["cursor"], timeout_ms=750)
    return event


async def inventory_state(ctx):
    state, _ = await ctx.native_query("semantic.read", {"name": "inventory_state", "args": {}})
    if not isinstance(state, dict):
        return None, None, None
    opened, ref = state.get("open"), state.get("windowRef")
    if type(opened) is not bool or (opened and (not isinstance(ref, str) or not ref)) or (not opened and ref is not None):
        return None, None, None
    return opened, ref, state.get("scope")


async def set_panel_open(ctx, p):
    before, before_ref, scope = await inventory_state(ctx)
    sample = await sample_screen(ctx)
    effect = {"kind": "ui_panel", "panel": p["panel"], "requested_open": p["open"]}
    if before is None or "/modal" not in sample["values"] or sample["values"]["/modal"] is not None:
        return result(ctx, "rejected", {**effect, "reason": "ambiguous_panel_or_modal"})
    action = {"kind": "set_panel_open", **p}
    if (not scope or scope["character"] != sample["values"].get("/character")
            or scope["scene"] != sample["values"].get("/scene")):
        raise ApiFault("STALE_CONTEXT", "Panel owner or scene changed")
    action.update(expectedOpen=before, character=scope["character"])
    if ctx.target_description.get("version_properties", {}).get("panel_contract") == "1.1":
        action.update(scene=scope["scene"], sceneRef=scope.get("sceneRef"))
    receipt = await dispatch(ctx, PANEL, sample, action)
    if receipt["status"] in ("rejected", "failed"):
        return result(ctx, receipt["status"], effect)
    event = None
    if before is not p["open"]:
        kind = "ui.panel_opened" if p["open"] else "ui.panel_closed"
        data = {"panel": p["panel"]} if p["open"] else {"panel": p["panel"], "nodeId": before_ref}
        event = await panel_event(ctx, kind, data, sample)
    observed, ref, after_scope = await inventory_state(ctx)
    if not after_scope or any(scope.get(k) != after_scope.get(k) for k in ("character", "scene", "sceneRef")):
        observed, ref = None, None
    await ctx.describe()
    if event and observed is p["open"] and (not p["open"] or event["data"].get("nodeId") == ref):
        effect["event_seq"] = event["eventSeq"]
    return result(ctx, "succeeded" if observed is p["open"] else "unknown",
                  {**effect, "open": observed, "node_id": ref}, receipt)


async def control_readback(ctx, node, operation, receipt, expectation):
    kind = operation["kind"]
    if expectation and "selector" in expectation:
        matches = await find(ctx, expectation["selector"])
        return len(matches) == (1 if expectation["present"] else 0), [node["id"] for node in matches[:16]]
    if kind == "click" and not expectation and node["role"] != "tab":
        return False, None
    index = operation.get("index")
    if kind == "select_entry_text":
        index = (receipt.get("detail") or {}).get("selectedIndex")
        if type(index) is not int or index < 0:
            return False, None
    tree_entry = kind in {"select_tree_entry", "set_tree_entry_expanded"}
    entries = {"offset": index, "limit": 1} if tree_entry or kind in {"set_entry_selected", "select_entry_text"} else None
    try:
        content = await read(ctx, node, entries)
    except ApiFault as error:
        if error.code not in {"NOT_FOUND", "STALE_CONTEXT", "EVIDENCE_GAP"}:
            raise
        return False, None
    if expectation:
        path, expected = expectation["path"], expectation["equals"]
    else:
        path, expected = {
            "click": ("/node/selected", True), "set_text": ("/node/text", operation.get("text")),
            "select_entry": ("/value/selectedIndex", index), "select_entry_text": ("/value/items/0/text", operation.get("text")),
            "set_entry_selected": ("/value/items/0/selected", operation.get("selected")),
            "select_tree_entry": ("/value/items/0/selected", True),
            "set_tree_entry_expanded": ("/value/items/0/expanded", operation.get("expanded")),
            "set_checked": ("/checked", operation.get("checked")), "set_value": ("/value", operation.get("value")),
        }[kind]
    observed = read_path(content, path)
    if observed is MISSING:
        return False, None
    if not expectation and kind == "set_entry_selected" and read_path(content, "/value/items/0/index") != index:
        return False, observed
    if not expectation and tree_entry:
        if (read_path(content, "/value/items/0/index") != index
                or read_path(content, "/value/items/0/text") != operation["expected_text"]
                or read_path(content, "/value/items/0/path") != operation["expected_path"]):
            return False, observed
    if not expectation and kind == "select_entry_text":
        return (read_path(content, "/value/selectedIndex") == index
                and read_path(content, "/value/items/0/index") == index and isinstance(observed, str)
                and observed.casefold() == expected.casefold()), observed
    same = observed == expected and (type(observed) is type(expected) or
                                    type(observed) in (int, float) and type(expected) in (int, float))
    return same, observed


async def operate(ctx, p):
    require_context(ctx, p)
    operation = p["operation"]
    nodes = await find(ctx, p["selector"])
    effect = {"kind": "ui_control", "operation": operation["kind"]}
    if len(nodes) != 1:
        return result(ctx, "rejected", {**effect, "matching_count": len(nodes)})
    node = nodes[0]
    effect["node_id"] = node["id"]
    parent = p["selector"].get("parent")
    visible, enabled = node.get("visible"), node.get("enabled")
    if visible is False or enabled is False or operation["kind"] not in node.get("actions", []):
        return result(ctx, "rejected", {**effect, "reason": "control_not_actionable"})
    if visible is not True or enabled is not True:
        # Native tabs can leave screen flags unknown while exposing a guarded click.
        # Re-resolve the exact parent window to establish the tab's active scope.
        if (operation["kind"] != "click" or node["role"] != "tab" or not parent
                or len(await find(ctx, {"id": parent, "role": "window", "visible": True})) != 1):
            return result(ctx, "rejected", {**effect, "reason": "control_visibility_unconfirmed"})
    tab_index = MISSING
    if (operation["kind"] == "click" and node["role"] == "tab" and node.get("selected") is False
            and parent and "ui.panel_tab_changed" in ctx.target_description.get("event_kinds", ())):
        tab_index = read_path(await read(ctx, node), "/value/tabIndex")
    sample = await sample_screen(ctx)
    action = {**operation, "node": node["id"]}
    if "expected_path" in action:
        action["expectedPath"] = action.pop("expected_path")
        action["expectedText"] = action.pop("expected_text")
    receipt = await dispatch(ctx, CONTROL, sample, action)
    if receipt["status"] in ("rejected", "failed"):
        return result(ctx, receipt["status"], effect)
    if type(tab_index) is int:
        event = await panel_event(ctx, "ui.panel_tab_changed", {"nodeId": parent, "after": {"index": tab_index}}, sample)
        if event:
            effect["event_seq"] = event["eventSeq"]
    confirmed, observed = await control_readback(ctx, node, operation, receipt, p.get("expect"))
    await ctx.describe()
    return result(ctx, "succeeded" if confirmed else "unknown", {**effect, "observed": observed}, receipt)


def ui_behavior(name, description, schema, execute, *, actions=(), read_only=False, queries=("ui.find", "ui.read")):
    ref = {"name": "ui." + name, "version": "1.0"}
    descriptor = {**ref, "summary": description, "parameters_schema": schema, "result_schema": {"type": "object"},
                  "execution_paths": [] if read_only else [PATH],
                  "required_capabilities": [{"name": action, "version": "1.1"} for action in actions],
                  "completion_contract": {"contract_id": ref["name"], "version": ref["version"],
                                          "required_stages": ["client_observed"],
                                          "postconditions": [{"id": name, "description": description}]},
                  "redo_policy": "never", "model_exposable": False,
                  "cancellation": {"supported": True, "stops_future_steps": True,
                                   "releases_owned_inputs": False, "rolls_back_effects": False}}
    return Registration(descriptor, execute, required_actions=actions, required_observations=("ui",),
                        read_only=read_only, required_native_queries=queries)


INSPECT = ui_behavior("inspect", "发现界面树、查找控件或读取唯一节点的内容", INSPECT_SCHEMA, inspect, read_only=True)
PANEL = replace(ui_behavior("set_panel_open", "设置背包可见状态并核对同一窗口", PANEL_SCHEMA, set_panel_open,
                    actions=("set_panel_open",), queries=()), required_semantic_reads=("inventory_state",))
CONTROL = ui_behavior("operate_control", "操作当前唯一、可见且可用的控件并核对效果", OPERATE_SCHEMA, operate)


PET_PARAMETERS = record({"snapshot_id": xui.REF, "client_epoch": xui.REF, "node_ref": xui.REF,
                         "binding_generation": INDEX}, ("snapshot_id", "client_epoch", "node_ref", "binding_generation"))
PET_COMPLETION = {
    "contract_id": "ui.inventory_pet_tab.selected", "version": "1.0", "required_stages": [],
    "postconditions": [{"id": "pet_tab_selected", "description": "从当前背包实例独立读回宠物页签已选中"}],
}
PET_IDENTITY = "ui.select_pet_tab.identity"


def pet_binding(observation, labels):
    pet_label = labels.get("pet_tab")
    if not pet_label:
        return None
    doc = observation["document"]
    if (doc["snapshot"]["id"] != observation["snapshot_ref"] or doc["snapshot"].get("consistency") == "unstable"
            or observation.get("next_cursor")
            or observation["coverage"].get("complete") is not True):
        return None
    rows = tuple(xui.runtime_rows(doc["root"]))
    candidates = [(ref, parent, runtime) for ref, parent, runtime in rows
                  if xui.known(runtime, "role") == "tab" and xui.known(runtime, "text") == pet_label]
    if len(candidates) != 1:
        return None
    ref, parent, runtime = candidates[0]
    same = xui.document_ref(observation, ref)
    identity = xui.binding_identity(runtime)
    if same != runtime or parent is None or identity is None:
        return None
    return ({"snapshot_id": doc["snapshot"]["id"], "client_epoch": doc["snapshot"]["client_epoch"],
             "node_ref": ref, "binding_generation": xui.binding(runtime)}, identity, runtime,
            actionable(runtime, guarded_scope=active_inventory_scope(rows, parent, labels.get("window")),
                           pet_label=pet_label))


async def pet_snapshot(ctx, snapshot_ref=None):
    selector = xui.scope_selector(ctx.target_description, "inventory")
    return await ctx.observe_xui(selector, snapshot_ref=snapshot_ref, max_items=xui.MAX_ITEMS)


def pet_stage(ctx, status, **details):
    return ctx.save("xui_action_stage", {"status": status, **details})


async def select_pet_tab(ctx, parameters):
    def reject(reason):
        pet_stage(ctx, "rejected", reason=reason, proposal=parameters)
        return action_result(ctx.root_operation_id, "rejected",
                             effects=[{"kind": "pet_tab", "reason": reason}], refs=ctx.refs)

    if ctx.has_pending_action:
        return reject("unresolved_operation")
    labels = inventory_presentation(ctx.target_description)
    try:
        retained, _ = await pet_snapshot(ctx, parameters["snapshot_id"])
        original = pet_binding(retained, labels)
        if original is None or original[0] != parameters or not original[3]:
            return reject("stale_or_unsupported_proposal")
        latest, latest_ref = await pet_snapshot(ctx)
        current = pet_binding(latest, labels)
        if (current is None or current[1] != original[1] or current[0]["client_epoch"] != parameters["client_epoch"]
                or not current[3]):
            return reject("instance_or_precondition_changed")
        sample = await sample_screen(ctx)
        if "/modal" not in sample["values"] or sample["values"]["/modal"] is not None:
            return reject("unconfirmed_or_blocking_modal")
        check_action_scope(ctx, sample, "click")
        action = await ctx.dispatch_xui(
            current[0], expected_binding=current[1], binding_matches=guarded_click_matches, registration=SELECT_PET_TAB,
            sample_valid_until=sample["_received_perf_counter"] + 1,
        )
        ctx.scenario_state[PET_IDENTITY] = current[0]["client_epoch"], current[1]
        if action is None:
            return reject("evidence_gap")
        receipt = action.receipt
    except ApiFault as error:
        if not ctx.has_pending_action and error.code in {"SNAPSHOT_EXPIRED", "STALE_CONTEXT", "NOT_FOUND",
                                                        "EVIDENCE_GAP", "UNSUPPORTED_CAPABILITY", "PRECONDITION_FAILED"}:
            reason = error.details.get("reason")
            return reject(reason if reason == "guarded_action_identity_mismatch" else error.code.lower())
        raise
    if receipt["status"] == "rejected":
        return reject("native_rejected")
    stages = ("client_dispatched",)
    status = receipt["status"]
    if status in ("accepted", "dispatched", "observed"):
        pet_stage(ctx, "accepted", before_ref=latest_ref, native_status=status)
    if status in ("observed", "failed"):
        pet_stage(ctx, "completed", native_status=status)
    if status == "failed":
        return action_result(ctx.root_operation_id, "failed", stages=stages, path=PATH, refs=ctx.refs)
    try:
        after, after_ref = await pet_snapshot(ctx)
        independent = pet_binding(after, labels)
        observed = (independent is not None and after["snapshot_ref"] != latest["snapshot_ref"]
                    and independent[1] == current[1] and independent[0]["client_epoch"] == current[0]["client_epoch"]
                    and xui.known(independent[2], "selected") is True)
    except ApiFault as error:
        if error.code not in {"STALE_CONTEXT", "NOT_FOUND", "EVIDENCE_GAP", "SOURCE_UNAVAILABLE"}:
            raise
        observed, after_ref = False, None
    await ctx.describe()
    if observed:
        pet_stage(ctx, "effect_observed", evidence_ref=after_ref, selected=True)
        pet_stage(ctx, "verified", evidence_ref=after_ref, postcondition="pet_tab_selected")
        return action_result(ctx.root_operation_id, "succeeded", stages=(*stages, "client_observed"),
                             path=PATH, effects=[{"kind": "pet_tab", "selected": True}], refs=ctx.refs)
    pet_stage(ctx, "unknown", evidence_ref=after_ref, reason="independent_selection_unconfirmed")
    return action_result(ctx.root_operation_id, "unknown", stages=stages, path=PATH, refs=ctx.refs)


async def check_pet_goal(ctx, parameters, outcomes):
    current, ref = await pet_snapshot(ctx)
    bound = pet_binding(current, inventory_presentation(ctx.target_description))
    expected = ctx.scenario_state.get(PET_IDENTITY)
    if bound is None or expected is not None and expected != (bound[0]["client_epoch"], bound[1]):
        return goal_result(INVENTORY_PET_TAB, "unknown", "pet_tab_identity_unconfirmed", [ref])
    selected = xui.known(bound[2], "selected")
    if selected is True:
        stage = pet_stage(ctx, "verified", evidence_ref=ref, postcondition="pet_tab_selected")
        return goal_result(INVENTORY_PET_TAB, "satisfied", "pet_tab_selected", [ref, stage])
    return goal_result(INVENTORY_PET_TAB, "not_satisfied" if selected is False else "unknown",
                       "pet_tab_selection_unconfirmed", [ref])


async def fixed_pet_goal(ctx, parameters):
    current, ref = await pet_snapshot(ctx)
    bound = pet_binding(current, inventory_presentation(ctx.target_description))
    if bound is None:
        return goal_result(INVENTORY_PET_TAB, "unknown", "pet_tab_identity_unconfirmed", [ref])
    if xui.known(bound[2], "selected") is not True:
        await select_pet_tab(ctx, bound[0])
    return await check_pet_goal(ctx, parameters, [])


_PET_DESCRIPTION = "选中当前唯一可操作的背包宠物页签，并独立确认同一实例的选中状态"
_PET_ACTION = ui_behavior("select_pet_tab", _PET_DESCRIPTION, PET_PARAMETERS, select_pet_tab,
                          actions=("click",), queries=())
SELECT_PET_TAB = Registration(
    {**_PET_ACTION.descriptor, "model_exposable": True, "completion_contract": PET_COMPLETION},
    select_pet_tab, required_actions=("click",), target_predicate=requires_scope("inventory", guarded=True),
    required_version_properties=("inventory_presentation",),
    model_preconditions=("仅使用当前 /ui/xui 事实公布的目标、快照、客户端代次与绑定代次，"
                         "且目标的 operations 包含 ui.select_pet_tab。",),
)
INVENTORY_PET_TAB = Registration(
    {"name": "ui.inventory_pet_tab", "version": "1.0", "summary": _PET_DESCRIPTION,
     "parameters_schema": record({}), "completion_contract": PET_COMPLETION,
     "completion_contract_ref": {"name": PET_COMPLETION["contract_id"], "version": "1.0"}},
    fixed_pet_goal, required_actions=("click",), target_predicate=SELECT_PET_TAB.target_predicate,
    required_version_properties=("inventory_presentation",), observation_profile=INVENTORY_PROFILE,
    allowed_behaviors=((PET_BEHAVIOR, "1.0"),), check_goal=check_pet_goal, model_replan=False,
    optional_knowledge=("framework.planner.observation_authority",),
)


def register(registry):
    for behavior in (INSPECT, PANEL, CONTROL, SELECT_PET_TAB):
        registry.add("behavior", behavior)
    registry.add("goal", INVENTORY_PET_TAB)
