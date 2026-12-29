"""
静态检查公开工作树的隐私、运行产物和零第三方运行依赖约束。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import ast
import ipaddress
import os
import re
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCOPES = tuple(map(Path, (".gitignore", "pyproject.toml", "README.md", "src/easy_memory", "tests", "scripts", "docs", "skills/easy-memory")))
METADATA = {Path("pyproject.toml"), Path("src/easy_memory/defaults.toml")}
PRIVATE_DIRS = {".git", ".easy-memory", ".t3", ".codex", ".qoder", ".gemini", "__pycache__", ".pytest_cache",
                ".mypy_cache", ".ruff_cache", ".venv", "logs", "transcripts", "views", "launchagents"}
ARTIFACT = re.compile(r"(?:\.sqlite[0-9]*(?:-[a-z]+)?|\.db(?:-(?:wal|shm|journal))?|\.log(?:\.\d+)?|\.(?:pyc|pyo))$", re.I)
PERSONAL_PATH = re.compile(r"(?:/(?:Users|home)/[\w.-]+|[A-Z]:(?:\\+|/)Users(?:\\+|/)[\w.-]+|/(?:private/)?var/folders/[\w.-]+/)", re.I)
TOKEN = re.compile(r"\b(?:sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9]{16,}|xox[baprs]-[a-z0-9-]{12,}|akia[a-z0-9]{16}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]+)\b", re.I)
BEARER = re.compile(r"\b(?:authorization[\"']?\s*[:=]\s*[\"']?bearer[ \t]+([a-z0-9._+/=-]+)"
                    r"|bearer[ \t]+([a-z0-9][a-z0-9._+/=-]{7,}))\b", re.I)
SECRET_VALUE = re.compile(r"\b(?:api[_-]?key|password|client[_-]?secret|access[_-]?token|proxy[_-]?password)[\"']?\s*[:=]\s*([\"'])([^\"']+)\1", re.I)
URL_HOST = re.compile(r"\b[a-z][a-z0-9+.-]*://([^\s/`\"'<>(){},;?#]+)", re.I)
INTERNAL_HOST = re.compile(r"(?<![\w.-])(?:[a-z0-9-]+\.)+(?:internal|intranet|intra|corp|lan|local)(?![\w.-])", re.I)
PRIVATE_ID = re.compile(r"\b(?:project|workspace|tenant|thread)[_-]id[\"']?\s*[:=]\s*[\"'](?:[0-9a-f]{24,}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9A-HJKMNP-TV-Z]{26})[\"']", re.I)


def iter_public_files(root: Path):
    """
    合并 Git 所列路径与实际公开目录，不跟随链接或进入运行数据目录。

    @param root 当前检出的仓库，测试使用独立临时仓。
    @return 相对路径与路径问题码；无问题时可读取常规文本。
    @throws OSError 或 subprocess.SubprocessError Git 列表不可用。
    """
    git = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                         cwd=root, env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
                         capture_output=True, timeout=10, check=True)
    listed = {Path(os.fsdecode(name)) for name in git.stdout.split(b"\0") if name}
    seeds = set(SCOPES) | {path for path in listed if ".." not in path.parts and any(path.is_relative_to(s) for s in SCOPES)}
    pending = sorted(seeds, key=lambda path: (len(path.parts), path.as_posix()), reverse=True)
    seen, blocked = set(), set()
    while pending:
        path = pending.pop()
        if path in seen or any(parent in blocked for parent in path.parents):
            continue
        seen.add(path)
        for parent in reversed(path.parents):
            if parent != Path(".") and (root / parent).is_symlink():
                blocked.add(parent)
                yield parent, "UNSAFE_PATH"
                break
        else:
            try:
                mode = (root / path).lstat().st_mode
                name = path.name.casefold()
                env_file = name == ".env" or name.startswith(".env.") and name not in {".env.example", ".env.sample"}
                if stat.S_ISLNK(mode) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    blocked.add(path)
                    yield path, "UNSAFE_PATH"
                elif (name in PRIVATE_DIRS or name in {"config.toml", "l0.md", "brief.md", "health.json", "writer.lock", ".ds_store"}
                      or name.startswith(".emem-") or env_file or ARTIFACT.search(name)):
                    blocked.add(path)
                    yield path, "RUN_ARTIFACT"
                elif stat.S_ISDIR(mode):
                    pending.extend(child.relative_to(root) for child in (root / path).iterdir())
                else:
                    yield path, None
            except FileNotFoundError:
                continue
            except OSError:
                blocked.add(path)
                yield path, "READ_FAILED"


def check_private_literals(text: str, accounts: re.Pattern | None) -> set[str]:
    """
    检查单行或文件名，只返回命中规则，不返回匹配原文。

    @param text 源码行或公开相对路径。
    @param accounts 动态生成的本机账号规则。
    @return 可去重的稳定问题码集合。
    """
    issues = set()
    if PERSONAL_PATH.search(text):
        issues.add("PERSONAL_PATH")
    if accounts and accounts.search(text):
        issues.add("PERSONAL_ACCOUNT")
    if re.search(r"-{5}BEGIN [A-Z ]*PRIVATE KEY-{5}", text) or TOKEN.search(text):
        issues.add("PLAINTEXT_SECRET")
    for pattern in (BEARER, SECRET_VALUE):
        for match in pattern.finditer(text):
            value = match.group(match.lastindex)
            if value.casefold() not in {"example", "placeholder", "redacted", "[已脱敏]"} and not value.startswith(("${", "<", "example-")):
                issues.add("PLAINTEXT_SECRET")
    if INTERNAL_HOST.search(text):
        issues.add("PRIVATE_HOST")
    for authority in URL_HOST.findall(text):
        if "@" in authority:
            if ":" in authority.rsplit("@", 1)[0]:
                issues.add("PLAINTEXT_SECRET")
            authority = authority.rsplit("@", 1)[1]
        host = (authority[1:].partition("]")[0] if authority.startswith("[") else authority.partition(":")[0]).casefold()
        if host in {"localhost", "example.invalid"} or host.endswith(".example.invalid"):
            continue
        try:
            if ipaddress.ip_address(host).is_loopback:
                continue
        except ValueError:
            if "." not in host:
                continue
        issues.add("PRIVATE_HOST")
    if PRIVATE_ID.search(text):
        issues.add("PRIVATE_ID")
    return issues


def check_dependency_policy(path: Path, text: str):
    """
    校验生产依赖声明、运行包的静态导入及默认蒸馏器。

    @param path 相对公开文件名。
    @param text 已解码的配置或源码。
    @return 问题行号与原因码的迭代器；文件级问题用第 1 行。
    """
    if path in METADATA:
        try:
            raw = tomllib.loads(text)
        except ValueError:
            yield 1, "INVALID_TOML"
            return
        if path.name == "pyproject.toml":
            project = raw.get("project", {})
            if (not isinstance(project, dict) or project.get("dependencies") != []
                    or project.get("optional-dependencies")):
                yield 1, "PRODUCTION_DEPENDENCIES"
        else:
            distill = raw.get("distill", {})
            if not isinstance(distill, dict) or distill.get("provider") != "rule_only" or "external_projects" in distill:
                yield 1, "EXTERNAL_DEFAULT"
    if not path.is_relative_to("src/easy_memory") or path.suffix != ".py":
        return
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        yield exc.lineno or 1, "INVALID_PYTHON"
        return
    allowed = sys.stdlib_module_names | {"__future__", "easy_memory"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names = (node.module or "",)
        else:
            continue
        if any(name.partition(".")[0] not in allowed for name in names):
            yield node.lineno, "THIRD_PARTY_IMPORT"


def main() -> int:
    """
    按稳定次序给出只含相对文件、行号及原因的安全诊断；不读取运行配置。

    @return 零表示公开工作树通过检查，非零表示未通过。
    """
    names = {os.environ.get(key, "").casefold() for key in ("USER", "LOGNAME", "USERNAME")} | {Path.home().name.casefold()}
    names -= {"", "root", "runner", "user", "users", "admin", "administrator"}
    accounts = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, sorted(names))) + r")(?!\w)", re.I) if names else None
    problems, files = set(), set()
    try:
        for path, path_code in iter_public_files(ROOT):
            name = path.as_posix()
            private_name = check_private_literals(name, accounts)
            if private_name or any(not char.isprintable() or char == ":" for char in name):
                problems.update((".public-path", 1, reason) for reason in private_name or {"UNSAFE_PATH"})
                continue
            if path_code:
                problems.add((name, 1, path_code))
                continue
            files.add(path)
            try:
                text = (ROOT / path).read_bytes().decode("utf-8")
            except UnicodeError:
                problems.add((name, 1, "INVALID_ENCODING"))
                continue
            except OSError:
                problems.add((name, 1, "READ_FAILED"))
                continue
            if "\0" in text:
                problems.add((name, 1, "RUN_ARTIFACT" if text.startswith("SQLite format 3") else "INVALID_ENCODING"))
                continue
            for line_no, line in enumerate(text.splitlines(), 1):
                issues = check_private_literals(line, accounts)
                if line != line.rstrip():
                    issues.add("TRAILING_WHITESPACE")
                problems.update((name, line_no, issue) for issue in issues)
            problems.update((name, line_no, issue) for line_no, issue in check_dependency_policy(path, text))
    except (OSError, subprocess.SubprocessError):
        problems.add((".", 1, "GIT_LIST_FAILED"))
    problems.update((path.as_posix(), 1, "MISSING_METADATA") for path in METADATA - files)
    if problems:
        for name, line_no, issue in sorted(problems):
            print(f"{name}:{line_no}:{issue}")
        return 1
    print(f"PUBLIC_CHECK_OK files={len(files)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
