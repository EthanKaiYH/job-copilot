"""把本机数据库的完整知识库语料导出为 JSONL + manifest（ISSUE-16b）。

两条路径：
1. 直连本机数据库（仅回环地址）：完整语料 → JSONL + .manifest.json；
2. --from-api-json <file>：管理员已保存的 `GET /knowledge/export` 响应文件
   → JSONL + manifest（纯离线，不联网不连库）。

线上导出不要用本脚本连库——由管理员调用 `GET /knowledge/export` 并保存响应，
再用 --from-api-json 转成 JSONL。响应文件可能夹带用户提交内容，按敏感数据
对待（不入 git、加密存放），隐私检查见 docs/audit-remediation/kb/BACKUP_RESTORE.md。

用法（backend/ 目录下）：
    python scripts/kb_export.py --out kb_backup/20261114.jsonl
    python scripts/kb_export.py --from-api-json export_response.json --out kb_backup/api.jsonl

护栏：直连库只允许回环地址（127.0.0.1 / localhost / ::1），否则退出。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

SCHEMA_VERSION = 1
EXPORT_FIELDS = ("entry_id", "title", "category", "content", "source", "status", "version", "updated_at")


def _is_loopback(host: str) -> bool:
    return (host or "").strip().lower() in {"127.0.0.1", "localhost", "::1"}


def _iso_utc_now() -> str:
    # manifest 里的时间戳带时区，避免跨机器恢复时对不上导出时间
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def build_manifest(entries: list[dict]) -> dict:
    """JSONL 条目 → manifest（条目数、sha256、各状态数量）。

    sha256 与服务层 export_entries 同一算法：规范化 JSON
    （sort_keys=True, ensure_ascii=False）后取 SHA-256，导入端用它校验完整性。
    """
    canonical = json.dumps(entries, sort_keys=True, ensure_ascii=False)
    status_counts: dict[str, int] = {}
    for entry in entries:
        status = str(entry.get("status") or "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
    return {
        "schema_version": SCHEMA_VERSION,
        "exported_at": _iso_utc_now(),
        "count": len(entries),
        "sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "status_counts": status_counts,
    }


def write_export(entries: list[dict], out_path: Path) -> dict:
    """条目列表 → JSONL + .manifest.json，返回 manifest。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    manifest = build_manifest(entries)
    with out_path.open("w", encoding="utf-8", newline="\n") as handle:
        for entry in entries:
            handle.write(json.dumps({k: entry.get(k) for k in EXPORT_FIELDS}, ensure_ascii=False) + "\n")
    manifest_path = out_path.with_suffix(out_path.suffix + ".manifest.json")
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def _export_from_db() -> list[dict]:
    from app.services.builtin_knowledge_service import BuiltinKnowledgeService

    # status="all"：备份必须包含被拒/软删行（审计痕迹），只导 approved 会丢历史
    return BuiltinKnowledgeService().export_entries("all")["entries"]


def _entries_from_api_json(path: Path) -> list[dict]:
    """管理员保存的 /knowledge/export 响应（ok 信封或裸 data）→ 条目列表。"""
    payload = json.loads(path.read_text(encoding="utf-8"))
    data = payload.get("data", payload) if isinstance(payload, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise SystemExit(
            "输入文件不是 /knowledge/export 的响应：缺少 data.entries 列表。"
            "请由管理员调用 GET /knowledge/export 并保存完整响应 JSON。"
        )
    return data["entries"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="知识库完整语料导出为 JSONL + manifest（ISSUE-16b）")
    parser.add_argument("--out", required=True, help="输出 JSONL 路径，旁边生成 <out>.manifest.json")
    parser.add_argument(
        "--from-api-json",
        default=None,
        help="管理员保存的 GET /knowledge/export 响应文件（纯离线转换，不连库）",
    )
    parser.add_argument(
        "--status",
        default="all",
        choices=["approved", "rejected", "all"],
        help="直连库导出的状态过滤（默认 all；--from-api-json 时忽略，响应里是什么就转什么）",
    )
    args = parser.parse_args(argv)

    if args.from_api_json:
        entries = _entries_from_api_json(Path(args.from_api_json))
        source = f"api-json:{args.from_api_json}"
    else:
        from app.core.config import settings

        if not _is_loopback(settings.mysql_host):
            print(
                f"拒绝执行：连接目标 {settings.mysql_host} 不是回环地址。"
                "线上导出请由管理员调用 GET /knowledge/export 并保存响应，"
                "再用 --from-api-json 离线转换。"
            )
            return 2
        entries = _export_from_db()
        source = f"db:{settings.mysql_host}:{settings.mysql_port}/{settings.mysql_database}"

    manifest = write_export(entries, Path(args.out))
    print(
        f"导出完成（来源 {source}）：{manifest['count']} 条，"
        f"sha256={manifest['sha256'][:16]}…，状态分布 {manifest['status_counts']}"
    )
    print(f"manifest：{Path(args.out).with_suffix(Path(args.out).suffix + '.manifest.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
