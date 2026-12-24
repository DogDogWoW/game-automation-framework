"""Exercise independent release assets, never editable installs or sibling checkouts."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS.parent / "src/game_automation_framework/distribution"))
from manifest import (BATCH, DNF_CONTRACTS, MIN_CONTENT, OWNER, REPOS, SEMVER, clean, digest, fingerprint,
                      outdated_content, read_json)
from attestation import verify

PROFILES = ("mock", "signal-garden", "s9a5")


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def official(path, kind, tag):
    repo = f"{OWNER}/{REPOS[kind]}"
    workflow = "content-release" if kind == "content" else "release"
    run("gh", "attestation", "verify", path, "--repo", repo, "--signer-workflow",
        f"{repo}/.github/workflows/{workflow}.yml", "--source-ref", f"refs/tags/{tag}",
        stdout=subprocess.DEVNULL)


def download(kind, tag, name, folder):
    filename = folder / tag / name
    if not filename.exists():
        filename.parent.mkdir(exist_ok=True, parents=True)
        run("gh", "release", "download", tag, "--repo", f"{OWNER}/{REPOS[kind]}",
            "--pattern", name, "--dir", filename.parent)
        official(filename, kind, tag)
    return filename


class NoReleaseYet(Exception):
    pass


def newest(kind, folder, local):
    name = f"{kind}-manifest.json"
    if local:
        source = read_json(local[kind])
    else:
        repo = f"{OWNER}/{REPOS[kind]}"
        response = subprocess.run(["gh", "api", "--paginate", "--slurp",
                                   f"repos/{repo}/releases?per_page=100"], capture_output=True)
        if response.returncode and b"HTTP 404" in response.stderr:
            raise NoReleaseYet(f"Waiting for public repository {repo}")
        response.check_returncode()
        releases = json.loads(response.stdout)
        pattern = BATCH if kind == "content" else "v" + SEMVER
        tags = [r["tag_name"] for page in releases for r in page if not r["draft"] and not r["prerelease"]
                and re.fullmatch(pattern, r["tag_name"])]
        if not tags:
            raise NoReleaseYet(f"Waiting for first published {kind} release")
        tag = max(tags, key=lambda t: tuple(map(int, re.findall(r"\d+", t))))
        source = read_json(download(kind, tag, name, folder))
        if source["tag"] != tag or source.get("candidate"):
            raise ValueError("Not a formal release")
    if kind == "framework" and "requires" not in source:
        raise ValueError("Missing Framework consumer policy")
    return clean(source, kind)


def compatible(group):
    provides = {k: record["provides"] for k, record in group.items()}
    required = group["framework"].get("requires", {})
    packages = group["content"].get("assets", [])
    return (provides["framework"]["framework_api"] == "1.0"
            and "1.2" in provides["driver"]["agent_api"] and provides["driver"]["driver_api"] == "1.1"
            and provides["driver"].get("dnf_contracts") == required.get("dnf_contracts") == DNF_CONTRACTS
            and MIN_CONTENT.keys() <= {a["id"] for a in packages}
            and not outdated_content(packages)
            and set(PROFILES) <= set(group["driver"]["adapters"])
            and provides["knowledge"]["knowledge_api"] == "v1"
            and provides["knowledge"]["knowledge_schema"] == provides["content"]["knowledge_schema"] == "1.0")


def candidates(base, latest):
    seen = set()
    if base:
        for kind in latest:
            if base[kind] != latest[kind]:
                trial = {**base, kind: latest[kind]}
                seen.add(fingerprint(trial))
                yield trial
    if base != latest and fingerprint(latest) not in seen:
        yield latest


def materialize(group, cache, dest, local):
    for kind, record in group.items():
        save(dest / f"{kind}-manifest.json", record)
        for asset in record["assets"]:
            if asset["id"] in {"knowledge", "sdist"}:
                continue
            path = (local[kind].parent / asset["name"] if local else
                    download(kind, asset.get("tag", record["tag"]), asset["name"], cache / kind))
            if path.stat().st_size != asset["size"] or digest(path) != asset["sha256"]:
                raise ValueError("Asset integrity check failed")
            shutil.copyfile(path, dest / asset["name"])


def asset(group, kind, key):
    return next(a for a in group[kind]["assets"] if a["id"] == key)


def exercise(root, group, wheelhouse, before=None):
    dist = root / "assets"
    wheels = ["--no-index", "--find-links", wheelhouse] if wheelhouse else []
    options = ["--offline", "--wheelhouse", wheelhouse] if wheelhouse else []
    env = {k: v for k, v in os.environ.items() if not k.startswith((
        "GAME_AUTOMATION_", "GAME_DRIVER_", "AUTOMATION_KNOWLEDGE_", "PYTHON", "GH_", "GITHUB_", "ACTIONS_",
    ))}
    env.update(GAME_AUTOMATION_HOME=str(root / "home"), PYTHONNOUSERSITE="1", PYTHONUTF8="1")
    run(sys.executable, "-I", "-m", "venv", root / "venv", env=env)
    py = root / "venv/Scripts/python.exe"
    cmd = root / "venv/Scripts/game-automation.exe"
    run(py, "-I", "-m", "pip", "--isolated", "install", "--only-binary=:all:", *wheels,
        "-r", dist / asset(group, "framework", "requirements")["name"],
        dist / asset(group, "framework", "wheel")["name"], env=env, stdout=subprocess.DEVNULL)
    run(py, "-I", "-m", "pip", "check", env=env)
    for profile, init in (("mock", []), ("signal-garden", ["--game", "signal-garden"]),
                          ("s9a5", ["--game", "dnf", "--version", "S9A5"])):
        cwd = root / profile
        cwd.mkdir()

        def cli(*args, fail=False):
            result = subprocess.run([cmd, *args, "--json"], cwd=cwd, env=env, capture_output=True, timeout=300)
            try:
                response = json.loads(result.stdout)
            except ValueError as error:
                raise ValueError(f"Invalid CLI response for {args[0]}: {result.stderr[-500:]!r}") from error
            if bool(result.returncode) != fail:
                reason = response.get("error", {}).get("reason") or f"exit code {result.returncode}"
                raise ValueError(f"Unexpected exit for {profile} {args[0]}: {reason}")
            return response

        def check(knowledge):
            cli("start")
            try:
                cli("doctor")
                run(py, "-I", SCRIPTS / "acceptance.py", *(["--knowledge"] if knowledge else []),
                    cwd=cwd, env=env, timeout=120)
            finally:
                cli("stop")

        cli("init", *init)
        cli("sync", "--manifest", dist / "driver-manifest.json", "--offline")
        if cli("doctor")["data"]["status"] not in {"compatible", "verified"}:
            raise ValueError(f"Driver did not pass diagnostics for {profile}")
        if profile == "s9a5":
            continue
        check(False)
        cli("sync", "--with", "knowledge", "--manifest", dist / "knowledge-manifest.json",
            "--manifest", dist / "content-manifest.json", *options)
        check(True)
        lock = cwd / "automation.lock"
        pinned = lock.read_bytes()
        cli("rollback", "--offline")
        if "knowledge" in read_json(lock)["components"]:
            raise ValueError("Rollback did not remove the optional service")
        cli("rollback", "--offline")
        if lock.read_bytes() != pinned:
            raise ValueError("Lock not restored")
        clone = root / f"{profile}-replay"
        clone.mkdir()
        for item in ("automation.toml", "automation.lock"):
            shutil.copyfile(cwd / item, clone / item)
        cwd = clone
        cli("sync", "--locked", "--offline")
        if (clone / "automation.lock").read_bytes() != pinned:
            raise ValueError("Locked sync changed the lock")
        broken = read_json(dist / "driver-manifest.json")
        next(a for a in broken["assets"] if a["id"] == "tools")["sha256"] = "0" * 64
        save(root / "invalid.json", broken)
        cli("update", "driver", "--offline", "--manifest", root / "invalid.json", fail=True)
        if (clone / "automation.lock").read_bytes() != pinned:
            raise ValueError("Failed update changed the lock")
        cli("doctor")
        if profile == "mock":
            driver = read_json(lock)["components"]["driver"]
            installed = root / "home/components/driver" / driver["version"] / fingerprint(driver)
            external = root / "external-driver"
            shutil.copytree(installed / "tools", external)
            shutil.copyfile(installed / "mock/driver-mock.exe", external / "driver-mock.exe")
            cwd = root / "mock-external"
            cwd.mkdir()
            cli("init")
            cli("sync", "--offline", "--driver-dir", external)
            cli("sync", "--locked", "--offline")
            cli("doctor")
            cwd = clone
        if before and profile == "mock":
            old, prior = before
            for kind, update in (("driver", ["update", "driver"]), ("knowledge", ["update", "knowledge"]),
                                 ("content", ["knowledge", "update"])):
                if group[kind] == old[kind]:
                    continue
                cli(*update, "--manifest", prior / f"{kind}-manifest.json", *options)
                cli("doctor")
                cli(*update, "--manifest", dist / f"{kind}-manifest.json", *options)
                if read_json(clone / "automation.lock") != json.loads(pinned):
                    raise ValueError("Independent upgrade altered another component")
                check(True)


def close_test_helpers(root):
    # Isolated copies of the CLI intentionally keep an idle session helper for ten minutes.
    tools = root / "home" / "components" / "driver"
    if sys.platform != "win32" or not tools.is_dir():
        return
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = """
$ErrorActionPreference = 'Stop'
$tools = @(Get-ChildItem -LiteralPath $env:GA_TEST_TOOLS -File -Recurse -Filter game-driverctl.exe |
           ForEach-Object FullName)
Get-Process -Name game-driverctl -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and $_.Path -in $tools } |
    ForEach-Object { $_.Kill(); if (-not $_.WaitForExit(5000)) { throw 'CLI session still active' } }
"""
    run(ps, "-NoProfile", "-NonInteractive", "-Command", script, timeout=20,
        env={**os.environ, "GA_TEST_TOOLS": str(tools)})


def report_for(group, plugin, catalog):
    supplied = os.environ.get("READ_ONLY_REPORT")
    saved = catalog / "attestations" / (plugin + ".json")
    historical = catalog / "attestations" / plugin / (asset(group, "driver", "s9a5")["sha256"] + ".json")
    if historical.exists():
        saved = historical
    if not supplied and not saved.exists():
        return None
    if not os.environ.get("READ_ONLY_HOST_SHA256") or not os.environ.get("READ_ONLY_PUBLIC_KEY"):
        raise ValueError("A host digest and trusted public key are required")
    report = json.loads(supplied) if supplied else read_json(saved)
    verify(report, plugin, os.environ["READ_ONLY_PUBLIC_KEY"],
           asset_sha256=asset(group, "driver", "s9a5")["sha256"],
           host_sha256=os.environ["READ_ONLY_HOST_SHA256"])
    for kind in ("framework", "driver"):
        if report["payload"][kind + "_version"] != group[kind]["version"]:
            raise ValueError(f"S9A5 report belongs to another {kind} release")
    return report

def record(catalog, group, plugin, proof, run_id):
    """Record only observed outcomes. A pending plugin cannot replace the last recommendation."""
    key = fingerprint(group)
    result = {"id": key, "run": run_id, "components": group, "plugin": plugin,
              "passed": ["mock", "signal-garden", "knowledge", "locked-replay", "rollback", "bad-digest"]}
    save(catalog / "runs" / (key + ".json"), result)
    if proof:
        save(catalog / "attestations" / (plugin + ".json"), proof)
        save(catalog / "attestations" / plugin / (proof["payload"]["asset_sha256"] + ".json"), proof)
        save(catalog / "attestations" / "by-digest" / (fingerprint(proof) + ".json"), proof)
    index = catalog / "index.json"
    current = read_json(index) if index.exists() else {"schema_version": "1.0", "profiles": {}}
    for name in PROFILES:
        if name == "s9a5" and not proof:
            save(catalog / "pending" / (plugin + ".json"), {
                "group": key, "plugin_sha256": plugin, "host": "GameNative (SPV1)",
                "asset": asset(group, "driver", "s9a5"), "protocols": group["driver"]["provides"],
            })
            continue
        if name == "s9a5":
            (catalog / "pending" / (plugin + ".json")).unlink(missing_ok=True)
        combo = {"schema_version": "1.0", "profile": name, "framework": group["framework"]["version"],
                 "group": key, "components": group, "status": "verified", "checks": result["passed"]}
        if name == "s9a5":
            combo.update(attestation=fingerprint(proof), plugin_sha256=plugin)
        code = fingerprint(combo)
        save(catalog / "combinations" / (code + ".json"), combo)
        row = current["profiles"].setdefault(name, {"versions": {}})
        row["versions"][combo["framework"]] = code
        # A component-only candidate for an older Framework stays on its own release line.
        versions = row["versions"]
        if combo["framework"] != max(versions, key=lambda v: tuple(map(int, v.split(".")))):
            continue
        row["latest"] = code
        save(catalog / "profiles" / f"{name}.json", combo)
    save(index, current)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--local", action="append", type=Path, help="Explicit candidate manifest, rehearsal only")
    parser.add_argument("--wheelhouse", type=Path)
    parser.add_argument("--retry", action="store_true")
    args = parser.parse_args()
    catalog = args.catalog.resolve()
    local = {read_json(path)["component"]: path.resolve() for path in args.local or ()}
    if args.local and (len(args.local) != len(REPOS) or set(local) != set(REPOS) or os.environ.get("GITHUB_ACTIONS")):
        parser.error("Local mode requires four candidate manifests and cannot publish recommendations")
    stable = catalog / "profiles/mock.json"
    base = read_json(stable)["components"] if stable.exists() else {}
    failures = 0
    with TemporaryDirectory() as temp:
        cache = Path(temp) / "cache"
        try:
            latest = {kind: newest(kind, cache / kind, local) for kind in REPOS}
        except NoReleaseYet as error:
            print(error)
            return
        queue = [latest] if local else list(candidates(base, latest))
        if not queue and (args.retry or os.environ.get("READ_ONLY_REPORT")):
            queue = [latest]
        if not queue:
            print("No new releases to exercise")
            return
        results = []
        rehearsed = 0
        for group in queue:
            key = fingerprint(group)
            root = Path(temp) / key[:12]
            entry = catalog / "runs" / (key + ".json")
            if not compatible(group):
                print(f"Incompatible public contracts for {key}")
                continue
            try:
                if entry.exists() and not args.retry and not local:
                    if not os.environ.get("READ_ONLY_REPORT"):
                        continue
                    plugin = read_json(entry)["plugin"]
                else:
                    materialize(group, cache, root / "assets", local)
                    with ZipFile(root / "assets" / asset(group, "driver", "s9a5")["name"]) as archive:
                        plugin = sha256(archive.read("driver_s9a5.dll")).hexdigest()
                    previous = None
                    if base and base["framework"] == group["framework"] and not local and base != group and compatible(base):
                        materialize(base, cache, root / "previous", local)
                        previous = (base, root / "previous")
                    try:
                        exercise(root, group, args.wheelhouse, previous)
                    finally:
                        close_test_helpers(root)
                if local:
                    print("Candidate rehearsal passed, catalog unchanged", key)
                    rehearsed += 1
                    continue
                results.append((group, plugin))
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                print(f"Candidate {key} failed: {exc}", file=sys.stderr)
                failures += 1
        if failures:
            raise SystemExit(1)
        if local and rehearsed:
            return
        if not results:
            if local or not compatible(latest):
                print("No compatible candidate completed rehearsal. Waiting for matching releases.", file=sys.stderr)
                raise SystemExit(1)
            print("All compatible combinations were already recorded")
            return
        for group, plugin in results:
            try:
                proof = report_for(group, plugin, catalog)
            except (KeyError, ValueError, TypeError) as exc:
                print("S9A5 verification pending:", exc, file=sys.stderr)
                proof = None
            record(catalog, group, plugin, proof, os.environ["GITHUB_RUN_ID"])


if __name__ == "__main__":
    main()
