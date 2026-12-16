import pytest
from game_automation_framework.game_packages.dnf.client_versions.s9a5.experiment import differences


def test_compare_preserves_frame_order_and_trailing_changes():
    assert differences([dict(id=14, body="112200")], [dict(id=14, body="1133")]) == [
        dict(id=14, lengths=[3, 2], offsets=[1, 2])]
    with pytest.raises(ValueError):
        differences([], [{}])


def test_static_preview_needs_no_model_and_model_cannot_supply_raw_frames():
    from game_automation_framework.game_packages.dnf.client_versions.s9a5.experiment import choose_preview
    template = {"mode": "push", "frames": [{"slot": 9}]}
    request = {"intent": "refresh", "templates": {"refresh": template}}
    caps = {"target": {"scene": "Town"}}
    assert choose_preview(None, request, caps) == (template, {"template": "refresh", "calls": 0})
    template["frames"][0]["empty"] = True
    with pytest.raises(ValueError):
        choose_preview(None, request, caps)
