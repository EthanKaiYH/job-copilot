"""把内置知识常量（BUILTIN_KNOWLEDGE）作为种子条目写入 knowledge_entries。

用途（ISSUE-10）：常量目前只在代码里，DB 与之不同源；种入后（source='seed'、
approved）常量与 DB 条目可走同一套管理链路，是后续下线常量的过渡步骤。
entry_id 由 title+content 的 SHA1 派生，重复执行天然幂等（已存在即跳过）。

用法（backend/ 目录下）：
    python scripts/seed_builtin_knowledge.py                # dry-run：只统计，不写库
    python scripts/seed_builtin_knowledge.py --apply --i-know-this-is-a-local-db

护栏：--apply 必须显式带 --i-know-this-is-a-local-db，且连接目标必须是回环
地址（127.0.0.1 / localhost / ::1），否则直接退出——防止误跑线上库。
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))


def _is_loopback(host: str) -> bool:
    return (host or "").strip().lower() in {"127.0.0.1", "localhost", "::1"}


def build_seed_entries() -> list[dict]:
    """内置常量 → 确定性种子行。entry_id 由 title+content 哈希而来，保证幂等。

    ID 计算复用服务层 seed_entry_id（ISSUE-03b）：_all_corpus 的常量抑制
    按同一函数判定，两处各算各的会悄悄失去抑制能力。
    """
    from app.services.builtin_knowledge_service import BUILTIN_KNOWLEDGE, seed_entry_id

    entries = []
    for item in BUILTIN_KNOWLEDGE:
        title = (item.get("title") or "").strip()
        content = (item.get("content") or "").strip()
        if not content:
            continue
        entries.append({
            "entry_id": seed_entry_id(title, content),
            "title": title,
            "category": item.get("category", ""),
            "content": content,
            # source 列长度 16，"seed" 足够；status 直接 approved（常量即已审核内容）
            "source": "seed",
            "status": "approved",
            "review_reason": "内置种子条目",
            "created_at": datetime.now(),
        })
    return entries


def seed_knowledge(apply: bool) -> dict:
    """统计/写入种子条目。apply=False 为 dry-run：只统计将新增/跳过的数量。"""
    from app.repositories import DatabaseManager
    from app.repositories.knowledge_entry_repository import KnowledgeEntryRepository

    entries = build_seed_entries()
    added, skipped = 0, 0
    for entry in entries:
        session = DatabaseManager.get_session()
        try:
            # begin 必须先于任何查询：session 执行查询会自动开启事务，之后再 begin 会报错
            with session.begin():
                existing = KnowledgeEntryRepository.get_by_entry_id(session, entry["entry_id"])
                if existing is not None:
                    skipped += 1
                    continue
                # dry-run 不落库：added 只是"将新增"的计数
                if apply:
                    KnowledgeEntryRepository.create(session, **entry)
                added += 1
        finally:
            DatabaseManager.remove_session()
    return {"total": len(entries), "added": added, "skipped": skipped, "applied": apply}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把内置知识常量种入 knowledge_entries（幂等）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True,
                      help="只统计将新增/跳过的数量，不写库（默认）")
    mode.add_argument("--apply", action="store_true",
                      help="真正写入；必须同时带 --i-know-this-is-a-local-db，且只允许本地回环库")
    parser.add_argument("--i-know-this-is-a-local-db", action="store_true",
                        help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.apply:
        if not args.i_know_this_is_a_local_db:
            print("拒绝执行：--apply 必须显式携带 --i-know-this-is-a-local-db（本脚本只允许写本地库）")
            return 2
        from app.core.config import settings
        if not _is_loopback(settings.mysql_host):
            print(f"拒绝执行：连接目标 {settings.mysql_host} 不是回环地址，本脚本不得用于线上库。")
            return 2

    result = seed_knowledge(apply=args.apply)
    verb = "已写入" if result["applied"] else "（dry-run）将写入"
    print(f"内置种子条目：共 {result['total']} 条；{verb} {result['added']} 条，已存在跳过 {result['skipped']} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
