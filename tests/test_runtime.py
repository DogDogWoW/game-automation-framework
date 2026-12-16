import asyncio
import copy
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
from time import perf_counter
import unittest

from game_automation_framework.contracts import ApiFault
from game_automation_framework.game_packages.dnf.state import TOWN_WALK_FIELD
from game_automation_framework.ports import ModelFault, ModelReply, PlannerPolicy
from game_automation_framework.registry import build_registry
from game_automation_framework.runtime import Runtime
from game_automation_framework.runtime.service import MAX_TIMING_SPANS, action_result
from game_automation_framework.game_packages.dnf.scenarios.town import FIELDS, MOVEMENT_POSITION_EVENT, POSE_FIELDS, REF, VERIFY_REF


TARGET = {"environment_id": "isolated", "client_instance_id": "client-fixture"}
PARAMETERS = {"direction": "right", "duration_ms": 80, "character": "tester", "town_id": 1, "town_area_id": 2,
              "start": {"min_x": -1, "max_x": 1, "min_y": -1, "max_y": 1},
              "goal": {"min_x": 9, "max_x": 11, "min_y": -1, "max_y": 1}}


class Evidence:
    def __init__(self):
        self.items = []

    def put(self, *, run_id, kind, data):
        self.items.append((run_id, kind, copy.deepcopy(data)))
        return f"artifact:{len(self.items)}"

    def operation(self, binding, *, run_id, phase, detail):
        return self.put(run_id=run_id, kind=phase, data={"binding": binding, "detail": detail})


class Client:
    def __init__(self):
        self.context = "world-1"
        self.position = {"x": 0, "y": 0}
        self.receipt_started = asyncio.Event()
        self.block_move = False
        self.release = True
        self.stop_sent = False
        self.confirm_stop = True
        self.position_available = True
        self.reject_move = False
        self.has_fresh_sample = True
        self.sampling_freshness = True
        self.town_walk = False
        self.native_stop_direction = [4, 4]
        self.native_stop_frame = None
        self.position_push = False
        self.pushed_position = None
        self.sample_age = 1
        self.final_age = None
        self.stale_terminal_motion_once = False
        self.repeat_snapshot = False
        self.describe_after_observation = None
        self.target_override = None
        self.expire_at_transport = False
        self.move_count = 0
        self.sequence = 0
        self.status_reads = []
        self.status_barrier = None
        self.mock_details = False
        self.reject_after_uncertain_submit = False
        self.driver = "fixture_other"
        self.build = "native"

    async def describe(self, target):
        if self.sequence and self.describe_after_observation:
            await self.describe_after_observation()
        return {"target": self.target_override or target, "context_ref": self.context, "actions": ["move", "stop_move"],
                "version_properties": {"synchronous_move_receipts": (self.driver, self.build) == ("mock", "fixture-v1")},
                "observations": ["state"], "driver": self.driver, "build": self.build,
                "sampling_freshness": self.sampling_freshness, "town_walk": self.town_walk,
                "event_kinds": [MOVEMENT_POSITION_EVENT] if self.position_push else [],
                "observation_fields": [{"path": path} for path in FIELDS]}

    async def observe(self, p):
        self.sequence += 1
        fields = {"/position": self.position, "/scene": "town", "/character": "tester",
                  "/details/town_id": 1, "/details/town_area_id": 2,
                  "/details/actor_motion": {"moving": False, "town_walk_active": False},
                  "/details/actor_motion/moving": False, TOWN_WALK_FIELD: False, "/modal": None}
        values = {path: {"availability": "known", "value": copy.deepcopy(fields[path])} for path in p["fields"]}
        if not self.position_available and "/position" in values:
            values["/position"] = {"availability": "unknown", "reason": "fixture omitted position"}
        if self.move_count and self.stale_terminal_motion_once and p.get("max_age_ms") == 0:
            self.stale_terminal_motion_once = False
            values["/details/actor_motion/moving"] = {"availability": "stale", "last_known_value": True}
        sample_age = self.final_age if self.move_count and self.final_age is not None else self.sample_age
        snapshot = 1 if self.repeat_snapshot else self.sequence
        observation = {"target": p["target"], "context_ref": self.context, "source": "client",
                       "authority": "client_observed", "snapshot_ref": f"snapshot-{snapshot}",
                       "version": snapshot, "fields": values, "capture_age_upper_bound_ms": None}
        if "_freshness_fields" in p:
            expected = ("/position", TOWN_WALK_FIELD) if self.town_walk else POSE_FIELDS
            assert tuple(p["_freshness_fields"]) == expected
            observation["_freshness_capture_age_upper_bound_ms"] = (
                sample_age if self.has_fresh_sample and self.position_available else None
            )
        return observation

    async def submit(self, binding, *, deadline):
        if binding["action"]["kind"] == "stop_move":
            self.stop_sent = True
            return {"actionId": binding["action_id"], "status": "dispatched", "detail": {}}
        if self.expire_at_transport:
            assert type(binding["sample_valid_until"]) is float
            raise ApiFault("EVIDENCE_GAP", "Sample expired before transport dispatch",
                           {"reason": "START_SAMPLE_EXPIRED_BEFORE_SEND"})
        self.move_count += 1
        self.receipt_started.set()
        if self.reject_after_uncertain_submit:
            raise ApiFault("RESULT_UNKNOWN", "fixture omitted the first reply")
        if self.position_push:
            return {"actionId": binding["action_id"], "status": "accepted", "cursor": 6}
        return await self.status(binding, deadline=deadline)

    async def wait_action_event(self, target, action_id, kind, cursor, *, deadline, operation_id):
        assert target == TARGET and cursor == 6 and kind == MOVEMENT_POSITION_EVENT
        assert action_id == self.status_reads[-1]
        if self.pushed_position is None:
            return None
        return {"kind": kind, "eventSeq": 8, "data": {"actionId": action_id, **self.pushed_position}}

    async def status(self, binding, *, deadline):
        self.status_reads.append(binding["action_id"])
        if self.status_barrier is not None:
            await self.status_barrier.wait()
        if self.reject_after_uncertain_submit or self.reject_move:
            return {"actionId": binding["action_id"], "status": "rejected", "detail": {}}
        if self.block_move and (not self.stop_sent or not self.confirm_stop):
            return {"actionId": binding["action_id"], "status": "accepted", "detail": {}}
        if self.stop_sent:
            return {"actionId": binding["action_id"], "status": "failed",
                    "detail": {"released": self.release, "releaseInterrupted": not self.release}}
        before = self.position
        self.position = {"x": 10, "y": 0}
        if self.mock_details:
            return {"actionId": binding["action_id"], "status": "observed",
                    "detail": {"transport": "fixture", "released": self.release, "direction": "right",
                               "durationMs": 80, "from": before, "to": self.position}}
        motion = {"status": "observed", "stableAfterRelease": True, "before": before, "after": self.position}
        if self.town_walk and self.native_stop_frame is not None:
            motion.update(stopSource="client_motion_update", nativeMotion={"stopped": self.native_stop_frame})
        elif self.town_walk:
            motion.update(stopSource="client_walk_direction", townWalkDirection=self.native_stop_direction)
        return {"actionId": binding["action_id"], "status": "observed",
                "detail": {"released": self.release, "releaseInterrupted": not self.release,
                           "transport": "client_input", "heldMs": 1 if self.position_push else 80,
                           "movement_observation": motion}}


class AsyncNativeClient(Client):
    def __init__(self, *, stop_effect="queued", started=False):
        super().__init__()
        self.stop_effect = stop_effect
        self.original = None
        self.stop_bodies = []
        self.status_waits = []
        self.started_arrives = asyncio.Event()
        self.terminal_arrives = asyncio.Event()
        if started:
            self.started_arrives.set()

    async def describe(self, target):
        result = await super().describe(target)
        return {**result, "actions": [*result["actions"], "stop_action", "select_clear_card"],
                "event_kinds": [*result["event_kinds"], "action.started"]}

    async def submit(self, binding, *, deadline):
        body = binding["action"]
        if body["kind"] == "stop_action":
            self.stop_bodies.append(body)
            self.terminal_arrives.set()
            return {"actionId": binding["action_id"], "status": "accepted",
                    "cursor": 9, "detail": {"stage": "queued"}}
        assert self.original is None, "an unresolved original was overwritten"
        self.original = binding
        self.receipt_started.set()
        return {"actionId": binding["action_id"], "status": "accepted",
                "cursor": 5, "detail": {"stage": "queued", "stateCursor": 5}}

    async def status(self, binding, *, deadline):
        self.status_reads.append(binding["action_id"])
        raise AssertionError("terminal push should make this status poll unnecessary")

    async def wait_action_event(self, target, action_id, kind, cursor, *, deadline, operation_id):
        assert target == TARGET and action_id == self.original["action_id"]
        assert kind == "action.started" and cursor == 5
        await self.started_arrives.wait()
        return {"kind": kind, "eventSeq": 6, "data": {"actionId": action_id, "status": "running",
                                                      "detail": {"stage": "executing"}}}

    async def wait_status(self, binding, *, deadline, cursor=None):
        assert binding["action_id"] == self.original["action_id"] and cursor == 5
        self.status_waits.append(cursor)
        await self.terminal_arrives.wait()
        if self.stop_bodies and self.stop_effect == "queued":
            return {"actionId": binding["action_id"], "status": "rejected",
                    "detail": {"code": "ACTION_CANCELLED", "notExecuted": True,
                               "stopRequested": True, "released": True}}
        if self.stop_bodies and self.stop_effect == "unresolved":
            return {"actionId": binding["action_id"], "status": "failed", "detail": {}}
        if self.stop_bodies and self.stop_effect == "atomic":
            return {"actionId": binding["action_id"], "status": "dispatched", "detail": {"transport": "direct"}}
        if self.stop_bodies and self.stop_effect in {"held", "interrupted"}:
            return {"actionId": binding["action_id"], "status": "failed",
                    "detail": {"released": True, "releaseInterrupted": self.stop_effect == "interrupted",
                               "stopRequested": True}}
        return await Client.status(self, binding, deadline=deadline)


class Model:
    def __init__(self, client):
        self.client = client
        self.calls = []
        self.deadlines = []
        self.fault = None
        self.mode = "valid"

    async def generate(self, request, *, deadline):
        self.calls.append(request)
        self.deadlines.append(deadline)
        if self.fault:
            self.client.position = {"x": len(self.calls), "y": 0}
            raise self.fault
        metadata = {"profile_ref": request.profile_ref, "requested_model": "fixture",
                    "effective_settings": {}, "version_pinned": False}
        if self.mode == "normalized-retry" and len(self.calls) == 1:
            error = ApiFault("SOURCE_UNAVAILABLE", "Unavailable", {
                "reason": "MODEL_PROVIDER_FAILURE", "http_status": 503, "submitted": True,
            })
            return ModelReply(request.model_request_id, request.attempt_id, "provider_error", None,
                              error.as_error(), 10, {"measurement": "unknown"}, metadata)
        if self.mode in ("wrong_context", "registered_transition", "transition_pending") and (
                self.mode != "transition_pending" or len(self.calls) == 2):
            self.client.context = "world-2"
        if self.mode == "wrong_instance":
            self.client.context = "world-2"
            self.client.target_override = {**TARGET, "client_instance_id": "another-client"}
        if self.mode == "fact_changed":
            self.client.position = {"x": 10, "y": 0}
        reference = REF if self.client.position["x"] == 0 else VERIFY_REF
        if self.mode == "verify-first" and len(self.calls) == 1:
            reference = VERIFY_REF
        if self.mode in ("repeat", "fact_changed", "transition_pending"):
            reference = REF
        content = {"schema_version": "planner-decision/1", "decision": "execute",
                   "steps": [{"behavior": reference["name"], "version": reference["version"],
                              "parameters": PARAMETERS}]}
        return ModelReply(
            request.model_request_id, request.attempt_id, "completed", {} if self.mode == "invalid" else content,
            None, 0, {"measurement": "unknown"}, metadata,
        )


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "runs.sqlite3"
        self.client = Client()
        self.evidence = Evidence()
        self.model = Model(self.client)
        self.runtime = self.create_runtime()
        await self.runtime.initialize()
        self.addAsyncCleanup(self.runtime.close)

    def create_runtime(self):
        return Runtime(database=self.database, client=self.client, evidence=self.evidence,
                       models={"probe": self.model}, registry=build_registry(), cleanup_grace_ms=150)

    @staticmethod
    def request(key, kind="test", **updates):
        return {"target": TARGET, "submission_id": key, kind: REF, "timeout_ms": 2000,
                "parameters": copy.deepcopy(PARAMETERS), **updates}

    @staticmethod
    def payload(call):
        return json.loads(call.messages[1]["content"])

    async def terminal(self, handle):
        query = {"run_id": handle["run_id"], "wait_timeout_ms": 100}
        async with asyncio.timeout(3):
            while True:
                view = (await self.runtime.get_run(query))["run"]
                if view["state"] in {"finished", "interrupted"}:
                    return view

    async def test_dedup_conflict_and_busy_are_atomic(self):
        self.client.block_move = True
        request = self.request("same")
        first, replay = await asyncio.gather(self.runtime.start_test(request), self.runtime.start_test(request))
        self.assertEqual(first["run_id"], replay["run_id"])
        self.assertEqual(self.runtime.control_state(TARGET), "busy")
        with self.assertRaises(ApiFault) as conflict:
            await self.runtime.start_test(self.request("same", timeout_ms=3000))
        self.assertEqual(conflict.exception.code, "IDEMPOTENCY_CONFLICT")
        with self.assertRaises(ApiFault) as busy:
            await self.runtime.start_test(self.request("different"))
        self.assertEqual(busy.exception.code, "CONTROL_BUSY")
        lookup = await self.runtime.lookup_submission({"submission_id": "same"})
        self.assertEqual(lookup["run"]["run_id"], first["run_id"])

    async def test_read_only_runs_share_target_with_writer_and_cancel_independently(self):
        reader_started = asyncio.Event()
        release_readers = asyncio.Event()

        async def inspect(ctx, _):
            reader_started.set()
            await release_readers.wait()
            return action_result(ctx.root_operation_id, "observed")

        registration = self.runtime.registry.get("behavior", VERIFY_REF)
        key = (VERIFY_REF["name"], VERIFY_REF["version"])
        self.runtime.registry.entries["behavior"][key] = replace(registration, execute=inspect)

        def reader_request(key):
            return self.request(key, kind="behavior", behavior=VERIFY_REF)

        reader = await self.runtime.start_behavior(reader_request("reader"))
        await asyncio.wait_for(reader_started.wait(), 1)
        self.assertEqual(self.runtime.control_state(TARGET), "available")
        self.client.block_move = True
        writer = await self.runtime.start_test(self.request("writer"))
        await asyncio.wait_for(self.client.receipt_started.wait(), 1)
        another, replay = await asyncio.gather(
            self.runtime.start_behavior(reader_request("another")),
            self.runtime.start_behavior(reader_request("reader")),
        )
        self.assertEqual(reader["run_id"], replay["run_id"])
        self.assertNotEqual(reader["run_id"], another["run_id"])
        with self.assertRaises(ApiFault) as busy:
            await self.runtime.start_test(self.request("another-writer"))
        self.assertEqual(busy.exception.code, "CONTROL_BUSY")
        self.assertEqual(busy.exception.details["run_id"], writer["run_id"])

        cancellation = await self.runtime.cancel_run({"run_id": reader["run_id"]})
        self.assertEqual(cancellation["cancellation"]["owned_inputs_state"], "not_held")
        self.assertEqual((await self.terminal(reader))["action_result"]["status"], "cancelled")
        release_readers.set()
        self.assertEqual((await self.terminal(another))["action_result"]["status"], "observed")
        self.assertEqual(self.runtime.control_state(TARGET), "busy")
        self.assertEqual(self.client.move_count, 1)
        self.assertFalse(self.client.stop_sent)

    def fixture_behavior(self, execute, *, read_only=False):
        key = VERIFY_REF["name"], VERIFY_REF["version"]
        entries = self.runtime.registry.entries["behavior"]
        entries[key] = replace(entries[key], execute=execute, read_only=read_only)

    async def test_fixture_write_guard_recovery_and_no_retry(self):
        calls = []
        class Fixture:
            def dispatch(self, target, operation_id, operation, **criteria):
                calls.append(operation_id)
                raise OSError("lost receipt")

            def recover(self, target, operation_id):
                assert operation_id == calls[0]
                return "sent"

        self.runtime.verification = Fixture()

        async def execute(ctx, _):
            await ctx.fixture_action("clear", origin={})

        self.fixture_behavior(execute, read_only=True)
        reader = await self.runtime.start_behavior(self.request("read", kind="behavior", behavior=VERIFY_REF))
        self.assertEqual((await self.terminal(reader))["action_result"]["status"], "failed")
        self.assertFalse(calls)
        self.fixture_behavior(execute)
        writer = await self.runtime.start_behavior(self.request("write", kind="behavior", behavior=VERIFY_REF))
        view = await self.terminal(writer)
        self.assertEqual(view["active_operation_id"], calls[0])
        await self.runtime.close()
        self.runtime = self.create_runtime()
        self.runtime.verification = Fixture()
        await self.runtime.initialize()
        self.addAsyncCleanup(self.runtime.close)
        await self.runtime.get_run({"run_id": writer["run_id"]})
        await asyncio.gather(*self.runtime.recovering.values())
        with self.assertRaises(ApiFault) as error:
            await self.runtime.start_test(self.request("second"))
        self.assertEqual(error.exception.code, "CONTROL_BUSY")
        self.assertEqual(len(calls), 1)

    async def test_fixture_confirmation_binds_original(self):
        class Fixture:
            def dispatch(self, target, operation_id, operation, **criteria):
                if operation == "confirm":
                    return {"status": "confirmed"}
                return {"operationId": operation_id, "status": "sent"}

        self.runtime.verification = Fixture()

        async def execute(ctx, _):
            row = await ctx.fixture_action("clear")
            with self.assertRaises(ApiFault):
                await ctx.fixture_action("confirm", origin="wrong")
            with self.assertRaises(ApiFault):
                await ctx.fixture_action("clear")
            await ctx.fixture_action("confirm", origin=row["operationId"])
            return action_result(ctx.root_operation_id, "succeeded")

        self.fixture_behavior(execute)
        view = await self.terminal(await self.runtime.start_behavior(
            self.request("confirmed", kind="behavior", behavior=VERIFY_REF)))
        self.assertIsNone(view["active_operation_id"])
        self.assertEqual(view["action_result"]["status"], "succeeded")

    async def test_evidence_commit_failure_never_passes(self):
        put = self.evidence.put
        def fail(**kwargs):
            if kwargs["kind"] == "manifest_result":
                raise OSError("disk full")
            return put(**kwargs)

        self.evidence.put = fail
        view = await self.terminal(await self.runtime.start_test(self.request("evidence")))
        summary = await self.runtime.get_run({"run_id": view["run_id"], "view": "summary"})
        self.assertEqual(summary["status"], "unknown")
        self.assertEqual(summary["capability_gaps"][0]["reason"], "evidence_commit_failed")

    async def test_source_loss_forces_unknown_even_on_scenario_success(self):
        async def execute(ctx, _):
            ctx.event_health(event={"kind": "events.gap", "data": {"sourceGap": True}})
            with self.assertRaises(ApiFault):
                ctx.guard()
            return action_result(ctx.root_operation_id, "succeeded")

        self.fixture_behavior(execute)
        view = await self.terminal(await self.runtime.start_behavior(
            self.request("gap", kind="behavior", behavior=VERIFY_REF)))
        summary = await self.runtime.get_run({"run_id": view["run_id"], "view": "summary"})
        self.assertEqual(summary["status"], "unknown")
        self.assertEqual(summary["capability_gaps"][0]["reason"], "event_source_gap")

    async def test_read_only_run_rejects_native_action_before_binding(self):
        registration = self.runtime.registry.get("behavior", VERIFY_REF)

        async def execute(ctx, _):
            await ctx.native_action({"kind": "move"}, registration=registration,
                                    sample_valid_until=perf_counter() + 1)

        key = (VERIFY_REF["name"], VERIFY_REF["version"])
        self.runtime.registry.entries["behavior"][key] = replace(registration, execute=execute)
        run = await self.runtime.start_behavior(self.request("reader", kind="behavior", behavior=VERIFY_REF))
        view = await self.terminal(run)
        self.assertEqual(view["action_result"]["status"], "failed")
        self.assertIsNone(view["active_operation_id"])
        error = next(data for _, kind, data in self.evidence.items if kind == "runtime_error")
        self.assertEqual(error["code"], "PRECONDITION_FAILED")
        self.assertEqual(self.client.move_count, 0)
        self.assertFalse(self.client.stop_sent)

    async def test_negotiated_capabilities_are_scoped_and_opt_in(self):
        target = await self.client.describe(TARGET)
        catalog = await self.runtime.get_capabilities({"target": TARGET, "sections": ["negotiated"]})
        self.assertEqual(catalog["target"], TARGET)
        self.assertEqual(catalog["negotiated"]["actions"], target["actions"])
        self.assertEqual(catalog["negotiated"]["observations"], target["observations"])
        self.assertNotIn("context_ref", catalog["negotiated"])
        self.assertNotIn("negotiated", await self.runtime.get_capabilities({"target": TARGET}))

    async def test_capabilities_project_read_only_and_target_ui_observations(self):
        legacy = await self.runtime.get_capabilities({"target": TARGET})
        behaviors = {entry["name"]: entry for entry in legacy["behaviors"]}
        self.assertIs(behaviors[VERIFY_REF["name"]]["read_only"], True)
        self.assertIs(behaviors[REF["name"]]["read_only"], False)
        ui_observations = {"ui_observation_fields": ["/ui"], "ui_observation_selectors": ["ui"]}
        self.assertTrue(ui_observations.keys().isdisjoint(legacy))

        describe = self.client.describe

        async def describe_ui(target):
            base = await describe(target)
            return {**base, **ui_observations,
                    "observations": [*base["observations"], "ui"], "native_ui_control_metadata": True}

        self.client.describe = describe_ui
        observations = await self.runtime.get_capabilities({"target": TARGET, "sections": ["observations"]})
        self.assertEqual(observations["observation_fields"], legacy["observation_fields"])
        self.assertEqual({key: observations[key] for key in ui_observations}, ui_observations)
        self.assertTrue(observations["ui_inspection"]["structured_controls"])
        behavior_only = await self.runtime.get_capabilities({"target": TARGET, "sections": ["behaviors"]})
        self.assertTrue(ui_observations.keys().isdisjoint(behavior_only))

    async def test_fixed_zero_model_and_cursor_binding(self):
        handle = await self.runtime.start_test(self.request("fixed"))
        result = await self.terminal(handle)
        self.assertEqual(result["test_result"]["verdict"], "PASS")
        self.assertEqual(result["model_call_count"], 0)
        self.assertEqual(self.client.move_count, 1)
        self.assertEqual(self.runtime.control_state(TARGET), "available")
        await asyncio.gather(*self.runtime.timing_jobs)
        timing = next(data for _, kind, data in self.evidence.items if kind == "timing")
        self.assertGreater(timing["io_ms"]["evidence_write"], 0)
        self.assertEqual(timing["io_ms"]["verification_read"], 0)
        self.assertTrue({"admission", "dispatch_queue", "native_submit_wait", "result_commit"}
                        <= {item["category"] for item in timing["spans"]})
        self.assertTrue(all(item["ended"] >= item["started"] for item in timing["spans"]))
        page = (await self.runtime.get_run({"run_id": handle["run_id"], "event_limit": 1}))["events"]
        self.assertEqual(page["items"][0]["type"], "run.queued")
        with self.assertRaises(ApiFault) as error:
            await self.runtime.get_run({"run_id": handle["run_id"], "cursor": "different.1"})
        self.assertEqual(error.exception.code, "CURSOR_EXPIRED")

    async def test_dispatch_and_adapter_use_performance_counter_domain(self):
        submit = self.client.submit
        adapter_spans = {}

        async def measured_submit(binding, *, deadline):
            started = perf_counter()
            receipt = await submit(binding, deadline=deadline)
            operation_id = binding["operation_id"]
            adapter_spans[operation_id] = [{"span_id": "fixture-write", "category": "native_write",
                                            "operation_id": operation_id, "started": started,
                                            "ended": perf_counter(), "status": "complete"}]
            return receipt

        self.client.submit = measured_submit
        self.client.operation_spans = lambda operation_id: adapter_spans.get(operation_id, [])
        run = await self.runtime.start_test(self.request("dispatch-clock"))
        result = await self.terminal(run)
        self.assertEqual(result["test_result"]["verdict"], "PASS")
        await asyncio.gather(*self.runtime.timing_jobs)
        timing = next(data for _, kind, data in self.evidence.items if kind == "timing")
        spans = {span["category"]: span for span in timing["spans"]}
        target = spans["dispatch_target_check"]
        local = spans["dispatch_local_prepare"]
        write = spans["native_write"]
        self.assertEqual({span["operation_id"] for span in (target, local, write)}, {write["operation_id"]})
        self.assertEqual({span["clock_domain"] for span in (target, local, write)},
                         {f"{self.runtime.runtime_instance_id}:python.perf_counter"})
        self.assertEqual(target["ended"], local["started"])
        self.assertLessEqual(target["started"], target["ended"])
        self.assertLessEqual(local["started"], local["ended"])
        self.assertLessEqual(local["ended"], write["started"])
        self.assertEqual(spans["native_submit_wait"]["clock_domain"],
                         f"{self.runtime.runtime_instance_id}:python.monotonic")

    async def test_adapter_timing_for_a_long_run_retains_its_first_and_last_samples(self):
        from game_automation_framework.adapters import DriverAdapter

        adapter = DriverAdapter([{"pipe": r"\\.\pipe\timing-sink-fixture"}], None)
        self.client.track_operation_timing = adapter.track_operation_timing
        self.client.untrack_operation_timing = adapter.untrack_operation_timing
        submit = self.client.submit

        async def measured_submit(binding, *, deadline):
            for index in range(1000):
                adapter._trace(adapter.targets[0], {"span_id": f"native-{index}", "category": "ipc_roundtrip",
                                                   "operation_id": binding["operation_id"], "sequence": index})
            return await submit(binding, deadline=deadline)

        self.client.submit = measured_submit
        run = await self.runtime.start_test(self.request("long-live-timing"))
        self.assertEqual((await self.terminal(run))["test_result"]["verdict"], "PASS")
        await asyncio.gather(*self.runtime.timing_jobs)
        timing = next(data for _, kind, data in self.evidence.items if kind == "timing")
        adapter_samples = [span["sequence"] for span in timing["spans"] if span["category"] == "ipc_roundtrip"]
        self.assertEqual(adapter_samples, [*range(64), *range(936, 1000)])
        self.assertEqual(timing["dropped_adapter_spans"], 872)
        self.assertFalse(adapter.timing_sinks)

    async def test_result_is_readable_while_timing_archive_waits(self):
        release_timing = Event()
        self.addCleanup(release_timing.set)
        put = self.evidence.put

        def delayed_archive(*, run_id, kind, data):
            if kind == "timing" and not release_timing.wait(3):
                raise AssertionError("test did not release timing archive")
            return put(run_id=run_id, kind=kind, data=data)

        self.evidence.put = delayed_archive
        try:
            run = await self.runtime.start_test(self.request("timing-after-result"))
            async with asyncio.timeout(1):
                result = await self.terminal(run)
            self.assertEqual(result["test_result"]["verdict"], "PASS")
            self.assertNotIn("timing", [kind for _, kind, _ in self.evidence.items])
        finally:
            release_timing.set()
        await asyncio.gather(*self.runtime.timing_jobs)
        final = (await self.runtime.get_run({"run_id": run["run_id"]}))["run"]
        self.assertEqual(final["test_result"], result["test_result"])
        self.assertEqual(len(final["evidence_refs"]), len(result["evidence_refs"]) + 1)

    async def test_manifest_records_mixed_native_paths_and_leaves_unknown_path_empty(self):
        actions = {"select_dungeon": ("observed", "direct"), "press_binding": ("dispatched", "client_input"),
                   "return_to_town": ("observed", "future_transport"), "select_clear_card": ("rejected", "direct")}

        async def submit(binding, *, deadline):
            status, transport = actions[binding["action"]["kind"]]
            return {"actionId": binding["action_id"], "status": status,
                    "detail": {"transport": transport, "released": True, "releaseInterrupted": False}}

        self.client.submit = submit
        ref = {**REF, "version": "2.0"}
        base = self.runtime.registry.get("test", REF)

        async def execute(ctx, _parameters):
            for kind in actions:
                await ctx.native_action({"kind": kind}, registration=base, sample_valid_until=perf_counter() + 1)
            return {"verdict": "PASS", "assertions": [], "evidence_refs": ctx.refs}

        self.runtime.registry.add("test", replace(base, descriptor={**base.descriptor, **ref}, execute=execute))
        run = await self.runtime.start_test(self.request("mixed-native-path", test=ref))
        result = await self.terminal(run)
        self.assertEqual(result["test_result"]["verdict"], "PASS")
        manifest = next(data for _, kind, data in self.evidence.items if kind == "manifest_result")
        receipts = manifest["native_action_receipts"]
        self.assertIsNone(manifest["execution_path"])
        self.assertEqual([item["execution_path"] for item in receipts],
                         ["client_business_entry", "input", None, None])
        self.assertEqual([item["operation_id"] for item in receipts], manifest["native_submitted_operation_ids"])
        for item in receipts:
            evidence = self.evidence.items[int(item["evidence_ref"].split(":")[1]) - 1][2]
            status, transport = actions[evidence["binding"]["action"]["kind"]]
            self.assertEqual(evidence["detail"]["execution_path"], item["execution_path"])
            self.assertEqual(evidence["detail"]["status"], status)
            self.assertEqual(evidence["detail"]["detail"]["transport"], transport)

    async def test_long_run_keeps_both_timing_sources_and_correlates_scene_operations(self):
        adapter_spans = {}

        def track(operation_id, operation):
            started = perf_counter()
            adapter_spans[operation_id] = [{"span_id": f"{operation_id}:{index}", "category": "adapter_rpc",
                                            "operation_id": operation_id, "started": started, "ended": started,
                                            "status": "complete", "method": operation}
                                           for index in range(130 if operation == "action" else 1)]

        async def scene_state(target, fields, *, deadline, operation_id):
            track(operation_id, "state")
            return {"target": target, "context_ref": self.client.context, "values": {}, "cursor": 7}

        async def native_query(target, method, params, *, deadline, operation_id):
            track(operation_id, method)
            return {}

        async def wait_scene_event(target, kind, data, cursor, *, deadline, operation_id):
            track(operation_id, "wait")
            return None

        submit = self.client.submit

        async def timed_submit(binding, *, deadline):
            track(binding["operation_id"], "action")
            return await submit(binding, deadline=deadline)

        self.client.scene_state = scene_state
        self.client.native_query = native_query
        self.client.wait_scene_event = wait_scene_event
        self.client.submit = timed_submit
        self.client.operation_spans = lambda operation_id: adapter_spans.get(operation_id, [])
        self.client.operation_span_drop_count = lambda operation_id: 7 if len(adapter_spans[operation_id]) == 130 else 0

        ref = {**REF, "version": "2.0"}
        base = self.runtime.registry.get("test", REF)

        async def execute(ctx, _parameters):
            await ctx.scene_state(("/scene",))
            await ctx.native_query("panel.read", {"panel": "inventory"})
            await ctx.wait_scene_event("scene.room_ready", {}, 7, timeout_ms=100)
            for _ in range(MAX_TIMING_SPANS):
                ctx.span("fixture_step", perf_counter(), clock=perf_counter)
            await ctx.native_action({"kind": "move"}, registration=base, sample_valid_until=perf_counter() + 1)
            return {"verdict": "PASS", "assertions": [], "evidence_refs": ctx.refs}

        self.runtime.registry.add("test", replace(base, descriptor={**base.descriptor, **ref}, execute=execute))
        run = await self.runtime.start_test(self.request("long-run-timing", test=ref))
        result = await self.terminal(run)
        self.assertEqual(result["test_result"]["verdict"], "PASS")
        await asyncio.gather(*self.runtime.timing_jobs)
        timing = next(data for _, kind, data in self.evidence.items if kind == "timing")
        self.assertEqual(len(timing["spans"]), MAX_TIMING_SPANS)
        adapter = [span for span in timing["spans"] if span["category"] == "adapter_rpc"]
        self.assertEqual(len(adapter), MAX_TIMING_SPANS // 2)
        self.assertEqual(timing["dropped_adapter_spans"], 7 + 133 - len(adapter))
        self.assertEqual(timing["dropped_spans"], timing["dropped_runtime_spans"] + timing["dropped_adapter_spans"])
        self.assertGreater(timing["dropped_runtime_spans"], 0)
        self.assertIn("result_commit", [span["category"] for span in timing["spans"]])
        self.assertTrue(adapter[-1]["span_id"].endswith(":129"))
        method_categories = {"scene_state": "state", "native_query": "panel.read", "wait_scene_event": "wait",
                             "native_submit_wait": "action"}
        runtime_ids = {span["category"]: span["operation_id"] for span in timing["spans"]}
        adapter_ids = {span["method"]: span["operation_id"] for span in adapter}
        self.assertEqual(len(set(adapter_ids.values())), 4)
        for category, method in method_categories.items():
            self.assertEqual(runtime_ids[category], adapter_ids[method])

    async def test_binding_commit_failure_does_not_submit_native_action(self):
        change = self.runtime.repository.change

        def fail_bound(run_id, event, **fields):
            if event == "operation.bound":
                raise ApiFault("STORAGE_UNAVAILABLE", "injected binding write failure")
            return change(run_id, event, **fields)

        self.runtime.repository.change = fail_bound
        run = await self.runtime.start_test(self.request("binding-write-failure"))
        result = await self.terminal(run)
        self.assertEqual(result["test_result"]["verdict"], "ERROR")
        self.assertEqual(self.client.move_count, 0)

    async def test_mock_receipt_is_accepted_only_for_verified_fixture(self):
        self.client.mock_details = True
        for driver, build, expected in (("mock", "fixture-v1", "PASS"),
                                         ("fixture_other", "native", "INCONCLUSIVE")):
            self.client.driver, self.client.build = driver, build
            self.client.position = {"x": 0, "y": 0}
            result = await self.terminal(await self.runtime.start_test(self.request(driver)))
            self.assertEqual(result["test_result"]["verdict"], expected)

    async def test_unconfirmed_release_never_passes(self):
        self.client.release = False
        result = await self.terminal(await self.runtime.start_test(self.request("unreleased")))
        self.assertEqual(result["test_result"]["verdict"], "INCONCLUSIVE")

    async def test_fixed_verdict_distinguishes_start_rejection_and_evidence_gaps(self):
        cases = (
            ("start", {"position": {"x": 5, "y": 0}}, "ERROR", "initial_position", "not_satisfied", 0),
            ("native", {"reject_move": True}, "FAIL", "correlated_move", "not_satisfied", 1),
            ("evidence", {"position_available": False}, "INCONCLUSIVE", "initial_position", "unknown", 1),
        )
        for key, overrides, expected, assertion_id, outcome, moves in cases:
            with self.subTest(case=key):
                self.client.position = {"x": 0, "y": 0}
                self.client.reject_move = False
                for setting, value in overrides.items():
                    setattr(self.client, setting, value)
                result = await self.terminal(await self.runtime.start_test(self.request(key)))
                test = result["test_result"]
                self.assertEqual(test["verdict"], expected)
                self.assertEqual(test["assertions"][-1]["assertion_id"], assertion_id)
                self.assertEqual(test["assertions"][-1]["outcome"], outcome)
                self.assertEqual(self.client.move_count, moves)

    async def shutdown_holding_input(self, confirmed):
        self.client.block_move = True
        self.client.confirm_stop = confirmed
        handle = await self.runtime.start_test(self.request("shutdown"))
        await asyncio.wait_for(self.client.receipt_started.wait(), 1)
        async with asyncio.timeout(1):
            await self.runtime.close()
        self.assertFalse(self.runtime.tasks)
        run_id = handle["run_id"]
        observations = [item for _, kind, item in self.evidence.items if kind == "cleanup_status"]
        stop = next(item for _, kind, item in self.evidence.items
                    if kind == "bound" and item["binding"].get("action", {}).get("kind") == "stop_move")
        original_id = observations[0]["binding"]["action_id"]
        self.assertEqual(stop["binding"]["action"]["targetActionId"], original_id)
        self.assertEqual(set(self.client.status_reads), {original_id})
        self.assertEqual(self.client.move_count, 1)
        shutdown = next(item for _, kind, item in self.evidence.items if kind == "cleanup")
        self.assertEqual(shutdown["reason"], "runtime_shutdown")
        self.assertTrue(shutdown["result"]["evidence_refs"])

        reopened = self.create_runtime()
        self.addAsyncCleanup(reopened.close)
        await reopened.initialize()
        result = await reopened.get_run({"run_id": run_id})
        self.assertEqual(result["run"]["state"], "finished")
        self.assertEqual(result["run"]["test_result"]["verdict"], "CANCELLED")
        self.assertIn("run.shutdown_requested", [event["type"] for event in result["events"]["items"]])
        cancellation = (await reopened.cancel_run({"run_id": run_id, "reason": "inspect shutdown"}))["cancellation"]
        self.assertEqual(cancellation["owned_inputs_state"], "released" if confirmed else "unknown")

    async def test_shutdown_confirms_release_while_runtime_is_closing(self):
        await self.shutdown_holding_input(confirmed=True)

    async def test_shutdown_grace_bounds_unconfirmed_release(self):
        await self.shutdown_holding_input(confirmed=False)

    def install_async_client(self, **options):
        self.client = self.runtime.client = AsyncNativeClient(**options)
        return self.client

    async def wait_phase(self, handle, phase):
        async with asyncio.timeout(1):
            while True:
                view = (await self.runtime.get_run({"run_id": handle["run_id"], "wait_timeout_ms": 50}))["run"]
                if view["phase"] == phase:
                    return view

    async def test_native_acceptance_and_start_are_public_before_exact_terminal_push(self):
        client = self.install_async_client()
        handle = await self.runtime.start_test(self.request("async-start"))
        accepted = await self.wait_phase(handle, "action_queued")
        op = accepted["active_operation_id"]
        self.assertEqual(op, client.original["operation_id"])
        client.started_arrives.set()
        self.assertEqual((await self.wait_phase(handle, "action_executing"))["active_operation_id"], op)
        client.terminal_arrives.set()
        result = await self.terminal(handle)
        self.assertEqual(result["test_result"]["verdict"], "PASS")
        events = (await self.runtime.get_run({"run_id": handle["run_id"]}))["events"]["items"]
        progression = [e for e in events if e["type"] in {"operation.accepted", "operation.started"}]
        self.assertEqual([(e["type"], e["operation_id"]) for e in progression],
                         [("operation.accepted", op), ("operation.started", op)])
        self.assertEqual(client.status_waits, [5])

    async def test_generic_stop_cancels_queued_atomic_action_without_waiting_for_start(self):
        client = self.install_async_client(stop_effect="queued")
        base = self.runtime.registry.get("test", REF)
        ref = {**REF, "version": "2.0"}

        async def execute(ctx, _parameters):
            await ctx.native_action({"kind": "select_clear_card"}, registration=base,
                                    sample_valid_until=perf_counter() + 1)
            self.fail("queued atomic cancellation must not resume the scenario")

        self.runtime.registry.add("test", replace(base, descriptor={**base.descriptor, **ref}, execute=execute))
        handle = await self.runtime.start_test(self.request("async-queued-cancel", test=ref))
        queued = await self.wait_phase(handle, "action_queued")
        request = {"run_id": handle["run_id"], "reason": "cancel queued native atom"}
        self.assertEqual((await self.runtime.cancel_run(request))["cancellation"]["stop_state"], "requested")
        self.assertEqual((await self.terminal(handle))["test_result"]["verdict"], "CANCELLED")
        self.assertEqual(client.stop_bodies, [{"kind": "stop_action", "targetActionId": client.original["action_id"]}])
        self.assertEqual(client.status_reads, [])
        stopped = (await self.runtime.cancel_run(request))["cancellation"]
        self.assertEqual(stopped["owned_inputs_state"], "not_held")
        self.assertEqual(stopped["effects"], [{"operation_id": queued["active_operation_id"], "status": "rejected"}])

    async def test_concurrent_stop_cannot_erase_an_already_dispatched_atomic_effect(self):
        client = self.install_async_client(stop_effect="atomic", started=True)
        base = self.runtime.registry.get("test", REF)
        ref = {**REF, "version": "2.0"}

        async def execute(ctx, _parameters):
            await ctx.native_action({"kind": "select_clear_card"}, registration=base,
                                    sample_valid_until=perf_counter() + 1)
            self.fail("cancelled run must not advance after the original atom finishes")

        self.runtime.registry.add("test", replace(base, descriptor={**base.descriptor, **ref}, execute=execute))
        handle = await self.runtime.start_test(self.request("async-already-dispatched", test=ref))
        executing = await self.wait_phase(handle, "action_executing")
        request = {"run_id": handle["run_id"], "reason": "stop atomic action"}
        await self.runtime.cancel_run(request)
        self.assertEqual((await self.terminal(handle))["test_result"]["verdict"], "CANCELLED")
        stopped = (await self.runtime.cancel_run(request))["cancellation"]
        self.assertEqual(stopped["owned_inputs_state"], "not_held")
        self.assertEqual(stopped["effects"], [{"operation_id": executing["active_operation_id"],
                                                "status": "dispatched"}])
        self.assertEqual(len(client.stop_bodies), 1)

    async def test_further_native_submission_cannot_overwrite_unresolved_owned_input(self):
        self.client.release = False
        base = self.runtime.registry.get("test", REF)
        ref = {**REF, "version": "2.0"}

        async def execute(ctx, _parameters):
            await ctx.native_action({"kind": "move"}, registration=base, sample_valid_until=perf_counter() + 1)
            await ctx.native_action({"kind": "move"}, registration=base, sample_valid_until=perf_counter() + 1)
            self.fail("a second native submission must not overwrite the original")

        self.runtime.registry.add("test", replace(base, descriptor={**base.descriptor, **ref}, execute=execute))
        handle = await self.runtime.start_test(self.request("unresolved-no-native-overwrite", test=ref))
        result = await self.terminal(handle)
        self.assertEqual(result["test_result"]["verdict"], "INCONCLUSIVE")
        self.assertEqual(self.client.move_count, 1)
        self.assertIsNotNone(result["active_operation_id"])
        with self.assertRaises(ApiFault) as busy:
            await self.runtime.start_test(self.request("held-by-previous-run"))
        self.assertEqual(busy.exception.code, "CONTROL_BUSY")
        self.assertEqual(busy.exception.details["run_id"], handle["run_id"])
        self.assertEqual(self.client.move_count, 1)

        self.client.release = True
        await self.runtime.recovering[handle["run_id"]]
        self.assertIsNone(self.runtime.repository.active_run(TARGET))
        self.client.position = {"x": 0, "y": 0}
        next_run = await self.runtime.start_test(self.request("held-by-previous-run"))
        self.assertEqual((await self.terminal(next_run))["test_result"]["verdict"], "PASS")

    async def test_generic_stop_waits_original_release_and_does_not_try_fallback_stop(self):
        for stop_effect, owned in (("held", "released"), ("interrupted", "released"), ("unresolved", "unknown")):
            with self.subTest(stop_effect=stop_effect):
                client = self.install_async_client(stop_effect=stop_effect, started=True)
                handle = await self.runtime.start_test(self.request(f"async-cancel-{stop_effect}"))
                executing = await self.wait_phase(handle, "action_executing")
                request = {"run_id": handle["run_id"], "reason": "cancel executing move"}
                await self.runtime.cancel_run(request)
                result = await self.terminal(handle)
                self.assertEqual(len(client.stop_bodies), 1)
                self.assertEqual(client.stop_bodies[0]["targetActionId"], client.original["action_id"])
                if owned == "unknown":
                    self.assertEqual(result["active_operation_id"], executing["active_operation_id"])
                    _, _, _, cancellation = self.runtime.repository.run(handle["run_id"])
                else:
                    self.assertIsNone(result["active_operation_id"])
                    cancellation = (await self.runtime.cancel_run(request))["cancellation"]
                self.assertEqual(cancellation["owned_inputs_state"], owned)

    async def test_scoped_signal_interrupts_original_action_without_cancelling_run(self):
        client = self.install_async_client(stop_effect="interrupted", started=True)
        signal = asyncio.get_running_loop().create_future()
        base = self.runtime.registry.get("test", REF)
        ref = {**REF, "version": "2.0"}

        async def execute(ctx, _parameters):
            action = await ctx.native_action({"kind": "press_binding", "bindingId": "I05"}, registration=base,
                                             sample_valid_until=perf_counter() + 1, interrupt_on=signal)
            self.assertTrue(action.interrupted)
            self.assertTrue(action.receipt["detail"]["released"])
            self.assertIsNone(ctx.active)
            return {"verdict": "PASS", "assertions": [], "evidence_refs": [action.evidence_ref]}

        self.runtime.registry.add("test", replace(base, descriptor={**base.descriptor, **ref}, execute=execute))
        handle = await self.runtime.start_test(self.request("interrupt-original", test=ref))
        await self.wait_phase(handle, "action_executing")
        signal.set_result({"kind": "scene.room_cleared"})
        result = await self.terminal(handle)
        self.assertEqual(result["test_result"]["verdict"], "PASS")
        self.assertEqual(client.stop_bodies, [{"kind": "stop_action", "targetActionId": client.original["action_id"]}])

    async def test_ready_interrupt_signal_does_not_write_native_action(self):
        client = self.install_async_client()
        signal = asyncio.get_running_loop().create_future()
        signal.set_result(True)
        base = self.runtime.registry.get("test", REF)
        ref = {**REF, "version": "2.0"}

        async def execute(ctx, _parameters):
            action = await ctx.native_action({"kind": "press_binding", "bindingId": "I05"}, registration=base,
                                             sample_valid_until=perf_counter() + 1, interrupt_on=signal)
            self.assertTrue(action.interrupted and action.receipt["detail"]["notExecuted"])
            self.assertFalse(ctx.dispatched_operations)
            return {"verdict": "PASS", "assertions": [], "evidence_refs": [action.evidence_ref]}

        self.runtime.registry.add("test", replace(base, descriptor={**base.descriptor, **ref}, execute=execute))
        result = await self.terminal(await self.runtime.start_test(self.request("blocked-by-interrupt", test=ref)))
        self.assertEqual(result["test_result"]["verdict"], "PASS")
        self.assertIsNone(client.original)
        self.assertFalse(client.stop_bodies)

    async def test_room_push_monitor_delivers_live_and_drains_to_subscription_close(self):
        client = self.client
        queue = asyncio.Queue()
        room = {"runId": 3, "mapIndex": 21, "visitId": 7}
        kind = "inventory.ground_item_added"

        def event(seq, **fields):
            return {"eventSeq": seq, "kind": kind, "subscriptionId": "room",
                    "data": {**room, **fields}}

        async def subscribe(target, **request):
            self.assertEqual((request["kinds"], request["data"], request["cursor"]), ((kind,), room, 10))
            return "room"

        async def next_event(target, subscription, **request):
            return await queue.get()

        async def ack_event(target, subscription, observed):
            self.assertEqual(observed, event(12))

        async def finish_subscription(target, subscription, **request):
            return [event(12), event(13), {"kind": "events.gap"}], None

        client.subscribe = subscribe
        client.next_event = next_event
        client.ack_event = ack_event
        client.finish_subscription = finish_subscription
        base = self.runtime.registry.get("test", REF)
        ref = {**REF, "version": "2.0"}

        async def execute(ctx, _parameters):
            seen = []
            live = asyncio.Event()

            def receive(observed, evidence_ref):
                seen.append((observed, evidence_ref))
                live.set()

            async with ctx.monitor_scene_events((kind,), room, 10, receive):
                queue.put_nowait(event(11, visitId=6))
                queue.put_nowait(event(12))
                await asyncio.wait_for(live.wait(), .5)
                self.assertEqual([e for e, _ in seen], [event(12)])
            self.assertEqual([e for e, _ in seen], [event(12), event(13), {"kind": "events.gap"}])
            return {"verdict": "PASS", "assertions": [], "evidence_refs": [ref for _, ref in seen]}

        self.runtime.registry.add("test", replace(base, descriptor={**base.descriptor, **ref}, execute=execute))
        result = await self.terminal(await self.runtime.start_test(self.request("room-push", test=ref)))
        self.assertEqual(result["test_result"]["verdict"], "PASS")

    async def test_room_push_monitor_reports_gap_when_ack_is_not_callable(self):
        async def unexpected_call(*args, **kwargs):
            self.fail("An incomplete event stream must not open a subscription")

        self.client.subscribe = self.client.next_event = self.client.finish_subscription = unexpected_call
        self.client.ack_event = None
        base = self.runtime.registry.get("test", REF)
        ref = {**REF, "version": "2.0"}

        async def execute(ctx, _parameters):
            seen = []
            async with ctx.monitor_scene_events(("inventory.ground_item_added",), {}, 10,
                                                lambda event, ref: seen.append((event, ref))):
                event, gap_ref = seen[0]
                self.assertEqual(event, {"kind": "events.gap"})
            self.assertEqual(len(seen), 1)
            return {"verdict": "PASS", "assertions": [], "evidence_refs": [gap_ref]}

        self.runtime.registry.add("test", replace(base, descriptor={**base.descriptor, **ref}, execute=execute))
        result = await self.terminal(await self.runtime.start_test(self.request("incomplete-room-push", test=ref)))
        self.assertEqual(result["test_result"]["verdict"], "PASS")
        gap, = [data for run_id, kind, data in self.evidence.items
                if run_id == result["run_id"] and kind == "scene_subscription_gap"]
        self.assertEqual(gap["failure"], {"code": "UNSUPPORTED_CAPABILITY"})

    async def test_cancel_inflight_checks_original_move(self):
        self.client.block_move = True
        handle = await self.runtime.start_test(self.request("cancel"))
        await asyncio.wait_for(self.client.receipt_started.wait(), 1)
        request = {"run_id": handle["run_id"], "reason": "stop fixture move"}
        response = await self.runtime.cancel_run(request)
        self.assertEqual(response["cancellation"]["stop_state"], "requested")
        result = await self.terminal(handle)
        self.assertEqual(result["test_result"]["verdict"], "CANCELLED")
        self.assertEqual((await self.runtime.cancel_run(request))["cancellation"]["owned_inputs_state"], "released")
        self.assertTrue(self.client.stop_sent)

    async def test_cancel_does_not_stop_after_context_changes(self):
        self.client.block_move = True
        handle = await self.runtime.start_test(self.request("cancel-stale"))
        await asyncio.wait_for(self.client.receipt_started.wait(), 1)
        self.client.context = "world-2"
        request = {"run_id": handle["run_id"], "reason": "context changed"}
        await self.runtime.cancel_run(request)
        result = await self.terminal(handle)
        self.assertEqual(result["test_result"]["verdict"], "CANCELLED")
        self.assertEqual((await self.runtime.cancel_run(request))["cancellation"]["owned_inputs_state"], "unknown")
        self.assertFalse(self.client.stop_sent)

    async def test_recovery_preserves_submission_without_dispatch(self):
        await self.runtime.close()
        repository = self.runtime.repository
        repository.open()
        request = self.request("crash")
        from game_automation_framework.runtime.repository import dump
        view = {"run_id": "old-run", "state": "queued", "kind": "test", "submission_id": "crash",
                "phase": "queued", "target": TARGET, "runtime_instance_id": "old-runtime",
                "active_operation_id": None, "last_event_cursor": None, "context_ref": "world-1",
                "test_result": None, "action_result": None, "goal_result": None, "evidence_refs": [],
                "model_call_count": 0}
        repository.admit("crash", TARGET, dump({"kind": "test", **request}), view)
        binding = {"target": TARGET, "action_id": "original-native-id", "operation_id": "original-operation",
                   "context_ref": "world-1", "action": {"kind": "move"}}
        repository.change("old-run", "operation.bound", state="running", active=binding,
                          active_operation_id=binding["operation_id"])
        repository.close()
        with sqlite3.connect(self.database) as legacy:
            legacy.executescript("""DROP INDEX active_target;
                ALTER TABLE runs DROP COLUMN read_only;
                CREATE UNIQUE INDEX active_target ON runs(target)
                    WHERE state IN ('queued', 'running', 'cancelling');""")
        legacy.close()
        self.runtime = self.create_runtime()
        self.addAsyncCleanup(self.runtime.close)
        await self.runtime.initialize()
        replay = await self.runtime.start_test(request)
        self.assertEqual((replay["run_id"], replay["state"]), ("old-run", "interrupted"))
        self.assertEqual(self.runtime.control_state(TARGET), "busy")
        self.client.status_barrier = asyncio.Event()
        query = {"run_id": replay["run_id"]}
        first, second = await asyncio.gather(self.runtime.get_run(query), self.runtime.get_run(query))
        self.assertEqual(first["run"]["state"], "interrupted")
        self.assertEqual(second["run"]["active_operation_id"], binding["operation_id"])
        probe = self.runtime.recovering[replay["run_id"]]
        self.client.status_barrier.set()
        await asyncio.wait_for(probe, 1)
        result = await self.runtime.get_run(query)
        self.assertEqual(result["run"]["state"], "interrupted")
        self.assertIsNone(result["run"]["test_result"])
        self.assertIsNone(result["run"]["active_operation_id"])
        self.assertEqual(self.runtime.control_state(TARGET), "available")
        self.assertEqual(result["events"]["items"][-1]["type"], "operation.recovery_status")
        cancel = await self.runtime.cancel_run({**query, "reason": "check disposition"})
        self.assertEqual(cancel["cancellation"]["owned_inputs_state"], "released")
        self.assertEqual(self.client.status_reads, [binding["action_id"]])
        self.assertEqual(self.client.move_count, 0)
        self.assertFalse(self.client.stop_sent)

    async def test_goal_can_choose_a_registered_policy_executor_after_completion_precheck(self):
        registration = self.runtime.registry.get("goal", REF)
        policies = []

        async def execute_policy(ctx, request):
            policies.append(request["policy_ref"])
            return await registration.execute(ctx, request["parameters"])

        self.runtime.registry.entries["goal"][(REF["name"], REF["version"])] = replace(
            registration, execute_policy=execute_policy,
        )
        first = await self.runtime.start_goal(self.request("custom-policy", "goal_profile", policy_ref="probe"))
        completed = await self.terminal(first)
        self.assertEqual(completed["goal_result"]["completion"], "satisfied")
        self.assertEqual(completed["model_call_count"], 0)
        self.assertEqual(policies, ["probe"])
        second = await self.runtime.start_goal(self.request("already-satisfied", "goal_profile", policy_ref="probe"))
        self.assertEqual((await self.terminal(second))["goal_result"]["completion"], "satisfied")
        self.assertEqual(policies, ["probe"])

    async def test_goal_model_sees_two_candidates_for_move_and_idle(self):
        results = []
        for key in ("move", "already-there"):
            run = await self.runtime.start_goal(self.request(key, "goal_profile", policy_ref="probe"))
            results.append(await self.terminal(run))
        self.assertEqual([item["goal_result"]["completion"] for item in results], ["satisfied", "satisfied"])
        self.assertEqual(self.client.move_count, 1)
        self.assertEqual([item["model_call_count"] for item in results], [1, 0])
        self.assertEqual(len(self.model.calls), 1)
        payload = self.payload(self.model.calls[0])
        self.assertEqual({entry["name"] for entry in payload["behavior_catalog"]},
                         {REF["name"], VERIFY_REF["name"]})

    async def test_invalid_or_old_model_reply_has_no_side_effect(self):
        for mode in ("invalid", "wrong_context"):
            with self.subTest(mode=mode):
                self.model.mode = mode
                handle = await self.runtime.start_goal(self.request(mode, "goal_profile", policy_ref="probe"))
                result = await self.terminal(handle)
                self.assertEqual(result["goal_result"]["completion"], "unknown")
                self.assertEqual(self.client.move_count, 0)
                self.assertEqual(result["model_call_count"], 1)

    async def test_goal_replans_after_known_wrong_candidate(self):
        self.model.mode = "verify-first"
        run = await self.runtime.start_goal(self.request("replan", "goal_profile", policy_ref="probe"))
        result = await self.terminal(run)
        self.assertEqual(result["goal_result"]["completion"], "satisfied")
        first, second = self.model.calls
        self.assertNotEqual(first.model_request_id, second.model_request_id)
        self.assertEqual(self.payload(second)["recent_outcomes"][0]["behavior"], VERIFY_REF["name"])
        self.assertEqual(self.payload(second)["recent_outcomes"][0]["status"], "failed")
        self.assertEqual(self.payload(second)["inflight_operations"], [])
        self.assertEqual(self.client.move_count, 1)

    async def test_goal_unresolved_native_operation_blocks_model_replay(self):
        self.model.mode = "repeat"
        self.client.release = False
        run = await self.runtime.start_goal(self.request("unresolved", "goal_profile", policy_ref="probe"))
        result = await self.terminal(run)
        self.assertEqual(result["goal_result"]["termination_reason"], "unresolved_operation")
        self.assertEqual(self.client.move_count, 1)
        pending = self.payload(self.model.calls[1])["inflight_operations"][0]
        self.assertEqual(pending["status"], "requires_resolution")
        self.assertEqual(pending["resolution_query"]["query"], "goal.operation_status")

    async def test_planner_configured_retry_preserves_logical_request_budget(self):
        self.model.mode = "invalid"
        self.runtime.planner_policies["probe"] = PlannerPolicy(max_retries=1)
        run = await self.runtime.start_goal(self.request("retry", "goal_profile", policy_ref="probe"))
        result = await self.terminal(run)
        self.assertEqual(result["model_call_count"], 2)
        first, second = self.model.calls
        self.assertEqual(first.model_request_id, second.model_request_id)
        self.assertNotEqual(first.attempt_id, second.attempt_id)
        self.assertEqual(self.model.deadlines[0], self.model.deadlines[1])

    async def test_provider_retry_respects_http_status_and_submission(self):
        self.runtime.planner_policies["probe"] = PlannerPolicy(max_retries=1, max_requests_per_run=4)
        cases = (
            ("unauthorized", {"http_status": 401, "metadata": {"status": "provider_error", "submitted": True}}, 1),
            ("credential", {"metadata": {"status": "credential_missing", "submitted": False}}, 1),
            ("temporary", {"http_status": 503, "metadata": {"status": "provider_error", "submitted": True}}, 2),
        )
        for key, details, expected in cases:
            with self.subTest(key=key):
                self.model.calls.clear()
                self.model.deadlines.clear()
                self.model.fault = ModelFault("SOURCE_UNAVAILABLE", "MODEL_PROVIDER_FAILURE", details)
                run = await self.runtime.start_goal(self.request(key, "goal_profile", policy_ref="probe"))
                result = await self.terminal(run)
                self.assertEqual(result["model_call_count"], expected)
                self.assertEqual(len({call.model_request_id for call in self.model.calls}), 1)
                self.assertEqual(len(set(self.model.deadlines)), 1)
        self.assertEqual(self.client.move_count, 0)

    async def test_normalized_provider_error_is_retried_and_linked_to_same_run(self):
        self.model.mode = "normalized-retry"
        self.runtime.planner_policies["probe"] = PlannerPolicy(max_retries=1)
        run = await self.runtime.start_goal(self.request("normalized-retry", "goal_profile", policy_ref="probe"))
        result = await self.terminal(run)
        self.assertEqual(result["goal_result"]["completion"], "satisfied")
        self.assertEqual(result["model_call_count"], 2)
        attempts = [(record_run, data["reply"]) for record_run, kind, data in self.evidence.items
                    if kind == "model_attempt"]
        self.assertEqual([reply["status"] for _, reply in attempts], ["provider_error", "completed"])
        self.assertEqual({record_run for record_run, _ in attempts}, {run["run_id"]})
        self.assertEqual(len({reply["attempt_id"] for _, reply in attempts}), 2)
        self.assertEqual(len({reply["model_request_id"] for _, reply in attempts}), 1)

    async def test_provider_format_fault_gets_at_most_one_correction(self):
        self.runtime.planner_policies["probe"] = PlannerPolicy(max_retries=2)
        self.model.fault = ModelFault("INTERNAL_ERROR", "MODEL_OUTPUT_INVALID",
                                      {"metadata": {"status": "invalid_output", "submitted": True}})
        run = await self.runtime.start_goal(self.request("format-fault", "goal_profile", policy_ref="probe"))
        result = await self.terminal(run)
        self.assertEqual(result["model_call_count"], 2)
        self.assertIn("validation_feedback", self.payload(self.model.calls[1]))
        self.assertEqual(self.model.calls[0].model_request_id, self.model.calls[1].model_request_id)

    async def test_rejected_behavior_needs_registered_no_execution_evidence(self):
        self.model.mode = "repeat"
        registry = self.runtime.registry.entries["behavior"]
        key = REF["name"], REF["version"]
        original = registry[key]
        descriptor = {**original.descriptor, "redo_policy": "if_confirmed_not_executed"}
        executions = []

        async def rejected(ctx, parameters):
            executions.append(parameters)
            return action_result(ctx.root_operation_id, "rejected")

        for proof, expected in ((None, 1), (lambda source, result: source == "behavior_result", 3)):
            with self.subTest(proof=bool(proof)):
                executions.clear()
                registry[key] = replace(original, descriptor=descriptor, execute=rejected, confirm_not_executed=proof)
                run = await self.runtime.start_goal(self.request(f"rejected-{expected}", "goal_profile",
                                                                 policy_ref="probe"))
                result = await self.terminal(run)
                self.assertEqual(result["goal_result"]["completion"], "unknown")
                self.assertEqual(len(executions), expected)

    async def test_native_rejection_alone_does_not_unlock_an_unresolved_operation(self):
        self.model.mode = "repeat"
        self.client.reject_after_uncertain_submit = True
        registry = self.runtime.registry.entries["behavior"]
        key = REF["name"], REF["version"]
        original = registry[key]
        registry[key] = replace(original, descriptor={**original.descriptor, "redo_policy": "if_confirmed_not_executed"})
        run = await self.runtime.start_goal(self.request("rejected-after-drop", "goal_profile", policy_ref="probe"))
        result = await self.terminal(run)
        self.assertEqual(result["goal_result"]["termination_reason"], "unresolved_operation")
        self.assertEqual(self.client.move_count, 1)
        self.assertEqual(self.payload(self.model.calls[1])["inflight_operations"][0]["status"], "requires_resolution")

    async def test_cost_budget_reserves_unknown_attempt(self):
        self.model.mode = "invalid"
        self.runtime.planner_policies["probe"] = PlannerPolicy(
            max_retries=1, max_cost_microusd=150, attempt_cost_upper_bound_microusd=100)
        run = await self.runtime.start_goal(self.request("cost-budget", "goal_profile", policy_ref="probe"))
        result = await self.terminal(run)
        self.assertEqual(result["model_call_count"], 1)
        record = next(data for _, kind, data in self.evidence.items if kind == "planning_request")
        self.assertEqual((record["reserved_cost_microusd"], record["total_reserved_cost_microusd"]), (100, 100))

    async def test_context_budget_blocks_provider_before_submission(self):
        self.runtime.planner_policies["probe"] = PlannerPolicy(context_tokens=600)
        run = await self.runtime.start_goal(self.request("context-budget", "goal_profile", policy_ref="probe"))
        result = await self.terminal(run)
        self.assertEqual(result["model_call_count"], 0)
        fault = next(data for _, kind, data in self.evidence.items if kind == "runtime_error")
        self.assertEqual(fault["details"]["reason"], "CONTEXT_BUDGET_EXCEEDED")

    async def test_short_move_hidden_without_sampling_guarantee(self):
        self.client.sampling_freshness = False
        capabilities = await self.runtime.get_capabilities({"target": TARGET})
        for section in ("tests", "behaviors", "goal_profiles"):
            with self.subTest(section=section):
                self.assertNotIn(REF["name"], [entry["name"] for entry in capabilities[section]])
        self.assertEqual([field["path"] for field in capabilities["observation_fields"]], list(FIELDS))
        with self.assertRaises(ApiFault) as error:
            await self.runtime.start_test(self.request("unsupported-freshness"))
        self.assertEqual(error.exception.code, "UNSUPPORTED_CAPABILITY")

    async def test_short_move_requires_fresh_start_on_each_driver(self):
        for driver, build in (("mock", "fixture-v1"), ("fixture_other", "native")):
            self.client.driver, self.client.build = driver, build
            for age in (None, 501):
                self.client.has_fresh_sample = age is not None
                self.client.sample_age = age
                run = await self.runtime.start_test(self.request(f"stale-{driver}-{age}"))
                result = await self.terminal(run)
                self.assertEqual(result["test_result"]["verdict"], "INCONCLUSIVE")
        self.assertEqual(self.client.move_count, 0)

    async def test_short_move_rechecks_age_and_context_before_dispatch(self):
        self.client.sample_age = 490

        async def delayed_describe():
            deadline = perf_counter() + .03
            while (remaining := deadline - perf_counter()) > 0:
                await asyncio.sleep(remaining)

        self.client.describe_after_observation = delayed_describe
        run = await self.runtime.start_test(self.request("dispatch-expiry"))
        result = await self.terminal(run)
        self.assertEqual(result["test_result"]["verdict"], "INCONCLUSIVE")
        self.assertIn("expired", result["test_result"]["assertions"][0]["reason"])
        self.assertFalse(self.client.status_reads)

        async def context_changed():
            self.client.context = "world-2"

        self.client.sequence = 0
        self.client.sample_age = 1
        self.client.describe_after_observation = context_changed
        run = await self.runtime.start_test(self.request("dispatch-stale-context"))
        result = await self.terminal(run)
        self.assertEqual(result["test_result"]["verdict"], "INCONCLUSIVE")
        self.assertEqual(self.client.move_count, 0)

    async def test_transport_expiry_clears_the_known_unsent_action(self):
        self.client.expire_at_transport = True
        run = await self.runtime.start_test(self.request("transport-expiry"))
        result = await self.terminal(run)
        self.assertEqual(result["test_result"]["verdict"], "INCONCLUSIVE")
        self.assertIsNone(result["active_operation_id"])
        self.assertEqual(self.client.move_count, 0)
        self.assertFalse(self.client.status_reads)
        result_manifest = next(data for _, kind, data in self.evidence.items if kind == "manifest_result")
        self.assertFalse(result_manifest["native_submitted_operation_ids"])
        self.assertIsNone(result_manifest["execution_path"])

    async def test_adapter_context_guard_replaces_duplicate_runtime_describe(self):
        self.client.verifies_submission_context = True

        async def duplicate_describe():
            self.fail("Runtime repeated the context read across the guarded adapter boundary")

        async def context_changed(binding, *, deadline):
            self.assertEqual(binding["context_ref"], "world-1")
            raise ApiFault("STALE_CONTEXT", "Context changed", {"native_action_sent": False})

        self.client.describe_after_observation = duplicate_describe
        self.client.submit = context_changed
        run = await self.runtime.start_test(self.request("delegated-context-guard"))
        result = await self.terminal(run)
        self.assertEqual(result["test_result"]["verdict"], "INCONCLUSIVE")
        self.assertFalse(self.client.status_reads)
        self.assertFalse(next(data for _, kind, data in self.evidence.items
                              if kind == "manifest_result")["native_submitted_operation_ids"])

    async def test_short_move_requires_fresh_independent_post_release_sample(self):
        for case, end_age, repeated in (("stale", 501, False), ("reused", 1, True)):
            self.client.position = {"x": 0, "y": 0}
            self.client.move_count = 0
            self.client.final_age = end_age
            self.client.repeat_snapshot = repeated
            run = await self.runtime.start_test(self.request(case))
            result = await self.terminal(run)
            self.assertEqual(self.client.move_count, 1)
            self.assertEqual(result["test_result"]["verdict"], "INCONCLUSIVE")
            self.assertEqual(result["test_result"]["assertions"][-1]["assertion_id"], "final_position")

    async def test_short_move_resamples_delayed_idle_evidence_without_replaying(self):
        self.client.stale_terminal_motion_once = True
        run = await self.runtime.start_test(self.request("terminal-idle-resample"))
        result = await self.terminal(run)
        self.assertEqual(result["test_result"]["verdict"], "PASS")
        self.assertEqual(self.client.move_count, 1)
        self.assertEqual(len(result["test_result"]["assertions"][-1]["evidence_refs"]), 3)

    async def test_town_move_requires_native_neutral_axes_on_capable_driver(self):
        self.client.town_walk = True
        for axes, verdict in (([4, 4], "PASS"), ([1, 4], "INCONCLUSIVE")):
            self.client.position = {"x": 0, "y": 0}
            self.client.native_stop_direction = axes
            run = await self.runtime.start_test(self.request(f"native-axes-{axes[0]}"))
            result = await self.terminal(run)
            self.assertEqual(result["test_result"]["verdict"], verdict)
        self.assertEqual(self.client.move_count, 2)

    async def test_town_move_requires_complete_native_stop_frame(self):
        self.client.town_walk = True
        self.client.native_stop_frame = {"velocity": [0, 0], "axisResult": [0, 0], "axisParameter": [0, 0]}
        run = await self.runtime.start_test(self.request("native-stop"))
        self.assertEqual((await self.terminal(run))["test_result"]["verdict"], "PASS")
        self.client.position = {"x": 0, "y": 0}
        self.client.native_stop_frame["axisResult"] = [4, 0]
        run = await self.runtime.start_test(self.request("native-obstruction"))
        self.assertEqual((await self.terminal(run))["test_result"]["verdict"], "INCONCLUSIVE")

    async def test_town_move_uses_the_pushed_successor_frame_without_reading_the_terminal_state(self):
        self.client.town_walk = self.client.position_push = True
        self.client.native_stop_frame = {
            "tickMs": 10, "velocity": [0, 0], "axisResult": [0, 0], "axisParameter": [0, 0],
        }
        sample = {"source": "client_motion_update", "scene": "town", "character": "tester",
                  "townId": 1, "townAreaId": 2, "stopTickMs": 10, "sampleTickMs": 11,
                  "settled": True, "townWalkActive": False, "modalOpen": False, "position": {"x": 10, "y": 0}}
        cases = (("fresh", {}, "PASS"), ("same-frame", {"sampleTickMs": 10}, "INCONCLUSIVE"),
                 ("other-area", {"townAreaId": 3}, "INCONCLUSIVE"),
                 ("moved-again", {"position": {"x": 11, "y": 0}}, "INCONCLUSIVE"),
                 ("wrong-action", {"actionId": "unrelated"}, "INCONCLUSIVE"),
                 ("missing", None, "INCONCLUSIVE"), ("unsupported", None, "INCONCLUSIVE"))
        for case, patch, verdict in cases:
            self.client.position = {"x": 0, "y": 0}
            self.client.pushed_position = None if patch is None else {**sample, **patch}
            if case == "unsupported":
                self.client.wait_action_event = None
                self.client.wait_status = None
            prior_status_reads = len(self.client.status_reads)
            run = await self.runtime.start_test(self.request(case))
            result = await self.terminal(run)
            self.assertEqual(result["test_result"]["verdict"], verdict, case)
            self.assertEqual(len(self.client.status_reads), prior_status_reads + 1, case)
            artifacts = [(kind, data) for run_id, kind, data in self.evidence.items if run_id == result["run_id"]]
            self.assertEqual([kind for kind, _ in artifacts].count("observation"), 1, case)
            pushed, = [data for kind, data in artifacts if kind == "action_observation"]
            if patch is None:
                code = "UNSUPPORTED_CAPABILITY" if case == "unsupported" else "EVENT_NOT_RECEIVED"
                self.assertEqual(pushed["failure"]["code"], code)
            else:
                self.assertEqual(pushed["event"]["data"]["position"], self.client.pushed_position["position"])
        self.assertEqual(self.client.move_count, len(cases))

    async def test_goal_invalidates_proposal_when_refreshed_facts_change(self):
        self.model.mode = "fact_changed"
        selected = self.runtime.registry.entries["behavior"][REF["name"], REF["version"]]
        executed = []

        async def record_execution(ctx, parameters):
            executed.append(parameters)
            return await selected.execute(ctx, parameters)

        self.runtime.registry.entries["behavior"][REF["name"], REF["version"]] = replace(
            selected, execute=record_execution)
        run = await self.runtime.start_goal(self.request("facts-changed", "goal_profile", policy_ref="probe"))
        result = await self.terminal(run)
        self.assertEqual(result["goal_result"]["completion"], "satisfied")
        self.assertFalse(executed)
        self.assertEqual(self.client.move_count, 0)
        self.assertEqual(result["model_call_count"], 1)
        invalidation = next(data for _, kind, data in self.evidence.items if kind == "proposal_invalidated")
        self.assertNotEqual(invalidation["original_fact_ref"], invalidation["current_fact_ref"])

    def register_context_transition(self):
        key = REF["name"], REF["version"]
        goals = self.runtime.registry.entries["goal"]
        goals[key] = replace(goals[key], allow_context_transition=lambda previous, current: (
            previous["context_ref"], current["context_ref"]) == ("world-1", "world-2"))

    async def test_registered_transition_invalidates_old_plan_and_rebuilds_facts(self):
        self.register_context_transition()
        self.model.mode = "registered_transition"
        run = await self.runtime.start_goal(self.request("transition", "goal_profile", policy_ref="probe"))
        result = await self.terminal(run)
        self.assertEqual(result["goal_result"]["completion"], "satisfied")
        self.assertEqual(self.client.move_count, 1)
        requests = [data["request"] for _, kind, data in self.evidence.items if kind == "planning_request"]
        self.assertEqual([request["context_ref"] for request in requests], ["world-1", "world-2"])
        self.assertEqual([request["planner_epoch"] for request in requests], [0, 1])
        self.assertEqual(len({request["planning_request_id"] for request in requests}), 2)

    async def test_registered_transition_cannot_bind_a_different_instance(self):
        self.register_context_transition()
        self.model.mode = "wrong_instance"
        run = await self.runtime.start_goal(self.request("wrong-instance", "goal_profile", policy_ref="probe"))
        result = await self.terminal(run)
        self.assertEqual(result["goal_result"]["termination_reason"], "stale_context")
        self.assertEqual(self.client.move_count, 0)
        self.assertNotIn("context_transition", [kind for _, kind, _ in self.evidence.items])

    async def test_registered_transition_stops_with_unresolved_original_action(self):
        self.register_context_transition()
        self.client.release = False
        self.model.mode = "transition_pending"
        run = await self.runtime.start_goal(self.request("transition-pending", "goal_profile", policy_ref="probe"))
        result = await self.terminal(run)
        self.assertEqual(result["goal_result"]["termination_reason"], "result_unknown")
        self.assertEqual(self.client.move_count, 1)
        self.assertEqual(len(set(self.client.status_reads)), 1)
        self.assertFalse(self.client.stop_sent)
        self.assertNotIn("context_transition", [kind for _, kind, _ in self.evidence.items])

    async def test_rerun_parent_links_terminal_run_with_same_environment_and_capability(self):
        self.runtime.provenance = {"configuration_sha256": "config-digest"}
        original = await self.runtime.start_test(self.request("original"))
        await self.terminal(original)
        child_target = {**TARGET, "client_instance_id": "another-instance"}
        updated = {**REF, "version": "2.0"}
        selected = self.runtime.registry.get("test", REF)
        self.runtime.registry.add("test", replace(selected, descriptor={**selected.descriptor, **updated}))
        child_request = self.request("child", target=child_target, test=updated, parent_run_id=original["run_id"])
        self.client.position = {"x": 0, "y": 0}
        child = await self.runtime.start_test(child_request)
        await self.terminal(child)
        self.assertNotEqual(original["run_id"], child["run_id"])
        child_manifest = next(data for run, kind, data in self.evidence.items
                              if run == child["run_id"] and kind == "manifest")
        self.assertEqual(child_manifest["request"]["parent_run_id"], original["run_id"])
        self.assertEqual(child_manifest["provenance"], self.runtime.provenance)
        self.assertEqual(child_manifest["target"]["target"], child_target)
        manifest_result = next(data for run, kind, data in self.evidence.items
                               if run == child["run_id"] and kind == "manifest_result")
        self.assertEqual(manifest_result["execution_path"], "input")
        self.assertEqual(len(manifest_result["native_submitted_operation_ids"]), 1)
        self.assertTrue(manifest_result["evidence_refs"])

        replay = await self.runtime.start_test(child_request)
        self.assertEqual(replay["run_id"], child["run_id"])
        with self.assertRaises(ApiFault) as conflict:
            await self.runtime.start_test({**child_request, "parent_run_id": "missing"})
        self.assertEqual(conflict.exception.code, "IDEMPOTENCY_CONFLICT")

        for run_id, target, reference, expected in (
            ("missing", TARGET, REF, "NOT_FOUND"),
            (original["run_id"], {**TARGET, "environment_id": "other"}, REF, "PRECONDITION_FAILED"),
            (original["run_id"], TARGET, {"name": "another", "version": "1.0"}, "PRECONDITION_FAILED"),
        ):
            with self.assertRaises(ApiFault) as invalid:
                await self.runtime.start_test(self.request("invalid-parent", parent_run_id=run_id,
                                                           target=target, test=reference))
            self.assertEqual(invalid.exception.code, expected)
        with self.assertRaises(ApiFault) as wrong_kind:
            await self.runtime.start_goal(self.request("wrong-kind", "goal_profile", parent_run_id=original["run_id"]))
        self.assertEqual(wrong_kind.exception.code, "PRECONDITION_FAILED")

    async def test_rerun_rejects_nonterminal_parent(self):
        self.client.block_move = True
        parent = await self.runtime.start_test(self.request("unfinished-parent"))
        with self.assertRaises(ApiFault) as invalid:
            await self.runtime.start_test(self.request("child", parent_run_id=parent["run_id"]))
        self.assertEqual(invalid.exception.code, "PRECONDITION_FAILED")
        await self.runtime.cancel_run({"run_id": parent["run_id"]})
        await self.terminal(parent)

    async def test_unknown_idle_freshness_is_not_satisfied(self):
        self.client.position = {"x": 10, "y": 0}
        self.client.has_fresh_sample = False
        run = await self.runtime.start_goal(self.request("idle", "goal_profile"))
        result = await self.terminal(run)
        self.assertEqual(result["goal_result"]["completion"], "unknown")
        self.assertEqual(self.client.move_count, 0)


if __name__ == "__main__":
    unittest.main()
