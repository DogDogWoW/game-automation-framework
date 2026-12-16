from pathlib import Path
from types import SimpleNamespace

from game_automation_framework.game_packages.dnf.client_versions.s9a5 import development as adapter


def test_s9a5_resource_trace_is_opt_in_and_cache_remains_available(tmp_path):
    session = SimpleNamespace(cfg={"resources": "full", "cache": True}, home=tmp_path)
    env = adapter.resources(session)
    assert "DNF_RESOURCE_TRACE" not in env
    assert env["DNF_RESOURCE_PROFILE"] == "full"
    assert env["DNF_RESOURCE_CACHE"] == str(tmp_path / "shared/resource-cache" / adapter.ADAPTER.version)

    session.cfg["resource_trace"] = True
    assert adapter.resources(session)["DNF_RESOURCE_TRACE"] == "1"


def test_s9a5_resource_trace_requires_boolean_true(tmp_path):
    session = SimpleNamespace(cfg={"resource_trace": "true"}, home=Path(tmp_path))
    assert "DNF_RESOURCE_TRACE" not in adapter.resources(session)
