from dataclasses import asdict
import re

import pytest

from game_automation_framework.game_packages.dnf.client_versions import create_version, version_module
from game_automation_framework.game_packages.dnf.client_versions.s9a5 import CLIENT_BUILD
from game_automation_framework.contracts import ApiFault
from game_automation_framework.runtime.registry import Registration, Registry


EXTENSIONS = [{"name": name, "version": {"major": 1, "minor": 0}} for name in ("dnf.contracts", "dnf.query")]


@pytest.fixture
def handshake_fixtures():
    return {
        "complete": {"driver": "mock", "build": "fixture-v1", "extensions": EXTENSIONS, "capabilities": ["ui.find", "act.set_panel_open"]},
        "partial": {"driver": "mock", "build": "fixture-v1", "extensions": EXTENSIONS, "capabilities": ["ui.find"]},
        "mismatch": {"driver": "mock", "build": "fixture-v2", "extensions": EXTENSIONS, "capabilities": ["ui.find"]},
    }


def test_factory_builds_separate_session_bindings(handshake_fixtures):
    config = {"expected_driver": "mock", "expected_build": "fixture-v1"}
    left, right = (create_version(config, handshake_fixtures[fixture]) for fixture in ("complete", "partial"))
    assert left is not right and left.reads is not right.reads
    assert set(asdict(left)["xui_scopes"]) == {"inventory"}
    # UI discovery by itself cannot prove ownership or the state of a closed panel.
    assert "ui" in left.contract_modules
    for fixture in ("complete", "partial"):
        version = create_version(config, {**handshake_fixtures[fixture],
                                          "contracts": {"schemaVersion": 1, "contracts": []}})
        assert "inventory_state" not in version.reads
        assert "set_panel_open" not in version.contract_actions


def test_factory_rejects_mismatched_or_unknown_pair(handshake_fixtures):
    config = {"expected_driver": "mock", "expected_build": "fixture-v1"}
    with pytest.raises(ApiFault, match="build") as mismatch:
        create_version(config, handshake_fixtures["mismatch"])
    assert mismatch.value.code == "VERSION_MISMATCH"
    with pytest.raises(ApiFault) as unknown:
        version_module("unavailable-fixture-driver")
    assert unknown.value.code == "UNSUPPORTED_CAPABILITY"


def test_s9a5_factory_accepts_the_lifecycle_driver_without_gameplay_bindings():
    config = {"expected_driver": "s9a5"}
    info = {"driver": "s9a5", "build": CLIENT_BUILD,
            "extensions": EXTENSIONS, "capabilities": ["act.close", "state.client_window.ready"]}
    version = create_version(config, info)
    assert version.reads == {}
    assert version.xui_scopes == {}
    ready = "/details/client_window/ready"
    assert ready in version.state_fields and ready in version.sampled_fields
    assert ready not in create_version(config, {**info, "capabilities": []}).state_fields
    assert "/scene" not in version.sampled_fields
    assert "/details/character_roster_ready" not in version.state_fields
    native = create_version(config, {**info, "capabilities": [
        "state.native_scene", "state.dungeon_entry", "state.cinematic", "state.logged_popups",
        "state.position", "state.map_index", "state.last_skill", "state.combat_action_state",
        "state.last_monster_death",
    ]})
    assert {"/scene", "/details/character_roster_ready"} <= native.sampled_fields
    log_fields = {
        "/details/dungeon_entry", "/details/cinematic", "/details/logged_popups", "/details/last_skill",
        "/details/last_monster_death",
    }
    assert log_fields <= native.state_fields and not log_fields & native.sampled_fields
    assert not log_fields & version.state_fields
    coordinates = {"/position", "/position/x", "/position/y"}
    assert coordinates <= native.state_fields and coordinates <= native.sampled_fields
    assert "/details/map_index" in native.state_fields
    assert "/details/combat_action_state" in native.state_fields
    with pytest.raises(ApiFault, match=re.escape(CLIENT_BUILD)):
        create_version(config, {**info, "build": "fixture-incompatible"})


def test_s9a5_factory_ignores_retired_read_extensions():
    config = {"expected_driver": "s9a5"}
    names = ("character_roster", "action_binding", "skill_bar", "warehouse")
    info = {"driver": "s9a5", "build": CLIENT_BUILD, "capabilities": ["panel.read", "panels.read"],
            "extensions": EXTENSIONS + [{"name": f"s9a5.{name}"} for name in names]}
    assert not create_version(config, info).reads


@pytest.mark.parametrize("missing", ["dnf.contracts", "dnf.query"])
def test_dnf_factory_requires_both_current_extensions(missing):
    info = {"driver": "s9a5", "build": CLIENT_BUILD,
            "extensions": [row for row in EXTENSIONS if row["name"] != missing]}
    with pytest.raises(ApiFault) as error:
        create_version({"expected_driver": "s9a5"}, info)
    assert error.value.details["missing_extensions"] == [missing]


@pytest.mark.parametrize(("extra", "dependencies", "message"), [
    ({"parameters_schema": {"type": "invalid"}}, (), "registration schema"),
    ({}, (("missing", "1.0"),), "behavior dependencies"),
    ({"completion_contract": {}}, (), "completion contract"),
    ({}, (), "completion check"),
])
def test_composition_validation_rejects_invalid_registration(extra, dependencies, message):
    registry = Registry()
    registry.add("goal", Registration({
        "name": "fixture.goal", "version": "1.0", "parameters_schema": {"type": "object"},
        "completion_contract": {"contract_id": "fixture.goal", "version": "1.0"}, **extra,
    }, lambda *_: None, allowed_behaviors=dependencies))
    with pytest.raises(ValueError, match=message):
        registry.validate()
