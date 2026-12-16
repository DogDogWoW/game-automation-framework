"""Export Framework knowledge from a fixed Git commit."""

import argparse
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
from posixpath import normpath
import re
import subprocess
from urllib.parse import quote, unquote, urlsplit


REPO = Path(__file__).resolve().parents[1]
REPOSITORY = "game-automation-framework"


def git(*args):
    return subprocess.run(("git", *args), cwd=REPO, check=True, capture_output=True).stdout


def repo_path(raw):
    path = PurePosixPath(raw)
    if path.is_absolute() or ".." in path.parts or ":" in raw or "\\" in raw or path.as_posix() != raw:
        raise ValueError(f"Invalid repository path {raw!r}")
    return path


LINK = re.compile(r"\]\(([^)\s]+)\)")


def document_links(name, data, packaged, *, tracked=(), commit=None):
    """Keep knowledge bodies byte-exact. Only support pages can link out to source."""
    def resolve(match):
        url = urlsplit(match[1])
        if url.scheme or url.netloc or not url.path:
            return match[0]
        target = repo_path(normpath((PurePosixPath(name).parent / unquote(url.path)).as_posix())).as_posix()
        if target in packaged:
            return match[0]
        if commit is None or target not in tracked:
            raise ValueError(f"Missing knowledge link: {name} -> {target}")
        link = f"https://github.com/DogDogWoW/{REPOSITORY}/blob/{commit}/{quote(target)}"
        if url.query:
            link += "?" + url.query
        if url.fragment:
            link += "#" + quote(unquote(url.fragment))
        return "](" + link + ")"

    return LINK.sub(resolve, data.decode("utf-8")).encode("utf-8")


def export(commit, version, output):
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit):
        raise ValueError("--commit requires a Git commit SHA")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?", version):
        raise ValueError("--version requires a package version")
    commit = git("rev-parse", "--verify", f"{commit}^{{commit}}").decode("ascii").strip()
    tree = set()
    for entry in git("ls-tree", "-rz", commit).split(b"\0"):
        if entry.startswith((b"100644 blob ", b"100755 blob ")):
            tree.add(entry.split(b"\t", 1)[1].decode("utf-8"))

    def read(path):
        if path not in tree:
            raise ValueError(f"{path} is not a tracked document in {commit}")
        return git("show", f"{commit}:{path}")

    def encode(value):
        return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    manifest = json.loads(read("knowledge/package.json"))
    manifest["package"]["version"] = version
    manifest["source"] = {"repository": REPOSITORY, "commit": commit}
    documents = manifest.pop("source_documents", [])
    files = {"manifest.yaml": encode(manifest)}
    bodies = set()
    for value in documents:
        document = repo_path(value).as_posix()
        if not document.startswith("docs/"):
            raise ValueError(f"Expected a document under docs/ for {value}")
        files[document] = read(document)
    for item in manifest["contents"]:
        path = repo_path(item["path"])
        if path.parent != PurePosixPath("units") or path.suffix != ".yaml":
            raise ValueError(f"Invalid unit destination {path}")
        unit = json.loads(read(f"knowledge/{path.with_suffix('.json')}"))
        if item["knowledge_ids"] != [unit["id"]]:
            raise ValueError(f"Manifest and unit disagree on ID for {path}")
        source = repo_path(unit["content"]["path"]).as_posix()
        if not source.startswith("docs/"):
            raise ValueError(f"Expected a document under docs/ for {path}")
        raw = read(source)
        unit["governance"]["source_refs"] = [{
            "repository": REPOSITORY, "commit": commit, "path": source, "content_hash": sha256(raw).hexdigest(),
        }]
        bodies.add(source)
        files[source] = raw
        files[path.as_posix()] = encode(unit)
    for name in files:
        if name.endswith(".md"):
            files[name] = document_links(name, files[name], files, tracked=tree,
                                         commit=None if name in bodies else commit)
    output.mkdir(parents=True, exist_ok=False)
    for name, data in files.items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        export(args.commit, args.version, args.output)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
