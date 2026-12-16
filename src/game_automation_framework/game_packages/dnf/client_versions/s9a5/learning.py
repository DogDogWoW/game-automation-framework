"""S9A5 evidence policies attached to registrations, never supplied by the model."""
from dataclasses import replace

from game_automation_framework.runtime.registry import LearningContract

from ... import domain
from . import inventory, quests, workflows


def ordinary(data):
    return workflows.ordinary_result(data["verification_read"][-1]).settled_and_returned()


def story(data):
    last = data["verification_read"][-1]
    return (last.get("quest") == [1, 1, 1] and last.get("next_quest") == [1, 0, 0]
            and last.get("controls", {}).get("next_task") and last["controls"].get("return_town")
            and {31, 34, 46} <= set(last.get("confirmed", [])))


def actor(data):
    last = data["town_readback"][-1]
    return last.keys() == {"scene", "matched"} and domain.in_town(**last)


def swap(row):
    a, b = row["before"], row["after"]
    if row["rune"]:
        return b[1] == a[0] and b[2] == a[2] + (1 if a[0] is None else -1)
    return domain.swapped(a, b) and a[2] == b[2]


def main_pair(data):
    row, = data["pair_readback"]
    return row["group"] == "main" and swap(row)


def restored(data):
    first, last = data["pair_readback"]
    return (first["group"] == last["group"] != "main" and swap(first) and swap(last)
            and first["after"][1:] == last["before"][1:] and first["before"][1:] == last["after"][1:]
            and (first["rune"] or first["before"] == last["after"]))


def accepted(data):
    first, last = data["verification_read"][0], data["verification_read"][-1]
    return (first.get("quest") == [0, 0, 0] and last.get("quest") == [1, 0, 0]
            and last.get("sent", []).count(31) == 1 and 31 in last.get("confirmed", []))


def independent_pair(data):
    if not main_pair(data):
        return False
    pair, = data["pair_readback"]
    p = data["manifest"][0]["request"]["parameters"]
    slots = [p["bag_slot"], inventory.PARTS["main"].split().index(p["worn_slot"])]
    rows = data["verification_read"]
    if len(rows) < 2 or any(r.get("slots") != slots for r in rows):
        return False
    first, last = rows[0]["pair"], rows[-1]["pair"]
    return (len(first) == 2 and first != last and first[::-1] == last
            and all(x is None or len(x) == 4 and x[3] == 1 for x in first)
            and [x[2] if x else None for x in first] == list(pair["before"][:2]) == [p["bag_item_id"], p["worn_item_id"]]
            and [x[2] if x else None for x in last] == list(pair["after"][:2]))


def register(registry):
    def attach(name, summary, checks, stages, evidence, verify, *dependencies):
        key = "s9a5." + name, "1.0"
        items = registry.entries["goal"]
        items[key] = replace(items[key], learning=LearningContract(
            summary, checks, tuple(stages.split()), (evidence,), verify, dependencies=dependencies))

    attach("accept_quest", "接取前核对角色与未接状态，单次发送后核对成功回执和同角色持久化进度。",
           {"accept_sent": True, "accepted": True}, "town accept verified", "verification_read", accepted,
           workflows.accept, workflows.town)
    attach("ensure_main", "穿脱前核对角色与两个物品，交换后独立复读背包格及穿戴栏。目标已满足时跳过提交。",
           {}, "", "pair_readback", main_pair, domain.swapped)
    attach("verify_wearables", "特殊装备交换后反向恢复，符文按总量和镶嵌位核对。",
           {"swapped": True, "restored": True}, "swap restore", "pair_readback", restored, domain.swapped, inventory.wear)
    attach("ensure_town", "选角后核对城镇场景和角色身份，再执行依赖城镇的操作。",
           {"actor": True}, "town", "town_readback", actor, domain.in_town, quests.town_actor)
    attach("run_dungeon", "100003221 进入结算阶段 10 后等待翻牌层结束，复核同一访问再按一次 I84。核对 C46、C72 和战局清除。",
           {'actor': True, 'rooms': 9, 'transitions': 8, 'settled': True, 'returned': True},
           "entry settlement reward town", "verification_read", ordinary, domain.route_complete, quests.town_actor)
    attach("progress_mainline", "3169 从任务书发送 C31，无需 NPC 在场。西海岸快速到选图口。领取后仅经明确授权接取 3170。剧情结算显示开始下个任务和返回城镇即停止，空格会进入下一任务。",
           {'accept_sent': True, 'accepted': True, 'fast_travel': True, 'return_town': True, 'next_task': True, 'next_accepted': True, 'movie_102': True, 'movie_103': True, 'settled': True, 'claimed': True, 'completed': True, 'rooms': 6, 'transitions': 5},
           "accept gate_arrival movie_102 movie_103 claim post_claim", "verification_read", story,
           domain.route_complete, quests.town_actor)
