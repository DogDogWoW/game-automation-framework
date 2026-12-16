import asyncio
import contextlib
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from math import ceil
from time import monotonic, perf_counter, time_ns
from typing import cast
from uuid import uuid4

from ..contracts import ApiFault, load_json, validate
from ..ports import EventStreamPort, WaitActionEventPort, WaitStatusPort
from .repository import Repository, TERMINAL, dump, handle
from .summary import RunMetrics, project


MAX_TIMING_SPANS = 256
RECOVERY_RETRY_SECONDS = 1
_HELD_INPUTS = {"move", "cast", "cast_skill", "key", "press_key", "press_binding", "press_binding_chord",
                "use_item_shortcut"}
_PENDING_ACTIONS = {"accepted", "queued", "running", "executing"}
_TERMINAL_ACTIONS = {"dispatched", "observed", "failed", "rejected"}
_TRANSPORT_PATHS = {"client_input": "input", "window_message": "input", "direct": "client_business_entry",
                    "fixture": "fixture", "mock": "fixture"}


def _has_client_methods(client: object, *names: str) -> bool:
    return all(callable(getattr(client, name, None)) for name in names)


def receipt_path(receipt):
    detail = receipt.get("detail")
    if receipt["status"] in _PENDING_ACTIONS | {"rejected"} or not isinstance(detail, dict):
        return None
    if receipt["status"] == "failed" and not (detail.get("released") is True or detail.get("keyPublished") is True):
        return None
    transport = detail.get("transport")
    return _TRANSPORT_PATHS.get(transport) if isinstance(transport, str) else None



class TimingSpans:
    def __init__(self, limit):
        self.head = []
        self.tail = deque(maxlen=limit - limit // 2)
        self.head_limit = limit // 2
        self.dropped = 0

    def append(self, span):
        if len(self.head) < self.head_limit:
            self.head.append(span)
        else:
            self.dropped += len(self.tail) == self.tail.maxlen
            self.tail.append(span)

    def retained(self):
        return [*self.head, *self.tail]


@dataclass(frozen=True)
class NativeActionResult:
    receipt: dict
    evidence_ref: str
    operation_id: str
    accepted_cursor: int | None
    submitted_at: float
    interrupted: bool = False


def cancellation(stop_state, owned_inputs_state, *, accepted=True, refs=(), effects=()):
    return {"accepted": accepted, "stop_state": stop_state, "owned_inputs_state": owned_inputs_state,
            "effects": list(effects), "evidence_refs": list(refs)}


def interruption_requested(signal):
    return (signal is not None and signal.done() and not signal.cancelled()
            and signal.exception() is None and bool(signal.result()))


def action_result(operation_id, status, *, stages=(), path=None, effects=(), refs=()):
    return {"operation_id": operation_id, "status": status, "confirmed_stages": list(stages),
            "business_code": None, "request_ids": [], "execution_path": path, "effects": list(effects),
            "evidence_refs": list(refs)}


def goal_result(registration, completion, reason, refs=()):
    contract = registration.descriptor["completion_contract"]
    return {"completion_contract_ref": {"name": contract["contract_id"], "version": contract["version"]},
            "completion": completion, "termination_reason": reason, "evidence_refs": list(refs)}


class Execution:
    def __init__(self, runtime, run_id, registration, request, deadline, stopped):
        self.runtime = runtime
        self.run_id = run_id
        self.target = request["target"]
        self.registration = registration
        self.target_description = {}
        self.deadline = deadline
        self.stopped = stopped
        self.knowledge_context = None
        self.metrics = RunMetrics()
        self.context_ref = None
        self.context_epoch = 0
        self.active = None
        self.active_receipt = None
        self.active_cursor = None
        self.active_stage = None
        self.active_stop_sent = False
        self.last_release = None
        self.scenario_state = {}
        self.refs = []
        self.root = None
        self.io_ms = {"evidence_write": 0.0, "verification_read": 0.0}
        self.timing = TimingSpans(MAX_TIMING_SPANS // 2)
        self.adapter_timing = TimingSpans(MAX_TIMING_SPANS - MAX_TIMING_SPANS // 2)
        self.track_adapter_timing = getattr(runtime.client, "track_operation_timing", None)
        self.driver_operations = []
        self.dispatched_operations = []
        self.entrypoint_refs = []
        self.native_receipts = {}
        self.retire_instance = False
        self.manifest_ref = None
        self.root_operation_id = uuid4().hex

    def span(self, category, started, *, ended=None, operation_id=None, status="complete", clock=monotonic,
             **attributes):
        self.timing.append({
            "span_id": uuid4().hex, "category": category, "run_id": self.run_id,
            "operation_id": operation_id or self.root_operation_id,
            "clock_domain": f"{self.runtime.runtime_instance_id}:python.{clock.__name__}",
            "started": started, "ended": clock() if ended is None else ended,
            "status": status, **attributes,
        })

    def track_driver_operation(self, operation_id):
        self.driver_operations.append(operation_id)
        if self.track_adapter_timing is not None:
            self.track_adapter_timing(operation_id, self.adapter_timing.append)

    def release_driver_timings(self):
        untrack = getattr(self.runtime.client, "untrack_operation_timing", None)
        if untrack is not None:
            for operation_id in self.driver_operations:
                untrack(operation_id)

    def timing_data(self):
        adapter_spans = self.adapter_timing
        if self.track_adapter_timing is None:
            driver_timing = getattr(self.runtime.client, "operation_spans", None)
            driver_drops = getattr(self.runtime.client, "operation_span_drop_count", None)
            if driver_timing is not None:
                adapter_spans = TimingSpans(MAX_TIMING_SPANS - MAX_TIMING_SPANS // 2)
                for operation_id in self.driver_operations:
                    for span in driver_timing(operation_id):
                        adapter_spans.append(span)
                    if driver_drops is not None:
                        adapter_spans.dropped += driver_drops(operation_id)
        clock_domain = f"{self.runtime.runtime_instance_id}:python.perf_counter"
        from_adapter = [{**span, "run_id": self.run_id, "clock_domain": clock_domain}
                        for span in adapter_spans.retained()]
        return {
            "io_ms": {name: round(value, 6) for name, value in self.io_ms.items()},
            "version": "runtime-timing/1", "spans": [*self.timing.retained(), *from_adapter],
            "dropped_spans": self.timing.dropped + adapter_spans.dropped,
            "dropped_runtime_spans": self.timing.dropped, "dropped_adapter_spans": adapter_spans.dropped,
        }

    @contextlib.contextmanager
    def scene_rpc(self, category, **attributes):
        operation_id = uuid4().hex
        self.track_driver_operation(operation_id)
        started = monotonic()
        try:
            yield operation_id
        except asyncio.CancelledError:
            self.span(category, started, operation_id=operation_id, status="cancelled", **attributes)
            raise
        except Exception:
            self.span(category, started, operation_id=operation_id, status="failed", **attributes)
            raise
        else:
            self.span(category, started, operation_id=operation_id, **attributes)

    def event_health(self, *, event=None, failure=None):
        data = (event or {}).get("data") or {}
        details = (failure or {}).get("details") or {}
        if data.get("sourceGap") is True or details.get("retire_instance") is True:
            self.retire_instance = True

    def guard(self):
        if self.retire_instance:
            raise ApiFault("EVIDENCE_GAP", "Event source lost", {"retire_instance": True})
        if self.stopped.is_set():
            raise asyncio.CancelledError
        if monotonic() >= self.deadline:
            raise TimeoutError

    @property
    def has_pending_action(self):
        return self.active is not None

    @contextlib.contextmanager
    def _time_io(self, category):
        # Aggregate hot paths without displacing action spans from the bounded trace.
        started = perf_counter()
        try:
            yield
        finally:
            self.io_ms[category] += (perf_counter() - started) * 1000

    def save(self, kind, data):
        with self._time_io("evidence_write"):
            ref = self.runtime.evidence.put(run_id=self.run_id, kind=kind, data=data)
        self.metrics.record(kind, data)
        self.refs.append(ref)
        return ref

    async def fixture_action(self, operation, **criteria):
        """Keep the original write bound until the scenario confirms independent reads."""
        self.guard()
        if self.registration.read_only:
            raise ApiFault("PRECONDITION_FAILED", "Read-only runs cannot submit isolated actions")
        confirm = operation == "confirm"
        if not confirm and hasattr(self.knowledge_context, "recheck"):
            self.knowledge_context.recheck()
        dispatch = getattr(self.runtime.verification, "dispatch", None)
        if not callable(dispatch):
            raise ApiFault("PRECONDITION_FAILED", "Isolated action unavailable")
        if confirm:
            if (not self.active or not self.active.get("fixture")
                    or criteria.get("origin") != self.active["operation_id"]):
                raise ApiFault("STALE_CONTEXT", "Wrong isolated operation to confirm")
        elif self.active:
            raise ApiFault("RESULT_UNKNOWN", "Original operation remains unresolved")
        operation_id = uuid4().hex
        self.save("fixture_submission", {"operation": operation, "operation_id": operation_id})
        if not confirm:
            binding = dict(operation_id=operation_id, target=self.target, context_ref=self.context_ref,
                           action={"kind": operation}, fixture=True)
            self.runtime.change(self.run_id, "fixture.bound", active=binding, active_operation_id=operation_id,
                                phase="action", evidence_refs=self.refs)
            self.active = binding
        data = await asyncio.to_thread(dispatch, self.target, operation_id, operation, **criteria)
        self.save("fixture_receipt", {"operation_id": operation_id, "result": data})
        if confirm and data.get("status") == "confirmed":
            self.runtime.change(self.run_id, "fixture.confirmed", active=None, active_operation_id=None,
                                evidence_refs=self.refs)
            self.active = None
        elif confirm or data.get("operationId") != operation_id or data.get("status") != "sent":
            raise ApiFault("RESULT_UNKNOWN", "Isolated operation identity or status not confirmed")
        self.guard()
        return data

    @property
    def verification_available(self):
        return self.runtime.verification is not None

    async def verify_state(self, **criteria):
        self.guard()
        if self.runtime.verification is None:
            raise ApiFault("SOURCE_UNAVAILABLE", "No isolated verification source")
        with self._time_io("verification_read"):
            data = await asyncio.to_thread(self.runtime.verification, self.target, **criteria)
        self.guard()
        self.save("verification_read", data)
        return data

    async def describe(self, *, allow_transition=False, unresolved=False, expected_character=None):
        self.guard()
        target = await self.runtime.client.describe(self.target)
        self.guard()
        if target["target"] != self.target:
            raise ApiFault("STALE_CONTEXT", "Target instance changed")
        if expected_character is not None and target.get("character") != expected_character:
            raise ApiFault("STALE_CONTEXT", "Client character does not match the requested character")
        if self.context_ref is not None and target["context_ref"] != self.context_ref:
            accept = self.registration.allow_context_transition
            if not allow_transition or not accept or not accept(self.target_description, target):
                raise ApiFault("STALE_CONTEXT", "Client context changed")
            if unresolved or (self.active and not self.active.get("fixture")):
                raise ApiFault("RESULT_UNKNOWN", "Original operation remains unresolved after context change")
            self.save("context_transition", {"previous_context_ref": self.context_ref,
                                             "context_ref": target["context_ref"], "target": self.target})
            self.context_ref = target["context_ref"]
            self.context_epoch += 1
            self.runtime.change(self.run_id, "run.context_changed", context_ref=self.context_ref,
                                evidence_refs=self.refs)
        self.target_description = target
        return target

    async def observe(self, fields, *, max_age_ms=None, freshness_fields=None):
        self.guard()
        started = monotonic()
        params = {"target": self.target, "source": "client", "selector": {"kind": "self"},
                  "fields": list(fields), "max_age_ms": max_age_ms}
        if freshness_fields is not None:
            params["_freshness_fields"] = list(freshness_fields)
        observation = await self.runtime.client.observe(params)
        received_at = perf_counter()
        self.guard()
        if observation["target"] != self.target or observation["context_ref"] != self.context_ref:
            raise ApiFault("STALE_CONTEXT", "Observation is outside the active client context")
        self.span("evidence_fetch", started, fields=list(fields))
        evidence_ref = self.save("observation", observation)
        # Sample age and dispatch share the high-resolution clock, independently of asyncio's deadline clock.
        return {**observation, "_received_perf_counter": received_at}, evidence_ref

    async def observe_xui(self, selector, **options):
        self.guard()
        started = perf_counter()
        deadline = options.pop("deadline", None)
        deadline = self.deadline if deadline is None else min(deadline, self.deadline)
        observation = await self.runtime.client.xui_observe(
            self.target, selector=selector, deadline=deadline, **options)
        self.guard()
        if observation["target"] != self.target or observation["context_ref"] != self.context_ref:
            raise ApiFault("STALE_CONTEXT", "XUI observation is outside the active client context")
        self.span("xui_observation", started, clock=perf_counter, snapshot_ref=observation["snapshot_ref"])
        started = perf_counter()
        ref = self.save("xui_observation", observation)
        self.span("xui_evidence_write", started, clock=perf_counter, snapshot_ref=observation["snapshot_ref"])
        return observation, ref

    async def dispatch_xui(self, proposal, *, expected_binding, binding_matches, registration, sample_valid_until):
        self.guard()
        if hasattr(self.knowledge_context, "recheck"):
            self.knowledge_context.recheck()
        action = await self.runtime.client.xui_action(
            self.target, snapshot_ref=proposal["snapshot_id"], node_ref=proposal["node_ref"],
            binding_generation=proposal["binding_generation"], expected_binding=expected_binding,
            deadline=self.deadline,
        )
        self.guard()
        if not binding_matches(action, expected_binding, proposal["binding_generation"]):
            raise ApiFault("STALE_CONTEXT", "Guarded XUI action identity changed",
                           {"reason": "guarded_action_identity_mismatch"})
        return await self.native_action(action, registration=registration, sample_valid_until=sample_valid_until)

    async def scene_state(self, fields):
        self.guard()
        fields = tuple(fields)
        with self.scene_rpc("scene_state", fields=list(fields)) as operation_id:
            sample = await self.runtime.client.scene_state(self.target, fields, deadline=self.deadline,
                                                           operation_id=operation_id)
            received_at = perf_counter()
            self.guard()
            if sample.get("target") != self.target:
                raise ApiFault("STALE_CONTEXT", "Scene sample belongs to a different target")
        ref = self.save("scene_state", {**sample, "operation_id": operation_id})
        return {**sample, "_received_perf_counter": received_at}, ref

    def has_model_policy(self, profile):
        return profile in self.runtime.models

    def model_policy(self, profile):
        return self.runtime.planner_policies.get(profile)

    async def generate_model(self, profile, request, *, deadline, count):
        self.guard()
        self.runtime.change(self.run_id, "model.request", phase="planning",
                            model_call_count=count, evidence_refs=self.refs)
        return await self.runtime.models[profile].generate(request, deadline=deadline)

    async def native_query(self, method, params):
        self.guard()
        with self.scene_rpc("native_query", method=method) as operation_id:
            reply = await self.runtime.client.native_query(self.target, method, params, deadline=self.deadline,
                                                           operation_id=operation_id)
            self.guard()
        ref = self.save("native_query", {"target": self.target, "context_ref": self.context_ref,
                        "operation_id": operation_id, "method": method, "params": params, "reply": reply})
        return reply, ref

    async def wait_scene_event(self, kind, data, cursor, *, timeout_ms):
        self.guard()
        event = None
        failure = None
        try:
            with self.scene_rpc("wait_scene_event", event_kind=kind) as operation_id:
                event = await self.runtime.client.wait_scene_event(
                    self.target, kind, data, cursor, operation_id=operation_id,
                    deadline=min(self.deadline, monotonic() + timeout_ms / 1000),
                )
                self.guard()
        except ApiFault as error:
            failure = error.as_error()
        self.guard()
        ref = self.save("scene_event", {"target": self.target, "requested_kind": kind, "requested_data": data,
                        "operation_id": operation_id, "after_cursor": cursor, "event": event, "failure": failure})
        Execution.event_health(self, event=event, failure=failure)
        self.guard()
        return event, ref

    @contextlib.asynccontextmanager
    async def collect_scene_events(self, kind, data, cursor):
        """Archive a bounded, finite subscription without delaying each action."""
        self.guard()
        client = self.runtime.client
        received = []
        finish = getattr(client, "finish_subscription", None)
        legacy = _has_client_methods(client, "drain_events", "unsubscribe")
        if not _has_client_methods(client, "subscribe") or not (callable(finish) or legacy):
            yield received
            return

        def remember_gap(**detail):
            Execution.event_health(self, **detail)
            ref = self.save("scene_subscription_gap", {"target": self.target, "requested_kind": kind,
                            "requested_data": data, "after_cursor": cursor, **detail})
            received.append({"kind": "events.gap", "evidence_ref": ref})

        try:
            subscription = await client.subscribe(self.target, kinds=(kind,), data=data, cursor=cursor,
                                                  deadline=min(self.deadline, monotonic() + 1))
        except ApiFault as error:
            remember_gap(failure=error.as_error())
            yield received
            return
        try:
            yield received
        finally:
            try:
                deadline = monotonic() + .35
                if callable(finish):
                    events, failure = await finish(self.target, subscription, deadline=deadline)
                    if failure is not None:
                        remember_gap(failure=failure)
                else:
                    # In-process fixture ports lack a shared pipe and close fence.
                    try:
                        events = await client.drain_events(self.target, subscription)
                    finally:
                        await client.unsubscribe(self.target, subscription, deadline=deadline)
                for event in events:
                    if event.get("kind") == "events.gap":
                        remember_gap(event=event)
                        continue
                    seq = event.get("eventSeq")
                    if (event.get("subscriptionId") == subscription and event.get("kind") == kind
                            and type(seq) is int and seq > cursor):
                        received.append(event)
            except ApiFault as error:
                remember_gap(failure=error.as_error())

    @contextlib.asynccontextmanager
    async def monitor_scene_events(self, kinds, data, cursor, receive):
        """Deliver and archive scoped pushes while the scenario is active."""
        self.guard()
        client = self.runtime.client
        last_seq = cursor
        lost = False

        def gap(**detail):
            nonlocal lost
            Execution.event_health(self, **detail)
            if lost:
                return
            lost = True
            ref = self.save("scene_subscription_gap", {"target": self.target, "requested_kind": kinds,
                            "requested_data": data, "after_cursor": last_seq, **detail})
            receive({"kind": "events.gap"}, ref)

        if not _has_client_methods(client, "subscribe", "next_event", "ack_event", "finish_subscription"):
            gap(failure={"code": "UNSUPPORTED_CAPABILITY"})
            yield
            return
        stream = cast(EventStreamPort, client)

        try:
            subscription = await stream.subscribe(
                self.target, kinds=kinds, data=data, cursor=cursor, deadline=min(self.deadline, monotonic() + 1)
            )
        except ApiFault as error:
            gap(failure=error.as_error())
            yield
            return

        def deliver(event):
            nonlocal last_seq
            if event.get("kind") == "events.gap":
                gap(event=event)
                return False
            fields = event.get("data")
            seq = event.get("eventSeq")
            if (lost or event.get("subscriptionId") != subscription or event.get("kind") not in kinds
                    or not isinstance(fields, dict) or any(fields.get(key) != value for key, value in data.items())
                    or type(seq) is not int or seq <= last_seq):
                return False
            ref = self.save("scene_event", {"target": self.target, "requested_kind": kinds,
                            "requested_data": data, "after_cursor": last_seq, "event": event, "failure": None})
            last_seq = seq
            receive(event, ref)
            return True

        async def read():
            try:
                while not lost:
                    event = await stream.next_event(self.target, subscription, deadline=self.deadline)
                    if deliver(event):
                        await stream.ack_event(self.target, subscription, event)
            except ApiFault as error:
                gap(failure=error.as_error())
            except TimeoutError:
                gap(failure={"code": "DEADLINE_EXCEEDED"})
            except OSError:
                gap(failure={"code": "SOURCE_UNAVAILABLE"})

        reader = asyncio.create_task(read())
        try:
            yield
        finally:
            reader.cancel()
            try:
                with contextlib.suppress(asyncio.CancelledError):
                    await reader
            finally:
                try:
                    events, failure = await stream.finish_subscription(
                        self.target, subscription, deadline=monotonic() + .35
                    )
                    for event in events:
                        deliver(event)
                    if failure is not None:
                        gap(failure=failure)
                except ApiFault as error:
                    gap(failure=error.as_error())

    @staticmethod
    def sample_valid_until(observation, max_age_ms):
        age = observation.get("_freshness_capture_age_upper_bound_ms")
        if type(age) is not int or not 0 <= age <= max_age_ms:
            return None
        return observation["_received_perf_counter"] + (max_age_ms - age) / 1000

    @classmethod
    def sample_is_fresh(cls, observation, max_age_ms):
        valid_until = cls.sample_valid_until(observation, max_age_ms)
        return valid_until is not None and perf_counter() <= valid_until

    def new_binding(self, body):
        return {"operation_id": uuid4().hex, "parent_operation_id": self.root_operation_id,
                "target": self.target, "action_id": f"{time_ns() // 1_000_000}:{uuid4()}",
                "context_ref": self.context_ref, "action": body,
                "native_stop_action": "stop_action" in self.target_description.get("actions", ()),
                "driver_identity": {key: self.target_description.get(key) for key in ("driver", "build")}}

    def mark(self, binding, phase, detail=None):
        with self._time_io("evidence_write"):
            ref = self.runtime.evidence.operation(binding, run_id=self.run_id, phase=phase, detail=detail or {})
        self.refs.append(ref)
        return ref

    def record_receipt(self, binding, phase, receipt):
        pending = self._pending(binding, receipt)
        path = receipt_path(receipt)
        ref = self.mark(binding, phase, {**receipt, "execution_path": path})
        if not pending:
            operation_id = binding["operation_id"]
            self.native_receipts[operation_id] = {
                "operation_id": operation_id, "entrypoint_ref": f"driver.action.{binding['action']['kind']}",
                "status": receipt["status"], "execution_path": path, "evidence_ref": ref,
            }
        return ref

    def manifest_path(self, result):
        paths = {self.native_receipts.get(operation_id, {}).get("execution_path")
                 for operation_id in self.dispatched_operations}
        return result.get("execution_path") or (next(iter(paths)) if len(paths) == 1 else None)

    async def native_action(self, body, *, registration, sample_valid_until, interrupt_on=None):
        if hasattr(self.knowledge_context, "recheck"):
            self.knowledge_context.recheck()
        if self.registration.read_only:
            raise ApiFault("PRECONDITION_FAILED", "Read-only runs cannot submit native actions")
        if self.active is not None:
            raise ApiFault("RESULT_UNKNOWN", "Original operation remains unresolved")
        dispatch_started = perf_counter()
        checks_at_submit = getattr(self.runtime.client, "verifies_submission_context", False)
        target = self.target_description if checks_at_submit else await self.describe()
        described_at = perf_counter()
        if not registration.available(target):
            raise ApiFault("UNSUPPORTED_CAPABILITY", "Required capabilities changed before action")
        if sample_valid_until is None or described_at >= sample_valid_until:
            return None
        self.guard()
        if body.get("durationMs", 0) / 1000 >= self.deadline - monotonic():
            raise TimeoutError
        binding = self.new_binding(body)
        self.mark(binding, "bound")
        self.runtime.change(self.run_id, "operation.bound", active=binding,
                            active_operation_id=binding["operation_id"], phase="action",
                            evidence_refs=self.refs)
        self.active = binding
        self.active_receipt = self.active_cursor = self.active_stage = None
        self.active_stop_sent = False
        started = monotonic()
        if interruption_requested(interrupt_on):
            return self._interrupt_before_dispatch(binding, started)
        if perf_counter() >= sample_valid_until:
            self._mark_not_submitted(binding, "sample_expired")
            return None
        if body.get("durationMs", 0) / 1000 >= self.deadline - started:
            self._mark_not_submitted(binding, "deadline_exceeded")
            raise TimeoutError
        self.track_driver_operation(binding["operation_id"])
        operation_id = binding["operation_id"]
        self.dispatched_operations.append(operation_id)
        submission = {**binding, "sample_valid_until": sample_valid_until}
        if interrupt_on is not None:
            submission["cancel_before_write"] = lambda: interruption_requested(interrupt_on)
        handed_off_at = perf_counter()
        try:
            receipt = await self.runtime.client.submit(submission, deadline=self.deadline)
        except ApiFault as exc:
            if exc.details.get("reason") == "NATIVE_ACTION_INTERRUPTED_BEFORE_SEND":
                self.dispatched_operations.pop()
                return self._interrupt_before_dispatch(binding, handed_off_at)
            expired = exc.code == "EVIDENCE_GAP" and exc.details.get("reason") == "START_SAMPLE_EXPIRED_BEFORE_SEND"
            if expired or exc.details.get("native_action_sent") is False:
                self.dispatched_operations.pop()
                self._mark_not_submitted(binding, "sample_expired" if expired else exc.code.lower())
                if expired:
                    return None
            raise
        finally:
            self.span("dispatch_target_check", dispatch_started, ended=described_at,
                      operation_id=operation_id, clock=perf_counter,
                      verification="driver_submit" if checks_at_submit else "runtime_describe")
            self.span("dispatch_local_prepare", described_at, ended=handed_off_at,
                      operation_id=operation_id, clock=perf_counter)
        outstanding = self._pending(binding, receipt)
        accepted_cursor = receipt.get("cursor") if outstanding else None
        self.entrypoint_refs.append(f"driver.action.{body['kind']}")
        self.active_receipt, self.active_cursor = receipt, accepted_cursor
        started_wait = None
        if outstanding:
            self.guard()
            self.mark(binding, "accepted", receipt)
            stage = self.active_stage = self._native_stage(receipt)
            self.runtime.change(self.run_id, "operation.accepted", phase=f"action_{stage}", evidence_refs=self.refs)
            if (stage != "executing" and type(accepted_cursor) is int
                    and "action.started" in target.get("event_kinds", ())
                    and _has_client_methods(self.runtime.client, "wait_action_event")):
                started_wait = asyncio.create_task(self._publish_native_start(binding, accepted_cursor))
        delay = 0.025
        interrupted = False
        try:
            while self._pending(binding, receipt):
                self.guard()
                if interrupt_on is not None and not interrupted and binding["native_stop_action"]:
                    receipt, interrupted = await self._await_interruptible(binding, interrupt_on, delay)
                else:
                    receipt = await self._await_original(binding, self.deadline, self.active_cursor, delay)
                pending = self._pending(binding, receipt)
                self.active_receipt = receipt
                if pending:
                    if type(self.active_cursor) is not int and type(receipt.get("cursor")) is int:
                        self.active_cursor = receipt["cursor"]
                    if self._native_stage(receipt) == "executing":
                        self._mark_executing(binding, receipt)
                delay = min(delay * 1.5, 0.2)
        finally:
            if started_wait is not None:
                if not started_wait.done():
                    started_wait.cancel()
                await asyncio.gather(started_wait, return_exceptions=True)
        self.guard()
        ref = self.record_receipt(binding, "receipt", receipt)
        self.span("native_submit_wait", started, operation_id=binding["operation_id"],
                  requested_duration_ms=body.get("durationMs"), native_status=receipt["status"])
        owned = self._owned_input_state(binding, receipt, self.released(receipt),
                                        self.runtime.registry.conditional_inputs)
        if owned == "released":
            self.last_release = cancellation("stopped", owned, refs=[ref],
                                             effects=[{"operation_id": binding["operation_id"],
                                                       "status": receipt["status"]}])
        elif owned == "not_held":
            self.last_release = None
        if owned != "unknown":
            self.runtime.change(self.run_id, "operation.receipt", active=None,
                                active_operation_id=None, evidence_refs=self.refs)
            self.active = self.active_receipt = self.active_cursor = self.active_stage = None
        return NativeActionResult(receipt, ref, operation_id, accepted_cursor, handed_off_at, interrupted)

    def _interrupt_before_dispatch(self, binding, started):
        ref = self._mark_not_submitted(binding, "combat_boundary")
        receipt = {"actionId": binding["action_id"], "status": "rejected",
                   "detail": {"notExecuted": True, "reason": "combat_boundary"}}
        return NativeActionResult(receipt, ref, binding["operation_id"], None, started, True)

    async def _await_interruptible(self, binding, interrupt_on, delay):
        if interrupt_on.done() and not interruption_requested(interrupt_on):
            return await self._await_original(binding, self.deadline, self.active_cursor, delay), False
        original = asyncio.create_task(self._await_original(binding, self.deadline, self.active_cursor, delay))
        try:
            await asyncio.wait((original, interrupt_on), return_when=asyncio.FIRST_COMPLETED)
            interrupted = not original.done() and interruption_requested(interrupt_on)
            if interrupted:
                self.guard()
                self.runtime.change(self.run_id, "operation.interrupt_requested", phase="action_stopping",
                                    evidence_refs=self.refs)
                await self._stop_original(binding, self.deadline, "stop_action")
            return await original, interrupted
        finally:
            if not original.done():
                original.cancel()
            await asyncio.gather(original, return_exceptions=True)

    @staticmethod
    def _native_stage(receipt):
        status = receipt["status"]
        stage = (receipt.get("detail") or {}).get("stage")
        if status in {"running", "executing"} or stage == "executing":
            return "executing"
        return "queued" if status == "queued" or stage == "queued" else "accepted"

    async def _publish_native_start(self, binding, cursor):
        client = cast(WaitActionEventPort, self.runtime.client)
        try:
            event = await client.wait_action_event(
                self.target, binding["action_id"], "action.started", cursor,
                deadline=self.deadline, operation_id=binding["operation_id"],
            )
        except (ApiFault, OSError, TimeoutError):
            return
        self.guard()
        seq = event.get("eventSeq") if isinstance(event, dict) else None
        data = event.get("data") if isinstance(event, dict) else None
        if (self.active is not binding or not isinstance(data, dict) or type(seq) is not int or seq <= cursor
                or event.get("kind") != "action.started" or data.get("actionId") != binding["action_id"]
                or data.get("status") not in {"running", "executing"}
                or (data.get("detail") or {}).get("stage") != "executing"):
            return
        self._mark_executing(binding, event)

    def _mark_executing(self, binding, evidence):
        self.guard()
        if self.active_stage == "executing":
            return
        self.active_stage = "executing"
        self.mark(binding, "started", evidence)
        self.runtime.change(self.run_id, "operation.started", phase="action_executing", evidence_refs=self.refs)

    async def _await_original(self, binding, deadline, cursor, delay, *, cleanup=False):
        client = self.runtime.client
        if type(cursor) is int and _has_client_methods(client, "wait_status"):
            return await cast(WaitStatusPort, client).wait_status(binding, deadline=deadline, cursor=cursor)
        started = monotonic()
        await asyncio.sleep(min(delay, max(0, deadline - started)))
        self.span("poll_wait", started, operation_id=binding["operation_id"])
        if not cleanup:
            self.guard()
        started = monotonic()
        receipt = await client.status(binding, deadline=deadline)
        self.span("poll_read", started, operation_id=binding["operation_id"])
        return receipt

    async def wait_action_event(self, action, kind, *, timeout_ms):
        self.guard()
        started = monotonic()
        event, failure = None, None
        action_id = action.receipt["actionId"]
        cursor = action.accepted_cursor
        client = self.runtime.client
        if type(cursor) is not int:
            failure = {"code": "MISSING_ACTION_CURSOR"}
        elif not _has_client_methods(client, "wait_action_event"):
            failure = {"code": "UNSUPPORTED_CAPABILITY"}
        else:
            try:
                event = await cast(WaitActionEventPort, client).wait_action_event(
                    self.target, action_id, kind, cursor, operation_id=action.operation_id,
                    deadline=min(self.deadline, started + timeout_ms / 1000),
                )
            except ApiFault as error:
                failure = {"code": error.code, "details": error.details}
            if event is None and failure is None:
                failure = {"code": "EVENT_NOT_RECEIVED"}
        elapsed_ms = ceil((perf_counter() - action.submitted_at) * 1000)
        self.guard()
        self.span("evidence_event_wait", started, operation_id=action.operation_id,
                  event_kind=kind, event_received=event is not None)
        ref = self.save("action_observation", {"target": self.target, "context_ref": self.context_ref,
                        "action_id": action_id, "expected_kind": kind, "after_cursor": cursor,
                        "elapsed_since_submit_ms": elapsed_ms, "event": event, "failure": failure})
        return event, elapsed_ms, ref

    def _mark_not_submitted(self, binding, reason):
        ref = self.mark(binding, "not_submitted", {"reason": reason})
        self.runtime.change(self.run_id, "operation.not_submitted", active=None,
                            active_operation_id=None, evidence_refs=self.refs)
        self.active = self.active_receipt = self.active_cursor = self.active_stage = None
        return ref

    def released(self, receipt):
        confirm = self.registration.confirm_release
        return confirm is not None and confirm(self.target_description, receipt)

    @staticmethod
    def _pending(binding, receipt):
        if receipt.get("actionId") != binding["action_id"] or receipt.get("replayed", False) is not False:
            raise ApiFault("RESULT_UNKNOWN", "Receipt did not confirm this operation's identity")
        phase = receipt.get("status")
        if phase not in _PENDING_ACTIONS | _TERMINAL_ACTIONS:
            raise ApiFault("RESULT_UNKNOWN", "Receipt did not report a recognized native status")
        return phase in _PENDING_ACTIONS

    @staticmethod
    def _owned_input_state(binding, receipt, released, conditional_inputs=()):
        if receipt["status"] in _PENDING_ACTIONS:
            return "unknown"
        if receipt["status"] == "rejected" or (receipt["status"] == "failed"
                                              and (receipt.get("detail") or {}).get("notExecuted") is True):
            return "not_held"
        kind = binding["action"]["kind"]
        detail = receipt.get("detail") or {}
        transport = detail.get("transport")
        if kind not in _HELD_INPUTS and (kind not in conditional_inputs or transport == "direct"):
            return "not_held"
        if binding.get("native_stop_action") is True and detail.get("released") is True:
            return "released"
        return "released" if released else "unknown"

    async def _stop_original(self, binding, deadline, stop_kind):
        stop = self.new_binding({"kind": stop_kind, "targetActionId": binding["action_id"]})
        self.mark(stop, "bound")
        self.track_driver_operation(stop["operation_id"])
        self.active_stop_sent = True
        started = monotonic()
        try:
            stop_receipt = await self.runtime.client.submit(stop, deadline=deadline)
            self.record_receipt(stop, "receipt", stop_receipt)
        except (ApiFault, OSError):
            # A failed stop response cannot prove anything about the original.
            pass
        finally:
            self.span("cancel_dispatch", started, operation_id=stop["operation_id"])

    async def cleanup(self, grace_ms):
        binding = self.active
        if binding is None:
            return self.last_release or cancellation("stopped", "not_held")
        deadline = monotonic() + grace_ms / 1000
        if binding.get("fixture"):
            return cancellation("unknown", "unknown",
                                effects=[{"operation_id": binding["operation_id"], "status": "unknown"}])
        original_kind = binding["action"]["kind"]
        use_generic = "stop_action" in self.target_description.get("actions", ())
        last_ref = None
        try:
            async with asyncio.timeout_at(deadline):
                delay = 0.025
                stop_sent = self.active_stop_sent
                receipt = self.active_receipt if use_generic else None
                # The accepted receipt already binds the exact original ID. A
                # generic stop can cancel queued work without a status round trip.
                if receipt is None:
                    receipt = await self.runtime.client.status(binding, deadline=deadline)
                cursor = self.active_cursor
                if type(cursor) is not int:
                    cursor = receipt.get("cursor")
                while True:
                    pending = self._pending(binding, receipt)
                    ref = last_ref = self.record_receipt(binding, "cleanup_status", receipt)
                    owned = self._owned_input_state(binding, receipt, self.released(receipt),
                                        self.runtime.registry.conditional_inputs)
                    effect = {"operation_id": binding["operation_id"], "status": receipt["status"]}
                    if owned != "unknown":
                        return cancellation("stopped", owned, refs=[ref], effects=[effect])
                    if not pending:
                        break
                    if not stop_sent and (use_generic or original_kind == "move"):
                        stop_kind = "stop_action" if use_generic else "stop_move"
                        if not use_generic:
                            target = await self.runtime.client.describe(binding["target"])
                            if (target["target"] != binding["target"] or target["context_ref"] != binding["context_ref"]
                                    or stop_kind not in target["actions"] or receipt["status"] != "accepted"):
                                break
                        stop_sent = True
                        await self._stop_original(binding, deadline, stop_kind)
                    elif not stop_sent and original_kind not in (_HELD_INPUTS | self.runtime.registry.conditional_inputs):
                        # Legacy drivers expose no way to interrupt these actions.
                        break
                    receipt = await self._await_original(binding, deadline, cursor, delay, cleanup=True)
                    if type(cursor) is not int:
                        cursor = receipt.get("cursor")
                    delay = min(delay * 1.5, 0.2)
        except (TimeoutError, ApiFault, OSError):
            pass
        return cancellation("unknown", "unknown", refs=[last_ref] if last_ref else [],
                            effects=[{"operation_id": binding["operation_id"], "status": "unknown"}])


class Runtime:
    def __init__(self, *, database, client, evidence, models, registry, cleanup_grace_ms=2000,
                 max_timeout_ms=600000, planner_policies=None, provenance: dict | None = None,
                 deployment_records: dict[tuple[str, str], dict] | None = None, knowledge=None,
                 knowledge_scope=None, verification=None):
        self.repository = Repository(database)
        self.client = client
        self.evidence = evidence
        self.models = models
        self.knowledge = knowledge
        self.verification = verification
        self.knowledge_scope = dict(knowledge_scope or {})
        self.planner_policies = planner_policies or {}
        self.provenance = provenance or {}
        self.deployment_records = deployment_records
        self.registry = registry
        self.cleanup_grace_ms = cleanup_grace_ms
        self.max_timeout_ms = max_timeout_ms
        self.runtime_instance_id = uuid4().hex
        self.tasks = {}
        self.shutdown_runs = set()
        self.recovering = {}
        self.recovery_retry = {}
        self.waiters = set()
        self.timing_jobs = set()
        self.closing = False

    async def initialize(self):
        self.repository.open()
        try:
            open_writer = getattr(self.evidence, "open_writer", None)
            if open_writer is not None:
                open_writer()
            for run_id in self.repository.unfinished():
                _, _, active, old_cancel = self.repository.run(run_id)
                effects = [{"operation_id": active["operation_id"], "status": "unknown"}] if active else []
                self.change(run_id, "run.interrupted", state="interrupted", phase="recovered",
                            cancellation=cancellation("unknown" if active else "stopped",
                                                      "unknown" if active else "not_held",
                                                      accepted=bool(old_cancel and old_cancel["accepted"]),
                                                      effects=effects))
        except BaseException:
            self.repository.close()
            close_writer = getattr(self.evidence, "close_writer", None)
            if close_writer is not None:
                close_writer()
            raise

    async def close(self):
        self.closing = True
        tasks = list(self.tasks.items())
        for run_id, (_, stopped) in tasks:
            if not stopped.is_set():
                self.shutdown_runs.add(run_id)
                with contextlib.suppress(ApiFault, OSError):
                    _, view, active, _ = self.repository.run(run_id)
                    if view["state"] not in TERMINAL:
                        result = cancellation("requested", "pending" if active else "not_held")
                        self.change(run_id, "run.shutdown_requested", state="cancelling", phase="cleanup",
                                    cancellation=result)
                stopped.set()
        if tasks:
            await asyncio.gather(*(task for _, (task, _) in tasks), return_exceptions=True)
        recoveries = list(self.recovering.values())
        for task in recoveries:
            task.cancel()
        if recoveries:
            await asyncio.gather(*recoveries, return_exceptions=True)
        if self.timing_jobs:
            await asyncio.gather(*self.timing_jobs)
        self.repository.close()
        close_writer = getattr(self.evidence, "close_writer", None)
        if close_writer is not None:
            close_writer()

    async def _archive_timings(self, run_id, ctx):
        with contextlib.suppress(ApiFault, OSError):
            ref = await asyncio.to_thread(self.evidence.put, run_id=run_id, kind="timing", data=ctx.timing_data())
            _, view, _, _ = self.repository.run(run_id)
            self.change(run_id, "run.timing_saved", evidence_refs=[*view["evidence_refs"], ref])

    def change(self, run_id, event, **fields):
        view = self.repository.change(run_id, event, **fields)
        for event_run, waiter in self.waiters:
            if event_run == run_id:
                waiter.set()
        return view

    def control_state(self, target):
        return "busy" if self.repository.active_run(target) else "available"

    def active_operations(self, target):
        try:
            bindings = self.repository.active_operations(target)
        except ApiFault as exc:
            if exc.code != "STORAGE_UNAVAILABLE":
                raise
            return None
        return [{"operation_id": item["operation_id"], "action": item["action"]["kind"],
                 "status": "requires_resolution"} for item in bindings]

    async def get_capabilities(self, p):
        target = await self.client.describe(p["target"])
        catalog = {"behaviors": [], "tests": [], "goal_profiles": []}
        for kind, section in (("behavior", "behaviors"), ("test", "tests"), ("goal", "goal_profiles")):
            for entry in self.registry.entries[kind].values():
                if entry.available(target) and (kind != "goal" or entry.check_goal is not None):
                    descriptor = entry.descriptor
                    if kind == "behavior":
                        descriptor = {**descriptor, "read_only": entry.read_only}
                    catalog[section].append(descriptor)
        catalog.update(observations=target["observations"], diagnostics=target.get("diagnostics", {}),
                       limits={"max_timeout_ms": self.max_timeout_ms, "cleanup_grace_ms": self.cleanup_grace_ms})
        sections = p.get("sections", catalog)
        if "negotiated" in sections:
            if target["target"] != p["target"]:
                raise ApiFault("STALE_CONTEXT", "Negotiated capabilities belong to another instance")
            catalog["negotiated"] = {k: target[k] for k in (
                "actions", "observations", "native_queries", "semantic_reads", "driver_capabilities",
                "event_kinds", "version_properties", "observation_fields", "sampling_freshness") if k in target}
        observation_details = {}
        if "observations" in sections:
            observation_details["observation_fields"] = target.get("observation_fields", [])
            for key in ("ui_observation_fields", "ui_observation_selectors"):
                if key in target:
                    observation_details[key] = target[key]
            if target.get("xui_capability"):
                observation_details["xui_capability"] = target["xui_capability"]
            if "ui" in target["observations"]:
                queries = set(target.get("native_queries", ()))
                observation_details["ui_inspection"] = {
                    "selector": {"ui.find", "ui.read"} <= queries,
                    "tree": "ui.tree" in queries,
                    "paged_children": {"ui.tree", "ui.tree.entries"} <= queries,
                }
                if target.get("native_ui_control_metadata"):
                    observation_details["ui_inspection"]["structured_controls"] = True
        return {"contract_version": "1.0", "target": target["target"], "build": target.get("build"),
                "runtime_instance_id": self.runtime_instance_id, "driver": target.get("driver"),
                **({"component_identity": target["knowledge_scope"]} if target.get("knowledge_scope") else {}),
                "agent_api": target.get("agent_api"), "driver_api": target.get("driver_api"),
                **{key: catalog[key] for key in sections},
                **observation_details}

    async def start_behavior(self, p, *, host_skill_sha256=None):
        return await self._start("behavior", "behavior", p, host_skill_sha256=host_skill_sha256)

    async def start_test(self, p, *, host_skill_sha256=None):
        return await self._start("test", "test", p, host_skill_sha256=host_skill_sha256)

    async def start_goal(self, p, *, host_skill_sha256=None):
        return await self._start("goal", "goal_profile", p, host_skill_sha256=host_skill_sha256)

    async def _start(self, kind, reference, p, *, host_skill_sha256=None):
        started = monotonic()
        record = {"kind": kind, **p}
        if record.get("parent_run_id") is None:
            record.pop("parent_run_id", None)
        fingerprint = dump(record)
        existing = self.repository.submission(p["submission_id"], fingerprint)
        if existing is not None:
            return handle(existing[1])
        if self.closing:
            raise ApiFault("SOURCE_UNAVAILABLE", "Runtime is closing")
        if p.get("parent_run_id") is not None:
            parent_record, parent_view, _, _ = self.repository.run(p["parent_run_id"])
            parent = load_json(parent_record)
            if (parent_view["state"] not in TERMINAL or parent["kind"] != kind
                    or parent["target"]["environment_id"] != p["target"]["environment_id"]
                    or parent[reference]["name"] != p[reference]["name"]):
                raise ApiFault("PRECONDITION_FAILED", "Parent run must be terminal with the same environment and capability")
        if not 0 < p["timeout_ms"] <= self.max_timeout_ms:
            raise ApiFault("INVALID_ARGUMENT", "Run timeout is outside Runtime limits")
        selected = self.registry.get(kind, p[reference])
        if selected is None:
            raise ApiFault("UNSUPPORTED_CAPABILITY", "Requested registration is unavailable")
        if kind == "goal" and selected.check_goal is None:
            raise ApiFault("PRECONDITION_FAILED", "Goal has no registered completion check")
        validate(selected.descriptor["parameters_schema"], p["parameters"])
        if selected.validate_parameters and not selected.validate_parameters(p["parameters"]):
            raise ApiFault("INVALID_ARGUMENT", "Parameters violate registration constraints")
        if p.get("policy_ref") not in (None, "rules") and p["policy_ref"] not in self.models:
            raise ApiFault("UNSUPPORTED_CAPABILITY", "Requested model policy is unavailable")
        target = await self.client.describe(p["target"])
        if target["target"] != p["target"]:
            raise ApiFault("STALE_CONTEXT", "Target instance changed during admission")
        if missing := selected.missing(target, p["parameters"]):
            raise ApiFault("UNSUPPORTED_CAPABILITY", "Target lacks capabilities required by this registration",
                           {"missing": missing, "submitted": False})
        if self.closing:
            raise ApiFault("SOURCE_UNAVAILABLE", "Runtime is closing")
        view = {"run_id": uuid4().hex, "submission_id": p["submission_id"], "target": p["target"],
                "state": "queued", "runtime_instance_id": self.runtime_instance_id, "kind": kind, "phase": "queued",
                "active_operation_id": None, "last_event_cursor": None, "context_ref": target["context_ref"],
                "test_result": None, "action_result": None, "goal_result": None, "evidence_refs": [],
                "model_call_count": 0}
        try:
            view, inserted = self.repository.admit(p["submission_id"], p["target"], fingerprint, view,
                                                   read_only=selected.read_only)
        except ApiFault as exc:
            if exc.code == "CONTROL_BUSY":
                request, previous, active, _ = self.repository.run(exc.details["run_id"])
                self._probe_if_unresolved(request, previous, active)
            raise
        if inserted:
            run_id = view["run_id"]
            admitted = monotonic()
            queued = perf_counter()
            stopped = asyncio.Event()
            provenance = self._manifest_provenance(target, host_skill_sha256)
            self.tasks[run_id] = asyncio.create_task(
                self._run(run_id, kind, selected, p, target, stopped, started, admitted, queued, provenance)), stopped
        return handle(view)

    async def lookup_submission(self, p):
        row = self.repository.submission(p["submission_id"])
        return {"status": "known" if row else "unknown", "run": handle(row[1]) if row else None}

    def _probe_if_unresolved(self, request, view, binding):
        run_id = view["run_id"]
        if (binding and view["state"] in TERMINAL and not self.closing and run_id not in self.recovering
                and monotonic() >= self.recovery_retry.get(run_id, 0)):
            self.recovering[run_id] = asyncio.create_task(self._read_original_action(run_id, request, binding))

    async def _read_original_action(self, run_id, request, binding):
        try:
            deadline = monotonic() + self.cleanup_grace_ms / 1000
            if binding.get("fixture"):
                recover = getattr(self.verification, "recover", None)
                if not callable(recover):
                    return
                async with asyncio.timeout_at(deadline):
                    status = await asyncio.to_thread(recover, binding["target"], binding["operation_id"])
                _, view, active, _ = self.repository.run(run_id)
                if active != binding or status not in ("sent", "confirmed", "pending"):
                    return
                # A server 'sent' alone never supplies the missing independent observation.
                if status != "confirmed":
                    if binding.get("last_status") != status:
                        self.change(run_id, "fixture.status", active=dict(binding, last_status=status))
                    return
                ref = self.evidence.operation(binding, run_id=run_id, phase="recovery_status",
                                              detail={"status": status})
                self.change(run_id, "fixture.recovered", active=None, active_operation_id=None,
                            evidence_refs=[*view["evidence_refs"], ref])
                return
            async with asyncio.timeout_at(deadline):
                receipt = await self.client.status(binding, deadline=deadline)
            if Execution._pending(binding, receipt):
                return
            request = load_json(request)
            kind = request["kind"]
            entry = self.registry.get(kind, request["goal_profile" if kind == "goal" else kind])
            confirmed = entry is not None and entry.confirm_release is not None and entry.confirm_release(
                binding.get("driver_identity", {}), receipt)
            owned = Execution._owned_input_state(binding, receipt, confirmed, self.registry.conditional_inputs)
            _, view, active, old_cancel = self.repository.run(run_id)
            if active != binding:
                return
            effect = {"operation_id": binding["operation_id"], "status": receipt["status"]}
            if owned == "unknown" and old_cancel and old_cancel["effects"] == [effect]:
                return
            ref = self.evidence.operation(binding, run_id=run_id, phase="recovery_status",
                                          detail={**receipt, "execution_path": receipt_path(receipt)})
            result = cancellation("unknown" if owned == "unknown" else "stopped", owned,
                                  accepted=bool(old_cancel and old_cancel["accepted"]), refs=[ref], effects=[effect])
            self.change(run_id, "operation.recovery_status", cancellation=result,
                        active=binding if owned == "unknown" else None,
                        active_operation_id=binding["operation_id"] if owned == "unknown" else None,
                        evidence_refs=[*view["evidence_refs"], ref])
        except (ApiFault, OSError, TimeoutError):
            # An absent receipt or disconnected source says nothing about prior effects.
            pass
        finally:
            self.recovering.pop(run_id, None)
            if len(self.recovery_retry) >= 256:
                self.recovery_retry.pop(next(iter(self.recovery_retry)))
            self.recovery_retry[run_id] = monotonic() + RECOVERY_RETRY_SECONDS

    async def get_run(self, p):
        run_id = p["run_id"]
        cursor = p.get("cursor")
        limit = p.get("event_limit", 100)
        timeout = p.get("wait_timeout_ms", 0) / 1000
        record, view, active, _ = self.repository.run(run_id)
        page = self.repository.page(run_id, cursor, limit)
        if timeout and view["state"] not in TERMINAL and (not cursor or not page["items"]):
            waiter = asyncio.Event()
            item = (run_id, waiter)
            self.waiters.add(item)
            try:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(waiter.wait(), timeout)
            finally:
                self.waiters.discard(item)
            record, view, active, _ = self.repository.run(run_id)
            page = self.repository.page(run_id, cursor, limit)
        self._probe_if_unresolved(record, view, active)
        view.pop("context_ref", None)
        metrics = view.pop("_run_metrics", {})
        if p.get("view") == "summary":
            return project(view, metrics)
        return {"run": view, "events": page}

    async def cancel_run(self, p):
        run_id = p["run_id"]
        request, view, active, current = self.repository.run(run_id)
        if view["state"] in TERMINAL:
            self._probe_if_unresolved(request, view, active)
            result = dict(current or cancellation("already_terminal", "not_held" if not active else "unknown"))
            result["stop_state"] = "already_terminal" if current is None else result["stop_state"]
        elif current is not None:
            result = current
        else:
            result = cancellation("requested", "pending" if active else "not_held")
            worker = self.tasks.get(run_id)
            if worker is None:
                result = cancellation("unknown", "unknown")
            else:
                self.change(run_id, "run.cancelling", state="cancelling", phase="cleanup", cancellation=result)
                worker[1].set()
        return {"run_id": run_id, "cancellation": result}

    def _manifest_provenance(self, target, host_skill_sha256):
        provenance = dict(self.provenance)
        if host_skill_sha256 is not None:
            provenance["skill"] = {**provenance.get("skill", {}), "host_sha256": host_skill_sha256,
                                   "host_source": "selected_local_skill"}
        if self.deployment_records is None:
            return provenance
        scope = target["target"]
        record = self.deployment_records.get((scope["environment_id"], scope["client_instance_id"]), {})
        handshake = target.get("handshake_verified") is True
        identity = {
            "driver": target.get("driver"), "client_build": target.get("build"),
            "driver_revision": target.get("driver_revision"),
        }
        if any(record.get(key) is not None and value is not None and record[key] != value
               for key, value in identity.items()):
            record = {}
        if record.get("source") == "verified_startup":
            observed = datetime.fromisoformat(record["observed_at_utc"].upper())
            expires = record.get("valid_until_utc")
            now = datetime.now(UTC)
            if (not handshake or any(record[key] != identity[key] for key in ("driver", "client_build"))
                    or observed > now or (expires and datetime.fromisoformat(expires.upper()) <= now)):
                record = {}
        provenance["deployment"] = {
            **scope, "source": "unknown", "driver": identity["driver"], "client_build": identity["client_build"],
            "driver_revision": identity["driver_revision"], "dll_sha256": None, "client_sha256": None,
            "server_pid": None, "server_build": None, "server_sha256": None,
            "observed_at_utc": None, "evidence_sha256": None, **record,
            "scope_handshake_verified": handshake,
        }
        return provenance

    async def _run(self, run_id, kind, registration, p, admission_target, stopped, started, admitted, queued, provenance):
        deadline = admitted + p["timeout_ms"] / 1000
        ctx = Execution(self, run_id, registration, p, deadline, stopped)
        ctx.span("admission", started, ended=admitted)
        ctx.span("dispatch_queue", queued, clock=perf_counter)
        result = None
        stopped_reason = None
        try:
            ctx.manifest_ref = ctx.save("manifest", {
                "knowledge_checked_at": time_ns() / 1e9,
                "kind": kind, "registration": registration.descriptor, "request": p,
                "learning": registration.learning.fingerprint(registration.execute) if registration.learning else None,
                "provenance": provenance, "probe_version": "runtime-timing/1",
                "target": admission_target, "runtime_instance_id": self.runtime_instance_id,
                "root_operation_id": ctx.root_operation_id,
            })
            if stopped.is_set():
                stopped_reason = "cancelled"
            else:
                self.change(run_id, "run.running", state="running", phase="preparing", evidence_refs=ctx.refs)
                execution = asyncio.create_task(self._execute(ctx, kind, registration, p))
                stop_wait = asyncio.create_task(stopped.wait())
                try:
                    done, _ = await asyncio.wait((execution, stop_wait), timeout=max(0, deadline - monotonic()),
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if stopped.is_set() or monotonic() >= deadline or execution not in done:
                        stopped_reason = "cancelled" if stopped.is_set() else "deadline_exceeded"
                    else:
                        result = execution.result()
                finally:
                    for task in (execution, stop_wait):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(execution, stop_wait, return_exceptions=True)
        except asyncio.CancelledError:
            stopped_reason = "cancelled"
        except TimeoutError:
            stopped_reason = "deadline_exceeded"
        except ApiFault as exc:
            ctx.event_health(failure=exc.as_error())
            stopped_reason = str(exc.code).lower()
            with contextlib.suppress(ApiFault, OSError):
                ctx.save("runtime_error", exc.as_error())
        except Exception as exc:
            stopped_reason = "internal_error"
            with contextlib.suppress(ApiFault, OSError):
                ctx.save("runtime_error", {"reason": stopped_reason, "error_type": type(exc).__name__})
        try:
            cleanup = None
            if stopped_reason or ctx.active:
                started = monotonic()
                cleanup = await ctx.cleanup(self.cleanup_grace_ms)
                ctx.span("stop_confirm", started, status=cleanup["stop_state"])
                with contextlib.suppress(ApiFault, OSError):
                    ctx.save("cleanup", {"reason": "runtime_shutdown" if run_id in self.shutdown_runs else stopped_reason,
                                         "result": cleanup,
                                         "duration_ms": (monotonic() - started) * 1000})
            if stopped.is_set():
                stopped_reason = "cancelled"
            if ctx.knowledge_context is not None:
                await ctx.knowledge_context.close()
            if ctx.retire_instance:
                stopped_reason = ctx.metrics.error = "event_source_gap"
            elif ctx.active and ctx.active.get("fixture"):
                stopped_reason = ctx.metrics.error = "result_unknown"
            if stopped_reason or result is None:
                result = self._unfinished_result(ctx, kind, registration, stopped_reason or "internal_error")
            committed_refs = len(ctx.refs)
            batch = getattr(self.evidence, "batch", None)
            try:
                with (batch() if callable(batch) else contextlib.nullcontext()):
                    if ctx.root is not None:
                        ctx.mark(ctx.root, "result", result)
                    result_ref = ctx.save("run_result", {"result": result, "cancellation": cleanup})
                    ctx.save("manifest_result", {
                        "manifest_ref": ctx.manifest_ref, "result_ref": result_ref,
                        "native_submitted_operation_ids": ctx.dispatched_operations,
                        "execution_path": ctx.manifest_path(result),
                        "native_action_receipts": list(ctx.native_receipts.values()),
                        "entrypoint_refs": ctx.entrypoint_refs,
                        "confirmed_stages": result.get("confirmed_stages", []),
                        "evidence_refs": list(ctx.refs),
                    })
            except (ApiFault, OSError):
                del ctx.refs[committed_refs:]
                ctx.metrics.error = "evidence_commit_failed"
                result = self._unfinished_result(ctx, kind, registration, "evidence_commit_failed")
            commit_started = monotonic()
            unresolved = ctx.active if cleanup and cleanup["owned_inputs_state"] == "unknown" else None
            self.change(run_id, "run.finished", state="finished", phase="finished", cancellation=cleanup,
                        _run_metrics=ctx.metrics.finish(registration.descriptor["name"], monotonic() - admitted,
                                                        len(ctx.dispatched_operations)),
                        active=unresolved, active_operation_id=unresolved["operation_id"] if unresolved else None,
                        **{f"{kind if kind != 'behavior' else 'action'}_result": result},
                        evidence_refs=ctx.refs)
            ctx.span("result_commit", commit_started)
            archive = asyncio.create_task(self._archive_timings(run_id, ctx))
            self.timing_jobs.add(archive)
            archive.add_done_callback(self.timing_jobs.discard)
        finally:
            ctx.release_driver_timings()
            self.shutdown_runs.discard(run_id)
            self.tasks.pop(run_id, None)

    async def _execute(self, ctx, kind, registration, p):
        target = await ctx.describe()
        _, view, _, _ = self.repository.run(ctx.run_id)
        if target["context_ref"] != view["context_ref"]:
            raise ApiFault("STALE_CONTEXT", "Client context changed after admission")
        ctx.context_ref = target["context_ref"]
        ctx.target_description = target
        if missing := registration.missing(target, p["parameters"]):
            raise ApiFault("UNSUPPORTED_CAPABILITY", "Target capability changed after admission", {"missing": missing})
        ctx.root = {"operation_id": ctx.root_operation_id, "target": ctx.target, "context_ref": ctx.context_ref}
        ctx.mark(ctx.root, "bound", {"kind": kind, "registration": registration.descriptor["name"]})
        self.change(ctx.run_id, f"run.{kind}", phase=kind, evidence_refs=ctx.refs)
        open_planner = kind == "goal" and registration.execute_policy is None and p.get("policy_ref") in self.models
        initial_knowledge = None
        from ..knowledge import collect_for_registration, knowledge_requirements

        load_optional = (kind in ("behavior", "test") or (kind == "goal" and not open_planner
                         and registration.execute_policy is None)) and bool(registration.optional_knowledge) and self.knowledge is not None
        if knowledge_requirements(registration, p)[0] or load_optional:
            initial_knowledge = await collect_for_registration(
                ctx, registration, p, include_optional=open_planner or load_optional, deadline=ctx.deadline)
        if kind == "goal" and (registration.execute_policy is not None or p.get("policy_ref") in self.models):
            precheck = await registration.check_goal(ctx, p["parameters"], [])
            if precheck["completion"] == "satisfied":
                return precheck
            if registration.execute_policy is not None:
                return await registration.execute_policy(ctx, p)
            from .planner import plan_goal
            return await plan_goal(ctx, registration, p, initial_knowledge=initial_knowledge)
        return await registration.execute(ctx, p["parameters"])

    @staticmethod
    def _unfinished_result(ctx, kind, registration, reason):
        if kind == "behavior":
            status = "unknown" if ctx.active else "cancelled" if reason == "cancelled" else "failed"
            return action_result(ctx.root_operation_id, status, refs=ctx.refs)
        if kind == "test":
            verdict = ("CANCELLED" if reason == "cancelled" else "INCONCLUSIVE" if ctx.active
                       or reason in {"deadline_exceeded", "stale_context", "result_unknown", "evidence_gap"}
                       else "ERROR")
            return {"verdict": verdict, "assertions": [], "evidence_refs": ctx.refs}
        return goal_result(registration, "unknown", reason, ctx.refs)
