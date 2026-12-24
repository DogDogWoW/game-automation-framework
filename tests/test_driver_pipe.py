import asyncio
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter, time_ns
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from game_automation_framework.adapters import DriverAdapter
from game_automation_framework.game_packages.dnf import create_version
from game_automation_framework.contracts import ApiFault


MOCK = os.environ.get("GAME_AUTOMATION_DRIVER_MOCK")


@unittest.skipUnless(MOCK and Path(MOCK).is_file() and os.name == "nt", "requires the Rust driver-mock binary")
class DriverPipeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pipe = r"\\.\pipe\ga-test-" + uuid4().hex
        self.process = subprocess.Popen([MOCK, self.pipe], creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(self.stop_mock)
        self.driver = DriverAdapter([{"environment_id": "fixture", "pipe": self.pipe,
                                      "expected_driver": "mock", "expected_build": "fixture-v1"}], None, version_factory=create_version)
        self.addAsyncCleanup(self.driver.close)
        for _ in range(30):
            targets = await self.driver.list_targets()
            if targets:
                break
            await asyncio.sleep(0.03)
        self.assertTrue(targets)
        self.target = targets[0]["target"]

    def stop_mock(self):
        if self.process.poll() is None:
            self.process.terminate()
            self.process.wait(3)

    @staticmethod
    def deadline():
        return asyncio.get_running_loop().time() + 3

    def binding(self, action, context):
        return {"target": self.target, "context_ref": context, "action": action,
                "operation_id": uuid4().hex, "action_id": f"{time_ns() // 1_000_000}:{uuid4()}"}

    async def terminal(self, binding, receipt=None):
        deadline = self.deadline()
        if receipt is None:
            receipt = await self.driver.submit(binding, deadline=deadline)
        async with asyncio.timeout_at(deadline):
            while receipt["status"] in {"accepted", "running"}:
                receipt = await self.driver.wait_status(binding, cursor=receipt.get("cursor"), deadline=deadline)
        return receipt

    async def fixture_action(self, kind, **args):
        context = (await self.driver.describe(self.target))["context_ref"]
        reply = await self.terminal(self.binding({"kind": kind, **args}, context))
        self.assertEqual(reply["status"], "observed", reply)
        return reply["detail"]

    async def test_named_sampling_accepts_only_a_fresh_mock_position(self):
        await self.fixture_action("select_character", name="Driver QA")
        name = await self.driver.subscribe(self.target, kinds=("town.position_sampled",),
                                           data={"character": "Driver QA"}, source_interval_ms=50)
        try:
            event = await self.driver.next_event(self.target, name, deadline=self.deadline())
            self.assertEqual(event["subscriptionId"], name)
            self.assertEqual(event["kind"], "town.position_sampled")
            self.assertEqual(event["data"]["character"], "Driver QA")
            self.assertIs(event["samplingReady"], True)
            await self.driver.ack_event(self.target, name, event)
        finally:
            _, failure = await self.driver.finish_subscription(self.target, name, deadline=self.deadline())
            self.assertIsNone(failure)

    async def test_contract_discovery_on_resume(self):
        from game_automation_framework.adapters.driver import Connection

        adapter = self.driver.targets[0]
        await self.fixture_action("select_character", name="Driver QA")
        await adapter.connection.close()
        calls = []
        original = Connection.call

        async def record(connection, method, params, *args, **kwargs):
            calls.append((method, params))
            return await original(connection, method, params, *args, **kwargs)

        with patch.object(Connection, "call", record):
            desc = await self.driver.describe(self.target)
            self.assertNotIn("dnf", desc["actions"])
            self.assertIn("set_panel_open", desc["actions"])
            self.assertIn("inventory_state", desc["semantic_reads"])
            await self.driver.describe(self.target)
        self.assertEqual(calls[0][0], "session.resume")
        modules = [p["args"]["module"] for m, p in calls if m == "extension" and p["name"] == "dnf.contracts"]
        self.assertIn("ui", modules)
        self.assertEqual(len(modules), len(set(modules)))

    async def test_dnf_raw_actions_cannot_bypass_the_negotiated_catalog(self):
        target = self.driver.targets[0]
        rogue = "unbound_test_action"
        with (
            patch.dict(target.info, {"capabilities": [*target.info["capabilities"], "act." + rogue]}),
            patch.dict(target.session, {"capabilities": [*target.session["capabilities"], "act." + rogue]}),
        ):
            description = await self.driver.describe(self.target)
            self.assertNotIn(rogue, description["actions"])
            self.assertIn("select_character", description["actions"])
            self.assertIn("stop_action", description["actions"])
            binding = self.binding({"kind": rogue}, description["context_ref"])
            with self.assertRaises(ApiFault) as raised:
                await self.driver.submit(binding, deadline=self.deadline())
            self.assertEqual(raised.exception.code, "UNSUPPORTED_CAPABILITY")
            self.assertIs(raised.exception.details["native_action_sent"], False)

    async def test_ui_scenarios_through_tools_and_native_pipe(self):
        from game_automation_framework.bootstrap import ToolService
        from game_automation_framework.diagnostics import Diagnostics
        from game_automation_framework.registry import build_registry
        from game_automation_framework.runtime import Runtime

        description = await self.driver.describe(self.target)
        login = self.binding({"kind": "select_character", "name": "Driver QA"}, description["context_ref"])
        self.assertEqual((await self.terminal(login))["status"], "observed")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            diagnostics = Diagnostics(root / "evidence")
            runtime = Runtime(database=root / "runs.sqlite3", client=self.driver, evidence=diagnostics,
                              models={}, registry=build_registry())
            await runtime.initialize()
            try:
                service = ToolService(runtime, self.driver, diagnostics)
                catalog = await service.call("game_automation_get_capabilities", {
                    "target": self.target, "sections": ["behaviors", "observations"],
                })
                self.assertTrue(catalog["ok"], catalog)
                descriptors = {entry["name"]: entry for entry in catalog["data"]["behaviors"]}
                self.assertTrue({"ui.inspect", "ui.set_panel_open", "ui.operate_control",
                                 "character.ensure_ready"} <= descriptors.keys())
                self.assertTrue(descriptors["ui.inspect"]["read_only"])
                self.assertTrue(catalog["data"]["ui_inspection"]["tree"])

                async def run(name, params):
                    request = {"target": self.target, "behavior": {"name": name, "version": "1.0"},
                               "parameters": params, "submission_id": uuid4().hex, "timeout_ms": 5000}
                    accepted = await service.call("game_automation_start_behavior", request)
                    self.assertTrue(accepted["ok"], accepted)
                    run_id = accepted["data"]["run_id"]
                    async with asyncio.timeout(5):
                        while True:
                            reply = await service.call("game_automation_get_run", {"run_id": run_id, "wait_timeout_ms": 250})
                            view = reply["data"]["run"]
                            if view["state"] == "finished":
                                self.assertEqual(view["model_call_count"], 0)
                                return view["action_result"]

                await self.fixture_action("return_to_characters")
                ready = await run("character.ensure_ready", {"character": "Driver QA"})
                self.assertEqual(ready["status"], "succeeded", ready)
                self.assertEqual(ready["effects"][0]["character"], "Driver QA")

                async def state_cursor():
                    sample = await self.driver.scene_state(self.target, ("/scene",), deadline=self.deadline(),
                                                           operation_id=uuid4().hex)
                    return sample["cursor"]

                async def assert_panel_event(result, kind, after, node_id):
                    event = await self.driver.wait_scene_event(
                        self.target, kind, {"panel": "inventory", "character": "Driver QA", "nodeId": node_id},
                        after, deadline=self.deadline(), operation_id=uuid4().hex,
                    )
                    self.assertIsNotNone(event)
                    self.assertEqual(result["effects"][0].get("event_seq"), event["eventSeq"], result)

                before_open = await state_cursor()
                connection = self.driver.targets[0].connection
                stale = self.binding({"kind": "set_panel_open", "panel": "inventory", "open": True,
                                      "character": "Driver QA", "expectedOpen": True},
                                     (await self.driver.describe(self.target))["context_ref"])
                with patch.object(connection, "call", wraps=connection.call) as spy:
                    with self.assertRaises(ApiFault) as error:
                        await self.driver.submit(stale, deadline=self.deadline())
                    self.assertEqual(error.exception.code, "PRECONDITION_FAILED")
                    self.assertFalse(error.exception.details["native_action_sent"])
                self.assertFalse(any(call.args[0] == "act" for call in spy.await_args_list))
                with patch.object(connection, "call", wraps=connection.call) as spy:
                    opened = await run("ui.set_panel_open", {"panel": "inventory", "open": True})
                requests = [(c.args[0], c.args[1]) for c in spy.await_args_list]
                writes = [params for method, params in requests if method == "act"]
                self.assertEqual(len(writes), 1)
                self.assertEqual(writes[0]["action"], {
                    "kind": "dnf.ui.set_panel_open", "contractVersion": "1.0",
                    "args": {"panel": "inventory", "open": True, "expectedOpen": False, "character": "Driver QA"}})
                write_at = requests.index(("act", writes[0]))
                for side in (requests[:write_at], requests[write_at + 1:]):
                    self.assertIn(("extension", {"name": "dnf.query", "version": {"major": 1, "minor": 0},
                                   "args": {"id": "ui.panel_state", "contractVersion": "1.0",
                                            "args": {"panel": "inventory"}}}), side)
                self.assertFalse(any(m == "extension" and p["name"] == "dnf.contracts" for m, p in requests))
                self.assertEqual(opened["status"], "succeeded", opened)
                panel = opened["effects"][0]["node_id"]
                await assert_panel_event(opened, "ui.panel_opened", before_open, panel)
                unchanged = await run("ui.set_panel_open", {"panel": "inventory", "open": True})
                self.assertEqual(unchanged["effects"][0]["node_id"], panel)
                self.assertNotIn("event_seq", unchanged["effects"][0])
                roots = (await run("ui.inspect", {"tree": {}}))["effects"][0]
                self.assertIn(panel, [node["id"] for node in roots["nodes"]])
                self.assertIsNone(roots["parent"])
                first = (await run("ui.inspect", {"tree": {"parent": panel, "limit": 1},
                                                  "context_ref": roots["context_ref"]}))["effects"][0]
                self.assertEqual(first["next_offset"], 1)
                self.assertIn("click", first["nodes"][0]["supported_operations"])
                second = (await run("ui.inspect", {"tree": {"parent": panel, "offset": 1, "limit": 1},
                                                   "context_ref": roots["context_ref"]}))["effects"][0]
                self.assertNotEqual(first["nodes"][0]["id"], second["nodes"][0]["id"])
                if catalog["data"]["ui_inspection"]["paged_children"]:
                    equipment = next(node["id"] for node in roots["nodes"] if node["role"] == "equipment")
                    page = (await run("ui.inspect", {"tree": {"parent": equipment, "paged_children": True,
                                                             "offset": 1, "limit": 1}}))["effects"][0]
                    self.assertEqual(page["nodes"][0]["role"], "equipment_slot")
                    self.assertEqual(page["next_offset"], 2)
                query = {"parent": panel, "role": "tab"}
                inspected = await run("ui.inspect", {"selector": query})
                self.assertGreater(inspected["effects"][0]["matching_count"], 1)
                ambiguous = await run("ui.operate_control", {"selector": query, "operation": {"kind": "click"}})
                self.assertEqual(ambiguous["status"], "rejected")
                tab = next(node for node in inspected["effects"][0]["nodes"] if node["selected"] is False)
                selected = await run("ui.operate_control", {
                    "selector": {**query, "id": tab["id"]}, "operation": {"kind": "click"},
                    "context_ref": roots["context_ref"],
                })
                self.assertEqual(selected["status"], "succeeded", selected)
                before_close = await state_cursor()
                closed = await run("ui.set_panel_open", {"panel": "inventory", "open": False})
                self.assertEqual(closed["status"], "succeeded", closed)
                await assert_panel_event(closed, "ui.panel_closed", before_close, panel)

                for mock, selector, operation, observed in (
                    ("mock.open_settings", {"name": "启用选项"}, {"kind": "set_checked", "checked": True}, True),
                    ("mock.open_edit", {"role": "input"}, {"kind": "set_text", "text": "定向验证"}, "定向验证"),
                    ("mock.open_combo", {"role": "combo_box"}, {"kind": "select_entry", "index": 1}, 1),
                    ("mock.open_list", {"role": "list"}, {"kind": "set_entry_selected", "index": 1, "selected": True}, True),
                ):
                    await self.fixture_action(mock)
                    changed = await run("ui.operate_control", {"selector": selector, "operation": operation})
                    self.assertEqual(changed["status"], "succeeded", changed)
                    self.assertEqual(changed["effects"][0]["observed"], observed)
            finally:
                await runtime.close()

    async def test_xui_goal_and_public_views_through_mcp_and_native_pipe(self):
        from contextlib import AsyncExitStack
        import json

        import httpx
        from mcp.shared.memory import create_connected_server_and_client_session

        from game_automation_framework.bootstrap import ToolService, make_application
        from game_automation_framework.diagnostics import Diagnostics
        from game_automation_framework.entrypoints.connection import RuntimeClient
        from game_automation_framework.entrypoints.mcp import make_server
        from game_automation_framework.ports import ModelReply
        from game_automation_framework.registry import build_registry
        from game_automation_framework.runtime import Runtime

        layout = "ui/inventory/iteminventorywindow_2021.xui"

        class FixtureModel:
            async def generate(self, request, *, deadline):
                payload = json.loads(request.messages[-1]["content"])
                ui = next(f["values"]["/ui/xui"]["value"] for f in payload["facts"] if "/ui/xui" in f["values"])
                tab, = [node for node in ui["targets"] if "ui.select_pet_tab" in node.get("operations", ())]
                decision = {"schema_version": "planner-decision/1", "decision": "execute", "steps": [{
                    "behavior": "ui.select_pet_tab", "version": "1.0", "parameters": {
                        "snapshot_id": ui["snapshot_id"], "client_epoch": ui["context"]["client_epoch"],
                        "node_ref": tab["ref"], "binding_generation": tab["binding_generation"],
                    },
                }]}
                return ModelReply(request.model_request_id, request.attempt_id, "completed", decision, None, 0,
                                  {"measurement": "unknown"},
                                  {"profile_ref": request.profile_ref, "requested_model": "fixture",
                                   "effective_settings": {}, "version_pinned": False})

        description = await self.driver.describe(self.target)
        login = self.binding({"kind": "select_character", "name": "Driver QA"}, description["context_ref"])
        self.assertEqual((await self.terminal(login))["status"], "observed")
        async with AsyncExitStack() as cleanup:
            root = Path(cleanup.enter_context(TemporaryDirectory()))
            source = root / "layouts"
            path = source / layout
            path.parent.mkdir(parents=True)
            tabs = "".join(f'<CNTab ButtonName="STR:&lt;20::inventory_main_tab{key}&gt;"/>'
                           for key in ("01", "02", "03", "06"))
            path.write_text(f'<ROOT><CONTROL><CNTabGroup ID="STR:0" selectTabIndex="NUM:0">{tabs}'
                            '</CNTabGroup></CONTROL></ROOT>', encoding="utf-8")
            cfg = {**self.driver.targets[0].config, "xui_source": str(source)}
            evidence = Diagnostics(root / "evidence")
            xui_client = DriverAdapter([cfg], evidence, version_factory=create_version)
            cleanup.push_async_callback(xui_client.close)
            runtime = Runtime(database=root / "runs.sqlite3", client=xui_client, evidence=evidence,
                              models={"fixture": FixtureModel()}, registry=build_registry())
            await runtime.initialize()
            cleanup.push_async_callback(runtime.close)
            service = ToolService(runtime, xui_client, evidence)
            transport = httpx.ASGITransport(app=make_application(service, "test-token"))
            endpoint = root / "endpoint.json"
            endpoint.write_text(json.dumps({"url": "http://127.0.0.1:32199", "token": "test-token",
                                            "contract_version": "1.0", "runtime_instance_id": "test"}),
                                encoding="utf-8")
            async with httpx.AsyncClient(transport=transport) as http:
                client = RuntimeClient(endpoint, http)
                caps = await client.call("get_capabilities", {"target": self.target})
                self.assertTrue(caps["ok"], caps)
                self.assertTrue(caps["data"]["xui_capability"]["guarded_actions"])

                async def run(name, key, reference, parameters, **options):
                    accepted = await client.call(name, {
                        "target": self.target, key: {"name": reference, "version": "1.0"},
                        "parameters": parameters, "submission_id": uuid4().hex, "timeout_ms": 5000, **options,
                    })
                    self.assertTrue(accepted["ok"], accepted)
                    async with asyncio.timeout(5):
                        while True:
                            reply = await client.call("get_run", {"run_id": accepted["data"]["run_id"],
                                                                  "wait_timeout_ms": 250})
                            view = reply["data"]["run"]
                            if view["state"] in {"finished", "interrupted"}:
                                return view

                opened = await run("start_behavior", "behavior", "ui.set_panel_open",
                                   {"panel": "inventory", "open": True})
                self.assertEqual(opened["action_result"]["status"], "succeeded", opened)
                async with create_connected_server_and_client_session(make_server(client)) as session:
                    request = {"source": "client", "target": self.target,
                               "selector": {"kind": "xui", "id": layout}}
                    first = (await session.call_tool("game_automation_observe", request)).structuredContent
                    self.assertTrue(first["ok"], first)
                    snapshot_id = first["data"]["snapshot_ref"]
                    projected = await client.call("observe", {
                        **request, "snapshot_ref": snapshot_id, "selector": {**request["selector"], "view": "decision"},
                    })
                    self.assertTrue(projected["ok"], projected)
                    self.assertEqual(projected["data"]["document"]["snapshot_id"], snapshot_id)
                    self.assertEqual(projected["data"]["document"]["schema_version"], "ui-decision/1.0")
                    self.assertEqual(projected["data"]["document"]["context"]["scope_ref"], "scope:inventory")
                    self.assertTrue(all(not node["operations"] for node in projected["data"]["document"]["targets"]))
                    list_view = await client.call("observe", {
                        **request, "snapshot_ref": snapshot_id, "selector": {
                            **request["selector"], "view": "decision", "profile": "complete-list-ranking",
                        },
                    })
                    self.assertTrue(list_view["ok"], list_view)
                    document = list_view["data"]["document"]
                    self.assertEqual(document["context"]["scope_ref"], "scope:list_candidates")
                    self.assertFalse(document["coverage"]["scope_read_complete"])
                    resumed = await client.call("observe", {
                        **request, "selector": {**request["selector"], "base_snapshot_ref": snapshot_id},
                    })
                    self.assertTrue(resumed["ok"], resumed)
                    delta = resumed["data"]["delta"]
                    self.assertFalse(delta["event_gap"])
                    self.assertFalse(delta["rebuild_required"])
                    self.assertEqual(delta["base_snapshot_id"], snapshot_id)
                    self.assertEqual(delta["changed_refs"], [])
                    self.assertGreater(resumed["data"]["capture_wire"]["response_bytes"], 0)
                    skipped = (await session.call_tool("game_automation_observe", {
                        **request, "selector": {**request["selector"], "base_snapshot_ref": snapshot_id},
                    })).structuredContent
                    self.assertTrue(skipped["data"]["delta"]["rebuild_required"])
                finished = await run("start_goal", "goal_profile", "ui.inventory_pet_tab", {}, policy_ref="fixture")
                self.assertEqual(finished["model_call_count"], 1, finished)
                self.assertEqual(finished["goal_result"]["completion"], "satisfied", finished)
                self.assertTrue(finished["goal_result"]["evidence_refs"])

    async def test_async_panel_and_replacement_waits_for_exact_release(self):
        description = await self.driver.describe(self.target)
        self.assertIn("stop_action", description["actions"])
        login = self.binding({"kind": "select_character", "name": "Driver QA"}, description["context_ref"])
        self.assertEqual((await self.terminal(login))["status"], "observed")
        context = (await self.driver.describe(self.target))["context_ref"]

        panel = self.binding({"kind": "set_panel_open", "panel": "inventory", "open": True}, context)
        accepted = await self.driver.submit(panel, deadline=self.deadline())
        self.assertEqual((accepted["status"], accepted["detail"]["stage"]), ("accepted", "queued"))
        started = await self.driver.wait_action_event(
            self.target, panel["action_id"], "action.started", accepted["cursor"],
            deadline=self.deadline(), operation_id=panel["operation_id"])
        self.assertEqual(started["data"]["detail"]["stage"], "executing")
        self.assertEqual((await self.terminal(panel, accepted))["status"], "observed")

        context = (await self.driver.describe(self.target))["context_ref"]
        move = self.binding({"kind": "move", "direction": "right", "durationMs": 2500}, context)
        first = await self.driver.submit(move, deadline=self.deadline())
        await self.driver.wait_action_event(self.target, move["action_id"], "action.started",
                                            first["cursor"], deadline=self.deadline(),
                                            operation_id=move["operation_id"])

        wrong_stop = self.binding({"kind": "stop_action", "targetActionId": panel["action_id"]}, "old")
        with self.assertRaises(ApiFault) as error:
            await self.driver.submit(wrong_stop, deadline=self.deadline())
        self.assertEqual(error.exception.code, "PRECONDITION_FAILED")
        self.assertEqual((await self.driver.status(move, deadline=self.deadline()))["status"], "accepted")

        replacement = self.binding({"kind": "press_key", "engineKeyIndex": 1, "durationMs": 2000}, context)
        replacement["supersedes_action_id"] = move["action_id"]
        queued = await self.driver.submit(replacement, deadline=self.deadline())
        self.assertEqual((queued["status"], queued["detail"]["stage"]), ("accepted", "queued"))
        release = await self.driver.wait_action_event(self.target, move["action_id"], "action.observed",
                                                      first["cursor"], deadline=self.deadline(),
                                                      operation_id=move["operation_id"])
        self.assertTrue(release["data"]["detail"]["released"])
        self.assertTrue(release["data"]["detail"]["stopRequested"])
        replacement_start = await self.driver.wait_action_event(
            self.target, replacement["action_id"], "action.started", queued["cursor"],
            deadline=self.deadline(), operation_id=replacement["operation_id"])
        self.assertLess(release["eventSeq"], replacement_start["eventSeq"])

        stop = self.binding({"kind": "stop_action", "targetActionId": replacement["action_id"]}, "old")
        self.assertEqual((await self.terminal(stop))["status"], "dispatched")
        key_release = (await self.terminal(replacement, queued))["detail"]
        self.assertTrue(key_release["released"])
        self.assertTrue(key_release["stopRequested"])

    async def test_move_stop_resume_and_original_receipt(self):
        description = await self.driver.describe(self.target)
        self.assertIn("stop_action", description["actions"])
        login = self.binding({"kind": "select_character", "name": "Driver QA"}, description["context_ref"])
        self.assertEqual((await self.terminal(login))["status"], "observed")
        context = (await self.driver.describe(self.target))["context_ref"]
        params = {"source": "client", "target": self.target, "selector": {"kind": "self"},
                  "fields": ["/scene", "/position", "/details/actor_motion/moving"], "max_items": 1}
        state = await self.driver.observe(params)
        self.assertEqual(state["fields"]["/scene"]["availability"], "stale")
        self.assertIsNone(state["capture_age_upper_bound_ms"])
        second = await self.driver.observe(dict(params, cursor=state["next_cursor"],
                                                snapshot_ref=state["snapshot_ref"], max_age_ms=5000))
        self.assertEqual(state["snapshot_ref"], second["snapshot_ref"])
        self.assertEqual(second["fields"]["/position"]["value"]["x"], 0.0)
        self.assertIsInstance(second["capture_age_upper_bound_ms"], int)
        names = ["action.accepted", "action.observed", "action.dispatched"]
        first = await self.driver.subscribe(self.target, kinds=names)
        second = await self.driver.subscribe(self.target, kinds=names)
        binding = self.binding({"kind": "move", "direction": "right", "durationMs": 1500}, context)
        binding["sample_valid_until"] = perf_counter() + 1
        receipt = await self.driver.submit(binding, deadline=self.deadline())
        self.assertEqual(receipt["status"], "accepted")
        event = await self.driver.next_event(self.target, first, deadline=self.deadline())
        self.assertEqual(event["data"]["actionId"], binding["action_id"])
        await self.driver.ack_event(self.target, first, event)
        sessions = self.driver.targets[0]
        session_id = sessions.session["sessionId"]
        await sessions.connection.close()
        self.assertEqual((await self.driver.status(binding, deadline=self.deadline()))["status"], "accepted")
        self.assertEqual(sessions.session["sessionId"], session_id)
        replay = await self.driver.next_event(self.target, second, deadline=self.deadline())
        self.assertEqual(replay["eventSeq"], event["eventSeq"])
        wrong = self.binding({"kind": "stop_action", "targetActionId": login["action_id"]}, context)
        with self.assertRaises(ApiFault) as error:
            await self.driver.submit(wrong, deadline=self.deadline())
        self.assertEqual(error.exception.code, "PRECONDITION_FAILED")
        stop = self.binding({"kind": "stop_action", "targetActionId": binding["action_id"]}, context)
        accepted = await self.terminal(stop)
        self.assertEqual(accepted["status"], "dispatched")
        self.assertEqual(accepted["detail"]["targetActionId"], binding["action_id"])
        original = await self.driver.wait_status(binding, cursor=receipt["cursor"], deadline=self.deadline())
        self.assertTrue(original["detail"]["released"])
        self.assertTrue(original["detail"]["stopRequested"])
        wait_spans = self.driver.operation_spans(binding["operation_id"])
        self.assertEqual(wait_spans[-1]["method"], "wait")
        recovered = await self.driver.wait_status(binding, cursor=2**62, deadline=self.deadline())
        self.assertEqual(recovered, original)
        self.assertEqual([span["method"] for span in self.driver.operation_spans(binding["operation_id"])[-2:]],
                         ["wait", "action.status"])

        spans = self.driver.operation_spans(binding["operation_id"])
        context_read, native_write, move_rpc = spans[:3]
        self.assertEqual((context_read["category"], context_read["method"]), ("ipc_roundtrip", "state"))
        self.assertEqual((native_write["category"], native_write["method"]), ("native_write", "act"))
        self.assertEqual(native_write["started"], native_write["ended"])
        self.assertLessEqual(context_read["ended"], native_write["started"])
        self.assertLessEqual(move_rpc["started"], native_write["started"])
        self.assertLessEqual(native_write["ended"], move_rpc["ended"])
        self.assertEqual((move_rpc["category"], move_rpc["method"]), ("ipc_roundtrip", "act"))
        self.assertGreater(move_rpc["request_bytes"], 0)
        self.assertGreater(move_rpc["response_bytes"], 0)

    async def test_original_receipt_after_adapter_restart_and_native_replacement(self):
        target = self.target
        context = (await self.driver.describe(target))["context_ref"]
        binding = self.binding({"kind": "select_character", "name": "Driver QA"}, context)
        original = await self.terminal(binding)
        config = self.driver.targets[0].config
        await self.driver.close()

        restarted = DriverAdapter([config], None, version_factory=create_version)
        self.addAsyncCleanup(restarted.close)
        receipt = await restarted.status(binding, deadline=self.deadline())
        self.assertEqual(receipt, original)
        self.assertEqual([span["method"] for span in restarted.operation_spans(binding["operation_id"])],
                         ["action.status"])

        await restarted.close()
        self.stop_mock()
        self.process = subprocess.Popen([MOCK, self.pipe], creationflags=subprocess.CREATE_NO_WINDOW)
        verifier = DriverAdapter([config], None, version_factory=create_version)
        self.addAsyncCleanup(verifier.close)
        for _ in range(30):
            candidates = await verifier.list_targets()
            if candidates:
                break
            await asyncio.sleep(0.03)
        self.assertTrue(candidates)
        self.assertNotEqual(candidates[0]["target"], target)
        with self.assertRaises(ApiFault) as missing:
            await restarted.status(binding, deadline=self.deadline())
        self.assertEqual(missing.exception.code, "RESULT_UNKNOWN")
        self.assertEqual(missing.exception.details["cause"], "STALE_CONTEXT")

    async def test_missing_native_subscription_replays_without_blocking_action_status(self):
        target = self.target
        subscription_id = await self.driver.subscribe(target, kinds=["action.observed"])
        remaining_id = await self.driver.subscribe(target, kinds=["action.observed"])
        adapter = self.driver.targets[0]
        await adapter.connection.call("events.unsubscribe", {"subscriptionId": subscription_id}, self.deadline())

        context = (await self.driver.describe(target))["context_ref"]
        binding = self.binding({"kind": "select_character", "name": "Driver QA"}, context)
        original = await self.terminal(binding)
        await adapter.connection.close()

        self.assertEqual(await self.driver.status(binding, deadline=self.deadline()), original)
        delivered = await self.driver.next_event(target, subscription_id, deadline=self.deadline())
        also_delivered = await self.driver.next_event(target, remaining_id, deadline=self.deadline())
        self.assertEqual(delivered["subscriptionId"], subscription_id)
        self.assertEqual(also_delivered["subscriptionId"], remaining_id)
        self.assertEqual(delivered["eventSeq"], also_delivered["eventSeq"])
        self.assertEqual(delivered["data"]["actionId"], binding["action_id"])
    async def test_observation_continuation_and_native_ui_provenance(self):
        target = self.target
        description = await self.driver.describe(target)
        login = self.binding({"kind": "select_character", "name": "Driver QA"}, description["context_ref"])
        await self.terminal(login)
        p = {"source": "client", "target": target, "selector": {"kind": "self"},
             "fields": ["actor.position", "/position/x", "actor.hp", "/not_a_native_field"], "max_items": 1}
        first = await self.driver.observe(p)
        second = await self.driver.observe(dict(p, cursor=first["next_cursor"], snapshot_ref=first["snapshot_ref"],
                                                max_items=3))
        self.assertEqual(second["snapshot_ref"], first["snapshot_ref"])
        self.assertEqual(second["fields"]["/position/x"], {"availability": "known", "value": 0.0})
        self.assertEqual(second["fields"]["actor.hp"]["availability"], "unknown")
        self.assertEqual(second["fields"]["/not_a_native_field"]["availability"], "unsupported")
        self.assertIsInstance(first["capture_age_upper_bound_ms"], int)
        self.assertIsNone(second["capture_age_upper_bound_ms"])

        native = self.driver.targets[0].connection
        modal = await self.fixture_action("mock.open_modal")
        ui_params = {"source": "client", "target": target, "selector": {"kind": "ui"},
                     "fields": ["/node/id", "/node/role"], "max_items": 1}
        with patch.object(native, "call", wraps=native.call) as spy:
            ui = await self.driver.observe(ui_params)
            continued = await self.driver.observe(dict(ui_params, snapshot_ref=ui["snapshot_ref"],
                                                       cursor=ui["next_cursor"]))
            self.assertEqual(sum(call.args[0] == "ui.read" for call in spy.await_args_list), 1)
        self.assertEqual(ui["source_instance_id"], target["client_instance_id"])
        self.assertEqual(ui["authority"], "client_observed")
        self.assertEqual(ui["fields"]["/node/id"], {"availability": "known", "value": modal["nodeId"]})
        self.assertEqual(continued["snapshot_ref"], ui["snapshot_ref"])
        self.assertEqual(continued["fields"]["/node/role"], {"availability": "known", "value": "window"})
        self.assertGreaterEqual(continued["capture_age_upper_bound_ms"], ui["capture_age_upper_bound_ms"])
        catalog = await self.driver.describe(target)
        self.assertIn("ui.tree", catalog["native_queries"])
        self.assertIn("ui.tree.entries", catalog["native_queries"])
        roots = await self.driver.native_query(target, "ui.tree", {}, deadline=self.deadline(),
                                               operation_id="inspect")
        self.assertIsInstance(roots, list)
        self.assertTrue(roots)
        self.assertIn({"path": "/value/itemCount", "unit": None, "roles": ["avatar", "equipment",
                       "inventory", "list", "skillbar"], "sampling": "native_read"},
                      catalog["ui_observation_fields"])
        with self.assertRaises(ApiFault) as unavailable:
            await self.driver.observe(dict(p, source="server"))
        self.assertEqual(unavailable.exception.code, "SOURCE_UNAVAILABLE")

    async def test_state_projection_uses_context_only_to_reuse_cached_field(self):
        from unittest.mock import patch

        target = self.target
        params = {"source": "client", "target": target, "selector": {"kind": "self"},
                  "fields": ["/windows"]}
        connection = self.driver.targets[0].connection
        with patch.object(connection, "call", wraps=connection.call) as spy:
            fresh = await self.driver.observe(dict(params, max_age_ms=0))
            reused = await self.driver.observe(dict(params, max_age_ms=5000, snapshot_ref=fresh["snapshot_ref"]))
            explicit_fresh = await self.driver.observe(dict(params, max_age_ms=0))
        requests = [(args.args[0], args.args[1]["paths"]) for args in spy.await_args_list]
        self.assertEqual([method for method, _ in requests], ["state.read"] * 3)
        self.assertIn("/windows", requests[0][1])
        self.assertNotIn("/windows", requests[1][1])
        self.assertIn("/windows", requests[2][1])
        self.assertEqual(fresh["fields"]["/windows"]["availability"], "stale")
        self.assertEqual(fresh["fields"], reused["fields"])
        self.assertEqual(fresh["snapshot_ref"], reused["snapshot_ref"])
        self.assertNotEqual(fresh["snapshot_ref"], explicit_fresh["snapshot_ref"])
        self.assertIsNone(reused["captured_at"])
        self.assertIsNone(fresh["capture_age_upper_bound_ms"])
        self.assertIsNone(reused["capture_age_upper_bound_ms"])

    async def test_native_sample_age_and_cached_projection(self):
        description = await self.driver.describe(self.target)
        self.assertTrue(description["handshake_verified"])
        self.assertTrue(description["sampling_freshness"])
        fields = {field["path"]: field for field in description["observation_fields"]}
        self.assertEqual(fields["actor.position"]["sampling"], "native_sample_age")
        self.assertEqual(fields["actor.position"]["unit"], "client_coordinate")
        self.assertEqual(fields["/scene"]["sampling"], "native_read")
        login = self.binding({"kind": "select_character", "name": "Driver QA"}, description["context_ref"])
        native = self.driver.targets[0].connection
        before = await native.call("state.read", {"paths": ["/scene"]}, self.deadline())
        await self.terminal(login)
        # The action receipt may precede the two queued scene events.
        entered = await native.call("wait", {"cursor": before["cursor"], "kind": "scene.character_entered",
                                             "timeoutMs": 2000}, self.deadline())
        self.assertEqual(entered["event"]["data"]["character"], "Driver QA")
        paths = ["/position", "/position/y", "/details/actor_motion/moving", "/scene"]
        plain = await native.call("state.read", {"paths": paths}, self.deadline())
        self.assertEqual(set(plain), {"values", "cursor"})
        opted_in = await native.call("state.read", {"paths": paths, "includeSampleAge": True}, self.deadline())
        self.assertEqual(opted_in["values"], plain["values"])
        self.assertEqual(opted_in["cursor"], plain["cursor"])
        self.assertEqual(set(opted_in["captureAgeUpperBoundMs"]), set(paths[:-1]))
        self.assertEqual(set(opted_in["sampledDuringRead"]), set(paths[:-1]))

        pose = ["actor.position", "actor.moving"]
        params = {"target": self.target, "fields": [*pose, "/scene", "/modal"]}
        fresh = await self.driver.observe(params)
        self.assertEqual(fresh["fields"]["actor.moving"], {"availability": "known", "value": False})
        self.assertIsNone(fresh["capture_age_upper_bound_ms"])
        self.assertNotIn("_freshness_capture_age_upper_bound_ms", fresh)
        self.assertEqual(fresh["fields"]["/scene"]["availability"], "stale")
        self.assertEqual(fresh["fields"]["/modal"]["availability"], "stale")
        pose_only = await self.driver.observe(dict(params, fields=pose))
        self.assertIsInstance(pose_only["capture_age_upper_bound_ms"], int)
        await asyncio.sleep(0.02)
        later = await self.driver.observe(dict(params, fields=pose, max_age_ms=1,
                                               snapshot_ref=pose_only["snapshot_ref"]))
        self.assertGreater(later["capture_age_upper_bound_ms"], pose_only["capture_age_upper_bound_ms"])
        self.assertEqual(later["fields"]["actor.position"]["availability"], "stale")

        internal = await self.driver.observe(dict(params, _freshness_fields=pose))
        self.assertIsNone(internal["capture_age_upper_bound_ms"])
        self.assertCountEqual(internal["_freshness_fields"], pose)
        self.assertIsInstance(internal["_freshness_capture_age_upper_bound_ms"], int)
        self.assertEqual(internal["fields"]["/scene"], {"availability": "known", "value": "town"})
        self.assertEqual(internal["fields"]["/modal"], {"availability": "known", "value": None})
        with self.assertRaises(ApiFault) as changed:
            await self.driver.observe(dict(params, snapshot_ref=internal["snapshot_ref"]))
        self.assertEqual(changed.exception.code, "INVALID_ARGUMENT")

    async def test_stale_native_sample_under_fresh_request(self):
        from unittest.mock import patch

        description = await self.driver.describe(self.target)
        login = self.binding({"kind": "select_character", "name": "Driver QA"}, description["context_ref"])
        await self.terminal(login)
        connection = self.driver.targets[0].connection
        original = connection.call

        async def cached(method, params, *args):
            result = await original(method, params, *args)
            if method == "state.read":
                self.assertTrue(params.get("requireFreshSample"))
                result["sampledDuringRead"] = []
            return result

        with patch.object(connection, "call", side_effect=cached):
            observation = await self.driver.observe({"target": self.target, "fields": ["actor.position"]})
        self.assertEqual(observation["fields"]["actor.position"]["availability"], "stale")
        self.assertIsInstance(observation["capture_age_upper_bound_ms"], int)

    async def test_expired_start_sample_never_writes_act_frame(self):
        from unittest.mock import patch

        description = await self.driver.describe(self.target)
        login = self.binding({"kind": "select_character", "name": "Driver QA"}, description["context_ref"])
        await self.terminal(login)
        context = (await self.driver.describe(self.target))["context_ref"]
        connection = self.driver.targets[0].connection
        move = self.binding({"kind": "move", "direction": "right", "durationMs": 100}, context)
        move["sample_valid_until"] = perf_counter() - 1
        with patch.object(connection.writer, "write", wraps=connection.writer.write) as write:
            with self.assertRaises(ApiFault) as expired:
                await self.driver.submit(move, deadline=self.deadline())
        self.assertEqual(expired.exception.code, "EVIDENCE_GAP")
        self.assertEqual(expired.exception.details["reason"], "START_SAMPLE_EXPIRED_BEFORE_SEND")
        self.assertEqual(len(write.call_args_list), 1)
        self.assertIn(b'"method":"state"', write.call_args.args[0])
        spans = self.driver.operation_spans(move["operation_id"])
        self.assertEqual([(span["category"], span["method"], span["status"]) for span in spans],
                         [("ipc_roundtrip", "state", "received"), ("ipc_roundtrip", "act", "not_sent")])

    async def test_room_clear_admission_guard_never_writes_an_attack_frame(self):
        from unittest.mock import patch

        await self.fixture_action("select_character", name="Driver QA")
        context = (await self.driver.describe(self.target))["context_ref"]
        attack = self.binding({"kind": "press_binding", "bindingId": "I04", "durationMs": 100}, context)
        attack["cancel_before_write"] = lambda: True
        connection = self.driver.targets[0].connection
        with patch.object(connection.writer, "write", wraps=connection.writer.write) as write:
            with self.assertRaises(ApiFault) as blocked:
                await self.driver.submit(attack, deadline=self.deadline())
        self.assertEqual(blocked.exception.details["reason"], "NATIVE_ACTION_INTERRUPTED_BEFORE_SEND")
        self.assertIs(blocked.exception.details["native_action_sent"], False)
        self.assertEqual(len(write.call_args_list), 1)
        self.assertIn(b'"method":"state"', write.call_args.args[0])

    async def test_room_enemy_snapshots_follow_native_push_over_one_pipe(self):
        target = self.target
        changed = "scene.room_enemies_changed"
        settled = "scene.enemy_death_settled"
        description = await self.driver.describe(target)
        self.assertIn("dungeon_room_enemies", description["semantic_reads"])
        self.assertIn(changed, description["event_kinds"])
        login = self.binding({"kind": "select_character", "name": "Driver QA"}, description["context_ref"])
        self.assertEqual((await self.terminal(login))["status"], "observed")
        subscription = await self.driver.subscribe(target, kinds=[changed, settled], deadline=self.deadline())

        async def fixture(name, args):
            return await self.fixture_action(name, **args)

        async def next_event(kind):
            event = await self.driver.next_event(target, subscription, deadline=self.deadline())
            self.assertEqual(event["kind"], kind)
            await self.driver.ack_event(target, subscription, event)
            return event["data"]

        async def read(scope, name="dungeon_room_enemies"):
            return await self.driver.native_query(target, "semantic.read", {"name": name, "args": scope},
                                                  deadline=self.deadline(), operation_id="enemies")

        await fixture("mock.navigation", {"scene": "dungeon"})
        initial = await next_event(changed)
        scope = {"expectedRunId": initial["runId"], "expectedMapIndex": initial["mapIndex"],
                 "expectedVisitId": initial["visitId"]}
        self.assertEqual(await read(scope), initial)
        self.assertEqual(initial["coverage"], "complete")
        self.assertEqual(initial["aliveCount"], 2)
        enemy, other = initial["enemies"]
        self.assertNotEqual(enemy["enemyId"], other["enemyId"])
        self.assertNotEqual(enemy["position"], other["position"])

        enemy_id = enemy["enemyId"]
        new_position = {"x": 48, "y": 30}
        await fixture("mock.update_room_enemy", {"enemyId": enemy_id, "position": new_position})
        moved = await next_event(changed)
        self.assertGreater(moved["revision"], initial["revision"])
        self.assertEqual(moved["aliveCount"], 2)
        self.assertEqual(moved["enemies"], [dict(enemy, position=new_position), other])

        await fixture("mock.update_room_enemy", {"enemyId": enemy_id, "status": "dead"})
        death = await next_event(changed)
        self.assertGreater(death["revision"], moved["revision"])
        self.assertEqual(death["aliveCount"], 1)
        self.assertEqual(death["enemies"], [dict(moved["enemies"][0], status="dead"), other])
        self.assertEqual(await read(scope), death)

        await fixture("mock.update_room_enemy", {"enemyId": enemy_id, "settlement": "confirmed"})
        archived = await next_event(settled)
        confirmation = await next_event(changed)
        self.assertEqual(archived["enemyId"], enemy_id)
        self.assertEqual(confirmation["aliveCount"], 1)
        self.assertEqual(confirmation["enemies"], [dict(death["enemies"][0], settlement="confirmed"), other])

        context = (await self.driver.describe(target))["context_ref"]
        move = self.binding({"kind": "move", "direction": "up", "durationMs": 510}, context)
        self.assertEqual((await self.terminal(move))["status"], "observed")
        renewed = await next_event(changed)
        self.assertEqual(renewed["runId"], initial["runId"])
        self.assertNotEqual(renewed["mapIndex"], initial["mapIndex"])
        self.assertNotEqual(renewed["visitId"], initial["visitId"])
        self.assertEqual(renewed["aliveCount"], 2)
        with self.assertRaises(ApiFault) as stale:
            await read(scope)
        self.assertEqual(stale.exception.code, "STALE_CONTEXT")
        with self.assertRaises(ApiFault) as mutation:
            await read({}, "mock.update_room_enemy")
        self.assertEqual(mutation.exception.code, "UNSUPPORTED_CAPABILITY")
        with patch.dict(self.driver.targets[0].info, {"extensions": []}):
            with self.assertRaises(ApiFault) as unsupported:
                await read(scope)
        self.assertEqual(unsupported.exception.code, "UNSUPPORTED_CAPABILITY")
        await self.driver.finish_subscription(target, subscription, deadline=self.deadline())

    async def test_dungeon_map_and_location_push_preserve_room_lifecycle(self):
        target = self.target
        map_changed = "scene.dungeon_map_changed"
        location_changed = "scene.dungeon_location_changed"
        room_changed = "scene.room_changed"
        room_ready = "scene.room_ready"
        catalog = await self.driver.describe(target)
        self.assertIn("dungeon_map", catalog["semantic_reads"])
        kinds = [map_changed, location_changed, room_changed, room_ready]
        self.assertTrue(set(kinds) <= set(catalog["event_kinds"]))
        login = self.binding({"kind": "select_character", "name": "Driver QA"}, catalog["context_ref"])
        self.assertEqual((await self.terminal(login))["status"], "observed")
        subscription = await self.driver.subscribe(target, kinds=kinds, deadline=self.deadline())
        async def enter():
            await self.fixture_action("mock.navigation", scene="dungeon")

        async def next_event(kind):
            event = await self.driver.next_event(target, subscription, deadline=self.deadline())
            self.assertEqual(event["kind"], kind)
            await self.driver.ack_event(target, subscription, event)
            return event["data"]

        async def read(run):
            params = {"name": "dungeon_map", "args": {"expectedRunId": run}}
            return await self.driver.native_query(target, "semantic.read", params,
                                                  deadline=self.deadline(), operation_id="dungeon-map")

        async def move(direction, duration):
            context = (await self.driver.describe(target))["context_ref"]
            binding = self.binding({"kind": "move", "direction": direction, "durationMs": duration}, context)
            self.assertEqual((await self.terminal(binding))["status"], "observed")

        await enter()
        layout = await next_event(map_changed)
        first_ready = await next_event(room_ready)
        first = await next_event(location_changed)
        run = layout["runId"]
        self.assertEqual(await read(run), {"layout": layout, "location": first})
        self.assertEqual((layout["coverage"], layout["width"], layout["height"]), ("complete", 1, 2))
        self.assertEqual(first["cell"], first_ready["cell"])
        self.assertEqual(first["visitId"], first_ready["visitId"])
        self.assertTrue(first["ready"])
        unseen, entrance = layout["rooms"]
        self.assertIsNone(unseen["mapIndex"])
        self.assertEqual(entrance["doors"], [{"direction": "up", "to": unseen["cell"]}])
        self.assertEqual(unseen["doors"], [{"direction": "down", "to": entrance["cell"]}])

        await move("right", 100)
        shifted = await next_event(location_changed)
        self.assertEqual(shifted["position"], {"x": 10, "y": 0})
        self.assertEqual(shifted["visitId"], first["visitId"])
        self.assertGreater(shifted["revision"], first["revision"])
        self.assertEqual(await read(run), {"layout": layout, "location": shifted})

        await move("up", 510)
        crossed = await next_event(room_changed)
        learned = await next_event(map_changed)
        next_ready = await next_event(room_ready)
        next_location = await next_event(location_changed)
        self.assertEqual(crossed["after"]["mapIndex"], next_location["mapIndex"])
        self.assertEqual(next_location["cell"], unseen["cell"])
        self.assertEqual(next_location["visitId"], next_ready["visitId"])
        self.assertNotEqual(next_location["visitId"], first["visitId"])
        self.assertGreater(next_location["revision"], shifted["revision"])
        self.assertGreater(learned["revision"], layout["revision"])
        self.assertEqual(learned["rooms"], [dict(unseen, mapIndex=next_location["mapIndex"]), entrance])
        self.assertEqual(await read(run), {"layout": learned, "location": next_location})

        await move("down", 510)
        await next_event(room_changed)
        await next_event(room_ready)
        returned = await next_event(location_changed)
        self.assertEqual(returned["cell"], first["cell"])
        self.assertNotEqual(returned["visitId"], first["visitId"])
        self.assertEqual(await read(run), {"layout": learned, "location": returned})

        await enter()
        with self.assertRaises(ApiFault) as stale:
            await read(run)
        self.assertEqual(stale.exception.code, "STALE_CONTEXT")
        with patch.dict(self.driver.targets[0].info, {"extensions": []}):
            with self.assertRaises(ApiFault) as unsupported:
                await read(run)
        self.assertEqual(unsupported.exception.code, "UNSUPPORTED_CAPABILITY")
        await self.driver.finish_subscription(target, subscription, deadline=self.deadline())

    async def test_context_guard_marks_a_mismatched_submission_as_unsent(self):
        move = self.binding({"kind": "move", "direction": "right", "durationMs": 100}, "prior-context")
        with self.assertRaises(ApiFault) as rejected:
            await self.driver.submit(move, deadline=self.deadline())
        self.assertEqual(rejected.exception.code, "STALE_CONTEXT")
        self.assertIs(rejected.exception.details["native_action_sent"], False)
        self.assertEqual([span["method"] for span in self.driver.operation_spans(move["operation_id"])], ["state"])

    async def test_sampling_freshness_requires_two_sided_advertisement(self):
        from game_automation_framework.adapters.driver import Connection

        driver = DriverAdapter([{"environment_id": "fixture", "pipe": self.pipe,
                                 "expected_driver": "mock", "expected_build": "fixture-v1"}], None, version_factory=create_version)
        self.addAsyncCleanup(driver.close)
        call = Connection.call

        async def discover_without_freshness(connection, method, params, *args, **kwargs):
            reply = await call(connection, method, params, *args, **kwargs)
            if method == "info":
                reply["capabilities"] = [name for name in reply["capabilities"] if name != "state.read.sample_age"]
            return reply

        with patch.object(Connection, "call", discover_without_freshness):
            for _ in range(30):
                targets = await driver.list_targets()
                if targets:
                    break
                await asyncio.sleep(0.03)
        self.assertTrue(targets)
        target = targets[0]["target"]
        description = await driver.describe(target)
        self.assertTrue(description["handshake_verified"])
        self.assertFalse(description["sampling_freshness"])
        login = dict(self.binding({"kind": "select_character", "name": "Driver QA"},
                                  description["context_ref"]), target=target)
        receipt = await driver.submit(login, deadline=self.deadline())
        while receipt["status"] in {"accepted", "running"}:
            receipt = await driver.wait_status(login, cursor=receipt.get("cursor"), deadline=self.deadline())
        connection = driver.targets[0].connection
        with patch.object(connection, "call", wraps=connection.call) as spy:
            observation = await driver.observe({"target": target, "fields": ["actor.position", "/scene"]})
        self.assertNotIn("includeSampleAge", spy.await_args.args[1])
        self.assertIsNone(observation["capture_age_upper_bound_ms"])
        self.assertEqual(observation["fields"]["actor.position"]["availability"], "stale")
        self.assertEqual(observation["fields"]["/scene"]["availability"], "stale")
        self.assertEqual(observation["fields"]["/scene"]["last_known_value"], "town")


class DriverSubscriptionTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_subscription_retains_bounds_and_keeps_other_filter(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from game_automation_framework.adapters._pipe import NativeError
        from game_automation_framework.adapters.driver import _Subscription

        old = _Subscription(("action.observed",), 10, confirmed=True)
        current = _Subscription(("state.changed",), 40, confirmed=True)
        driver = DriverAdapter([{"environment_id": "fixture", "pipe": r"\\.\pipe\ga-reconnect"}], None, version_factory=create_version)
        target = driver.targets[0]
        target.subscriptions.update(old=old, current=current)
        gap_range = {"requestedCursor": 10, "earliestCursor": 30, "latestCursor": 50}
        connect = SimpleNamespace(call=AsyncMock(side_effect=[
            NativeError({"code": "CURSOR_EXPIRED", "gap": gap_range}), {"cursor": 40}
        ]))
        deadline = asyncio.get_running_loop().time() + 1
        with patch.object(target.xui_snapshots, "invalidate", wraps=target.xui_snapshots.invalidate) as invalidate:
            await DriverAdapter._restore_subscriptions(target, connect, {"old": 10, "current": 40}, deadline)
            invalidate.assert_called_once_with()
        self.assertEqual(old.gap, {"kind": "events.gap", "subscriptionId": "old", "eventSeq": 10,
                                   "data": dict(gap_range, reason="native_event_cursor_expired")})
        self.assertIsNone(current.gap)
        connect.call.assert_awaited_with("events.subscribe", {"cursor": 40, "subscriptionId": "current",
                                                             "kinds": ("state.changed",)}, deadline)


    async def test_scoped_subscription_replays_filter_and_drains_records_before_gap(self):
        from types import SimpleNamespace

        driver = DriverAdapter([], None, version_factory=create_version)
        adapter = SimpleNamespace(subscriptions={})
        driver._find = AsyncMock(return_value=adapter)
        driver._rpc = AsyncMock(return_value={"cursor": 10})
        target = {"client_instance_id": "client", "environment_id": "fixture"}
        data = {"character": "Fixture Adventurer", "runId": 61, "mapIndex": 76123}
        deadline = asyncio.get_running_loop().time() + 1
        name = await driver.subscribe(target, kinds=("inventory.pickup_confirmed",),
                                      data=data, cursor=10, deadline=deadline)
        driver._rpc.assert_awaited_with(adapter, "events.subscribe",
            {"subscriptionId": name, "cursor": 10, "kinds": ("inventory.pickup_confirmed",), "data": data},
            deadline, expected="client")
        connection = SimpleNamespace(call=AsyncMock(return_value={"cursor": 10, "subscriptionId": name}))
        await DriverAdapter._restore_subscriptions(adapter, connection, {name: 10}, deadline)
        connection.call.assert_awaited_once_with("events.subscribe",
            {"subscriptionId": name, "cursor": 10, "kinds": ("inventory.pickup_confirmed",), "data": data},
            deadline)
        subscription = adapter.subscriptions[name]
        event = {"kind": "inventory.pickup_confirmed", "eventSeq": 15, "subscriptionId": name, "data": data}
        subscription.push(event, 100)
        subscription.push(event, 100)
        subscription.mark_gap(name, "native_session_lost")
        records, failure = await driver.finish_subscription(target, name, deadline=deadline)
        self.assertIsNone(failure)
        self.assertEqual(records, [event, subscription.gap])
        self.assertNotIn(name, adapter.subscriptions)
        driver._rpc.assert_awaited_with(adapter, "events.unsubscribe", {"subscriptionId": name},
                                        deadline, expected="client")


    async def test_subscription_close_keeps_events_until_unsubscribe_reply(self):
        from types import SimpleNamespace

        from game_automation_framework.adapters.driver import _Subscription

        target = {"client_instance_id": "client", "environment_id": "fixture"}
        for disconnected in (False, True):
            with self.subTest(disconnected=disconnected):
                driver = DriverAdapter([], None, version_factory=create_version)
                scope = {"character": "Fixture Adventurer", "runId": 61, "mapIndex": 76123}
                sub = _Subscription(("inventory.pickup_confirmed",), 10, data=scope)
                adapter = SimpleNamespace(subscriptions={"room": sub})
                driver._find = AsyncMock(return_value=adapter)
                first, late = [
                    {"kind": "inventory.pickup_confirmed", "eventSeq": seq,
                     "subscriptionId": "room", "data": scope}
                    for seq in (12, 15)
                ]
                sub.push(first, 100)
                deadline = asyncio.get_running_loop().time() + 1

                async def unsubscribe(connected, method, params, when, *, expected):
                    self.assertIs(connected, adapter)
                    self.assertEqual(method, "events.unsubscribe")
                    self.assertEqual(params, {"subscriptionId": "room"})
                    self.assertEqual((when, expected), (deadline, "client"))
                    await asyncio.sleep(0)
                    connected.subscriptions["room"].push(late, 100)
                    if disconnected:
                        connected.subscriptions["room"].mark_gap("room", "native_session_lost")
                        raise ApiFault("SOURCE_UNAVAILABLE", "pipe disconnected before reply")
                    return {"subscriptionId": "room"}

                driver._rpc = AsyncMock(side_effect=unsubscribe)
                events, failure = await driver.finish_subscription(target, "room", deadline=deadline)
                self.assertEqual(events[:2], [first, late])
                self.assertEqual(len(events), 3 if disconnected else 2)
                self.assertNotIn("room", adapter.subscriptions)
                if disconnected:
                    self.assertEqual(events[2]["kind"], "events.gap")
                    self.assertEqual(failure["code"], "SOURCE_UNAVAILABLE")
                else:
                    self.assertIsNone(failure)
