"""检索效果指标：Recall@k / Precision@k / MRR / nDCG@k / Hit@k。

**为什么单独一份而不是直接用 sklearn**：这几个指标的定义在各处细节不一致
（Recall 的分母是"相关文档数"还是"min(相关数, k)"、nDCG 的理想排序按什么
截断），论文里必须写死一套并在代码里可核对。自己实现 + 单测锁定语义，
比"引了个库但说不清它怎么算的"更经得起追问。

**相关性口径**：默认二元相关（rel ∈ {0,1}）。本项目的标注是 span-based
（某个答案片段是否出现在该分片里），天然是二元的；nDCG 用二元增益
rel_i / log2(i+1)，IDCG 按"理想情况下前 min(|R|, k) 位全是相关文档"算。

约定：`retrieved` 是按相关性从高到低排好序的 id 列表；
`relevant` 是相关 id 的集合。两者都用分片 id（字符串）。
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterable, Sequence

# 默认报告的截断位置。选 1/3/5 三个点：1 看"第一条对不对"，
# 3 接近项目的检索上限（chat 默认 limit=4 里前 3 条），5 看召回天花板。
DEFAULT_KS: tuple[int, ...] = (1, 3, 5)


def _as_set(relevant: Iterable[str]) -> set[str]:
    return set(relevant)


def recall_at_k(retrieved: Sequence[str], relevant: Iterable[str], k: int) -> float:
    """前 k 条里命中的相关文档数 / 全部相关文档数。

    分母取 |R| 而**不是** min(|R|, k)：当相关文档多于 k 时，Recall@k 的
    上界本来就小于 1，这恰恰是该指标要暴露的信息（k 太小、召回不全）。
    若按 min(|R|, k) 归一，Recall@1 在"有 3 篇相关"时也能得 1.0，
    指标就失去区分度了。
    """
    rel = _as_set(relevant)
    if not rel:
        return 0.0
    top = list(retrieved)[:k]
    return len(rel.intersection(top)) / len(rel)


def precision_at_k(retrieved: Sequence[str], relevant: Iterable[str], k: int) -> float:
    """前 k 条里的命中数 / k。k 为 0 时返回 0，不抛异常。

    注意分母是 k 而不是"实际返回条数"：检索返回不足 k 条时，
    空缺位置应当算作"没命中"，否则返回 1 条且命中就能拿到 1.0 的虚高分。
    """
    if k <= 0:
        return 0.0
    rel = _as_set(relevant)
    top = list(retrieved)[:k]
    return len(rel.intersection(top)) / k


def hit_at_k(retrieved: Sequence[str], relevant: Iterable[str], k: int) -> float:
    """前 k 条里是否至少命中一条相关文档（1.0 / 0.0）。

    比 Recall 更贴近 RAG 的实际诉求：只要答案所在的那一片进了上下文，
    生成阶段就有机会用上；漏掉几片其余的并不致命。
    """
    rel = _as_set(relevant)
    if not rel:
        return 0.0
    return 1.0 if rel.intersection(list(retrieved)[:k]) else 0.0


def reciprocal_rank(retrieved: Sequence[str], relevant: Iterable[str]) -> float:
    """第一条相关文档的排名倒数；没有命中返回 0。

    只看第一条相关结果的位置，对"把答案排到第几位"敏感，
    与 Recall@k 互补：两者都高说明既召回得全、又排得靠前。
    """
    rel = _as_set(relevant)
    for rank, doc_id in enumerate(retrieved, start=1):
        if doc_id in rel:
            return 1.0 / rank
    return 0.0


def dcg_at_k(gains: Sequence[float], k: int) -> float:
    """折损累计增益：Σ rel_i / log2(i + 1)，i 从 1 开始。"""
    total = 0.0
    for index, gain in enumerate(list(gains)[:k], start=1):
        total += float(gain) / math.log2(index + 1)
    return total


def ndcg_at_k(
    retrieved: Sequence[str],
    relevant: Iterable[str],
    k: int,
    gains: dict[str, float] | None = None,
) -> float:
    """归一化折损累计增益。

    `gains` 不传即二元相关（相关 = 1.0）；传入则按分档增益算，
    便于以后接入"强相关 / 弱相关"的标注。

    IDCG 按理想排序（所有相关文档排在最前）计算。理想序列长度取
    min(|R|, k)：相关文档比 k 还多时，理想情况也只能在前 k 位放 k 篇。
    """
    rel = _as_set(relevant)
    if not rel:
        return 0.0
    top = list(retrieved)[:k]
    if gains is None:
        actual = [1.0 if doc_id in rel else 0.0 for doc_id in top]
        ideal_count = min(len(rel), k)
        ideal = [1.0] * ideal_count
    else:
        actual = [float(gains.get(doc_id, 0.0)) if doc_id in rel else 0.0 for doc_id in top]
        ideal = sorted((float(gains[doc_id]) for doc_id in rel), reverse=True)[:k]
    ideal_dcg = dcg_at_k(ideal, k)
    if ideal_dcg == 0.0:  # 理论不可达：rel 非空且增益全为正时不会走到这里
        return 0.0
    return dcg_at_k(actual, k) / ideal_dcg


def evaluate_query(
    retrieved: Sequence[str],
    relevant: Iterable[str],
    ks: Sequence[int] = DEFAULT_KS,
) -> dict[str, float]:
    """单条 query 的全部指标。键名即报告里的列名。"""
    out: dict[str, float] = {"mrr": reciprocal_rank(retrieved, relevant)}
    for k in ks:
        out[f"recall@{k}"] = recall_at_k(retrieved, relevant, k)
        out[f"precision@{k}"] = precision_at_k(retrieved, relevant, k)
        out[f"ndcg@{k}"] = ndcg_at_k(retrieved, relevant, k)
        out[f"hit@{k}"] = hit_at_k(retrieved, relevant, k)
    return out


def aggregate(per_query: list[dict[str, float]]) -> dict[str, float]:
    """对多条 query 的指标取算术平均。

    每类指标分别对"有相关文档的 query"求平均——没标注的 query 不该
    被算成 0 拉低均值（那会把"没测"混进"测得差"）。
    """
    if not per_query:
        return {}
    keys = sorted({key for row in per_query for key in row})
    return {key: sum(row.get(key, 0.0) for row in per_query) / len(per_query) for key in keys}


# ---------------------------------------------------------------------------
# 置信区间与显著性
#
# 80 条查询上的均值本身带抽样噪声，"A 比 B 高 0.06"不足以说明 A 更好。
# 这里用 bootstrap 重采样给出区间；判断两个策略的差异是否可信，
# 用**配对** bootstrap（同一条查询上两策略的差），而不是各自区间的重叠与否——
# 后者在配对数据上偏保守，容易把真实差异判成不显著。
# ---------------------------------------------------------------------------
BOOTSTRAP_SEED = 20261111  # 固定种子：同一份数据每次跑出的区间完全一致


def bootstrap_ci(values: Sequence[float], n_boot: int = 2000, alpha: float = 0.05,
                 seed: int = BOOTSTRAP_SEED) -> tuple[float, float]:
    """均值的百分位 bootstrap 置信区间。样本少于 2 个时退化为 (v, v)。"""
    data = [float(v) for v in values]
    if len(data) < 2:
        return (data[0] if data else 0.0, data[0] if data else 0.0)
    rng = random.Random(seed)
    n = len(data)
    means = []
    for _ in range(n_boot):
        means.append(sum(data[rng.randrange(n)] for _ in range(n)) / n)
    means.sort()
    low = means[int((alpha / 2) * n_boot)]
    high = means[min(n_boot - 1, int((1 - alpha / 2) * n_boot))]
    return (low, high)


def paired_bootstrap(diffs: Sequence[float], n_boot: int = 2000, alpha: float = 0.05,
                     seed: int = BOOTSTRAP_SEED) -> dict:
    """配对 bootstrap：检验两条策略在同一批查询上的差值是否显著异于 0。

    返回差值的均值、置信区间，以及双侧 p 值（重采样后跨过 0 的比例）。
    p 值用的是"分布中以 0 为界的尾部比例"这一常见近似，样本量很小时
    只能当参考，不当成严格的假设检验结论。
    """
    data = [float(v) for v in diffs]
    if len(data) < 2:
        return {"mean": data[0] if data else 0.0, "lo": 0.0, "hi": 0.0, "p": 1.0}
    observed = sum(data) / len(data)
    low, high = bootstrap_ci(data, n_boot=n_boot, alpha=alpha, seed=seed)
    if observed == 0.0:
        # 观测差值恒为 0：没有任何方向的证据，p 必须是 1 而不是 0。
        # 用 `<=` 数左尾会把"恰好为 0"算成负向，从而得出 p=0 的荒谬结论。
        return {"mean": 0.0, "lo": low, "hi": high, "p": 1.0}
    rng = random.Random(seed + 1)
    n = len(data)
    means = []
    for _ in range(n_boot):
        means.append(sum(data[rng.randrange(n)] for _ in range(n)) / n)
    # 双侧近似：数"落在观测方向反面"的重采样均值比例，两倍后截断到 1
    if observed > 0:
        opposite = sum(1 for m in means if m <= 0) / n_boot
    else:
        opposite = sum(1 for m in means if m >= 0) / n_boot
    p = min(1.0, 2 * opposite)
    return {"mean": observed, "lo": low, "hi": high, "p": p}
