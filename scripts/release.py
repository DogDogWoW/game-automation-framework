
"""Build, inspect and verify the release artifacts in an isolated directory."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import platform
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import urlopen
import zipfile


ROOT = Path(__file__).resolve().parents[1]
COMPONENT = "framework"
PROJECT = "game-automation-framework"
PROVIDES = {"framework_api": "1.0"}
REQUIRES = {"agent_api": "1.2", "knowledge_api": "v1", "knowledge_schema": "1.0", "dnf_contracts": "1.0"}
MANIFEST = f"{COMPONENT}-manifest.json"
WINDOWS_PLATFORM = "windows-x64"


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def safe_path(name: str) -> PurePosixPath:
    relative = PurePosixPath(name)
    if (relative.is_absolute() or not relative.parts or ".." in relative.parts
            or any(char in name for char in "\\:\x00")):
        raise ValueError(f"Invalid archive path: {name!r}")
    return relative


def snapshot(dest: Path, worktree: bool) -> None:
    if worktree:
        files = git("ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\0")
        for raw in set(files) - {b""}:
            name = safe_path(raw.decode("utf-8"))
            source = ROOT.joinpath(*name.parts)
            if not source.resolve().is_relative_to(ROOT):
                raise ValueError(f"File outside repository: {name}")
            if source.is_file() and not source.is_symlink():
                target = dest.joinpath(*name.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
    else:
        with tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", "HEAD"))) as archive:
            for entry in archive.getmembers():
                name = safe_path(entry.name)
                target = dest.joinpath(*name.parts)
                if entry.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif entry.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(entry) as source, target.open("wb") as stream:
                        shutil.copyfileobj(source, stream)
                else:
                    raise ValueError(f"Unexpected Git archive member: {entry.name}")


def normalize_sdist(path: Path, epoch: int) -> None:
    """Remove local user, group and timestamps from the source archive."""
    tmp = path.with_suffix(".tmp")
    with tarfile.open(path) as src, tmp.open("wb") as dst:
        with gzip.GzipFile(fileobj=dst, filename="", mode="wb", mtime=epoch) as gz:
            with tarfile.open(fileobj=gz, mode="w") as tar:
                for entry in src.getmembers():
                    safe_path(entry.name)
                    if not (entry.isdir() or entry.isfile()):
                        raise ValueError(f"Unexpected source archive member: {entry.name}")
                    entry.uid = entry.gid = 0
                    entry.uname = entry.gname = ""
                    entry.mtime = epoch
                    entry.pax_headers = {}
                    payload = src.extractfile(entry) if entry.isfile() else None
                    tar.addfile(entry, payload)
    tmp.replace(path)


def prepare_readme(source: Path, repository: str, tag: str) -> None:
    """Resolve repository links for PyPI in the staged source only."""
    def resolve(match):
        url = urlsplit(match[1])
        if url.scheme or url.netloc or not url.path:
            return match[0]
        path = safe_path(unquote(url.path))
        if not (source / path).is_file():
            raise ValueError(f"Missing README target: {path}")
        target = f"https://github.com/{repository}/blob/{tag}/{quote(path.as_posix())}"
        if url.query:
            target += "?" + url.query
        if url.fragment:
            target += "#" + quote(unquote(url.fragment))
        return "](" + target + ")"

    readme = source / "README.md"
    text = re.sub(r"\]\(([^)\s]+)\)", resolve, readme.read_text(encoding="utf-8"))
    readme.write_text(text, encoding="utf-8", newline="\n")


def build(output: Path, worktree: bool, repository: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Invalid source repository")
    if sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"} or sys.version_info[:2] != (3, 11):
        raise ValueError("The initial release requires Windows x64 and Python 3.11")
    if output.resolve().is_relative_to(ROOT):
        raise ValueError("Release output must be outside the source repository")
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("Release output directory must be empty")
    commit = git("rev-parse", "HEAD").decode("ascii").strip()
    epoch = int(git("show", "-s", "--format=%ct", commit))
    with tempfile.TemporaryDirectory(prefix="release-", dir=output.parent) as temporary:
        stage = Path(temporary)
        snapshot(stage / "source", worktree)
        source = stage / "source"
        config = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))
        version = config["project"]["version"]
        if config["project"]["name"] != PROJECT or not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise ValueError("Invalid project name or stable release version")
        tag = f"v{version}"
        if not worktree:
            if git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}").decode().strip() != commit:
                raise ValueError(f"Checked out commit does not match {tag}")
            event_tag = os.environ.get("GITHUB_REF_NAME")
            if os.environ.get("GITHUB_ACTIONS") == "true" and (
                os.environ.get("GITHUB_REF_TYPE") != "tag" or event_tag != tag
            ):
                raise ValueError(f"Expected a tag event for {tag}")
        prepare_readme(source, repository, tag)
        env = {**os.environ, "SOURCE_DATE_EPOCH": str(epoch)}
        env.pop("PYTHONPATH", None)
        subprocess.run(
            [sys.executable, "-c",
             "import sys; from setuptools.build_meta import build_sdist, build_wheel; "
             "output = sys.argv[1]; build_sdist(output); build_wheel(output)", str(output)],
            cwd=source, env=env, check=True,
        )
        sdist, = output.glob("*.tar.gz")
        wheel, = output.glob("*.whl")
        normalize_sdist(sdist, epoch)
        lock = output / f"{COMPONENT}-requirements.lock"
        shutil.copyfile(source / "requirements.lock", lock)
        files = {"wheel": wheel, "sdist": sdist, "requirements": lock}
        knowledge = output / "framework-knowledge.zip"
        exported = stage / "knowledge"
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/export_knowledge.py"), "--commit", commit,
             "--version", version, "--output", str(exported)],
            env=env, check=True,
        )
        with zipfile.ZipFile(knowledge, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for file in sorted(path for path in exported.rglob("*") if path.is_file()):
                info = zipfile.ZipInfo(file.relative_to(exported).as_posix(),
                                       time.gmtime(max(epoch, 315532800))[:6])
                archive.writestr(info, file.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
        files["knowledge"] = knowledge
    base_url = f"https://github.com/{repository}/releases/download/{tag}"
    record = {
        "schema_version": "1.0", "component": COMPONENT, "candidate": worktree,
        "platform": WINDOWS_PLATFORM, "version": version, "tag": tag, "commit": commit,
        "provides": PROVIDES, "requires": REQUIRES,
        "assets": [
            {"id": key, "name": file.name, "size": file.stat().st_size, "sha256": digest(file),
             "url": f"{base_url}/{file.name}"}
            for key, file in files.items()
        ],
        "provenance": {"repository": repository, "signer_workflow": ".github/workflows/release.yml"},
    }
    manifest = output / MANIFEST
    manifest.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (output / "SHA256SUMS").write_text(
        "".join(f"{digest(file)}  {file.name}\n" for file in sorted([*files.values(), manifest])),
        encoding="utf-8",
    )
    verify(output, official=not worktree)


def inspect_archive(path: Path) -> None:
    # Stop absolute paths accidentally picked up from the builder. Repository-wide
    # source checks run separately before generating release artifacts.
    needles = {
        str(value).encode(encoding).lower()
        for value in (ROOT, Path.home(), Path(tempfile.gettempdir()))
        if len(str(value)) > 5
        for value in (str(value), value.as_posix())
        for encoding in ("utf-8", "utf-16-le")
    }

    def check(name: str, data: bytes) -> None:
        relative = safe_path(name)
        if {".git", ".env", "__pycache__"} & set(relative.parts) or relative.suffix in {
            ".pdb", ".pyc", ".log", ".sqlite", ".sqlite3",
        }:
            raise ValueError(f"Unpublishable file: {name}")
        if name.endswith((".dist-info/METADATA", "/PKG-INFO")):
            if re.search(rb"\]\((?!https?://|#)[^)]+\)", data):
                raise ValueError(f"Relative link in published description: {name}")
        if any(needle in data.lower() for needle in needles):
            raise ValueError(f"Local path in {path.name}: {name}")

    if path.suffix in {".whl", ".zip"}:
        with zipfile.ZipFile(path) as archive:
            if archive.comment:
                check(path.name, archive.comment)
            for member in archive.infolist():
                check(member.filename, member.comment + (archive.read(member) if not member.is_dir() else b""))
    elif path.name.endswith(".tar.gz"):
        with tarfile.open(path) as archive:
            for member in archive.getmembers():
                if member.uname or member.gname or member.uid or member.gid:
                    raise ValueError(f"Build identity in {path.name}: {member.name}")
                if not (member.isdir() or member.isfile()):
                    raise ValueError(f"Unexpected archive member: {member.name}")
                stream = archive.extractfile(member)
                check(member.name, stream.read() if stream else b"")


def verify(output: Path, *, official: bool) -> dict:
    manifest = output / MANIFEST
    record = json.loads(manifest.read_text(encoding="utf-8"))
    if (record["component"] != COMPONENT or record["schema_version"] != "1.0"
            or record["platform"] != WINDOWS_PLATFORM or record["tag"] != f'v{record["version"]}'
            or record["provides"] != PROVIDES or record["requires"] != REQUIRES
            or (official and record["candidate"] is not False)):
        raise ValueError("Invalid release manifest")
    expected = {"wheel", "sdist", "requirements"}
    expected.add("knowledge")
    if {entry["id"] for entry in record["assets"]} != expected or len(record["assets"]) != len(expected):
        raise ValueError("Incomplete release assets")
    files = [manifest]
    for item in record["assets"]:
        name = safe_path(item["name"])
        if name.name != item["name"]:
            raise ValueError("Release asset must be a plain filename")
        path = output / name.name
        if path.stat().st_size != item["size"] or digest(path) != item["sha256"]:
            raise ValueError(f"Asset digest mismatch: {name}")
        inspect_archive(path)
        if item["id"] == "knowledge":
            from export_knowledge import document_links
            with zipfile.ZipFile(path) as archive:
                names = set(archive.namelist())
                for document in names:
                    if document.endswith(".md"):
                        document_links(document, archive.read(document), names)
        files.append(path)
    expected_sums = "".join(f"{digest(file)}  {file.name}\n" for file in sorted(files))
    if (output / "SHA256SUMS").read_text(encoding="utf-8") != expected_sums:
        raise ValueError("Checksum file differs from the release assets")
    if {path.name for path in output.iterdir()} != {file.name for file in files} | {"SHA256SUMS"}:
        raise ValueError("Unexpected files in release directory")
    return record


def verify_pypi(output: Path) -> None:
    record = verify(output, official=True)
    wanted = {
        item["name"]: item["sha256"] for item in record["assets"] if item["id"] in {"wheel", "sdist"}
    }
    url = f'https://pypi.org/pypi/{PROJECT}/{record["version"]}/json'
    for attempt in range(8):
        try:
            with urlopen(url, timeout=20) as response:
                files = json.load(response)["urls"]
            found = {file["filename"]: file["digests"]["sha256"] for file in files}
            for name in wanted.keys() & found.keys():
                if wanted[name] != found[name]:
                    raise ValueError(f"PyPI digest mismatch: {name}")
            if wanted.keys() <= found.keys():
                return
        except HTTPError as error:
            if error.code not in {404, 429, 500, 502, 503, 504}:
                raise
        except URLError:
            if attempt == 7:
                raise
        if attempt < 7:
            time.sleep(10)
    raise ValueError("PyPI has not returned both tested artifacts")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "verify", "verify-pypi"):
        command = sub.add_parser(name)
        command.add_argument("--output", required=True, type=Path)
    sub.choices["build"].add_argument("--worktree", action="store_true")
    sub.choices["build"].add_argument("--repository", default=f"DogDogWoW/{PROJECT}")
    sub.choices["verify"].add_argument("--official", action="store_true")
    args = parser.parse_args()
    output = args.output.resolve()
    try:
        if args.command == "build":
            build(output, args.worktree, args.repository)
        elif args.command == "verify":
            verify(output, official=args.official)
        else:
            verify_pypi(output)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
