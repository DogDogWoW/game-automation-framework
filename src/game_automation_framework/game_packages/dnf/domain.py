"""DNF decisions over adapter observations. No actions, layouts or inferred defaults."""

from dataclasses import dataclass


def in_town(scene, matched):
    return scene == "town" and matched is True


def owns_panel(status, current, expected):
    return status == "loaded" and bool(expected) and current == expected


def window_restored(initial, current):
    opened, ref = initial
    return (type(opened) is bool and current[0] is opened
            and (ref is not None and current[1] == ref if opened else current[1] is None))


@dataclass(frozen=True)
class Slot:
    container: str
    location: str | int
    occupancy: str
    template: int | None
    instance: int | str | None = None
    count: int | None = None

    @property
    def state(self):
        if self.occupancy in ("failed", "unsupported"):
            return self.occupancy
        if self.count is not None and (type(self.count) is not int or self.count < 0):
            return "unknown"
        if self.occupancy == "empty":
            if self.template is None and self.instance is None and not self.count:
                return "empty"
        elif self.occupancy == "occupied" and type(self.template) is int and self.template > 0:
            return "occupied"
        return "unknown"

    @property
    def readable(self):
        return self.state in ("empty", "occupied")

    def contains(self, other):
        """A missing instance or quantity must not confirm a previously observed value."""
        return (self.readable and other.readable and self.template == other.template
                and (other.instance is None or self.instance == other.instance)
                and (other.count is None or self.count == other.count))


def weapon_ready(ids, template, equipped):
    """An ambiguous pair never authorizes a write or a successful no-op."""
    return (type(equipped) is bool and type(template) is int and template > 0
            and len(ids) == 2 and ids.count(template) == 1
            and type(ids[int(equipped)]) is int and ids[int(equipped)] == template)


def swapped(before, after):
    """Compare the two measured endpoints. Extra state stays with the version adapter."""
    if len(before) < 2 or len(after) < 2:
        return False
    left, right = before[:2]
    return (left != right and all(v is None or type(v) is int and v > 0
                                 for v in (*before[:2], *after[:2]))
            and tuple(after[:2]) == (right, left))


def same_run(expected, current, dungeon, expected_dungeon):
    return (type(expected) is int and expected > 0 and type(current) is int and current == expected
            and type(dungeon) is int and dungeon > 0 and type(expected_dungeon) is int and dungeon == expected_dungeon)


def route_complete(expected, visited, destinations):
    return (bool(expected) and tuple(visited) == tuple(expected)
            and tuple(destinations) == tuple(expected[1:]))


@dataclass(frozen=True)
class DungeonResult:
    settled: bool
    returned: bool
    cleared: bool | None = None
    reward: bool | None = None
    persisted: bool | None = None

    def settled_and_returned(self):
        return self.settled is True and self.returned is True

    def complete(self, *, require_reward=False, require_persistence=False):
        return (self.cleared is True and self.settled_and_returned()
                and (not require_reward or self.reward is True)
                and (not require_persistence or self.persisted is True))
