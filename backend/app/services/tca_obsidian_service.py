"""Obsidian 同步服务（计划 §15 Phase 7：可选集成）。

纪律：
- 只有后端确实运行在用户本机且用户显式配置 vault 并开启时才写文件；
- 云端/远程部署时绝不假装能访问用户本机 vault：无有效绑定不写文件、不虚报同步；
- 若无授权同步能力，提供 Markdown 下载即可（导出端点）；
- 目录范围严格受限：只写 <vault>/TCA/ 子目录；
- 追加前查重（内容 sha 判重），重试先检查已有文件与索引；
- 不覆盖用户手写笔记：目标文件已存在则写 <名>-<sha8>.md 变体；
- 同步失败不阻断主流程，必须返回准确状态。
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from app.core.config import settings

logger = logging.getLogger(__name__)

SYNC_SUBDIR = "TCA"


def _sha8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def sync_note(markdown: str, filename: str) -> dict:
    """把一篇 Markdown 同步到 Obsidian vault（可选）。

    返回 {status, path}：
    - not_configured：未配置/未开启 → 不写文件、不虚报（调用方走 Markdown 下载）；
    - synced：已写入；
    - failed：写入失败（准确报错，不阻断主流程）。
    """
    if not settings.tca_obsidian_enabled or not settings.tca_obsidian_vault.strip():
        return {"status": "not_configured", "path": ""}

    vault = Path(settings.tca_obsidian_vault.strip())
    try:
        # 目录范围严格受限：只允许 vault/TCA/ 子目录
        target_dir = (vault / SYNC_SUBDIR).resolve()
        vault_root = vault.resolve()
        if target_dir != vault_root and vault_root not in target_dir.parents:
            return {"status": "failed", "path": "", "error": "目录越界：只允许 vault/TCA/"}
        target_dir.mkdir(parents=True, exist_ok=True)

        base = Path(filename).name
        if not base.lower().endswith(".md"):
            base += ".md"
        candidate = target_dir / base
        if candidate.exists():
            # 追加前查重：同内容不重复写；不同内容不覆盖用户手写笔记
            existing = candidate.read_text(encoding="utf-8")
            if existing.strip() == markdown.strip():
                return {"status": "synced", "path": str(candidate), "deduplicated": True}
            stem = candidate.stem
            candidate = target_dir / f"{stem}-{_sha8(markdown)}.md"
            if candidate.exists():
                return {"status": "synced", "path": str(candidate), "deduplicated": True}

        candidate.write_text(markdown, encoding="utf-8")
        return {"status": "synced", "path": str(candidate)}
    except OSError as exc:
        logger.warning("TCA Obsidian 同步失败：%s", exc)
        return {"status": "failed", "path": "", "error": f"{type(exc).__name__}: {exc}"[:300]}


def read_only_check() -> dict:
    """只读模式检查：vault 目录存在且可读时不写入。"""
    if not settings.tca_obsidian_vault.strip():
        return {"writable": False, "reason": "未配置 vault"}
    vault = Path(settings.tca_obsidian_vault.strip())
    if not vault.is_dir():
        return {"writable": False, "reason": f"vault 目录不存在：{vault}"}
    return {"writable": True, "vault": str(vault.resolve())}
