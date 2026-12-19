"""TCA 项目 ZIP 安全解压（计划 §7.2）。

只信结构、不信内容：ZIP 是不可信输入，任何 entry 都可能带路径穿越、
软链接或 zip 炸弹特征。解压前逐 entry 校验，全部通过才写盘；
任一硬性违规直接整体拒绝（不写半个包）。

不执行解压出的任何代码——解压目录只供清点读取。
"""

from __future__ import annotations

import io
import logging
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

# 排除目录（§7.2）：版本库/依赖/缓存/环境，与内容无关，整目录跳过
EXCLUDED_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".idea",
    ".vscode",
    "dist",
    "build",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".gradle",
    "target",  # Rust/Java 构建产物
}

# 敏感文件（§13.2）：密钥与凭据一律不落地、不入库
SENSITIVE_FILE_NAMES = {
    ".env",
    ".npmrc",
    ".netrc",
    ".git-credentials",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
}
SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore", ".jks", ".p7b")


class ZipSafetyError(Exception):
    """ZIP 未通过安全校验（含具体原因）。"""


@dataclass
class ExtractedFile:
    path: str  # 相对解压根目录的 posix 路径
    size: int


@dataclass
class ExtractResult:
    root: Path
    files: list[ExtractedFile] = field(default_factory=list)
    skipped_sensitive: list[str] = field(default_factory=list)
    skipped_excluded: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _normalize_entry_name(name: str) -> str:
    """把 entry 名归一成相对 posix 路径；绝对路径与 .. 一律判违规。

    注意：先对原始名判根/盘符（Windows 上 normpath 会把前导 / 吃掉，
    直接归一就漏掉了根路径攻击），再剥离分隔符。
    """
    raw = name.replace("\\", "/")
    if raw.startswith("/") or raw.startswith("//"):
        raise ZipSafetyError(f"非法 entry 名（绝对路径）：{name!r}")
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        raise ZipSafetyError(f"非法 entry 名（绝对路径）：{name!r}")
    cleaned = raw.strip("/")
    if not cleaned:
        raise ZipSafetyError(f"非法 entry 名（空路径）：{name!r}")
    parts = [p for p in cleaned.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ZipSafetyError(f"非法 entry 名（路径穿越）：{name!r}")
    return "/".join(parts)


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    """按 Unix mode 位判符号链接（ZipInfo.external_attr 高 16 位是 mode）。"""
    mode = info.external_attr >> 16
    return (mode & 0o170000) == 0o120000


def extract_zip_safely(
    zip_bytes: bytes,
    dest_dir: Path,
    *,
    max_zip_bytes: int,
    max_entries: int,
    max_single_file_bytes: int,
    max_total_uncompressed_bytes: int,
    max_ratio: int,
    max_files: int,
) -> ExtractResult:
    """安全解压 ZIP 到 dest_dir（目录由调用方创建）。

    校验顺序：体积 → entry 数 → 逐 entry（名称归一/软链接/单文件/累计/压缩比/
    重复路径）→ 敏感与排除规则。任何硬性违规抛 ZipSafetyError，已写入的文件
    一并清掉，不留半个包。
    """
    if len(zip_bytes) > max_zip_bytes:
        raise ZipSafetyError(
            f"压缩包体积 {len(zip_bytes)} 超过上限 {max_zip_bytes}（TCA_ZIP_MAX_BYTES）"
        )

    try:
        archive = zipfile.ZipFile(io.BytesIO(zip_bytes) if isinstance(zip_bytes, (bytes, bytearray)) else zip_bytes)
    except zipfile.BadZipFile as exc:
        raise ZipSafetyError(f"不是合法 ZIP 文件：{exc}") from exc

    infos = archive.infolist()
    if len(infos) > max_entries:
        archive.close()
        raise ZipSafetyError(f"entry 数 {len(infos)} 超过上限 {max_entries}（TCA_ZIP_MAX_ENTRIES）")

    normalized: dict[str, zipfile.ZipInfo] = {}
    total_uncompressed = 0
    for info in infos:
        try:
            rel = _normalize_entry_name(info.filename)
        except ZipSafetyError:
            archive.close()
            raise
        if _is_symlink(info):
            archive.close()
            raise ZipSafetyError(f"entry 是符号链接，拒绝解压：{info.filename!r}")
        if rel in normalized:
            archive.close()
            raise ZipSafetyError(f"重复 entry 路径：{rel!r}")
        if info.is_dir():
            normalized[rel] = info
            continue
        if info.file_size > max_single_file_bytes:
            archive.close()
            raise ZipSafetyError(
                f"单文件解压体积 {info.file_size} 超过上限 {max_single_file_bytes}"
            )
        total_uncompressed += info.file_size
        if total_uncompressed > max_total_uncompressed_bytes:
            archive.close()
            raise ZipSafetyError(
                f"累计解压体积 {total_uncompressed} 超过上限 {max_total_uncompressed_bytes}"
            )
        if max_ratio > 0 and info.compress_size > 0:
            ratio = info.file_size / info.compress_size
            if ratio > max_ratio:
                archive.close()
                raise ZipSafetyError(
                    f"entry 压缩比 {ratio:.1f} 超过上限 {max_ratio}（疑似 zip 炸弹）：{rel!r}"
                )
        normalized[rel] = info

    result = ExtractResult(root=dest_dir)
    try:
        for rel, info in normalized.items():
            parts = rel.split("/")
            # 排除目录与敏感文件：登记后跳过，不写盘
            top = parts[0] if parts else ""
            if top in EXCLUDED_DIRS:
                result.skipped_excluded.append(rel)
                continue
            name = parts[-1]
            if name in SENSITIVE_FILE_NAMES or name.lower().endswith(SENSITIVE_SUFFIXES):
                result.skipped_sensitive.append(rel)
                continue

            target = dest_dir.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            with archive.open(info) as src, open(target, "wb") as dst:
                dst.write(src.read())
            result.files.append(ExtractedFile(path=rel, size=info.file_size))
            if len(result.files) >= max_files:
                result.errors.append(f"文件数达到上限 {max_files}，其余 entry 未解压")
                break
    except ZipSafetyError:
        _cleanup(dest_dir)
        raise
    except OSError as exc:
        _cleanup(dest_dir)
        raise ZipSafetyError(f"解压写入失败：{exc}") from exc
    finally:
        archive.close()

    logger.info(
        "TCA ZIP 解压完成：files=%d sensitive=%d excluded=%d errors=%d",
        len(result.files),
        len(result.skipped_sensitive),
        len(result.skipped_excluded),
        len(result.errors),
    )
    return result


def _cleanup(dest_dir: Path) -> None:
    """安全校验失败后清理解压目录，不留半个包。"""
    if dest_dir.exists():
        for child in dest_dir.iterdir():
            if child.is_dir():
                child.rmdir() if not any(child.iterdir()) else _rmtree(child)
            else:
                child.unlink()
        try:
            dest_dir.rmdir()
        except OSError:
            pass


def _rmtree(path: Path) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def classify_skipped(rel: str) -> str:
    """给前端展示用：判断 rel 落在哪类排除规则里。"""
    parts = rel.split("/")
    top = parts[0] if parts else ""
    name = parts[-1]
    if top in EXCLUDED_DIRS:
        return "excluded_dir"
    if name in SENSITIVE_FILE_NAMES or name.lower().endswith(SENSITIVE_SUFFIXES):
        return "sensitive"
    return "other"
