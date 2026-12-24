"""Player-facing reading of the channel chooser and the independent native directory."""

from collections import Counter
from dataclasses import replace

from game_automation_framework.xui.plugin import requires_scope

from . import business, windows


DIRECTORY = "channels"
NATIVE_VIEW = "channel_view"
CHANNEL = "/details/channel"
FIELDS = ("enabled", "checked", "selected", "selected_index")


def display_value(row, key):
    fact = row.get("state", {}).get(key, {})
    return fact.get("value") if fact.get("status") == "known" else None


def channel_key(row):
    group, channel = row.get("serverGroupId"), row.get("channelId")
    return (group, channel) if type(group) is int and type(channel) is int else None


def channel_status(facts, directory, native, notice):
    report = directory.get("reportedDirectory") or {}
    server_group = report.get("serverGroupId")
    full_directory = directory.get("catalogueReady") is True and type(server_group) is int
    directory_rows = directory.get("channels", []) if full_directory else report.get("channels", [])
    advertised = {(server_group, row["channelId"]): row for row in directory_rows
                  if type(server_group) is int and type(row.get("channelId")) is int}
    connected = channel_key(facts["connected"] or {})
    visible = {}
    areas = facts["areas"]
    matches = native.get("areaRecords", [])
    display_counts = Counter(area["label"] for area in areas)
    native_counts = Counter(" ".join(area["label"].split()) for area in matches)
    for area in areas:
        area["visible"] = True
        area["channels"] = None
    areas_by_label = {area["label"]: area for area in areas if display_counts[area["label"]] == 1}
    for native_area in matches:
        label = " ".join(native_area["label"].split())
        area = areas_by_label.get(label)
        if area is None or native_counts[label] != 1 or area["checked"] != native_area["selected"]:
            continue
        area["channels"] = native_area["rows"]
        for row in area["channels"]:
            if (key := channel_key(row)) is not None:
                visible.setdefault(key, []).append(area)
    lists = facts["displayed_lists"]
    visible_list = lists[0] if len(lists) == 1 else {}
    selected_rows = visible_list.get("channel_entries", [])
    selected_by_key = {key: row for row in selected_rows if (key := channel_key(row)) is not None}
    checked_slots = [row for row in visible_list.get("rows", []) if row["checked"] is True]
    selected = [key for key in selected_by_key if key[1] == visible_list.get("selected_channel_id")]
    chooser = {key: row for row in native.get("chooserChannels", []) if (key := channel_key(row)) is not None}
    covered = set(native.get("coveredTabs", [])) == {0, 1, 2, 3}
    result = []
    for group, number in sorted(advertised.keys() | chooser.keys() | visible.keys() | selected_by_key.keys()
                                | ({connected} if connected is not None else set())):
        key = group, number
        rows = visible.get(key, [])
        area = rows[0] if len(rows) == 1 else None
        if area is None and key in selected_by_key:
            area = areas_by_label.get(facts["selected_area"])
        current_area = area is not None and area["checked"] is True and area["label"] == facts["selected_area"]
        shown_in_model = key in chooser or bool(rows) or key in selected_by_key
        published = "unknown"
        if key in advertised:
            published = "published" if full_directory or report.get("latest") is True else "previously_reported"
        elif full_directory and group == server_group:
            published = "not_published"
        row = chooser.get(key) or advertised.get(key) or selected_by_key.get(key) or {}
        result.append({
            "server_group_id": group, "channel_id": number, "channel_type": row.get("channelType"),
            "tab_index": chooser.get(key, {}).get("tabIndex"), "area": area["label"] if area is not None else None,
            "server": {"publication": published, "listening": None},
            "client": {"listed_in_chooser": True if shown_in_model else False if covered else None,
                       "area_visible": True if area is not None else False if covered and not shown_in_model else None,
                       "area_enabled": area["enabled"] if area is not None else None,
                       "row_enabled": checked_slots[0]["enabled"] if selected == [key] and len(checked_slots) == 1 else None,
                       "connected": key == connected if connected is not None else None},
            "admission": {"status": "blocked" if notice is not None and current_area else
                          "connected" if key == connected else "unknown",
                          "source": "client_requirement_notice" if notice is not None and current_area else
                          "client_current_connection" if key == connected else None,
                          "notice": notice if current_area else None},
        })
    return result


async def presented(ctx, match, snapshot_ref=None):
    observation, _ = await ctx.observe_xui({"kind": "xui", "id": ctx.target_description["xui_scopes"]["channel_selection"], "match": match},
                                           view="presentation", snapshot_ref=snapshot_ref, fields=FIELDS,
                                           max_items=200)
    return observation


async def inspect(ctx, p):
    character = p["character"]
    before = await business.sample(ctx, ("town",), character, (CHANNEL,))
    connected = before["values"].get(CHANNEL)
    before_window = await windows.hud_view(ctx, "channel_selection")
    directory = await business.semantic_read(ctx, DIRECTORY)
    native_after, notice = {}, None
    facts = {"character": character, "connected": connected,
             "directory": {"ready": directory.get("catalogueReady"), "entries": directory.get("channels", []),
                           "reported": directory.get("reportedDirectory")},
             "window": {"open": before_window["open"]}, "tabs": [], "areas": [], "selected_area": None,
             "displayed_lists": []}
    if before_window["open"]:
        has_native_rows = NATIVE_VIEW in ctx.target_description.get("semantic_reads", ())
        native_before = await business.semantic_read(ctx, NATIVE_VIEW) if has_native_rows else None
        window_snapshot = await presented(ctx, {"role": "window"})
        ref = window_snapshot["snapshot_ref"]
        roots = window_snapshot["document"]["matches"]
        business.require(len(roots) == 1, "The current channel chooser is not uniquely visible")
        root = roots[0]
        facts["snapshot_ref"] = ref
        facts["window"]["title"] = root["label"]
        facts["coverage"] = window_snapshot["coverage"]
        facts["areas"] = [
            {"label": row["label"], "details": [label["text"] for label in row["labels"][1:]],
             "checked": display_value(row, "checked"), "enabled": display_value(row, "enabled")}
            for row in root["children"] if row["role"] == "checkbox" and row["label"] is not None
        ]
        active = [area for area in facts["areas"] if area["checked"] is True]
        tabs = await presented(ctx, {"role": "tab_list"}, ref)
        facts["tabs"] = [
            {"label": tab["label"], "selected": display_value(tab, "selected")}
            for group in tabs["document"]["matches"] for tab in group["children"] if tab["role"] == "tab"
        ]
        if len(active) == 1:
            title = active[0]["label"]
            facts["selected_area"] = title
            lists = await presented(ctx, {"role": "radio_group", "scope_label": title}, ref)
            facts["displayed_lists"] = [
                {"title": title, "row_slots": group["child_count"], "row_slots_complete": group["children_complete"],
                 "labelled_rows": sum(row["label"] is not None for row in group["children"]),
                 "selected_index": display_value(group, "selected_index"),
                 "rows": [{"label": row["label"], "checked": display_value(row, "checked"),
                           "enabled": display_value(row, "enabled")} for row in group["children"]]}
                for group in lists["document"]["matches"]
            ]
            if len(facts["displayed_lists"]) == 1:
                notices = await presented(ctx, {"role": "text", "control_name": "txt_noti"}, ref)
                prefix = f"若要移动至{title}频道"
                requirements = {item["label"] for item in notices["document"]["matches"]
                                if item["label"] and item["label"].startswith(prefix) and "需完成" in item["label"]}
                if len(requirements) == 1:
                    notice = requirements.pop()
            facts["selected_area_admission"] = {"status": "blocked" if notice else "unknown", "notice": notice}
        if has_native_rows:
            native_after = await business.semantic_read(ctx, NATIVE_VIEW)
            business.require(native_after == native_before, "The native channel selection changed while reading")
            facts["active_tab_index"] = native_after.get("tabIndex")
            if len(facts["displayed_lists"]) == 1 and native_after.get("rowsReady") is True:
                group = facts["displayed_lists"][0]
                group["channel_entries"] = native_after["rows"]
                group["selected_channel_id"] = native_after.get("selectedChannelId")
    facts["channel_coverage"] = {"chooser_tabs": native_after.get("coveredTabs", []),
                                 "directory_complete": facts["directory"]["ready"] is True}
    facts["channels"] = channel_status(facts, directory, native_after, notice)
    after_window = await windows.hud_view(ctx, "channel_selection")
    after = await business.sample(ctx, ("town",), character, (CHANNEL,), before=False)
    business.require(before_window == after_window and connected == after["values"].get(CHANNEL)
                     and (directory.get("current") is None or directory["current"] == connected),
                     "The channel connection or window changed during observation")
    return business.done(ctx, "channel_selection", dispatched=False, **facts)


def register(registry):
    entry = business.behavior(
        "channel.inspect", "整理当前频道、可见区域和按显示标题定位的频道列表",
        inspect, business.OWNER, actions=(), required_reads=(DIRECTORY, windows.DIRECTORY), paths=(),
    )
    registry.add("behavior", replace(entry, read_only=True, target_predicate=requires_scope("channel_selection")))
