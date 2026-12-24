"""Focused acceptance of the installed control path with the Rust Mock."""

import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import sqlite3
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from uuid import uuid4

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from game_automation_framework.bootstrap import owner_lock
from game_automation_framework.config import DEFAULT_ROOT
from game_automation_framework.contracts import ApiFault, TOOLS, load_json, validate_model_reply, validate_request
from game_automation_framework.entrypoints.connection import RuntimeClient
from game_automation_framework.ports import ModelReply


class ContractChecks(unittest.TestCase):
    def test_bounded_calls_and_invalid_inputs(self):
        self.assertEqual(len(TOOLS), 13)
        self.assertEqual(validate_request("get_run", {"run_id": "a"})["event_limit"], 100)
        with self.assertRaises(ApiFault):
            validate_request("game_automation_get_run", {"run_id": "a", "wait_timeout_ms": True})
        with self.assertRaises(ApiFault):
            validate_request("game_automation_query_logs", {"scope": {"run_id": "a", "environment_id": "b"}})
        with self.assertRaises(ValueError):
            load_json('{"value":1e999}')
        with self.assertRaises(ValueError):
            load_json('{"run_id":"a","run_id":"b"}')

    def test_second_owner_is_rejected(self):
        DEFAULT_ROOT.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=DEFAULT_ROOT) as directory:
            lock = Path(directory) / "test.lock"
            with owner_lock(lock):
                with self.assertRaises(ApiFault) as error, owner_lock(lock):
                    self.fail("overlapping owner")
                self.assertEqual(error.exception.code, "CONTROL_BUSY")
            with owner_lock(lock):
                pass

    def test_model_receipts_require_distinct_validation_and_usage_states(self):
        metadata = {"profile_ref": "fixture", "requested_model": "fixture", "effective_settings": {},
                    "version_pinned": False}
        error = ApiFault("INVALID_ARGUMENT", "invalid model output").as_error()
        reply = ModelReply("request", "attempt", "invalid_output", None, error, 20, {"measurement": "unknown"},
                           metadata, raw_output_ref="evidence:fixture")
        validate_model_reply(reply.as_dict())
        with self.assertRaises(ApiFault):
            validate_model_reply({**reply.as_dict(), "status": "completed"})
        with self.assertRaises(ApiFault):
            validate_model_reply({**reply.as_dict(), "usage": {"measurement": "unknown", "input_tokens": 0}})


@contextmanager
def process(args, log, *, creationflags=0):
    with log.open("wb") as output:
        child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                 creationflags=creationflags)
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=10)


def prepare_mock(pipe):
    import pywintypes
    import win32file
    import win32pipe

    deadline = time.monotonic() + 10
    while True:
        try:
            win32pipe.WaitNamedPipe(pipe, 250)
            break
        except pywintypes.error:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)
    handle = win32file.CreateFile(pipe, 0xC0000000, 0, None, 3, 0, None)
    buffered = b""

    def rpc(method, params):
        nonlocal buffered
        request_id = uuid4().hex
        request = {"requestId": request_id, "method": method, "params": params}
        win32file.WriteFile(handle, json.dumps(request).encode("utf-8") + b"\n")
        while True:
            while b"\n" not in buffered:
                _, data = win32file.ReadFile(handle, 65536)
                buffered += data
            line, buffered = buffered.split(b"\n", 1)
            frame = json.loads(line)
            if frame.get("requestId") == request_id:
                if not frame["ok"]:
                    raise RuntimeError(frame)
                return frame["result"]

    try:
        rpc("session.open", {"apiVersions": [{"major": 1, "minor": 2}]})
        for kind, args in (("select_character", {"name": "Driver QA"}), ("navigation", {"scene": "town"})):
            rpc("act", {"actionId": f"{time.time_ns() // 1_000_000}:{uuid4()}",
                        "action": {"kind": f"dnf.fixture.{kind}", "contractVersion": "1.0", "args": args}})
    finally:
        handle.Close()


def request_file(root, params):
    path = root / "command.json"
    path.write_text(json.dumps(params), encoding="utf-8")
    return path


@contextmanager
def model_fixtures():
    # Host both wire protocols. Each fixture reads the actual Planner payload.
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            streaming = self.path == "/responses"
            payload = json.loads(body["input"] if streaming else body["messages"][-1]["content"])
            parameters = {entry["id"]: json.loads(entry["text"]) for entry in payload["constraints"]}
            choices = {item["name"]: item for item in payload["behavior_catalog"]}
            position = payload["facts"][0]["values"]["/position"]["value"]
            x = position["x"] if isinstance(position, dict) else position[0]
            behavior = ("town.verify_settled" if parameters["goal"]["min_x"] <= x <= parameters["goal"]["max_x"]
                        else "town.short_move")
            calls.append((self.path, behavior, sorted(choices)))
            content = json.dumps({"schema_version": "planner-decision/1", "decision": "execute",
                                  "steps": [{"behavior": behavior, "version": choices[behavior]["version"],
                                             "parameters": parameters}]})
            if streaming:
                kind = "text/event-stream"
                complete = {"type": "response.completed", "response": {"status": "completed",
                            "output": [{"type": "message", "content": [{"type": "output_text", "text": content}]}],
                            "usage": {"input_tokens": 21, "output_tokens": 5}}}
                frames = ["data: " + json.dumps({"type": "response.output_text.delta", "delta": content}),
                          "data: " + json.dumps(complete)]
                answer = ("\n\n".join(frames) + "\n\n").encode()
            else:
                kind = "application/json"
                answer = json.dumps({"choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": 21, "completion_tokens": 5}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join(timeout=5)


@unittest.skipUnless(os.name == "nt" and os.environ.get("GAME_AUTOMATION_DRIVER_MOCK"), "requires GAME_AUTOMATION_DRIVER_MOCK on Windows")
class RustMockAcceptance(unittest.IsolatedAsyncioTestCase):
    async def test_cold_entry_and_graceful_shutdown_record_native_release(self):
        root = Path(os.environ.get("GAME_AUTOMATION_ACCEPTANCE_ROOT", DEFAULT_ROOT / "acceptance")) / uuid4().hex
        root.mkdir(parents=True)
        pipe = r"\\.\pipe\dnf-ga-shutdown-" + uuid4().hex
        config = root / "config.toml"
        config.write_text(f"""config_version = "1.0"
[machine]
data_root = {json.dumps(root.as_posix())}
[[targets]]
environment_id = "mock"
pipe = '{pipe}'
expected_driver = "mock"
""", encoding="utf-8")
        endpoint = root / "endpoint.json"
        log = root / "runtime.log"
        args = [sys.executable, "-B", "-m", "game_automation_framework.bootstrap", "--config", str(config)]
        cli_args = [sys.executable, "-B", "-m", "game_automation_framework.entrypoints.cli",
                    "--endpoint-file", str(endpoint)]
        timing = {}

        def run_cli(label, method, params=None):
            extra = [] if params is None else ["--request", str(request_file(root, params))]
            started = time.perf_counter_ns()
            response = subprocess.run([*cli_args, method, *extra], capture_output=True, timeout=20, check=True)
            timing[label] = (time.perf_counter_ns() - started) / 1e6
            return json.loads(response.stdout)["data"]

        with process([os.environ["GAME_AUTOMATION_DRIVER_MOCK"], pipe], root / "driver.log"):
            await asyncio.to_thread(prepare_mock, pipe)
            cold_start = time.perf_counter_ns()
            with process(args, log, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) as runtime:
                for _ in range(250):
                    if endpoint.exists() or runtime.poll() is not None:
                        break
                    await asyncio.sleep(0.01)
                timing["spawn_until_endpoint_detected_ms"] = (time.perf_counter_ns() - cold_start) / 1e6
                self.assertTrue(endpoint.exists(), log.read_text(encoding="utf-8"))
                cold = await asyncio.to_thread(run_cli, "new_cli_first_target_discovery_ms", "list_targets")
                warm = await asyncio.to_thread(run_cli, "new_cli_warm_target_discovery_ms", "list_targets")
                target, = (entry["target"] for entry in cold["targets"])
                self.assertEqual(warm["targets"][0]["target"], target)
                task = {"submission_id": "shutdown-active-move", "target": target, "timeout_ms": 10000,
                        "behavior": {"name": "town.short_move", "version": "1.0"},
                        "parameters": {"direction": "right", "duration_ms": 1800, "character": "Driver QA",
                                       "town_id": 39, "town_area_id": 0,
                                       "start": {"min_x": -1, "max_x": 1, "min_y": -1, "max_y": 1},
                                       "goal": {"min_x": 175, "max_x": 185, "min_y": -1, "max_y": 1}}}
                async with httpx.AsyncClient(trust_env=False) as http:
                    client = RuntimeClient(endpoint, http)
                    started = time.perf_counter_ns()
                    submitted = await client.call("start_behavior", task)
                    timing["warm_runtime_new_http_submission_ms"] = (time.perf_counter_ns() - started) / 1e6
                    self.assertTrue(submitted["ok"], submitted)
                    run_id = submitted["data"]["run_id"]
                    for _ in range(60):
                        view = (await client.call("get_run", {"run_id": run_id}))["data"]["run"]
                        if view["active_operation_id"]:
                            trace = (await client.call("get_operation_trace", {
                                "operation_id": view["active_operation_id"],
                            }))["data"]
                            accepted = next((r for r in trace["operations"] if r["phase"] == "accepted"), None)
                            if accepted:
                                break
                        await asyncio.sleep(0.01)
                    else:
                        self.fail("Mock move did not reach native accepted before shutdown")
                started = time.perf_counter_ns()
                runtime.send_signal(signal.CTRL_BREAK_EVENT)
                exit_status = await asyncio.to_thread(runtime.wait, 10)
                timing["shutdown_signal_until_exit_ms"] = (time.perf_counter_ns() - started) / 1e6
                self.assertEqual(exit_status, 0, log.read_text(encoding="utf-8"))
                self.assertFalse(endpoint.exists(), log.read_text(encoding="utf-8"))

            with sqlite3.connect((root / "runs.sqlite3").as_uri() + "?mode=ro", uri=True) as ledger:
                state, persisted = ledger.execute("SELECT state,cancellation FROM runs WHERE run_id=?",
                                                 (run_id,)).fetchone()
            cancellation = json.loads(persisted)
            self.assertEqual(state, "finished")
            self.assertEqual((cancellation["stop_state"], cancellation["owned_inputs_state"]), ("stopped", "released"))
            with sqlite3.connect((root / "evidence/evidence.sqlite3").as_uri() + "?mode=ro", uri=True) as evidence:
                original = evidence.execute("SELECT detail FROM operations WHERE native_action_id=? AND ref=?",
                                            (accepted["action_id"], cancellation["evidence_refs"][0])).fetchone()
            self.assertIsNotNone(original)
            receipt = json.loads(original[0])
            self.assertTrue(receipt["detail"]["released"])
            self.assertTrue(receipt["detail"]["stopRequested"])
            report = {"method": "one sample per boundary on the same Rust Mock; no model",
                      "run_id": run_id, "original_action_id": accepted["action_id"],
                      "samples_ms": timing, "exit_status": exit_status, "cancellation": cancellation,
                      "original_receipt": receipt}
            (root / "cold-entry-shutdown.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    async def test_resident_rejects_over_budget_context_before_model_or_action(self):
        root = Path(os.environ.get("GAME_AUTOMATION_ACCEPTANCE_ROOT", DEFAULT_ROOT / "acceptance")) / uuid4().hex
        root.mkdir(parents=True)
        pipe = r"\\.\pipe\dnf-ga-budget-" + uuid4().hex
        url, model_calls = self.enterContext(model_fixtures())
        config = root / "config.toml"
        config.write_text(f"""config_version = "1.0"
[machine]
data_root = {json.dumps(root.as_posix())}
[[targets]]
environment_id = "mock"
pipe = '{pipe}'
expected_driver = "mock"
[model_profiles.tiny]
adapter = "llamacpp_chat"
base_url = "{url}/v1"
model = "fixture"
max_output_tokens = 128
context_tokens = 512
""", encoding="utf-8")
        endpoint = root / "endpoint.json"
        args = [sys.executable, "-B", "-m", "game_automation_framework.bootstrap", "--config", str(config)]
        log = root / "runtime.log"
        with process([os.environ["GAME_AUTOMATION_DRIVER_MOCK"], pipe], root / "driver.log"):
            await asyncio.to_thread(prepare_mock, pipe)
            with process(args, log) as runtime:
                for _ in range(250):
                    if endpoint.exists() or runtime.poll() is not None:
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(endpoint.exists(), log.read_text(encoding="utf-8"))
                async with httpx.AsyncClient(trust_env=False) as http:
                    client = RuntimeClient(endpoint, http)
                    found = await client.call("list_targets", {})
                    target, = (entry["target"] for entry in found["data"]["targets"])
                    submitted = await client.call("start_goal", {
                        "submission_id": "tiny-context", "target": target, "timeout_ms": 5000,
                        "goal_profile": {"name": "town.short_move", "version": "1.0"}, "policy_ref": "tiny",
                        "parameters": {"direction": "right", "duration_ms": 100, "character": "Driver QA",
                                       "town_id": 39, "town_area_id": 0,
                                       "start": {"min_x": -1, "max_x": 1, "min_y": -1, "max_y": 1},
                                       "goal": {"min_x": 9, "max_x": 11, "min_y": -1, "max_y": 1}},
                    })
                    self.assertTrue(submitted["ok"], submitted)
                    run_id = submitted["data"]["run_id"]
                    for _ in range(5):
                        reply = await client.call("get_run", {"run_id": run_id, "wait_timeout_ms": 1000})
                        view = reply["data"]["run"]
                        if view["state"] == "finished":
                            break
                    self.assertEqual(view["state"], "finished", view)
                    self.assertEqual(view["goal_result"]["completion"], "unknown", view)
                    self.assertEqual(view["goal_result"]["termination_reason"], "precondition_failed", view)
                    artifacts = [await client.call("read_artifact", {"reference": ref})
                                 for ref in view["evidence_refs"]]
                    self.assertTrue(any(
                        json.loads(artifact["data"]["data"]).get("details", {}).get("reason")
                        == "CONTEXT_BUDGET_EXCEEDED"
                        for artifact in artifacts if artifact["ok"] and artifact["data"]["eof"]
                    ))
                    self.assertEqual(view["model_call_count"], 0)
                    self.assertFalse(model_calls)
                    position = await client.call("observe", {"target": target, "source": "client",
                                                 "selector": {"kind": "self"}, "fields": ["/position"]})
                    self.assertEqual(position["data"]["fields"]["/position"]["value"], {"x": 0.0, "y": 0.0})

    async def test_restart_traces_original_native_action_without_replaying(self):
        root = Path(os.environ.get("GAME_AUTOMATION_ACCEPTANCE_ROOT", DEFAULT_ROOT / "acceptance")) / uuid4().hex
        root.mkdir(parents=True)
        pipe = r"\\.\pipe\dnf-ga-recovery-" + uuid4().hex
        config = root / "config.toml"
        config.write_text(f"""config_version = "1.0"
[machine]
data_root = {json.dumps(root.as_posix())}
[[targets]]
environment_id = "mock"
pipe = '{pipe}'
expected_driver = "mock"
expected_build = "fixture-v1"
""", encoding="utf-8")
        endpoint = root / "endpoint.json"
        runtime_args = [sys.executable, "-B", "-m", "game_automation_framework.bootstrap", "--config", str(config)]

        async def ready(child, log, previous=None):
            deadline = time.monotonic() + 10
            while child.poll() is None and time.monotonic() < deadline:
                if endpoint.is_file():
                    identity = json.loads(endpoint.read_text(encoding="utf-8"))["runtime_instance_id"]
                    if identity != previous:
                        return identity
                await asyncio.sleep(0.02)
            self.fail(log.read_text(encoding="utf-8"))

        async with httpx.AsyncClient(trust_env=False) as http:
            bridge = RuntimeClient(endpoint, http)

            async def call(name, params):
                reply = await bridge.call(name, params)
                self.assertTrue(reply["ok"], reply)
                return reply["data"]

            with process([os.environ["GAME_AUTOMATION_DRIVER_MOCK"], pipe], root / "driver.log"):
                await asyncio.to_thread(prepare_mock, pipe)
                initial_log = root / "runtime-initial.log"
                with process(runtime_args, initial_log) as initial:
                    initial_id = await ready(initial, initial_log)
                    target, = (item["target"] for item in (await call("list_targets", {}))["targets"])
                    task = {"submission_id": "recover-native-move", "target": target, "timeout_ms": 10000,
                            "behavior": {"name": "town.short_move", "version": "1.0"},
                            "parameters": {"direction": "right", "duration_ms": 1800, "character": "Driver QA",
                                           "town_id": 39, "town_area_id": 0,
                                           "start": {"min_x": -1, "max_x": 1, "min_y": -1, "max_y": 1},
                                           "goal": {"min_x": 175, "max_x": 185, "min_y": -1, "max_y": 1}}}
                    handle = await call("start_behavior", task)
                    run_id = handle["run_id"]
                    trace = None
                    for _ in range(50):
                        view = (await call("get_run", {"run_id": run_id}))["run"]
                        operation = view["active_operation_id"]
                        if operation:
                            trace = await call("get_operation_trace", {"operation_id": operation})
                            accepted = next((row for row in trace["operations"] if row["phase"] == "accepted"), None)
                            if accepted:
                                break
                        await asyncio.sleep(0.01)
                    else:
                        self.fail(f"Native operation did not reach accepted: {trace}")
                    action = accepted["action_id"]
                    # Terminate only the resident Runtime. The native instance and ledger remain alive.
                    initial.kill()
                    await asyncio.to_thread(initial.wait, 10)

                recovery_log = root / "runtime-recovered.log"
                with process(runtime_args, recovery_log) as recovered:
                    await ready(recovered, recovery_log, previous=initial_id)
                    found = await call("lookup_submission", {"submission_id": task["submission_id"]})
                    self.assertEqual(found["run"]["run_id"], run_id)
                    self.assertEqual(found["run"]["state"], "interrupted")
                    self.assertEqual((await call("start_behavior", task))["run_id"], run_id)
                    deadline = time.monotonic() + 9
                    while time.monotonic() < deadline:
                        record = await call("get_run", {"run_id": run_id})
                        self.assertEqual(record["run"]["state"], "interrupted")
                        trace = await call("get_operation_trace", {"operation_id": operation})
                        if any(entry["action_id"] == action and entry["detail"].get("status") == "observed"
                               for entry in trace["operations"]):
                            break
                        await asyncio.sleep(0.05)
                    else:
                        self.fail(f"Original native result failed to recover: {trace}")
                    self.assertEqual({entry["action_id"] for entry in trace["operations"]}, {action})
                    self.assertEqual(sum(entry["phase"] == "bound" for entry in trace["operations"]), 1)
                    (root / "recovered-operation.json").write_text(json.dumps(trace, indent=2), encoding="utf-8")

    async def test_resident_cli_mcp_and_evidence(self):
        root = Path(os.environ["GAME_AUTOMATION_ACCEPTANCE_ROOT"]) if "GAME_AUTOMATION_ACCEPTANCE_ROOT" in os.environ else DEFAULT_ROOT / "acceptance"
        root = root / uuid4().hex
        root.mkdir(parents=True)
        pipe = r"\\.\pipe\dnf-ga-acceptance-" + uuid4().hex
        config = root / "config.toml"
        model_url, model_calls = self.enterContext(model_fixtures())
        server_log = root / "fixture-source.log"
        server_log.write_text("2026-12-08T20:00:00Z INFO [fixture] evidence\n", encoding="utf-8")
        settings = f"""config_version = "1.0"
[machine]
data_root = {json.dumps(root.as_posix())}
[[targets]]
environment_id = "mock"
pipe = '{pipe}'
expected_driver = "mock"
expected_build = "fixture-v1"
[[log_sources]]
source_ref = "fixture-log"
source = "server"
environment_id = "mock"
path = {json.dumps(server_log.as_posix())}
[model_profiles.local]
adapter = "llamacpp_chat"
base_url = "{model_url}/v1"
model = "fixture"
[model_profiles.remote]
adapter = "deepseek_responses"
base_url = "{model_url}"
model = "fixture"
"""
        qwen = os.environ.get("GAME_AUTOMATION_ACCEPTANCE_QWEN_URL")
        if qwen:
            settings += f"""
[model_profiles.qwen]
adapter = "llamacpp_chat"
base_url = {json.dumps(qwen)}
model = {json.dumps(os.environ["GAME_AUTOMATION_ACCEPTANCE_QWEN_MODEL"])}
total_deadline_ms = 15000
max_output_tokens = 512
temperature = 0
"""
        config.write_text(settings, encoding="utf-8")
        endpoint = root / "endpoint.json"
        runtime_args = [sys.executable, "-B", "-m", "game_automation_framework.bootstrap", "--config", str(config)]
        entry_args = [sys.executable, "-B", "-m", "game_automation_framework.entrypoints.cli", "--endpoint-file", str(endpoint)]

        def cli(method, params=None):
            args = [*entry_args, method]
            if params is not None:
                args += ["--request", str(request_file(root, params))]
            reply = subprocess.run(args, capture_output=True, timeout=20, check=True)
            return json.loads(reply.stdout)["data"]

        with process([os.environ["GAME_AUTOMATION_DRIVER_MOCK"], pipe], root / "driver.log"):
            await asyncio.to_thread(prepare_mock, pipe)
            with process(runtime_args, root / "runtime.log") as runtime:
                for _ in range(250):
                    if endpoint.is_file() or runtime.poll() is not None:
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(endpoint.is_file(), (root / "runtime.log").read_text(encoding="utf-8"))
                descriptor = json.loads(endpoint.read_text(encoding="utf-8"))
                target_entry, = (await asyncio.to_thread(cli, "list_targets"))["targets"]
                target = target_entry["target"]
                self.assertEqual(target_entry["source_health"]["logs"],
                                 [{"source_ref": "fixture-log", "source": "server", "state": "available"}])
                case = {"name": "town.short_move", "version": "1.0"}
                move = {
                    "direction": "right", "duration_ms": 100, "character": "Driver QA",
                    "town_id": 39, "town_area_id": 0,
                    "start": {"min_x": -1, "max_x": 1, "min_y": -1, "max_y": 1},
                    "goal": {"min_x": 9, "max_x": 11, "min_y": -1, "max_y": 1},
                }
                task = {"target": target, "timeout_ms": 5000, "test": case,
                        "submission_id": "fixed", "parameters": move}
                run = await asyncio.to_thread(cli, "start_test", task)
                self.assertEqual(run["runtime_instance_id"], descriptor["runtime_instance_id"])
                self.assertEqual((await asyncio.to_thread(cli, "start_test", task))["run_id"], run["run_id"])

                mcp_args = ["-B", "-m", "game_automation_framework.entrypoints.mcp", "--endpoint-file", str(endpoint)]
                server = StdioServerParameters(command=sys.executable, args=mcp_args, env=os.environ.copy())
                with (root / "mcp.log").open("w", encoding="utf-8") as stderr:
                    async with stdio_client(server, errlog=stderr) as (reader, writer):
                        async with ClientSession(reader, writer) as session:
                            await session.initialize()
                            tools = (await session.list_tools()).tools
                            self.assertEqual(set(TOOLS), {tool.name for tool in tools})
                            lookup = await session.call_tool("game_automation_lookup_submission", {"submission_id": "fixed"})
                            self.assertEqual(lookup.structuredContent["data"]["run"]["run_id"], run["run_id"])
                            for _ in range(15):
                                response = await session.call_tool("game_automation_get_run", {"run_id": run["run_id"],
                                                                                 "wait_timeout_ms": 1000})
                                view = response.structuredContent["data"]["run"]
                                if view["state"] in {"finished", "interrupted"}:
                                    break
                            self.assertEqual(view["model_call_count"], 0)
                            self.assertEqual(view["test_result"]["verdict"], "PASS", view)
                            self.assertTrue(view["evidence_refs"])
                            evidence = await session.call_tool("game_automation_read_artifact",
                                                               {"reference": view["evidence_refs"][0]})
                            self.assertTrue(evidence.structuredContent["ok"], evidence)
                            cancelled = await session.call_tool("game_automation_cancel_run", {"run_id": run["run_id"],
                                                                                  "reason": "terminal probe"})
                            self.assertEqual(cancelled.structuredContent["data"]["cancellation"]["stop_state"],
                                             "already_terminal")
                            (root / "fixed-run.json").write_text(json.dumps(view, ensure_ascii=False, indent=2),
                                                                 encoding="utf-8")

                async with httpx.AsyncClient(trust_env=False) as http:
                    async def query(method, params):
                        response = await http.post(descriptor["url"] + "/rpc",
                                                   headers={"Authorization": "Bearer " + descriptor["token"]},
                                                   json={"method": method, "params": params})
                        return response.json()

                    conflict = await query("start_test", {**task, "timeout_ms": 1000})
                    self.assertEqual(conflict["error"]["code"], "IDEMPOTENCY_CONFLICT")
                    capabilities = await query("get_capabilities", {"target": target})
                    self.assertTrue(capabilities["data"]["goal_profiles"])
                    self.assertIn("/position", [field["path"] for field in capabilities["data"]["observation_fields"]])
                    diagnostics = capabilities["data"]["diagnostics"]
                    self.assertEqual(diagnostics["log_sources"], target_entry["source_health"]["logs"])
                    self.assertEqual(diagnostics["limits"]["game_automation_query_logs"]["limit_records"], 200)
                    subset = (await query("get_capabilities", {"target": target, "sections": ["observations"]}))["data"]
                    self.assertIn("observation_fields", subset)
                    self.assertNotIn("diagnostics", subset)
                    observation = await query("observe", {"target": target, "source": "client",
                                              "selector": {"kind": "self"}, "fields": ["actor.position"]})
                    self.assertEqual(observation["data"]["fields"]["actor.position"]["availability"], "known")
                    logs = await query("query_logs", {"scope": {"environment_id": "mock"}, "sources": ["server"]})
                    log_ref = logs["data"]["items"][0]["log_ref"]
                    context = await query("read_log_context", {"log_ref": log_ref})
                    self.assertIn("fixture", context["data"]["items"][0]["text"])

                    async def terminal(run_id):
                        for _ in range(15):
                            result = (await query("get_run", {"run_id": run_id, "wait_timeout_ms": 1000}))["data"]["run"]
                            if result["state"] in {"finished", "interrupted"}:
                                return result
                        self.fail("run did not terminate")

                    reverse_move = {**move, "direction": "left", "start": move["goal"], "goal": move["start"]}
                    policies = [("local", reverse_move, 1), ("remote", move, 1), ("remote", move, 0)]
                    if qwen:
                        policies.append(("qwen", reverse_move, 1))
                    for index, (policy, spec, expected_calls) in enumerate(policies, start=1):
                        goal_run = (await query("start_goal", {"submission_id": f"{policy}-{index}", "target": target,
                                    "goal_profile": case, "parameters": spec, "timeout_ms": 18000,
                                    "policy_ref": policy}))["data"]
                        result = await terminal(goal_run["run_id"])
                        self.assertEqual(result["goal_result"]["completion"], "satisfied", result)
                        self.assertEqual(result["model_call_count"], expected_calls, result)
                        if policy == "qwen":
                            (root / "qwen-goal.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
                    self.assertEqual([call[:2] for call in model_calls],
                                     [("/v1/chat/completions", "town.short_move"),
                                      ("/responses", "town.short_move")])
                    (root / "mock-models.json").write_text(json.dumps(model_calls, indent=2), encoding="utf-8")

                    rerun = {**task, "submission_id": "rerun", "parent_run_id": run["run_id"],
                             "parameters": move if qwen else reverse_move}
                    accepted = (await query("start_test", rerun))["data"]
                    rerun_view = await terminal(accepted["run_id"])
                    self.assertEqual(rerun_view["test_result"]["verdict"], "PASS", rerun_view)
                    artifacts = [(await query("read_artifact", {"reference": ref}))["data"]
                                 for ref in rerun_view["evidence_refs"]]
                    records = [load_json(item["data"]) for item in artifacts if item["eof"]
                               and item["media_type"] == "application/json"]
                    manifest, = [item for item in records if "registration" in item and "request" in item]
                    self.assertEqual(manifest["request"]["parent_run_id"], run["run_id"])
                    self.assertEqual(manifest["provenance"]["config_sha256"], sha256(config.read_bytes()).hexdigest())
                    (root / "rerun-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                                              encoding="utf-8")
                    conflict = await query("start_test", {key: value for key, value in rerun.items()
                                                          if key != "parent_run_id"})
                    self.assertEqual(conflict["error"]["code"], "IDEMPOTENCY_CONFLICT")

                    long_move = {"submission_id": "cancel", "target": target, "behavior": case,
                                 "timeout_ms": 6000,
                                 "parameters": {**(reverse_move if qwen else move), "duration_ms": 1800}}
                    cancelling = (await query("start_behavior", long_move))["data"]
                    op = None
                    for _ in range(50):
                        result = (await query("get_run", {"run_id": cancelling["run_id"]}))["data"]["run"]
                        op = result["active_operation_id"]
                        if op:
                            break
                        await asyncio.sleep(0.01)
                    self.assertIsNotNone(op)
                    cancel_reply = await query("cancel_run", {"run_id": cancelling["run_id"], "reason": "test release"})
                    self.assertTrue(cancel_reply["data"]["cancellation"]["accepted"])
                    await terminal(cancelling["run_id"])
                    cleanup = await query("cancel_run", {"run_id": cancelling["run_id"], "reason": "query cleanup"})
                    self.assertEqual(cleanup["data"]["cancellation"]["owned_inputs_state"], "released", cleanup)
                    trace = await query("get_operation_trace", {"operation_id": op})
                    self.assertEqual(trace["data"]["run_id"], cancelling["run_id"])
                    (root / "cancel-trace.json").write_text(json.dumps(trace, indent=2), encoding="utf-8")

                    samples = []
                    read = {"submission_id": "fixed"}
                    for index in range(105):
                        started = time.perf_counter_ns()
                        self.assertTrue((await query("lookup_submission", read))["ok"])
                        if index >= 5:
                            samples.append((time.perf_counter_ns() - started) / 1e6)
                    (root / "warm-lookup.json").write_text(json.dumps({
                        "boundary": "loopback HTTP request/reply with SQLite lookup; excludes Driver and model",
                        "warmup": 5, "samples_ms": samples, "p50_ms": median(samples),
                        "p95_ms": sorted(samples)[94], "max_ms": max(samples),
                    }, indent=2), encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
