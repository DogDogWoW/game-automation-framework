"""Stable model JSON. Do not change the canonical audit serialization."""
from copy import deepcopy
from hashlib import sha256

from ..contracts import dump_json


def _layer(key):
    if key in ("dnf.domain", "dnf.verification.strategy", "dnf.shared.overview", "dnf.world.shared.basics"):
        return 1
    if key.startswith("dnf.profile."):
        return 2
    return 3 if key.startswith(("dnf.shared.", "dnf.topic.", "dnf.world.")) else 4


def ordered(refs):
    remaining = {r["knowledge_id"]: r for r in refs}
    if len(remaining) != len(refs):
        raise ValueError("Duplicate knowledge ID")
    def layer(key):
        if remaining[key].get("audience") == "client" and key.startswith("dnf.world.") and _layer(key) == 3:
            return 2
        return _layer(key)

    level = 1
    while remaining:
        ready = (k for k, v in remaining.items() if not remaining.keys() & set(v.get("depends_on", ())))
        key = min(ready, key=lambda k: (layer(k), k), default=None)
        if key is None:
            raise ValueError("Cyclic knowledge")
        level = max(level, layer(key))
        yield level, remaining.pop(key)


def build_context(system, payload, *, cache=None):
    layers = [""] * 6
    layers[0] = system
    fields = dict(payload)
    if "knowledge_references" in fields:
        layers[1] = '{"knowledge_references":['
        for index, (layer, item) in enumerate(ordered(fields.pop("knowledge_references"))):
            # The cache belongs to the authenticated session, never a global prefix or a task.
            key = item["knowledge_id"]
            if cache is not None and layer <= 3:
                if key not in cache or item != cache[key][0]:
                    cache[key] = (deepcopy(item), dump_json(item))
                text = cache[key][1]
            else:
                text = dump_json(item)
            layers[layer] += ("," if index else "") + text
        layers[4] += "]"
        separator = ","
    else:
        layers[4] = "{"
        separator = ""
    fixed = ("behavior_catalog", "query_catalog", "goal", "constraints")
    for key in (*fixed, *sorted(fields.keys() - set(fixed))):
        if key in fields:
            layers[4 if key in fixed else 5] += separator + dump_json(key) + ":" + dump_json(fields[key])
            separator = ","
    layers[5] += "}"
    prefix, diagnostics = sha256(), {}
    for index, text in enumerate(layers):
        raw = text.encode()
        prefix.update(raw)
        diagnostics[f"L{index}"] = dict(bytes=len(raw), prefix_sha256=prefix.hexdigest())
    return "".join(layers[1:]), diagnostics


def client_context(system, refs, *, goal, constraints, observed, fields, token_budget=65536):
    """Emit only reviewed client excerpts and explicit tri-state observations."""
    public = []
    for ref in refs:
        if ref.get("audience") != "client":
            raise ValueError("Expected approved client guidance")
        public.append({key: ref[key] for key in ("knowledge_id", "revision", "content", "audience")})
    state = {key: value if type(value := (observed or {}).get(key)) is bool else None for key in fields}
    body, layers = build_context(system, dict(knowledge_references=public, goal=goal, constraints=constraints,
                                              mode="review" if observed is None else "analyze", observations=state))
    if len(body.encode()) + len(system.encode()) > token_budget:
        raise ValueError("Client review exceeds conservative input budget")
    return body, layers
