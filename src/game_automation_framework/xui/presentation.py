"""Names and labelled scopes derived from the visible XUI instance tree."""

from collections import defaultdict

from .observation import field, known


_CONTAINERS = {"container", "control", "group", "image", "panel", "section", "window"}
_LABEL_ROLES = {"label", "text"}
_STATE = ("effective_visible", "enabled", "checked", "selected", "selected_index",
          "value", "content", "supported_operations")


def _text(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def presented_matches(instances, match, fields=()):
    """Only captured, effectively visible labels can identify a live instance."""
    native = {node["node_ref"]: node for node in instances}
    children = defaultdict(list)
    for ref, node in native.items():
        children[node.get("parent_ref")].append(ref)

    visible = {ref: node["runtime"] for ref, node in native.items()
               if known(node["runtime"], "effective_visible") is True}
    text = {ref: value for ref, runtime in visible.items()
            if (value := _text(known(runtime, "text")))}
    roles = {ref: known(runtime, "role") for ref, runtime in visible.items()}

    def labels(ref):
        if ref in text:
            return [ref]
        return [child for child in children[ref] if roles.get(child) in _LABEL_ROLES and child in text]

    candidates = [
        ref for ref, runtime in visible.items()
        if ("label" not in match or any(text[item] == _text(match["label"]) for item in labels(ref)))
        and all(key not in match or known(runtime, key) == match[key]
                for key in ("role", "checked", "selected", "control_name"))
    ]
    scopes = defaultdict(list)
    if "scope_label" in match:
        # Index candidates by containing scope. Labels inside interactive
        # controls do not name unrelated siblings elsewhere in the window.
        contained = defaultdict(list)
        for ref in candidates:
            ancestor = native[ref].get("parent_ref")
            while ancestor in visible:
                contained[ancestor].append(ref)
                ancestor = native[ancestor].get("parent_ref")
        heading = _text(match["scope_label"])
        for anchor, title in text.items():
            if title != heading:
                continue
            if roles[anchor] == "window":
                container = anchor
            elif roles[anchor] in _LABEL_ROLES:
                container = native[anchor].get("parent_ref")
                while container in visible and roles[container] in _CONTAINERS - {"window"}:
                    if contained[container]:
                        break
                    container = native[container].get("parent_ref")
                else:
                    continue
            else:
                continue
            for ref in contained[container]:
                scopes[ref].append({"label": title, "label_ref": anchor, "container_ref": container})
        candidates = [ref for ref in candidates if scopes[ref]]

    def describe(ref):
        runtime = visible[ref]
        facts = {key: field(runtime, key) for key in _STATE if not fields or key in fields}
        display = labels(ref)
        return {
            "node_ref": ref, "parent_ref": native[ref].get("parent_ref"), "role": roles[ref],
            "label": text[display[0]] if display else None,
            "labels": [{"text": text[item], "node_ref": item} for item in display],
            "binding_generation": native[ref]["binding_generation"], "state": facts,
        }

    results = []
    for ref in candidates:
        total = known(visible[ref], "pagedChildren")
        direct = children[ref]
        results.append({
            **describe(ref), "scopes": scopes[ref], "child_count": total,
            "children_complete": type(total) is int and total == len(direct),
            "children": [describe(child) for child in direct if child in visible],
        })
    return results
