"""RCC Service 核心流程与状态机测试（独立模拟 + 真实上游校验器）。"""

from __future__ import annotations

import json
import re

import pytest
import yaml

from rcc_test_utils import (
    RccTestEnv,
    get_round_dir,
    make_service,
)
from app.services.rcc_training_service import (
    STUCK_REPLY,
    RccConflictError,
    RccModelError,
    RccStorageError,
    RccValidationError,
)


@pytest.fixture()
def env(tmp_path):
    e = RccTestEnv(tmp_path)
    e.install()
    try:
        yield e
    finally:
        e.close()


def _start_and_draft(svc, llm, env, *, mode="独立模拟", owner="v_alice", cid=None, questions=3):
    cid = cid or env.create_conversation(owner)
    started = svc.start(conversation_id=cid, owner_key=owner, mode=mode)
    rid = started["round_id"]
    for i in range(questions):
        svc.message(round_id=rid, conversation_id=cid, owner_key=owner, text=f"第{i + 1}个澄清问题是什么规则？")
    ended = svc.end_clarification(round_id=rid, conversation_id=cid, owner_key=owner)
    assert ended["state"] == "recapping"
    drafted = svc.message(
        round_id=rid,
        conversation_id=cid,
        owner_key=owner,
        text="我理解的需求是：卖家发布教材，买家提交购买意向，卖家确认交易；首版不做评价和支付。",
    )
    assert drafted["state"] == "handoff_draft"
    return cid, rid, drafted


def test_full_independent_flow_with_real_validators(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    started = svc.start(conversation_id=cid, owner_key="v_alice")
    rid = started["round_id"]

    # 开局只给模糊题面：不泄露 domain / 隐藏卡 / 路径
    assert started["state"] == "clarifying"
    assert started["mode"] == "独立模拟"
    assert started["direction"] == "普通业务题"
    assert started["prompt"] == llm.card["opening"]
    serialized = json.dumps(started, ensure_ascii=False)
    assert llm.card["domain"] not in serialized
    assert "acceptance" not in serialized and "ambiguities" not in serialized
    assert str(env.data_root) not in serialized and "card.md" not in serialized

    rdir = get_round_dir(env, rid)
    assert (rdir / "card.md").read_text(encoding="utf-8").startswith("status: sealed\n")
    assert "status: revealed" not in (rdir / "card.md").read_text(encoding="utf-8")
    index_path = env.data_root / env.round_row(rid).owner_hash / "index.csv"
    lines = index_path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "round_id,started_at,domain,mode,time_tier,questions,hints,score,time_source"
    assert lines[1].split(",")[0] == rid
    assert lines[1].split(",")[3] == "独立模拟"
    assert lines[1].split(",")[4] == ""  # time_tier 未确认为空，不自动 60min
    assert lines[1].split(",")[5] == "0" and lines[1].split(",")[7] == ""
    assert lines[1].split(",")[8] == "unverified"

    for i in range(3):
        msg = svc.message(
            round_id=rid,
            conversation_id=cid,
            owner_key="v_alice",
            text=f"请问规则 {i + 1} 是什么？",
        )
        assert msg["state"] == "clarifying"
        assert msg["questions"] == i + 1
    assert llm.clarify_calls == 3
    # 澄清提示里带隐藏卡与历史，但用户可见结果不含泄漏
    clarify_prompt = llm.calls_of("clarify_reply")[0]["user"]
    assert llm.card["opening"] in clarify_prompt
    # 面试官纪律：与隐藏卡一致、不把用户假设当确认、最多答一项优先级、严禁泄露
    clarify_system = llm.calls_of("clarify_reply")[0]["system"]
    assert "答案必须与隐藏业务卡一致" in clarify_system
    assert "不得视为面试官确认" in clarify_system
    assert "最多回答一项优先级" in clarify_system
    assert "严禁泄露" in clarify_system and "评分" in clarify_system

    # 提问计数同步 index.csv
    lines = index_path.read_text(encoding="utf-8").splitlines()
    assert lines[1].split(",")[5] == "3"

    ended = svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert ended["state"] == "recapping"
    # 重复 end_clarification 幂等，不重复推进
    again = svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert again["state"] == "recapping" and again["idempotent"] is True

    transcript = (rdir / "transcript.md").read_text(encoding="utf-8")
    assert "请问规则 1 是什么？" in transcript
    # transcript 只记录用户可见内容，不记录隐藏卡内部规则/答案边界
    assert llm.card["ambiguities"][0]["answer"] not in transcript
    assert llm.card["acceptance"] not in transcript
    assert "隐藏业务卡" not in transcript

    drafted = svc.message(
        round_id=rid,
        conversation_id=cid,
        owner_key="v_alice",
        text="我理解：卖家发布教材，买家表达购买意向，卖家确认交易；首版不做评价与在线支付。",
    )
    assert drafted["state"] == "handoff_draft"
    assert drafted["handoff_ready"] is True
    assert "建议，非用户决定" in drafted["reply"]
    assert "rcc_training_tool" not in drafted["reply"]
    # handoff 草稿只基于用户可见 transcript（题面/问答/复述），不读取隐藏卡内部答案
    handoff_prompt = llm.calls_of("handoff_draft")[-1]["user"]
    assert llm.card["opening"] in handoff_prompt
    assert llm.card["ambiguities"][0]["answer"] not in handoff_prompt
    assert llm.card["acceptance"] not in handoff_prompt
    assert "隐藏业务卡" not in handoff_prompt

    # handoff.md / handoff.json 一致，score=null
    md_text = (rdir / "handoff.md").read_text(encoding="utf-8")
    obj = json.loads((rdir / "handoff.json").read_text(encoding="utf-8"))
    m = re.match(r"\A---\s*\n(.*?)\n---\s*\n(.*)\Z", md_text, flags=re.S)
    assert m is not None
    assert yaml.safe_load(m.group(1)) == obj
    assert obj["score"] is None
    assert obj["time_tier"] is None
    assert obj["clarify_seconds"] is None
    assert all(item["source"] == "interviewer_explicit" for item in obj["must_have"])
    assert "## 已确认事实" in m.group(2)
    assert "## 面试官明确要求的必做事项" in m.group(2)
    assert "本轮可开发范围与限制" in m.group(2)
    assert "⚠️ 完整需求尚未就绪" not in m.group(2)
    for banned in ("参考方案：本需求的最小可行实现", "训练表现", "与候选人版本的差距表", "时间档压缩版"):
        assert banned not in m.group(2)
    # 不污染隐藏卡 / MVP
    assert "隐藏业务卡" not in md_text
    assert "mvp-reference" not in md_text

    delivery = (rdir / "delivery-review.md").read_text(encoding="utf-8")
    assert "## 开发前确认决策" in delivery
    assert "未确认（handoff time_tier=null）" in delivery
    assert "非用户决定" in delivery
    assert "60min" in delivery  # 仅预算建议里出现

    # 未确认不得冻结
    with pytest.raises(RccConflictError):
        svc.freeze(round_id=rid, conversation_id=cid, owner_key="v_alice")
    with pytest.raises(RccValidationError):
        svc.freeze(
            round_id=rid,
            conversation_id=cid,
            owner_key="v_alice",
            confirmed=True,
            time_tier=None,
        )
    # 冻结需带预算确认
    frozen = svc.freeze(
        round_id=rid,
        conversation_id=cid,
        owner_key="v_alice",
        confirmed=True,
        time_tier="60min",
        scope_note="仅做发布与确认主流程",
    )
    assert frozen["state"] == "handoff_frozen"
    assert frozen["time_tier"] == "60min"
    md_hash = (rdir / "handoff.md").read_bytes()
    json_hash = (rdir / "handoff.json").read_bytes()
    obj_frozen = json.loads(json_hash)
    assert obj_frozen["time_tier"] == "60min"
    assert obj_frozen["score"] is None
    delivery_frozen = (rdir / "delivery-review.md").read_text(encoding="utf-8")
    assert "用户确认预算：60min" in delivery_frozen
    assert "用户确认本轮实施范围：仅做发布与确认主流程" in delivery_frozen
    # 冻结后 message 被拒绝
    with pytest.raises(RccConflictError):
        svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="再问一个")

    # 无 IVC 直接复盘
    review = svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert review["state"] == "awaiting_mvp"
    assert review["development_status"] == "skipped"
    assert review["card_revealed"] is True
    assert (rdir / "card.md").read_text(encoding="utf-8").startswith("status: revealed\n")
    assert review["score"] is not None and review["score"] > 0
    # 未自报用时：满分 97 + 另 3 分未评
    assert "/97（另 3 分未评）" in review["score_display"]
    score_md = (rdir / "score.md").read_text(encoding="utf-8")
    assert "开发表现：skipped" in score_md
    assert "提问密度 3 分未评" in score_md
    assert "总分：" in score_md
    assert (rdir / "handoff.md").read_bytes() == md_hash
    assert (rdir / "handoff.json").read_bytes() == json_hash
    delivery_after_review = (rdir / "delivery-review.md").read_text(encoding="utf-8")
    assert "## 开发前确认决策（冻结）" in delivery_after_review
    assert "skipped" in delivery_after_review
    assert not (rdir / "mechanism-review.md").exists()
    # 复盘重复调用幂等，不改哈希、不改分数
    review2 = svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert review2["state"] == "awaiting_mvp"
    assert review2["score"] == review["score"]
    assert (rdir / "handoff.md").read_bytes() == md_hash

    # 明确请求后生成 MVP
    mvp = svc.mvp(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert mvp["state"] == "mvp_written"
    mvp_md = (rdir / "mvp-reference.md").read_text(encoding="utf-8")
    for heading in ("## 范围裁决", "## 必做项落点", "## 明确不做", "## 时间档压缩版", "## 与候选人版本的差距表"):
        assert heading in mvp_md
    assert "人日" in mvp_md and "AI 端到端" in mvp_md
    assert (rdir / "handoff.md").read_bytes() == md_hash
    assert (rdir / "handoff.json").read_bytes() == json_hash
    mtime_before = (rdir / "mvp-reference.md").stat().st_mtime_ns
    mvp2 = svc.mvp(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert mvp2["idempotent"] is True
    assert (rdir / "mvp-reference.md").stat().st_mtime_ns == mtime_before
    assert (rdir / "handoff.md").read_bytes() == md_hash
    # MVP 后再次 review 幂等返回，不重写评分/反馈、不改 handoff 哈希
    review_after_mvp = svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert review_after_mvp["state"] == "mvp_written"
    assert review_after_mvp["score"] == review["score"]
    assert (rdir / "handoff.md").read_bytes() == md_hash
    assert (rdir / "handoff.json").read_bytes() == json_hash
    assert (rdir / "delivery-review.md").read_text(encoding="utf-8").count("## 开发后反馈") == 1

    # 状态接口：复盘后允许公开 domain / score / card
    status = svc.status(round_id=rid, owner_key="v_alice")
    assert status["card_revealed"] is True
    assert status["domain"] == llm.card["domain"]
    assert status["score"] == review["score"]
    assert "card.md" in status["artifacts"]
    assert "score.md" in status["artifacts"]
    assert "transcript.md" not in status["artifacts"]
    assert "mvp-reference.md" in status["artifacts"]
    assert str(env.data_root) not in json.dumps(status, ensure_ascii=False)


def test_status_and_artifacts_hide_card_before_review(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    started = svc.start(conversation_id=cid, owner_key="v_alice")
    rid = started["round_id"]
    status = svc.status(round_id=rid, owner_key="v_alice", conversation_id=cid)
    assert status["card_revealed"] is False
    assert "domain" not in status  # 复盘前不暴露实际开题方向标签
    assert "card.md" not in status["artifacts"]
    assert "score.md" not in status["artifacts"]
    assert status["score"] is None
    # card.md 未 reveal 前不可解析；transcript 仅本人可读
    with pytest.raises(Exception):
        svc.resolve_artifact(rid, "v_alice", "card.md")
    transcript_path, transcript_media = svc.resolve_artifact(rid, "v_alice", "transcript.md")
    assert transcript_path.endswith("transcript.md")
    assert transcript_media.startswith("text/markdown")


def test_card_write_failure_does_not_leave_sealed_round(env, monkeypatch):
    import app.services.rcc_training_service as rcc_mod
    from app.repositories.rcc_round_repository import RccRoundRepository

    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    real_atomic = rcc_mod._atomic_write

    def fail_card(path, content):
        if str(path).endswith("card.md"):
            raise OSError("disk full")
        return real_atomic(path, content)

    monkeypatch.setattr(rcc_mod, "_atomic_write", fail_card)
    with pytest.raises(RccStorageError):
        svc.start(conversation_id=cid, owner_key="v_alice")
    monkeypatch.setattr(rcc_mod, "_atomic_write", real_atomic)

    session = env.factory()
    try:
        rows = RccRoundRepository().list_by_owner(session, "v_alice")
        assert rows == []
    finally:
        session.close()
    # 没返回题面 / 不残留任何轮次目录内容或索引行
    if env.data_root.exists():
        assert list(env.data_root.rglob("card.md")) == []
        for idx in env.data_root.rglob("index.csv"):
            lines = idx.read_text(encoding="utf-8").splitlines()
            assert len(lines) <= 1


def test_clarify_sanitizes_leaks_and_stuck_reply(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]

    # 卡壳：固定口径，不调用模型，不计入有效主动提问数
    stuck = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="我不知道问什么了")
    assert stuck["reply"] == STUCK_REPLY
    assert stuck["questions"] == 0
    assert llm.clarify_calls == 0

    # 模型输出如果夹带路径/评分/隐藏卡，必须回退到安全回复
    llm.clarify_reply = f"隐藏业务卡评分：{env.data_root}\\card.md 标准答案"
    leaked = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="规则是什么？")
    assert "隐藏" not in leaked["reply"] and "评分" not in leaked["reply"]
    assert "card.md" not in leaked["reply"] and str(env.data_root) not in leaked["reply"]
    assert leaked["reply"] in (
        "这一点我暂时无法确认，你可以继续提问，或结束澄清。",
        STUCK_REPLY,
    )

    llm.clarify_reply = llm.card["opening"]
    leaked2 = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="再问一次")
    assert llm.card["opening"] not in leaked2["reply"]
    # 卡壳消息不计数，提问数只统计 2 次真实提问
    assert leaked2["questions"] == 2


def test_invalid_start_params_and_actions(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    for bad_mode in ("复盘", "未知模式"):
        with pytest.raises(RccValidationError):
            svc.start(conversation_id=cid, owner_key="v_alice", mode=bad_mode)
    with pytest.raises(RccValidationError):
        svc.start(conversation_id=cid, owner_key="v_alice", direction="其他方向")
    assert llm.kinds() == []  # 参数错误不调用模型、不建轮次

    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    # sealed/clarifying 阶段非法动作
    with pytest.raises(RccConflictError):
        svc.freeze(round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min")
    with pytest.raises(RccConflictError):
        svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    with pytest.raises(RccConflictError):
        svc.mvp(round_id=rid, conversation_id=cid, owner_key="v_alice")
    with pytest.raises(RccConflictError):
        svc.end_mechanism(round_id=rid, conversation_id=cid, owner_key="v_alice")
    # 直接发「结束澄清」文本不被 message 当作普通问题，要求走 action=end_clarification
    with pytest.raises(RccValidationError):
        svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="结束澄清")


def test_skip_budget_keeps_null_and_delivery_marks_skip(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    _, rid, _ = _start_and_draft(svc, llm, env, cid=cid)
    frozen = svc.freeze(
        round_id=rid,
        conversation_id=cid,
        owner_key="v_alice",
        skip_budget=True,
        scope_note="只做核心发布",
    )
    assert frozen["state"] == "handoff_frozen"
    assert frozen["time_tier"] is None
    rdir = get_round_dir(env, rid)
    obj = json.loads((rdir / "handoff.json").read_text(encoding="utf-8"))
    assert obj["time_tier"] is None
    delivery = (rdir / "delivery-review.md").read_text(encoding="utf-8")
    assert "跳过预算（用户明确选择）" in delivery
    assert "未确认（用户明确跳过，handoff time_tier=null）" in delivery
    assert "用户确认跳过预算：是" in delivery


def test_self_reported_clarify_seconds_and_score_out_of_100(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="取消规则是什么？")
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice", clarify_seconds=120)
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="我的复述内容")
    svc.freeze(
        round_id=rid,
        conversation_id=cid,
        owner_key="v_alice",
        confirmed=True,
        time_tier="30min",
        clarify_seconds=120,
    )
    review = svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert review["time_source"] == "self_reported"
    assert review["score"] == 88
    assert review["score_display"] == "88/100"
    rdir = get_round_dir(env, rid)
    obj = json.loads((rdir / "handoff.json").read_text(encoding="utf-8"))
    assert obj["clarify_seconds"] == 120
    assert obj["time_tier"] == "30min"
    idx = (env.data_root / env.round_row(rid).owner_hash / "index.csv").read_text(encoding="utf-8").splitlines()
    fields = idx[-1].split(",")
    assert fields[4] == "30min"
    assert fields[7] == "88"
    assert fields[8] == "self_reported"


def test_zero_questions_caps_score_and_zero_efficiency(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    started = svc.start(conversation_id=cid, owner_key="v_alice")
    rid = started["round_id"]
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="复述内容")
    svc.freeze(
        round_id=rid,
        conversation_id=cid,
        owner_key="v_alice",
        confirmed=True,
        time_tier="60min",
    )
    review = svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    # 零提问：提问效率 0，总分封顶 55
    assert review["score"] == 55
    assert "/97（另 3 分未评）" in review["score_display"]
    rdir = get_round_dir(env, rid)
    score_md = (rdir / "score.md").read_text(encoding="utf-8")
    assert "零主动提问，提问效率 0，六维总得分上限 55" in score_md
    assert "| 提问效率 | 0 | 2 |" in score_md


def test_unready_handoff_body_has_warning_and_freeze_keeps_conditional(env):
    svc, llm = make_service(env)
    llm.handoff["open_questions"] = [{"id": "oq-1", "text": "超时释放是否必须？", "blocking": True}]
    cid = env.create_conversation("v_alice")
    _, rid, drafted = _start_and_draft(svc, llm, env, cid=cid)
    assert drafted["handoff_ready"] is False
    rdir = get_round_dir(env, rid)
    md = (rdir / "handoff.md").read_text(encoding="utf-8")
    assert "⚠️ 完整需求尚未就绪" in md
    frozen = svc.freeze(
        round_id=rid,
        conversation_id=cid,
        owner_key="v_alice",
        confirmed=True,
        time_tier="90min",
        scope_note="先做发布与确认，待确认超时规则",
    )
    assert frozen["state"] == "handoff_frozen"
    assert frozen["handoff_ready"] is False
    delivery = (rdir / "delivery-review.md").read_text(encoding="utf-8")
    assert "用户确认预算：90min" in delivery


def test_direction_agent_loads_agent_reference_only_when_explicit(env, monkeypatch):
    from app.utils import skill_loader

    svc1, llm1 = make_service(env)
    cid1 = env.create_conversation("v_alice")
    svc1.start(conversation_id=cid1, owner_key="v_alice")
    assert not any("agent_application" in call["system"] or "Agent 核心能力" in call["system"] for call in llm1.calls_of("card"))

    loaded: list[str] = []
    real_load_reference = skill_loader.load_reference

    def spy(name, ref):
        loaded.append(ref)
        return real_load_reference(name, ref)

    monkeypatch.setattr(skill_loader, "load_reference", spy)
    cid2 = env.create_conversation("u_bob")
    started = svc1.start(
        conversation_id=cid2,
        owner_key="u_bob",
        mode="追问特训",
        direction="Agent 应用题",
    )
    assert started["direction"] == "Agent 应用题"
    assert started["mode"] == "追问特训"
    assert "references/agent-application.md" in loaded
    # 显式 Agent 应用题：出题 prompt 带 Agent 规则
    card_call = llm1.calls_of("card")[-1]["system"]
    assert "Agent 应用题" in card_call or "Agent 核心能力" in card_call

    # 普通业务题不加载 agent-application
    loaded.clear()
    cid3 = env.create_conversation("u_carol")
    svc1.start(conversation_id=cid3, owner_key="u_carol", mode="独立模拟", direction="普通业务题")
    assert "references/agent-application.md" not in loaded


def test_review_requires_frozen_and_mvp_requires_review(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    _, rid, _ = _start_and_draft(svc, llm, env, cid=cid)
    # handoff_draft 不能直接 review 或 mvp
    with pytest.raises(RccConflictError):
        svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    with pytest.raises(RccConflictError):
        svc.mvp(round_id=rid, conversation_id=cid, owner_key="v_alice")
    svc.freeze(
        round_id=rid,
        conversation_id=cid,
        owner_key="v_alice",
        confirmed=True,
        time_tier="60min",
    )
    # 已冻结未 review：mvp 仍被拒绝
    with pytest.raises(RccConflictError):
        svc.mvp(round_id=rid, conversation_id=cid, owner_key="v_alice")


def test_p2_1_stuck_message_does_not_bypass_zero_question_cap(env, monkeypatch):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]

    index_calls: list[dict] = []
    real_update = svc._update_index_row

    def spy_update(data_root, owner_hash, round_id, values):
        index_calls.append(dict(values))
        return real_update(data_root, owner_hash, round_id, values)

    monkeypatch.setattr(svc, "_update_index_row", spy_update)

    stuck = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="我不知道问什么")
    assert stuck["reply"] == STUCK_REPLY
    assert stuck["questions"] == 0
    assert llm.clarify_calls == 0
    assert index_calls == [], "卡壳回复不应重写 index.csv 的 questions 计数"
    assert env.round_row(rid).questions == 0
    transcript = (get_round_dir(env, rid) / "transcript.md").read_text(encoding="utf-8")
    assert "我不知道问什么" in transcript and STUCK_REPLY in transcript

    index_path = env.data_root / env.round_row(rid).owner_hash / "index.csv"
    assert index_path.read_text(encoding="utf-8").splitlines()[1].split(",")[5] == "0"

    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="需求复述")
    svc.freeze(round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min")
    review = svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert review["questions"] == 0
    assert review["score"] == 55
    score_md = (get_round_dir(env, rid) / "score.md").read_text(encoding="utf-8")
    assert "零主动提问，提问效率 0，六维总得分上限 55" in score_md
    assert "| 提问效率 | 0 | 2 |" in score_md


def test_p2_2_sanitize_reply_allows_business_scoring_word_and_blocks_meta_leaks(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]

    normal_reply = "门店评分低于 3.5 分会触发人工复核。"
    llm.clarify_reply = normal_reply
    ok = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="风控阈值怎么算？")
    assert ok["reply"] == normal_reply

    fallback = "这一点我暂时无法确认，你可以继续提问，或结束澄清。"
    for leaked_text in (
        "按六维评分标准你这一轮能拿 80 分",
        "评分维度包括规则与异常",
        "参考答案是先做幂等校验",
        "详见 card.md 里的定义",
        "你的打分大约在 70 左右",
        "触发总分上限规则",
        "正式复盘时再揭晓",
        "澄清评分不在这里展示",
        "复盘评分参考隐藏卡",
    ):
        llm.clarify_reply = leaked_text
        res = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="再问一个规则")
        assert res["reply"] == fallback, leaked_text


def test_p2_3_generate_card_retries_once_on_format_error(env):
    from rcc_test_utils import FakeRccLLM, default_card
    from app.repositories.rcc_round_repository import RccRoundRepository

    class RetryCardLLM(FakeRccLLM):
        def __init__(self, responses: list[str]) -> None:
            super().__init__()
            self._responses = list(responses)
            self.card_prompts: list[str] = []

        def __call__(self, kind: str, system_prompt: str, user_prompt: str) -> str:
            if kind == "card":
                self.calls.append({"kind": kind, "system": system_prompt, "user": user_prompt})
                self.card_prompts.append(user_prompt)
                return self._responses.pop(0)
            return super().__call__(kind, system_prompt, user_prompt)

    bad_five = default_card()
    bad_five["opening"] = "第一句。第二句。第三句。第四句。第五句。"
    good_three = default_card()
    good_three["opening"] = "我们要做一个巡检工具。现场人员拍照上报。管理员审核结果。"

    llm_ok = RetryCardLLM([json.dumps(bad_five, ensure_ascii=False), json.dumps(good_three, ensure_ascii=False)])
    svc_ok, _ = make_service(env, llm=llm_ok)
    cid = env.create_conversation("v_alice")
    started = svc_ok.start(conversation_id=cid, owner_key="v_alice")
    assert started["state"] == "clarifying"
    assert started["prompt"] == good_three["opening"]
    assert len(llm_ok.card_prompts) == 2
    assert "题面口述必须为 2–4 句" in llm_ok.card_prompts[1]

    llm_fail = RetryCardLLM([json.dumps(bad_five, ensure_ascii=False), json.dumps(bad_five, ensure_ascii=False)])
    svc_fail, _ = make_service(env, llm=llm_fail)
    cid2 = env.create_conversation("v_bob")
    with pytest.raises(RccModelError, match="2–4 句"):
        svc_fail.start(conversation_id=cid2, owner_key="v_bob")
    assert len(llm_fail.card_prompts) == 2
    session = env.factory()
    try:
        assert RccRoundRepository().list_by_owner(session, "v_bob") == []
    finally:
        session.close()


def test_p2_4_file_lock_mutual_exclusion_timeout_and_no_unlink(env, tmp_path):
    import subprocess
    import sys
    import textwrap
    from app.services import rcc_training_service as rts

    lock_path = str(tmp_path / "owner" / "index.lock")
    with rts._file_lock(lock_path, timeout=1.0):
        assert (tmp_path / "owner" / "index.lock").is_file()
    # 退出后不 unlink 锁文件，彻底消除 TOCTOU 竞态
    assert (tmp_path / "owner" / "index.lock").is_file()

    # 子进程持有 OS 锁：父进程在超时内必须抛出 RccStorageError，子进程释放后立即拿到锁
    from pathlib import Path
    backend_dir = str(Path(rts.__file__).resolve().parents[2])
    holder_code = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {repr(backend_dir)})
        from app.services.rcc_training_service import _file_lock
        with _file_lock({repr(lock_path)}, timeout=2.0):
            print("LOCKED", flush=True)
            sys.stdin.readline()
        print("RELEASED", flush=True)
        """
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        line = proc.stdout.readline().strip()
        assert line == "LOCKED", proc.stderr.read() if proc.stderr else ""
        with pytest.raises(RccStorageError, match="索引写锁超时"):
            with rts._file_lock(lock_path, timeout=0.15):
                pass
        proc.stdin.write("\n")
        proc.stdin.flush()
        assert proc.stdout.readline().strip() == "RELEASED"
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    with rts._file_lock(lock_path, timeout=1.0):
        assert (tmp_path / "owner" / "index.lock").is_file()


def test_p2_5_cleanup_failed_start_removes_transcript_and_empty_dir(env, monkeypatch):
    from sqlalchemy.orm import Session
    from app.repositories.rcc_round_repository import RccRoundRepository

    svc, _ = make_service(env)
    cid = env.create_conversation("v_alice")
    orig_commit = Session.commit
    state = {"armed": False, "fired": False}
    orig_write = svc._write_start_transcript

    def spy_write(row, opening):
        orig_write(row, opening)
        state["armed"] = True

    def fail_commit(self: Session):
        if state["armed"] and not state["fired"]:
            state["fired"] = True
            raise RuntimeError("boom after transcript write")
        return orig_commit(self)

    monkeypatch.setattr(svc, "_write_start_transcript", spy_write)
    monkeypatch.setattr(Session, "commit", fail_commit)
    with pytest.raises(RccStorageError):
        svc.start(conversation_id=cid, owner_key="v_alice")

    assert state["fired"] is True
    session = env.factory()
    try:
        assert RccRoundRepository().list_by_owner(session, "v_alice") == []
    finally:
        session.close()
    assert list(env.data_root.rglob("transcript.md")) == []
    assert list(env.data_root.rglob("card.md")) == []
    rounds_dirs = list(env.data_root.rglob("rounds"))
    for rparent in rounds_dirs:
        assert list(rparent.iterdir()) == []


def test_p2_5_index_updated_at_and_named_lock_refcount(env):
    import threading
    import time
    from app.services import rcc_training_service as rts

    svc, _ = make_service(env)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    t_start = env.round_row(rid).index_updated_at
    assert t_start is not None

    time.sleep(0.01)
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="我不知道问什么")
    assert env.round_row(rid).index_updated_at == t_start

    time.sleep(0.01)
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="取消规则是什么？")
    t_msg = env.round_row(rid).index_updated_at
    assert t_msg is not None and t_msg >= t_start

    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="需求复述")
    time.sleep(0.01)
    svc.freeze(round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min")
    t_freeze = env.round_row(rid).index_updated_at
    assert t_freeze is not None and t_freeze >= t_msg

    time.sleep(0.01)
    svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    t_review = env.round_row(rid).index_updated_at
    assert t_review is not None and t_review >= t_freeze

    # _named_lock 支持 RLock 重入并在归零后回收，且并发互斥不退化
    assert rts._LOCKS == {}
    key = "refcount:test"
    with rts._named_lock(key):
        assert rts._LOCKS[key][1] == 1
        with rts._named_lock(key):
            assert rts._LOCKS[key][1] == 2
        assert rts._LOCKS[key][1] == 1
    assert key not in rts._LOCKS

    active = 0
    max_active = 0
    guard = threading.Lock()

    def worker():
        nonlocal active, max_active
        for _ in range(10):
            with rts._named_lock("mutex:test"):
                with guard:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.002)
                with guard:
                    active -= 1

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert max_active == 1
    assert "mutex:test" not in rts._LOCKS


def test_p2_5_invoke_llm_lifts_small_max_tokens_for_non_thinking_model(env, monkeypatch):
    from app.core.config import settings
    from app.services import rcc_training_service as rts

    captured: list[dict] = []

    class DummyResp:
        content = '{"reply": "ok"}'

    class DummyLLM:
        def invoke(self, messages):
            return DummyResp()

    def fake_build_chat_llm(**kwargs):
        captured.append(dict(kwargs))
        return DummyLLM()

    monkeypatch.setattr(rts, "build_chat_llm", fake_build_chat_llm)
    svc = rts.RccTrainingService(data_root=str(env.data_root))

    monkeypatch.setattr(rts, "current_chat_model", lambda: "kimi/kimi-k3.2-flash")
    svc._invoke_llm("clarify_reply", "sys", "usr")
    svc._invoke_llm("mechanism_followup", "sys", "usr")
    svc._invoke_llm("card", "sys", "usr")
    assert captured[0]["max_tokens"] == settings.tencent_reasoning_min_max_tokens
    assert captured[1]["max_tokens"] == settings.tencent_reasoning_min_max_tokens
    assert captured[2]["max_tokens"] == 2200

    monkeypatch.setattr(rts, "current_chat_model", lambda: "qwen3-max")
    svc._invoke_llm("clarify_reply", "sys", "usr")
    assert captured[3]["max_tokens"] == 500