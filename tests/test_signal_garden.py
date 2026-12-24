import asyncio
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from game_automation_framework.adapters.loopback_tcp import create_backend
from game_automation_framework.adapters.driver import component_scope
from game_automation_framework.config import read_settings
from game_automation_framework.contracts import ApiFault
from game_automation_framework.game_packages.signal_garden import (
    COMPLETE_FIELD, LAMPS_FIELD, OBSERVATION_FIELDS, SET_LAMP_ENTRY, check_goal, set_lamp,
)


def test_standalone_template_matches_signal_garden_release():
    settings = read_settings(Path(__file__).resolve().parents[1] / "config/signal-garden.example.toml")
    target, = settings.targets
    version = "2.0.0"
    info = {"driver": "signal_garden", "build": version,
            "identity": {"gameId": "signal_garden", "gameVersion": version, "driverId": "signal_garden",
                         "driverVersion": version, "backendId": "loopback-tcp", "backendVersion": version}}
    assert target["expected_driver"] == info["driver"] and target["expected_build"] == version
    scope = component_scope(target, {"apiVersion": {"major": 1, "minor": 2}}, info)
    assert scope["game_version"] == scope["driver_version"] == scope["backend_version"] == version


def test_signal_garden_assembly_does_not_load_xui():
    code = dedent("""
        import sys

        from game_automation_framework.adapters.loopback_tcp import create_backend
        from game_automation_framework.bootstrap import ToolService
        from game_automation_framework.game_packages import signal_garden
        from game_automation_framework.registry import build_registry
        from game_automation_framework.runtime.planner import plan_goal

        registry = build_registry(packages=[(signal_garden, ["signal_garden"])])
        assert not registry.planning_observations and not registry.observation_formats
        create_backend([{"environment_id": "garden", "endpoint": "127.0.0.1:43210"}], None, xui_enabled=False)
        assert not any(name == "game_automation_framework.xui" or name.startswith("game_automation_framework.xui.")
                       for name in sys.modules)
    """)
    subprocess.run([sys.executable, "-c", code], check=True)


def sample(ref, *, amber=False, blue=False, green=False, complete=None):
    return ({"values": {"/scene": "garden", LAMPS_FIELD: {"amber": amber, "blue": blue, "green": green},
                        COMPLETE_FIELD: all((amber, blue, green)) if complete is None else complete},
             "context_ref": "garden-instance", "_received_perf_counter": 1.0}, ref)


@pytest.mark.parametrize("state_changed, status", [(False, "unknown"), (True, "succeeded")])
def test_lamp_action_requires_independent_state_readback(state_changed, status):
    ctx = SimpleNamespace(
        context_ref="garden-instance", root_operation_id="run",
        scene_state=AsyncMock(side_effect=[sample("before"), sample("after", amber=state_changed)]),
        native_action=AsyncMock(return_value=SimpleNamespace(
            receipt={"status": "observed", "detail": {"transport": "direct"}}, evidence_ref="receipt")),
    )

    result = asyncio.run(set_lamp(ctx, {"lamp": "amber", "lit": True}))

    ctx.native_action.assert_awaited_once_with({"kind": "signal_garden.set_lamp", "lamp": "amber", "lit": True},
                                             registration=SET_LAMP_ENTRY, sample_valid_until=2.0)
    assert ctx.scene_state.await_count == 2
    assert ctx.scene_state.await_args.args == (OBSERVATION_FIELDS,)
    assert result["status"] == status
    assert result["evidence_refs"] == ["receipt", "after"]
    assert ("client_observed" in result["confirmed_stages"]) is state_changed


def test_complete_flag_alone_cannot_prove_completion():
    ctx = SimpleNamespace(context_ref="garden-instance", scene_state=AsyncMock(return_value=sample("read", complete=True)))
    with pytest.raises(ApiFault) as error:
        asyncio.run(check_goal(ctx, {}, []))
    assert error.value.code == "EVIDENCE_GAP"


@pytest.mark.parametrize("endpoint", ["192.0.2.1:9999", "localhost:9999", "127.0.0.1:0", "127.0.0.1:65536"])
def test_loopback_backend_rejects_unsupported_endpoints(endpoint):
    with pytest.raises(ApiFault) as error:
        create_backend([{"endpoint": endpoint}], None)
    assert error.value.code == "INVALID_ARGUMENT"
