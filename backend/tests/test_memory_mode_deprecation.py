"""ISSUE-13（D5=映射 rag）：对外下线 mode=memory 的 API 层归一化。

锁定四件事：memory 在 API 层映射为 rag（Service 收到 rag、持久化 mode 为 rag）；
弃用标记走 X-Deprecated-Mode 响应头而不是信封 warnings（ok() 只要带 warnings
就会把 degraded 置真，前端会对正常回答弹"结果不可信"）；未知 mode 原样透传
（Service 的"未知回落 agent"规则不变，老客户端不被静默升级）；Service 层的
memory / rag 都不进入工具循环（bind_tools 路径零调用），Service 内部 memory
分支保留（跳过检索），直接调 Service 的旧用例不受影响。
"""

from __future__ import annotations

from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app.api import conversations
from app.core.ownership import get_owner_key
from app.services.conversation_chat_service import ConversationChatService

CREATE_URL = "/api/v1/conversation/create"


class _CapturingStore:
    def __init__(self):
        self.modes: list[str] = []

    def create_conversation(self, title, mode, *, owner_key):
        self.modes.append(mode)
        return {"conversation_id": "c_new", "title": title, "mode": mode}


def _client(monkeypatch, store):
    monkeypatch.setattr(conversations, "get_conversation_store_service", lambda: store)
    app = FastAPI()
    app.include_router(conversations.router)
    app.dependency_overrides[get_owner_key] = lambda: "v_test"
    return TestClient(app)


def test_create_conversation_memory_is_mapped_to_rag(monkeypatch):
    store = _CapturingStore()
    resp = _client(monkeypatch, store).post(
        CREATE_URL, json={"title": "演示", "mode": "memory"}
    )
    body = resp.json()
    assert body["code"] == "success"
    # 持久化的是归一化后的值，库里不再产生新的 mode='memory' 会话
    assert store.modes == ["rag"]
    assert body["data"]["mode"] == "rag"
    assert resp.headers["X-Deprecated-Mode"] == "memory -> rag"


def test_create_conversation_unknown_mode_passes_through(monkeypatch):
    store = _CapturingStore()
    resp = _client(monkeypatch, store).post(
        CREATE_URL, json={"title": "演示", "mode": "typo_mode"}
    )
    assert resp.json()["code"] == "success"
    assert store.modes == ["typo_mode"]  # 原样透传，Service 自己回落 agent
    assert "X-Deprecated-Mode" not in resp.headers


def test_create_conversation_agent_mode_has_no_deprecation_header(monkeypatch):
    store = _CapturingStore()
    resp = _client(monkeypatch, store).post(
        CREATE_URL, json={"title": "演示", "mode": "agent"}
    )
    assert resp.json()["code"] == "success"
    assert store.modes == ["agent"]
    assert "X-Deprecated-Mode" not in resp.headers


def _service():
    """真实 ConversationChatService + 打桩依赖（同 test_perf_trace 的做法）。"""
    svc = ConversationChatService(
        conversation_store_service=MagicMock(), document_index_service=MagicMock()
    )
    svc._ensure_initialized = lambda: None
    store = svc.conversation_store_service
    store.get_conversation_summary.return_value = ("", 0)
    store.get_messages_after.return_value = []
    store.get_conversation_detail.return_value = {"conversation_id": "c1", "messages": []}
    svc.document_index_service.get_context_with_details.return_value = {
        "context": "", "documents": []
    }
    svc.context_compression_service = MagicMock()
    svc.context_compression_service.compress_history.return_value = ([], "", 0)
    svc.context_compression_service.with_summary.side_effect = (
        lambda history, summary: list(history)
    )
    svc.qa_prompt = MagicMock()
    svc.qa_prompt.invoke.return_value.to_messages.return_value = []
    llm = MagicMock()
    llm.invoke.return_value = AIMessage(content="答案")
    # _get_agent_llm 的实现是 self._get_qa_llm().bind_tools(self.tools)：
    # 一旦某条路径进入工具循环，llm.bind_tools 就会被调用
    svc._get_qa_llm = lambda: llm
    svc.agent_run_service = MagicMock()
    svc.agent_run_service.start_run.return_value = {"run_id": "run_test"}
    svc.agent_run_service.pending_messages.return_value = []
    svc.agent_run_service.finish_run.return_value = {
        "status": "completed", "pending": [], "discarded": 0
    }
    return svc, llm


def test_memory_mode_never_enters_tool_loop():
    svc, llm = _service()
    result = svc.chat("c1", "你好吗", "memory", [])
    assert result["answer"] == "答案"
    llm.bind_tools.assert_not_called()
    # Service 内部 memory 分支保留原语义：跳过检索
    svc.document_index_service.get_context_with_details.assert_not_called()


def test_mapped_rag_mode_never_enters_tool_loop():
    svc, llm = _service()
    result = svc.chat("c1", "你好吗", "rag", [])
    assert result["answer"] == "答案"
    llm.bind_tools.assert_not_called()
    # rag 与 memory 的行为差异锚点：rag 走检索
    svc.document_index_service.get_context_with_details.assert_called()
