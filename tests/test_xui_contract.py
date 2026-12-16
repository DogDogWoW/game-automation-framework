import json
from pathlib import Path

import pytest

from game_automation_framework.config import read_settings
from game_automation_framework.xui.definition import parse_definition
from game_automation_framework.xui.snapshot import bind_snapshot
from game_automation_framework.contracts import ApiFault, validate, validate_request


ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "src/game_automation_framework/contracts"
TARGET = {"environment_id": "isolated", "client_instance_id": "sample"}


def test_xui_schema_examples_and_content_evidence():
    schema = json.loads((ASSETS / "xui-filled-1.0.schema.json").read_bytes())
    scope = "ui/example.xui"
    definition = parse_definition(scope, b'<ROOT><CNButton ID="STR:button"/></ROOT>')
    nodes = [
        {"node": {"id": "window", "role": "window"}, "class": "ROOT", "generation": 1},
        {"node": {"id": "button", "role": "button"}, "class": "CNButton", "generation": 1,
         "localId": "button", "parent": "window"},
    ]
    sample = bind_snapshot(definition, {"nodes": nodes, "consistency": "best_effort"},
                           client_epoch="fixture", scope=scope)
    validate(schema, sample)
    runtime = sample["root"]["children"][0]["runtime"]
    runtime["content"] = {"value": "", "status": "known", "source": "runtime"}
    validate(schema, sample)
    runtime["content"] = {"label": "出售"}
    validate(schema, sample)
    runtime["content"] = {"value": 0, "status": "invalid"}
    with pytest.raises(ApiFault):
        validate(schema, sample)


def test_xui_observe_is_additive_to_existing_selector_contract():
    legacy = {"target": TARGET, "source": "client", "selector": {"kind": "self"}}
    assert validate_request("game_automation_observe", {**legacy, "fields": ["/scene"]})["max_items"] == 200
    with pytest.raises(ApiFault):
        validate_request("game_automation_observe", legacy)
    xui = {**legacy, "selector": {"kind": "xui", "id": "ui/inventory/sample.xui", "view": "full"}}
    assert validate_request("game_automation_observe", xui)["selector"]["view"] == "full"
    match = {"label": "宠物", "role": "tab"}
    assert validate_request("game_automation_observe", {**xui, "selector": {
        **xui["selector"], "view": "presentation", "match": match}})["selector"]["match"] == match
    for invalid in ({**xui, "source": "server"}, {**xui, "cursor": "orphan"},
                    {**xui, "selector": {**xui["selector"], "match": match}},
                    {**xui, "selector": {"kind": "xui"}}):
        with pytest.raises(ApiFault):
            validate_request("game_automation_observe", invalid)


def test_xui_source_is_target_local_configuration(tmp_path):
    path = tmp_path / "runtime.toml"
    config = r'''config_version = "1.0"
[[targets]]
environment_id = "isolated"
pipe = '\\.\pipe\isolated'
expected_driver = "fixture"
'''
    source = tmp_path / "layouts.zip"
    path.write_text(config + f"xui_source = '{source.as_posix()}'\n", encoding="utf-8")
    assert read_settings(path).targets[0]["xui_source"] == source.as_posix()
    path.write_text(config + "xui_source = 'relative.zip'\n", encoding="utf-8")
    with pytest.raises(ApiFault) as fault:
        read_settings(path)
    assert fault.value.code == "INVALID_ARGUMENT"
