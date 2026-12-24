
"""Verify an installed Framework project on Mock or Signal Garden."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from game_automation_framework.contracts import ApiFault
from game_automation_framework.distribution.environment import lockfile
from game_automation_framework.distribution.installer import run_json
from game_automation_framework.distribution.services import ENDPOINT, STATE, driver_file, running
from game_automation_framework.entrypoints.connection import ConnectionFailure, RuntimeClient
from game_automation_framework.knowledge import HttpKnowledgeProvider, package_inventory


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


async def runtime_call(client, method, request):
    result = await client.call(method, request)
    if not result["ok"]:
        raise ValueError(f"Runtime {method} failed ({result['error']['code']})")
    return result["data"]


async def run_task(client, target, kind, name, parameters):
    field = "behavior" if kind == "behavior" else "goal_profile"
    handle = await runtime_call(client, f"start_{kind}", {
        "submission_id": uuid4().hex,
        "target": target,
        field: {"name": name, "version": "1.0"},
        "parameters": parameters,
        "timeout_ms": 5000,
    })
    for _ in range(10):
        result = await runtime_call(client, "get_run", {"run_id": handle["run_id"], "wait_timeout_ms": 1000})
        run = result["run"]
        if run["state"] in {"finished", "interrupted"}:
            break
    require(run["state"] == "finished", f"{name} did not finish")
    require(run["model_call_count"] == 0, f"{name} called a model in a fixed workflow")
    return run


async def verify_mock(client, target, data):
    pid = running()["driver"]["pid"]
    prefix = [driver_file(data, "tools"), "--pid", str(pid)]

    def native(operation, payload=None):
        return run_json([*prefix, operation, *([json.dumps(payload, ensure_ascii=True)] if payload is not None else [])])

    def biz(operation, contract, params, *flags):
        return run_json([*prefix, "biz", operation, contract, json.dumps(params, ensure_ascii=True),
                         "--contract-version", "1.0", *flags])

    info = native("info")
    require(info["driver"] == "mock" and info["build"] == "fixture-v1", "Expected the project's Mock process")
    require(native("ping")["instanceId"] == target["client_instance_id"], "Mock instance identity differs")
    name = "Release Test"
    contract_dir = prefix[0].parent / "mock-contracts"
    selection = biz("act", "fixture.select_character", {"name": name}, "--contracts", contract_dir)
    require(selection["phase"] == "observed", "Mock fixture character selection was not observed")
    receipt = selection["receipt"]
    state = native("state.read", {"paths": ["/scene", "/character"]})["values"]
    require(receipt["status"] == "observed" and state["/scene"] == "town" and state["/character"] == name,
            "Mock character selection has no independent readback")
    panel = {"role": "window", "name": "背包", "visible": True}

    def read_panel(opened):
        require(len(native("ui.find", panel)) == int(opened), "Mock inventory UI readback differs")
        result = biz("query", "ui.panel_state", {"panel": "inventory"})
        require(result["scope"]["character"] == name and result["scope"]["scene"] == "town"
                and result["value"]["open"] is opened, "Mock inventory contract readback differs")

    read_panel(False)
    for opened in (True, False):
        run = await run_task(client, target, "behavior", "ui.set_panel_open", {"panel": "inventory", "open": opened})
        action = run["action_result"]
        require(action["status"] == "succeeded", "Mock inventory action did not succeed")
        require(any(effect["kind"] == "ui_panel" and effect["open"] is opened for effect in action["effects"]),
                "Mock inventory action receipt does not match the request")
        require(any(type(effect.get("event_seq")) is int and effect["event_seq"] > 0
                    for effect in action["effects"] if effect["kind"] == "ui_panel"),
                "Mock inventory action did not report its panel event")
        read_panel(opened)


async def verify_garden(client, target):
    async def read_lamps(lamps):
        fields = ["/details/lamps", "/details/complete"]
        observation = await runtime_call(client, "observe", {
            "target": target, "source": "client", "selector": {"kind": "scene"}, "fields": fields,
        })
        actual = observation["fields"]
        require(actual[fields[0]]["value"] == lamps, "Signal Garden lamp readback differs")
        require(actual[fields[1]]["value"] is all(lamps.values()), "Signal Garden completion readback differs")

    await read_lamps({"amber": False, "blue": False, "green": False})
    run = await run_task(client, target, "behavior", "signal_garden.set_lamp", {"lamp": "amber", "lit": True})
    action = run["action_result"]
    require(action["status"] == "succeeded" and "client_observed" in action["confirmed_stages"],
            "Signal Garden lamp action has no observed receipt")
    await read_lamps({"amber": True, "blue": False, "green": False})
    run = await run_task(client, target, "goal", "signal_garden.complete", {})
    require(run["goal_result"]["completion"] == "satisfied", "Signal Garden goal was not satisfied")
    await read_lamps({"amber": True, "blue": True, "green": True})


async def verify_knowledge(data, identity):
    connection = json.loads((STATE / "knowledge.json").read_text(encoding="utf-8"))
    url, token = connection["url"], connection["token"]
    endpoint = urlsplit(url)
    require(endpoint.scheme == "http" and endpoint.hostname == "127.0.0.1" and endpoint.port is not None
            and endpoint.username is None and not endpoint.query and not endpoint.fragment
            and endpoint.path in {"", "/"}, "Expected project-owned loopback Knowledge service")
    key = "GAME_AUTOMATION_ACCEPTANCE_KNOWLEDGE_TOKEN"
    os.environ[key] = token
    provider = HttpKnowledgeProvider({
        "base_url": url, "token_env": key, "project_id": "local", "token_budget": 6000, "timeout_ms": 5000,
    })
    os.environ.pop(key)
    try:
        response = await provider.client.get("/api/v1/packages", headers={"Authorization": f"Bearer {token}"})
        response.raise_for_status()
        expected = {(item["id"], item["version"]) for item in data["components"]["content"]["assets"]}
        installed = {(item["id"], item["version"]) for item in package_inventory(response.json())["items"]
                     if item["active"]}
        require(expected and expected <= installed, "Knowledge did not activate the locked packages")

        required = ("driver.protocol.agent_api", "framework.runtime.lifecycle")
        if data["profile"] == "signal-garden":
            scope = identity
            required += ("signal_garden.rules.lamps",)
        else:
            # Mock has no real game build. Probe the published S9A5 knowledge separately.
            scope = {"game_id": "dnf", "game_version": "S9A5", "driver_id": "s9a5",
                     "protocol_version": identity["protocol_version"]}
            required += ("driver.interfaces.dnf.character", "dnf.s9a5.inventory")
        deadline = monotonic() + 20
        search = await provider._request("POST", "/api/v1/knowledge/search", {
            "project_id": "local", "query": required[-1], "scope": scope,
        }, deadline=deadline)
        require(required[-1] in {item["knowledge_id"] for item in search["items"]}, "Knowledge search missed its scope")
        context = await provider.start(task_id=uuid4().hex, scope=scope, deadline=deadline)
        try:
            refs = await context.expand(query=required[-1], mandatory=required, deadline=deadline)
            require(set(required) <= {item["knowledge_id"] for item in refs}, "Required Knowledge context is incomplete")
            await context.usage(uuid4().hex, {"input_tokens": 12, "output_tokens": 3}, deadline=deadline)
            bundle = await provider._request("GET", f"{context.route}/bundle?revision={context.revision}",
                                             deadline=deadline)
            require(bundle["token_usage"].get("actual") == 15, "Knowledge usage was not recorded")
            missing = "acceptance.fixture.missing"
            try:
                await context.expand(query=missing, mandatory=[missing], deadline=deadline)
            except ApiFault as error:
                blocked = error.details.get("activation", {}).get("unresolved", [])
                require(error.code == "SOURCE_UNAVAILABLE"
                        and any(row["knowledge_id"] == missing for row in blocked),
                        "Unexpected response for absent mandatory Knowledge")
            else:
                raise ValueError("Missing mandatory Knowledge was accepted")
        finally:
            await context.close()
    finally:
        await provider.close()


async def verify(with_knowledge):
    data = lockfile()
    profile = data["profile"]
    require(profile in {"mock", "signal-garden"}, "Acceptance requires a Mock or Signal Garden project")
    async with httpx.AsyncClient(trust_env=False) as http:
        client = RuntimeClient(ENDPOINT, http)
        discovered = (await runtime_call(client, "list_targets", {}))["targets"]
        require(len(discovered) == 1 and discovered[0]["target"]["environment_id"] == profile,
                "Runtime did not discover exactly one project target")
        target = discovered[0]["target"]
        capabilities = await runtime_call(client, "get_capabilities", {"target": target, "sections": ["limits"]})
        identity = capabilities["component_identity"]
        require(capabilities["target"] == target and identity["protocol_version"] == "1.2.0",
                "Unexpected target or Agent API")
        if profile == "mock":
            await verify_mock(client, target, data)
        else:
            version = data["components"]["driver"]["version"]
            require(capabilities["build"] == version and identity["game_id"] == identity["driver_id"] == "signal_garden"
                    and identity["backend_id"] == "loopback-tcp"
                    and identity["game_version"] == identity["driver_version"] == identity["backend_version"] == version,
                    "Signal Garden identity differs from the locked Driver")
            await verify_garden(client, target)
    if with_knowledge:
        await verify_knowledge(data, identity)
    return {"profile": profile, "runtime": "passed", "knowledge": "passed" if with_knowledge else "skipped"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--knowledge", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(verify(args.knowledge))))
    except (ApiFault, ConnectionFailure, OSError, ValueError, KeyError, httpx.HTTPError,
            subprocess.SubprocessError) as error:
        parser.exit(1, f"Acceptance failed ({type(error).__name__}): {error}\n")


if __name__ == "__main__":
    main()
