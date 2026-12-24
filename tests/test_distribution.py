"""Management remains local and reproducible independently of business RPCs."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import zipfile

import pytest

from game_automation_framework.contracts import TOOLS
from game_automation_framework.distribution import cli, client, environment, external, installer, manifest
from game_automation_framework.distribution.compatibility import FRAMEWORK, assess
from game_automation_framework.entrypoints.cli import main


@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GAME_AUTOMATION_HOME", str(tmp_path / "store"))
    monkeypatch.delenv("GAME_AUTOMATION_ENDPOINT_FILE", raising=False)
    monkeypatch.setattr(installer, "run_json", lambda argv: {
        "version": (argv[0].parents[2].name if "staging" not in argv[0].parts else
                    argv[0].read_text(encoding="ascii")),
        "agent_api": ["1.2"], "driver_api": "1.1",
        "dnf_contracts": "1.0" if (argv[0].parent / manifest.CONTRACT_INDEX).exists() else None})
    monkeypatch.setattr(manifest, "urlopen", lambda *_a, **_kw: pytest.fail("unexpected network access"))
    monkeypatch.setattr(installer, "urlopen", manifest.urlopen)

    def invoke(*args, fail=False):
        code = main([*map(str, args), "--json", "--non-interactive"])
        result = json.loads(capsys.readouterr().out)
        assert result["ok"] is not fail and code == (2 if fail else 0), result
        if fail:
            assert {"code", "reason", "component", "remedy"} <= result["error"].keys()
        return result["error" if fail else "data"]
    return invoke


def release(version="2.5.0", *, generation="1.0", bad_resource=None):
    folder = Path(version)
    folder.mkdir()
    tag = "v" + version
    assets = []
    for key, name in [("tools", "game-driverctl.exe"), ("mock", "driver-mock.exe")]:
        archive = folder / (key + ".zip")
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr(name, version)
            if key == "tools" and generation:
                files = {"contracts/ui.json": b"{}", manifest.MOCK_CONTRACT: b"{}"}
                hashes = {path: sha256(content).hexdigest() for path, content in files.items()}
                if bad_resource == "unlisted":
                    files["contracts/extra.json"] = b"{}"
                elif bad_resource == "missing":
                    del files[manifest.MOCK_CONTRACT]
                elif bad_resource == "digest":
                    files["contracts/ui.json"] = b'{"changed":true}'
                elif bad_resource == "unsafe":
                    files["../outside.json"] = b"{}"
                elif bad_resource == "case collision":
                    files["Contracts/ui.json"] = b"{}"
                z.writestr(manifest.CONTRACT_INDEX, json.dumps({"files": hashes}))
                for path, content in files.items():
                    z.writestr(path, content)
        assets.append({"id": key, "name": archive.name, "size": archive.stat().st_size,
                       "sha256": manifest.digest(archive), "url": manifest.release_url("driver", tag) + archive.name})
    file = folder / "driver-manifest.json"
    provides = {"agent_api": ["1.2"], "driver_api": "1.1"}
    if generation is not None:
        provides["dnf_contracts"] = generation
    installer.write(file, {"component": "driver", "schema_version": "1.0", "platform": "windows-x64",
                           "version": version, "tag": tag, "commit": "a" * 40,
                           "adapters": ["mock"], "provides": provides,
                           "assets": assets, "private": str(folder.resolve())})
    return file


def test_management_schema_and_dry_run_are_offline(project):
    assert set(cli.COMMANDS).isdisjoint(name.removeprefix("game_automation_") for name in TOOLS)
    assert project("version")["framework"] == FRAMEWORK
    assert project("doctor")["status"] == "unknown"
    assert project("client", "add", "--schema")["arguments"]
    assert project("init", "--game", "dnf", "--version", "S9A5", "--dry-run")["profile"] == "s9a5"
    assert not list(Path.cwd().iterdir())
    project("init")
    assert ".automation/" in Path(".gitignore").read_text()
    project("sync", "--offline", "--locked", fail=True)
    project("sync", "--offline", "--manifest", release(), "--dry-run")
    assert not environment.LOCK.exists() and not installer.home().exists()


def test_offline_transaction_is_repeatable_and_rollback_is_exact(project):
    project("init")
    first = release()
    data = project("driver", "install", "--offline", "--manifest", first)
    assert data["status"] == "compatible" and data["components"] == {"driver": "2.5.0"}
    assert data["protocols"]["dnf_contracts"] == "1.0"
    tools = installer.location(environment.lockfile()["components"]["driver"]) / "tools"
    assert (tools / manifest.MOCK_CONTRACT).is_file() and (tools / "contracts/ui.json").is_file()
    assert not list(installer.home().rglob("outside"))
    original = environment.LOCK.read_bytes()
    assert b"private" not in original and b"token" not in original and b"pid" not in original
    assert project("sync", "--locked", "--offline") == data
    second = release("2.6.1")
    project("sync", "--locked", "--offline", "--manifest", second, fail=True)
    assert original == environment.LOCK.read_bytes()
    project("update", "driver", "--offline", "--manifest", second)
    updated = environment.LOCK.read_bytes()
    assert updated != original
    corrupt = release("2.7.0")
    (corrupt.parent / "mock.zip").write_bytes(b"damaged")
    project("update", "driver", "--offline", "--manifest", corrupt, fail=True)
    assert environment.LOCK.read_bytes() == updated
    project("rollback", "--offline")
    assert environment.LOCK.read_bytes() == original
    assert project("driver", "list")["installed"] == ["2.5.0", "2.6.1"]
    project("driver", "remove")
    assert not environment.LOCK.exists()
    assert project("rollback", "--offline") == data


def test_verified_is_bound_to_catalog_and_protocol(project, monkeypatch):
    project("init")
    path = release()
    driver = manifest.read_json(path)
    verified = {"profile": "mock", "status": "verified", "framework": FRAMEWORK, "components": {"driver": driver}}
    monkeypatch.setattr(environment, "recommendation", lambda *_: (verified, True))
    result = project("sync", "--asset-dir", path.parent)
    assert result["status"] == "verified" and result["revision"] == manifest.fingerprint(verified)
    assert assess({}, "mock")[0] == "unknown"
    assert assess({"driver": driver}, "mock", required=("optional",))[0] == "incompatible"
    assert assess({"driver": driver}, "mock")[0] == "compatible"
    driver["provides"]["agent_api"] = ["1.1"]
    project("update", "driver", fail=True)
    assert environment.lockfile()["status"] == "verified"


def test_contract_versions_do_not_follow_package_versions(project):
    path = release()
    driver = manifest.read_json(path)
    components = {"driver": driver, "knowledge": {"version": "12.4.0", "provides": {
        "knowledge_api": "v1", "knowledge_schema": "1.0"}}}
    assert assess(components, "mock")[0] == "compatible"
    old = deepcopy(components)
    del old["driver"]["provides"]["dnf_contracts"]
    old["driver"]["adapters"].append("signal-garden")
    assert assess(old, "mock")[0] == "incompatible"
    assert assess(old, "signal-garden")[0] == "compatible"
    components["knowledge"]["provides"]["knowledge_api"] = "v2"
    assert assess(components, "mock")[0] == "incompatible"
    for key, val in [("name", "../bad"), ("url", "https://example.invalid/other"), ("sha256", "not-a-digest")]:
        malformed = deepcopy(driver)
        malformed["assets"][0][key] = val
        with pytest.raises(ValueError):
            manifest.clean(malformed, "driver")
    for generation in (True, None, 1, ["1.0"], "01.0", "1.0.0"):
        malformed = deepcopy(driver)
        malformed["provides"]["dnf_contracts"] = generation
        with pytest.raises(ValueError, match="DNF"):
            manifest.clean(malformed, "driver")


@pytest.mark.parametrize("bad_resource", ["unlisted", "missing", "digest", "unsafe", "case collision"])
def test_contract_archive_rejects_invalid_members_before_writing_lock(project, bad_resource):
    project("init")
    project("sync", "--offline", "--manifest", release(bad_resource=bad_resource), fail=True)
    assert not environment.LOCK.exists()
    assert not (installer.home() / "components").exists()


@pytest.mark.parametrize("version", [None, "2.0.0"])
def test_signal_garden_tracks_the_locked_driver(project, version):
    project("init", "--game", "signal-garden", *(["--version", version] if version else []))
    assert environment.profile() == "signal-garden"
    config = environment.settings(environment.CONFIG)
    assert config["components"]["driver"] == (version or "stable")
    assert "version" not in config["project"]


def test_missing_dnf_generation_blocks_lock_before_install(project):
    project("init")
    path = release(generation=None)
    driver = manifest.clean(manifest.read_json(path), "driver")
    components = {"driver": driver}
    installer.write(environment.LOCK, {
        "schema_version": "1.0", "profile": "mock", "framework": FRAMEWORK, "platform": "windows-x64",
        "components": components, "protocols": {"framework_api": "1.0", "agent_api": "1.2", "driver_api": "1.1"},
        "status": "compatible", "revision": None,
    })
    with pytest.raises(ValueError, match="DNF"):
        environment.lockfile()
    assert "DNF" in project("sync", "--locked", "--offline", fail=True)["reason"]


def test_locked_sync_checks_installed_contract_files(project):
    project("init")
    project("sync", "--offline", "--manifest", release())
    lock = environment.LOCK.read_bytes()
    component = environment.lockfile()["components"]["driver"]
    installer.write(installer.location(component) / "tools/contracts/unlisted.json", b"{}")
    assert "契约文件与清单不一致" in project("sync", "--locked", "--offline", fail=True)["reason"]
    assert environment.LOCK.read_bytes() == lock


def test_project_secrets_and_external_components_are_never_in_lock(project, monkeypatch):
    project("init")
    folder = Path("private-tools")
    folder.mkdir()
    for name in ("game-driverctl.exe", "driver-mock.exe"):
        (folder / name).write_bytes(b"MZ" + b"\0" * 58 + (64).to_bytes(4, "little") + b"PE\0\0\x64\x86")
    resources = {path: sha256(b"{}").hexdigest() for path in ("contracts/ui.json", manifest.MOCK_CONTRACT)}
    for path in resources:
        installer.write(folder / path, b"{}")
    installer.write(folder / manifest.CONTRACT_INDEX, {"files": resources})
    monkeypatch.setattr(external, "run_json", lambda *_a, **_kw: {"version": "3.0.0", "agent_api": ["1.2"],
                                                                  "driver_api": "1.1", "dnf_contracts": "1.0"})
    project("sync", "--driver-dir", folder, "--offline")
    original = environment.LOCK.read_bytes()
    assert b"private-tools" not in original
    assert project("sync", "--offline", "--locked")["status"] == "compatible"
    project("update", "driver", "--offline", fail=True)
    with (folder / "driver-mock.exe").open("ab") as stream:
        stream.write(b"changed")
    project("sync", "--locked", "--offline", fail=True)
    assert environment.LOCK.read_bytes() == original


def test_client_configuration_keeps_existing_plugins_and_legacy_encoding():
    ini = b"[Logs]\r\nEnabled=1\r\n[Plugins]\r\nPlugin0=existing.dll\r\nPlugin2=other.dll\r\n"
    for raw in (ini, ini.decode().encode("utf-16")):
        result = client.configure(raw)
        text = result.decode("utf-16" if raw.startswith(b"\xff\xfe") else "ascii")
        assert text.replace(f"Plugin1={client.PLUGIN}\r\n", "") == ini.decode()
        with pytest.raises(ValueError):
            client.configure(result)


def test_client_restore_conflict_keeps_external_edits(project, tmp_path, monkeypatch):
    project("init", "--game", "dnf", "--version", "S9A5")
    root = tmp_path / "copy"
    root.mkdir()
    ini = root / "client.ini"
    ini.write_bytes(b"[Plugins]\n")
    plugin = root / client.PLUGIN
    plugin.parent.mkdir(exist_ok=True)
    plugin.write_bytes(b"plugin")
    monkeypatch.setattr(client, "inspect", lambda *_: [])
    project("client", "add", "s9a5", "--path", root)
    backup = environment.LOCAL / "backups/s9a5"
    installer.write(backup / "original.ini", ini.read_bytes())
    installer.write(backup / "managed.json", {"root": str(root), "ini": manifest.digest(ini),
                    "plugin": manifest.digest(plugin), "backup": manifest.digest(ini), "had_ini": True})
    ini.write_bytes(b"external edit")
    project("client", "restore", "s9a5", fail=True)
    assert ini.read_bytes() == b"external edit" and plugin.read_bytes() == b"plugin"


def test_external_knowledge_is_not_installed_or_updated(project):
    project("init")
    installer.write(environment.LOCAL / "local.toml", 'knowledge_url = "http://127.0.0.1:8765"')
    data = project("sync", "--with", "knowledge", "--offline", "--manifest", release())
    assert set(data["components"]) == {"driver"}
    project("update", "knowledge", "--offline", fail=True)
    assert not (installer.home() / "components/knowledge").exists()


def test_lock_write_failure_does_not_destroy_previous_lock(project, monkeypatch):
    project("init")
    project("sync", "--offline", "--manifest", release())
    project("update", "driver", "--offline", "--manifest", release("2.6.0"))
    previous, active = environment.PREVIOUS.read_bytes(), environment.LOCK.read_bytes()

    def fail_write(path, data):
        if path == environment.LOCK:
            raise OSError("simulated write failure")
        installer.write(path, data)

    monkeypatch.setattr(environment, "write", fail_write)
    project("update", "driver", "--offline", "--manifest", release("2.7.0"), fail=True)
    assert environment.PREVIOUS.read_bytes() == previous
    assert environment.LOCK.read_bytes() == active


def test_bundled_skill_export(tmp_path, monkeypatch, capsys):
    from game_automation_framework.bootstrap import deployment_provenance
    from hashlib import sha256

    monkeypatch.chdir(tmp_path)
    assert main(["skill", "--json"]) == 0
    source = Path(json.loads(capsys.readouterr().out)["data"]["path"])
    digest = sha256((source / "SKILL.md").read_bytes()).hexdigest()
    assert deployment_provenance("test")["skill"]["bundled_sha256"] == digest
    args = ["skill", "--output", "agent", "--json"]
    assert main([*args, "--dry-run"]) == 0
    assert not Path("agent").exists()
    with monkeypatch.context() as failure:
        def interrupted(*args):
            raise OSError("export interrupted")

        failure.setattr(Path, "rename", interrupted)
        assert main(args) == 2
    assert not list(Path("agent").iterdir())
    assert main(args) == 0
    target = Path("agent/game-automation-framework")
    assert (target / "knowledge.toml").is_file()
    assert len(list((target / "references").glob("*.md"))) == 2
    page = target / "SKILL.md"
    page.write_text("custom", encoding="utf-8")
    assert main(args) == 2
    assert page.read_text(encoding="utf-8") == "custom"
    assert not Path(".automation").exists()
