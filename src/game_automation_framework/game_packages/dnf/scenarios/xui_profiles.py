"""Decision profiles for inventory navigation and ranking complete lists."""

from game_automation_framework.xui.observation import DecisionProfile, binding, known

INVENTORY_PROFILE = "inventory-tab-navigation"
LIST_PROFILE = "complete-list-ranking"
PET_BEHAVIOR = "ui.select_pet_tab"


def inventory_presentation(target):
    return target.get("version_properties", {}).get("inventory_presentation", {})


def active_inventory_scope(rows, parent, window_label):
    groups = [(ancestor, runtime) for ref, ancestor, runtime in rows if ref == parent]
    if len(groups) != 1 or known(groups[0][1], "role") != "tab_list":
        return False
    windows = [runtime for ref, _, runtime in rows if ref == groups[0][0]]
    return (len(windows) == 1 and known(windows[0], "role") == "window"
            and known(windows[0], "text") == window_label and known(windows[0], "effective_visible") is True)


def actionable(runtime, *, guarded_scope, pet_label):
    operations = known(runtime, "supported_operations")
    visible = known(runtime, "effective_visible")
    enabled = known(runtime, "enabled")
    guarded_scope = guarded_scope and known(runtime, "guarded_active_scope") is True
    return (known(runtime, "role") == "tab" and pet_label is not None and known(runtime, "text") == pet_label
            and known(runtime, "selected") is False and binding(runtime) is not None
            and isinstance(operations, list) and "select" in operations
            and (visible is True or visible is None and guarded_scope)
            and (enabled is True or enabled is None and guarded_scope))


def annotate_inventory(rows, matches, targets, context, unknown, labels, *, allow_actions):
    modes = [known(runtime, "text") for _, _, runtime in matches if known(runtime, "selected") is True]
    context["current_mode"] = modes[0] if len(modes) == 1 else None
    if not matches:
        unknown.append("tab_state")
    pet_label = labels.get("pet_tab")
    if not allow_actions or pet_label is None:
        return
    pets = [(parent, runtime, target) for (_, parent, runtime), target in zip(matches, targets, strict=True)
            if known(runtime, "role") == "tab" and known(runtime, "text") == pet_label]
    if len(pets) != 1:
        return
    parent, runtime, target = pets[0]
    if "ambiguous_identity" in target["constraints"]:
        return
    if actionable(runtime, guarded_scope=active_inventory_scope(rows, parent, labels.get("window")),
                  pet_label=pet_label):
        target["operations"].append(PET_BEHAVIOR)
        if any(known(runtime, key) is None for key in ("effective_visible", "enabled")):
            target["constraints"].append("requires_active_inventory_guard")


def candidates_complete(coverage):
    # A complete tree of controls does not establish that every row was captured.
    return coverage.get("candidates_complete") is True


PROFILES = {
    INVENTORY_PROFILE: DecisionProfile(
        goal="切换到背包宠物页并读回选中状态", scope="inventory", roles=("tab",),
        fields=("role", "text", "selected", "effective_visible", "enabled", "supported_operations"),
        incomplete_fields=("candidate_scope",), presentation_key="inventory_presentation",
        annotate=annotate_inventory,
    ),
    LIST_PROFILE: DecisionProfile(
        goal="比较完整范围内的候选项", scope="list_candidates", roles=("list", "row", "list_item"),
        fields=("role", "text", "content"), incomplete_fields=("total_count", "remaining_pages"),
        coverage_complete=candidates_complete,
    ),
}
