"""Match a DNF module contract against the current negotiated Driver instance."""

import re

from jsonschema import Draft202012Validator, validators


_API = {"major": 1, "minor": 2}
_EXTENSION_VERSION = {"major": 1, "minor": 0}
_VERSION = re.compile(r"(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})")
_FIELDS = {"type", "description", "enum", "const", "minimum", "maximum", "minLength",
           "maxLength", "minItems", "maxItems", "minProperties", "maxProperties", "items",
           "additionalProperties", "properties", "required"}
_TYPES = ("string", "boolean", "integer", "number", "object", "array", "null")
_STATUS = ("implemented", "not_implemented", "unsupported", "unknown")
_VALIDATOR = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine("integer", lambda _, value: type(value) is int),
)


def _one(items, field, value):
    matches = [item for item in items if isinstance(item, dict) and item.get(field) == value]
    return matches[0] if len(matches) == 1 else {}


def _matches_version(version, expected):
    return isinstance(version, dict) and all(type(version.get(key)) is int and version[key] == value
                                             for key, value in expected.items())


def has_contract_extension(info, name):
    version = _one(info.get("extensions") or (), "name", name).get("version")
    return _matches_version(version, _EXTENSION_VERSION)


def _schema(rule, depth=0, *, closed=False):
    # Only use Driver's self-contained schema vocabulary. In particular the
    # validator must never resolve an external reference from the wire.
    if depth > 16 or not isinstance(rule, dict) or rule.keys() - _FIELDS:
        return False
    kind = rule.get("type", "object")
    kinds = kind if isinstance(kind, list) else [kind]
    if closed and ("type" not in rule or "object" in kinds and (
            rule.get("additionalProperties") is not False or "properties" not in rule)
            or "array" in kinds and "items" not in rule):
        return False
    return ((kind in _TYPES or isinstance(kind, list) and len(kind) == 2
             and kind.count("null") == 1 and all(name in _TYPES for name in kind))
            and ("properties" not in rule or isinstance(rule["properties"], dict)
                 and all(_schema(child, depth + 1, closed=closed) for child in rule["properties"].values()))
            and ("items" not in rule or _schema(rule["items"], depth + 1, closed=closed))
            and ("additionalProperties" not in rule or type(rule["additionalProperties"]) is bool))


def _input_problem(row, args, options):
    params = row.get("params")
    change = row["type"] == "event" and row.get("delivery", "change") == "change"
    if (not _schema(params, closed=not change) or params.get("type") != "object"
            or not _schema(row.get("result"))):
        return "incompatible_contract"
    if change:
        # Driver change filters allow additional delivered fields, e.g.
        # previousCharacter on scene.character_entered.
        params = {"type": "object", "properties": {**row["result"].get("properties", {}),
                                                     **params.get("properties", {})}}
    elif (not isinstance(params.get("required"), list)
          or any(not isinstance(name, str) or name not in params["properties"] for name in params["required"])
          or row["type"] == "event" and not params["required"]):
        return "incompatible_contract"
    limits = options.get("limits", {})
    if (not isinstance(limits, dict) or any(name not in params["properties"] or not _schema(limit)
                                            for name, limit in limits.items())):
        return "incompatible_contract"
    if args is not None:
        try:
            if not _VALIDATOR(params).is_valid(args):
                return "invalid_arguments"
            if limits and not _VALIDATOR({"properties": limits}).is_valid(args):
                return "restricted"
        except (TypeError, ValueError):
            return "incompatible_contract"
    return None


def _scope_problem(row, args, policy):
    scopes = row.get("scopes", [])
    if not isinstance(scopes, list) or policy not in (None, "explicit"):
        return "incompatible_contract"
    best = 0
    states = set()
    for scope in scopes:
        selector = scope.get("match") if isinstance(scope, dict) else None
        if (not isinstance(selector, dict) or not selector
                or scope.get("implementation") not in _STATUS
                or not isinstance(scope.get("evidence"), str) or not scope["evidence"].strip()
                or any(type(value) not in (str, int, float, bool) for value in selector.values())):
            return "incompatible_contract"
        if args is None or len(selector) < best or not all(
            name in args and args[name] == value and isinstance(args[name], bool) == isinstance(value, bool)
            for name, value in selector.items()
        ):
            continue
        if len(selector) > best:
            best = len(selector)
            states.clear()
        states.add(scope["implementation"])
    if len(states) > 1:
        return "conflicting_scope"
    state = next(iter(states), "unknown" if args is not None and policy == "explicit" else "implemented")
    return None if state == "implemented" else state


def _binding_problem(row, info, scene, checking_args, wait_for):
    binding = row.get("binding")
    if not isinstance(binding, dict):
        return "invalid_binding"
    kind = binding.get("kind")
    action = row["type"] == "action"
    scenes = row.get("scenes", [])
    if not isinstance(scenes, list) or any(not isinstance(name, str) or not name for name in scenes):
        return "invalid_binding"
    capabilities = info.get("capabilities") or ()
    if row["type"] == "query":
        if (binding.get("method") != "extension" or binding.get("name") != "dnf.query"
                or not has_contract_extension(info, binding["name"])):
            return "invalid_binding"
    elif not isinstance(kind, str) or not kind or any(c.isspace() for c in kind):
        return "invalid_binding"
    elif action:
        capability = _one(info.get("actionCapabilities") or (), "kind", kind)
        if (binding.get("method") != "act" or not kind.startswith("dnf.") or len(kind) == 4
                or "act." + kind not in capabilities or not capability
                or capability.get("evidence") != row.get("evidence")):
            return "invalid_binding"
        wire_scenes = capability.get("scenes", [])
        if "sceneSubset" in binding:
            if (binding["sceneSubset"] is not True or not scenes or not isinstance(wire_scenes, list)
                    or any(not isinstance(name, str) for name in wire_scenes)
                    or not set(scenes) < set(wire_scenes)):
                return "invalid_binding"
        elif wire_scenes != scenes:
            return "invalid_binding"
    else:
        capability = _one(info.get("eventCapabilities") or (), "kind", kind)
        delivery = row.get("delivery", "change")
        if (binding.get("method") != "events.subscribe" or "events.subscribe" not in capabilities
                or (info.get("eventKinds") or []).count(kind) != 1 or not capability
                or not row.get("category") or row["category"] != capability.get("category")
                or delivery not in ("change", "sample") or capability.get("delivery", "change") != delivery):
            return "invalid_binding"
    if scenes and (scene is not None or action and checking_args) and scene not in scenes:
        return "restricted"
    if wait_for == "accepted" and "act.waitFor.accepted" not in capabilities:
        return "restricted"
    return None


def _effect_problem(row, reader, args, scene):
    effect = row["effect"]
    mapping = effect.get("args")
    params = reader["params"]
    required = row["params"]["required"]
    if (not isinstance(mapping, dict) or any(source not in required for source in mapping.values())
            or set(params["required"]) - mapping.keys() or mapping.keys() - params["properties"].keys()
            or reader["result"].get("properties", {}).get("complete", {}).get("type") != "boolean"):
        return "incompatible_contract"
    for group in ("identity", "expected", "target"):
        fields = effect.get(group)
        if not isinstance(fields, dict) or group == "target" and not fields:
            return "incompatible_contract"
        for name, path in fields.items():
            if name not in required or not isinstance(path, str) or not path.startswith(("/scope/", "/value/")):
                return "incompatible_contract"
            arg_type = row["params"]["properties"][name].get("type")
            types = set(arg_type if isinstance(arg_type, list) else [arg_type]) - {"null"}
            if group == "identity" and not types & {"string", "integer", "number"}:
                return "incompatible_contract"
            segments = path[1:].split("/")
            if not all(segments):
                return "incompatible_contract"
            output = reader["result"]
            for depth, field in enumerate(segments):
                child = output.get("properties", {}).get(field.replace("~1", "/").replace("~0", "~"))
                if child is None:
                    # Open scope schemas can carry additional identity fields.
                    # The caller still verifies that field in its live sample.
                    if (depth == 1 and len(segments) == 2 and segments[0] == "scope"
                            and output.get("type", "object") == "object"
                            and output.get("additionalProperties") is not False):
                        break
                    return "incompatible_contract"
                output = child
            else:
                read_type = output.get("type")
                if not types.intersection(read_type if isinstance(read_type, list) else [read_type]):
                    return "incompatible_contract"
    scope = effect.get("scope", {})
    if not isinstance(scope, dict):
        return "incompatible_contract"
    if (args is not None or scene is not None) and "scene" in scope and scene != scope["scene"]:
        return "restricted"
    if args is not None:
        query_args = {field: args[source] for field, source in mapping.items()}
        options = reader.get("options", {})
        return (_input_problem(reader, query_args, options)
                or _scope_problem(reader, query_args, options.get("scopePolicy")))
    return None


def index_contracts(rows):
    """Keep duplicates visible and index only the current handshake."""
    entries = {}
    for row in rows:
        if isinstance(row, dict):
            kind, key, version = (row.get(field) for field in ("type", "id", "contractVersion"))
            if all(isinstance(part, str) for part in (kind, key, version)):
                entries.setdefault((kind, key), {}).setdefault(version, []).append(row)
    return entries


def match_contract(catalog, info, kind, key, args=None, version=None, *, scene=None, wait_for=None):
    """Return (original entry, reason). Only calls with args validate a dispatch."""
    if (not isinstance(catalog, dict) or type(catalog.get("schemaVersion")) is not int
            or catalog["schemaVersion"] != 1 or not _matches_version(info.get("apiVersion"), _API)
            or not isinstance(catalog.get("contracts"), list) or kind not in ("query", "action", "event")):
        return None, "incompatible_contract"
    if not has_contract_extension(info, "dnf.contracts"):
        return None, "invalid_binding"
    if args is not None and not isinstance(args, dict):
        return None, "invalid_arguments"
    if scene is not None and args is not None and args.get("scene", scene) != scene:
        return None, "restricted"
    if scene is None and args is not None:
        scene = args.get("scene")
    entries = info.get("_contract_index") if info.get("contracts") is catalog else None
    if entries is None:
        entries = index_contracts(catalog["contracts"])

    def preflight(identity, visited, inputs=None, wait=None):
        rows = entries.get(identity[:2], {}).get(identity[2], ())
        if not rows or identity in visited:
            return "missing_or_cyclic_dependency"
        if len(rows) != 1:
            return "conflicting_contract"
        row = rows[0]
        implementation = row.get("implementation")
        if implementation != "implemented":
            return implementation if implementation in _STATUS else "unknown"
        if row.get("assembly") != "bound":
            return "assembly_failed" if row.get("assembly") == "failed" else "unbound"
        agent_api = row.get("agentApi")
        options = row.get("options", {})
        if (not isinstance(agent_api, list) or "1.2" not in agent_api or not isinstance(options, dict)
                or inputs is not None and not isinstance(inputs, dict)):
            return "incompatible_contract"
        modes = options.get("waitFor", [])
        if not isinstance(modes, list) or any(mode not in ("receipt", "accepted", "effect") for mode in modes):
            return "incompatible_contract"
        if wait not in (None, "receipt") and wait not in modes:
            return "restricted"
        problem = (_binding_problem(row, info, scene, inputs is not None, wait)
                   or _scope_problem(row, inputs, options.get("scopePolicy"))
                   or _input_problem(row, inputs, options))
        if problem:
            return problem
        requires = row.get("requires", [])
        if not isinstance(requires, list):
            return "incompatible_contract"
        dependencies = set()
        for dep in requires:
            if not isinstance(dep, dict) or set(dep) != {"type", "id", "contractVersion"}:
                return "incompatible_contract"
            requirement = dep["type"], dep["id"], dep["contractVersion"]
            if (not all(isinstance(part, str) for part in requirement)
                    or requirement[0] not in ("query", "action", "event") or not _VERSION.fullmatch(requirement[2])
                    or preflight(requirement, visited | {identity})):
                return "missing_or_cyclic_dependency"
            dependencies.add(requirement)
        if "effect" not in row:
            return "incompatible_contract" if "effect" in modes else None
        effect = row["effect"]
        if (identity[0] != "action" or not isinstance(effect, dict)
                or not all(isinstance(effect.get(field), str) for field in ("query", "contractVersion"))):
            return "incompatible_contract"
        reader = ("query", effect["query"], effect["contractVersion"])
        if reader not in dependencies:
            return "missing_or_cyclic_dependency"
        return _effect_problem(row, entries[reader[:2]][reader[2]][0], inputs, scene)

    alternatives = entries.get((kind, key))
    if not alternatives:
        return None, "missing_contract"
    candidates = [v for v in alternatives if _VERSION.fullmatch(v)
                  and (v.startswith("1.") if version is None else v == version)]
    reason = None
    for v in sorted(candidates, key=lambda item: int(item.split(".")[1]), reverse=True):
        problem = preflight((kind, key, v), set(), args, wait_for)
        if problem is None:
            return alternatives[v][0], None
        if reason is None:
            reason = problem
    return None, reason or "incompatible_contract"


def select_contract(catalog, info, kind, key, args=None, version=None, *, scene=None, wait_for=None):
    """Return the original usable entry, or None if the instance cannot use it."""
    return match_contract(catalog, info, kind, key, args, version, scene=scene, wait_for=wait_for)[0]
