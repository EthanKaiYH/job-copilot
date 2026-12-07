"""标注一致性计算：两位标注者 CSV → 观察一致率 / Cohen's κ / 加权 κ（ISSUE-16d）。

按 item_id 对齐两位标注者的记录（annotation_template.csv 格式，只需 item_id 与
score 两列），输出：
- 对齐样本数、观察一致率（Po）
- Cohen's κ（无权重）
- 二次权重的加权 κ（有序量表：分数差 1 比差 3 更可原谅）
- 只在一方出现的 item_id、score 非法（非 0~3 整数）的条目

κ 公式：κ = (Po − Pe) / (1 − Pe)，Pe = Σ_k p_A(k)·p_B(k)（各自边际占比的乘积和）。
加权 κ：w(i,j) = 1 − (i−j)²/(K−1)²，K = 两位标注者出现过的分数档数（按序数位置），
Po_w = Σ w(i,j)·p_ij，Pe_w = Σ w(i,j)·p_i··p_·j，κ_w = (Po_w − Pe_w)/(1 − Pe_w)。

用法（backend/ 目录下）：
    python scripts/kb_kappa.py --rater-a rater1.csv --rater-b rater2.csv
SOP 约定：κ < 0.6 时先修订标注指南再继续（见 HUMAN_EVAL_SOP.md）。
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

# 4 级量表（0 错误 / 1 部分 / 2 可用 / 3 优秀），与 HUMAN_EVAL_SOP.md 一致
SCALE = (0, 1, 2, 3)


def read_scores(path: Path) -> dict[str, int]:
    """读取标注 CSV → {item_id: score}。列缺失/重复 item_id 直接报错。"""
    if not path.is_file():
        raise SystemExit(f"找不到标注文件：{path}")
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or "item_id" not in reader.fieldnames or "score" not in reader.fieldnames:
            raise SystemExit(f"{path} 缺少 item_id 或 score 列（表头：{reader.fieldnames}）")
        scores: dict[str, int] = {}
        for row_no, row in enumerate(reader, start=2):
            item_id = (row.get("item_id") or "").strip()
            if not item_id:
                continue  # 空行
            if item_id in scores:
                raise SystemExit(f"{path} 第 {row_no} 行：item_id {item_id!r} 重复，无法对齐")
            scores[item_id] = (row.get("score") or "").strip()
    return scores


def _parse_scores(raw: dict[str, str]) -> tuple[dict[str, int], dict[str, str]]:
    """字符串分数 → 整数；非法值单列（不参与计算）。"""
    valid: dict[str, int] = {}
    invalid: dict[str, str] = {}
    for item_id, value in raw.items():
        try:
            score = int(value)
        except (TypeError, ValueError):
            invalid[item_id] = f"score={value!r} 不是整数"
            continue
        if score not in SCALE:
            invalid[item_id] = f"score={value!r} 不在四级量表 {SCALE} 内"
            continue
        valid[item_id] = score
    return valid, invalid


def kappa(a: list[int], b: list[int]) -> tuple[float, float]:
    """返回 (Cohen's κ, 加权 κ)。len(a) == len(b) >= 1，取值都在 SCALE 内。

    权重的类别基准取两位标注者**出现过的分数并集**（排序后按序数位置算距离，
    与 sklearn 的 labels 行为一致）：固定用 0~3 全量表会在数据只占 {0,1} 时
    让 Pe_w 接近 1，κ_w 爆成 −8 这种病态值。分布退化（只用同一档，Pe=1）时
    κ 定义为 1.0——全体一致但没有区分度，该靠"样本覆盖各级"避免，不是错误。
    """
    if len(a) != len(b):
        raise ValueError("两位标注者的对齐样本数不一致")
    n = len(a)
    categories = sorted(set(a) | set(b))
    if len(categories) == 1:
        return 1.0, 1.0
    index = {score: k for k, score in enumerate(categories)}
    size = len(categories)

    counts: dict[tuple[int, int], int] = {}
    marginal_a: dict[int, int] = dict.fromkeys(range(size), 0)
    marginal_b: dict[int, int] = dict.fromkeys(range(size), 0)
    for x, y in zip(a, b):
        pair = (index[x], index[y])
        counts[pair] = counts.get(pair, 0) + 1
        marginal_a[pair[0]] += 1
        marginal_b[pair[1]] += 1

    po = sum(c for (i, j), c in counts.items() if i == j) / n
    pe = sum(marginal_a[k] * marginal_b[k] for k in range(size)) / (n * n)
    kappa_value = 1.0 if pe == 1 else (po - pe) / (1 - pe)

    max_gap = size - 1
    weight = lambda i, j: 1 - (i - j) ** 2 / (max_gap ** 2)  # noqa: E731
    po_w = sum(weight(i, j) * c for (i, j), c in counts.items()) / n
    pe_w = sum(
        weight(i, j) * marginal_a[i] * marginal_b[j]
        for i in range(size)
        for j in range(size)
    ) / (n * n)
    kappa_weighted = 1.0 if pe_w == 1 else (po_w - pe_w) / (1 - pe_w)
    return kappa_value, kappa_weighted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="两位标注者的一致性：Cohen's κ 与二次加权 κ（ISSUE-16d）")
    parser.add_argument("--rater-a", required=True, help="第一位标注者的 CSV（annotation_template 格式）")
    parser.add_argument("--rater-b", required=True, help="第二位标注者的 CSV")
    args = parser.parse_args(argv)

    raw_a = read_scores(Path(args.rater_a))
    raw_b = read_scores(Path(args.rater_b))
    scores_a, invalid_a = _parse_scores(raw_a)
    scores_b, invalid_b = _parse_scores(raw_b)

    common_ids = sorted(set(scores_a) & set(scores_b))
    only_a = sorted(set(scores_a) - set(scores_b))
    only_b = sorted(set(scores_b) - set(scores_a))
    invalid = {**invalid_a, **invalid_b}

    print(f"对齐样本数：{len(common_ids)}")
    for item_id in sorted(invalid):
        side = "A/B" if item_id in invalid_a and item_id in invalid_b else ("A" if item_id in invalid_a else "B")
        print(f"无效条目（{side}）：{item_id} —— {invalid[item_id]}")
    if only_a:
        print(f"仅在 --rater-a 中出现：{', '.join(only_a)}")
    if only_b:
        print(f"仅在 --rater-b 中出现：{', '.join(only_b)}")

    if not common_ids:
        print("无对齐样本，无法计算一致性。")
        return 1

    a = [scores_a[item_id] for item_id in common_ids]
    b = [scores_b[item_id] for item_id in common_ids]
    kappa_value, kappa_weighted = kappa(a, b)
    print(f"观察一致率 Po：{(sum(1 for x, y in zip(a, b) if x == y) / len(a)):.4f}")
    print(f"Cohen's κ：{kappa_value:.4f}")
    print(f"加权 κ（二次权重）：{kappa_weighted:.4f}")
    threshold = 0.6
    if min(kappa_value, kappa_weighted) < threshold:
        print(f"结论：κ < {threshold}，按 SOP 先修订标注指南再继续标注。")
    else:
        print(f"结论：κ ≥ {threshold}，标注一致性可接受。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
