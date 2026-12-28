"""TCA 等级决策策略引擎（计划 §4.8 / §4.9 / §8.5）。

确定性规则：LLM 只给五维分数建议，等级与升级一律由本模块计算。
任何缺失条件导致不能升级时，保持/待复核并写明原因，绝不用模型总体判断覆盖门槛。

五维（§4.7）：principle / implementation / reasoning / verification / transfer，每项 0–4。
H0–H4（§4.9）：L3/L4 的关键证据只接受 H0/H1；H2+ 的回答不能单独支撑 L3/L4。
答案暴露 unknown/yes 不能作为 L3/L4 的关键证据。
"""

from __future__ import annotations

DIMENSIONS = ("principle", "implementation", "reasoning", "verification", "transfer")


def _valid_scores(scores: dict) -> dict[str, int | None]:
    """校验五维分数：必须是 0–4 整数；缺失/非法一律视为 pending（§8.5）。"""
    result: dict[str, int | None] = {}
    for dim in DIMENSIONS:
        value = scores.get(dim)
        if isinstance(value, bool) or not isinstance(value, int):
            result[dim] = None
            continue
        result[dim] = value if 0 <= value <= 4 else None
    return result


def decide_level(
    scores: dict,
    *,
    help_levels: list[str],
    exposure: str,
    has_transfer_variant: bool = False,
) -> dict:
    """计算等级决策。

    scores: 五维分数（LLM 建议或人工），值 int 0–4；缺失/非法按 pending。
    help_levels: 该 KP 全部 attempt 的 help_level 列表（H0–H4/pending）。
    exposure: 最新作答的答案暴露（yes/no/unknown）。
    has_transfer_variant: 是否完成过真实变式迁移（§4.8 L4 强制条件）。

    返回：{level, conservative_level, total, pending_dims, reasons, blocked_by, confidence}。
    level 为 None 表示总分 pending，不做任何升级。
    """
    checked = _valid_scores(scores)
    pending_dims = [d for d, v in checked.items() if v is None]

    if pending_dims:
        complete = {d: v for d, v in checked.items() if v is not None}
        conservative = _level_from_scores(
            complete, help_levels, exposure, has_transfer_variant
        )[0]
        return {
            "level": None,
            "conservative_level": conservative,
            "total": None,
            "pending_dims": pending_dims,
            "reasons": [f"维度 pending：{', '.join(pending_dims)}，总分 pending，不升级"],
            "blocked_by": pending_dims,
            "confidence": "low",
        }

    total = sum(checked.values())
    level, blocked_by, reasons = _level_from_scores(
        checked, help_levels, exposure, has_transfer_variant, total=total
    )
    confidence = _confidence(help_levels)
    return {
        "level": level,
        "conservative_level": level,
        "total": total,
        "pending_dims": [],
        "reasons": reasons,
        "blocked_by": blocked_by,
        "confidence": confidence,
    }


def _level_from_scores(
    checked: dict[str, int],
    help_levels: list[str],
    exposure: str,
    has_transfer_variant: bool,
    *,
    total: int | None = None,
) -> tuple[str | None, list[str], list[str]]:
    """按 §4.8 门槛逐级判定。返回 (level, blocked_by, reasons)。"""
    if total is None:
        total = sum(checked.values())

    reasons: list[str] = [f"五维总分 {total}/20"]
    h01 = _has_h0_h1_evidence(help_levels)
    exposed = exposure in {"yes", "unknown"}

    # L4：五维均 >=3 且 transfer == 4，且完成真实变式（§4.8）
    l4_score_ok = total >= 18 and all(v >= 3 for v in checked.values()) and checked["transfer"] == 4
    l4_blockers: list[str] = []
    if not l4_score_ok:
        l4_blockers.append("五维未达 L4 门槛（总分>=18 且各维>=3 且 transfer==4）")
    if not has_transfer_variant:
        l4_blockers.append("L4 要求完成真实变式迁移")
    if not h01:
        l4_blockers.append("L4 关键证据只接受 H0/H1")
    if exposed:
        l4_blockers.append(f"答案暴露为 {exposure}，不能作为 L4 关键证据")

    # L3：principle/implementation/reasoning >=3，verification >=2
    l3_score_ok = (
        total >= 13
        and checked["principle"] >= 3
        and checked["implementation"] >= 3
        and checked["reasoning"] >= 3
        and checked["verification"] >= 2
    )
    l3_blockers: list[str] = []
    if not l3_score_ok:
        l3_blockers.append("五维未达 L3 门槛（总分>=13 且 p/i/r>=3、verification>=2）")
    if not h01:
        l3_blockers.append("L3 关键证据只接受 H0/H1（H2–H4 不能单独支撑）")
    if exposed:
        l3_blockers.append(f"答案暴露为 {exposure}，不能作为 L3 关键证据")

    if not l4_blockers:
        return "L4", [], reasons
    if not l3_blockers:
        return "L3", l4_blockers, reasons + l4_blockers

    blocked_by = l3_blockers + l4_blockers
    reasons = reasons + blocked_by

    # L2：总分 >=7 且 implementation >=2
    if total >= 7 and checked["implementation"] >= 2:
        return "L2", blocked_by, reasons

    # L1：总分 1–6（仅通常区间，不是自动评级；§4.8）
    if 1 <= total <= 6:
        return "L1", blocked_by, reasons

    # 总分 0：保留原等级，标记需人工复核（§4.8 边界，不自创等级）
    if total == 0:
        blocked_by.append("五维全为 0：维持原等级、标记需人工复核（§4.8 边界）")
        return None, blocked_by, reasons

    return None, blocked_by, reasons


def _has_h0_h1_evidence(help_levels: list[str]) -> bool:
    """L3/L4 关键证据只接受 H0/H1（§4.9）。"""
    return any(h in {"H0", "H1"} for h in help_levels)


def _confidence(help_levels: list[str]) -> str:
    """置信度：H0/H1 独立作答次数越多越高（§4.12 置信度字段）。"""
    independent = sum(1 for h in help_levels if h in {"H0", "H1"})
    if independent >= 3:
        return "high"
    if independent >= 1:
        return "medium"
    return "low"
