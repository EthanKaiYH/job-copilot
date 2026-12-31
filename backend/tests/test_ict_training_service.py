"""ICT 训练服务：选题约束、首答不可变、提示/揭晓、判题复盘、复练与核销。"""

from __future__ import annotations

import copy
import csv
import json
from datetime import datetime
from pathlib import Path

import pytest

from _ict_fixtures import (  # noqa: F401 - ict_env 是 pytest fixture
    BANK_PATH,
    answer_of,
    load_round,
    make_conversation,
    option_text,
    owner_root_for,
    sha256_file,
    update_round_row,
    wrong_choice_for,
)
from _ict_fixtures import ict_env as _ict_env

from app.services.ict_question_bank import HINT_TEXT, load_question_bank
from app.services.ict_training_service import (
    ARTIFACT_NOT_FOUND_MESSAGE,
    NOT_FOUND_MESSAGE,
    IctConflict,
    IctError,
    IctNotFound,
    IctTrainingService,
)

ict_env = _ict_env
ROUND_ID_RE = r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$"


def _bank():
    return load_question_bank()


def _conversation_round_count(conversation_id: str) -> int:
    from app.repositories import DatabaseManager, IctRoundRepository

    session = DatabaseManager.get_session()
    try:
        return len(IctRoundRepository().list_by_conversation(session, conversation_id))
    finally:
        session.close()


# ---------------------------------------------------------------------------
# 开局与选题
# ---------------------------------------------------------------------------


def test_default_simulation_start_issues_five_numbered_questions_with_python_and_sql(ict_env):
    make_conversation("conv_sim", "v_owner")
    svc = IctTrainingService()
    res = svc.start("conv_sim", "v_owner", mode="simulation")
    assert res["ok"] is True and res["action"] == "start"
    view = res["round"]
    assert view["mode"] == "simulation" and view["state"] == "answering"
    assert view["requested_count"] == 5 and view["actual_count"] == 5
    assert view["parent_round_id"] is None
    import re

    assert re.fullmatch(ROUND_ID_RE, view["round_id"])
    qs = view["questions"]
    assert [q["display_no"] for q in qs] == [1, 2, 3, 4, 5]
    assert len({q["question_id"] for q in qs}) == 5
    assert len({q["direction"] for q in qs}) == 5
    assert {q["language"] for q in qs} == {"python", "sql"}
    for q in qs:
        assert q["answer_state"] == "pending" and not q["hinted"] and not q["voided"]
        assert len(q["options"]) == 4 and q["type"] == "single_choice" and q["difficulty"] == "standard"
        assert q["prompt"] and q["code"]
        for private_key in ("private", "source", "answer", "explanation", "judge_card", "key_steps", "hint"):
            assert private_key not in q
    # 发题内容（工具返回值）不得包含标准结果、判题卡、提示或数据根路径
    raw = json.dumps(res, ensure_ascii=False)
    assert "正解" not in raw and "判题卡" not in raw
    assert "explanation" not in raw and "judge_card" not in raw and "key_steps" not in raw
    assert '"answer_text":' not in raw and '"answer_path":' not in raw and '"hint":' not in raw
    assert '"explanation":' not in raw and '"private":' not in raw
    assert str(ict_env.data_root) not in raw and "v_owner" not in raw
    assert res["questions_markdown"].startswith("本轮为二面模拟")
    assert "作答要求" in res["answer_instructions"]
    row = load_round(view["round_id"])
    assert row.owner_key == "v_owner" and row.active_key == "conv_sim"
    assert row.data_root == str(owner_root_for(ict_env, "v_owner"))
    assert row.skill_name == "interview-code-tracing" and row.version == 1


def test_consecutive_rounds_prefer_less_practiced_directions(ict_env):
    make_conversation("conv_seq", "v_seq")
    svc = IctTrainingService()
    first = svc.start("conv_seq", "v_seq")
    d1 = set(first["round"]["directions"])
    assert len(d1) == 5
    assert svc.submit("conv_seq", "v_seq")["archive"]["status"] == "success"
    second = svc.start("conv_seq", "v_seq")
    d2 = set(second["round"]["directions"])
    assert len(d2) == 5
    assert d1.isdisjoint(d2), "连续练习应优先换用本轮对话里较少练过的方向"
    assert {q["language"] for q in second["round"]["questions"]} == {"python", "sql"}
    q1 = {q["question_id"] for q in first["round"]["questions"]}
    q2 = {q["question_id"] for q in second["round"]["questions"]}
    assert q1.isdisjoint(q2)


def test_start_respects_direction_language_and_count_constraints(ict_env):
    make_conversation("conv_c", "v_c")
    svc = IctTrainingService()
    r = svc.start("conv_c", "v_c", directions=["重试与恢复"], question_count=2)
    qs = r["round"]["questions"]
    assert len(qs) == 2 and r["round"]["requested_count"] == 2 and r["round"]["actual_count"] == 2
    assert {q["direction"] for q in qs} == {"重试与恢复"}
    assert {q["question_id"] for q in qs} <= {"T05", "T06", "T08"}
    assert r["notes"] == []
    svc.submit("conv_c", "v_c")

    r = svc.start("conv_c", "v_c", directions=["快照变化"], question_count=3)
    assert [q["question_id"] for q in r["round"]["questions"]] == ["T09"]
    assert r["round"]["requested_count"] == 3 and r["round"]["actual_count"] == 1
    assert any("不足" in note for note in r["notes"])
    svc.submit("conv_c", "v_c")

    r = svc.start("conv_c", "v_c", language="sql", question_count=3)
    qs = r["round"]["questions"]
    assert len(qs) == 3 and all(q["language"] == "sql" for q in qs)
    assert len({q["direction"] for q in qs}) == 3
    svc.submit("conv_c", "v_c")

    r = svc.start("conv_c", "v_c", question_count=1, position="后端开发", difficulty="hard")
    assert len(r["round"]["questions"]) == 1
    assert any("岗位" in note for note in r["notes"])
    assert any("难度" in note for note in r["notes"])
    assert r["round"]["questions"][0]["difficulty"] == "standard"
    svc.submit("conv_c", "v_c")

    with pytest.raises(IctError, match="未知的练习方向"):
        svc.start("conv_c", "v_c", directions=["不存在的方向"])
    with pytest.raises(IctError, match="python 或 sql"):
        svc.start("conv_c", "v_c", language="java")
    with pytest.raises(IctError, match="question_count"):
        svc.start("conv_c", "v_c", question_count=-1)

    # 单题练习：支持题库题号 / 显示题号 / 方向筛选；不存在的题号明确报错
    single = svc.start("conv_c", "v_c", mode="single", question_id="T05")
    assert single["round"]["mode"] == "single"
    assert [q["question_id"] for q in single["round"]["questions"]] == ["T05"]
    assert single["answer_instructions"].startswith("作答要求")
    svc.answer("conv_c", "v_c", [{"question_id": "T05", "choice": "C"}])
    single2 = svc.start("conv_c", "v_c", mode="single", directions=["快照变化"])
    assert [q["question_id"] for q in single2["round"]["questions"]] == ["T09"]
    svc.answer("conv_c", "v_c", [{"question_id": "T09", "choice": "A"}])
    with pytest.raises(IctError, match="不存在"):
        svc.start("conv_c", "v_c", mode="single", question_id="T99")


def test_snapshot_survives_later_bank_source_change(ict_env, tmp_path):
    make_conversation("conv_s1", "v_s")
    make_conversation("conv_s2", "v_s")
    bank_copy = tmp_path / "question-bank.md"
    bank_copy.write_text(BANK_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    svc = IctTrainingService(question_bank_path=str(bank_copy))
    r1 = svc.start("conv_s1", "v_s", mode="single", question_id="T01")
    assert r1["round"]["questions"][0]["prompt"].startswith("展柜登记系统")

    text = bank_copy.read_text(encoding="utf-8")
    text = text.replace("按登记顺序只发首次出现的标签。", "改过的解释：只保留最后出现的标签。")
    text = text.replace("展柜登记系统按下列固定数据处理一次业务。", "改过的题干：展柜登记系统新题面。")
    bank_copy.write_text(text, encoding="utf-8")

    # 旧轮次按开局快照判题：原题干、原判题卡、原解释
    res = svc.answer("conv_s1", "v_s", [{"question_id": "T01", "choice": "C", "reasoning": "原题"}])
    fb = res["feedback"]
    assert fb["status"] == "correct"
    assert fb["explanation"] == "按登记顺序只发首次出现的标签。"
    assert "展柜登记系统按下列固定数据处理一次业务。" in res["review_markdown"]
    assert "改过的" not in res["review_markdown"]

    # 新轮次读取到更新后的题库源文件
    r2 = svc.start("conv_s2", "v_s", mode="single", question_id="T01")
    assert "改过的题干" in r2["round"]["questions"][0]["prompt"]
    res2 = svc.answer("conv_s2", "v_s", [{"question_id": "T01", "choice": "C", "reasoning": "新题"}])
    assert res2["feedback"]["explanation"].startswith("改过的解释")


# ---------------------------------------------------------------------------
# 首答、提示、揭晓
# ---------------------------------------------------------------------------


def test_first_answer_only_choice_reasoning_missing_and_immutability(ict_env):
    make_conversation("conv_f", "v_f")
    svc = IctTrainingService()
    r = svc.start("conv_f", "v_f")
    rid = r["round"]["round_id"]
    qs = r["round"]["questions"]

    correct = answer_of(qs[0]["question_id"])
    a = svc.answer("conv_f", "v_f", [{"question_id": "1", "choice": correct}])
    assert a["recorded"] is True
    assert a["received"] == [{"question_id": qs[0]["question_id"], "display_no": 1, "recorded": True}]
    assert all(p["question_id"] != qs[0]["question_id"] for p in a["pending"])
    assert any("已收到第 1 题" in m for m in a["messages"])
    assert a["round"]["questions"][0]["answer_state"] == "answered"
    assert a["round"]["progress"]["answered"] == 1 and a["round"]["progress"]["pending"] == 4
    rec = json.loads(load_round(rid).answers_json)[qs[0]["question_id"]]
    assert rec["first_answer"]["choice"] == correct
    assert rec["first_answer"]["reasoning"] == ""  # 只有选项：理由未提供
    assert rec["first_answer"]["selected_option"] == correct
    first_snapshot = dict(rec["first_answer"])

    # 同一题第二次提交：首答不变，只追加 followup
    wrong = wrong_choice_for(qs[0])
    a2 = svc.answer(
        "conv_f",
        "v_f",
        [{"question_id": "T01", "choice": wrong, "conclusion": option_text(qs[0], wrong), "reasoning": "改口"}],
    )
    assert a2["recorded"] is False
    assert any("不改变首答" in m for m in a2["messages"])
    rec = json.loads(load_round(rid).answers_json)[qs[0]["question_id"]]
    assert rec["first_answer"] == first_snapshot
    assert len(rec["followups"]) == 1 and rec["followups"][0]["choice"] == wrong

    # 草拟（final=false）不记为首答
    d = svc.answer("conv_f", "v_f", [{"question_id": "2", "choice": "A", "final": False}])
    assert d["recorded"] is False
    assert d["needs_confirmation"][0]["reason"].startswith("草拟")
    assert any(p["question_id"] == qs[1]["question_id"] for p in d["pending"])

    # 冲突 / 未知题号 / 缺结论：一律不记首答，要求确认
    c = svc.answer(
        "conv_f",
        "v_f",
        [
            {"question_id": "3", "choice": "B", "conclusion": option_text(qs[2], "C")},
            {"question_id": "T99", "choice": "A"},
            {"question_id": "4"},
        ],
    )
    assert c["recorded"] is False
    reasons = [item["reason"] for item in c["needs_confirmation"]]
    assert len(reasons) == 3
    assert any("冲突" in r for r in reasons)
    assert any("没有题号" in r or "无法确定题号" in r for r in reasons)
    assert any("缺少最终结论" in r for r in reasons)
    stored = json.loads(load_round(rid).answers_json)
    assert qs[2]["question_id"] not in stored and qs[3]["question_id"] not in stored

    # 自写输出（非选项）也能作为首答原文保留，由判分按文本比对判错
    self_written = svc.answer(
        "conv_f", "v_f", [{"question_id": "4", "conclusion": "我猜输出是 [9, 9]", "reasoning": "手推"}]
    )
    assert self_written["recorded"] is True
    rec4 = json.loads(load_round(rid).answers_json)[qs[3]["question_id"]]
    assert rec4["first_answer"]["conclusion"] == "我猜输出是 [9, 9]"
    assert rec4["first_answer"]["reasoning"] == "手推"
    assert rec4["first_answer"]["selected_option"] == ""


def test_hint_and_reveal_semantics(ict_env):
    make_conversation("conv_h", "v_h")
    svc = IctTrainingService()
    r = svc.start("conv_h", "v_h")
    rid = r["round"]["round_id"]
    qs = r["round"]["questions"]

    h = svc.hint("conv_h", "v_h", "2")
    assert h["hinted"] is True and h["question_id"] == qs[1]["question_id"]
    assert h["hint"] == HINT_TEXT[qs[1]["language"]]
    raw_h = json.dumps(h, ensure_ascii=False)
    assert "正解" not in raw_h and "explanation" not in raw_h
    assert _bank().get(qs[1]["question_id"]).explanation not in raw_h
    row = load_round(rid)
    rec = json.loads(row.answers_json)[qs[1]["question_id"]]
    assert rec["hinted"] is True and row.hinted_count == 1

    # 答前查看答案：记为跳过
    rv = svc.reveal("conv_h", "v_h", "2")
    assert rv["revealed"] is True and rv["counted_as_skipped"] is True
    assert rv["correct_option"] == answer_of(qs[1]["question_id"])
    assert rv["correct_text"] == _bank().get(qs[1]["question_id"]).answer_text()
    assert rv["explanation"] == _bank().get(qs[1]["question_id"]).explanation
    assert rv["round"]["questions"][1]["answer_state"] == "skipped"
    assert rv["round"]["progress"]["skipped"] == 1

    # 揭晓之后才作答：不改变跳过状态，只追加记录
    later = svc.answer("conv_h", "v_h", [{"question_id": "2", "choice": answer_of(qs[1]["question_id"])}])
    assert later["recorded"] is False
    assert any("已查看答案" in m for m in later["messages"])
    assert later["round"]["questions"][1]["answer_state"] == "skipped"

    # 已提交首答后再揭晓：保留首答，不算跳过
    svc.answer("conv_h", "v_h", [{"question_id": "1", "choice": wrong_choice_for(qs[0])}])
    rv2 = svc.reveal("conv_h", "v_h", "1")
    assert rv2["counted_as_skipped"] is False
    assert "保留首答" in rv2["message"]
    assert rv2["round"]["questions"][0]["answer_state"] == "answered"

    # 提示不会重复计数
    h2 = svc.hint("conv_h", "v_h", "2")
    assert h2["hinted"] is True
    assert load_round(rid).hinted_count == 1

    # 提示不指明题号且有多题时要求指明
    with pytest.raises(IctError, match="请指明要提示的题号"):
        svc.hint("conv_h", "v_h", "")


# ---------------------------------------------------------------------------
# 判题、复盘与归档
# ---------------------------------------------------------------------------


def test_submit_simulation_judges_and_archives(ict_env):
    make_conversation("conv_j", "v_j")
    svc = IctTrainingService()
    r = svc.start("conv_j", "v_j")
    rid = r["round"]["round_id"]
    qs = r["round"]["questions"]

    svc.answer(
        "conv_j", "v_j",
        [{"question_id": qs[0]["question_id"], "choice": answer_of(qs[0]["question_id"]), "reasoning": "先看 set 去重"}],
    )
    wrong2 = wrong_choice_for(qs[1])
    svc.answer(
        "conv_j", "v_j",
        [{"question_id": qs[1]["question_id"], "choice": wrong2, "reasoning": "边界少算了一个"}],
    )
    svc.hint("conv_j", "v_j", qs[2]["question_id"])
    svc.answer("conv_j", "v_j", [{"question_id": qs[2]["question_id"], "choice": answer_of(qs[2]["question_id"])}])
    svc.reveal("conv_j", "v_j", qs[3]["question_id"])
    # qs[4] 不作答

    res = svc.submit("conv_j", "v_j")
    view = res["round"]
    summary = res["review"]["summary"]
    assert view["state"] == "completed" and view["reviewed"] is True and view["completed_at"]
    assert view["parent_round_id"] is None
    assert summary == {
        "total": 5, "answered": 3, "correct": 2, "incorrect": 1,
        "skipped": 2, "hinted": 1, "accuracy": 0.6667, "accuracy_text": "66.7%",
    }
    assert view["progress"] == {"answered": 3, "pending": 0, "skipped": 2, "hinted": 1}
    review_qs = {q["question_id"]: q for q in res["review"]["questions"]}
    assert review_qs[qs[0]["question_id"]]["status"] == "correct"
    assert review_qs[qs[1]["question_id"]]["status"] == "incorrect"
    assert review_qs[qs[2]["question_id"]]["status"] == "correct" and review_qs[qs[2]["question_id"]]["hinted"] is True
    assert review_qs[qs[3]["question_id"]]["status"] == "skipped" and review_qs[qs[3]["question_id"]]["revealed"] is True
    assert review_qs[qs[4]["question_id"]]["status"] == "skipped" and review_qs[qs[4]["question_id"]]["first_answer"] is None
    for item in res["review"]["questions"]:
        question = _bank().get(item["question_id"])
        assert item["correct_option"] == question.answer
        assert item["correct_text"] == question.answer_text()
        assert item["explanation"] == question.explanation
        assert item["key_steps"] == [question.explanation]
        assert item["business_meaning"] == question.explanation
        assert item["open_feedback"] == ""
    retry_ids = [item["question_id"] for item in res["review"]["retry_candidates"]]
    assert retry_ids == [qs[1]["question_id"]]

    md = res["review_markdown"]
    assert "## 逐题复盘" in md
    assert "先看 set 去重" in md and "边界少算了一个" in md
    assert qs[0]["prompt"] in md and qs[0]["code"] in md
    assert "正解：" in md and "关键推理：" in md and "可立即复练的错因" in md
    assert "### 第 4 题" in md and "答前查看答案" in md and "未作答" in md

    # 归档产物真实落地
    arc = res["archive"]
    assert arc["status"] == "success" and res["archive_error"] == ""
    owner_root = owner_root_for(ict_env, "v_j")
    score_path = owner_root / "rounds" / rid / "score.md"
    index_path = owner_root / "index.csv"
    assert score_path.is_file() and index_path.is_file()
    assert arc["score_sha256"] == sha256_file(score_path)
    assert arc["artifacts"][0]["url"].endswith(f"/rounds/{rid}/artifacts/score.md")
    assert arc["artifacts"][1]["url"].endswith(f"/rounds/{rid}/artifacts/index.csv")
    # 响应不暴露数据根绝对路径 / 原始 owner
    raw = json.dumps(res, ensure_ascii=False)
    assert str(ict_env.data_root) not in raw and "v_j" not in raw
    content = score_path.read_text(encoding="utf-8")
    assert "# 二面模拟复盘" in content and "正解：" in content

    rows = list(csv.DictReader(index_path.read_text(encoding="utf-8-sig").splitlines()))
    assert len(rows) == 1
    assert rows[0]["round_id"] == rid and rows[0]["accuracy"] == "66.7%" and rows[0]["hinted"] == "1"
    assert rows[0]["report_path"] == f"rounds/{rid}/score.md"
    row = load_round(rid)
    assert row.state == "completed" and row.active_key is None and row.completed_at is not None
    assert row.score_sha256 == arc["score_sha256"]
    assert row.answered_count == 3 and row.correct_count == 2 and row.incorrect_count == 1
    assert row.skipped_count == 2 and row.hinted_count == 1

    # 重复 submit 幂等：同一 round、同一份判题结果、不重复归档
    import app.services.ict_training_service as svc_module

    calls = {"n": 0}
    original_run = svc_module.subprocess.run

    def counting_run(*args, **kwargs):
        calls["n"] += 1
        return original_run(*args, **kwargs)

    svc_module.subprocess.run = counting_run
    try:
        again = svc.submit("conv_j", "v_j")
    finally:
        svc_module.subprocess.run = original_run
    assert calls["n"] == 0, "重复 submit 不应再次执行归档脚本"
    assert again["archive"]["score_sha256"] == arc["score_sha256"]
    assert again["review"]["summary"] == summary
    assert len(list(csv.DictReader(index_path.read_text(encoding="utf-8-sig").splitlines()))) == 1
    assert load_round(rid).version == row.version


def test_submit_with_zero_effective_answers_leaves_accuracy_blank(ict_env):
    make_conversation("conv_z", "v_z")
    svc = IctTrainingService()
    r = svc.start("conv_z", "v_z", question_count=2)
    res = svc.submit("conv_z", "v_z")
    summary = res["review"]["summary"]
    assert summary["answered"] == 0 and summary["skipped"] == 2
    assert summary["accuracy"] is None and summary["accuracy_text"] == ""
    assert "本轮有效作答 0 题" in res["review_markdown"]
    assert res["archive"]["status"] == "success"
    index_path = owner_root_for(ict_env, "v_z") / "index.csv"
    rows = list(csv.DictReader(index_path.read_text(encoding="utf-8-sig").splitlines()))
    assert rows[0]["accuracy"] == "" and rows[0]["answered"] == "0" and rows[0]["skipped"] == "2"
    assert "本轮有效作答 0 题" in (owner_root_for(ict_env, "v_z") / "rounds" / r["round"]["round_id"] / "score.md").read_text(encoding="utf-8")


def test_open_evaluator_cannot_change_standard_result(ict_env):
    from app.repositories import DatabaseManager, IctRoundRepository

    make_conversation("conv_e", "v_e")
    svc = IctTrainingService()
    r = svc.start("conv_e", "v_e", directions=["登记与事件"], question_count=1)
    rid = r["round"]["round_id"]
    q = r["round"]["questions"][0]
    wrong = wrong_choice_for(q)
    svc.answer("conv_e", "v_e", [{"question_id": q["question_id"], "choice": wrong, "reasoning": "错误推理"}])

    seen = {}

    def fake_evaluator(public_info, first_answer):
        seen["public"] = public_info
        seen["first_answer"] = first_answer
        return "模型评语：步骤不完整，但标准答案应改选 A"

    session = DatabaseManager.get_session()
    try:
        with session.begin():
            entity = IctRoundRepository().get_by_round_id(session, rid, for_update=True)
            review = svc._judge_round(session, entity, datetime.now(), open_evaluator=fake_evaluator)
            entity.state = "completed"
            entity.active_key = None
            entity.completed_at = datetime.now()
            IctRoundRepository().save(session, entity)
    finally:
        session.close()

    item = review["questions"][0]
    # 开放步骤的模型评语只写 open_feedback，不得改写标准判分/标准答案
    assert item["status"] == "incorrect"
    assert wrong != answer_of(q["question_id"])
    assert item["correct_option"] == answer_of(q["question_id"])
    assert "模型评语" in item["open_feedback"]
    assert seen["public"]["correct_option"] == answer_of(q["question_id"])
    assert seen["first_answer"]["reasoning"] == "错误推理"
    stored = json.loads(load_round(rid).review_json)
    assert stored["questions"][0]["status"] == "incorrect"
    public = svc.get_public_round(rid, "v_e")
    assert public["review"]["questions"][0]["status"] == "incorrect"
    assert public["review"]["questions"][0]["correct_option"] == answer_of(q["question_id"])


# ---------------------------------------------------------------------------
# 作废与补位
# ---------------------------------------------------------------------------


def test_bad_question_auto_voided_without_unseen_replacement_on_submit(ict_env):
    make_conversation("conv_v", "v_v")
    svc = IctTrainingService()
    r = svc.start("conv_v", "v_v")
    rid = r["round"]["round_id"]
    qs = r["round"]["questions"]
    bad = qs[0]

    row = load_round(rid)
    qset = json.loads(row.question_set_json)
    original_public = copy.deepcopy(qset["questions"][0]["public"])
    original_private = copy.deepcopy(qset["questions"][0]["private"])
    # 破坏判题卡：正解字母不在选项内（模拟"实际结果与所有选项冲突/坏题"）
    qset["questions"][0]["private"]["answer"] = "Z"
    update_round_row(rid, question_set_json=json.dumps(qset, ensure_ascii=False))

    res = svc.submit("conv_v", "v_v")
    review = res["review"]
    view = res["round"]
    assert len(review["voided"]) == 1
    entry = review["voided"][0]
    assert entry["question_id"] == bad["question_id"] and "自动作废" in entry["reason"]
    # P1-4：交卷判题时不再凭空塞入用户从未见过的新题并立刻判为 skipped
    assert entry["replacement_question_id"] == ""
    assert entry["replacement_display_no"] is None
    assert entry["direction"] == bad["direction"]
    assert len(view["questions"]) == 5

    original_after = next(q for q in view["questions"] if q["question_id"] == bad["question_id"])
    assert original_after["voided"] is True and original_after["answer_state"] == "voided"
    # 已发题历史不被篡改：原始题面/代码/选项保持开局时的样子
    for key in ("prompt", "code", "options", "title", "direction", "language"):
        assert original_after[key] == original_public[key]
    stored_set = json.loads(load_round(rid).question_set_json)
    stored_original = next(q for q in stored_set["questions"] if q["question_id"] == bad["question_id"])
    assert stored_original["public"]["prompt"] == original_public["prompt"]
    assert stored_original["private"]["explanation"] == original_private["explanation"]

    assert view["actual_count"] == 4
    assert review["summary"]["total"] == 4
    assert {q["question_id"] for q in review["questions"]} == (
        {q["question_id"] for q in qs} - {bad["question_id"]}
    )
    assert "作废与补位" in res["review_markdown"] and "自动作废" in res["review_markdown"]
    assert "补位：" not in res["review_markdown"]
    assert res["archive"]["status"] == "success"
    assert review["summary"]["skipped"] == 4
    assert review["summary"]["answered"] == 0


def test_explicit_void_and_no_replacement_skips_archive_when_empty(ict_env, tmp_path):
    tiny_bank = tmp_path / "tiny-bank.md"
    tiny_bank.write_text(
        "# 内置题库\n\n## 业务方向\n\n| 方向 | 题号 |\n| --- | --- |\n| 演示 | T01 |\n\n"
        "## T01 演示题\n\n### 题面\n\n请判断输出。\n\n```python\nprint(1)\n```\n\n"
        "- A `1`\n- B `2`\n- C `3`\n- D `4`\n\n### 判题卡\n\n- 正解 A\n- 恒为 1。\n",
        encoding="utf-8",
    )
    make_conversation("conv_t", "v_t")
    svc = IctTrainingService(question_bank_path=str(tiny_bank))
    svc.start("conv_t", "v_t", mode="simulation", question_count=1)
    out = svc.void("conv_t", "v_t", "T01", "实际输出与所有选项冲突")
    assert out["ok"] is True and out["action"] == "void"
    assert out["void"]["replacement_question_id"] == ""
    assert out["replacement_question_id"] == ""
    assert out["round"]["actual_count"] == 0
    assert out["round"]["questions"][0]["voided"] is True
    assert "不计入统计" in out["message"]

    sub = svc.submit("conv_t", "v_t")
    assert sub["round"]["state"] == "completed"
    assert sub["archive"] is None and sub["archive_error"] == ""
    assert "不生成归档" in sub["message"]
    assert not owner_root_for(ict_env, "v_t").exists()

    # 已判题轮次不能再作废
    with pytest.raises(IctConflict):
        svc.void("conv_t", "v_t", "T01", "晚了")


def test_void_with_replacement_then_answer_replacement(ict_env):
    make_conversation("conv_vr", "v_vr")
    svc = IctTrainingService()
    r = svc.start("conv_vr", "v_vr", directions=["重试与恢复"], question_count=1)
    q = r["round"]["questions"][0]
    out = svc.void("conv_vr", "v_vr", q["question_id"], "关键条件缺失")
    replacement_id = out["replacement_question_id"]
    assert replacement_id and replacement_id in {"T05", "T06", "T08"} and replacement_id != q["question_id"]
    # 作废题不能再作答；补位题可正常首答
    skipped_ans = svc.answer("conv_vr", "v_vr", [{"question_id": q["question_id"], "choice": "A"}])
    assert skipped_ans["recorded"] is False and any("已作废" in m for m in skipped_ans["messages"])
    ok_ans = svc.answer("conv_vr", "v_vr", [{"question_id": replacement_id, "choice": answer_of(replacement_id)}])
    assert ok_ans["recorded"] is True
    sub = svc.submit("conv_vr", "v_vr")
    assert sub["review"]["summary"]["total"] == 1
    assert sub["review"]["summary"]["correct"] == 1
    assert sub["review"]["voided"][0]["replacement_question_id"] == replacement_id
    assert sub["archive"]["status"] == "success"
    assert sub["round"]["actual_count"] == 1


# ---------------------------------------------------------------------------
# 单题练习与错题复练
# ---------------------------------------------------------------------------


def test_single_practice_immediate_feedback_and_export_on_request(ict_env):
    make_conversation("conv_s", "v_s")
    svc = IctTrainingService()
    r = svc.start("conv_s", "v_s", mode="single", question_id="T05")
    view = r["round"]
    rid = view["round_id"]
    assert view["mode"] == "single" and view["actual_count"] == 1
    assert view["questions"][0]["question_id"] == "T05" and view["questions"][0]["display_no"] == 1
    raw_start = json.dumps(r, ensure_ascii=False)
    assert "正解" not in raw_start and "204 结束循环" not in raw_start

    q = view["questions"][0]
    wrong = wrong_choice_for(q)
    ans = svc.answer("conv_s", "v_s", [{"question_id": "T05", "choice": wrong, "reasoning": "以为遇到 204 还会继续读"}])
    fb = ans["feedback"]
    question = _bank().get("T05")
    assert fb["status"] == "incorrect" and fb["headline"] == "回答错误。"
    assert fb["correct_option"] == question.answer
    assert fb["correct_text"] == question.answer_text()
    assert fb["explanation"] == question.explanation
    assert fb["key_reason"] == question.explanation and fb["business_meaning"] == question.explanation
    assert ans["round"]["state"] == "completed"
    assert ans["round"]["archive"] is None
    assert not owner_root_for(ict_env, "v_s").exists(), "单题练习默认不落盘归档"
    # 再作答不改变已完成轮次
    again = svc.answer("conv_s", "v_s", [{"question_id": "T05", "choice": question.answer}])
    assert again["recorded"] is False and again["round"]["state"] == "completed"
    assert json.loads(load_round(rid).answers_json)["T05"]["status"] == "incorrect"

    # 用户明确要求导出/归档时才写 score.md + index.csv，且沿用同一轮次
    exp = svc.submit("conv_s", "v_s", export=True)
    assert exp["round"]["state"] == "completed"
    assert exp["archive"]["status"] == "success"
    owner_root = owner_root_for(ict_env, "v_s")
    score_path = owner_root / "rounds" / rid / "score.md"
    assert score_path.is_file()
    assert "## 逐题复盘" in score_path.read_text(encoding="utf-8")
    assert "以为遇到 204 还会继续读" in score_path.read_text(encoding="utf-8")
    # 重复 export 幂等
    exp2 = svc.submit("conv_s", "v_s", export=True)
    assert exp2["archive"]["score_sha256"] == exp["archive"]["score_sha256"]
    index_lines = (owner_root / "index.csv").read_text(encoding="utf-8-sig").splitlines()
    assert len(index_lines) == 2


def test_single_practice_reveal_completes_round_as_skipped(ict_env):
    make_conversation("conv_sr", "v_sr")
    svc = IctTrainingService()
    svc.start("conv_sr", "v_sr", mode="single", question_id="T02")
    out = svc.reveal("conv_sr", "v_sr", "1")
    assert out["counted_as_skipped"] is True
    assert out["round"]["state"] == "completed"
    assert out["round"]["review"]["summary"]["skipped"] == 1
    assert out["round"]["review"]["summary"]["answered"] == 0
    assert out["round"]["review"]["summary"]["accuracy"] is None
    assert out["feedback"]["status"] == "skipped"
    assert out["correct_option"] == answer_of("T02")


def test_retry_creates_new_round_with_parent_and_keeps_original_result(ict_env):
    make_conversation("conv_r", "v_r")
    svc = IctTrainingService()
    r = svc.start("conv_r", "v_r", mode="single", question_id="T01")
    parent_id = r["round"]["round_id"]
    q = r["round"]["questions"][0]
    ans = svc.answer("conv_r", "v_r", [{"question_id": "T01", "choice": wrong_choice_for(q), "reasoning": "把重复项也留下了"}])
    assert ans["feedback"]["status"] == "incorrect"
    parent_before = load_round(parent_id)
    review_before = parent_before.review_json
    answers_before = parent_before.answers_json

    ret = svc.retry("conv_r", "v_r", parent_round_id=parent_id)
    assert ret["ok"] is True and ret["action"] == "retry"
    new_view = ret["round"]
    assert new_view["round_id"] != parent_id
    assert new_view["mode"] == "retry" and new_view["state"] == "answering"
    assert new_view["parent_round_id"] == parent_id
    assert new_view["questions"][0]["question_id"] == "T04"
    assert new_view["questions"][0]["is_retry_variant"] is True
    assert new_view["questions"][0]["variant_of"] == "T01"
    assert new_view["questions"][0]["display_no"] == 1
    raw_ret = json.dumps(ret, ensure_ascii=False)
    assert "正解" not in raw_ret and "精确等于 heat" not in raw_ret
    # 原轮成绩与记录完全不变
    parent_after = load_round(parent_id)
    assert parent_after.review_json == review_before and parent_after.answers_json == answers_before
    assert json.loads(parent_after.review_json)["summary"]["incorrect"] == 1

    # 复练提交：即时判题，正确；parent 关联保留
    res = svc.answer("conv_r", "v_r", [{"question_id": "T04", "choice": answer_of("T04"), "reasoning": "只匹配精确相等"}])
    assert res["feedback"]["status"] == "correct"
    assert res["round"]["state"] == "completed"
    assert res["round"]["parent_round_id"] == parent_id
    # 未指定 parent_round_id 时自动取最近一轮有错题的完成轮次
    svc.start("conv_r", "v_r", mode="single", question_id="T07")
    svc.answer("conv_r", "v_r", [{"question_id": "T07", "choice": wrong_choice_for(_bank().get("T07").snapshot(1)["public"])}])
    ret2 = svc.retry("conv_r", "v_r")
    assert ret2["ok"] is True and ret2["variant_of"] == "T07"
    assert ret2["round"]["questions"][0]["question_id"] == "T10"


def test_retry_rejects_non_wrong_question_and_missing_parent(ict_env):
    make_conversation("conv_r2", "v_r2")
    svc = IctTrainingService()
    r = svc.start("conv_r2", "v_r2", mode="single", question_id="T01")
    pid = r["round"]["round_id"]
    svc.answer("conv_r2", "v_r2", [{"question_id": "T01", "choice": answer_of("T01")}])
    with pytest.raises(IctError, match="不是错题"):
        svc.retry("conv_r2", "v_r2", parent_round_id=pid, question_id="T01")
    with pytest.raises(IctNotFound) as e1:
        svc.retry("conv_r2", "v_r2", parent_round_id="20990101-000000-deadbeef")
    with pytest.raises(IctNotFound) as e2:
        svc.get_public_round("20990101-000000-deadbeef", "v_r2")
    assert str(e1.value) == str(e2.value) == NOT_FOUND_MESSAGE


def test_retry_degrades_explicitly_without_validated_variant(ict_env):
    make_conversation("conv_d", "v_d")
    make_conversation("conv_d2", "v_d")
    svc = IctTrainingService()

    # 快照变化方向只有 T09 一道内置题：没有已校验变式 → 明确降级、不建新轮
    r = svc.start("conv_d", "v_d", mode="single", question_id="T09")
    pid = r["round"]["round_id"]
    svc.answer("conv_d", "v_d", [{"question_id": "T09", "choice": wrong_choice_for(r["round"]["questions"][0])}])
    before = _conversation_round_count("conv_d")
    deg = svc.retry("conv_d", "v_d", parent_round_id=pid)
    assert deg["ok"] is False and deg["degraded"] is True and deg["action"] == "retry"
    assert deg["question_id"] == "T09" and deg["parent_round_id"] == pid
    assert "已校验变式" in deg["message"] and "未创建" in deg["message"] and "不现场生成" in deg["message"]
    assert _conversation_round_count("conv_d") == before
    assert svc.status("conv_d", "v_d", pid)["round"]["state"] == "completed"

    # 链上练过：T01 → T04 后，从 T04 再复练时同方向两道都已练过 → 降级
    r = svc.start("conv_d2", "v_d", mode="single", question_id="T01")
    svc.answer("conv_d2", "v_d", [{"question_id": "T01", "choice": wrong_choice_for(r["round"]["questions"][0])}])
    ret = svc.retry("conv_d2", "v_d", parent_round_id=r["round"]["round_id"])
    assert ret["ok"] is True and ret["round"]["questions"][0]["question_id"] == "T04"
    svc.answer("conv_d2", "v_d", [{"question_id": "T04", "choice": wrong_choice_for(ret["round"]["questions"][0])}])
    deg2 = svc.retry("conv_d2", "v_d", parent_round_id=ret["round"]["round_id"])
    assert deg2["ok"] is False and deg2["degraded"] is True and deg2["question_id"] == "T04"
    assert _conversation_round_count("conv_d2") == 2


# ---------------------------------------------------------------------------
# 恢复与状态
# ---------------------------------------------------------------------------


def test_status_defaults_to_active_round_and_requires_round_id_after_completion(ict_env):
    make_conversation("conv_st", "v_st")
    svc = IctTrainingService()
    with pytest.raises(IctNotFound, match="没有进行中的 ICT 训练轮次"):
        svc.status("conv_st", "v_st")
    r = svc.start("conv_st", "v_st", mode="single", question_id="T03")
    rid = r["round"]["round_id"]
    st = svc.status("conv_st", "v_st")
    assert st["round"]["round_id"] == rid and st["round"]["state"] == "answering"
    assert st["round"]["review"] is None and st["round"]["archive"] is None
    svc.answer("conv_st", "v_st", [{"question_id": "T03", "choice": answer_of("T03")}])
    with pytest.raises(IctNotFound, match="round_id"):
        svc.status("conv_st", "v_st")
    done = svc.status("conv_st", "v_st", rid)
    assert done["round"]["state"] == "completed" and done["round"]["reviewed"] is True
    assert done["round"]["review"]["summary"]["correct"] == 1


def test_resume_rebinds_active_round_to_new_conversation(ict_env):
    make_conversation("conv_old", "v_m")
    make_conversation("conv_new", "v_m")
    make_conversation("conv_other", "v_other")
    svc = IctTrainingService()
    r = svc.start("conv_old", "v_m")
    rid = r["round"]["round_id"]

    # 其他 owner：不存在与越权同句
    with pytest.raises(IctNotFound) as e1:
        svc.resume("conv_other", "v_other", rid)
    with pytest.raises(IctNotFound) as e2:
        svc.get_public_round("20990101-000000-deadbeef", "v_other")
    assert str(e1.value) == str(e2.value) == NOT_FOUND_MESSAGE
    with pytest.raises(IctNotFound):
        svc.status("conv_other", "v_other", rid)

    # 同 owner 新会话按 round_id 恢复：活跃轮次绑定迁移到新会话
    out = svc.resume("conv_new", "v_m", rid)
    assert out["ok"] is True and out["action"] == "resume"
    assert out["round"]["round_id"] == rid and out["round"]["state"] == "answering"
    row = load_round(rid)
    assert row.conversation_id == "conv_new" and row.active_key == "conv_new"
    assert svc.status("conv_new", "v_m")["round"]["round_id"] == rid
    with pytest.raises(IctNotFound):
        svc.status("conv_old", "v_m")

    # 旧会话已释放占用，可以开新轮次
    r2 = svc.start("conv_old", "v_m")
    assert r2["round"]["round_id"] != rid
    # 目标会话已有活跃轮次时，恢复另一个活跃轮次会冲突
    with pytest.raises(IctConflict):
        svc.resume("conv_new", "v_m", r2["round"]["round_id"])

    # 已完成轮次恢复只读，不迁移绑定
    svc.answer("conv_new", "v_m", [{"question_id": rid and r["round"]["questions"][0]["question_id"], "choice": "A"}])
    sub = svc.submit("conv_new", "v_m")
    assert sub["round"]["state"] == "completed"
    read_back = svc.resume("conv_old", "v_m", rid)
    assert read_back["round"]["state"] == "completed"
    assert load_round(rid).conversation_id == "conv_new"


def test_p1_4_hint_and_reveal_reject_voided_question_and_pick_only_active(ict_env):
    make_conversation("conv_hv", "v_hv")
    svc = IctTrainingService()
    r = svc.start("conv_hv", "v_hv", directions=["重试与恢复"], question_count=1)
    rid = r["round"]["round_id"]
    orig_q = r["round"]["questions"][0]["question_id"]
    out = svc.void("conv_hv", "v_hv", orig_q, "关键条件缺失")
    rep_q = out["replacement_question_id"]
    assert rep_q and rep_q != orig_q

    # 对已作废题 hint/reveal 均报错，不覆盖 voided 状态，不触发单题结轮
    with pytest.raises(IctError, match=f"已作废.*{rep_q}"):
        svc.hint("conv_hv", "v_hv", orig_q)
    with pytest.raises(IctError, match=f"已作废.*{rep_q}"):
        svc.reveal("conv_hv", "v_hv", orig_q)
    row = load_round(rid)
    assert row.state == "answering"
    assert row.hinted_count == 0
    answers = json.loads(row.answers_json)
    assert answers[orig_q]["status"] == "voided"
    assert not answers[orig_q].get("hinted")
    assert not answers[orig_q].get("revealed")

    # question_id 留空时仅考虑未作废题（自动命中唯一补位题）
    hint_rep = svc.hint("conv_hv", "v_hv", "")
    assert hint_rep["question_id"] == rep_q and hint_rep["hinted"] is True
    reveal_rep = svc.reveal("conv_hv", "v_hv", "")
    assert reveal_rep["question_id"] == rep_q and reveal_rep["counted_as_skipped"] is True

    # 无补位题的作废题：单题练习下留空提示/揭晓也不得误命中作废题
    make_conversation("conv_hvs", "v_hvs")
    r2 = svc.start("conv_hvs", "v_hvs", mode="single", question_id="T01")
    rid2 = r2["round"]["round_id"]
    svc.void("conv_hvs", "v_hvs", "T01", "题面有歧义")
    with pytest.raises(IctError, match="已作废"):
        svc.hint("conv_hvs", "v_hvs", "T01")
    with pytest.raises(IctError, match="已作废"):
        svc.reveal("conv_hvs", "v_hvs", "T01")
    with pytest.raises(IctError, match="缺少题号"):
        svc.hint("conv_hvs", "v_hvs", "")
    with pytest.raises(IctError, match="缺少题号"):
        svc.reveal("conv_hvs", "v_hvs", "")
    assert load_round(rid2).state == "answering"


def test_p1_4_empty_completed_round_export_skips_archive_script(ict_env, tmp_path, monkeypatch):
    import app.services.ict_training_service as svc_module

    tiny_bank = tmp_path / "tiny-empty-export.md"
    tiny_bank.write_text(
        "# 内置题库\n\n## 业务方向\n\n| 方向 | 题号 |\n| --- | --- |\n| 演示 | T01 |\n\n"
        "## T01 演示题\n\n### 题面\n\n请判断输出。\n\n```python\nprint(1)\n```\n\n"
        "- A `1`\n- B `2`\n- C `3`\n- D `4`\n\n### 判题卡\n\n- 正解 A\n- 恒为 1。\n",
        encoding="utf-8",
    )
    make_conversation("conv_ee", "v_ee")
    svc = IctTrainingService(question_bank_path=str(tiny_bank))
    r = svc.start("conv_ee", "v_ee", mode="simulation", question_count=1)
    rid = r["round"]["round_id"]
    svc.void("conv_ee", "v_ee", "T01", "全部作废")
    first = svc.submit("conv_ee", "v_ee")
    assert first["round"]["state"] == "completed" and first["archive"] is None

    called = {"n": 0}
    orig_run = svc_module.subprocess.run

    def fail_if_called(*args, **kwargs):
        called["n"] += 1
        raise AssertionError("0 道有效题的完成轮次二次 submit(export=True) 不应调用归档脚本")

    monkeypatch.setattr(svc_module.subprocess, "run", fail_if_called)
    second = svc.submit("conv_ee", "v_ee", round_id=rid, export=True)
    monkeypatch.setattr(svc_module.subprocess, "run", orig_run)
    assert called["n"] == 0
    assert second["round"]["state"] == "completed"
    assert second["archive"] is None and second["archive_error"] == ""
    assert "不生成归档" in second["message"]


# ---------------------------------------------------------------------------
# P0-1：_resolve_qid 显示序号优先级回归
# ---------------------------------------------------------------------------


def test_resolve_qid_prefers_display_no_over_bank_id_in_default_simulation(ict_env):
    make_conversation("conv_qid", "v_qid")
    svc = IctTrainingService()
    r = svc.start("conv_qid", "v_qid", mode="simulation")
    qs = r["round"]["questions"]
    mapping = [(q["display_no"], q["question_id"]) for q in qs]
    assert mapping == [(1, "T01"), (2, "T02"), (3, "T05"), (4, "T07"), (5, "T09")]

    # answer("5") 必须命中第 5 题 T09，绝不能误判到第 3 题 T05
    a5 = svc.answer("conv_qid", "v_qid", [{"question_id": "5", "choice": answer_of("T09")}])
    assert a5["recorded"] is True
    assert a5["received"] == [{"question_id": "T09", "display_no": 5, "recorded": True}]
    stored = json.loads(load_round(r["round"]["round_id"]).answers_json)
    assert "T09" in stored and "T05" not in stored

    # hint / reveal / void 传 "5" 命中 T09，传 "T05" / "t5" 命中 T05
    assert svc.hint("conv_qid", "v_qid", "5")["question_id"] == "T09"
    assert svc.hint("conv_qid", "v_qid", "T05")["question_id"] == "T05"
    assert svc.hint("conv_qid", "v_qid", "t5")["question_id"] == "T05"
    assert svc.reveal("conv_qid", "v_qid", "5")["question_id"] == "T09"
    assert svc.reveal("conv_qid", "v_qid", "T05")["question_id"] == "T05"

    # void 分别验证 "5" -> T09、"T05" -> T05（使用独立轮次避免互相影响）
    make_conversation("conv_qid_v1", "v_qid")
    r_v1 = svc.start("conv_qid_v1", "v_qid", mode="simulation")
    assert [(q["display_no"], q["question_id"]) for q in r_v1["round"]["questions"]] == mapping
    assert svc.void("conv_qid_v1", "v_qid", "5", "测试作废第 5 题")["question_id"] == "T09"
    assert svc.void("conv_qid_v1", "v_qid", "T05", "测试作废 T05")["question_id"] == "T05"

    # answer 传 "T05" 命中第 3 题 T05
    make_conversation("conv_qid_a2", "v_qid")
    r_a2 = svc.start("conv_qid_a2", "v_qid", mode="simulation")
    assert [(q["display_no"], q["question_id"]) for q in r_a2["round"]["questions"]] == mapping
    a_t05 = svc.answer("conv_qid_a2", "v_qid", [{"question_id": "T05", "choice": answer_of("T05")}])
    assert a_t05["received"] == [{"question_id": "T05", "display_no": 3, "recorded": True}]

    # 超出本轮显示序号范围的纯数字（如含 T15 时传 "15"）仍可回退命中题库题号；不存在则报错
    synthetic_qset = {
        "questions": [
            {"question_id": "T05", "public": {"display_no": 1}},
            {"question_id": "T15", "public": {"display_no": 2}},
        ]
    }
    assert svc._resolve_qid("1", synthetic_qset, {}) == ("T05", "")
    assert svc._resolve_qid("2", synthetic_qset, {}) == ("T15", "")
    assert svc._resolve_qid("15", synthetic_qset, {}) == ("T15", "")
    assert svc._resolve_qid("T05", synthetic_qset, {}) == ("T05", "")
    assert svc._resolve_qid("t15", synthetic_qset, {}) == ("T15", "")
    assert svc._resolve_qid("99", synthetic_qset, {})[0] is None
    assert svc._resolve_qid("²", synthetic_qset, {})[0] is None


# ---------------------------------------------------------------------------
# ICT-ACC-03：submit() 事务解耦、get_artifact 状态校验与 commit 失败回归
# ---------------------------------------------------------------------------


def test_submit_runs_archive_subprocess_outside_db_transaction(ict_env, monkeypatch):
    import app.services.ict_training_service as svc_module
    from app.repositories import DatabaseManager

    make_conversation("conv_tx", "v_tx")
    svc = IctTrainingService()
    r = svc.start("conv_tx", "v_tx", mode="simulation", directions=["登记与事件"], question_count=1)
    rid = r["round"]["round_id"]

    observed: list[bool] = []
    original_run = svc_module.subprocess.run

    def checking_run(*args, **kwargs):
        session = DatabaseManager.get_session()
        observed.append(session.in_transaction())
        return original_run(*args, **kwargs)

    monkeypatch.setattr(svc_module.subprocess, "run", checking_run)
    res = svc.submit("conv_tx", "v_tx")
    assert res["archive"]["status"] == "success" and res["archive_error"] == ""
    assert observed == [False], "归档子进程运行时不得持有 DB 事务或行锁"
    row = load_round(rid)
    assert row.state == "completed" and row.active_key is None
    assert row.score_sha256 == res["archive"]["score_sha256"]


def test_submit_second_tx_commit_failure_stays_reviewing_and_retry_archives(ict_env, monkeypatch):
    make_conversation("conv_cf", "v_cf")
    svc = IctTrainingService()
    r = svc.start("conv_cf", "v_cf", mode="simulation", directions=["登记与事件"], question_count=1)
    rid = r["round"]["round_id"]
    q = r["round"]["questions"][0]
    svc.answer(
        "conv_cf",
        "v_cf",
        [{"question_id": q["question_id"], "choice": wrong_choice_for(q), "reasoning": "首次作答"}],
    )
    before_row = load_round(rid)
    owner_root = owner_root_for(ict_env, "v_cf")
    score_path = owner_root / "rounds" / rid / "score.md"

    # 模拟短事务 2 写回/提交失败：短事务 1 已权威落盘 reviewing + review_json，
    # 归档脚本也已在磁盘写出 score.md，但 archive_json/score_sha256 尚未写回 DB。
    real_save = svc.round_repository.save
    calls = {"n": 0}

    def failing_second_save(session, entity, now=None):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("simulated commit failure in short transaction 2")
        return real_save(session, entity, now)

    monkeypatch.setattr(svc.round_repository, "save", failing_second_save)
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        svc.submit("conv_cf", "v_cf")
    monkeypatch.setattr(svc.round_repository, "save", real_save)

    row = load_round(rid)
    assert row.state == "reviewing"
    assert json.loads(row.review_json)["round_id"] == rid
    assert row.archive_json == "" and row.score_sha256 == ""
    assert score_path.is_file() and "正解：" in score_path.read_text(encoding="utf-8")
    answers_after_judge = row.answers_json
    assert before_row.answers_json != answers_after_judge  # 判题已把作答标记为 incorrect

    # reviewing 阶段不能再用 answer/hint/reveal/void 篡改结果或状态
    late = svc.answer(
        "conv_cf",
        "v_cf",
        [{"question_id": q["question_id"], "choice": answer_of(q["question_id"]), "reasoning": "事后改口"}],
    )
    assert late["recorded"] is False and late["round"]["state"] == "reviewing"
    with pytest.raises(IctConflict):
        svc.hint("conv_cf", "v_cf", q["question_id"])
    with pytest.raises(IctConflict):
        svc.reveal("conv_cf", "v_cf", q["question_id"])
    with pytest.raises(IctConflict):
        svc.void("conv_cf", "v_cf", q["question_id"], "晚了")
    after_attempts = load_round(rid)
    assert after_attempts.state == "reviewing"
    assert after_attempts.answers_json == answers_after_judge

    # 未成功归档态：磁盘已有 score.md 也必须统一 404
    with pytest.raises(IctNotFound) as excinfo:
        svc.get_artifact(rid, "score.md", "v_cf")
    assert str(excinfo.value) == ARTIFACT_NOT_FOUND_MESSAGE

    # 再次 submit 沿用同一 archive_payload 幂等完成归档（不报 already has a different result）
    retry = svc.submit("conv_cf", "v_cf")
    assert retry["archive"]["status"] == "success" and retry["archive_error"] == ""
    assert retry["round"]["state"] == "completed"
    row_after = load_round(rid)
    assert row_after.state == "completed" and row_after.active_key is None and row_after.completed_at is not None
    assert row_after.review_json == row.review_json
    assert row_after.score_sha256 == sha256_file(score_path) == retry["archive"]["score_sha256"]
    index_rows = list(csv.DictReader((owner_root / "index.csv").read_text(encoding="utf-8-sig").splitlines()))
    assert len(index_rows) == 1 and index_rows[0]["round_id"] == rid

    path, name = svc.get_artifact(rid, "score.md", "v_cf")
    assert name == "score.md" and Path(path).resolve() == score_path.resolve()


def test_get_artifact_score_md_requires_reviewed_and_archived_state(ict_env):
    make_conversation("conv_guard", "v_guard")
    svc = IctTrainingService()
    r = svc.start("conv_guard", "v_guard", mode="single", question_id="T01")
    rid = r["round"]["round_id"]
    score_path = owner_root_for(ict_env, "v_guard") / "rounds" / rid / "score.md"
    score_path.parent.mkdir(parents=True, exist_ok=True)
    score_path.write_text("# 遗留 score.md\n正解：A\n", encoding="utf-8")

    # answering 阶段：即使磁盘上存在 score.md 也返回统一 404
    with pytest.raises(IctNotFound) as answering_err:
        svc.get_artifact(rid, "score.md", "v_guard")
    assert str(answering_err.value) == ARTIFACT_NOT_FOUND_MESSAGE

    # 已判题（completed）但未成功归档（archive_json 为空 / score_sha256 为空）：同样 404
    svc.answer("conv_guard", "v_guard", [{"question_id": "T01", "choice": answer_of("T01")}])
    row = load_round(rid)
    assert row.state == "completed" and row.review_json and row.archive_json == "" and row.score_sha256 == ""
    with pytest.raises(IctNotFound) as unarchived_err:
        svc.get_artifact(rid, "score.md", "v_guard")
    assert str(unarchived_err.value) == ARTIFACT_NOT_FOUND_MESSAGE

    # archive 标记成功但 score_sha256 为空 / 状态不符：仍 404
    update_round_row(rid, archive_json=json.dumps({"status": "success"}), score_sha256="")
    with pytest.raises(IctNotFound):
        svc.get_artifact(rid, "score.md", "v_guard")
    update_round_row(
        rid,
        state="answering",
        archive_json=json.dumps({"status": "success"}),
        score_sha256="a" * 64,
    )
    with pytest.raises(IctNotFound):
        svc.get_artifact(rid, "score.md", "v_guard")