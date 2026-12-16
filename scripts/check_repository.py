"""Offline source hygiene checks. Never print a matched secret."""
import argparse
import json
import re
import sys
import tomllib
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
BANNED = set(".exe .dll .pdb .zip .7z .log .jsonl .dmp .pvf .npk .pem .pfx .key .p12 .sqlite .sqlite3 .db .bak .pcap .bin .pyc .whl .tar .gz".split())
SECRET = re.compile(r"(?i)-----BEGIN (?:[A-Z0-9 ]+)?PRIVATE KEY-----|\b(?:gh[pousr]_|github_pat_|sk-)[\w-]{20,}|://[^\s/:]+:[^@\s/]+@")
PATH = re.compile(r"(?i)(?<![\w])[a-z]:[\\/]+[\w.]|/(?:home|Users)/[^/\s]+/|(?:chatgpt|codex)://threads/|chatgpt\.com/c/")
MAIL = re.compile(r"[\w.+-]{1,70}@[\w.-]+\.[a-zA-Z]{2,12}\b")
RETIRED = re.compile(r"(?i)s(?:4a(?:12|21)|5a9|8a7e|5a3)|v(?:24|45|50)")
CLIENT_BUILD = re.compile(r"(?i)(?<!\d)\d+(?:\.\d+){3}-x(?:86|64)\b")
BUILD_SOURCE = "src/game_automation_framework/game_packages/dnf/client_versions/s9a5/__init__.py"
SKIP = {".git", "target", ".venv", "__pycache__", "build", "dist", ".pytest_cache"}
issues = []


def fail(name, why):
    issues.append(f"{name}: {why}")


def check_document(name, document):
    path = (ROOT / document).resolve()
    if not path.is_relative_to(ROOT / "docs") or not path.is_file() or path.suffix != ".md":
        fail(name, "知识来源文档无效")


def examine(name, text):
    path = Path(name)
    parts = {part.lower() for part in path.parts}
    if (path.suffix.lower() in BANNED or path.name.lower().startswith(".env")
            or path.name.lower() in {"endpoint.json", "machine.json", "session.json", "runtime.toml", "principals.json"}
            or name.endswith(".local.toml") or parts & {"logs", "credentials", "captures", ".ssh"}):
        fail(name, "本机文件或未登记材料")
    if "\0" in text:
        fail(name, "二进制数据")
    if name != "LICENSE":
        for rule, why in [(PATH, "本机路径或会话链接"), (SECRET, "疑似凭据"), (RETIRED, "已移除版本")]:
            if rule.search(name + "\n" + text):
                fail(name, why)
        if any(not re.search(r"(?i)@(example\.(?:com|org|net)|[^@]+\.invalid)$", m[0]) for m in MAIL.finditer(text)):
            fail(name, "请复核邮箱")
    if name.endswith((".json", ".toml", ".lock")) and not name.endswith("requirements.lock"):
        try:
            if name.endswith(".json"):
                doc = json.loads(text)
                if name == "knowledge/package.json":
                    for document in doc["source_documents"]:
                        check_document(name, document)
                elif name.startswith("knowledge/units/"):
                    check_document(name, doc["content"]["path"])
            else:
                tomllib.loads(text)
        except (ValueError, KeyError, TypeError) as exc:
            fail(name, "无法解析配置 " + str(getattr(exc, "lineno", "")))
    source = text
    if name == BUILD_SOURCE:
        source = re.sub(r'(?m)^CLIENT_BUILD = "\d+(?:\.\d+){3}-x64"$', "", text, count=1)
    if CLIENT_BUILD.search(name + "\n" + source):
        fail(name, "请引用版本适配器的 CLIENT_BUILD，示例使用占位符")
    if path.suffix.lower() == ".md":
        if name.startswith("docs/") and not re.search(r"[\u4e00-\u9fff]", path.stem):
            fail(name, "文档文件名须使用中文")
        if re.search(r"(?i)(?<![a-z0-9])v[1-9]\d+\b|(?<!\d)(?!127\.0\.0\.1\b)\d+(?:\.\d+){3}(?!\d)", name + "\n" + text):
            fail(name, "请核对文档中的构建号或网络地址")
        body = re.sub(r"```.*?```|`[^`\n]*`", "", text, flags=re.S)
        for target in re.findall(r"\[[^\]\n]*\]\(([^)\n]+)\)", body):
            if target.startswith(("http://", "https://")):
                continue
            url, _, fragment = unquote(target).partition("#")
            dest = (ROOT / path.parent / url).resolve() if url else ROOT / path
            if not dest.is_relative_to(ROOT) or not dest.exists():
                fail(name, "失效或越界的文档链接 " + url)
            elif fragment and dest.suffix == ".md":
                headers = re.findall(r"^#+\s+(.+)$", dest.read_text(encoding="utf-8"), re.M)
                if fragment.lower() not in {re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in headers}:
                    fail(name, "失效的标题锚点 " + fragment)


def sources():
    import os
    import subprocess
    if (ROOT / ".git").exists():
        # Also inspect tracked files that now match ignore rules.
        data = subprocess.check_output(["git", "-C", str(ROOT), "ls-files", "-z", "--cached", "--others", "--exclude-standard"])
        yield from (ROOT / p for p in data.decode().split("\0") if p)
        return
    for base, folders, files in os.walk(ROOT):
        folders[:] = [n for n in folders if n not in SKIP]
        for f in folders + files:
            p = Path(base) / f
            if p.is_file() or p.is_symlink():
                yield p


def architecture():
    import ast
    src = ROOT / "src" / "game_automation_framework"
    if not src.is_dir():
        fail("src", "缺少入口包")
    for path in src.rglob("*.py"):
        rel = path.relative_to(src).as_posix()
        code = path.read_text(encoding="utf-8")
        tree = ast.parse(code, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                names = [(node.module or "") + "." + n.name for n in node.names]
            elif isinstance(node, ast.Import):
                names = [n.name for n in node.names]
            else:
                continue
            for name in names:
                if rel.startswith(("runtime/", "models/", "contracts/", "xui/")) and "client_versions." in name:
                    fail(rel, "公共层不能引用具体版本")
                if "/client_versions/" in rel and "client_versions." in name:
                    version = rel.split("/client_versions/")[1].split("/")[0]
                    target = name.split("client_versions.")[-1].split(".")[0]
                    if re.fullmatch(r"s\d+a\d+[a-z]?", target) and target != version:
                        fail(rel, "禁止跨版本依赖")
                if "/scenarios/" in rel and any(x in name.split(".") for x in ("adapters", "bootstrap")):
                    fail(rel, "场景不得越过端口直接访问驱动")
        if rel.startswith("runtime/") and re.search(r"(?i)\bs\d+a\d+[a-z]?\b", code):
            fail(rel, "公共运行时包含具体版本分支")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--architecture", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        cases = [
            ("README.md", "example" + "@" + "mail.test"),
            ("README.md", "Z" + ":/sample/config"),
            ("x.py", "sk-" + "x" * 24),
            ("README.md", ".".join(("99", "1", "2", "3"))),
            ("machine.json", "{}"),
        ]
        for name, text in cases:
            examine(name, text)
            if not issues:
                sys.exit("未拦截反例 " + name)
            issues.clear()
        print(f"{len(cases)} 项模拟违规均已拦截")
        return
    if args.architecture:
        architecture()
    else:
        for name in ("README.md", "docs/文档导航.md", "AGENTS.md", "LICENSE", "CONTRIBUTING.md", "SECURITY.md", "THIRD_PARTY_NOTICES.md"):
            if not (ROOT / name).is_file():
                fail(name, "缺少交付文件")
        count = 0
        for p in sources():
            name = p.relative_to(ROOT).as_posix()
            count += 1
            if not p.is_file() or p.is_symlink() or p.resolve() != p or getattr(p.lstat(), "st_file_attributes", 0) & 1024:
                fail(name, "链接或非常规文件")
                continue
            try:
                examine(name, p.read_text(encoding="utf-8-sig"))
            except UnicodeError:
                fail(name, "非 UTF-8")
        print(f"检查 {count} 个文件")
    if issues:
        sys.exit("\n".join(issues))
    print("检查通过")


if __name__ == "__main__":
    main()
