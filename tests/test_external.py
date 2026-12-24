
from hashlib import sha256
import json
import zipfile

import pytest

from game_automation_framework.distribution import external
from game_automation_framework.distribution.manifest import CONTRACT_INDEX, MOCK_CONTRACT


PE = b"MZ" + b"\0" * 58 + (64).to_bytes(4, "little") + b"PE\0\0\x64\x86"


def report(*args, **kwargs):
    assert args[0][1:] == ["version", "--json"]
    return {"version": "2.3.4", "agent_api": ["1.1", "1.2"], "driver_api": "1.1"}


def native_zip(path, binary, extras=None):
    with zipfile.ZipFile(path, "w") as output:
        output.writestr(binary, PE)
        for name, content in (extras or {}).items():
            output.writestr(name, content)
    return sha256(path.read_bytes()).hexdigest()


def test_external_directory_dry_run_and_private_binding(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(external, "run_json", report)
    directory = tmp_path / "build"
    directory.mkdir()
    (directory / "game-driverctl.exe").write_bytes(PE)
    (directory / "driver-mock.exe").write_bytes(PE)
    result = external.bind(directory, "mock", dry_run=True)
    assert result["version"] == "2.3.4"
    assert result["provides"]["driver_api"] == "1.1"
    assert "directory" not in result and not external.BINDING.exists()
    assert external.bind(directory, "mock", dry_run=False) == result
    assert external.BINDING.is_file()
    bad = dict(report([None, "version", "--json"]), agent_api=["1.1"])
    monkeypatch.setattr(external, "run_json", lambda *a, **kw: bad)
    with pytest.raises(ValueError, match="Agent API"):
        external.bind(directory, "mock", dry_run=False)


def test_offline_archives_keep_names_private_and_validate_digests(tmp_path, monkeypatch):
    monkeypatch.setattr(external, "run_json", report)
    monkeypatch.setenv("GAME_AUTOMATION_HOME", str(tmp_path / "components"))
    files = [tmp_path / "my-adapter.zip", tmp_path / "my-tools.zip"]
    digests = [native_zip(files[0], "driver-mock.exe"), native_zip(files[1], "game-driverctl.exe")]
    manifest = external.from_archives(files, digests, "mock")
    assert manifest["origin"] == "local" and manifest["commit"] is None
    assert manifest["tag"].startswith("local:")
    for asset in manifest["assets"]:
        assert asset["name"] == f"driver-{asset['id']}-windows-x64.zip"
        assert asset["url"].startswith(f"local:{asset['sha256']}/")
        assert not external.cached(asset).exists()
    external.cache_archives(manifest, files)
    for asset in manifest["assets"]:
        assert external.cached(asset).is_file()
    with pytest.raises(ValueError, match="SHA-256"):
        external.from_archives(files, ["0" * 64, digests[1]], "mock")
    files[0].write_bytes(PE)
    with pytest.raises(ValueError, match="发生变化"):
        external.cache_archives(manifest, files)


def test_offline_archive_rejects_a_different_adapter(tmp_path, monkeypatch):
    monkeypatch.setattr(external, "run_json", report)
    files = [tmp_path / "driver.zip", tmp_path / "tools.zip"]
    digests = [native_zip(files[0], "driver-signal-garden.exe"), native_zip(files[1], "game-driverctl.exe")]
    with pytest.raises(ValueError, match="唯一"):
        external.from_archives(files, digests, "mock")


def test_modular_resources_are_pinned_for_dnf_and_optional_for_garden(tmp_path, monkeypatch):
    directory = tmp_path / "driver"
    directory.mkdir()
    for binary in ("game-driverctl.exe", "driver-mock.exe", "driver-signal-garden.exe"):
        (directory / binary).write_bytes(PE)
    monkeypatch.setattr(external, "run_json", lambda *_a, **_kw: {
        "version": "2.3.4", "agent_api": ["1.2"], "driver_api": "1.1", "dnf_contracts": "1.0",
    })
    assert len(external.bind(directory, "signal-garden", dry_run=True)["files"]) == 2
    with pytest.raises(ValueError, match="契约文件缺失"):
        external.bind(directory, "mock", dry_run=True)

    files = {"contracts/ui.json": b"{}", MOCK_CONTRACT: b"{}"}
    files[CONTRACT_INDEX] = json.dumps({"files": {name: sha256(value).hexdigest()
                                                 for name, value in files.items()}}).encode()
    for name, content in files.items():
        external.write(directory / name, content)
    binding = external.bind(directory, "mock", dry_run=True)
    assert {name: binding["files"][name] for name in files} == {
        name: sha256(value).hexdigest() for name, value in files.items()
    }
    external.write(directory / MOCK_CONTRACT, b"tampered")
    with pytest.raises(ValueError, match="摘要不一致"):
        external.bind(directory, "mock", dry_run=True)

    adapter, tool = tmp_path / "driver.zip", tmp_path / "tools.zip"
    digests = [native_zip(adapter, "driver-mock.exe"), native_zip(tool, "game-driverctl.exe", files)]
    assert external.from_archives([adapter, tool], digests, "mock")["provides"]["dnf_contracts"] == "1.0"
    tool.unlink()
    del files[MOCK_CONTRACT]
    digests[1] = native_zip(tool, "game-driverctl.exe", files)
    with pytest.raises(ValueError, match="与清单不一致"):
        external.from_archives([adapter, tool], digests, "mock")
