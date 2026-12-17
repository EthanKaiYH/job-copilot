"""ISSUE-16d：kb_kappa 一致性计算，全部用**手算过的**数值校验。

中间值的完整手算过程写在各测试的注释里，改公式前先重推。
"""

from __future__ import annotations

import pytest

from scripts.kb_kappa import kappa, main, read_scores

# ---------------------------------------------------------------------------
# 手算基准
# ---------------------------------------------------------------------------
def test_perfect_agreement_is_one():
    assert kappa([2, 3, 0, 1], [2, 3, 0, 1]) == (1.0, 1.0)


def test_chance_agreement_is_zero():
    """构造 Pe == Po 的"随机一致"：A=[0,0,1,1]，B=[0,1,0,1]。

    手算：Po = 2/4 = 0.5；pA=[0.5,0.5]，pB=[0.5,0.5]，类别并集 {0,1}；
    Pe = 0.5*0.5 + 0.5*0.5 = 0.5；κ = (0.5-0.5)/(1-0.5) = 0。
    加权（K=2，w(0,1)=w(1,0)=0）：Po_w = 0.5，Pe_w = 0.25+0.25 = 0.5 → κ_w = 0。
    """
    assert kappa([0, 0, 1, 1], [0, 1, 0, 1]) == (0.0, 0.0)


def test_hand_computed_middle_value():
    """10 个样本、有一个差一档的中间值。

    手算（A→B 配对）：(2,2),(3,3),(0,0),(1,1),(2,3),(3,3),(0,0),(1,2),(2,2),(2,1)
    一致对：(2,2)x2, (3,3)x2, (0,0)x2, (1,1)x1 → Po = 7/10 = 0.7
    边际 pA = [0.2, 0.2, 0.4, 0.2]，pB = [0.2, 0.2, 0.3, 0.3]（类别并集 {0,1,2,3}）
    Pe = 0.2*0.2 + 0.2*0.2 + 0.4*0.3 + 0.2*0.3 = 0.26
    κ = (0.7 − 0.26)/(1 − 0.26) = 0.44/0.74 = 22/37 ≈ 0.5946

    加权（K=4，w = 1 − (i−j)²/9；|i−j|=1 → 8/9）：
    Po_w = 7×1 + 3×(8/9) = 29/3，归一 → Po_w = 29/30
    Pe_w 按 16 组 i,j 求和（分数精确值）：
      i=0: 1/25 + 8/225 + 1/30 + 0 = 49/450
      i=1: 8/225 + 1/25 + 4/75 + 1/30 = 73/450
      i=2: 2/45 + 16/225 + 3/25 + 8/9*(2/5)*(3/10) = 20+32+54+48 → 154/450
      i=3: 0 + 1/45 + 4/75 + 3/50 = 10+24+27 → 61/450
    Pe_w = 337/450；Po_w = 435/450
    κ_w = (435−337)/(450−337) = 98/113 ≈ 0.8673
    """
    a = [2, 3, 0, 1, 2, 3, 0, 1, 2, 2]
    b = [2, 3, 0, 1, 3, 3, 0, 2, 2, 1]
    kappa_value, kappa_weighted = kappa(a, b)
    assert kappa_value == pytest.approx(22 / 37, abs=1e-12)
    assert kappa_weighted == pytest.approx(98 / 113, abs=1e-12)
    # 差一档被权重部分原谅：加权 κ 高于无权重 κ
    assert kappa_weighted > kappa_value


def test_all_off_by_one_disagreement_is_zero():
    """全部差一档：无权重下全不一致；加权下 w(0,1)=0 也全不一致——两者同为 0。

    手算：A=[0,0,0,0]，B=[1,1,1,1]，类别 {0,1}，K=2，w(0,1)=w(1,0)=0。
    Po = 0；pA=[1,0]，pB=[0,1]；Pe = 0 → κ = (0-0)/(1-0) = 0。
    Po_w = 4×w(0,1)/4 = 0；Pe_w = w(0,0)*1*0 + w(0,1)*1*1 + w(1,0)*0*1 + w(1,1)*0*0 = 0
    → κ_w = 0。"差一档被原谅"的行为见上面中间值用例（0.867 > 0.595）。
    """
    assert kappa([0, 0, 0, 0], [1, 1, 1, 1]) == (0.0, 0.0)


def test_degenerate_single_category_is_one():
    """两位都只打了 2：Pe=1 退化，约定 κ=1.0（并提示样本要覆盖各级，SOP 层面问题）。"""
    assert kappa([2, 2, 2], [2, 2, 2]) == (1.0, 1.0)


# ---------------------------------------------------------------------------
# 文件读取与对齐
# ---------------------------------------------------------------------------
TEMPLATE_HEADER = "item_id,source,rater,score,evidence,issue_type,comment,timestamp"


def _write_csv(path, rows: list[str]) -> None:
    path.write_text("\n".join([TEMPLATE_HEADER, *rows]) + "\n", encoding="utf-8-sig")


def test_read_scores_parses_template(tmp_path):
    csv_path = tmp_path / "rater1.csv"
    _write_csv(csv_path, [
        "kb-001,种子条目,rater1,2,依据：条目正文,None,备注,2026-11-14T10:00:00",
        "kb-002,chat 抽样,rater1,3,依据：回答与材料一致,None,,2026-11-14T10:01:00",
    ])
    assert read_scores(csv_path) == {"kb-001": "2", "kb-002": "3"}


def test_read_scores_rejects_duplicate_item_id(tmp_path):
    csv_path = tmp_path / "rater1.csv"
    _write_csv(csv_path, ["kb-001,x,rater1,2,e,None,,t", "kb-001,x,rater1,3,e,None,,t"])
    with pytest.raises(SystemExit, match="重复"):
        read_scores(csv_path)


def test_read_scores_rejects_missing_columns(tmp_path):
    csv_path = tmp_path / "bad.csv"
    csv_path.write_text("id,score\n1,2\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="item_id"):
        read_scores(csv_path)


def test_main_reports_misaligned_and_invalid(tmp_path, capsys):
    """缺项与非法分数都单独列出；对齐样本正常算 κ。"""
    csv_a = tmp_path / "rater1.csv"
    csv_b = tmp_path / "rater2.csv"
    _write_csv(csv_a, [
        "kb-001,x,rater1,2,e,None,,t",
        "kb-002,x,rater1,2,e,None,,t",
        "kb-only-a,x,rater1,3,e,None,,t",
        "kb-bad,x,rater1,9,e,None,,t",
    ])
    _write_csv(csv_b, [
        "kb-001,x,rater2,2,e,None,,t",
        "kb-002,x,rater2,3,e,None,,t",
        "kb-only-b,x,rater2,1,e,None,,t",
        "kb-bad,x,rater2,abc,e,None,,t",
    ])
    assert main(["--rater-a", str(csv_a), "--rater-b", str(csv_b)]) == 0
    output = capsys.readouterr().out
    assert "对齐样本数：2" in output
    assert "kb-only-a" in output and "kb-only-b" in output
    # kb-bad 双方都无效：无效列表提到，不参与计算
    assert "kb-bad" in output
    assert "Cohen" in output
