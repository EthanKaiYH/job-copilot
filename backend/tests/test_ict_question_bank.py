"""ICT 结构化题库：解析、校验、公开/私有分离、变式与结论归一。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.utils import ResourceUtils
from app.services.ict_question_bank import (
    HINT_TEXT,
    QuestionBankError,
    UPSTREAM_COMMIT,
    interpret_answer,
    load_question_bank,
    normalize_option_letter,
    parse_question_bank,
)

BANK_PATH = Path(__file__).resolve().parents[1] / "resources" / "skills" / "interview-code-tracing" / "references" / "question-bank.md"


@pytest.fixture
def real_bank():
    old = ResourceUtils._RESOURCE_PATH
    ResourceUtils.init(str(Path(__file__).resolve().parents[1] / "resources"))
    try:
        yield load_question_bank()
    finally:
        ResourceUtils._RESOURCE_PATH = old


def test_bank_parses_all_24_questions_from_vendored_markdown(real_bank):
    lines = BANK_PATH.read_text(encoding="utf-8").splitlines()
    assert len(real_bank.questions) == 24
    assert [q.question_id for q in real_bank.questions] == [f"T{i:02d}" for i in range(1, 25)]
    assert len(real_bank.directions) == 12
    assert real_bank.directions["重试与恢复"] == ("T05", "T06", "T08")
    assert real_bank.directions["快照变化"] == ("T09",)
    assert real_bank.directions["登记与事件"] == ("T01", "T04")

    languages = [q.language for q in real_bank.questions]
    assert languages.count("sql") == 6
    assert languages.count("python") == 18

    for q in real_bank.questions:
        assert q.prompt and q.code
        assert q.direction in real_bank.directions
        assert [key for key, _ in q.options] == ["A", "B", "C", "D"]
        assert q.answer in {key for key, _ in q.options}
        assert q.explanation
        # 每道题都能回溯到上游文件里的具体行：起始行就是该题标题行
        assert lines[q.source_start_line - 1].startswith(f"## {q.question_id} {q.title}")
        assert q.source_start_line <= q.source_end_line <= len(lines)
        assert q.source_file.endswith("references/question-bank.md")
        assert q.upstream_commit == UPSTREAM_COMMIT
        assert q.skill_version == "1.0.0"


def test_public_dict_excludes_private_judge_card_and_hint(real_bank):
    expected_public_keys = {
        "question_id", "title", "direction", "type", "difficulty", "language",
        "prompt", "code", "options", "allow_hint",
    }
    for q in real_bank.questions:
        public = q.public_dict()
        assert set(public) == expected_public_keys
        public_json = json.dumps(public, ensure_ascii=False)
        assert q.explanation not in public_json
        assert '"answer"' not in public_json and "正解" not in public_json and "判题卡" not in public_json
        assert q.hint() not in public_json and "explanation" not in public_json
        assert "judge" not in public_json
        private = q.private_dict()
        assert private["answer"] == q.answer
        assert private["answer_text"] == q.answer_text()
        assert private["explanation"] == q.explanation
        assert private["judge_card"].startswith(f"正解 {q.answer}")
        assert private["judge_rule"] == {
            "type": "single_choice",
            "correct_option": q.answer,
            "order_matters": q.language == "sql" and "order by" in q.code.lower(),
        }
        assert private["key_steps"] == [q.explanation]
        assert private["business_meaning"] == q.explanation
        assert private["hint"] == HINT_TEXT[q.language]


def test_snapshot_separates_public_private_and_is_a_copy(real_bank):
    question = real_bank.get("T01")
    snap1 = question.snapshot(3)
    assert snap1["public"]["display_no"] == 3
    assert set(snap1["public"]) >= {"question_id", "display_no", "is_replacement", "is_retry_variant"}
    assert "answer" not in snap1["public"] and "explanation" not in snap1["public"]
    assert snap1["private"]["answer"] == question.answer
    assert snap1["source"]["start_line"] == question.source_start_line

    snap1["public"]["prompt"] = "被篡改"
    snap1["public"]["options"][0]["text"] = "被篡改"
    snap2 = question.snapshot(4)
    assert snap2["public"]["prompt"] == question.prompt
    assert snap2["public"]["options"][0]["text"] == question.options[0][1]
    assert snap2["public"]["display_no"] == 4

    replacement = question.snapshot(6, is_replacement=True, replacement_for="T09")
    assert replacement["public"]["is_replacement"] is True
    assert replacement["public"]["replacement_for"] == "T09"
    retry_snap = question.snapshot(1, is_retry_variant=True, variant_of="T04")
    assert retry_snap["public"]["is_retry_variant"] is True
    assert retry_snap["public"]["variant_of"] == "T04"


def test_variants_are_same_direction_builtin_questions_only(real_bank):
    assert [q.question_id for q in real_bank.variants_for("T01")] == ["T04"]
    assert [q.question_id for q in real_bank.variants_for("T04")] == ["T01"]
    assert [q.question_id for q in real_bank.variants_for("T05")] == ["T06", "T08"]
    # 快照变化只有一道内置题：没有已校验变式，复练必须明确降级
    assert real_bank.variants_for("T09") == []
    for q in real_bank.questions:
        for variant in real_bank.variants_for(q.question_id):
            assert variant.question_id != q.question_id
            assert variant.direction == q.direction
            assert variant in real_bank.questions
            assert variant.source_start_line > 0


def _mutated(mutator) -> str:
    text = BANK_PATH.read_text(encoding="utf-8")
    mutated = mutator(text)
    assert mutated != text
    return mutated


def test_parse_rejects_broken_bank():
    # 1) 题号重复
    with pytest.raises(QuestionBankError, match="题号重复"):
        parse_question_bank(_mutated(lambda t: t.replace("## T02 温室巡检", "## T01 温室巡检")))
    # 2) 方向索引引用了不存在的题号
    with pytest.raises(QuestionBankError, match="不存在的题号"):
        parse_question_bank(_mutated(lambda t: t.replace("| 监测与告警 | T23、T24 |", "| 监测与告警 | T23、T99 |")))
    # 3) 题目没有登记在方向索引
    with pytest.raises(QuestionBankError, match="未登记"):
        parse_question_bank(_mutated(lambda t: t.replace("| 快照变化 | T09 |\n", "")))
    # 4) 正解不在选项集合：删掉 D 选项行，只剩 3 个选项
    with pytest.raises(QuestionBankError, match="4 个选项"):
        parse_question_bank(_mutated(lambda t: t.replace("- D `['elm', 'fir']`\n", "")))
    # 5) 选项行字母非法（E）或选项字母集合不是 A/B/C/D
    with pytest.raises(QuestionBankError, match="选项行格式无法解析|A/B/C/D"):
        parse_question_bank(_mutated(lambda t: t.replace("- D `['elm', 'fir']`", "- E `['elm', 'fir']`")))
    # 6) 缺少解释
    with pytest.raises(QuestionBankError, match="缺少解释"):
        parse_question_bank(_mutated(lambda t: t.replace("- 按登记顺序只发首次出现的标签。\n", "")))
    # 7) SQL 多行结果缺少 ORDER BY 判题依据
    with pytest.raises(QuestionBankError, match="ORDER BY"):
        parse_question_bank(_mutated(lambda t: t.replace("GROUP BY zone ORDER BY zone;", "GROUP BY zone;")))
    # 8) 缺少代码块语言
    with pytest.raises(QuestionBankError, match="缺少代码块|语言不支持"):
        parse_question_bank(_mutated(lambda t: t.replace("```python\nseen = set()", "```text\nseen = set()")))


def test_every_builtin_question_has_exactly_one_unique_correct_option(real_bank):
    """选择题正确结果只对应一个选项：选项文本互不相同，答案字母唯一。"""
    for q in real_bank.questions:
        texts = [t for _, t in q.options]
        assert len(set(texts)) == 4, f"{q.question_id} 选项文本重复"
        assert sum(1 for key, _ in q.options if key == q.answer) == 1
        assert q.question_type == "single_choice"
        assert q.difficulty == "standard"


def test_option_letter_normalization():
    assert normalize_option_letter("C") == "C"
    assert normalize_option_letter("c") == "C"
    assert normalize_option_letter("C.") == "C"
    assert normalize_option_letter("（B）") == "B"
    assert normalize_option_letter("答案：C") == "C"
    assert normalize_option_letter("选 C，因为") == "C"
    assert normalize_option_letter("Ｃ") == "C"
    assert normalize_option_letter("D 选项计数不对") == "D"
    # 英文自写输出不应被误判成选项 A
    assert normalize_option_letter("a list of things") == ""
    assert normalize_option_letter("输出 [0, 2]") == ""
    assert normalize_option_letter("3") == ""


def test_interpret_answer_maps_choice_conclusion_text_and_conflicts(real_bank):
    t01 = real_bank.get("T01")
    options = t01.option_dicts()
    assert interpret_answer("C", "", options)["selected_option"] == "C"
    assert interpret_answer("", "C", options)["selected_option"] == "C"
    assert interpret_answer("", "答案：C", options)["selected_option"] == "C"
    # 自写输出与选项文本一致（即使空格不同）
    assert interpret_answer("", "['elm','ash','fir']", options)["selected_option"] == "C"
    assert interpret_answer("", "输出是 ['elm', 'ash', 'fir']", options)["selected_option"] == "C"

    conflict = interpret_answer("B", "['elm', 'ash', 'fir']", options)
    assert conflict["conflict"] is True and conflict["selected_option"] == ""
    assert conflict["detail"] == "选项与自写输出冲突"

    # 选项与显式字母互相冲突
    conflict2 = interpret_answer("B", "答案：C", options)
    assert conflict2["conflict"] is True

    # 结构化输出短列表（[0, 2]）也要能匹配到选项
    t04 = real_bank.get("T04")
    assert interpret_answer("", "输出是 [0, 2]", t04.option_dicts())["selected_option"] == "B"
    # 数字选项：完整输出能命中，但"第 3 步"不能误命中
    t02 = real_bank.get("T02")
    assert interpret_answer("", "3", t02.option_dicts())["selected_option"] == "D"
    assert interpret_answer("", "输出 3", t02.option_dicts())["selected_option"] == "D"
    assert interpret_answer("", "先算第 3 步", t02.option_dicts())["selected_option"] == ""

    # 自写输出不属于任何选项：不算冲突，交由判分按文本比对判错
    other = interpret_answer("", "我猜是 [9, 9, 9]", options)
    assert other["conflict"] is False and other["selected_option"] == ""
    assert other["conclusion"] == "我猜是 [9, 9, 9]"
    # 什么都没有
    empty = interpret_answer("", "", options)
    assert empty["conflict"] is False and empty["selected_option"] == ""
    assert empty["detail"] == "缺少最终结论"


def test_load_question_bank_uses_resource_utils_root(tmp_path):
    skill_dir = tmp_path / "skills" / "interview-code-tracing" / "references"
    skill_dir.mkdir(parents=True)
    (skill_dir / "question-bank.md").write_text(
        "# 内置题库\n\n## 业务方向\n\n| 方向 | 题号 |\n| --- | --- |\n| 演示 | T01 |\n\n"
        "## T01 演示题\n\n### 题面\n\n请判断输出。\n\n```python\nprint(1)\n```\n\n"
        "- A `1`\n- B `2`\n- C `3`\n- D `4`\n\n### 判题卡\n\n- 正解 A\n- 恒为 1。\n",
        encoding="utf-8",
    )
    old = ResourceUtils._RESOURCE_PATH
    ResourceUtils.init(str(tmp_path))
    try:
        bank = load_question_bank()
        assert len(bank.questions) == 1
        assert bank.questions[0].question_id == "T01"
        assert bank.source_path == os.path.realpath(skill_dir / "question-bank.md")
    finally:
        ResourceUtils._RESOURCE_PATH = old

    with pytest.raises(QuestionBankError, match="不存在"):
        load_question_bank(str(tmp_path / "missing.md"))