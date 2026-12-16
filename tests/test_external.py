
from hashlib import sha256
import zipfile

import pytest

from game_automation_framework.distribution import external


PE = b"MZ" + b"\0" * 58 + (64).to_bytes(4, "little") + b"PE\0\0\x64\x86"


def report(*args, **kwargs):
    assert args[0][1:] == ["version", "--json"]
    return {"version": "2.3.4", "agent_api": ["1.1", "1.2"], "driver_api": "1.1"}


def native_zip(path, binary):
    with zipfile.ZipFile(path, "w") as output:
        output.writestr(binary, PE)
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
