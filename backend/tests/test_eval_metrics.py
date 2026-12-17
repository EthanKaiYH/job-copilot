"""检索指标的单测：把每个指标的语义钉死。

指标算错的话，后面所有实验结论都是错的，而且从结果上看不出来。
所以这里不用"随便跑一个数对个大概"，全部用**手算值**做断言，
并专门覆盖三个最容易写错的地方：

1. Recall 的分母是 |R| 而不是 min(|R|, k)；
2. nDCG 的 IDCG 截断长度是 min(|R|, k)；
3. Precision 的分母是 k 而不是实际返回条数。

运行：cd backend && python -m pytest tests/test_eval_metrics.py -q
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval_bench.dataset import EvalDataset
from eval_bench.metrics import (
    aggregate,
    bootstrap_ci,
    dcg_at_k,
    evaluate_query,
    hit_at_k,
    ndcg_at_k,
    paired_bootstrap,
    precision_at_k,
    recall_at_k,
    reciprocal_rank,
)


# ---------------------------------------------------------------------------
# 手算基准：relevant = {a, c}，retrieved = [b, a, c, d]
# ---------------------------------------------------------------------------
REL = ["a", "c"]
RET = ["b", "a", "c", "d"]


def test_recall_denominator_is_relevant_count_not_truncated():
    """related=2，前 1 条只有 b（无关）→ 0；前 3 条含 a、c → 1.0。"""
    assert recall_at_k(RET, REL, 1) == 0.0
    assert recall_at_k(RET, REL, 3) == 1.0


def test_recall_not_normalized_by_k():
    """有 3 篇相关、前 1 条命中 1 篇 → 1/3，不能因为 k=1 就算 1.0。"""
    assert recall_at_k(["a"], ["a", "x", "y"], 1) == pytest.approx(1 / 3)
    # 按 min(|R|, k) 归一的话这里会是 1.0——那正是要避免的退化
    assert recall_at_k(["a"], ["a", "x", "y"], 3) == pytest.approx(1 / 3)


def test_precision_denominator_is_k():
    assert precision_at_k(RET, REL, 1) == 0.0
    assert precision_at_k(RET, REL, 2) == pytest.approx(0.5)   # a 命中，b 不命中
    assert precision_at_k(RET, REL, 3) == pytest.approx(2 / 3)
    # k=4 时第 4 位是 d，无关
    assert precision_at_k(RET, REL, 4) == pytest.approx(0.5)


def test_precision_counts_missing_slots_as_misses():
    """只返回 1 条且命中，precision@3 应是 1/3 而不是 1.0。"""
    assert precision_at_k(["a"], ["a"], 3) == pytest.approx(1 / 3)


def test_reciprocal_rank():
    assert reciprocal_rank(["a", "b"], ["a"]) == 1.0
    assert reciprocal_rank(["b", "a"], ["a"]) == pytest.approx(0.5)
    assert reciprocal_rank(["b", "c"], ["a"]) == 0.0


def test_hit_at_k():
    assert hit_at_k(RET, REL, 1) == 0.0
    assert hit_at_k(RET, REL, 2) == 1.0


def test_dcg_hand_computed():
    # 1/log2(2) + 1/log2(3) = 1 + 0.630929...
    assert dcg_at_k([1.0, 1.0], 2) == pytest.approx(1 + 0.6309297535714574)


def test_ndcg_hand_computed():
    # DCG@3 = 0/log2(2) + 1/log2(3) + 1/log2(4) = 0.63093 + 0.5
    # IDCG@3（理想 [1,1]）= 1/log2(2) + 1/log2(3) = 1.63093
    expected = (0.6309297535714574 + 0.5) / (1 + 0.6309297535714574)
    assert ndcg_at_k(RET, REL, 3) == pytest.approx(expected)


def test_ndcg_ideal_order_is_one():
    """理想排序下 nDCG 必须恰好是 1.0，不因浮点截断而 0.999。"""
    assert ndcg_at_k(["a", "c", "b"], REL, 3) == pytest.approx(1.0)


def test_ndcg_idcg_truncates_to_k():
    """|R|=3 而 k=2：理想情况也只能在前 2 位放 2 篇，IDCG 不能按 3 篇算。"""
    relevant = ["a", "b", "c"]
    assert ndcg_at_k(["a", "b"], relevant, 2) == pytest.approx(1.0)


def test_ndcg_with_graded_gains():
    """传入分档增益时按增益加权；这里顺带锁定 log2(3) 的取值。"""
    gains = {"a": 3.0, "b": 1.0}
    log2_3 = 1.5849625007211562
    expected = (1.0 / 1.0 + 3.0 / log2_3) / (3.0 / 1.0 + 1.0 / log2_3)
    assert ndcg_at_k(["b", "a"], ["a", "b"], 2, gains=gains) == pytest.approx(expected)


def test_empty_relevant_yields_zero_everywhere():
    assert recall_at_k(RET, [], 3) == 0.0
    assert precision_at_k(RET, [], 3) == 0.0
    assert hit_at_k(RET, [], 3) == 0.0
    assert ndcg_at_k(RET, [], 3) == 0.0
    assert reciprocal_rank(RET, []) == 0.0  # 无 k 参数：第一条相关结果决定


def test_evaluate_query_and_aggregate():
    rows = [evaluate_query(RET, REL, ks=(1, 3)), evaluate_query(["a"], ["a"], ks=(1, 3))]
    agg = aggregate(rows)
    assert agg["mrr"] == pytest.approx((0.5 + 1.0) / 2)
    assert agg["recall@3"] == pytest.approx(1.0)
    assert agg["recall@1"] == pytest.approx(0.5)
    assert aggregate([]) == {}


# ---------------------------------------------------------------------------
# bootstrap 置信区间与配对显著性
# ---------------------------------------------------------------------------

def test_bootstrap_ci_degenerate_samples():
    """少于两个样本时无权谈分布，直接返回点值而不是编一个区间。"""
    assert bootstrap_ci([]) == (0.0, 0.0)
    assert bootstrap_ci([0.42]) == (0.42, 0.42)


def test_bootstrap_ci_contains_mean_and_is_reproducible():
    values = [0.0, 0.5, 1.0, 0.25, 0.75, 1.0, 0.0, 0.5]
    low, high = bootstrap_ci(values, n_boot=500)
    mean = sum(values) / len(values)
    assert low <= mean <= high
    # 固定种子 → 同一份数据每次跑出的区间必须一致，否则报告不可复现
    assert (low, high) == bootstrap_ci(values, n_boot=500)


def test_bootstrap_ci_narrows_with_more_samples():
    rng = __import__("random").Random(7)
    small = [rng.choice([0.0, 1.0]) for _ in range(10)]
    large = [rng.choice([0.0, 1.0]) for _ in range(2000)]
    assert (bootstrap_ci(large)[1] - bootstrap_ci(large)[0]) < (
        bootstrap_ci(small)[1] - bootstrap_ci(small)[0]
    )


def test_paired_bootstrap_detects_consistent_gain():
    """每条查询都提升 0.2 → 区间不该跨 0，p 应当很小。"""
    report = paired_bootstrap([0.2] * 40)
    assert report["mean"] == pytest.approx(0.2)
    assert report["lo"] > 0
    assert report["p"] < 0.05


def test_paired_bootstrap_zero_difference_is_not_significant():
    report = paired_bootstrap([0.0] * 40)
    assert report["mean"] == pytest.approx(0.0)
    assert report["p"] == pytest.approx(1.0, abs=0.05)


def test_paired_bootstrap_noise_around_zero_is_not_significant():
    """正负各半的差值 → 不能判成显著，否则会把噪声当结论。"""
    diffs = [0.3 if i % 2 else -0.3 for i in range(60)]
    report = paired_bootstrap(diffs)
    assert report["lo"] < 0 < report["hi"]
    assert report["p"] > 0.05


# ---------------------------------------------------------------------------
# 评测集装载与 span 标注
# ---------------------------------------------------------------------------

def _write_dataset(root: Path, docs: dict[str, str], queries: list[dict]) -> Path:
    corpus = root / "corpus"
    corpus.mkdir(parents=True, exist_ok=True)
    for name, text in docs.items():
        (corpus / f"{name}.txt").write_text(text, encoding="utf-8")
    (root / "queries.jsonl").write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in queries), encoding="utf-8"
    )
    return root


def test_dataset_maps_span_to_chunks(tmp_path):
    root = _write_dataset(
        tmp_path,
        {"d1": "# 简历A\n" + "林一在星环科技负责订单服务。" * 5},
        [{"id": "q1", "query": "林一在哪家公司", "answers": ["林一在星环科技"]}],
    )
    dataset = EvalDataset.load(root)
    query = dataset.queries[0]
    relevant = dataset.relevant_for(query)
    assert relevant, "标注片段应当至少命中一个分片"
    # 命中的分片正文里必须真的含有该片段
    for chunk_id in relevant:
        chunk = next(c for c in dataset.chunks if c.chunk_id == chunk_id)
        assert "林一在星环科技" in chunk.text


def test_self_check_flags_missing_span(tmp_path):
    """答案片段根本不在语料里 → 必须被自检抓出来，否则这条 query 恒为 0 分。"""
    root = _write_dataset(
        tmp_path,
        {"d1": "# 简历A\n" + "林一在星环科技负责订单服务。" * 5},
        [{"id": "q1", "query": "无关问题", "answers": ["这句话语料里根本没有"]}],
    )
    report = EvalDataset.load(root).self_check()
    assert not report["ok"]
    assert report["span_missing"][0]["qid"] == "q1"
    assert report["query_without_relevant"][0]["qid"] == "q1"


def test_self_check_flags_ambiguous_span(tmp_path):
    """片段命中过多分片 → 标注被稀释，必须提示改写。"""
    # 每个「短片段。」后面垫 1000 字：超过 chunk_size(700)，各自落在不同分片里
    padding = "无关内容。" * 200
    text = "".join("短片段。" + padding for _ in range(8))
    root = _write_dataset(
        tmp_path,
        {"d1": "# 简历A\n" + text},
        [{"id": "q1", "query": "问", "answers": ["短片段。"]}],
    )
    dataset = EvalDataset.load(root)
    report = dataset.self_check()
    hits = sum(1 for chunk in dataset.chunks if "短片段。" in chunk.text)
    assert hits > 3, f"构造前提不成立：只命中 {hits} 个分片"
    assert report["span_ambiguous"], "过短的片段应当被判为不够独特"


def test_self_check_passes_on_clean_dataset(tmp_path):
    root = _write_dataset(
        tmp_path,
        {"d1": "# 简历A\n" + "林一在星环科技负责订单服务。" * 5},
        [{"id": "q1", "query": "林一在哪家公司", "answers": ["林一在星环科技"]}],
    )
    report = EvalDataset.load(root).self_check()
    assert report["ok"], report
    assert report["chunks_with_label"] >= 1


def test_loader_rejects_query_without_answers(tmp_path):
    root = _write_dataset(tmp_path, {"d1": "内容" * 50}, [{"id": "q1", "query": "问"}])
    with pytest.raises(ValueError, match="没有 answers"):
        EvalDataset.load(root)


def test_loader_rejects_duplicate_id(tmp_path):
    root = _write_dataset(
        tmp_path,
        {"d1": "内容" * 50},
        [
            {"id": "q1", "query": "问", "answers": ["内容内容"]},
            {"id": "q1", "query": "又问", "answers": ["内容内容"]},
        ],
    )
    with pytest.raises(ValueError, match="id 重复"):
        EvalDataset.load(root)


def test_indexed_text_matches_production_prefix(tmp_path):
    """进索引的正文要带 `文件名：` 前缀，与线上 _build_index_text 一致。"""
    root = _write_dataset(
        tmp_path,
        {"d1": "# 简历A\n" + "林一在星环科技。" * 5},
        [{"id": "q1", "query": "林一在哪里", "answers": ["林一在星环科技"]}],
    )
    dataset = EvalDataset.load(root)
    assert dataset.chunks[0].indexed_text.startswith("文件名：简历A\n")
