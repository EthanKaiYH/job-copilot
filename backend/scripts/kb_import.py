"""知识库 JSONL + manifest 导入（恢复/迁移）脚本（ISSUE-16b）。

读取 kb_export.py 产出的 JSONL 与 .manifest.json，先校验 manifest 的
sha256 与条目数，再走服务层 plan_import 的同一套判定；默认 dry-run，
--apply 且连接目标为回环地址时才写库，--apply 前自动先做一次导出快照。

入库判定与恢复语义见 app/services/builtin_knowledge_service.py::plan_import
（preserve_identity=True：条目自带 entry_id 时按 ID 取代现有条目并保留
source/status/version，恢复后导出 sha256 才能与备份一致）。

用法（backend/ 目录下）：
    python scripts/kb_import.py kb_backup/20261114.jsonl               # dry-run（默认）
    python scripts/kb_import.py kb_backup/20261114.jsonl --apply       # 真正写库（仅本机库）

护栏：--apply 只允许回环地址；写库前自动导出快照到 --snapshot-dir（默认
kb_snapshots/），万一导错还能退回来。线上库恢复请把备份文件放到服务器上
由管理员按 docs/audit-remediation/kb/BACKUP_RESTORE.md 的流程操作。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))


def _is_loopback(host: str) -> bool:
    return (host or "").strip().lower() in {"127.0.0.1", "localhost", "::1"}


def load_jsonl_with_manifest(jsonl_path: Path, manifest_path: Path | None = None) -> list[dict]:
    """读取 JSONL 并先校验 manifest 的 schema/条目数/sha256，不一致直接拒绝。

    校验算法与 kb_export.build_manifest / 服务层 export_entries 一致：
    规范化 JSON（sort_keys=True, ensure_ascii=False）的 SHA-256。
    """
    manifest_path = manifest_path or jsonl_path.with_suffix(jsonl_path.suffix + ".manifest.json")
    if not jsonl_path.is_file():
        raise SystemExit(f"找不到 JSONL 文件：{jsonl_path}")
    if not manifest_path.is_file():
        raise SystemExit(
            f"找不到 manifest：{manifest_path}。没有校验基准的备份不导入——"
            "请用 kb_export.py 重新导出（自带 .manifest.json）。"
        )

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 1:
        raise SystemExit(f"manifest schema_version={manifest.get('schema_version')}，本脚本只认 1")

    entries = []
    with jsonl_path.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise SystemExit(f"JSONL 第 {line_no} 行不是合法 JSON：{exc}") from exc

    if manifest.get("count") != len(entries):
        raise SystemExit(
            f"manifest 条目数 {manifest.get('count')} 与 JSONL 实际 {len(entries)} 条不符，拒绝导入"
        )

    from scripts.kb_export import build_manifest

    rebuilt = build_manifest(entries)
    if rebuilt["sha256"] != manifest.get("sha256"):
        raise SystemExit(
            f"manifest sha256 与 JSONL 内容不符（manifest={manifest.get('sha256')[:16]}…，"
            f"重算={rebuilt['sha256'][:16]}…），文件可能被篡改或截断，拒绝导入"
        )
    return entries


def _snapshot(service, snapshot_dir: Path) -> Path:
    """--apply 前的自动快照：把当前库的完整语料导出，失败即中止导入。"""
    entries = service.export_entries("all")["entries"]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    snapshot_path = snapshot_dir / f"pre_import_{stamp}.jsonl"
    from scripts.kb_export import write_export

    write_export(entries, snapshot_path)
    return snapshot_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="知识库 JSONL + manifest 导入（默认 dry-run，ISSUE-16b）")
    parser.add_argument("jsonl", help="kb_export.py 产出的 JSONL 文件路径")
    parser.add_argument(
        "--manifest", default=None, help="manifest 路径（默认 <jsonl>.manifest.json）"
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="真正写库；只允许回环地址，写库前自动做一次导出快照",
    )
    parser.add_argument(
        "--snapshot-dir", default="kb_snapshots",
        help="--apply 前自动快照的输出目录（默认 ./kb_snapshots）",
    )
    parser.add_argument(
        "--no-rebuild", action="store_true",
        help="只写数据，不重建向量索引——无 DashScope Key 的运维机恢复用；"
        "重建由应用启动自检（KB_AUTO_REBUILD）或管理员 POST /knowledge/rebuild 完成",
    )
    args = parser.parse_args(argv)

    entries = load_jsonl_with_manifest(
        Path(args.jsonl), Path(args.manifest) if args.manifest else None
    )

    from app.core.config import settings
    from app.services.builtin_knowledge_service import BuiltinKnowledgeService

    service = BuiltinKnowledgeService()

    if not args.apply:
        plan = service.plan_import_entries(entries)
        print(
            f"[dry-run] 校验通过：{len(entries)} 条。判定结果："
            f"新增 {plan['new']}，重复 {plan['duplicate']}，无效 {plan['invalid']}。"
            "不落库。确认无误后加 --apply（仅本机库）。"
        )
        for detail in plan["details"]:
            if detail["status"] != "new":
                print(f"  #{detail['index']}: {detail['status']} - {detail['reason']}")
        return 0

    if not _is_loopback(settings.mysql_host):
        print(
            f"拒绝执行：连接目标 {settings.mysql_host} 不是回环地址，"
            "本脚本不得对线上库写数据。线上恢复流程见 "
            "docs/audit-remediation/kb/BACKUP_RESTORE.md。"
        )
        return 2

    snapshot_dir = Path(args.snapshot_dir)
    snapshot_path = _snapshot(service, snapshot_dir)
    print(f"已做导入前快照：{snapshot_path}")

    result = service.apply_import_entries(entries, rebuild=not args.no_rebuild)
    print(
        f"导入完成：新增 {result['new']}，重复 {result['duplicate']}，无效 {result['invalid']}。"
        "（已存在于库中的同 entry_id 条目自动跳过，不会被旧快照覆盖）"
    )
    if args.no_rebuild:
        print("未重建向量索引：恢复数据与应用侧重建已分离，"
              "由应用启动自检或 POST /knowledge/rebuild 完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
