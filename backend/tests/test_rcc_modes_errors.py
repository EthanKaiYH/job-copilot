"""RCC 三模式、机制特训、校验器与失败恢复测试。"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from rcc_test_utils import RccTestEnv, get_round_dir, make_service
from app.services import rcc_training_service as rts
from app.services.rcc_training_service import (
    RccConflictError,
    RccError,
    RccStorageError,
    RccValidatorError,
    STUCK_REPLY,
)


@pytest.fixture()
def env(tmp_path):
    e = RccTestEnv(tmp_path)
    e.install()
    try:
        yield e
    finally:
        e.close()


def _to_draft(svc, env, *, mode="独立模拟", owner="v_alice", questions=2):
    cid = env.create_conversation(owner)
    rid = svc.start(conversation_id=cid, owner_key=owner, mode=mode)["round_id"]
    for i in range(questions):
        svc.message(round_id=rid, conversation_id=cid, owner_key=owner, text=f"问题{i + 1}：规则是什么？")
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key=owner)
    res = svc.message(round_id=rid, conversation_id=cid, owner_key=owner, text="我的需求复述")
    return cid, rid, res


def _frozen(svc, cid, rid, owner="v_alice", tier="60min"):
    return svc.freeze(
        round_id=rid,
        conversation_id=cid,
        owner_key=owner,
        confirmed=True,
        time_tier=tier,
    )


def test_follow_up_full_flow_review_and_mvp(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice", mode="追问特训")["round_id"]
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="问题一")
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="问题二")
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    drafted = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="复述")
    assert drafted["state"] == "handoff_draft" and drafted["mode"] == "追问特训"
    _frozen(svc, cid, rid)
    rdir = get_round_dir(env, rid)
    md = (rdir / "handoff.md").read_bytes()
    js = (rdir / "handoff.json").read_bytes()
    review = svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert review["state"] == "awaiting_mvp"
    assert json.loads(js)["mode"] == "追问特训"
    assert (rdir / "handoff.md").read_bytes() == md
    mvp = svc.mvp(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert mvp["state"] == "mvp_written"
    assert (rdir / "handoff.md").read_bytes() == md
    assert (rdir / "handoff.json").read_bytes() == js
    assert svc.status(round_id=rid, owner_key="v_alice")["mode"] == "追问特训"


def test_mechanism_full_flow_and_first_answer_only(env):
    svc, llm = make_service(env)
    llm.pressure_questions = ["如果卖家重复确认会怎样？", None]
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice", mode="机制特训")["round_id"]
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="确认规则是什么？")
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    recap = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="需求复述")
    assert recap["state"] == "explaining"
    assert "结束机制讲述" in recap["reply"]

    # 机制特训中不能提前 freeze / end_mechanism 没有模块也不行
    with pytest.raises(RccConflictError):
        svc.freeze(round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min")
    with pytest.raises(RccConflictError):
        svc.end_mechanism(round_id=rid, conversation_id=cid, owner_key="v_alice")

    m1 = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="模块一：发布后写入教材表")
    assert m1["state"] == "awaiting_end"
    assert m1["reply"] == "如果卖家重复确认会怎样？"
    assert m1["modules_recorded"] == 1

    a1 = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="首次回答：重复确认应幂等")
    assert a1["state"] == "awaiting_end"
    # 压力追问首答只记录一次，不覆盖
    m2 = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="模块二：确认交易状态流转")
    assert m2["modules_recorded"] == 2
    assert llm.mech_calls == 2
    mech_state = json.loads(env.round_row(rid).mechanism_json)
    assert mech_state["modules"][0]["first_answer"] == "首次回答：重复确认应幂等"
    assert mech_state["modules"][0]["pressure_question"] == "如果卖家重复确认会怎样？"

    # 没有明确 end_mechanism 不能进入 handoff；重复普通讲述不会自动生成
    state = svc.status(round_id=rid, owner_key="v_alice")["state"]
    assert state == "awaiting_end"
    ended = svc.end_mechanism(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert ended["state"] == "handoff_draft"
    assert ended["handoff_ready"] is True
    # 重复 end_mechanism 幂等
    ended2 = svc.end_mechanism(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert ended2["idempotent"] is True and ended2["state"] == "handoff_draft"

    _frozen(svc, cid, rid)
    rdir = get_round_dir(env, rid)
    review = svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert review["state"] == "awaiting_mvp"
    mech_md = (rdir / "mechanism-review.md").read_text(encoding="utf-8")
    assert "# RCC 机制特训复盘" in mech_md
    assert "三项诊断率" in mech_md
    assert "机制完整率：1/2（50%）" in mech_md
    assert "压力追问通过率：1/1（100%）" in mech_md
    assert "核心模块覆盖率：1/1（100%）" in mech_md
    assert "mechanism-review.md" in review["artifacts"]
    assert "score.md" in review["artifacts"]


def test_mechanism_pressure_denominator_zero_is_na(env):
    svc, llm = make_service(env)
    llm.pressure_questions = [None]
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice", mode="机制特训")["round_id"]
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="复述")
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="模块一：讲述")
    svc.end_mechanism(round_id=rid, conversation_id=cid, owner_key="v_alice")
    _frozen(svc, cid, rid)
    svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    mech_md = (get_round_dir(env, rid) / "mechanism-review.md").read_text(encoding="utf-8")
    assert "压力追问通过率：N/A" in mech_md


def test_non_mechanism_rejects_end_mechanism_and_message_in_draft(env):
    svc, llm = make_service(env)
    cid, rid, _ = _to_draft(svc, env, mode="追问特训")
    with pytest.raises(RccConflictError):
        svc.end_mechanism(round_id=rid, conversation_id=cid, owner_key="v_alice")
    with pytest.raises(RccConflictError):
        svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="再聊一句")
    with pytest.raises(RccConflictError):
        svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="结束澄清")


def test_validator_invocation_is_safe_and_reports_failures(env, monkeypatch):
    import app.services.rcc_training_service as rcc_mod

    svc, _ = make_service(env)
    rdir = env.tmp_path / "round-validator"
    rdir.mkdir()
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, stdout="PASS\n", stderr="")

    monkeypatch.setattr(rcc_mod.subprocess, "run", fake_run)
    res = svc._run_validator(str(rdir), "validate_handoff.py", ["handoff.md", "handoff.json"])
    assert res["ok"] is True and res["returncode"] == 0
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert cmd[0] == sys.executable and cmd[1] == "-B"
    assert cmd[2].endswith("validate_handoff.py")
    assert cmd[3:] == ["handoff.md", "handoff.json"]
    assert captured["kwargs"]["shell"] is False
    assert captured["kwargs"]["cwd"] == str(rdir)
    assert captured["kwargs"]["timeout"] == 20

    # 超时
    def timeout_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 20))

    monkeypatch.setattr(rcc_mod.subprocess, "run", timeout_run)
    timed = svc._run_validator(str(rdir), "validate_handoff.py", ["a", "b"])
    assert timed["ok"] is False and timed["timed_out"] is True

    # 非零退出
    def nonzero_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="FAIL: mismatch\n")

    monkeypatch.setattr(rcc_mod.subprocess, "run", nonzero_run)
    failed = svc._run_validator(str(rdir), "validate_handoff.py", ["a", "b"])
    assert failed["ok"] is False and failed["returncode"] == 2
    assert "mismatch" in failed["message"]

    # _run_validators 把失败转成明确的 RccValidatorError
    with pytest.raises(RccValidatorError) as excinfo:
        svc._run_validators(str(rdir))
    assert "validate_handoff" in excinfo.value.failed
    assert excinfo.value.data.get("validator", {}).get("returncode") == 2


def test_real_validator_detects_format_and_parity_errors(env):
    svc, _ = make_service(env)
    rdir = env.tmp_path / "bad-round"
    rdir.mkdir()
    (rdir / "delivery-review.md").write_text("## 开发前确认决策\n", encoding="utf-8")
    (rdir / "handoff.md").write_text("没有 frontmatter", encoding="utf-8")
    (rdir / "handoff.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RccValidatorError) as exc1:
        svc._run_validators(str(rdir))
    assert exc1.value.failed == ["validate_handoff"]
    assert "Missing YAML frontmatter" in json.dumps(exc1.value.data, ensure_ascii=False)

    # 合法 md/json 但 JSON 与 YAML 不一致 -> 明确失败
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="复述")
    real_dir = get_round_dir(env, rid)
    obj = json.loads((real_dir / "handoff.json").read_text(encoding="utf-8"))
    obj["domain"] = "被篡改的领域"
    (real_dir / "handoff.json").write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(RccValidatorError) as exc2:
        svc._run_validators(str(real_dir))
    assert "YAML and JSON differ" in json.dumps(exc2.value.data, ensure_ascii=False)


def _failing_runner(round_dir, script, args):
    return {
        "ok": False,
        "step": script,
        "message": "forced fail",
        "timed_out": False,
        "returncode": 1,
    }


def _ok_runner(round_dir, script, args):
    return {
        "ok": True,
        "step": script,
        "message": "PASS",
        "timed_out": False,
        "returncode": 0,
    }


def test_freeze_validator_failure_rolls_back_state_and_files(env):
    svc, llm = make_service(env, validator_runner=_failing_runner)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="复述")
    rdir = get_round_dir(env, rid)
    before_md = (rdir / "handoff.md").read_bytes()
    before_json = (rdir / "handoff.json").read_bytes()
    before_delivery = (rdir / "delivery-review.md").read_bytes()
    with pytest.raises(RccValidatorError) as excinfo:
        svc.freeze(round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min")
    assert "validate_handoff" in excinfo.value.failed
    row = env.round_row(rid)
    assert row.state == "handoff_draft"
    assert row.time_tier is None and row.handoff_md_sha256 == ""
    assert (rdir / "handoff.md").read_bytes() == before_md
    assert (rdir / "handoff.json").read_bytes() == before_json
    assert (rdir / "delivery-review.md").read_bytes() == before_delivery
    # 换成正常校验后可重试冻结
    svc2, _ = make_service(env, validator_runner=_ok_runner)
    frozen = svc2.freeze(round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min")
    assert frozen["state"] == "handoff_frozen"
    assert env.round_row(rid).state == "handoff_frozen"
    assert json.loads((rdir / "handoff.json").read_text(encoding="utf-8"))["time_tier"] == "60min"


def test_freeze_index_failure_partial_then_repair(env):
    svc, llm = make_service(env, validator_runner=_ok_runner)
    cid, rid, _ = _to_draft(svc, env)
    rdir = get_round_dir(env, rid)
    before_index = (rdir.parent.parent / "index.csv").read_bytes()

    orig_sync_index = svc._sync_index

    def fail_index(row):
        raise RccStorageError("磁盘索引写入失败")

    svc._sync_index = fail_index
    with pytest.raises(RccError) as excinfo:
        svc.freeze(round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min")
    assert excinfo.value.failed == ["index_csv"]
    assert "validate" in excinfo.value.completed
    # 新语义：阶段 4 索引失败时 DB 已权威提交 handoff_frozen 与哈希，正式文件已切换，index.csv 待重试修复
    row = env.round_row(rid)
    assert row.state == "handoff_frozen"
    assert row.time_tier == "60min"
    assert rts._sha256_file(str(rdir / "handoff.md")) == row.handoff_md_sha256
    assert rts._sha256_file(str(rdir / "handoff.json")) == row.handoff_json_sha256
    assert (rdir.parent.parent / "index.csv").read_bytes() == before_index

    # 幂等重试：保持原 time_tier，修复 index.csv
    svc._sync_index = orig_sync_index
    repaired = svc.freeze(
        round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="90min"
    )
    assert repaired["ok"] is True and repaired.get("idempotent") is True
    assert repaired["time_tier"] == "60min"
    index_lines = (rdir.parent.parent / "index.csv").read_text(encoding="utf-8").splitlines()
    row_line = next(line for line in index_lines if line.startswith(f"{rid},"))
    assert ",60min," in row_line


def test_freeze_idempotent_does_not_change_tier_or_files(env):
    svc, llm = make_service(env)
    cid, rid, _ = _to_draft(svc, env)
    _frozen(svc, cid, rid, tier="60min")
    rdir = get_round_dir(env, rid)
    md = (rdir / "handoff.md").read_bytes()
    js = (rdir / "handoff.json").read_bytes()
    delivery = (rdir / "delivery-review.md").read_bytes()
    again = svc.freeze(round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="120min")
    assert again["idempotent"] is True and again["state"] == "handoff_frozen"
    assert again["time_tier"] == "60min"
    assert (rdir / "handoff.md").read_bytes() == md
    assert (rdir / "handoff.json").read_bytes() == js
    assert (rdir / "delivery-review.md").read_bytes() == delivery


def test_score_failure_after_reveal_can_resume_without_resealing(env):
    svc, llm = make_service(env)
    cid, rid, _ = _to_draft(svc, env)
    _frozen(svc, cid, rid)
    rdir = get_round_dir(env, rid)
    md = (rdir / "handoff.md").read_bytes()
    js = (rdir / "handoff.json").read_bytes()

    llm.fail_next("score")
    with pytest.raises(RccError) as excinfo:
        svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    err = excinfo.value
    assert err.failed == ["score"]
    assert "reveal_card" in err.completed
    row = env.round_row(rid)
    assert row.state == "review"
    assert row.card_revealed_at is not None
    assert row.score_written_at is None
    card_text = (rdir / "card.md").read_text(encoding="utf-8")
    assert card_text.startswith("status: revealed\n")  # 已 reveal 不重新封存
    assert not (rdir / "score.md").exists()
    assert (rdir / "handoff.md").read_bytes() == md
    assert (rdir / "handoff.json").read_bytes() == js

    # 重试从 score 继续（card 不重复 reveal；score 正常生成）
    review = svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert review["state"] == "awaiting_mvp"
    # 未自报用时：提问效率只评 0–2 分（原 5 分被钳到 2），总分 85/97
    assert review["score"] == 85
    assert (rdir / "card.md").read_text(encoding="utf-8").startswith("status: revealed\n")
    assert (rdir / "handoff.md").read_bytes() == md
    assert (rdir / "handoff.json").read_bytes() == js
    assert json.loads((rdir / "handoff.json").read_text(encoding="utf-8"))["score"] is None
    assert "score.md" in review["artifacts"]


def test_review_check_mechanism_failure_then_retry(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice", mode="机制特训")["round_id"]
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="复述")
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="模块一：讲述")
    svc.end_mechanism(round_id=rid, conversation_id=cid, owner_key="v_alice")
    _frozen(svc, cid, rid)
    llm.fail_next("mechanism_review")
    with pytest.raises(RccError) as excinfo:
        svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert excinfo.value.failed == ["mechanism_review"]
    assert env.round_row(rid).state == "review"
    assert env.round_row(rid).score_written_at is not None
    rdir = get_round_dir(env, rid)
    assert (rdir / "score.md").exists()
    assert not (rdir / "mechanism-review.md").exists()
    # 重试：不重新生成 score，补 mechanism-review，完成 review
    score_before = (rdir / "score.md").read_bytes()
    review = svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert review["state"] == "awaiting_mvp"
    assert (rdir / "score.md").read_bytes() == score_before
    assert (rdir / "mechanism-review.md").exists()


def test_stuck_keywords_and_reply_sanitizer(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    for word in ("想不出", "不知道问什么", "给点提示", "卡住了"):
        res = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text=word)
        assert res["reply"] == STUCK_REPLY
        assert res["questions"] == 0
    assert llm.clarify_calls == 0
    asked = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="这是一个问题")
    assert llm.clarify_calls == 1
    assert asked["questions"] == 1