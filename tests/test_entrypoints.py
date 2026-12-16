import asyncio
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import subprocess
import sys
from threading import Thread

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from game_automation_framework.config import HOST_SKILL_DIGEST_HEADER
from game_automation_framework.contracts import TOOLS
from game_automation_framework.entrypoints.connection import ConnectionFailure, RuntimeClient


_RESULT = {"contract_version": "1.0", "ok": True, "data": {"targets": []}}
_BUSINESS_ERROR = {
    "contract_version": "1.0", "ok": False,
    "error": {
        "code": "NOT_FOUND", "message": "运行不存在", "details": {},
        "evidence_refs": [], "recovery": "none",
    },
}


@pytest.fixture
def runtime(tmp_path):
    calls = []

    class LoopbackRuntime(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers["Authorization"], payload, self.headers[HOST_SKILL_DIGEST_HEADER]))
            result = _RESULT if payload["method"] == "list_targets" else _BUSINESS_ERROR
            if payload["params"].get("environment_id") == "invalid-result":
                result = {"contract_version": "1.0", "ok": True}
            body = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), LoopbackRuntime) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        path = tmp_path / "endpoint.json"
        path.write_text(json.dumps({
            "url": f"http://127.0.0.1:{server.server_port}",
            "token": "testing-only",
            "runtime_instance_id": "runtime-test",
            "contract_version": "1.0",
        }), encoding="utf-8")
        try:
            yield path, calls
        finally:
            server.shutdown()
            thread.join()


def test_cli_mcp_share_runtime_and_registry(runtime, monkeypatch):
    path, calls = runtime
    monkeypatch.setenv("GAME_AUTOMATION_ENDPOINT_FILE", str(path))
    skill = path.parent / "SKILL.md"
    skill.write_bytes(b"installed fixture")
    declared = {"skill_id": "fixture-skill", "mandatory_ids": ["fixture.rules"]}
    (path.parent / "knowledge.toml").write_text(
        'skill_id = "fixture-skill"\nmandatory_ids = ["fixture.rules"]\n', encoding="utf-8",
    )

    command = [sys.executable, "-B", "-m", "game_automation_framework.entrypoints.cli", "--skill-dir", str(skill.parent)]
    listing = subprocess.run(command + ["list_targets"], capture_output=True, check=True)
    assert json.loads(listing.stdout) == _RESULT
    schema = subprocess.run(command + ["game_automation_get_run", "--schema"], capture_output=True, check=True)
    assert json.loads(schema.stdout) == TOOLS["game_automation_get_run"]["inputSchema"]
    error = subprocess.run(
        command + ["get_run", "--request", "-"],
        input=b'{"run_id":"missing"}', capture_output=True,
    )
    assert error.returncode == 1
    assert json.loads(error.stdout) == _BUSINESS_ERROR

    invalid_response = subprocess.run(
        command + ["list_targets", "--request", "-"],
        input=b'{"environment_id":"invalid-result"}', capture_output=True,
    )
    assert invalid_response.returncode == 3
    assert not invalid_response.stdout

    starts = {"start_behavior": "behavior", "start_test": "test", "start_goal": "goal_profile"}

    def rerun(ref, parent_run_id):
        return {
            "submission_id": "new-submission-" + ref,
            "target": {"environment_id": "test", "client_instance_id": "client"},
            ref: {"name": "registered", "version": "1.0"},
            "timeout_ms": 500, "parameters": {}, "parent_run_id": parent_run_id,
        }

    for name, ref in starts.items():
        for parent_run_id, exit_code in (("previous-run", 1), (42, 2)):
            result = subprocess.run(
                command + [name, "--request", "-"],
                input=json.dumps(rerun(ref, parent_run_id)).encode(), capture_output=True,
            )
            assert result.returncode == exit_code

    async def run_mcp():
        params = StdioServerParameters(
            command=sys.executable,
            env={key: os.environ[key] for key in ("PYTHONPATH", "TEMP", "TMP", "TMPDIR") if key in os.environ},
            args=["-B", "-m", "game_automation_framework.entrypoints.mcp", "--endpoint-file", str(path),
                  "--skill-dir", str(skill.parent)],
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            listing = await session.list_tools()
            assert len(listing.tools) == len(TOOLS) == 13
            assert {
                tool.name: tool.inputSchema for tool in listing.tools
            } == {name: value["inputSchema"] for name, value in TOOLS.items()}
            result = await session.call_tool("game_automation_list_targets", {})
            assert result.structuredContent == _RESULT
            assert json.loads(result.content[0].text) == _RESULT
            invalid = await session.call_tool("game_automation_list_targets", {"unknown": 1})
            assert invalid.isError
            result = await session.call_tool("game_automation_get_run", {"run_id": "missing"})
            assert not result.isError
            assert result.structuredContent == _BUSINESS_ERROR
            invalid_response = await session.call_tool("game_automation_list_targets", {"environment_id": "invalid-result"})
            assert invalid_response.isError
            assert invalid_response.structuredContent is None
            for name, ref in starts.items():
                result = await session.call_tool("game_automation_" + name, rerun(ref, "previous-run"))
                assert result.structuredContent == _BUSINESS_ERROR
                invalid = await session.call_tool("game_automation_" + name, rerun(ref, 42))
                assert invalid.isError

    asyncio.run(run_mcp())
    assert len(calls) == 12
    assert calls[:6] == calls[6:]
    assert calls[0] == ("/rpc", "Bearer testing-only", {"method": "list_targets", "params": {}}, None)
    assert calls[1][2]["params"]["wait_timeout_ms"] == 0
    assert [call[2] for call in calls[3:6]] == [
        {"method": name, "params": {**rerun(ref, "previous-run"), "skill_knowledge": declared}}
        for name, ref in starts.items()
    ]
    assert [call[3] for call in calls[:6]] == [None] * 3 + [sha256(skill.read_bytes()).hexdigest()] * 3


@pytest.mark.parametrize("url", ["http://example.invalid:443", 42])
def test_connection_refuses_invalid_endpoint_before_http(tmp_path, url):
    endpoint = tmp_path / "endpoint.json"
    endpoint.write_text(json.dumps({
        "url": url,
        "token": "testing-only",
        "contract_version": "1.0",
    }), encoding="utf-8")

    async def run():
        def mock(request):
            pytest.fail("descriptor validation must reject endpoint before sending HTTP")

        async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as http:
            await RuntimeClient(endpoint, http).call("list_targets", {})

    with pytest.raises(ConnectionFailure):
        asyncio.run(run())


def test_mcp_discovery_reports_read_write_and_external_model_hints():
    from mcp.shared.memory import create_connected_server_and_client_session

    from game_automation_framework.entrypoints.mcp import make_server

    class DiscoveryOnly:
        async def call(self, name, arguments):
            pytest.fail("tools/list must not call the Runtime")

    async def list_tools():
        server = make_server(DiscoveryOnly())
        async with create_connected_server_and_client_session(server) as session:
            return (await session.list_tools()).tools

    tools = {tool.name: tool.annotations for tool in asyncio.run(list_tools())}
    assert tools.keys() == TOOLS.keys()
    writes = {"game_automation_start_behavior", "game_automation_start_test", "game_automation_start_goal", "game_automation_cancel_run"}
    assert {name for name, hint in tools.items() if hint.readOnlyHint is False} == writes
    assert {name for name, hint in tools.items() if hint.readOnlyHint is True} == tools.keys() - writes
    assert {name for name, hint in tools.items() if hint.destructiveHint is True} == writes
    assert {name for name, hint in tools.items() if hint.openWorldHint is True} == {"game_automation_start_goal"}


@pytest.mark.parametrize("body", [
    b'{"contract_version":"1.0","ok":true}',
    b'{"contract_version":"1.0","ok":false}',
    b'{"contract_version":"1.0","ok":true,"data":null}',
    b'{"contract_version":"1.0","ok":true,"error":{}}',
    b'{"contract_version":"1.0","ok":false,"data":{}}',
    json.dumps({**_RESULT, "error": _BUSINESS_ERROR["error"]}).encode(),
    json.dumps({**_BUSINESS_ERROR, "data": {}}).encode(),
    b'{"contract_version":"1.0","ok":false,"error":{"code":"NOT_FOUND"}}',
    b'{"contract_version":"2.0","ok":true,"data":{}}',
    b'{"contract_version":"1.0","ok":1,"data":{}}',
    b'{"contract_version":"1.0","ok":false,"ok":true,"data":{}}',
    b'{"contract_version":"1.0","ok":true,"data":{"invalid":NaN}}',
])
def test_connection_rejects_invalid_api_result(tmp_path, body):
    endpoint = tmp_path / "endpoint.json"
    endpoint.write_text(json.dumps({
        "url": "http://127.0.0.1:4242",
        "token": "testing-only",
        "contract_version": "1.0",
    }), encoding="utf-8")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=body),
        )) as http:
            return await RuntimeClient(endpoint, http).call("list_targets", {})

    with pytest.raises(ConnectionFailure, match="提交结果可能未知"):
        asyncio.run(run())


def test_cli_rejects_duplicate_request_fields(tmp_path, capsys):
    from game_automation_framework.entrypoints.cli import main

    request = tmp_path / "request.json"
    request.write_text('{"run_id":"first","run_id":"second"}', encoding="utf-8")
    with pytest.raises(SystemExit) as exit_result:
        main(["get_run", "--request", str(request)])
    assert exit_result.value.code == 2
    output = capsys.readouterr()
    assert not output.out
    assert "duplicate JSON key" in output.err


def test_run_manifest_joins_current_target_and_selected_host_skill(tmp_path):
    from game_automation_framework.bootstrap import ToolService, make_application
    from game_automation_framework.runtime import Registry, Runtime
    from game_automation_framework.runtime.registry import Registration
    from game_automation_framework.runtime.service import action_result

    scope = {"environment_id": "isolated", "client_instance_id": "startup-client"}
    manifests = {}

    class Driver:
        build = "1.2"
        handshake = True
        observe = None

        async def describe(self, target):
            return {"target": target, "context_ref": "session", "driver": "fixture", "build": self.build,
                    "handshake_verified": self.handshake, "actions": [], "observations": []}

    class Evidence:
        def put(self, *, run_id, kind, data):
            if kind == "manifest":
                manifests[run_id] = data
            return f"artifact:{run_id}-{kind}"

        def operation(self, binding, *, run_id, phase, detail):
            return self.put(run_id=run_id, kind=phase, data=detail)

        def __getattr__(self, name):
            return None

    async def execute(ctx, params):
        return action_result(ctx.root_operation_id, "succeeded")

    driver = Driver()
    evidence = Evidence()
    registry = Registry()
    registry.add("behavior", Registration(
        {"name": "fixture", "version": "1", "parameters_schema": {"type": "object"}}, execute,
    ))
    record = {**scope, "source": "verified_startup", "driver": "fixture", "client_build": "1.2",
              "observed_at_utc": "2026-01-01T00:00:00Z", "server_pid": 4321,
              "dll_sha256": "a" * 64, "evidence_sha256": "b" * 64}
    runtime = Runtime(
        database=tmp_path / "runtime.sqlite3", client=driver, evidence=evidence, registry=registry, models={},
        provenance={"config_sha256": "c" * 64, "skill": {"bundled_sha256": "d" * 64, "host_sha256": None}},
        deployment_records={tuple(scope.values()): record},
    )
    app = make_application(ToolService(runtime, driver, evidence), "testing")
    endpoint = tmp_path / "endpoint.json"
    endpoint.write_text(json.dumps({
        "url": "http://127.0.0.1:4242", "token": "testing", "contract_version": "1.0",
    }), encoding="utf-8")
    skill = tmp_path / "SKILL.md"
    skill.write_bytes(b"selected skill")

    async def run():
        await runtime.initialize()
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http:
                selected = RuntimeClient(endpoint, http, skill_dir=tmp_path)
                legacy = RuntimeClient(endpoint, http)

                async def submit(client, target, key):
                    result = await client.call("start_behavior", {
                        "submission_id": key, "target": target, "parameters": {},
                        "timeout_ms": 1000, "behavior": {"name": "fixture", "version": "1"},
                    })
                    assert result["ok"]
                    run_id = result["data"]["run_id"]
                    worker = runtime.tasks.get(run_id)
                    if worker:
                        await worker[0]
                    return manifests[run_id]["provenance"]

                current = await submit(selected, scope, "current")
                assert current["skill"]["host_sha256"] == sha256(b"selected skill").hexdigest()
                assert current["skill"]["host_source"] == "selected_local_skill"
                assert current["skill"]["bundled_sha256"] == "d" * 64
                assert current["deployment"]["source"] == "verified_startup"
                assert current["deployment"]["scope_handshake_verified"]
                assert current["deployment"]["server_pid"] == 4321
                assert str(tmp_path) not in json.dumps(current)

                skill.write_bytes(b"changed skill")
                replay = await submit(selected, scope, "current")
                assert replay == current
                new_selection = await submit(selected, scope, "new-skill")
                assert new_selection["skill"]["host_sha256"] == sha256(b"changed skill").hexdigest()
                replacement = await submit(legacy, {**scope, "client_instance_id": "different"}, "new-client")
                assert replacement["skill"]["host_sha256"] is None
                assert replacement["deployment"]["source"] == "unknown"
                assert replacement["deployment"]["server_pid"] is None
                driver.build = "different"
                stale = await submit(selected, scope, "new-build")
                assert stale["deployment"]["source"] == "unknown"
                assert stale["deployment"]["dll_sha256"] is None
                driver.build = "1.2"
                driver.handshake = False
                unverified = await submit(selected, scope, "unverified")
                assert unverified["deployment"]["source"] == "unknown"
                driver.handshake = True
                record["valid_until_utc"] = "2026-01-02T00:00:00Z"
                expired = await submit(selected, scope, "expired")
                assert expired["deployment"]["source"] == "unknown"
        finally:
            await runtime.close()

    asyncio.run(run())
