import json

from game_automation_framework.runtime.context_builder import build_context


def test_prefix_scope_revision_and_dependency_order():
    def ref(key, deps=()):
        return dict(knowledge_id=key, revision=1, content="摘要", depends_on=list(deps))
    cache = {}
    refs = [ref("dnf.topic.s9a5.equipment", ["dnf.shared.equipment"]), ref("dnf.profile.s9a5"),
            ref("dnf.domain"), ref("dnf.shared.equipment")]
    payload = dict(knowledge_references=refs, facts=[1, 2], goal={"name": "wear"})
    data, base = build_context("system", payload, cache=cache)
    parsed = json.loads(data)
    assert parsed["facts"] == [1, 2]
    assert parsed["knowledge_references"] == [refs[i] for i in (2, 1, 3, 0)]
    assert build_context("system", dict(payload, knowledge_references=refs[::-1])) == (data, base)
    _, changed = build_context("system", dict(payload, facts=[2, 1]), cache=cache)
    assert base["L4"] == changed["L4"] and base["L5"] != changed["L5"]
    _, other = build_context("system", dict(payload, goal={"name": "remove"}))
    assert base["L3"] == other["L3"] and base["L4"] != other["L4"]
    refs[0]["revision"] += 1
    assert build_context("system", payload, cache=cache)[1]["L3"] != base["L3"]
    payload["knowledge_references"] = []
    assert json.loads(build_context("system", payload, cache=cache)[0]) == payload
