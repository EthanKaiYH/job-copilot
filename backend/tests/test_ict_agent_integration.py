"""ICT 与聊天/Agent 层集成：系统提示、工具注册、技能注入、活跃轮次提醒、工具往返。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from langchain_core.messages import HumanMessage, SystemMessage

from _ict_fixtures import (  # noqa: F401 - ict_env 是 pytest fixture
    answer_of,
    load_round,
    make_conversation,
    wrong_choice_for,
)
from _ict_fixtures import ict_env as _ict_env

from app.core.model_scope import request_conversation_scope
from app.core.ownership import request_owner_scope
from app.services.conversation_chat_service import (
    ConversationChatService,
    build_agent_system_prompt,
)
from app.services.ict_training_service import IctTrainingService

ict_env = _ict_env


def _chat_service() -> ConversationChatService:
    return ConversationChatService(conversation_store_service=None, document_index_service=None)


def test_system_prompt_includes_ict_tool_and_rules():
    prompt = build_agent_system_prompt()
    assert "- ict_training_tool：" in prompt
    assert "【业务代码推演（ICT）规则·必须执行】" in prompt
    assert "interview-code-tracing 例外：统一调用 ict_training_tool" in prompt
    assert "不要调用 load_skill 读取 interview-code-tracing 的 references/question-bank.md" in prompt
    assert "不得编造正确率或声称已归档" in prompt


def test_ensure_initialized_registers_eleven_tools_including_ict(monkeypatch):
    import app.services.conversation_chat_service as ccs

    monkeypatch.setattr(ccs, "build_chat_llm", lambda **kwargs: MagicMock())
    svc = _chat_service()
    svc._ensure_initialized()
    assert len(svc.tools) == 11 and len(svc.tool_dic) == 11
    assert "rcc_training_tool" in svc.tool_dic
    assert "ict_training_tool" in svc.tool_dic
    assert svc.tool_dic["ict_training_tool"].name == "ict_training_tool"
    assert "multiply_tool" not in svc.tool_dic


def test_apply_skill_ict_injects_short_guide_not_full_skill(ict_env):
    svc = _chat_service()
    base_system = SystemMessage(content="base-system")
    human = HumanMessage(content="开始二面模拟")
    messages = [base_system, human]
    out = svc._apply_skill(messages, "interview-code-tracing")
    assert len(out) == 3
    assert out[0] is base_system and out[2] is human
    injected = out[1]
    assert isinstance(injected, SystemMessage)
    text = injected.content
    assert "interview-code-tracing" in text and "ict_training_tool" in text
    assert "不要重复调用 load_skill" in text
    assert "question-bank.md" in text
    # 不整篇注入上游 SKILL.md / 题库，不暴露判题卡与归档脚本
    assert "正解" not in text and "展柜登记" not in text and "# 业务代码推演教练" not in text
    assert "archive_round.py" not in text
    assert len(text) < 800
    # 空技能原样返回
    assert svc._apply_skill(messages, "") is messages


def test_apply_active_ict_injects_reminder_only_while_round_active(ict_env):
    make_conversation("conv_chat", "v_chat")
    svc = _chat_service()
    base_system = SystemMessage(content="base")
    human = HumanMessage(content="继续")
    messages = [base_system, human]
    trainer = IctTrainingService()

    with request_owner_scope("v_chat"):
        # 无活跃轮次：原样返回
        assert svc._apply_active_ict(messages, "conv_chat") is messages
        assert svc._apply_active_ict(messages, "") is messages

        started = trainer.start("conv_chat", "v_chat", mode="simulation", directions=["登记与事件"], question_count=1)
        rid = started["round"]["round_id"]
        out = svc._apply_active_ict(messages, "conv_chat")
        assert len(out) == 3 and out[0] is base_system and out[2] is human
        reminder = out[1]
        assert isinstance(reminder, SystemMessage)
        assert rid in reminder.content and "ict_training_tool" in reminder.content
        assert "正解" not in reminder.content
        # 其他会话不注入
        assert svc._apply_active_ict(messages, "conv_chat_other") is messages
        # 进行中作答一次后仍提醒
        q = started["round"]["questions"][0]
        trainer.answer("conv_chat", "v_chat", [{"question_id": q["question_id"], "choice": "A"}])
        assert rid in svc._apply_active_ict(messages, "conv_chat")[1].content
        # 交卷归档完成后清除
        trainer.submit("conv_chat", "v_chat")
        assert svc._apply_active_ict(messages, "conv_chat") is messages

    # 缺少 owner 上下文时降级为不注入，不抛异常
    with request_owner_scope("v_other"):
        started2 = trainer.start("conv_chat", "v_chat", mode="single", question_id="T01")
        assert started2["round"]["round_id"]
    with request_owner_scope("v_other"):
        assert svc._apply_active_ict(messages, "conv_chat") is messages


def test_ict_training_tool_roundtrip_under_scopes(ict_env):
    from app.tools import IctTrainingTool
    from app.tools.ict_training import IctTrainingTool as ToolClass

    make_conversation("conv_tool", "v_tool")
    tool = ToolClass()
    assert isinstance(tool, IctTrainingTool)

    with request_conversation_scope("conv_tool"), request_owner_scope("v_tool"):
        # 无活跃轮次时 hint 报错为 ok False
        bad = json.loads(tool._run(action="hint"))
        assert bad["ok"] is False and "没有进行中的 ICT 训练轮次" in bad["error"]

        started = json.loads(tool._run(action="start", mode="single", question_id="T01"))
        assert started["ok"] is True and started["action"] == "start"
        view = started["round"]
        assert view["mode"] == "single" and view["state"] == "answering"
        rid = view["round_id"]
        raw_start = json.dumps(started, ensure_ascii=False)
        assert "正解" not in raw_start and "explanation" not in raw_start
        assert "questions_markdown" in started and "作答要求" in started["answer_instructions"]

        q = view["questions"][0]
        wrong = wrong_choice_for(q)
        answered = json.loads(
            tool._run(
                action="answer",
                answers=[{"question_id": "T01", "choice": wrong, "reasoning": "以为每次都会输出"}],
            )
        )
        assert answered["ok"] is True and answered["recorded"] is True
        fb = answered["feedback"]
        assert fb["status"] == "incorrect"
        assert fb["correct_option"] == answer_of("T01")
        assert answered["round"]["state"] == "completed"
        assert answered["round"]["round_id"] == rid
        assert answered["round"]["archive"] is None

        # 已完成轮次再用 hint：领域异常转 ok False，不抛给模型
        conflict = json.loads(tool._run(action="hint"))
        assert conflict["ok"] is False and "交卷" in conflict["error"]

        # status 带 round_id 查询已完成轮次
        st = json.loads(tool._run(action="status", round_id=rid))
        assert st["ok"] is True and st["round"]["round_id"] == rid and st["round"]["state"] == "completed"
        assert st["round"]["review"]["summary"]["incorrect"] == 1

        # 错题复练：派生同方向已校验变式 T04 的新轮次
        retried = json.loads(tool._run(action="retry", parent_round_id=rid))
        assert retried["ok"] is True and retried["variant_of"] == "T01"
        assert retried["round"]["questions"][0]["question_id"] == "T04"
        assert retried["round"]["mode"] == "retry" and retried["round"]["parent_round_id"] == rid

        # 复练轮次可被活跃提醒感知
        chat = _chat_service()
        reminder = chat._apply_active_ict([SystemMessage(content="base"), HumanMessage(content="继续交卷")], "conv_tool")
        assert len(reminder) == 3 and retried["round"]["round_id"] in reminder[1].content

        # resume/status 用法：带 round_id 的 status 与无参 status 都能拿到活跃复练轮次
        active_st = json.loads(tool._run(action="status"))
        assert active_st["ok"] is True and active_st["round"]["round_id"] == retried["round"]["round_id"]

    # 越权 owner 上下文拿不到该轮
    with request_conversation_scope("conv_tool"), request_owner_scope("v_other"):
        denied = json.loads(tool._run(action="status"))
        assert denied["ok"] is False and "没有进行中的 ICT 训练轮次" in denied["error"]


def test_ict_training_tool_wrong_mode_is_reported_as_ok_false(ict_env):
    from app.tools.ict_training import IctTrainingTool

    make_conversation("conv_tool2", "v_tool2")
    tool = IctTrainingTool()
    with request_conversation_scope("conv_tool2"), request_owner_scope("v_tool2"):
        out = json.loads(tool._run(action="start", mode="bogus"))
        assert out["ok"] is False and "mode 只支持" in out["error"]


def test_share_of_answer_does_not_leak_hint_text_in_start(ict_env):
    from app.services.ict_question_bank import HINT_TEXT

    make_conversation("conv_nl", "v_nl")
    trainer = IctTrainingService()
    r = trainer.start("conv_nl", "v_nl", mode="simulation", directions=["快照变化"], question_count=1)
    raw = json.dumps(r, ensure_ascii=False)
    assert HINT_TEXT["sql"] not in raw and HINT_TEXT["python"] not in raw
    assert "正解" not in raw and "关键推理" not in raw
    # 揭晓前不能看到题目的正确选项文本作为"答案"（题目选项本身会出现在 options 里，属正常题面）
    row = load_round(r["round"]["round_id"])
    assert row.review_json == "" and row.archive_json == "" and row.state == "answering"