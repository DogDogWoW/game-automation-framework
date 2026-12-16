"""Client files under an exclusively leased slot. Never write through shared links."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
from uuid import uuid4


_CLIENT_TOOLS = ("sandbox_driver_dll", "driver_dll", "multi_instance", "sandbox_ctl", "sandbox_observer_host")
STATIC = {"Cursor", "Fonts", "ImagePacks2", "locales", "Music", "SoundPacks", "Video"}
TRANSIENT = {"logs", "GVoiceLog", "GVoiceTQos", "ModRuntime", "Cache", "plugin/Cache", "plugin/ModRuntime"}


def _linked(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0))


def _private(path):
    if _linked(path) or path.resolve() != path.absolute():
        raise ValueError("Unexpected sandbox link: " + path.name)
    if path.is_file() and path.stat().st_nlink != 1:
        raise ValueError("Unexpected sandbox hard link: " + path.name)
    return path


def slot(path, version):
    path = Path(path)
    if (not path.is_absolute() or ".." in path.parts or path.parent.name != version
            or not re.fullmatch("[1-9][0-9]*", path.name)):
        raise ValueError("Invalid client sandbox path")
    _private(path.parent.parent)
    _private(path.parent)
    return _private(path)


def _stamp(path):
    info = path.stat()
    stamp = [info.st_size, info.st_mtime_ns]
    if info.st_size < 1_048_576 or path.suffix.lower() == ".dll":
        with path.open("rb") as stream:
            stamp.append(hashlib.file_digest(stream, "sha256").hexdigest())
    return stamp


def _junction(source, target, previous):
    source = source.resolve(strict=True)
    if _linked(target):
        if os.name == "nt" and getattr(target.lstat(), "st_reparse_tag", 0) != 0xA0000003:
            raise ValueError("Unexpected sandbox reparse point")
        current = target.resolve()
        if current != source:
            if not previous or current != Path(previous):
                raise ValueError("Unexpected static link target")
            # Only unlink the managed junction itself, never descend into its target.
            target.rmdir() if os.name == "nt" else target.unlink()
        else:
            return False
    if target.exists():
        raise ValueError("Unmanaged directory occupies static link")
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(source), str(target))
    else:
        target.symlink_to(source, target_is_directory=True)
    return True


def _static_files(source, target, previous, *, verify=False, copies=None):
    """Expose a real directory for overlays which reject directory reparse points."""
    if _linked(target):
        if verify:
            raise ValueError("Static directory replaced by a link")
        if (not previous or target.resolve() != Path(previous)
                or os.name == "nt" and target.lstat().st_reparse_tag != 0xA0000003):
            raise ValueError("Unexpected static link target")
        target.rmdir() if os.name == "nt" else target.unlink()
    if not verify:
        target.mkdir(exist_ok=True)
    switched = Path(previous) if copies is not None and previous and Path(previous) != source else None
    for item in target.iterdir():
        original = source / item.name
        if switched and not original.exists() and not _linked(original):
            # A different profile may omit a track from the previous Music bundle.
            old = switched / item.name
            if old.is_file() and not _linked(old) and _private(item).is_file() and _stamp(item) == _stamp(old):
                item.unlink()
                continue
        if _linked(item) or _linked(original) or not original.exists() or item.is_dir() != original.is_dir():
            raise ValueError("Unexpected static resource")
        if copies is None and item.is_file() and not item.samefile(original):
            raise ValueError("Static resource changed")
    linked = 0
    for item in source.iterdir():
        dest = target / item.name
        if _linked(item):
            raise ValueError("Unexpected nested static link")
        if item.is_dir():
            prior = switched / item.name if switched else None
            linked += _static_files(item, dest, prior, verify=verify, copies=copies)
        elif copies is not None:
            # A cached hard link has identical timestamps and bytes. Replace it atomically.
            stamp = _stamp(item)
            if dest.is_file() and dest.stat().st_nlink == 1 and _stamp(dest) == stamp:
                if not verify:
                    copies["reused"] += 1
            elif verify:
                raise ValueError("Expected an independent static copy")
            else:
                _publish(item, dest, False)
                copies["copied_files"] += 1
                copies["copied_bytes"] += stamp[0]
        elif not dest.exists():
            if verify:
                raise ValueError("Missing static resource")
            os.link(item, dest)
            linked += 1
    return linked


def verify_static(path, manifest):
    real = set(manifest.get("real_roots", ()))
    full = manifest.get("full_client_copy") is True
    if not real.issubset(STATIC) or full and real != set(manifest["links"]):
        return False
    for key, source in manifest["links"].items():
        if Path(key).name != key:
            return False
        if key in real:
            _static_files(Path(source), path / key, None, verify=True, copies={} if full else None)
        elif (path / key).resolve(strict=True) != Path(source):
            return False
    return True


def _inventory(source, private_dirs, links):
    files, dirs = {}, set()

    def scan(folder):
        for item in folder.iterdir():
            key = item.relative_to(source).as_posix()
            if item.name == ".sandbox" or key in links:
                continue
            if _linked(item):
                raise ValueError("Unexpected link in client template: " + key)
            if item.is_dir():
                dirs.add(key)
                if key not in TRANSIENT and key.split("/")[0] in private_dirs:
                    scan(item)
            elif item.suffix.lower() not in (".log", ".dmp", ".md", ".cmd", ".bat", ".ps1") and item.name != "LagLog.txt":
                files[key] = item

    scan(source)
    return files, dirs


def _publish(source, target, link):
    pending = target.with_name(".pending-" + uuid4().hex)
    try:
        if link:
            try:
                os.link(source, pending)
            except OSError:
                link = False
        if not link:
            shutil.copy2(source, pending)
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    return link


def sync(source, path, adapter, *, private_dirs=("plugin",), extra_static=(), overrides=None,
         hardlink_pvf=False, configure=None, revision=1, static_sources=None, real_roots=(), full_client_copy=False):
    """Run once before process creation. The lease manager owns all concurrency."""
    started = time.monotonic()
    version = adapter.provider.SANDBOX_VERSION
    path = slot(path, version)
    source = Path(source).resolve(strict=True)
    if path.is_relative_to(source) or source.is_relative_to(path):
        raise ValueError("Client template and sandbox overlap")
    path.mkdir(parents=True, exist_ok=True)
    meta = _private(path / ".sandbox")
    meta.mkdir(exist_ok=True)
    manifest = _private(meta / "manifest.json")
    old = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
    identity = dict(schema_version=1, version=version, game_version=adapter.version, build=adapter.build)
    if old and any(old.get(k) != v for k, v in identity.items()):
        raise ValueError("Client sandbox build mismatch")
    links = {name: str((source / name).resolve(strict=True)) for name in (*STATIC, *extra_static)
             if (source / name).is_dir()}
    for name, folder in (static_sources or {}).items():
        if name not in links or not Path(folder).is_dir():
            raise ValueError("Missing static source or unexpected target")
        links[name] = str(Path(folder).resolve(strict=True))
    if not set(real_roots).issubset(links):
        raise ValueError("Unknown static directory")
    if full_client_copy:
        real_roots = set(links)
        hardlink_pvf = False
    files, dirs = _inventory(source, private_dirs, links)
    root_extras = getattr(adapter.provider, "SANDBOX_ROOT_EXTRAS", ())
    for name, value in (overrides or {}).items():
        if value:
            if (".." in Path(name).parts or
                    (Path(name).parent.as_posix() not in dirs and name not in files and name not in root_extras)):
                raise ValueError("Expected a private plugin target")
            files[name] = Path(value)
    if "DNF.exe" not in files or any(not f.is_file() for f in files.values()):
        raise ValueError("Missing required client files")
    previous = old.get("files", {})
    if set(previous) - files.keys() or set(old.get("links", {})) - links.keys():
        raise ValueError("Previously managed files removed from template, inspect sandbox")

    # Refuse unowned files before replacing anything. Static junctions are never walked.
    known = set(previous) | set(old.get("directories", ())) | set(old.get("links", {})) | {".sandbox"}
    unknown = []
    def inspect(folder):
        for item in folder.iterdir():
            key = item.relative_to(path).as_posix()
            if key in old.get("links", {}):
                continue
            if key == ".sandbox":
                continue
            if key not in known:
                unknown.append(key)
                continue
            if key != "Script.pvf" or not previous.get(key, {}).get("hardlink"):
                _private(item)
            elif _linked(item):
                raise ValueError("Unexpected PVF reparse point")
            if item.is_dir():
                inspect(item)
    inspect(path)
    if unknown:
        raise ValueError("Unmanaged sandbox entries retained: " + ", ".join(unknown[:4]))
    stats = dict(copied_bytes=0, copied_files=0, linked=0, reused=0)
    for key, real in links.items():
        if Path(real).is_relative_to(path):
            raise ValueError("Recursive client link")
        previous_link = old.get("links", {}).get(key)
        if key in real_roots:
            stats["linked"] += _static_files(Path(real), path / key, previous_link,
                                             copies=stats if full_client_copy else None)
        else:
            stats["linked"] += _junction(Path(real), path / key, previous_link)
    for key in sorted(dirs):
        _private(path / key).mkdir(exist_ok=True)
    records = {}
    changed = set()
    for key, src in files.items():
        dest = path / key
        _private(dest.parent)
        prior = previous.get(key, {})
        link = hardlink_pvf and key == "Script.pvf"
        src_stamp = _stamp(src)
        if (old.get("revision") == revision and prior.get("source") == str(src)
                and prior.get("input") == src_stamp and dest.is_file()
                and prior.get("output") == _stamp(dest)
                and (not prior.get("hardlink") or link and src.samefile(dest))):
            records[key] = prior
            stats["reused"] += 1
            continue
        linked = _publish(src, dest, link)
        if linked:
            stats["linked"] += 1
        else:
            stats["copied_bytes"] += src_stamp[0]
            stats["copied_files"] += 1
        changed.add(key)
        records[key] = dict(source=str(src), input=src_stamp, hardlink=linked)
    if configure and changed:
        configure(path, changed)
    for key in changed:
        records[key]["output"] = _stamp(path / key)
    updated = dict(identity, template=str(source), revision=revision, files=records,
                   directories=sorted(dirs), links=links)
    if real_roots:
        updated["real_roots"] = sorted(real_roots)
    if full_client_copy:
        updated["full_client_copy"] = True
    if updated != old:
        pending = meta / (uuid4().hex + ".tmp")
        with pending.open("x", encoding="utf-8") as out:
            json.dump(updated, out, ensure_ascii=False)
        pending.replace(manifest)
    return dict(stats, sync_ms=round((time.monotonic() - started) * 1000))


def check_plugins(path, version, config, bound):
    """Do not mix evidence across a plugin update within one live client."""
    for key in _CLIENT_TOOLS:
        if bound.get(key) != config.get(key):
            raise ValueError("Client tools changed. Close this batch before syncing")
    path = slot(path, version)
    manifest = json.loads(_private(path / ".sandbox/manifest.json").read_text(encoding="utf-8"))
    for key, row in manifest["files"].items():
        if not key.startswith("plugin/") or not key.lower().endswith(".dll"):
            continue
        if (".." in Path(key).parts or _stamp(_private(path / key)) != row["output"]
                or _stamp(Path(row["source"])) != row["input"]):
            raise ValueError("Client plugin changed. Close this batch before syncing")


def task_dir(root, lease_id, *, create=True):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", lease_id):
        raise ValueError("Invalid client lease")
    parent = _private(root / "client-data")
    folder = _private(parent / lease_id)
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    return folder


def bind(session, profile, path, lease_id, config):
    """Refresh launch paths on a stopped fixture without recreating its database."""
    from .dev import read, write
    path = slot(path, session.adapter.provider.SANDBOX_VERSION)
    if session.live("client") or session.live("runtime"):
        raise RuntimeError("Refusing to rebind a running client")
    folder = task_dir(session.root, lease_id)
    logs = _private(folder / "logs")
    logs.mkdir(exist_ok=True)
    session.local.update(LOCALAPPDATA=str(folder), GAME_DRIVER_LOG_DIR=str(logs), GAME_DRIVER_LOG="1")
    cfg = read(session.root / "machine.json")
    cfg.update(sandbox_path=str(path), client_lease_id=lease_id,
               ctl=config.get("sandbox_ctl") or config["ctl"])
    for key in _CLIENT_TOOLS:
        if key == "sandbox_observer_host" and key not in config:
            cfg.pop(key, None)
        else:
            cfg[key] = config.get(key)
    _private(session.root / profile)
    file = _private(session.root / profile / "launch.json")
    payload = read(file)
    payload["launch"].update(command=str(path / "DNF.exe"), cwd=str(path),
                             clientExe=str(path / "DNF.exe"), mode="visible_no_activate")
    write(file, payload)
    write(session.root / "machine.json", cfg)
    session.cfg.update(cfg)


def archive(session, path, lease_id):
    """Move only known scratch entries out of a stopped slot, never third-party content."""
    path = slot(path, session.adapter.provider.SANDBOX_VERSION)
    if session.live("client") or session.cfg.get("client_lease_id") != lease_id or (
            Path(session.cfg.get("sandbox_path", "")) != path):
        raise ValueError("Cannot archive active or unrelated sandbox")
    data = task_dir(session.root, lease_id)
    output = _private(data / "archive")
    output.mkdir(exist_ok=True)
    names = set(TRANSIENT)
    if session.cfg.get("private_template") and session.cfg.get("mod_selection"):
        names.update(("Mods", "Replay"))
        manifest = json.loads(_private(path / ".sandbox/manifest.json").read_text(encoding="utf-8"))
        if "CrashDNF2.cra" not in manifest["files"]:
            names.add("CrashDNF2.cra")
    for directory in (path, _private(path / "plugin")):
        if directory.is_dir():
            names.update(item.relative_to(path).as_posix() for item in directory.iterdir()
                         if item.suffix.lower() in (".log", ".dmp") or item.name == "LagLog.txt")
    count = 0
    for key in names:
        src = _private(path / key)
        if src.exists():
            dest = output / key
            _private(dest.parent).mkdir(exist_ok=True)
            if _private(dest).exists():
                raise ValueError("Client archive already exists")
            src.rename(dest)
            count += 1
    return count
