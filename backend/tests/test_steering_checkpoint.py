"""运行中追加指令：检查点行为测试。

三个必须成立的性质：

1. 追加后**已展示的片段不丢**，且被明确标记为中断（前端据此另起一个气泡）；
2. 同批工具里**没启动的不启动**，但每个 tool_call 都要有结果——缺一条整轮直接
   报错，用户看到的是"回答突然消失"；
3. 已经启动的工具不强杀，真实结果如实回灌。

测试里把 `_STEERING_POLL_INTERVAL` 设为 0：真实间隔是 400ms，而假模型在微秒内
跑完，不关掉节流就永远查不到刚入队的指令。
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

from app.core.ownership import request_owner_scope
from app.repositories.mysql_base import Base, DatabaseManager
from app.services.agent_budget import AgentBudget

_TEST_DB_URL = "sqlite:///file:steering_test?mode=memory&cache=shared&uri=true"


@pytest.fixture(scope="module")
def engine():
    engine = create_engine(_TEST_DB_URL, future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture(scope="module", autouse=True)
def _patch_db(engine):
    factory = scoped_session(
        sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    )
    original_get = DatabaseManager.__dict__["get_session"]
    original_ensure = DatabaseManager.__dict__["ensure_tables"]
    original_remove = DatabaseManager.__dict__["remove_session"]

    DatabaseManager.get_session = classmethod(lambda cls: factory())
    DatabaseManager.ensure_tables = classmethod(lambda cls: None)
    DatabaseManager.remove_session = classmethod(lambda cls: factory.remove())
    try:
        yield
    finally:
        DatabaseManager.get_session = original_get
        DatabaseManager.ensure_tables = original_ensure
        DatabaseManager.remove_session = original_remove
        factory.remove()


@pytest.fixture(autouse=True)
def _clear_db(engine):
    from sqlalchemy import inspect

    existing = set(inspect(engine).get_table_names())
    with engine.connect() as connection:
        for table in reversed(Base.metadata.sorted_tables):
            if table.name in existing:
                connection.execute(table.delete())
        connection.commit()
    yield


@pytest.fixture()
def conversation_id():
    from app.services.conversation_store_service import ConversationStoreService

    return ConversationStoreService().create_conversation(owner_key="*")["conversation_id"]


def _build_service(conversation_id, chunks=None, invokes=None):
    """真 store + 真任务队列 + 假模型。"""
    from app.services.agent_run_service import AgentRunService
    from app.services.conversation_chat_service import ConversationChatService
    from app.services.conversation_store_service import ConversationStoreService

    store = ConversationStoreService()
    svc = ConversationChatService(
        conversation_store_service=store,
        document_index_service=MagicMock(),
        agent_run_service=AgentRunService(),
    )
    svc._STEERING_POLL_INTERVAL = 0
    svc._prepare_chat = lambda *a, **k: (
        "agent",
        "帮我改简历",
        [],
        [],
        "",          # context 为空：不触发上下文校验
        [],
        "帮我改简历",
    )
    svc._ensure_initialized = lambda: None
    svc.agent_prompt = MagicMock()
    svc.agent_prompt.invoke.return_value.to_messages.return_value = []
    svc.context_verification_service = MagicMock()

    llm = MagicMock()
    llm.stream.side_effect = lambda messages: iter(chunks or [])
    llm.invoke.side_effect = invokes or (lambda messages: AIMessage(content="最终回答"))
    svc._get_agent_llm = lambda: llm
    svc._get_qa_llm = lambda: llm
    svc._llm = llm
    return svc


def _roles(store, conversation_id):
    detail = store.get_conversation_detail(conversation_id, owner_key="*")
    return [(item["role"], item["content"]) for item in detail["messages"]]


def test_append_during_stream_keeps_fragment(conversation_id):
    """流式期间追加：旧片段保留并标记中断，新回答遵循新指令。"""
    from app.services.conversation_store_service import ConversationStoreService

    store = ConversationStoreService()
    state = {}

    def chunks(messages):
        state["svc"].agent_run_service
        yield AIMessageChunk(content="这是第一段回答。")
        # 模拟用户在第一个片段之后追加——真实场景是另一个请求写进队列
        run = state["svc"].agent_run_service.active_run(conversation_id)
        result = state["svc"].agent_run_service.append_message(
            run["run_id"], "*", "c1", "重点突出 Python 后端"
        )
        assert result["status"] == "accepted"
        yield AIMessageChunk(content="这段不该被显示。")

    svc = _build_service(conversation_id, chunks=[])
    state["svc"] = svc
    svc._llm.stream.side_effect = chunks
    svc._llm.invoke.side_effect = lambda messages: AIMessage(content="按 Python 后端重写好了。")

    with request_owner_scope("*"):
        events = list(svc.chat_stream(conversation_id, "帮我改简历", "agent", []))
    names = [event["event"] for event in events]

    assert "answer_interrupted" in names
    assert "steering_applied" in names
    assert names[-1] in {"done", "verification"}
    # 中断之后的 delta 只属于新回答；被打断的那段不进 streamed
    deltas = "".join(e["data"]["text"] for e in events if e["event"] == "delta")
    assert "这段不该被显示" not in deltas
    assert "按 Python 后端重写好了" in deltas

    rows = _roles(store, conversation_id)
    assert [role for role, _ in rows] == ["user", "user", "assistant", "assistant"]
    assert rows[0][1] == "帮我改简历"
    assert rows[1][1] == "重点突出 Python 后端"
    assert rows[2][1] == "这是第一段回答。"
    assert rows[3][1] == "按 Python 后端重写好了。"

    run = svc.agent_run_service.active_run(conversation_id)
    assert run is None, "任务必须收尾，否则这个会话再也开不了新任务"


def test_pending_tools_are_skipped_not_faked(conversation_id):
    """同批工具里没启动的必须补"未执行"，已启动的真实结果必须留住。"""
    executed: list[str] = []
    seen: dict = {}

    def stream(messages):
        # 首轮流式一次给出两个工具调用
        yield AIMessageChunk(
            content="",
            tool_calls=[
                {"name": "tool_a", "args": {}, "id": "t1"},
                {"name": "tool_b", "args": {}, "id": "t2"},
            ],
        )

    svc = _build_service(conversation_id, chunks=[])
    svc._llm.stream.side_effect = stream

    def run_a(args):
        executed.append("a")
        # 工具 A 执行期间用户追加指令——这正是"已启动不强杀"的场景
        run = svc.agent_run_service.active_run(conversation_id)
        assert svc.agent_run_service.append_message(run["run_id"], "*", "c1", "先别做 B")["status"] == "accepted"
        return "A 的真实结果"

    tool_a = MagicMock()
    tool_a.invoke.side_effect = run_a
    tool_b = MagicMock()
    tool_b.invoke.side_effect = lambda args: executed.append("b") or "B 不该被执行"
    svc.tool_dic = {"tool_a": tool_a, "tool_b": tool_b}

    def invoke(messages):
        seen["messages"] = list(messages)
        return AIMessage(content="A 的结果拿到了，B 因追加指令没跑。")

    svc._llm.invoke.side_effect = invoke

    with request_owner_scope("*"):
        events = list(svc.chat_stream(conversation_id, "帮我改简历", "agent", []))
    names = [event["event"] for event in events]

    assert executed == ["a"], "B 不能在追加之后还被启动"
    tool_b.invoke.assert_not_called()
    assert "steering_applied" in names
    assert "done" in names

    # 未执行的 t2 必须有配对的 ToolMessage，否则下次调用模型序列非法
    tool_messages = {
        message.tool_call_id: message.content
        for message in seen["messages"]
        if type(message).__name__ == "ToolMessage"
    }
    assert tool_messages["t1"] == "A 的真实结果"
    assert "未执行" in tool_messages["t2"]

    done = next(event for event in events if event["event"] == "done")
    assert done["data"]["answer"] == "A 的结果拿到了，B 因追加指令没跑。"


def test_non_stream_chat_rejected_while_run_active(conversation_id):
    """同一会话只允许一个运行中任务：流式跑着时，非流式请求必须被挡住。

    挡不住的后果不是"多花一次调用"，而是两边并发往同一个会话写消息，
    历史顺序直接乱掉——这是这一层存在的唯一理由。
    """
    from app.services.conversation_store_service import ConversationStoreService

    store = ConversationStoreService()
    svc = _build_service(conversation_id, chunks=[])
    svc._llm.invoke.side_effect = lambda messages: AIMessage(content="正常回答")

    # 模拟一个正在跑的流式任务（不 finish）
    run = svc.agent_run_service.start_run(conversation_id, "*")

    with request_owner_scope("*"):
        with pytest.raises(ValueError, match="已有正在生成的回答"):
            svc.chat(conversation_id, "再问一句", "agent", [])

    # 被拒绝的请求不能留下半截历史：提问是在建任务之后才写的
    assert store.get_conversation_detail(conversation_id, owner_key="*")["messages"] == []

    svc.agent_run_service.finish_run(run["run_id"])
    with request_owner_scope("*"):
        result = svc.chat(conversation_id, "再问一句", "agent", [])

    assert result["answer"] == "正常回答"
    rows = store.get_conversation_detail(conversation_id, owner_key="*")["messages"]
    assert [item["role"] for item in rows] == ["user", "assistant"]
    # 非流式任务也要收尾，否则这个会话再也发不出消息
    assert svc.agent_run_service.active_run(conversation_id) is None


def test_non_stream_failure_does_not_leave_running_run(conversation_id):
    """非流式生成失败：提问撤回、任务放弃，不能留 running 把会话锁死。"""
    from app.services.conversation_store_service import ConversationStoreService

    store = ConversationStoreService()
    svc = _build_service(conversation_id, chunks=[])
    svc._llm.invoke.side_effect = RuntimeError("模型挂了")

    with request_owner_scope("*"):
        with pytest.raises(RuntimeError):
            svc.chat(conversation_id, "会失败的一句", "agent", [])

    assert store.get_conversation_detail(conversation_id, owner_key="*")["messages"] == []
    assert svc.agent_run_service.active_run(conversation_id) is None


def test_abandoned_run_does_not_persist_answer(conversation_id):
    """用户点了停止：后端跑完的那段回答不能写进历史，他不会再回来看了。"""
    from app.services.conversation_store_service import ConversationStoreService

    store = ConversationStoreService()
    svc = _build_service(conversation_id, chunks=[])

    def stream(messages):
        yield AIMessageChunk(content="第一段")
        # 前端点"停止生成"时会调用 abandon，这里模拟同一时刻
        run = svc.agent_run_service.active_run(conversation_id)
        svc.agent_run_service.abandon_run(run["run_id"], "用户点停止")
        yield AIMessageChunk(content="第二段")

    svc._llm.stream.side_effect = stream

    with request_owner_scope("*"):
        events = list(svc.chat_stream(conversation_id, "帮我改简历", "agent", []))
    names = [event["event"] for event in events]

    # 没有接收方就不发 done
    assert "done" not in names
    rows = store.get_conversation_detail(conversation_id, owner_key="*")["messages"]
    # 提问保留（用户确实发过），回答不落库
    assert [item["role"] for item in rows] == ["user"]


def test_endpoint_rejects_unknown_run():
    """未知 run_id 与越权共用同一句「任务不存在」，不泄漏存在性。"""
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        "/api/v1/conversation/runs/run_nope/messages",
        json={"client_message_id": "c1", "content": "试试"},
    )
    body = resp.json()
    assert body["code"] == 404
    assert body["message"] == "任务不存在"


def test_seal_round_reuses_exhausted_shared_budget(conversation_id, monkeypatch):
    """D3：首轮、工具轮与 Steering seal 轮共享预算，到顶后不再调 Agent。"""
    svc = _build_service(None, None)
    budget = AgentBudget(max_model_calls=2, tool_timeout_s=0)
    monkeypatch.setattr(AgentBudget, "from_settings", classmethod(lambda cls: budget))
    tool = MagicMock()
    tool.name = "budget_probe"
    tool.invoke.return_value = "工具结果"
    svc.tool_dic = {"budget_probe": tool}
    initial = AIMessageChunk(
        content="",
        tool_calls=[{"id": "call_initial", "name": "budget_probe", "args": {}}],
    )
    svc._llm.stream.side_effect = lambda messages: iter([initial])
    svc._llm.invoke.side_effect = lambda messages: AIMessage(content="工具轮回答")

    round_entries = []
    original_rounds = svc._run_tool_rounds

    def capture_rounds(*args, **kwargs):
        current = kwargs["budget"]
        round_entries.append((current, current.model_calls, current.tool_calls))
        yield from original_rounds(*args, **kwargs)

    monkeypatch.setattr(svc, "_run_tool_rounds", capture_rounds)
    original_finish = svc.agent_run_service.finish_run
    injected = []

    def finish_with_steering(run_id, *args, **kwargs):
        if not injected:
            accepted = svc.agent_run_service.append_message(
                run_id, "*", "c-seal-budget", "seal 时继续处理"
            )
            assert accepted["status"] == "accepted"
            injected.append(True)
        return original_finish(run_id, *args, **kwargs)

    monkeypatch.setattr(svc.agent_run_service, "finish_run", finish_with_steering)
    with request_owner_scope("*"):
        events = list(svc.chat_stream(conversation_id, "开始", "agent", []))

    assert len(round_entries) == 2
    assert all(entry[0] is budget for entry in round_entries)
    assert [(entry[1], entry[2]) for entry in round_entries] == [(1, 0), (2, 1)]
    assert budget.model_calls == 2
    assert budget.tool_calls == 1
    tool.invoke.assert_called_once_with({})
    assert svc._llm.stream.call_count == 1
    # 首轮后已用 1 次，工具轮最终回答用第 2 次；seal 到顶后不得再 invoke。
    assert svc._llm.invoke.call_count == 1
    assert any(event["event"] == "steering_applied" for event in events)
    assert events[-1]["event"] == "done"


def test_multimodal_agent_seals_before_done(conversation_id):
    svc = _build_service(conversation_id)
    svc._prepare_chat = lambda *a: ("agent", "图片", ["a.png"], [], "", [], "图片")
    svc._invoke_multimodal = lambda *a: "图片描述"
    with request_owner_scope("*"):
        events = list(svc.chat_stream(conversation_id, "图片", "agent", ["a.png"]))
    run_id = events[0]["data"]["run_id"]
    assert events[-1]["event"] == "done"
    assert svc.agent_run_service.get_run(run_id, "*")["status"] == "completed"
    assert _roles(svc.conversation_store_service, conversation_id)[-1] == ("assistant", "图片描述")
