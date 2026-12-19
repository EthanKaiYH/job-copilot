"""TCA 确定性清点（计划 §7.3）。

只回答"代码里有什么"：入口结构、依赖清单、符号（Python 走 ast，JS/Vue 走
正则级提取）、测试文件名、README 上下文。不做语义判断——语义归 LLM 知识点
候选（§7.4）与评估（Phase 3）。

三条纪律：
- README 只登记为上下文，is_context_only=True，永远不作为实现证据（§7.3 R5）。
- 行号不可确认时禁止猜测：Python 走 ast 能拿到精确行范围；正则提取拿不到
  结束行时用 None，登记为"行范围不可确认"。
- 测试文件存在 ≠ 测试通过：只登记文件名与用例名，不做任何通过性判断（R4）。
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

PYTHON_SUFFIXES = {".py"}
JS_SUFFIXES = {".js", ".mjs", ".cjs"}
TS_SUFFIXES = {".ts", ".tsx", ".jsx", ".vue"}
TEST_NAME_RE = re.compile(
    r"^(?:test|tests|spec|specs)[-_/]|(?:^|[/\\])(?:test|tests)[-_/]|"
    r"^(?:.+)[-_](?:test|spec)\.(?:py|js|ts|jsx|tsx)$",
    re.IGNORECASE,
)
README_NAME_RE = re.compile(r"^readme", re.IGNORECASE)

# 依赖清单文件
DEPS_FILES = {
    "requirements.txt",
    "requirements-dev.txt",
    "pyproject.toml",
    "package.json",
    "package-lock.json",
    "go.mod",
    "pom.xml",
    "Cargo.toml",
}

MAX_SYMBOLS_PER_FILE = 200
MAX_DEPS_PER_FILE = 200
README_CONTEXT_CHARS = 4000


class InventoryError(Exception):
    """清点失败（超大文件、编码问题等），不中断整体扫描。"""


@dataclass
class Symbol:
    name: str
    kind: str  # class | function | method | import | js_symbol
    line_start: int
    line_end: int | None  # 正则提取拿不到结束行时为 None（禁猜）
    decorators: list[str] = field(default_factory=list)
    args: list[str] = field(default_factory=list)
    parse_error: bool = False  # True = 该文件语法解析失败，符号为正则兜底产物


@dataclass
class InventoryFile:
    path: str
    size: int
    language: str  # python | js | ts | vue | text | other
    is_test: bool
    is_readme: bool
    is_context_only: bool
    symbols: list[Symbol] = field(default_factory=list)


@dataclass
class Inventory:
    files: list[InventoryFile] = field(default_factory=list)
    readme_contexts: dict[str, str] = field(default_factory=dict)
    deps: dict[str, list[str]] = field(default_factory=dict)
    stats: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "files": [
                {
                    "path": f.path,
                    "size": f.size,
                    "language": f.language,
                    "is_test": f.is_test,
                    "is_readme": f.is_readme,
                    "is_context_only": f.is_context_only,
                    "symbols": [
                        {
                            "name": s.name,
                            "kind": s.kind,
                            "line_start": s.line_start,
                            "line_end": s.line_end,
                            "decorators": s.decorators,
                            "args": s.args,
                            "parse_error": s.parse_error,
                        }
                        for s in f.symbols
         ],
                }
                for f in self.files
            ],
            "readme_contexts": self.readme_contexts,
            "deps": self.deps,
            "stats": self.stats,
        }


def _read_text(path: Path, max_bytes: int) -> str:
    raw = path.read_bytes()[:max_bytes]
    for encoding in ("utf-8", "utf-8-sig", "gbk", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _classify(path: Path) -> tuple[str, bool, bool]:
    name = path.name.lower()
    is_test = bool(TEST_NAME_RE.search(name)) or (
        len(path.parts) > 1 and path.parts[-2].lower() == "tests"
    )
    is_readme = bool(README_NAME_RE.match(name))
    suffix = path.suffix.lower()
    if suffix in PYTHON_SUFFIXES:
        language = "python"
    elif suffix in JS_SUFFIXES:
        language = "js"
    elif suffix in TS_SUFFIXES:
        language = "vue" if suffix == ".vue" else "ts"
    elif path.name in DEPS_FILES:
        language = "text"
    else:
        language = "text" if suffix in {".md", ".txt", ".json", ".toml", ".xml", ".mod"} else "other"
    return language, is_test, is_readme


def _extract_python_symbols(text: str, path: str) -> tuple[list[Symbol], bool]:
    """AST 提取：精确行范围；语法错误时正则兜底并标记 parse_error。"""
    symbols: list[Symbol] = []
    parse_error = False
    try:
        tree = ast.parse(text)
    except SyntaxError:
        parse_error = True
        symbols.extend(_regex_python_fallback(text, path))
        return symbols, parse_error

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            symbols.append(
                Symbol(
                    name=node.name,
                    kind="class",
                    line_start=node.lineno,
                    line_end=node.end_lineno,
                    decorators=[ast.unparse(d) for d in node.decorator_list],
                )
            )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(
                Symbol(
                    name=node.name,
                    kind="function",
                    line_start=node.lineno,
                    line_end=node.end_lineno,
                    decorators=[ast.unparse(d) for d in node.decorator_list],
                    args=[a.arg for a in node.args.args],
                )
            )
        elif isinstance(node, ast.Import):
            names = [a.name for a in node.names]
            symbols.append(Symbol(name=", ".join(names), kind="import", line_start=node.lineno, line_end=node.end_lineno))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names = [a.name for a in node.names]
            symbols.append(
                Symbol(
                    name=f"from {module} import {', '.join(names)}",
                    kind="import",
                    line_start=node.lineno,
                    line_end=node.end_lineno,
                )
            )
    return _cap_symbols(symbols), parse_error


def _regex_python_fallback(text: str, path: str) -> list[Symbol]:
    """AST 失败时的正则级提取（声明非完整解析，行范围不可确认 → line_end=None）。"""
    symbols: list[Symbol] = []
    for match in re.finditer(r"^\s*(?:async\s+def|def)\s+([A-Za-z_]\w*)", text, re.M):
        symbols.append(Symbol(name=match.group(1), kind="function", line_start=text[: match.start()].count("\n") + 1, line_end=None))
    for match in re.finditer(r"^\s*class\s+([A-Za-z_]\w*)", text, re.M):
        symbols.append(Symbol(name=match.group(1), kind="class", line_start=text[: match.start()].count("\n") + 1, line_end=None))
    return _cap_symbols(symbols)


def _extract_js_symbols(text: str) -> list[Symbol]:
    """JS/Vue/TS 正则级符号提取：声明级，非完整语法解析（§7.3）。"""
    symbols: list[Symbol] = []
    patterns = [
        (r"\bfunction\s*([A-Za-z_$][\w$]*)\s*\(", "function"),
        (r"\bclass\s+([A-Za-z_$][\w$]*)", "class"),
        (r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=", "js_symbol"),
    ]
    for pattern, kind in patterns:
        for match in re.finditer(pattern, text):
            line = text[: match.start()].count("\n") + 1
            symbols.append(Symbol(name=match.group(1), kind=kind, line_start=line, line_end=None))
    return _cap_symbols(symbols)


def _cap_symbols(symbols: list[Symbol]) -> list[Symbol]:
    return symbols[:MAX_SYMBOLS_PER_FILE]


def _extract_deps(path: Path, text: str) -> list[str]:
    """依赖清单：只登记包名，不解析版本语义。"""
    name = path.name
    if name == "requirements.txt" or name == "requirements-dev.txt":
        deps = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("-"):
                continue
            pkg = re.split(r"[<>=!~\[]", line)[0].strip()
            if pkg and len(deps) < MAX_DEPS_PER_FILE:
                deps.append(pkg)
        return deps
    if name == "package.json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return []
        deps = []
        for section in ("dependencies", "devDependencies", "peerDependencies"):
            for pkg in (data.get(section) or {}):
                if len(deps) < MAX_DEPS_PER_FILE:
                    deps.append(pkg)
        return deps
    if name == "pyproject.toml":
        deps = []
        in_deps = False
        for line in text.splitlines():
            if re.match(r"^\[(?:project\.)?optional-dependencies\]", line):
                in_deps = True
                continue
            if line.startswith("["):
                in_deps = False
                continue
            if in_deps:
                pkg = re.split(r"[<>=!~ ]", line.strip())[0]
                if pkg and len(deps) < MAX_DEPS_PER_FILE:
                    deps.append(pkg)
        return deps
    if name == "go.mod":
        return [m.group(1) for m in re.finditer(r"^\t(\S+)", text, re.M)][:MAX_DEPS_PER_FILE]
    return []


def build_inventory(root: Path, *, max_file_bytes: int, max_files: int) -> Inventory:
    """遍历解压目录做确定性清点。敏感/排除文件在解压阶段已过滤，这里再兜底。"""
    inventory = Inventory()
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        parts = rel.split("/")
        if parts[0] in {".git", "node_modules", ".venv", "__pycache__"}:
            continue
        name = path.name
        if name in {".env", ".npmrc"} or name.lower().endswith((".pem", ".key", ".p12")):
            continue

        language, is_test, is_readme = _classify(path)
        inv_file = InventoryFile(
            path=rel,
            size=path.stat().st_size,
            language=language,
            is_test=is_test,
            is_readme=is_readme,
            is_context_only=is_readme,
        )

        if path.name in DEPS_FILES:
            try:
                deps = _extract_deps(path, _read_text(path, max_file_bytes))
            except OSError:
                deps = []
            inventory.deps[rel] = deps
            inventory.files.append(inv_file)
            continue

        if language in {"python", "js", "ts", "vue"}:
            try:
                text = _read_text(path, max_file_bytes)
            except OSError:
                inventory.stats["read_errors"] = inventory.stats.get("read_errors", 0) + 1
                continue
            if language == "python":
                symbols, parse_error = _extract_python_symbols(text, rel)
                if parse_error:
                    inventory.stats["python_parse_errors"] = (
                        inventory.stats.get("python_parse_errors", 0) + 1
                    )
            else:
                symbols = _extract_js_symbols(text)
            inv_file.symbols = symbols
        elif is_readme and language == "text":
            # README 上下文：只登记摘要，供知识点候选参考，永远不是实现证据
            try:
                inventory.readme_contexts[rel] = _read_text(path, README_CONTEXT_CHARS)
            except OSError:
                pass

        inventory.files.append(inv_file)
        if len(inventory.files) >= max_files:
            inventory.stats["files_truncated"] = max_files
            break

    inventory.stats["files"] = len(inventory.files)
    inventory.stats["test_files"] = sum(1 for f in inventory.files if f.is_test)
    inventory.stats["python_files"] = sum(1 for f in inventory.files if f.language == "python")
    inventory.stats["js_ts_files"] = sum(
        1 for f in inventory.files if f.language in {"js", "ts", "vue"}
    )
    inventory.stats["symbols"] = sum(len(f.symbols) for f in inventory.files)
    return inventory


def diff_inventories(old: Inventory, new: Inventory) -> dict:
    """新旧快照比较（§7.4）：新增/移除/变化的文件与符号。"""
    old_files = {f.path: f for f in old.files}
    new_files = {f.path: f for f in new.files}
    added = sorted(set(new_files) - set(old_files))
    removed = sorted(set(old_files) - set(new_files))
    changed = []
    for path in sorted(set(old_files) & set(new_files)):
        if old_files[path].symbols != new_files[path].symbols:
            changed.append(path)
    return {
        "added_files": added,
        "removed_files": removed,
        "changed_files": changed,
        "added_file_count": len(added),
        "removed_file_count": len(removed),
        "changed_file_count": len(changed),
    }
