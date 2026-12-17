"""ISSUE-16c：kb_expand 离线扩充脚本的判定逻辑。

覆盖：各状态判定（candidate/dup_exact/dup_near/invalid）、source/license 必填、
长度 50–4000、控制字符清理、阈值参数、输出列、确定性（同输入同输出）。
"""

from __future__ import annotations

import csv
import json

from scripts.kb_expand import (
    CSV_COLUMNS,
    CONTENT_MAX_CHARS,
    CONTENT_MIN_CHARS,
    bigram_jaccard,
    clean_content,
    expand,
)

# 正文必须 ≥50 字：用足够长的中性示例文本
_LONG = "Python 装饰器本质上是一个接受函数并返回新函数的可调用对象，它常用于日志记录、权限校验、性能计时与结果缓存，@wraps 用于保留被包装函数的元信息。"
_LONG_ALT = "Python 上下文管理器基于 with 语句协议实现，__enter__ 与 __exit__ 保证资源释放，典型场景包括数据库事务、文件句柄与线程锁的获取释放管理。"
_SHORT = "太短的一段话。"


def _cand(**overrides) -> dict:
    base = {
        "title": "装饰器要点",
        "category": "python_backend",
        "content": _LONG,
        "source": "https://docs.python.org/3/glossary.html",
        "license": "自有整理",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 各状态判定
# ---------------------------------------------------------------------------
def test_valid_candidate_passes():
    results = expand([_cand()], [], near_threshold=0.8)
    assert results[0]["status"] == "candidate"
    assert results[0]["candidate_id"] == "cand_0000"


def test_missing_source_or_license_is_invalid():
    results = expand([_cand(source="")], [], near_threshold=0.8)
    assert results[0]["status"] == "invalid"
    assert "source/license" in results[0]["reason"]
    results = expand([_cand(license="")], [], near_threshold=0.8)
    assert results[0]["status"] == "invalid"


def test_missing_basic_fields_is_invalid():
    results = expand([_cand(title="")], [], near_threshold=0.8)
    assert results[0]["status"] == "invalid"
    assert "缺少" in results[0]["reason"]
    assert expand([{"title": "x"}], [], near_threshold=0.8)[0]["status"] == "invalid"


def test_bad_category_is_invalid():
    results = expand([_cand(category="music")], [], near_threshold=0.8)
    assert results[0]["status"] == "invalid"
    assert "非法分类" in results[0]["reason"]


def test_content_length_bounds():
    results = expand([_cand(content=_SHORT)], [], near_threshold=0.8)
    assert results[0]["status"] == "invalid"
    assert "不足" in results[0]["reason"]
    results = expand([_cand(content="长" * (CONTENT_MAX_CHARS + 1))], [], near_threshold=0.8)
    assert results[0]["status"] == "invalid"
    assert "超过" in results[0]["reason"]
    # 边界值：恰好 50 / 4000 字都合法
    assert expand([_cand(content="字" * CONTENT_MIN_CHARS)], [], near_threshold=0.8)[0]["status"] == "candidate"
    assert expand([_cand(content="字" * CONTENT_MAX_CHARS)], [], near_threshold=0.8)[0]["status"] == "candidate"


def test_control_chars_are_cleaned():
    dirty = "正文\x00带\x01控制字符\x07以及\u200b零宽空格。" + "补充说明文字。Python 装饰器。" * 3
    results = expand([_cand(content=dirty)], [], near_threshold=0.8)
    assert "\x00" not in results[0]["content"]
    assert "\x01" not in results[0]["content"]
    assert "\u200b" not in results[0]["content"]
    assert "\n" in clean_content("第一行\n第二行")  # 换行保留


def test_exact_dup_against_existing():
    existing = [{"title": "已有装饰器条目", "content": _LONG}]
    results = expand([_cand()], existing, near_threshold=0.8)
    assert results[0]["status"] == "dup_exact"
    assert results[0]["nearest_title"] == "已有装饰器条目"


def test_exact_dup_within_batch():
    results = expand([_cand(), _cand(title="换个标题")], [], near_threshold=0.8)
    assert results[0]["status"] == "candidate"
    assert results[1]["status"] == "dup_exact"


def test_near_dup_flagged_with_threshold():
    # 与 _LONG 只差结尾 3 个字：二元组大部分重合（实测相似度 ≈0.86）
    near = _LONG[:-3] + "并支持嵌套使用。"
    assert 0.8 <= bigram_jaccard(_LONG, near) < 1.0
    existing = [{"title": "相似旧条目", "content": near}]
    results = expand([_cand()], existing, near_threshold=0.8)
    assert results[0]["status"] == "dup_near"
    assert results[0]["nearest_title"] == "相似旧条目"
    assert results[0]["similarity"] == f"{bigram_jaccard(_LONG, near):.4f}"


def test_below_threshold_passes_as_candidate():
    # 两段完全不同主题的文本，相似度低
    assert bigram_jaccard(_LONG, _LONG_ALT) < 0.8
    existing = [{"title": "上下文管理器", "content": _LONG_ALT}]
    results = expand([_cand()], existing, near_threshold=0.8)
    assert results[0]["status"] == "candidate"


def test_threshold_parameter_takes_effect():
    near = _LONG[:-3] + "并支持嵌套使用。"
    existing = [{"title": "相似旧条目", "content": near}]
    # 阈值 1.0：再像也不是"完全相同"，不再标近重复
    assert expand([_cand()], existing, near_threshold=1.0)[0]["status"] == "candidate"
    # 阈值 0：只要有一点二元组重合就标近重复
    assert expand([_cand()], existing, near_threshold=0.0)[0]["status"] == "dup_near"


# ---------------------------------------------------------------------------
# 输出与确定性
# ---------------------------------------------------------------------------
def test_csv_output_columns(tmp_path):
    from scripts.kb_expand import write_csv

    results = expand(
        [_cand(), _cand(content=_SHORT), _cand(content=_LONG_ALT)],
        [{"title": "已有", "content": _LONG}],
        near_threshold=0.8,
    )
    out = tmp_path / "review_queue.csv"
    write_csv(results, out)
    with out.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 3
    assert set(rows[0].keys()) == set(CSV_COLUMNS)
    assert [r["status"] for r in rows] == ["dup_exact", "invalid", "candidate"]


def test_deterministic_same_input_same_output(tmp_path):
    from scripts.kb_expand import main

    candidates_file = tmp_path / "candidates.jsonl"
    candidates_file.write_text(
        json.dumps(_cand(), ensure_ascii=False) + "\n" + json.dumps(_cand(title="另一个"), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    out_a = tmp_path / "a.csv"
    out_b = tmp_path / "b.csv"
    assert main(["--candidates", str(candidates_file), "--out", str(out_a)]) == 0
    assert main(["--candidates", str(candidates_file), "--out", str(out_b)]) == 0
    assert out_a.read_bytes() == out_b.read_bytes()


def test_main_rejects_bad_threshold(tmp_path):
    from scripts.kb_expand import main

    candidates_file = tmp_path / "candidates.jsonl"
    candidates_file.write_text(json.dumps(_cand(), ensure_ascii=False), encoding="utf-8")
    # argparse.error → SystemExit(2)；阈值越界直接拒绝，不产出文件
    with __import__("pytest").raises(SystemExit):
        main(["--candidates", str(candidates_file), "--out", str(tmp_path / "x.csv"), "--near-threshold", "1.5"])
