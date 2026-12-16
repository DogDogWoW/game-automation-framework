from time import perf_counter

from .town import MAX_IDLE_SAMPLE_AGE_MS, xy


DUNGEON_POSITION_AFTER_STOP = "actor.dungeon_position_after_stop"
NATIVE_DUNGEON_STOP = "client_dungeon_motion_update"


def position_after_stop(action, event, scope):
    """Validate a later native position independently of the move outcome."""
    receipt = action.receipt
    detail = receipt["detail"]
    motion = detail.get("movement_observation") or {}
    stop = motion.get("dungeonNativeStop", {})
    cursor = action.accepted_cursor
    if (receipt.get("status") != "observed" or motion.get("stopSource") != NATIVE_DUNGEON_STOP
            or motion.get("stableAfterRelease") is not True or detail.get("released") is not True
            or detail.get("releaseInterrupted") is not False or not isinstance(stop, dict)
            or type(cursor) is not int or not isinstance(event, dict)):
        return None
    seq, data = event.get("eventSeq"), event.get("data")
    if (event.get("kind") != DUNGEON_POSITION_AFTER_STOP or type(seq) is not int or seq <= cursor
            or not isinstance(data, dict) or data.get("actionId") != receipt["actionId"]
            or data.get("source") != NATIVE_DUNGEON_STOP or data.get("settled") is not True
            or any(type(data.get(key)) is not type(value) or data.get(key) != value for key, value in scope.items())):
        return None
    stop_tick, sample_tick = stop.get("confirmationTickMs"), data.get("sampleTickMs")
    if (not all(type(tick) is int and 0 <= tick < 2**32 for tick in (stop_tick, sample_tick))
            or data.get("stopTickMs") != stop_tick or not 0 < (sample_tick - stop_tick) % 2**32 < 2**31):
        return None
    point, prior = xy(data.get("position")), xy(motion.get("after"))
    held_ms = detail.get("heldMs")
    if (point is None or prior is None or any(abs(a - b) > 1 for a, b in zip(point, prior))
            or type(held_ms) is not int or held_ms <= 0):
        return None
    # The later sample was taken after release. The hold starts after
    # submission and is rounded down in the native receipt.
    earliest_release = action.submitted_at + (held_ms - 1) / 1000
    valid_until = earliest_release + MAX_IDLE_SAMPLE_AGE_MS / 1000
    return (point, valid_until) if earliest_release <= perf_counter() < valid_until else None
