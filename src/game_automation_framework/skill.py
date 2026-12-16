"""Expose the local Agent Skill without configuring the host."""
from pathlib import Path
from tempfile import TemporaryDirectory

_root = Path(__file__).resolve().with_name("_bundled")
if not _root.is_dir():
    _root = Path(__file__).resolve().parents[2]
BUNDLED_SKILL = _root / "skills/game-automation-framework"


def skill(output: Path | None, dry_run: bool) -> dict:
    names = ("SKILL.md", "knowledge.toml", "references/工具与命令行.md", "references/验证与证据.md")
    files = {name: (BUNDLED_SKILL / name).read_bytes() for name in names}
    folder = BUNDLED_SKILL if output is None else output.absolute() / BUNDLED_SKILL.name
    if folder.exists():
        if not all((folder / name).is_file() and (folder / name).read_bytes() == data
                   for name, data in files.items()):
            raise ValueError(f"目标已有不同内容，请另选输出目录 {folder}")
    elif not dry_run:
        folder.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=folder.parent) as tmp:
            staged = Path(tmp) / folder.name
            for name, data in files.items():
                dest = staged / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            staged.rename(folder)
    return {"path": str(folder), "files": list(files), "dry_run": dry_run}
