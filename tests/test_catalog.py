"""Recommendation rules for independently released components."""
import base64
from copy import deepcopy
from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import sys

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
PLUGIN = "a" * 64
HOST_BINARY = "b" * 64
PACKAGE = "c" * 64


@pytest.fixture
def integration(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = spec_from_file_location("catalog_integration_under_test", SCRIPTS / "integration.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.delenv("READ_ONLY_REPORT", raising=False)
    monkeypatch.delenv("READ_ONLY_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("READ_ONLY_HOST_SHA256", raising=False)
    return module


@pytest.fixture
def group():
    return {
        "driver": {
            "version": "1.0.0",
            "provides": {"agent_api": ["1.0", "1.1", "1.2"], "driver_api": "1.1"},
            "adapters": ["mock", "signal-garden", "s9a5"],
            "assets": [{"id": "s9a5", "name": "driver-s9a5-windows-x64.zip", "sha256": PACKAGE}],
        },
        "framework": {"version": "0.1.0", "provides": {"framework_api": "1.0"}},
        "knowledge": {"version": "1.3.0", "provides": {"knowledge_api": "v1", "knowledge_schema": "1.0"}},
        "content": {"version": "knowledge-2026.12.16.1", "provides": {"knowledge_schema": "1.0"}},
    }


@pytest.fixture
def attest(integration, monkeypatch):
    from attestation import CHECKS, HOST, sign

    ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    private = ed25519.Ed25519PrivateKey.generate()
    raw_public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setenv("READ_ONLY_PUBLIC_KEY", base64.b64encode(raw_public).decode("ascii"))
    monkeypatch.setenv("READ_ONLY_HOST_SHA256", HOST_BINARY)

    def make(*, plugin=PLUGIN, package=PACKAGE, framework="0.1.0"):
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return sign({
            "schema_version": "1.0", "game_version": "S9A5", "platform": "windows-x64",
            "host": HOST, "agent_api": "1.2", "driver_api": "1.1", "plugin_sha256": plugin,
            "host_sha256": HOST_BINARY, "asset_sha256": package, "tool_version": "1.0.0",
            "driver_version": "1.0.0", "framework_version": framework,
            "verified_at": now, "checks": dict.fromkeys(CHECKS, True),
        }, private)

    return make


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_single_component_candidates_and_combined_candidate_are_unique(integration, group):
    changed = deepcopy(group)
    changed["driver"]["version"] = "1.0.1"
    changed["content"]["version"] = "knowledge-2026.12.16.2"
    separate = list(integration.candidates(group, changed))
    assert separate == [{**group, "driver": changed["driver"]},
                        {**group, "content": changed["content"]}, changed]
    assert len({integration.fingerprint(candidate) for candidate in separate}) == 3
    assert list(integration.candidates(group, separate[0])) == [separate[0]]
    assert list(integration.candidates(group, group)) == []
    assert list(integration.candidates({}, changed)) == [changed]


@pytest.mark.parametrize(("component", "protocol", "invalid"), [
    ("driver", "agent_api", ["1.0", "1.1"]),
    ("driver", "driver_api", "2.0"),
    ("framework", "framework_api", "2.0"),
    ("knowledge", "knowledge_api", "v2"),
    ("content", "knowledge_schema", "2.0"),
])
def test_incompatible_protocols_are_filtered_before_install(
    integration, group, tmp_path, monkeypatch, capsys, component, protocol, invalid
):
    assert integration.compatible(group)
    group[component]["provides"][protocol] = invalid
    assert not integration.compatible(group)
    monkeypatch.setattr(integration, "newest", lambda kind, *_: group[kind])

    def blocked(*args, **kwargs):
        pytest.fail("incompatible components reached download or installation")

    monkeypatch.setattr(integration, "materialize", blocked)
    monkeypatch.setattr(sys, "argv", ["integration.py", "--catalog", str(tmp_path)])
    integration.main()
    assert "Incompatible public contracts" in capsys.readouterr().out
    assert not (tmp_path / "index.json").exists()


def test_missing_attestation_updates_mock_but_preserves_s9a5_and_prior_versions(
    integration, group, tmp_path, monkeypatch, attest
):
    monkeypatch.setenv("READ_ONLY_REPORT", json.dumps(attest()))
    proof = integration.report_for(group, PLUGIN, tmp_path)
    integration.record(tmp_path, group, PLUGIN, proof, "test-baseline")
    old = load(tmp_path / "index.json")
    previous_s9a5 = load(tmp_path / "profiles/s9a5.json")
    assert previous_s9a5["status"] == "verified"
    assert previous_s9a5["plugin_sha256"] == PLUGIN

    monkeypatch.delenv("READ_ONLY_REPORT")
    newer_plugin = "d" * 64
    updated = deepcopy(group)
    updated["framework"]["version"] = "0.2.0"
    updated["driver"]["assets"][0]["sha256"] = "e" * 64
    assert integration.report_for(updated, newer_plugin, tmp_path) is None
    integration.record(tmp_path, updated, newer_plugin, None, "test-candidate")
    index = load(tmp_path / "index.json")
    assert index["profiles"]["s9a5"] == old["profiles"]["s9a5"]
    assert load(tmp_path / "profiles/s9a5.json") == previous_s9a5
    for profile in ("mock", "signal-garden"):
        versions = index["profiles"][profile]["versions"]
        assert versions["0.1.0"] == old["profiles"][profile]["latest"]
        assert index["profiles"][profile]["latest"] == versions["0.2.0"]
        assert load(tmp_path / "combinations" / f"{versions['0.2.0']}.json")["components"] == updated

    pending = load(tmp_path / "pending" / f"{newer_plugin}.json")
    assert pending["plugin_sha256"] == newer_plugin
    assert pending["group"] == integration.fingerprint(updated)

    new_proof = attest(plugin=newer_plugin, package="e" * 64, framework="0.2.0")
    monkeypatch.setenv("READ_ONLY_REPORT", json.dumps(new_proof))
    verified = integration.report_for(updated, newer_plugin, tmp_path)
    integration.record(tmp_path, updated, newer_plugin, verified, "test-signed")
    s9a5 = load(tmp_path / "index.json")["profiles"]["s9a5"]
    assert s9a5["latest"] == s9a5["versions"]["0.2.0"]
    assert s9a5["versions"]["0.1.0"] == old["profiles"]["s9a5"]["latest"]
    assert not (tmp_path / "pending" / f"{newer_plugin}.json").exists()


@pytest.mark.parametrize("component", ["knowledge", "content"])
def test_only_knowledge_changes_can_reuse_verified_driver_attestation(
    integration, group, tmp_path, monkeypatch, attest, component
):
    proof = attest()
    monkeypatch.setenv("READ_ONLY_REPORT", json.dumps(proof))
    integration.record(tmp_path, group, PLUGIN, integration.report_for(group, PLUGIN, tmp_path), "original")
    monkeypatch.delenv("READ_ONLY_REPORT")
    upgrade = deepcopy(group)
    upgrade[component]["version"] = "1.3.1" if component == "knowledge" else "knowledge-2026.12.16.2"
    assert integration.report_for(upgrade, PLUGIN, tmp_path) == proof
    integration.record(tmp_path, upgrade, PLUGIN, proof, "knowledge-upgrade")
    combo = load(tmp_path / "profiles/s9a5.json")
    assert combo["components"] == upgrade
    assert combo["attestation"] == integration.fingerprint(proof)


@pytest.mark.parametrize("invalid", ["tampered", "signature", "plugin", "package", "host", "key"])
def test_attestation_rejects_mutation_or_wrong_release(
    integration, group, tmp_path, monkeypatch, attest, invalid
):
    proof = attest()
    plugin = PLUGIN
    if invalid == "tampered":
        proof["payload"]["framework_version"] = "9.9.9"
    elif invalid == "signature":
        proof["signature"] = base64.b64encode(bytes(64)).decode("ascii")
    elif invalid == "plugin":
        plugin = "d" * 64
    elif invalid == "package":
        group["driver"]["assets"][0]["sha256"] = "e" * 64
    elif invalid == "host":
        monkeypatch.setenv("READ_ONLY_HOST_SHA256", "e" * 64)
    else:
        monkeypatch.setenv("READ_ONLY_PUBLIC_KEY", base64.b64encode(bytes(32)).decode("ascii"))

    monkeypatch.setenv("READ_ONLY_REPORT", json.dumps(proof))
    with pytest.raises(ValueError):
        integration.report_for(group, plugin, tmp_path)
    assert not (tmp_path / "index.json").exists()

def test_invalid_attestation_cannot_promote_otherwise_verified_s9a5(
    integration, group, tmp_path, monkeypatch, attest, capsys
):
    proof = attest()
    monkeypatch.setenv("READ_ONLY_REPORT", json.dumps(proof))
    integration.record(tmp_path, group, PLUGIN, integration.report_for(group, PLUGIN, tmp_path), "old")
    prior = load(tmp_path / "index.json")["profiles"]["s9a5"]

    candidate = deepcopy(group)
    candidate["driver"]["version"] = "1.0.1"
    plugin, package = "d" * 64, "e" * 64
    candidate["driver"]["assets"][0]["sha256"] = package
    report = attest(plugin=plugin, package=package)
    report["signature"] = base64.b64encode(bytes(64)).decode("ascii")
    monkeypatch.setenv("READ_ONLY_REPORT", json.dumps(report))
    monkeypatch.setenv("GITHUB_RUN_ID", "local-test")
    key = integration.fingerprint(candidate)
    integration.save(tmp_path / "runs" / f"{key}.json", {"plugin": plugin})
    monkeypatch.setattr(integration, "newest", lambda kind, *_: candidate[kind])
    monkeypatch.setattr(sys, "argv", ["integration.py", "--catalog", str(tmp_path)])
    integration.main()

    index = load(tmp_path / "index.json")
    assert index["profiles"]["s9a5"] == prior
    assert load(tmp_path / "profiles/mock.json")["components"] == candidate
    assert "S9A5 verification pending" in capsys.readouterr().err
