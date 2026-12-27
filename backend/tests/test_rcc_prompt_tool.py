"""RCC 工具参数/错误映射、提示词注入完整性、Agent 对话恢复测试。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

import app.tools.rcc_training as rcc_tool_mod
from rcc_test_utils import RccTestEnv, make_service
from app.core.model_scope import request_conversation_scope
from app.core.ownership import request_owner_scope
from app.repositories.rcc_round_repository import ALL_STATES
from app.services import rcc_training_service as rts
from app.tools.rcc_training import RccTrainingTool


@pytest.fixture()
def env(tmp_path):
    e = RccTestEnv(tmp_path)
    e.install()
    try:
        yield e
    finally:
        e.close()


def _invoke(tool: RccTrainingTool, payload: dict) -> dict:
    raw = tool.invoke(payload)
    assert isinstance(raw, str), "工具必须返回 JSON 字符串"
    return json.loads(raw)


def test_tool_strict_schema_rejects_bad_params():
    tool = RccTrainingTool()
    bad_payloads = [
        {"action": "start", "data_root": "C:/evil"},
        {"action": "start", "mode": "复盘"},
        {"action": "start", "mode": "独立模拟", "direction": "随便"},
        {"action": "freeze", "round_id": "rcc_abc", "confirmed": "true"},
        {"action": "freeze", "round_id": "rcc_abc", "time_tier": "45min"},
        {"action": "message", "round_id": "../escape", "message": "x"},
        {"action": "message", "round_id": "rcc_abc", "message": "x" * 4001},
        {"action": "end_clarification", "round_id": "rcc_abc", "clarify_seconds": -1},
        {"action": "end_clarification", "round_id": "rcc_abc", "clarify_seconds": True},
        {"action": "unknown"},
    ]
    for payload in bad_payloads:
        with pytest.raises(Exception):
            tool.invoke(payload)
    # 直接调 _run 时也返回结构化错误字符串（不抛异常）
    direct = json.loads(tool._run(action="start", data_root="C:/evil"))
    assert direct["ok"] is False and direct["code"] == "invalid_params"


def test_tool_missing_context_returns_structured_error():
    tool = RccTrainingTool()
    out = json.loads(tool._run(action="start"))
    assert out["ok"] is False
    assert out["code"] == "context_missing"
    # 只有 owner 没有 conversation 也不行
    with request_owner_scope("v_alice"):
        out2 = json.loads(tool._run(action="status", round_id="rcc_abc"))
    assert out2["code"] == "context_missing"


def test_tool_dispatches_actions_and_round_id_required(monkeypatch):
    calls: list[tuple[str, dict]] = []

    class FakeSvc:
        def __getattr__(self, name):
            def method(**kwargs):
                calls.append((name, kwargs))
                return {"ok": True, "action": name, "kwargs": kwargs}

            return method

    monkeypatch.setattr(rcc_tool_mod, "_service", lambda: FakeSvc())
    tool = RccTrainingTool()
    with request_owner_scope("v_alice"), request_conversation_scope("conv_1"):
        start = _invoke(tool, {"action": "start", "mode": "机制特训", "direction": "Agent 应用题"})
        assert start["ok"] is True
        assert calls[-1][0] == "start"
        assert calls[-1][1] == {
            "conversation_id": "conv_1",
            "owner_key": "v_alice",
            "mode": "机制特训",
            "direction": "Agent 应用题",
        }
        # 缺 round_id 返回结构化 invalid，不调用 service
        missing = _invoke(tool, {"action": "message", "message": "你好"})
        assert missing["ok"] is False and missing["code"] == "invalid"
        assert len(calls) == 1

        msg = _invoke(tool, {"action": "message", "round_id": "rcc_1", "message": "取消规则？"})
        assert msg["ok"] is True and calls[-1][0] == "message"
        assert calls[-1][1]["text"] == "取消规则？"
        _invoke(tool, {"action": "end_clarification", "round_id": "rcc_1", "clarify_seconds": 95})
        assert calls[-1][1]["clarify_seconds"] == 95
        _invoke(tool, {"action": "end_mechanism", "round_id": "rcc_1"})
        _invoke(
            tool,
            {
                "action": "freeze",
                "round_id": "rcc_1",
                "confirmed": True,
                "time_tier": "90min",
                "scope_note": "只做 mh-1",
                "clarify_seconds": 95,
            },
        )
        assert calls[-1][1]["confirmed"] is True and calls[-1][1]["time_tier"] == "90min"
        assert calls[-1][1]["skip_budget"] is False
        _invoke(tool, {"action": "freeze", "round_id": "rcc_1", "skip_budget": True})
        assert calls[-1][1]["skip_budget"] is True and calls[-1][1]["time_tier"] is None
        _invoke(tool, {"action": "review", "round_id": "rcc_1"})
        _invoke(tool, {"action": "mvp", "round_id": "rcc_1"})
        _invoke(tool, {"action": "resume", "round_id": "rcc_1"})
        _invoke(tool, {"action": "status", "round_id": "rcc_1"})
        assert [c[0] for c in calls][-4:] == ["review", "mvp", "resume", "status"]
        assert calls[-1][1]["owner_key"] == "v_alice" and calls[-1][1]["conversation_id"] == "conv_1"


def test_tool_maps_permission_and_rcc_errors_and_internal_errors(monkeypatch):
    class ErrSvc:
        def start(self, **kwargs):
            raise PermissionError("演示会话只读，请新建对话后使用")

        def message(self, **kwargs):
            raise rts.RccConflictError("状态冲突：handoff 已冻结")

        def review(self, **kwargs):
            raise RuntimeError("boom C:\\Users\\secret\\card.md")

    monkeypatch.setattr(rcc_tool_mod, "_service", lambda: ErrSvc())
    tool = RccTrainingTool()
    with request_owner_scope("demo"), request_conversation_scope("conv_demo"):
        out = _invoke(tool, {"action": "start"})
    assert out["ok"] is False and out["code"] == "forbidden"
    assert "只读" in out["message"]

    with request_owner_scope("v_alice"), request_conversation_scope("conv_1"):
        conflict = _invoke(tool, {"action": "message", "round_id": "rcc_1", "message": "hi"})
        assert conflict["ok"] is False and conflict["code"] == "conflict"
        assert "冻结" in conflict["message"]
        internal = _invoke(tool, {"action": "review", "round_id": "rcc_1"})
    assert internal["ok"] is False and internal["code"] == "internal_error"
    raw = json.dumps(internal, ensure_ascii=False)
    assert "secret" not in raw and "card.md" not in raw and "C:\\" not in raw


def test_tool_with_real_service_end_to_end(env, monkeypatch):
    svc, llm = make_service(env)
    monkeypatch.setattr(rcc_tool_mod, "_service", lambda: svc)
    tool = RccTrainingTool()
    cid = env.create_conversation("v_alice")
    with request_owner_scope("v_alice"), request_conversation_scope(cid):
        started = _invoke(tool, {"action": "start"})
        assert started["ok"] is True and started["state"] == "clarifying"
        rid = started["round_id"]
        msg = _invoke(tool, {"action": "message", "round_id": rid, "message": "取消规则是什么？"})
        assert msg["ok"] is True and msg["questions"] == 1
        st = _invoke(tool, {"action": "status", "round_id": rid})
        assert st["ok"] is True and st["state"] == "clarifying"
        assert llm.clarify_calls == 1


def test_tool_and_prompt_expose_user_command_contract(env):
    tool = RccTrainingTool()
    description = tool.description
    for phrase in (
        "独立模拟",
        "追问特训",
        "机制特训",
        "Agent 应用题",
        "结束澄清",
        "结束机制讲述",
        "冻结交接",
        "复盘",
        "给 MVP",
        "查看 RCC 状态",
        "继续 RCC 轮次",
    ):
        assert phrase in description, phrase
    assert "普通澄清问题只调用 action=message" in description
    assert "未确认不得冻结" in description and "60min" in description
    sentinel = "BEGIN-RCC-GUIDE\n" + ("规则内容与检查项。" * 3000) + "\nEND-RCC-GUIDE"
    out = rts.build_rcc_skill_prompt(sentinel)
    assert sentinel in out
    assert "指南过长，已截断" not in out
    assert "本产品未接入 IVC" in out
    assert "rcc_training_tool" in out
    # 真实 SKILL.md 也完整注入（明显大于 14000 字符）
    from app.utils import skill_loader

    real = skill_loader.load_skill(rts.RCC_SKILL_NAME)
    prompt = rts.build_rcc_skill_prompt(real)
    assert real in prompt
    assert "指南过长，已截断" not in prompt


def test_active_round_prompt_covers_every_state_and_stage_reference(env):
    from app.utils import skill_loader

    full_skill = skill_loader.load_skill(rts.RCC_SKILL_NAME)
    assert set(rts.RCC_STAGE_HINTS) == set(ALL_STATES)
    assert set(rts.RCC_STAGE_REFERENCES) == set(ALL_STATES)
    for state in sorted(ALL_STATES):
        info = {
            "round_id": "rcc_state_test",
            "state": state,
            "mode": "机制特训" if state in ("explaining", "awaiting_end") else "独立模拟",
            "direction": "普通业务题",
        }
        prompt = rts.build_rcc_active_round_prompt(info, include_skill_guide=False)
        assert "【当前 RCC 轮次" in prompt
        assert f"- state: {state}" in prompt
        assert rts.RCC_STAGE_HINTS[state] in prompt
        assert "主指南 SKILL.md" not in prompt
        for ref in rts.RCC_STAGE_REFERENCES[state]:
            ref_text = skill_loader.load_resource(rts.RCC_SKILL_NAME, ref)
            assert f"--- 阶段参考 {ref}" in prompt
            assert ref_text.strip().splitlines()[0][:40] in prompt
        if state not in (rts.STATE_SEALED,):
            # 普通业务题不加载 agent-application
            assert "references/agent-application.md" not in prompt

        with_guide = rts.build_rcc_active_round_prompt(info, include_skill_guide=True)
        assert full_skill in with_guide
        assert "指南过长，已截断" not in with_guide

        agent_info = dict(info, direction="Agent 应用题")
        agent_prompt = rts.build_rcc_active_round_prompt(agent_info, include_skill_guide=False)
        assert "--- 阶段参考 references/agent-application.md" in agent_prompt
        # 阶段参考里不能出现 scripts/ 或 evals/
        assert "--- 阶段参考 scripts/" not in agent_prompt


def test_chat_active_round_injection_and_explicit_skill(env):
    from app.services.conversation_chat_service import (
        ConversationChatService,
        build_agent_system_prompt,
    )

    svc, _ = make_service(env)
    cid = env.create_conversation("v_alice")
    chat = ConversationChatService(conversation_store_service=None, document_index_service=None)
    messages = [SystemMessage(content="系统提示"), HumanMessage(content="用户输入")]

    # 无活跃轮次：不注入
    with request_owner_scope("v_alice"), request_conversation_scope(cid):
        assert chat._apply_rcc_active_round(messages, cid, "") is messages

    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="提问")
    with request_owner_scope("v_alice"), request_conversation_scope(cid):
        injected = chat._apply_rcc_active_round(messages, cid, "")
        assert len(injected) == 3
        body = injected[1].content
        assert "【当前 RCC 轮次" in body
        assert "clarifying" in body
        assert f"- round_id: {rid}" in body
        assert "references/interview-simulator.md" in body
        assert "## 主指南" in body or "requirement-clarification-coach" in body
        assert "指南过长，已截断" not in body
        assert injected[0].content == "系统提示" and injected[2].content == "用户输入"

        # 显式选 RCC：_apply_skill 注入完整指南，活跃轮次不再重复整份指南
        explicit = chat._apply_skill(messages, rts.RCC_SKILL_NAME)
        assert "rcc_training_tool" in explicit[1].content
        assert "主指南 SKILL.md（完整）" in explicit[1].content
        active_no_guide = chat._apply_rcc_active_round(messages, cid, rts.RCC_SKILL_NAME)
        assert "主指南 SKILL.md" not in active_no_guide[1].content
        assert "references/interview-simulator.md" in active_no_guide[1].content

        # 其他用户看不到该轮的活跃注入
    with request_owner_scope("v_bob"), request_conversation_scope(cid):
        assert chat._apply_rcc_active_round(messages, cid, "") is messages

    # 系统提示包含工具与规则
    system = build_agent_system_prompt()
    assert "rcc_training_tool" in system
    assert "RCC 需求澄清训练规则" in system
    assert "requirement-clarification-coach" in system


def test_chat_service_registers_rcc_tool(monkeypatch):
    from app.services import conversation_chat_service as ccs
    from app.services.conversation_chat_service import ConversationChatService

    monkeypatch.setattr(ccs, "build_chat_llm", lambda **kwargs: MagicMock())
    svc = ConversationChatService(conversation_store_service=MagicMock(), document_index_service=MagicMock())
    svc._ensure_initialized()
    assert len(svc.tools) == 11
    assert "rcc_training_tool" in svc.tool_dic
    assert "ict_training_tool" in svc.tool_dic
    assert isinstance(svc.tool_dic["rcc_training_tool"], RccTrainingTool)
    assert "rcc_training_tool" in ccs.build_agent_system_prompt()