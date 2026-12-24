import asyncio
from dataclasses import replace
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from game_automation_framework.contracts import ApiFault
from game_automation_framework.game_packages.dnf import domain
from game_automation_framework.game_packages.dnf.client_versions.s9a5 import workflows
from game_automation_framework.registry import build_registry


def test_character_and_inventory_restore_require_known_identity_and_visibility():
    assert domain.in_town("town", True)
    assert not domain.in_town("town", 1)
    assert not domain.in_town("dungeon", True)
    assert domain.owns_panel("loaded", "A", "A")
    assert not domain.owns_panel("loaded", None, None)
    assert domain.window_restored((False, None), (False, None))
    assert not domain.window_restored((True, None), (True, None))
    assert not domain.window_restored((True, "A"), (True, "B"))
    assert not domain.window_restored((False, None), (None, None))


@pytest.mark.parametrize("occupancy", ["unknown", "failed", "unsupported", "empty"])
def test_absent_template_does_not_turn_failed_or_unsupported_reads_into_empty(occupancy):
    slot = domain.Slot("bag", 1, occupancy, None)
    assert slot.state == occupancy
    assert slot.readable is (occupancy == "empty")
    assert replace(slot, occupancy="occupied").state == "unknown"


def test_slot_identity_and_stack_count_are_independent_of_template():
    source = domain.Slot("bag", 1, "occupied", 100, "a", 2)
    destination = replace(source, container="equipment", location="weapon")
    assert destination.contains(source)
    for changed in (dict(instance="b"), dict(instance=None), dict(count=3), dict(count=None), dict(count=True)):
        assert not replace(destination, **changed).contains(source)
    assert domain.weapon_ready([None, 100], 100, True)
    assert not domain.weapon_ready([100, 100], 100, True)
    assert domain.swapped([None, 100], (100, None))
    assert not domain.swapped([100, 100], [100, 100])
    assert not domain.swapped([1, None], [None, True])


def test_route_receipts_and_persistence_are_independent():
    assert domain.same_run(7, 7, 3, 3)
    assert not domain.same_run(7, 8, 3, 3)
    assert not domain.same_run(7, 7, 4, 3)
    assert not domain.same_run(None, None, 3, 3)
    assert domain.route_complete((1, 3, 2), [1, 3, 2], [3, 2])
    assert not domain.route_complete((1, 3, 2), [1, 2, 3], [3, 2])
    assert not domain.route_complete((1, 3, 2), [1, 3, 2], [3])
    partial = workflows.ordinary_result({"confirmed": [46, 72], "run": {"id": 7}})
    assert not partial.settled_and_returned()
    observed = workflows.ordinary_result({"confirmed": [46, 72]})
    assert observed.settled_and_returned()
    assert not observed.complete()
    done = replace(observed, cleared=True)
    assert done.complete()
    assert not done.complete(require_reward=True)
    assert not replace(done, reward=True).complete(require_reward=True, require_persistence=True)
    assert replace(done, reward=True, persisted=True).complete(require_reward=True, require_persistence=True)


@pytest.mark.parametrize("fault", [None, "destination", "run"])
def test_s9a5_traverse_correlates_observed_destinations_and_server_run(monkeypatch, fault):
    ctx = SimpleNamespace(save=Mock(), deadline=monotonic() + 2,
                          describe=AsyncMock(return_value={"scene": "dungeon_select"}))
    monkeypatch.setattr(workflows, "semantic_read", AsyncMock(side_effect=[
        {"candidates": [{"dungeonId": 8}]}, {"room": {"visitId": 5}}, {"room": {"visitId": 6}}]))
    for name in ("enter", "room"):
        monkeypatch.setattr(workflows.rooms, name, AsyncMock())
    monkeypatch.setattr(workflows.rooms, "fight", AsyncMock(return_value={"effects": [{}]}))
    destination = 201 if fault != "destination" else 203
    monkeypatch.setattr(workflows.rooms, "move", AsyncMock(return_value={"effects": [{"room": {"mapIndex": destination}}]}))
    first = {"id": 1, "map": 200, "dungeon": 8, "loaded": True, "killed": []}
    last = dict(first, map=201, id=2 if fault == "run" else 1)
    read = AsyncMock(side_effect=[{"run": first}, {"run": first}, {"run": last}, {"run": last},
                                 {"run": dict(last, settled=True, cleared=123), "confirmed": [46]}])
    run = workflows.traverse(ctx, read, (8, [200, 201], ["right"]))
    if fault:
        with pytest.raises(ApiFault, match="Dungeon instance changed|Incomplete dungeon route"):
            asyncio.run(run)
    else:
        assert asyncio.run(run) == {"map_index": 201, "dungeon_id": 8, "visit_id": 6}


def test_learning_fingerprints_include_the_shared_domain_for_both_builds():
    registrations = build_registry(["s9a5"]).entries["goal"]
    for version in ("s9a5",):
        for name in ("ensure_town", "ensure_main", "run_dungeon"):
            entry = registrations[f"{version}.{name}", "1.0"]
            rule = entry.learning
            assert any(fn.__module__ == domain.__name__ for fn in rule.dependencies)
            assert rule.fingerprint(entry.execute) != replace(rule, dependencies=()).fingerprint(entry.execute)
