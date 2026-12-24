"""Driver discovery, instance binding and loss-aware native calls."""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import json
import math
import re
from time import get_clock_info, perf_counter
from typing import TYPE_CHECKING, Callable
from uuid import uuid4
from zipfile import BadZipFile

from ..ports import ClientVersion
from ..contracts import ApiFault
from ..contracts.xui_wire import (GUARDED_ACTIONS as _XUI_GUARDED, GUARDED_CLICK_PREFIX,
                                  SNAPSHOT_CAPABILITY as _XUI_SNAPSHOT)
from ._pipe import Connection, NativeError, open_pipe

if TYPE_CHECKING:
    from ..xui.snapshot import SnapshotStore

_SAMPLE_CLOCK_RESOLUTION = get_clock_info("perf_counter").resolution
_VERSION = {"major": 1, "minor": 2}
_SAMPLE_AGE = "state.read.sample_age"
_POSE_FIELDS = {"/position", "/position/x", "/position/y", "/details/actor_motion/moving"}
_TERMINAL = ["action.observed", "action.dispatched", "action.failed", "action.rejected"]
_TRACE_LIMIT = 256
# A move can collect native stop evidence for 800 ms after key release.
_TERMINAL_GRACE = 0.9
_WAIT_REPLY_GRACE = 0.1
_STATUS_RESERVE = 0.25
_FIELDS = {
    "actor.position": "/position",
    "actor.action_state": "/currentAction",
    "actor.hp": "/details/vitals/hp",
    "actor.mp": "/details/vitals/mp",
    "actor.moving": "/details/actor_motion/moving",
    "scene.kind": "/scene",
}
_STATE_FIELDS = {*_FIELDS.values(), "/character", "/details", "/modal", "/windows",
                 "/position/x", "/position/y", "/details/actor_motion",
                 "/details/vitals",
                 "/details/vitals/hp/current", "/details/vitals/hp/max",
                 "/details/vitals/mp/current", "/details/vitals/mp/max"}
_CONTEXT_PATHS = ("/scene", "/character")
_POINTER = re.compile(r"/(?:[^~]|~[01])*")
_UI_CONTENT_KEYS = {"node", "value", "checked", "range", "panel", "slot"}
_UI_NODE_KEYS = {"id", "role", "control_name", "text", "visible", "enabled", "selected", "hasChildren",
                 "pagedChildren", "actions", "interaction_types"}
_UI_NODE_ALIASES = {"controlName": "control_name", "nativeOperations": "interaction_types"}
_UI_FIELDS = ({f"/{key}" for key in _UI_CONTENT_KEYS}
              | {f"/node/{key}" for key in _UI_NODE_KEYS} | {"/value/windowName"})
_UI_NODE_FIELDS = {"/node", "/node/id", "/node/role", "/node/hasChildren", "/node/actions"}
_UI_NATIVE_VALUE_KEYS = {"nativeId", "nativeClass", "nativeEvent", "nativeCoverage", "popupType", "layout", "nameSource"}
_XUI_TEXT_REF = re.compile(r"<[0-9]+::[0-9]+>")
_NATIVE_QUERIES = ("panel.read", "panels.read", "ui.find", "ui.read", "ui.tree")
_COMPONENT_FIELDS = {
    "gameId": "game_id", "gameVersion": "game_version", "driverId": "driver_id",
    "driverVersion": "driver_version", "backendId": "backend_id", "backendVersion": "backend_version",
}


async def _open_named_pipe(config, limit):
    return await open_pipe(config["pipe"], limit)


def component_scope(config, session, info):
    configured = {key: config[key] for key in _COMPONENT_FIELDS.values() if key in config}
    configured["driver_id"] = info["driver"]
    negotiated = {}
    for name, source in (("session", session), ("info", info)):
        identity = source.get("identity", {})
        if not isinstance(identity, dict):
            raise ApiFault("VERSION_MISMATCH", "Invalid Driver component identity", {"source": name})
        for native, field in _COMPONENT_FIELDS.items():
            if native not in identity:
                continue
            value = identity[native]
            if not isinstance(value, str) or not value.strip() or len(value) > 128:
                raise ApiFault("VERSION_MISMATCH", "Invalid Driver component identity", {"field": field, "source": name})
            expected = negotiated.get(field, configured.get(field))
            if expected is not None and value != expected:
                raise ApiFault("VERSION_MISMATCH", "Driver component identity disagrees with the target",
                               {"field": field, "expected": expected, "actual": value, "source": name})
            negotiated[field] = value
    protocol = session["apiVersion"]
    return {**configured, **negotiated, **{key: config[key] for key in ("knowledge_package_version",) if key in config},
            "protocol_version": f"{protocol['major']}.{protocol['minor']}.0"}


def _wire_version(value):
    if isinstance(value, dict):
        pair = value.get("major"), value.get("minor")
        if all(type(n) is int and n >= 0 for n in pair):
            return pair
    return None


def _check_protocol(session, info):
    # Compare wire versions independently of product releases and optional metadata.
    if _wire_version(session.get("apiVersion")) != _wire_version(_VERSION):
        raise ApiFault("VERSION_MISMATCH", "Agent API 1.2 is required")
    native = _wire_version(session.get("driverApiVersion"))
    if native is None or native != _wire_version(info.get("api")):
        raise ApiFault("VERSION_MISMATCH", "native handshake driver API does not match")


def _negotiated_info(session, info):
    """Only advertise what the same instance reported on both discovery calls."""
    result = dict(info)
    negotiated = _wire_version(session.get("apiVersion"))
    result["apiVersion"] = None if negotiated is None else {"major": negotiated[0], "minor": negotiated[1]}
    for key in ("capabilities", "eventKinds", "eventCapabilities", "actionCapabilities", "extensions"):
        result[key] = [item for item in info.get(key, ()) if item in session.get(key, ())]
    roles = {item["role"]: item.get("fields") or () for item in session.get("uiReadCapabilities") or ()
             if isinstance(item, dict) and isinstance(item.get("role"), str)}
    result["uiReadCapabilities"] = [
        {**item, "fields": [field for field in item.get("fields") or () if field in roles[item["role"]]]}
        for item in info.get("uiReadCapabilities") or () if isinstance(item, dict) and item.get("role") in roles
    ]
    return result


def _ui_role_fields(info):
    roles = {}
    for entry in info.get("uiReadCapabilities") or ():
        if not isinstance(entry, dict) or not isinstance(entry.get("role"), str):
            continue
        fields = roles.setdefault(entry["role"], set())
        for name in entry.get("fields") or ():
            if isinstance(name, str) and name:
                parts = name.split(".")
                if parts[0] not in _UI_CONTENT_KEYS:
                    continue
                if len(parts) >= 2 and parts[0] == "node":
                    parts[1] = _UI_NODE_ALIASES.get(parts[1], parts[1])
                if len(parts) >= 2 and ((parts[0] == "node" and parts[1] not in _UI_NODE_KEYS)
                                        or (parts[0] == "value" and parts[1] in _UI_NATIVE_VALUE_KEYS)):
                    continue
                fields.update("/" + "/".join(parts[:index]) for index in range(1, len(parts) + 1))
    if "ui.item_tooltip_text" in info.get("capabilities", ()):
        roles.setdefault("window", set()).update(("/value", "/value/text"))
    if "ui.native_choice_state" in info.get("capabilities", ()):
        roles.setdefault("radio_group", set()).update(("/value", "/value/selectedIndex"))
        roles.setdefault("checkbox", set()).add("/checked")
    return roles


def _public_ui_node(node, resource_node_prefix):
    if not isinstance(node, dict):
        return node
    projected = {key: value for key, value in node.items() if key in _UI_NODE_KEYS}
    projected.update({public: node[native] for native, public in _UI_NODE_ALIASES.items() if native in node})
    if (resource_node_prefix and str(projected.get("id", "")).startswith(resource_node_prefix)
            and isinstance(projected.get("text"), str) and _XUI_TEXT_REF.search(projected["text"])):
        projected.pop("text")
    return projected


def _public_ui_content(content, resource_node_prefix):
    if not isinstance(content, dict) or "node" not in content:
        return content
    result = {key: value for key, value in content.items() if key in _UI_CONTENT_KEYS}
    result["node"] = _public_ui_node(content["node"], resource_node_prefix)
    raw_value = content.get("value")
    if isinstance(raw_value, dict) and _UI_NATIVE_VALUE_KEYS.intersection(raw_value):
        value = {key: item for key, item in raw_value.items() if key not in _UI_NATIVE_VALUE_KEYS}
        if raw_value.get("nameSource") == "native_layout_name":
            if isinstance(result["node"], dict) and result["node"].get("text") == value.get("windowName"):
                result["node"].pop("text", None)
            value.pop("windowName", None)
        if isinstance(value.get("text"), str) and _XUI_TEXT_REF.search(value["text"]):
            value.pop("text")
        if value:
            result["value"] = value
        else:
            result.pop("value")
    return result


def _matches_event_fields(expected, actual):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and _matches_event_fields(value, actual[key]) for key, value in expected.items()
        )
    return type(actual) is type(expected) and actual == expected


def _local_event(event, wire_to_local):
    kind = event["kind"]
    local = wire_to_local.get(kind, kind)
    return event if kind == local else dict(event, kind=local, nativeKind=kind)


def _ref(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _field(snapshot, path, declared):
    value = snapshot
    if not path.startswith("/"):
        return {"availability": "unsupported", "reason": "field has no native mapping"}
    for token in path[1:].split("/"):
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, list) and key.isascii() and key.isdecimal() and int(key) < len(value):
            value = value[int(key)]
        elif path in declared:
            return {"availability": "unknown", "reason": "field absent from this native snapshot"}
        else:
            return {"availability": "unsupported", "reason": "field has no native mapping"}
    if value is None and path == "/value/selectedIndex":
        node = snapshot.get("node")
        if isinstance(node, dict) and node.get("role") == "radio_group":
            return {"availability": "known", "value": None}
    return _native_value(path, value)


def _native_value(path, value):
    if value is None and path not in {"/modal", "/currentAction"}:
        return {"availability": "unknown", "reason": "native value unavailable"}
    return {"availability": "known", "value": value}


def _fault(error, effect=False):
    if isinstance(error, NativeError):
        if error.code == "event_source_gap":
            return ApiFault("RESULT_UNKNOWN" if effect else "SOURCE_UNAVAILABLE", str(error),
                            {"native_error": error.error, "reason": error.code, "retire_instance": True})
        code = {
            "INSTANCE_CHANGED": "STALE_CONTEXT",
            "INCOMPATIBLE_API": "VERSION_MISMATCH",
            "INVALID_PARAMS": "INVALID_ARGUMENT",
            "INVALID_CURSOR": "CURSOR_EXPIRED",
            "CURSOR_EXPIRED": "CURSOR_EXPIRED",
            "ACTION_BUSY": "CONTROL_BUSY",
            "ACTION_LIMIT": "CONTROL_BUSY",
            "ACTION_CONFLICT": "IDEMPOTENCY_CONFLICT",
            "ACTION_EXPIRED": "RESULT_UNKNOWN",
            "ACTION_UNKNOWN": "RESULT_UNKNOWN",
            "OUTCOME_UNKNOWN": "RESULT_UNKNOWN",
            "MOVE_NOT_PENDING": "PRECONDITION_FAILED",
            "ACTION_NOT_PENDING": "PRECONDITION_FAILED",
            "ACTION_NOT_CANCELLABLE": "PRECONDITION_FAILED",
            "NOT_SUPPORTED": "UNSUPPORTED_CAPABILITY",
            "UNSUPPORTED": "UNSUPPORTED_CAPABILITY",
            "not_found": "NOT_FOUND",
            "room_mismatch": "STALE_CONTEXT",
            "stale_node": "STALE_CONTEXT",
        }.get(error.code, "RESULT_UNKNOWN" if effect else "SOURCE_UNAVAILABLE")
        return ApiFault(code, str(error), {"native_error": error.error})
    if effect:
        return ApiFault("RESULT_UNKNOWN", "native receipt unavailable", {"reason": str(error)})
    code = "DEADLINE_EXCEEDED" if isinstance(error, TimeoutError) else "SOURCE_UNAVAILABLE"
    return ApiFault(code, "native driver unavailable", {"reason": str(error)}, retryable=True)


@dataclass
class _Subscription:
    kinds: tuple[str, ...]
    cursor: int | None = None
    events: deque = field(default_factory=deque)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    gap: dict | None = None
    pending_bytes: int = 0
    confirmed: bool = False
    data: dict | None = None
    source_interval_ms: int | None = None
    sample_kinds: frozenset = field(default_factory=frozenset)
    sampling_after: int | None = None
    bindings: dict = field(default_factory=dict)
    wire_to_local: dict = field(default_factory=dict)
    delivered_cursor: int = -1

    def params(self, name, cursor):
        params = {"subscriptionId": name, "kinds": tuple(self.wire_to_local) or self.kinds}
        if cursor is not None:
            params["cursor"] = cursor
        if self.data is not None:
            params["data"] = self.data
        if self.source_interval_ms is not None:
            params["sourceIntervalMs"] = self.source_interval_ms
        return params

    def confirm_sampling(self, name, ack, cursor):
        after = ack.get("samplingAfter") if isinstance(ack, dict) else None
        if not self.sample_kinds:
            return not isinstance(ack, dict) or not {"samplingAfter", "samplingReady", "sourceIntervalMs"}.intersection(ack)
        if (type(after) is not int or after < cursor or self.sampling_after is not None and after < self.sampling_after
                or ack.get("samplingReady") is not False or ack.get("subscriptionId") != name
                or type(ack.get("cursor")) is not int or ack["cursor"] != cursor
                or type(ack.get("sourceIntervalMs")) is not type(self.source_interval_ms)
                or ack.get("sourceIntervalMs") != self.source_interval_ms
                or not _matches_event_fields(self.data, ack.get("data"))
                or not _matches_event_fields(ack.get("data"), self.data)
                or not isinstance(ack.get("kinds"), (tuple, list))
                or not all(isinstance(kind, str) for kind in ack["kinds"])
                or sorted(ack["kinds"]) != sorted(self.wire_to_local or self.kinds)):
            return False
        self.sampling_after = after
        return True

    def view(self, event, connected):
        wire_kind = event["kind"]
        self.delivered_cursor = max(self.delivered_cursor, event["eventSeq"])
        if wire_kind in self.sample_kinds:
            event = dict(event, samplingReady=(connected and self.gap is None and self.sampling_after is not None
                                               and event["eventSeq"] > self.sampling_after))
        return _local_event(event, self.wire_to_local)

    def push(self, event, size):
        if event.get("kind") == "events.gap":
            self.gap = event
        elif self.gap is None:
            seq = event.get("eventSeq")
            if (event.get("kind") not in (self.wire_to_local or self.kinds) or type(seq) is not int or seq < 0
                    or self.data is not None and not _matches_event_fields(self.data, event.get("data"))
                    or self.cursor is not None and seq <= self.cursor
                    or self.events and seq <= self.events[-1][0]["eventSeq"]):
                return
            if len(self.events) >= 128 or self.pending_bytes + size > 2 * 1024 * 1024:
                self.gap = {"kind": "events.gap", "eventSeq": self.cursor, "subscriptionId": event.get("subscriptionId"),
                            "data": {"reason": "adapter_buffer_overflow", "latestCursor": event["eventSeq"]}}
            else:
                self.events.append((event, size))
                self.pending_bytes += size
        self.changed.set()

    def mark_gap(self, name, reason, latest=None):
        self.push({"subscriptionId": name, "kind": "events.gap", "eventSeq": self.cursor,
                   "data": {"reason": reason, "latestCursor": latest}}, 0)



def _event_bindings(version, kinds, data):
    bindings = {kind: version.bind_event(kind, data) for kind in kinds} if version.bind_event else {}
    wire = {bindings[kind]["binding"]["kind"] if bindings.get(kind) else kind: kind for kind in kinds}
    if len(wire) != len(kinds):
        raise ApiFault("UNSUPPORTED_CAPABILITY", "Several requested events share a wire binding")
    return bindings, wire


def _sample_kinds(subscription, session, info):
    samples = set()
    limits = []
    for kind in subscription.wire_to_local or subscription.kinds:
        capabilities = [next((item for item in source.get("eventCapabilities") or ()
                              if isinstance(item, dict) and item.get("kind") == kind), {})
                        for source in (session, info)]
        delivery = [item.get("delivery") for item in capabilities]
        if "sample" not in delivery:
            continue
        if delivery != ["sample", "sample"]:
            raise ApiFault("UNSUPPORTED_CAPABILITY", "Sampling was not negotiated", {"event_kind": kind})
        if not isinstance(subscription.data, dict) or not subscription.data:
            raise ApiFault("INVALID_ARGUMENT", "Sampling requires an explicit event target", {"event_kind": kind})
        samples.add(kind)
        limits = [item.get("sourceIntervalMs") for item in capabilities]
    interval = subscription.source_interval_ms
    if interval is not None and (len(subscription.kinds) != 1 or not samples or type(interval) is not int
            or not all(isinstance(limit, dict) and type(limit.get("minimum")) is int
                       and type(limit.get("maximum")) is int and limit["minimum"] <= interval <= limit["maximum"]
                       for limit in limits)):
        raise ApiFault("INVALID_ARGUMENT", "Unsupported sampling interval", {"event_kinds": subscription.kinds})
    return frozenset(samples)


@dataclass
class _Target:
    config: dict
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    connection: Connection | None = None
    session: dict | None = None
    info: dict | None = None
    version: ClientVersion = field(default_factory=ClientVersion)
    component_identity: dict = field(default_factory=dict)
    version_error: dict | None = None
    snapshots: OrderedDict = field(default_factory=OrderedDict)
    subscriptions: dict[str, _Subscription] = field(default_factory=dict)
    source_gap: dict | None = None
    identity: tuple | None = None
    context: str | None = None
    traces: deque = field(default_factory=lambda: deque(maxlen=_TRACE_LIMIT))
    trace_drops: OrderedDict = field(default_factory=OrderedDict)
    xui_source: Callable[[str], dict] | None = None
    xui_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _xui_snapshots: SnapshotStore | None = None

    @property
    def xui_snapshots(self):
        if self._xui_snapshots is None:
            from ..xui.snapshot import SnapshotStore

            self._xui_snapshots = SnapshotStore()
        return self._xui_snapshots

    def invalidate_xui(self):
        if self._xui_snapshots is not None:
            self._xui_snapshots.invalidate()

    def trace(self, span):
        if len(self.traces) == self.traces.maxlen:
            operation_id = self.traces[0]["operation_id"]
            self.trace_drops[operation_id] = self.trace_drops.pop(operation_id, 0) + 1
            if len(self.trace_drops) > _TRACE_LIMIT:
                self.trace_drops.popitem(last=False)
        self.traces.append(span)

    @property
    def reference(self):
        return {"environment_id": self.config["environment_id"], "client_instance_id": self.session["instanceId"]}

    def retire_source(self, event=None):
        if self.source_gap is not None:
            return
        self.source_gap = dict((event or {}).get("data", {}), sourceGap=True, retireInstance=True,
                               reason="event_source_gap")
        self.invalidate_xui()
        self.snapshots.clear()
        self.context = None
        for name, sub in self.subscriptions.items():
            sub.push({"subscriptionId": name, "kind": "events.gap",
                      "eventSeq": (event or {}).get("eventSeq", sub.cursor),
                      "data": dict(self.source_gap, cursor=sub.cursor)}, 0)

    def require_source(self):
        if self.source_gap is not None:
            raise ApiFault("SOURCE_UNAVAILABLE", "Event source lost; retire this instance",
                           {"reason": "event_source_gap", "retire_instance": True, "native_action_sent": False,
                            "native_error": {"code": "event_source_gap"}})

    def event(self, event, size):
        if self.source_gap is not None:
            return
        if event.get("kind") == "events.gap" and event.get("data", {}).get("sourceGap") is True:
            self.retire_source(event)
            return
        subscription = self.subscriptions.get(event.get("subscriptionId"))
        if subscription is not None:
            had_gap = subscription.gap is not None
            subscription.push(event, size)
            if not had_gap and subscription.gap is not None:
                self.invalidate_xui()

    def action_feature(self, kind, suffix, option=None):
        entry = self.version.contract_actions.get(kind)
        if not entry:
            return False
        if option and option in entry.get("options", {}):
            return entry["options"][option] is True
        wire = entry["binding"]["kind"]
        feature = f"act.{wire}.{suffix}"
        return feature in self.session.get("capabilities", ()) and feature in self.info.get("capabilities", ())

    def has_xui_capability(self, capability):
        if capability == _XUI_SNAPSHOT:
            return capability in self.version.reads
        if capability == _XUI_GUARDED:
            return self.action_feature("click", "guard_inventory_generation")
        return (capability in self.session.get("capabilities", ()) and
                capability in self.info.get("capabilities", ()))

    def xui_layouts(self):
        read = self.version.reads.get(_XUI_SNAPSHOT)
        return read.contract["options"]["limits"]["layout"]["enum"] if read else ()

    def supports_read(self, read):
        name = read.contract["binding"]["name"]
        return all(any(item.get("name") == name for item in source.get("extensions", ()))
                   for source in (self.session, self.info))

    def xui_scopes(self):
        layouts = self.xui_layouts()
        return {name: path for name, path in self.version.xui_scopes.items() if path in layouts}

    def xui_definition(self, path):
        if self.xui_source is None:
            self.xui_source = self.version.xui_definition_source(self.config)
        return self.xui_source(path)

    @property
    def sampling_freshness(self):
        return (_SAMPLE_AGE in self.session.get("capabilities", ())
                and _SAMPLE_AGE in self.info.get("capabilities", ()))

    @property
    def state_fields(self):
        return _STATE_FIELDS | self.version.state_fields | set(self.version.field_aliases.values())

    @property
    def context_paths(self):
        return _CONTEXT_PATHS + self.version.context_paths

    @property
    def pose_fields(self):
        return _POSE_FIELDS | self.version.sampled_fields

    def context_for(self, snapshot):
        return self.context_for_identity(tuple(_field(snapshot, path, ()).get("value")
                                               for path in self.context_paths))

    def context_for_identity(self, identity):
        if self.context is None or identity != self.identity:
            self.identity = identity
            self.context = uuid4().hex
        return self.context


class DriverAdapter:
    verifies_submission_context = True

    def __init__(self, targets, evidence, *, rpc_timeout_ms=2000, line_bytes=1024 * 1024, version_factory=None,
                 xui_enabled=True, open_stream=None):
        """An alternate backend validates its targets and opens the Agent API byte stream."""
        self.version_factory = version_factory
        self.xui_enabled = xui_enabled
        self.targets = [_Target(dict(config)) for config in targets]
        if open_stream is None:
            for target in self.targets:
                endpoint = target.config["pipe"]
                if not endpoint.lower().startswith("\\\\.\\pipe\\") or len(endpoint) <= 9:
                    raise ApiFault("INVALID_ARGUMENT", "driver endpoint must be a local named pipe")
            open_stream = _open_named_pipe
        self.open_stream = open_stream
        self.timeout = rpc_timeout_ms / 1000
        self.line_bytes = line_bytes
        self.evidence = evidence
        self.instances = {}
        self.timing_sinks = {}

    def track_operation_timing(self, operation_id, sink):
        self.timing_sinks[operation_id] = sink

    def untrack_operation_timing(self, operation_id):
        self.timing_sinks.pop(operation_id, None)

    def _trace(self, target, span):
        sink = self.timing_sinks.get(span["operation_id"])
        if sink is None:
            target.trace(span)
        else:
            sink(span)

    def _deadline(self, deadline=None):
        local = asyncio.get_running_loop().time() + self.timeout
        return local if deadline is None else min(deadline, local)

    async def close(self):
        await asyncio.gather(*(target.connection.close() for target in self.targets if target.connection))

    async def _connect(self, target, deadline, expected=None):
        async with asyncio.timeout_at(deadline):
            async with target.lock:
                if target.connection and not target.connection.closed:
                    if expected and target.reference["client_instance_id"] != expected:
                        raise ApiFault("TARGET_NOT_FOUND", "configured endpoint now refers to another instance")
                    return target.connection
                if target.connection is not None:
                    await target.connection.close()
                    target.connection = None
                reader, writer = await self.open_stream(target.config, self.line_bytes)
                connection = Connection(reader, writer, target.event, self.line_bytes)
                try:
                    session = None
                    cursors = {}
                    restore_subscriptions = False
                    if target.session and (expected is None or target.session["instanceId"] == expected):
                        prior = target.session
                        for name, subscription in target.subscriptions.items():
                            if subscription.confirmed and subscription.gap is None:
                                cursors[name] = subscription.cursor
                        params = {key: prior[key] for key in ("sessionId", "instanceId", "resumeToken", "cursor")}
                        params["subscriptionCursors"] = cursors
                        try:
                            session = await connection.call("session.resume", params, deadline)
                        except NativeError as error:
                            if error.code == "INVALID_PARAMS" and str(error) == "Unknown subscription ID" and cursors:
                                # The server can discard an expired subscription before its gap is delivered.
                                params.pop("subscriptionCursors")
                                session = await connection.call("session.resume", params, deadline)
                                restore_subscriptions = True
                            elif error.code == "INSTANCE_CHANGED":
                                if expected is not None:
                                    raise ApiFault("STALE_CONTEXT", "driver instance changed") from error
                            elif error.code != "SESSION_EXPIRED":
                                raise
                    resumed = session is not None
                    if not resumed:
                        target.invalidate_xui()
                        target.snapshots.clear()
                        for name, subscription in target.subscriptions.items():
                            if subscription.confirmed and subscription.gap is None:
                                subscription.mark_gap(name, "native_session_lost")
                        session = await connection.call("session.open", {"apiVersions": [_VERSION]}, deadline)
                    info = await connection.call("info", {}, deadline)
                    _check_protocol(session, info)
                    instance = session.get("instanceId")
                    if not isinstance(instance, str) or not instance:
                        raise ApiFault("SOURCE_UNAVAILABLE", "driver did not identify its instance")
                    if (expected and instance != expected or
                        target.config.get("expected_instance_id", instance) != instance):
                        raise ApiFault("STALE_CONTEXT", "configured driver instance does not match")
                    if resumed and any(session.get(key) != prior[key] for key in ("instanceId", "sessionId", "resumeToken")):
                        raise ApiFault("STALE_CONTEXT", "Driver resume response changed the original session identity")
                    if (info.get("driver") != target.config["expected_driver"] or
                        target.config.get("expected_build", info.get("build")) != info.get("build")):
                        raise ApiFault("VERSION_MISMATCH", "driver or build does not match target configuration")
                    identity = component_scope(target.config, session, info)
                    info = _negotiated_info(session, info)
                    info["session_capabilities"] = session.get("capabilities", ())
                    version = self.version_factory(target.config, info) if self.version_factory else ClientVersion()
                    if version.contract_modules:
                        catalog = {"schemaVersion": 1, "contracts": []}
                        for module in version.contract_modules:
                            page = await connection.call("extension", {
                                "name": "dnf.contracts", "version": {"major": 1, "minor": 0},
                                "args": {"module": module}}, deadline)
                            if (not isinstance(page, dict) or type(page.get("schemaVersion")) is not int
                                    or page["schemaVersion"] != 1
                                    or not isinstance(page.get("contracts"), list)):
                                raise ApiFault("VERSION_MISMATCH", "Unsupported contract catalog")
                            catalog["contracts"].extend(page["contracts"])
                        version = self.version_factory(target.config, {**info, "contracts": catalog})
                    key = (target.config["environment_id"], instance)
                    prior_target = self.instances.get(key)
                    if prior_target is not None and prior_target is not target:
                        raise ApiFault("VERSION_MISMATCH", "Two configured endpoints identify the same driver instance")
                    if not target.session or target.session["instanceId"] != instance:
                        target.source_gap = None
                        target.subscriptions.clear()
                        target.context = None
                        target.invalidate_xui()
                    elif resumed:
                        self._check_resumed_subscriptions(target, session, info, version, cursors, restore_subscriptions)
                        if restore_subscriptions:
                            await self._restore_subscriptions(target, connection, cursors, deadline)
                    if target.session is not None:
                        self.instances.pop((key[0], target.session["instanceId"]), None)
                    target.session, target.info, target.connection, target.version = session, info, connection, version
                    target.component_identity = identity
                    self.instances[key] = target
                    return connection
                except BaseException:
                    await connection.close()
                    raise

    @staticmethod
    def _check_resumed_subscriptions(target, session, info, version, cursors, restore):
        echoes = session.get("subscriptionCursors")
        acks = session.get("subscriptionAcks") or {}
        for name, cursor in cursors.items():
            sub = target.subscriptions.get(name)
            if sub is None or sub.gap is not None:
                continue
            try:
                bindings, wire = _event_bindings(version, sub.kinds, sub.data)
                available = (bindings == sub.bindings and set(wire).issubset(info["eventKinds"])
                             and _sample_kinds(sub, session, info) == sub.sample_kinds)
            except ApiFault:
                available = False
            if not available:
                sub.mark_gap(name, "native_capability_lost")
            elif not restore:
                echo = echoes.get(name) if isinstance(echoes, dict) else None
                if (type(echo) is not int or echo != cursor or not isinstance(acks, dict)
                        or not sub.confirm_sampling(name, acks.get(name), cursor)):
                    sub.mark_gap(name, "native_subscription_state_lost")
            if sub.gap is not None:
                target.invalidate_xui()

    @staticmethod
    async def _restore_subscriptions(target, connection, cursors, deadline):
        for name, cursor in cursors.items():
            subscription = target.subscriptions.get(name)
            if subscription is None or subscription.gap is not None:
                continue
            try:
                ack = await connection.call("events.subscribe", subscription.params(name, cursor), deadline)
                if (not isinstance(ack, dict) or type(ack.get("cursor")) is not int or ack["cursor"] != cursor
                        or ack.get("subscriptionId", name) != name or not subscription.confirm_sampling(name, ack, cursor)):
                    subscription.mark_gap(name, "native_subscription_state_lost")
            except NativeError as error:
                if error.code == "event_source_gap":
                    target.retire_source()
                    break
                if error.code != "CURSOR_EXPIRED":
                    subscription.mark_gap(name, "native_subscription_state_lost")
                else:
                    gap = error.error.get("gap", {})
                    subscription.push({"subscriptionId": name, "kind": "events.gap", "eventSeq": cursor,
                                       "data": dict(gap, reason="native_event_cursor_expired")}, 0)
            if subscription.gap is not None:
                target.invalidate_xui()

    async def _rpc(self, target, method, params, deadline, *, expected, effect=False, operation_id=None,
                   before_write=None, metrics=None):
        result = "received"
        if operation_id is not None and metrics is None:
            metrics = {}
        needs_source = (method not in ("action.status", "events.unsubscribe")
                        and not (method == "act" and params["action"]["kind"] in ("stop_action", "stop_move")))
        if needs_source:
            target.require_source()
        try:
            connection = await self._connect(target, deadline, expected)
        except (OSError, TimeoutError, NativeError) as error:
            if isinstance(error, NativeError) and error.code == "event_source_gap":
                target.retire_source()
            raise _fault(error, effect and method != "act") from error
        roundtrip = perf_counter()
        try:
            if needs_source:
                target.require_source()
            if method == "events.subscribe":
                if not params["kinds"]:
                    raise ApiFault("INVALID_ARGUMENT", "Subscribe requires explicit event kinds")
                subscription = target.subscriptions.get(params.get("subscriptionId"))
                if subscription is not None:
                    subscription.bindings, subscription.wire_to_local = _event_bindings(
                        target.version, subscription.kinds, subscription.data)
                    params = subscription.params(params["subscriptionId"], params.get("cursor"))
                missing = sorted(set(params["kinds"]).difference(target.info["eventKinds"]))
                if missing:
                    raise ApiFault("UNSUPPORTED_CAPABILITY", "Unnegotiated events", {"missing_event_kinds": missing})
                if subscription is not None:
                    subscription.sample_kinds = _sample_kinds(subscription, target.session, target.info)
            if asyncio.get_running_loop().time() >= deadline:
                raise ApiFault("DEADLINE_EXCEEDED", "deadline elapsed before native submission")
            if before_write is not None:
                return await connection.call(method, params, deadline, metrics, before_write=before_write)
            return await connection.call(method, params, deadline, metrics)
        except ApiFault:
            result = "not_sent"
            raise
        except asyncio.CancelledError:
            result = "cancelled"
            raise
        except (OSError, TimeoutError, NativeError) as error:
            result = "unavailable" if not isinstance(error, NativeError) else "native_error"
            if isinstance(error, NativeError) and error.code == "event_source_gap":
                target.retire_source()
            raise _fault(error, effect) from error
        finally:
            if operation_id is not None:
                self._trace(target, {"span_id": uuid4().hex, "category": "ipc_roundtrip", "operation_id": operation_id,
                                    "clock_domain": "runtime.perf_counter", "method": method,
                                    "started": roundtrip, "ended": perf_counter(), "status": result, **metrics})

    async def list_targets(self, environment_id=None):
        candidates = [target for target in self.targets
                      if environment_id is None or target.config["environment_id"] == environment_id]

        async def discover(target):
            deadline = self._deadline()
            target.version_error = None
            try:
                await self._connect(target, deadline)
            except ApiFault as error:
                if error.code == "VERSION_MISMATCH":
                    target.version_error = {"environment_id": target.config["environment_id"],
                                            "expected_driver": target.config["expected_driver"],
                                            "error": error.as_error()}
                return None
            except (OSError, TimeoutError, NativeError):
                return None
            context, health = None, "available"
            try:
                snapshot, _ = await self._state(target, deadline, target.session["instanceId"])
                context = target.context_for(snapshot)
            except ApiFault:
                health = "degraded"
            return {"target": target.reference, "driver": target.info["driver"],
                    "build": target.info["build"], "agent_api": target.session["apiVersion"],
                    "component_identity": target.component_identity.copy(),
                    "driver_api": target.session["driverApiVersion"], "context_ref": context,
                    "control_state": "unknown", "source_health": {"client": health}}

        return [item for item in await asyncio.gather(*(discover(target) for target in candidates)) if item]

    def discovery_version_errors(self, environment_id=None):
        return [target.version_error for target in self.targets if target.version_error is not None
                and (environment_id is None or target.config["environment_id"] == environment_id)]

    async def _find(self, reference, deadline=None):
        environment, instance = reference["environment_id"], reference["client_instance_id"]
        if target := self.instances.get((environment, instance)):
            return target
        deadline = self._deadline(deadline)
        for target in self.targets:
            if target.config["environment_id"] != environment:
                continue
            if target.session is not None:
                # A replacement is discovered explicitly. Existing identities keep their
                # own endpoint and fail closed if that endpoint changes instance.
                continue
            try:
                await self._connect(target, deadline, instance)
            except (OSError, TimeoutError, NativeError, ApiFault):
                continue
            return target
        raise ApiFault("TARGET_NOT_FOUND", "client instance was not discovered in the configured environment")

    async def _state(self, target, deadline, expected, *, operation_id=None):
        state = await self._rpc(target, "state", {}, deadline, expected=expected, operation_id=operation_id)
        return state["snapshot"], state["cursor"]

    async def _state_fields(self, target, fields, deadline, instance, *, fresh=False):
        aliases = {**_FIELDS, **target.version.field_aliases}
        native = {field: aliases.get(field, field) for field in fields}
        paths = list(dict.fromkeys((*target.context_paths, *(path for path in native.values() if _POINTER.fullmatch(path)))))
        if len(paths) > 32:
            snapshot, _ = await self._state(target, deadline, instance)
            return target.context_for(snapshot), {field: _field(snapshot, path, target.state_fields)
                                                  for field, path in native.items()}, {}
        params = {"paths": paths}
        if target.pose_fields.intersection(paths) and target.sampling_freshness:
            params["includeSampleAge"] = True
            if fresh:
                params["requireFreshSample"] = True
        started = perf_counter()
        result = await self._rpc(target, "state.read", params, deadline, expected=instance)
        received = perf_counter()
        values = result["values"]
        context = target.context_for_identity(tuple(values.get(path) for path in target.context_paths))
        ages = result.get("captureAgeUpperBoundMs") if params.get("includeSampleAge") else None
        fresh_paths = result.get("sampledDuringRead")
        evidence, selected = {}, {}
        for field, path in native.items():
            if path in values:
                selected[field] = _native_value(path, values[path])
                age = ages.get(path) if isinstance(ages, dict) and path in target.pose_fields else None
                if selected[field]["availability"] == "known" and type(age) is int and 0 <= age < 2**64:
                    # The reported native age ends before receipt. Adding the entire
                    # round trip bounds the unknown remainder without clock synchronization.
                    elapsed = received - started + _SAMPLE_CLOCK_RESOLUTION
                    evidence[field] = (age + math.ceil(elapsed * 1000), received,
                                       isinstance(fresh_paths, list) and path in fresh_paths)
            elif path in target.state_fields:
                selected[field] = {"availability": "unknown", "reason": "field absent from this native snapshot"}
            else:
                selected[field] = {"availability": "unsupported", "reason": "field has no native mapping"}
        return context, selected, evidence

    @staticmethod
    def _actions(target):
        def advertised(source):
            return ({item["kind"] for item in source.get("actionCapabilities", ())}
                    | {name[4:] for name in source.get("capabilities", ())
                       if name.startswith("act.") and "." not in name[4:]
                       and name not in ("act.async", "act.supersedes")})

        actions = advertised(target.info) & advertised(target.session)
        if target.version.prepare_action is not None:
            # DNF business writes use catalog bindings. The runtime stop controls remain native.
            actions &= {"stop_action", "stop_move"}
        else:
            actions = {name for name in actions if not name.startswith("dnf.")}
        actions.update(target.version.contract_actions)
        return sorted(actions)

    async def describe(self, target):
        adapter = await self._find(target)
        snapshot, _ = await self._state(adapter, self._deadline(), target["client_instance_id"])
        info = _negotiated_info(adapter.session, adapter.info)
        capabilities = info["capabilities"]
        actions = self._actions(adapter)
        aliases = {**_FIELDS, **adapter.version.field_aliases}
        paths = adapter.state_fields | aliases.keys()
        if ("move" in adapter.version.contract_actions
                and type(_field(snapshot, "/details/actor_motion/moving", ()).get("value")) is not bool):
            paths -= {"actor.moving", "/details/actor_motion", "/details/actor_motion/moving"}
        observation_fields = [
            {"path": path, "unit": (
                "client_coordinate" if aliases.get(path, path).startswith("/position") else None
            ), "sampling": (
                "native_sample_age" if adapter.sampling_freshness and aliases.get(path, path) in adapter.pose_fields
                else "native_read"
            )}
            for path in sorted(paths)
        ]
        ui_fields = {}
        if "ui.read" in capabilities:
            for path in _UI_NODE_FIELDS:
                ui_fields[path] = []
            for role, paths in sorted(_ui_role_fields(info).items()):
                for path in paths | _UI_NODE_FIELDS:
                    ui_fields.setdefault(path, []).append(role)
        sampling = adapter.version.ui_sampling
        xui_capability = None
        if self.xui_enabled and adapter.version.xui_definition_source and adapter.has_xui_capability(_XUI_SNAPSHOT):
            xui_capability = {"views": ["full", "filled", "decision", "presentation"],
                              "guarded_actions": adapter.has_xui_capability(_XUI_GUARDED),
                              "layouts": adapter.xui_layouts(), "delta": True}
        native_ui_metadata = "ui.native_controls" in capabilities
        if native_ui_metadata:
            radio_role = "radio_group" if "ui.native_choice_state" in capabilities else "radio_button"
            native_roles = ("button", "text", "image", "container", "control", "slot",
                            "tab_list", "tab", radio_role, "checkbox", "scroll_bar",
                            "combo_box", "grid", "animation", "page_control", "link", "tooltip")
            paths = ["/node/text", "/node/visible", "/node/enabled", "/node/hasChildren",
                     "/node/pagedChildren", "/node/interaction_types"]
            if "ui.native_control_names" in capabilities:
                paths.append("/node/control_name")
            for path in paths:
                roles = ui_fields.setdefault(path, [])
                roles.extend(role for role in native_roles if role not in roles)
            roles = ui_fields.setdefault("/value/windowName", [])
            roles.extend(role for role in ("window", "container") if role not in roles)
        return {"target": target, "context_ref": adapter.context_for(snapshot),
                "scene": snapshot.get("scene"), "character": snapshot.get("character"),
                "context_identity": {path.rsplit("/", 1)[-1]: value for path, value in
                                     zip(adapter.context_paths, adapter.identity, strict=True)},
                "handshake_verified": True, "sampling_freshness": adapter.sampling_freshness,
                "chord_lead_frames": adapter.action_feature("press_binding_chord", "lead_frames", "leadFrames"),
                "diagonal_movement": adapter.action_feature("move", "diagonal"),
                **(adapter.version.describe(snapshot) if adapter.version.describe else {}),
                "running_movement": adapter.action_feature("move", "run_observed"),
                "native_movement": adapter.action_feature("move", "native", "native"),
                "observation_fields": observation_fields,
                "ui_observation_fields": [
                    {"path": path, "unit": None, "roles": roles, "sampling": sampling}
                    for path, roles in sorted(ui_fields.items())
                ],
                "ui_observation_selectors": (
                    [{"kind": "ui", "id": "node_id_or_current_modal"}] if "ui.read" in capabilities else []
                ),
                "native_ui_control_metadata": native_ui_metadata,
                "xui_capability": xui_capability,
                "xui_scopes": adapter.xui_scopes() if xui_capability else {},
                "semantic_reads": sorted(name for name, read in adapter.version.reads.items()
                                         if adapter.supports_read(read)),
                "version_properties": adapter.version.properties.copy(),
                "driver": adapter.info["driver"], "build": adapter.info["build"],
                "knowledge_scope": adapter.component_identity.copy(),
                "agent_api": adapter.session["apiVersion"], "driver_api": adapter.session["driverApiVersion"],
                "actions": actions,
                "observations": ["state", "ui"] if "ui.read" in capabilities else ["state"],
                "action_capabilities": [item for item in info.get("actionCapabilities", ())
                                        if item["kind"] in actions and item["kind"] not in adapter.version.contract_actions] + [
                    {**item, "kind": name, "scenes": entry.get("scenes", []),
                     "cancellable": entry.get("options", {}).get("cancellable") is True,
                     "holds_input": entry.get("options", {}).get("holdsInput") is True}
                    for name, entry in adapter.version.contract_actions.items()
                    for item in info["actionCapabilities"] if item["kind"] == entry["binding"]["kind"]],
                "driver_capabilities": capabilities,
                "extensions": info["extensions"],
                "native_queries": [method for method in (*_NATIVE_QUERIES, "ui.tree.entries")
                                   if method in capabilities],
                "event_kinds": info["eventKinds"] if adapter.version.event_kinds is None else list(adapter.version.event_kinds),
                "native_control_lease": False, "native_ttl": False}

    async def xui_observe(self, target, *, selector, view="filled", snapshot_ref=None,
                          cursor=None, fields=(), max_items=32, deadline=None):
        deadline = self._deadline(deadline)
        adapter = await self._find(target, deadline)
        if not self.xui_enabled or not adapter.version.xui_definition_source or not adapter.has_xui_capability(_XUI_SNAPSHOT):
            raise ApiFault("UNSUPPORTED_CAPABILITY", "This target has no configured XUI snapshot capability")
        from ..xui.snapshot import bind_snapshot, utc_now

        layout = selector.get("id")
        if selector.get("kind") != "xui" or layout not in adapter.xui_layouts():
            raise ApiFault("UNSUPPORTED_CAPABILITY", "The layout has no registered native XUI binding")
        if cursor is not None and snapshot_ref is None:
            raise ApiFault("INVALID_ARGUMENT", "XUI continuation requires a snapshot reference")
        base_ref = selector.get("base_snapshot_ref")
        epoch = target["client_instance_id"]
        timings = {}
        wire = {}
        if snapshot_ref is None:
            started = perf_counter()
            try:
                async with asyncio.timeout_at(deadline), adapter.xui_lock:
                    definition = await asyncio.to_thread(adapter.xui_definition, layout)
            except TimeoutError as error:
                raise ApiFault("DEADLINE_EXCEEDED", "XUI definition loading exceeded the deadline") from error
            except (OSError, ValueError, BadZipFile) as error:
                raise ApiFault("SOURCE_UNAVAILABLE", "Configured XUI definition could not be loaded") from error
            if not definition.get("root"):
                raise ApiFault("SOURCE_UNAVAILABLE", "Configured XUI definition has no usable root")
            timings["definition_ms"] = (perf_counter() - started) * 1000
            started = perf_counter()
            before, _ = await self._state(adapter, deadline, epoch)
            context = adapter.context_for(before)
            sampled_at = utc_now()
            rpc_start = perf_counter()
            native = await self.native_query(target, "semantic.read", {
                "name": _XUI_SNAPSHOT, "args": {"layout": layout}},
                deadline=deadline, operation_id=None, metrics=wire)
            timings["capture_rpc_ms"] = (perf_counter() - rpc_start) * 1000
            after, _ = await self._state(adapter, deadline, epoch)
            timings["context_rpc_ms"] = (perf_counter() - started) * 1000 - timings["capture_rpc_ms"]
            if not isinstance(native, dict) or native.get("layout") != layout:
                raise ApiFault("EVIDENCE_GAP", "Driver did not return the requested XUI scope")
            native_timings = native.get("timings_ms")
            if isinstance(native_timings, dict):
                for name in ("native_dispatch_ms", "native_read_ms", "native_value_build_ms"):
                    elapsed = native_timings.get(name)
                    if type(elapsed) in (int, float) and math.isfinite(elapsed) and elapsed >= 0:
                        timings[name] = elapsed
            for name in ("encode_ms", "decode_ms", "in_flight_ms"):
                if name in wire:
                    timings[f"ipc_{name}"] = wire[name]
            if adapter.context_for(after) != context:
                raise ApiFault("STALE_CONTEXT", "Client context changed during XUI capture")
            if not adapter.has_xui_capability(_XUI_GUARDED):
                for record in native.get("nodes", []):
                    record.pop("guarded", None)
            started = perf_counter()
            document = bind_snapshot(definition, native, client_epoch=epoch, scope=layout,
                                     sampled_at=sampled_at, timings=timings)
            timings["binding_ms"] = (perf_counter() - started) * 1000
            started = perf_counter()
            snapshot_ref = adapter.xui_snapshots.add(
                layout, context, document,
                {**{name: native.get(name) for name in ("complete", "reason", "candidates_complete")},
                 "capture_domain": adapter.version.xui_capture_domains.get(layout, "native_controls")},
                modal=before.get("modal") or after.get("modal"), timings=timings,
            )
            timings["retention_ms"] = (perf_counter() - started) * 1000
        elif adapter.connection is not None and adapter.connection.closed:
            try:
                await self._connect(adapter, deadline, epoch)
            except (OSError, TimeoutError, NativeError, ApiFault) as error:
                raise ApiFault("SNAPSHOT_EXPIRED", "XUI snapshot client epoch could not be confirmed") from error
        started = perf_counter()
        page = adapter.xui_snapshots.page(snapshot_ref, scope=layout, client_epoch=epoch,
                                         view=view, fields=fields, max_items=max_items, cursor=cursor,
                                         match=selector.get("match"))
        timings["projection_ms"] = (perf_counter() - started) * 1000
        if base_ref is not None:
            page["delta"] = adapter.xui_snapshots.delta(base_ref, snapshot_ref, scope=layout, client_epoch=epoch)
        if wire:
            page["capture_wire"] = {name: wire[name] for name in ("request_bytes", "response_bytes") if name in wire}
        logical_scope = next((name for name, path in adapter.xui_scopes().items() if path == layout), None)
        if logical_scope is not None:
            page["logical_scope"] = logical_scope
        page.update(adapter.version.xui_private_fields.get(logical_scope, {}))
        return {"target": target, **page, "timings_ms": timings}

    async def xui_action(self, target, *, snapshot_ref, node_ref, binding_generation, expected_binding, deadline=None):
        deadline = self._deadline(deadline)
        adapter = await self._find(target, deadline)
        if not adapter.has_xui_capability(_XUI_GUARDED):
            raise ApiFault("UNSUPPORTED_CAPABILITY", "Driver does not advertise guarded XUI dispatch")
        epoch = target["client_instance_id"]
        current, _ = await self._state(adapter, deadline, epoch)
        if current.get("modal"):
            raise ApiFault("PRECONDITION_FAILED", "A modal blocks the XUI action")
        return adapter.xui_snapshots.action(snapshot_ref, client_epoch=epoch,
                                            context=adapter.context_for(current), node_ref=node_ref,
                                            binding_generation=binding_generation, expected_binding=expected_binding)

    async def observe(self, p):
        if p.get("source", "client") != "client":
            raise ApiFault("SOURCE_UNAVAILABLE", "server observation source is unavailable")
        selector = p.get("selector", {"kind": "self"})
        ui = isinstance(selector, dict) and selector["kind"] == "ui"
        if not ui and selector not in ("state", {"kind": "self"}, {"kind": "scene"}):
            raise ApiFault("UNSUPPORTED_CAPABILITY", "selector has no registered native mapping")
        reference, fields = p["target"], tuple(p["fields"])
        target = await self._find(reference)
        instance = reference["client_instance_id"]
        scoped_fields = p.get("_freshness_fields")
        if scoped_fields is not None:
            scoped_fields = tuple(sorted(set(scoped_fields)))
            if not scoped_fields or not set(scoped_fields).issubset(fields):
                raise ApiFault("INVALID_ARGUMENT", "freshness fields must belong to the observation projection")
        fingerprint = _ref(reference, selector, fields, scoped_fields)
        page_size = p.get("max_items", 200)
        if not fields or not 1 <= page_size <= 200:
            raise ApiFault("INVALID_ARGUMENT", "invalid observation projection")
        saved_ref = p.get("snapshot_ref")
        if p.get("cursor") and not saved_ref:
            raise ApiFault("CURSOR_EXPIRED", "observation cursor requires its snapshot")
        max_age = p.get("max_age_ms", 0)
        if saved_ref:
            if saved_ref not in target.snapshots:
                raise ApiFault("SNAPSHOT_EXPIRED", "observation snapshot is no longer retained")
            saved_fp, context, selected, evidence, cursors, initial_max_age = target.snapshots[saved_ref]
            if saved_fp != fingerprint:
                raise ApiFault("INVALID_ARGUMENT", "snapshot projection changed")
            current_context, _, _ = await self._state_fields(target, (), self._deadline(), instance)
            if saved_ref not in target.snapshots:
                raise ApiFault("SNAPSHOT_EXPIRED", "observation snapshot is no longer retained")
            if current_context != context:
                raise ApiFault("STALE_CONTEXT", "client changed context")
            if max_age == 0:
                # Zero requests a new sample on the first page. Continuations retain
                # that sample and report its current age rather than requesting a replacement.
                max_age = initial_max_age
            try:
                offset = cursors[p["cursor"]] if p.get("cursor") else 0
            except KeyError as error:
                raise ApiFault("CURSOR_EXPIRED", "cursor does not belong to snapshot") from error
        else:
            evidence = {}
            deadline = self._deadline()
            if ui:
                snapshot, _ = await self._state(target, deadline, instance)
                context = target.context_for(snapshot)
                if not target.has_xui_capability("ui.read"):
                    raise ApiFault("UNSUPPORTED_CAPABILITY", "driver does not advertise ui.read")
                node = selector.get("id") or snapshot.get("modal")
                if not node:
                    raise ApiFault("NOT_FOUND", "no current modal control is available")
                started = perf_counter()
                content = await self._rpc(target, "ui.read", {"nodeId": node}, deadline, expected=instance)
                received = perf_counter()
                read_node = content.get("node") if isinstance(content, dict) else None
                if (not isinstance(read_node, dict) or read_node.get("id") != node
                        or not isinstance(read_node.get("role"), str)):
                    raise ApiFault("EVIDENCE_GAP", "Driver UI observation did not identify the requested node")
                role = read_node["role"]
                content = _public_ui_content(content, target.version.properties.get("window_root_prefix"))
                declared = _UI_FIELDS | _ui_role_fields(target.info).get(role, set())
                selected = {field: _field(content, field, declared) for field in fields}
                # A synchronous sample can have been collected anywhere within
                # this RPC. The entire round trip is an age bound, not a frame ID.
                bound = math.ceil((received - started + _SAMPLE_CLOCK_RESOLUTION) * 1000)
                sampled = target.version.ui_sampled_during_read
                evidence = {
                    path: (bound, received, True) for path, value in selected.items()
                    if value["availability"] == "known"
                    and (target.version.ui_sampling == "native_read" or sampled is not None and sampled(node, role, path))
                }
                current_context, _, _ = await self._state_fields(target, (), deadline, instance)
                if current_context != context:
                    raise ApiFault("STALE_CONTEXT", "client changed context during UI observation")
            else:
                context, selected, evidence = await self._state_fields(
                    target, fields, deadline, instance, fresh=max_age == 0
                )
            saved_ref, offset, cursors = uuid4().hex, 0, {}
            target.snapshots[saved_ref] = (fingerprint, context, selected, evidence, cursors, max_age)
            if len(target.snapshots) > 32:
                target.snapshots.popitem(last=False)
        projected, ages = {}, {}
        now = perf_counter()
        for path in fields[offset:offset + page_size]:
            value = selected[path]
            sample = evidence.get(path)
            if sample is not None:
                bound, received, _ = sample
                ages[path] = bound + math.ceil((now - received + _SAMPLE_CLOCK_RESOLUTION) * 1000)
            if (value["availability"] == "known" and max_age is not None
                    and (scoped_fields is None or path in scoped_fields)
                    and (sample is None or (not sample[2] if max_age == 0 else ages[path] > max_age))):
                value = {"availability": "stale", "reason": "required native freshness is unproven",
                         "last_known_value": value["value"]}
            projected[path] = value
        age = max(ages.values()) if ages and ages.keys() == projected.keys() else None
        scoped_evidence = {}
        if scoped_fields is not None:
            scoped_evidence["_freshness_fields"] = list(scoped_fields)
            scoped_evidence["_freshness_capture_age_upper_bound_ms"] = (
                max(ages[path] for path in scoped_fields) if ages.keys() >= set(scoped_fields) else None
            )
        next_cursor = None
        if offset + page_size < len(fields):
            next_cursor = _ref(saved_ref, offset + page_size)
            cursors[next_cursor] = offset + page_size
        return {"observation_id": uuid4().hex, "target": reference, "source": "client",
                "source_instance_id": instance, "authority": "client_observed",
                "context_ref": context, "snapshot_ref": saved_ref, "version": saved_ref,
                "captured_at": None, "capture_age_upper_bound_ms": age,
                "fields": projected, "next_cursor": next_cursor, **scoped_evidence}

    async def submit(self, binding, *, deadline):
        action = binding["action"]
        operation_id = binding["operation_id"]
        instance = binding["target"]["client_instance_id"]
        try:
            target = await self._find(binding["target"], deadline)
            if action["kind"] not in {"stop_move", "stop_action"}:
                snapshot, _ = await self._state(target, self._deadline(deadline), instance, operation_id=operation_id)
                if target.context_for(snapshot) != binding["context_ref"]:
                    raise ApiFault("STALE_CONTEXT", "native context changed before submission")
                if action["kind"] == "click" and str(action.get("node", "")).startswith(GUARDED_CLICK_PREFIX):
                    if not target.has_xui_capability(_XUI_GUARDED) or snapshot.get("modal"):
                        raise ApiFault("PRECONDITION_FAILED", "Guarded XUI dispatch is unavailable in this state")
            if action["kind"] not in self._actions(target):
                raise ApiFault("UNSUPPORTED_CAPABILITY", "native action is not advertised")
            if action["kind"] == "stop_action":
                original = action.get("targetActionId")
                if not isinstance(original, str) or not original.strip() or original == binding["action_id"]:
                    raise ApiFault("INVALID_ARGUMENT", "stop_action requires a distinct original action ID")
            version = target.version
            wire_action = action
            if action["kind"] in version.contract_actions:
                async def read(name, args):
                    return await self.native_query(binding["target"], "semantic.read", {"name": name, "args": args},
                                                   deadline=deadline, operation_id=operation_id)

                wire_action = await version.prepare_action(action, snapshot, read)
            params = {"actionId": binding["action_id"], "waitFor": "accepted", "action": wire_action}
            if "supersedes_action_id" in binding:
                supersedes = binding["supersedes_action_id"]
                if not isinstance(supersedes, str) or not supersedes.strip() or supersedes == binding["action_id"]:
                    raise ApiFault("INVALID_ARGUMENT", "a replacement requires a distinct original action ID")
                params["supersedesActionId"] = supersedes
        except ApiFault as error:
            error.details = {**error.details, "native_action_sent": False}
            raise
        valid_until = binding.get("sample_valid_until")
        cancel_before_write = binding.get("cancel_before_write")

        def admit_write():
            # Reconnect or an event-source failure may occur while waiting for the write lock.
            if action["kind"] not in {"stop_move", "stop_action"}:
                target.require_source()
                if (wire_action is not action and target.version is not version
                        or action["kind"] not in self._actions(target)):
                    raise ApiFault("UNSUPPORTED_CAPABILITY", "Driver capability changed before dispatch",
                                   {"native_action_sent": False})
            at = perf_counter()
            if cancel_before_write is not None and cancel_before_write():
                raise ApiFault("PRECONDITION_FAILED", "Operation interrupted before native dispatch",
                               {"reason": "NATIVE_ACTION_INTERRUPTED_BEFORE_SEND", "native_action_sent": False})
            if valid_until is not None and at >= valid_until:
                raise ApiFault("EVIDENCE_GAP", "start sample expired before action dispatch",
                               {"reason": "START_SAMPLE_EXPIRED_BEFORE_SEND", "native_action_sent": False})
            if action["kind"] == "move" and operation_id is not None:
                span_id = uuid4().hex
                self._trace(target, {"span_id": span_id, "category": "native_write", "operation_id": operation_id,
                                    "clock_domain": "runtime.perf_counter", "method": "act",
                                    "started": at, "ended": at, "status": "admitted"})

        receipt = await self._rpc(
            target, "act", params, self._deadline(deadline),
            expected=instance, effect=True, operation_id=operation_id,
            before_write=admit_write,
        )
        if not isinstance(receipt, dict) or receipt.get("actionId") != binding["action_id"]:
            raise ApiFault("RESULT_UNKNOWN", "driver receipt did not identify the submitted action")
        return receipt

    async def status(self, binding, *, deadline):
        try:
            target = await self._find(binding["target"], deadline)
            receipt = await self._rpc(target, "action.status", {"actionId": binding["action_id"]},
                                      self._deadline(deadline), expected=binding["target"]["client_instance_id"],
                                      effect=True, operation_id=binding["operation_id"])
        except ApiFault as error:
            if error.code == "RESULT_UNKNOWN":
                raise
            if error.details.get("retire_instance"):
                raise ApiFault("RESULT_UNKNOWN", "Original action source lost", error.details) from error
            raise ApiFault("RESULT_UNKNOWN", "original action receipt cannot be verified",
                           {"cause": error.code, "native_details": error.details}) from error
        if not isinstance(receipt, dict) or receipt.get("actionId") != binding["action_id"]:
            raise ApiFault("RESULT_UNKNOWN", "driver receipt did not identify the original action")
        return receipt

    async def wait_status(self, binding, *, deadline, cursor=None):
        if type(cursor) is int:
            now = asyncio.get_running_loop().time()
            remaining = deadline - now
            duration_ms = binding["action"].get("durationMs")
            if type(duration_ms) is int and duration_ms > 0:
                reserve = min(_STATUS_RESERVE, self.timeout / 2, remaining / 2)
                interval = min(300, duration_ms / 1000 + _TERMINAL_GRACE,
                               remaining - reserve - _WAIT_REPLY_GRACE)
                wait_deadline = now + interval + _WAIT_REPLY_GRACE
            else:
                interval = min(1, self.timeout / 2, remaining / 2)
                wait_deadline = self._deadline(min(deadline, now + interval + _WAIT_REPLY_GRACE))
            if interval > 0.015:
                try:
                    target = await self._find(binding["target"], wait_deadline)
                    reply = await self._rpc(
                        target, "wait", {"cursor": cursor, "kinds": _TERMINAL,
                                         "timeoutMs": int(interval * 1000),
                                         "data": {"actionId": binding["action_id"]}},
                        wait_deadline,
                        expected=binding["target"]["client_instance_id"], operation_id=binding["operation_id"],
                    )
                    event = reply.get("event") if isinstance(reply, dict) else None
                    data = event.get("data") if isinstance(event, dict) else None
                    if isinstance(data, dict) and (
                        data.get("actionId") == binding["action_id"] and "detail" in data
                        and event.get("kind") in _TERMINAL
                        and event["kind"] == f"action.{data.get('status')}"
                        and type(event.get("eventSeq")) is int and event["eventSeq"] > cursor
                        and data.get("replayed", False) is False
                    ):
                        return data
                except ApiFault as error:
                    if error.code not in {"CURSOR_EXPIRED", "SOURCE_UNAVAILABLE", "DEADLINE_EXCEEDED",
                                          "TARGET_NOT_FOUND", "STALE_CONTEXT"}:
                        raise
        else:
            remaining = deadline - asyncio.get_running_loop().time()
            await asyncio.sleep(max(0, min(0.05, remaining / 2)))
        receipt = await self.status(binding, deadline=deadline)
        if receipt["status"] == "accepted" and type(cursor) is int:
            receipt.setdefault("cursor", cursor)
        return receipt

    async def wait_action_event(self, target, action_id, kind, cursor, *, deadline, operation_id):
        return await self.wait_scene_event(target, kind, {"actionId": action_id}, cursor,
                                           deadline=deadline, operation_id=operation_id)

    async def scene_state(self, target, fields, *, deadline, operation_id):
        adapter = await self._find(target, deadline)
        paths = list(dict.fromkeys((*adapter.context_paths, *fields)))
        result = await self._rpc(adapter, "state.read", {"paths": paths}, self._deadline(deadline),
                                 expected=target["client_instance_id"], operation_id=operation_id)
        values = result["values"]
        return {"values": values, "cursor": result["cursor"], "target": target,
                "context_ref": adapter.context_for_identity(tuple(values.get(path) for path in adapter.context_paths))}

    async def _connect_for_read(self, target, instance, deadline):
        try:
            return await self._connect(target, self._deadline(deadline), instance)
        except (OSError, TimeoutError, NativeError) as error:
            if isinstance(error, NativeError) and error.code == "event_source_gap":
                target.retire_source()
            raise _fault(error) from error

    async def native_query(self, target, method, params, *, deadline, operation_id, metrics=None):
        adapter = await self._find(target, deadline)
        await self._connect_for_read(adapter, target["client_instance_id"], deadline)
        read = None
        guard = {}
        if method == "semantic.read":
            name, args = params.get("name"), params.get("args", {})
            if not isinstance(name, str) or not isinstance(args, dict) or set(params) - {"name", "args"}:
                raise ApiFault("INVALID_ARGUMENT", "Invalid semantic read")
            read = adapter.version.reads.get(name)
            allowed = read is not None and adapter.supports_read(read)
            if allowed:
                method = read.contract["binding"]["method"]
                if not args.keys() <= read.allowed_args:
                    raise ApiFault("INVALID_ARGUMENT", "Unsupported arguments for a read-only query")
                args = {**args, **read.params}
                adapter.version.check_query(read.contract, args)
                params = {"name": read.contract["binding"]["name"], "version": {"major": 1, "minor": 0},
                          "args": {"id": read.contract["id"], "contractVersion": read.contract["contractVersion"],
                                   "args": args}}

                def check_binding():
                    current = adapter.version.reads.get(name)
                    if (current is None or current.contract != read.contract or current.params != read.params
                            or not adapter.supports_read(current)):
                        raise ApiFault("EVIDENCE_GAP", "Driver query binding changed before dispatch")

                guard = {"before_write": check_binding}
        else:
            allowed = method in _NATIVE_QUERIES and adapter.has_xui_capability(method)
        if not allowed:
            raise ApiFault("UNSUPPORTED_CAPABILITY", "The scenario's native query is not registered")
        reply = await self._rpc(adapter, method, params, self._deadline(deadline),
                                expected=target["client_instance_id"], operation_id=operation_id, metrics=metrics, **guard)
        if read is not None and read.normalize is not None:
            return read.normalize(reply)
        resource_node_prefix = adapter.version.properties.get("window_root_prefix")
        if method == "ui.read":
            return _public_ui_content(reply, resource_node_prefix)
        if method in {"ui.find", "ui.tree"}:
            if isinstance(reply, list):
                return [_public_ui_node(node, resource_node_prefix) for node in reply]
            if isinstance(reply, dict):
                for key in ("candidates", "nodes", "matches"):
                    if isinstance(reply.get(key), list):
                        return {**reply, key: [_public_ui_node(node, resource_node_prefix) for node in reply[key]]}
        return reply

    async def wait_scene_event(self, target, kind, data, cursor, *, deadline, operation_id):
        instance = target["client_instance_id"]
        adapter = await self._find(target, self._deadline(deadline))
        kinds = (kind,) if isinstance(kind, str) else tuple(dict.fromkeys(kind))
        if not kinds:
            raise ApiFault("INVALID_ARGUMENT", "Wait requires explicit event kinds")
        if adapter.version.bind_event:
            await self._connect_for_read(adapter, instance, deadline)
        binder = adapter.version.bind_event
        bindings, wire = _event_bindings(adapter.version, kinds, data)
        remaining_ms = int((deadline - asyncio.get_running_loop().time()) * 1000)
        event_filter = {"kind": next(iter(wire))} if isinstance(kind, str) else {"kinds": list(wire)}

        def check_binding():
            if adapter.version.bind_event is not binder and _event_bindings(adapter.version, kinds, data)[0] != bindings:
                raise ApiFault("EVIDENCE_GAP", "Driver event binding changed before wait")

        guard = {"before_write": check_binding} if any(bindings.values()) else {}
        result = await self._rpc(adapter, "wait", {"cursor": cursor, **event_filter,
                                 "data": data, "timeoutMs": min(300_000, max(0, remaining_ms - 15))},
                                 deadline, expected=instance, operation_id=operation_id, **guard)
        event = result.get("event") if isinstance(result, dict) else None
        if event is None:
            return None
        if (not isinstance(event, dict) or event.get("kind") not in wire
                or type(event.get("eventSeq")) is not int or event["eventSeq"] <= cursor
                or not _matches_event_fields(data, event.get("data"))):
            raise ApiFault("EVIDENCE_GAP", "Native event did not satisfy its filter", {"event": event})
        return _local_event(event, wire)

    def operation_spans(self, operation_id):
        return [dict(span) for target in self.targets for span in target.traces
                if span["operation_id"] == operation_id]

    def operation_span_drop_count(self, operation_id):
        """Count evicted spans for an operation within the bounded trace history."""
        return sum(target.trace_drops.get(operation_id, 0) for target in self.targets)

    async def subscribe(self, target, *, kinds, cursor=None, data=None, source_interval_ms=None, deadline=None):
        kinds = tuple(dict.fromkeys(kinds))
        if not kinds:
            raise ApiFault("INVALID_ARGUMENT", "Subscribe requires explicit event kinds")
        deadline = self._deadline(deadline)
        adapter = await self._find(target, deadline)
        subscription_id = uuid4().hex
        subscription = _Subscription(kinds, cursor, data=deepcopy(data), source_interval_ms=source_interval_ms)
        adapter.subscriptions[subscription_id] = subscription
        try:
            result = await self._rpc(adapter, "events.subscribe", subscription.params(subscription_id, cursor), deadline,
                                     expected=target["client_instance_id"])
            baseline = result.get("cursor") if isinstance(result, dict) else None
            if (type(baseline) is not int or baseline < 0 or cursor is not None and baseline != cursor
                    or result.get("subscriptionId", subscription_id) != subscription_id
                    or not subscription.confirm_sampling(subscription_id, result, baseline)
                    or cursor is None and subscription.sample_kinds and subscription.sampling_after != baseline):
                raise ApiFault("EVIDENCE_GAP", "Driver subscription acknowledgement could not be verified")
        except BaseException as error:
            adapter.subscriptions.pop(subscription_id, None)
            if (isinstance(error, asyncio.CancelledError) or isinstance(error, ApiFault)
                    and error.code in {"DEADLINE_EXCEEDED", "EVIDENCE_GAP", "SOURCE_UNAVAILABLE"}):
                # The registration could have reached the server before the
                # reply was lost. Close the named subscription on the same target.
                with suppress(ApiFault):
                    await self._unsubscribe(target, subscription_id,
                                           deadline=asyncio.get_running_loop().time() + .35)
            raise
        subscription.cursor = baseline
        while subscription.events and subscription.events[0][0]["eventSeq"] <= baseline:
            _, size = subscription.events.popleft()
            subscription.pending_bytes -= size
        subscription.confirmed = True
        return subscription_id

    async def next_event(self, target, subscription_id, *, deadline):
        adapter = await self._find(target, deadline)
        subscription = adapter.subscriptions[subscription_id]
        expected = target["client_instance_id"]
        async with asyncio.timeout_at(deadline):
            while True:
                if subscription.gap is not None:
                    return subscription.gap
                if subscription.events:
                    event, size = subscription.events.popleft()
                    subscription.pending_bytes -= size
                    return subscription.view(event, adapter.connection is not None and not adapter.connection.closed)
                subscription.changed.clear()
                connection = await self._connect_for_read(adapter, expected, deadline)
                wake = asyncio.create_task(subscription.changed.wait())
                try:
                    await asyncio.wait((wake, connection.task), return_when=asyncio.FIRST_COMPLETED)
                finally:
                    wake.cancel()

    async def ack_event(self, target, subscription_id, event):
        """Advance this subscription only after its consumer has processed a record."""
        adapter = await self._find(target)
        subscription = adapter.subscriptions[subscription_id]
        seq = event.get("eventSeq")
        if (event.get("subscriptionId") != subscription_id or event.get("kind") not in subscription.kinds
                or type(seq) is not int or not 0 <= seq <= subscription.delivered_cursor or subscription.cursor is None
                or subscription.data is not None and not _matches_event_fields(subscription.data, event.get("data"))):
            raise ApiFault("INVALID_ARGUMENT", "event cannot advance this subscription")
        subscription.cursor = max(subscription.cursor, seq)

    async def finish_subscription(self, target, subscription_id, *, deadline):
        adapter = await self._find(target, deadline)
        subscription = adapter.subscriptions[subscription_id]
        failure = None
        try:
            # The Driver flushes available pushes before reading this request.
            # Keep routing frames to this queue until its reply crosses the reader.
            await self._rpc(adapter, "events.unsubscribe", {"subscriptionId": subscription_id},
                            self._deadline(deadline), expected=target["client_instance_id"])
        except ApiFault as error:
            failure = error.as_error()
        finally:
            adapter.subscriptions.pop(subscription_id, None)
        connection = getattr(adapter, "connection", None)
        events = [subscription.view(event, failure is None and connection is not None and not connection.closed)
                  for event, _ in subscription.events]
        if subscription.gap is not None:
            events.append(subscription.gap)
        return events, failure

    async def _unsubscribe(self, target, subscription_id, *, deadline):
        adapter = await self._find(target)
        adapter.subscriptions.pop(subscription_id, None)
        await self._rpc(adapter, "events.unsubscribe", {"subscriptionId": subscription_id},
                        self._deadline(deadline), expected=target["client_instance_id"])
