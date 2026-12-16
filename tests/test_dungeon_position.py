from types import SimpleNamespace

import pytest

from game_automation_framework.game_packages.dnf.scenarios import dungeon_position


SCOPE = {"scene": "dungeon", "character": "QA", "dungeonId": 3, "runId": 61, "mapIndex": 76126}


@pytest.fixture
def native_move():
    action = SimpleNamespace(
        submitted_at=10.0, accepted_cursor=41,
        receipt={"actionId": "move-1", "status": "observed", "detail": {
            "heldMs": 80, "released": True, "releaseInterrupted": False,
            "movement_observation": {"stopSource": dungeon_position.NATIVE_DUNGEON_STOP,
                                     "stableAfterRelease": True, "after": {"x": 4.2, "y": 8},
                                     "dungeonNativeStop": {"confirmationTickMs": 2**32 - 1}},
        }},
    )
    event = {"kind": dungeon_position.DUNGEON_POSITION_AFTER_STOP, "eventSeq": 43, "data": {
        **SCOPE, "source": dungeon_position.NATIVE_DUNGEON_STOP, "actionId": "move-1",
        "position": {"x": 4, "y": 8}, "stopTickMs": 2**32 - 1, "sampleTickMs": 0, "settled": True,
    }}
    return action, event


def test_next_dungeon_update_confirms_fresh_position_through_tick_wrap(monkeypatch, native_move):
    monkeypatch.setattr(dungeon_position, "perf_counter", lambda: 10.1)
    assert dungeon_position.position_after_stop(*native_move, SCOPE) == ((4, 8), pytest.approx(10.579))


@pytest.mark.parametrize("changes", [
    {"actionId": "old"}, {"sampleTickMs": 2**32 - 1}, {"stopTickMs": 0}, {"sampleTickMs": 2**32 - 2},
    {"character": "Other"}, {"runId": 62}, {"mapIndex": 76124}, {"scene": "town"},
    {"settled": False}, {"position": {"x": 7, "y": 8}},
])
def test_unrelated_or_unstable_push_requires_independent_read(monkeypatch, native_move, changes):
    monkeypatch.setattr(dungeon_position, "perf_counter", lambda: 10.1)
    action, event = native_move
    event["data"].update(changes)
    assert dungeon_position.position_after_stop(action, event, SCOPE) is None


def test_delayed_dungeon_position_push_can_no_longer_prove_freshness(monkeypatch, native_move):
    monkeypatch.setattr(dungeon_position, "perf_counter", lambda: 10.6)
    assert dungeon_position.position_after_stop(*native_move, SCOPE) is None
