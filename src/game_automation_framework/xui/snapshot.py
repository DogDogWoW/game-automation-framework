"""Bind bounded native facts to ordered XUI definitions and retain complete captures."""

from collections import OrderedDict, defaultdict
from copy import deepcopy
from datetime import datetime, timezone
import json
import re
from time import monotonic, perf_counter
from uuid import uuid4

from ..contracts import ApiFault
from ..contracts.xui_wire import GUARDED_ACTIONS, SNAPSHOT_CAPABILITY as CAPABILITY
from .binding import GUARDED_CLICK_PREFIX, binding_token

_MAX_NATIVE_NODES = 512
_MAX_BYTES = 4 * 1024 * 1024
_MAX_PAGE = 200
_STATUS = {"known", "unresolved", "unsupported", "unavailable", "error", "stale"}
_RESOURCE_TOKEN = re.compile(r"<[0-9]+::[^<>]+>")
_NATIVE_FIELDS = {"text": "text", "visible": "self_visible", "enabled": "enabled",
                  "selected": "selected", "value": "value", "checked": "checked",
                  "range": "range", "hasChildren": "hasChildren", "pagedChildren": "pagedChildren",
                  "controlName": "control_name", "index": "tab_index",
                  "effectiveVisible": "effective_visible"}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def _attribute(definition, name):
    return next((attr for attr in definition["attributes"] if attr["name"] == name), {})


def _matches_definition(record, definition):
    if definition.get("name") != record.get("class"):
        return False
    local = record.get("localId")
    if local is not None and _attribute(definition, "ID").get("value") != local:
        return False
    key = record.get("definitionKey")
    if key is not None:
        if _attribute(definition, "ButtonName").get("decoded") != f"STR:<20::{key}>":
            return False
    source = record.get("definitionRef")
    return source is None or source == definition.get("definition_ref")


def _children_in_scope(definition):
    for child in definition["children"]:
        if child.get("name") == "CONTROL":
            yield from _children_in_scope(child)
        elif child["type"] == "element":
            yield child


def _evidence(value, snapshot_at, *, source="native", status=None, diagnostic=None):
    result = {"value": value, "status": status or ("unavailable" if value is None else "known"),
              "source": source}
    if result["status"] == "known" and snapshot_at is not None:
        result["sampled_at"] = snapshot_at
    if diagnostic is not None:
        result["diagnostic"] = diagnostic
    return result


def _runtime(record, sampled_at, binding, parent_runtime):
    node = record["node"]
    runtime = {"role": node["role"], "interaction_types": [], "supported_operations": []}
    if isinstance(node.get("nativeOperations"), list):
        runtime["interaction_types"] = list(dict.fromkeys(node["nativeOperations"]))
    if record.get("guarded") is True and runtime["role"] == "tab" and binding in {"exact", "derived"}:
        runtime["supported_operations"] = ["select"]
        runtime["guarded_active_scope"] = True

    for wire, public in _NATIVE_FIELDS.items():
        if wire in record or wire in node:
            value = record.get(wire, node.get(wire))
            if public in {"hasChildren", "pagedChildren"}:
                runtime[public] = value
            elif public == "text" and isinstance(value, str) and _RESOURCE_TOKEN.fullmatch(value):
                runtime[public] = _evidence(None, None, status="unresolved",
                                            diagnostic="native_text_contains_resource_reference")
            else:
                source = "native_inventory_tab_registry" if public == "text" and record.get("definitionKey") else "native"
                runtime[public] = _evidence(value, sampled_at, source=source)
    # A hidden ancestor or hidden control is enough to prove invisibility.
    parent_visibility = parent_runtime.get("effective_visible", {}).get("value")
    self_visibility = runtime.get("self_visible", {}).get("value")
    if "effective_visible" not in runtime or runtime["effective_visible"]["status"] != "known":
        effective = False if False in (self_visibility, parent_visibility) else (
            True if self_visibility is True and (parent_visibility is True or record.get("parent") is None)
            else None
        )
        runtime["effective_visible"] = _evidence(effective, sampled_at, source="native_parent_chain")
    runtime["visible"] = deepcopy(runtime.get("self_visible") or _evidence(None, None))
    runtime.setdefault("self_visible", _evidence(None, None))
    for name in ("in_viewport", "occluded"):
        runtime[name] = _evidence(None, None, status="unsupported")
    for name, item in record.get("fields", {}).items():
        if (name in {"role", "interaction_types", "supported_operations", "guarded_active_scope"} or
                not isinstance(item, dict) or item.get("status") not in _STATUS):
            continue
        # An explicit known-null sample is distinct from a missing wire value.
        runtime[name] = _evidence(
            item.get("value"), sampled_at if item.get("sampled") is True else None,
            source=item.get("source", "native"), status=item["status"],
            diagnostic=item.get("diagnostic"),
        )
    if isinstance(record.get("coverage"), dict):
        runtime["coverage"] = deepcopy(record["coverage"])
    return runtime


def bind_snapshot(definition, native, *, client_epoch, scope, sampled_at=None, timings=None):
    """Bind only unique candidates within the observed parent instance."""
    records = native.get("nodes")
    if not isinstance(records, list) or len(records) > _MAX_NATIVE_NODES:
        raise ApiFault("EVIDENCE_GAP", "XUI capture exceeded the native node limit")
    root = definition["root"]
    snapshot_id = uuid4().hex
    sampled_at = sampled_at or utc_now()
    instances = {}
    children = defaultdict(list)
    normalization_ms = 0.0
    for index, record in enumerate(records):
        node = record.get("node") if isinstance(record, dict) else None
        identity = node.get("id") if isinstance(node, dict) else None
        parent = record.get("parent") if identity else None
        generation = record.get("generation") if identity else None
        if (not isinstance(identity, str) or not identity or identity in instances or
                not isinstance(node.get("role"), str) or parent is not None and parent not in instances or
                type(generation) is not int or generation < 0):
            raise ApiFault("EVIDENCE_GAP", "XUI capture has invalid instance identity or parent ordering")
        parent_instance = instances.get(parent)
        definitions = (root,) if parent is None else (
            _children_in_scope(parent_instance[0]) if parent_instance[0] is not None else ()
        )
        candidates = [item for item in definitions if _matches_definition(record, item)]
        bound = candidates[0] if len(candidates) == 1 else None
        if bound is None:
            status = "ambiguous" if candidates else "unbound"
        else:
            status = "exact" if record.get("binding") == "exact" and record.get("definitionRef") else "derived"
        ref = f"n{index + 1}"
        normalization = perf_counter()
        runtime = _runtime(record, sampled_at, status,
                           parent_instance[1]["runtime"] if parent_instance else {})
        normalization_ms += (perf_counter() - normalization) * 1000
        item = {"node_ref": ref, "binding_generation": generation, "source_ref_status": status,
                "native_node_id": identity, "runtime": runtime}
        if parent_instance is not None:
            item["parent_ref"] = parent_instance[1]["node_ref"]
        if status == "ambiguous":
            item["definition_candidates"] = [candidate["definition_ref"] for candidate in candidates]
        if bound is None:
            item.update(type="element", name=record.get("class") or node["role"], attributes=[])
        instances[identity] = (bound, item)
        children[parent].append(identity)

    def render(static, parent):
        item = deepcopy({key: value for key, value in static.items() if key != "children"})
        if parent is not None:
            item.update(instances[parent][1])
        item["children"] = render_children(static["children"], parent) if parent is not None else [
            render(child, None) for child in static["children"]
        ]
        return item

    def render_children(definitions, parent):
        by_definition = defaultdict(list)
        dynamic = []
        for identity in children[parent]:
            bound, item = instances[identity]
            if bound is None:
                dynamic.append({**item, "children": render_children((), identity)})
            else:
                by_definition[bound["definition_ref"]].append(identity)
        def render_static(nodes):
            for static in nodes:
                if static.get("name") == "CONTROL":
                    wrapper = deepcopy({key: value for key, value in static.items() if key != "children"})
                    wrapper["children"] = list(render_static(static["children"]))
                    yield wrapper
                else:
                    matches = by_definition.get(static.get("definition_ref"), ())
                    yield from (render(static, identity) for identity in matches or (None,))

        return list(render_static(definitions)) + dynamic

    rendering = perf_counter()
    roots = children[None]
    if len(roots) == 1 and instances[roots[0]][0] is root:
        tree = render(root, roots[0])
    else:
        tree = render(root, None)
        tree["children"].extend(
            render(root, identity) if instances[identity][0] is root else
            {**instances[identity][1], "children": render_children((), identity)}
            for identity in roots
        )
    if timings is not None:
        timings["normalization_ms"] = normalization_ms
        timings["render_ms"] = (perf_counter() - rendering) * 1000
    source = deepcopy(definition["source"])
    consistency = native.get("consistency")
    snapshot = {"id": snapshot_id, "client_epoch": client_epoch, "captured_at": sampled_at,
                "scope": scope,
                "consistency": consistency if consistency in {"atomic", "version_checked", "unstable"}
                else "best_effort"}
    for key in ("source_bundle_hash", "value_parser_version", "semantic_registry_version",
                "control_registry_version", "resource_version", "language"):
        if source.get(key) is not None:
            snapshot[key] = source[key]
    return {"schema_version": "xui-filled/1.0", "schema_revision": 1, "snapshot": snapshot, "root": tree,
            "source": source, "diagnostics": deepcopy(definition["diagnostics"])}


def _instances(node):
    if "node_ref" in node:
        yield node
    for child in node["children"]:
        yield from _instances(child)


class SnapshotStore:
    def __init__(self, *, limit=16, ttl=30):
        self.limit = limit
        self.ttl = ttl
        self.records = OrderedDict()
        self.cursors = OrderedDict()
        self.sequences = {}

    def add(self, scope, context, document, native_coverage, modal=None, timings=None):
        sequence = self.sequences.get(scope, 0) + 1
        document = {**document, "snapshot": {**document["snapshot"], "sequence": sequence}}
        started = perf_counter()
        if len(json.dumps(document, ensure_ascii=False).encode("utf-8")) > _MAX_BYTES:
            raise ApiFault("EVIDENCE_GAP", "XUI capture exceeded the retained byte limit")
        serialized = perf_counter()
        ref = document["snapshot"]["id"]
        self.records[ref] = (scope, context, deepcopy(document), deepcopy(native_coverage),
                             modal, monotonic() + self.ttl)
        self.sequences[scope] = sequence
        if timings is not None:
            timings["snapshot_size_serialize_ms"] = (serialized - started) * 1000
            timings["snapshot_copy_ms"] = (perf_counter() - serialized) * 1000
        while len(self.records) > self.limit:
            self.records.popitem(last=False)
        return ref

    def get(self, ref, *, scope=None, client_epoch=None):
        record = self.records.get(ref)
        if (record is None or record[-1] <= monotonic() or
                client_epoch is not None and record[2]["snapshot"]["client_epoch"] != client_epoch):
            raise ApiFault("SNAPSHOT_EXPIRED", "XUI snapshot expired. Request a fresh observation.")
        if scope is not None and scope != record[0]:
            raise ApiFault("INVALID_ARGUMENT", "XUI snapshot belongs to a different scope")
        return record

    def invalidate(self):
        self.records.clear()
        self.cursors.clear()

    def page(self, ref, *, scope, client_epoch, view="filled", fields=(), max_items=32, cursor=None, match=None):
        if (view not in {"full", "filled", "presentation"} or type(max_items) is not int
                or not 1 <= max_items <= _MAX_PAGE or match is not None and view != "presentation"):
            raise ApiFault("INVALID_ARGUMENT", "Invalid XUI view or page size")
        _scope, context, document, native, modal, _expiry = self.get(
            ref, scope=scope, client_epoch=client_epoch,
        )
        bindings = list(_instances(document["root"]))
        fields = tuple(sorted(set(fields)))
        key = ref, scope, view, fields, max_items, tuple(sorted((match or {}).items()))
        offset = 0
        if cursor is not None:
            token = self.cursors.get(cursor)
            if token is None:
                raise ApiFault("CURSOR_EXPIRED", "XUI page cursor expired")
            if token[0] != key:
                raise ApiFault("INVALID_ARGUMENT", "XUI cursor belongs to a different query")
            offset = token[1]
        if view == "presentation":
            from .presentation import presented_matches

            matches = presented_matches(bindings, match or {}, fields)
        else:
            matches = bindings
        selected = {node["node_ref"] for node in matches[offset:offset + max_items]}
        captured = {name for node in bindings for name, value in node["runtime"].items()
                    if not isinstance(value, dict) or value.get("status") != "unsupported"}

        def project(node):
            out = {name: deepcopy(value) for name, value in node.items()
                   if name not in {"children", "runtime", "native_node_id"}}
            if node.get("node_ref") in selected:
                out["native_node_id"] = node["native_node_id"]
                out["runtime"] = {name: deepcopy(value) for name, value in node["runtime"].items()
                                  if not fields or name in fields or
                                  name in {"role", "interaction_types", "supported_operations",
                                           "guarded_active_scope"}}
            out["children"] = [project(child) for child in node["children"]]
            return out

        next_cursor = None
        if offset + max_items < len(matches):
            next_cursor = uuid4().hex
            self.cursors[next_cursor] = (key, offset + max_items)
            while len(self.cursors) > self.limit * _MAX_NATIVE_NODES:
                self.cursors.popitem(last=False)
        coverage = {"complete": native.get("complete") is True and not offset and next_cursor is None,
                    "source_complete": native.get("complete") is True, "offset": offset,
                    "returned": len(selected), "total": len(matches) if native.get("complete") else None,
                    "captured": len(bindings), "scope": scope, "next_cursor": next_cursor,
                    "missing_fields": sorted(set(fields) - captured)}
        if type(native.get("candidates_complete")) is bool:
            coverage["candidates_complete"] = native["candidates_complete"]
        if native.get("capture_domain"):
            coverage["capture_domain"] = native["capture_domain"]
        if native.get("reason"):
            coverage["reason"] = native["reason"]
        if view == "presentation":
            result = {"schema_version": "xui-presentation/1.0", "snapshot": deepcopy(document["snapshot"]),
                      "observed_matches": len(matches), "matches": matches[offset:offset + max_items]}
        else:
            result = {**deepcopy({name: part for name, part in document.items() if name != "root"}),
                      "root": project(document["root"])}
        if view == "filled":
            result.pop("diagnostics", None)
        return {"context_ref": context, "snapshot_ref": ref, "document": result,
                "coverage": coverage, "next_cursor": next_cursor, "modal": modal}

    def delta(self, base_ref, target_ref, *, scope, client_epoch):
        _, context, target, target_coverage, _, _ = self.get(target_ref, scope=scope, client_epoch=client_epoch)
        sequence = target["snapshot"]["sequence"]
        result = {"base_snapshot_id": base_ref, "target_snapshot_id": target_ref, "sequence": sequence,
                  "changed_refs": [], "removed_refs": [], "event_gap": True, "rebuild_required": True}
        try:
            _, previous_context, base, base_coverage, _, _ = self.get(base_ref, scope=scope, client_epoch=client_epoch)
        except ApiFault as error:
            if error.code != "SNAPSHOT_EXPIRED":
                raise
            return result
        if (previous_context != context or base["snapshot"]["sequence"] + 1 != sequence
                or target["snapshot"]["captured_at"] < base["snapshot"]["captured_at"]):
            return result
        result["event_gap"] = False
        if (not base_coverage.get("complete") or not target_coverage.get("complete")
                or any(doc["snapshot"]["consistency"] == "unstable" for doc in (base, target))):
            return result
        old = {node["native_node_id"]: node for node in _instances(base["root"])}
        new = {node["native_node_id"]: node for node in _instances(target["root"])}

        def facts(node):
            values = {name: value for name, value in node.items() if name not in {"children", "runtime"}}
            values["runtime"] = {
                name: {k: v for k, v in value.items() if k != "sampled_at"}
                if isinstance(value, dict) and "status" in value else value
                for name, value in node["runtime"].items()
            }
            return values

        result["rebuild_required"] = False
        result["changed_refs"] = [node["node_ref"] for key, node in new.items()
                                  if key not in old or facts(node) != facts(old[key])]
        result["removed_refs"] = [node["node_ref"] for key, node in old.items() if key not in new]
        return result

    def action(self, ref, *, client_epoch, context, node_ref, binding_generation, expected_binding):
        _, observed_context, document, _, modal, _expiry = self.get(ref, client_epoch=client_epoch)
        node = next((node for node in _instances(document["root"]) if node["node_ref"] == node_ref), None)
        if (node is None or observed_context != context or
                type(binding_generation) is not int or node["binding_generation"] != binding_generation):
            raise ApiFault("STALE_CONTEXT", "XUI action reference or binding generation changed")
        if expected_binding != binding_token(node["native_node_id"], binding_generation):
            raise ApiFault("STALE_CONTEXT", "Guarded XUI action identity changed")
        if modal or document["snapshot"]["consistency"] == "unstable":
            raise ApiFault("PRECONDITION_FAILED", "The XUI snapshot is blocked or unstable")
        if "select" not in node["runtime"]["supported_operations"]:
            raise ApiFault("UNSUPPORTED_CAPABILITY", "XUI node has no guarded select operation")
        return {"kind": "click", "node": f"{GUARDED_CLICK_PREFIX}{node['native_node_id']}"}
