"""知识库离线扩充脚本：候选 JSONL → 待审 CSV（ISSUE-16c）。

**本脚本绝不入库**：不写数据库、不改知识库、不调 LLM、不联网。
它只做规范化/校验/去重判定，产出供人工审核的 review_queue.csv。
审核通过的条目必须经人工确认后，用 kb_import.py 或管理员导入接口入库，
流程见 docs/audit-remediation/kb/EXPANSION.md。

去重口径与服务层 plan_import 一致（复用同一份 normalize_for_dedup/content_hash），
保证这里判"干净"的条目到导入接口不会被判重复——否则审核结论就是误导。
近重复判定用字符二元组 Jaccard 相似度（--near-threshold，默认 0.8）。

用法（backend/ 目录下）：
    python scripts/kb_expand.py --candidates new_candidates.jsonl \
        --existing kb_backup/kb-20261114.jsonl --out review_queue.csv

候选格式（每行一个 JSON 对象，source 与 license 必填——无来源/许可证的内容不收）：
    {"title": "...", "category": "...", "content": "...", "source": "网址/书名", "license": "CC-BY-4.0/自有/已授权"}
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import unicodedata
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

# 内容长度门槛：50 字以下大概率是残句/标题式碎片，4000 与导入接口上限一致
CONTENT_MIN_CHARS = 50
CONTENT_MAX_CHARS = 4000
DEFAULT_NEAR_THRESHOLD = 0.8

CSV_COLUMNS = [
    "candidate_id",
    "title",
    "category",
    "content",
    "source",
    "license",
    "status",
    "reason",
    "nearest_title",
    "similarity",
]

# 从 app 包只读常量与去重函数（导入即定值，不触发任何网络/DB/LLM 调用）：
# 分类枚举与服务层同源，规范化哈希与导入判定同源，两处口径不漂移。
from app.services.document_index_service import content_hash, normalize_for_dedup  # noqa: E402
from app.services.knowledge_review_service import KNOWLEDGE_CATEGORIES  # noqa: E402


def clean_content(text: str) -> str:
    """去控制字符（保留换行/制表）与零宽等格式字符，供长度校验与入库预览。"""
    return "".join(
        ch
        for ch in (text or "")
        if ch in ("\n", "\t") or unicodedata.category(ch) not in ("Cc", "Cf")
    ).strip()


def char_bigrams(text: str) -> set[str]:
    """相邻字符二元组集合（近重复相似度的比较单元）。"""
    return {text[i : i + 2] for i in range(max(0, len(text) - 1))}


def bigram_jaccard(a: str, b: str) -> float:
    """两段文本字符二元组的 Jaccard 相似度（0~1）；空集对返回 0。"""
    set_a = char_bigrams(a)
    set_b = char_bigrams(b)
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def expand(candidates: list[dict], existing: list[dict], near_threshold: float) -> list[dict]:
    """逐条判定并返回 CSV 行（不含 candidate_id，由调用方按行号补齐保证确定性）。

    判定顺序：必填字段 → 分类 → 内容长度 → 精确重复（现有语料 + 批内）→
    近重复（现有语料 + 批内已通过的候选）→ 通过（candidate）。
    nearest_title 在现有语料与批内候选中找二元组相似度最高者。
    """
    results: list[dict] = []
    # 参照池：现有语料全部行（含 rejected——被拒的重复内容也该被拦住）+ 批内已产出正文的有效行
    existing_hashes = {
        content_hash(normalize_for_dedup(item["content"]))
        for item in existing
        if item.get("content")
    }
    pool: list[dict] = [
        {"title": item.get("title") or "", "content": item.get("content") or ""}
        for item in existing
        if item.get("content")
    ]
    batch_hashes: set[str] = set()

    for index, entry in enumerate(candidates):
        result = {
            "candidate_id": f"cand_{index:04d}",
            "title": "",
            "category": "",
            "content": "",
            "source": "",
            "license": "",
            "status": "invalid",
            "reason": "",
            "nearest_title": "",
            "similarity": "",
        }
        if not isinstance(entry, dict):
            result["reason"] = "条目必须是 JSON 对象"
            results.append(result)
            continue
        title = str(entry.get("title") or "").strip()
        category = str(entry.get("category") or "").strip()
        content = clean_content(str(entry.get("content") or ""))
        source = str(entry.get("source") or "").strip()
        license_name = str(entry.get("license") or "").strip()
        result.update(title=title, category=category, content=content,
                      source=source, license=license_name)

        # source/license 必填：无来源与许可证的内容不进待审队列
        if not title or not category or not content:
            result["reason"] = "缺少 title/category/content"
        elif not source or not license_name:
            result["reason"] = "缺少必填的 source/license（来源与许可证）"
        elif category not in KNOWLEDGE_CATEGORIES:
            result["reason"] = f"非法分类 {category}，可选：{'、'.join(KNOWLEDGE_CATEGORIES)}"
        elif len(content) < CONTENT_MIN_CHARS:
            result["reason"] = f"正文不足 {CONTENT_MIN_CHARS} 字（当前 {len(content)}）"
        elif len(content) > CONTENT_MAX_CHARS:
            result["reason"] = f"正文超过 {CONTENT_MAX_CHARS} 字（当前 {len(content)}）"
        else:
            key = content_hash(normalize_for_dedup(content))
            if key in existing_hashes or key in batch_hashes:
                result["status"] = "dup_exact"
                result["reason"] = "与现有语料或批内条目内容完全重复（规范化哈希相同）"
                nearest = _nearest(pool, content)
                if nearest is not None:
                    result["nearest_title"] = nearest[0]
                    result["similarity"] = f"{nearest[1]:.4f}"
            else:
                nearest = _nearest(pool, content)
                similarity = nearest[1] if nearest is not None else 0.0
                if similarity >= near_threshold:
                    result["status"] = "dup_near"
                    result["reason"] = f"近重复（相似度 {similarity:.4f} ≥ {near_threshold}），请人工比对"
                    result["nearest_title"] = nearest[0] if nearest is not None else ""
                    result["similarity"] = f"{similarity:.4f}"
                else:
                    result["status"] = "candidate"
                    result["reason"] = "通过校验与去重，等待人工审核"
                    if similarity >= 0.5:
                        # 低于阈值但不算远的也给出参照，审核员一眼能看见"最像的那条"
                        result["nearest_title"] = nearest[0] if nearest is not None else ""
                        result["similarity"] = f"{similarity:.4f}"
            if result["status"] in ("candidate", "dup_exact", "dup_near"):
                # 正文合法的条目（含重复）都进参照池，批内互相可见
                pool.append({"title": title, "content": content})
                batch_hashes.add(key)

        results.append(result)
    return results


def _nearest(pool: list[dict], content: str) -> tuple[str, float] | None:
    """参照池中与 content 二元组相似度最高的条目，返回 (标题, 相似度)；池空返回 None。"""
    best: tuple[str, float] | None = None
    for item in pool:
        similarity = bigram_jaccard(content, item["content"])
        if best is None or similarity > best[1]:
            best = (item["title"], similarity)
    return best


def read_jsonl(path: Path) -> list[dict]:
    entries = []
    with path.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise SystemExit(f"{path} 第 {line_no} 行不是合法 JSON：{exc}") from exc
    return entries


def write_csv(results: list[dict], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig：Excel 双击打开中文不乱码
    with out_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(results)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="知识库候选离线校验/去重，产出待审 CSV（绝不入库，ISSUE-16c）"
    )
    parser.add_argument("--candidates", required=True, help="候选 JSONL（source/license 必填）")
    parser.add_argument("--existing", default=None, help="现有语料 JSONL（kb_export.py 产出），可省略")
    parser.add_argument("--out", required=True, help="待审 CSV 输出路径（review_queue.csv）")
    parser.add_argument(
        "--near-threshold", type=float, default=DEFAULT_NEAR_THRESHOLD,
        help=f"近重复阈值（字符二元组 Jaccard，默认 {DEFAULT_NEAR_THRESHOLD}）",
    )
    args = parser.parse_args(argv)

    if not 0.0 <= args.near_threshold <= 1.0:
        parser.error(f"--near-threshold 必须在 0~1 之间，当前 {args.near_threshold}")

    candidates = read_jsonl(Path(args.candidates))
    existing = read_jsonl(Path(args.existing)) if args.existing else []
    results = expand(candidates, existing, near_threshold=args.near_threshold)
    write_csv(results, Path(args.out))

    counts: dict[str, int] = {}
    for item in results:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    print(f"待审队列已生成：{args.out}（共 {len(results)} 条；分布 {counts}）")
    print("下一步：人工审核 CSV → 通过条目转 JSONL → kb_import.py --dry-run → --apply。")
    print("本脚本不写库；入库必须经人工审核后用 kb_import.py 或管理员导入接口。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
