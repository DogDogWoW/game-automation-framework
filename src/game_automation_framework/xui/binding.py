"""Identity checks for guarded actions without exposing native node IDs to scenarios."""

from hashlib import sha256


from ..contracts.xui_wire import GUARDED_CLICK_PREFIX


def binding_token(native_id, generation):
    return sha256(f"{generation}:{native_id}".encode()).hexdigest()


def guarded_click_matches(action, expected_binding, generation):
    if not isinstance(action, dict) or set(action) != {"kind", "node"} or action["kind"] != "click":
        return False
    node = action["node"]
    return (isinstance(node, str) and node.startswith(GUARDED_CLICK_PREFIX)
            and binding_token(node[len(GUARDED_CLICK_PREFIX):], generation) == expected_binding)
