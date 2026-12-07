"""上下文与输入长度预算测试（ISSUE-04）。

三层预算各一组用例：
- `_format_context`：用户文档优先、KB 用剩余预算、截断标记、0=不限与旧实现逐字符等价；
- query 长度：两个 chat 端点超限回 400 信封、恰好等于上限放行、0=不限；
- 工具结果回灌截断：超限保留头尾，artifact 解析仍用原始内容（两条循环都验证）。

端到端用例的夹具（SQLite 内存库 + LLM mock）按 test_e2e_api.py 同款写法复制。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

from app.core import perf_trace as pt
from app.core.config import settings
from app.repositories.mysql_base import Base, DatabaseManager
from app.services.agent_budget import AgentBudget
from app.services.conversation_chat_service import (
    ConversationChatService,
    _clip_tool_result,
)
from app.services.document_index_service import DocumentIndexService

# ---------------------------------------------------------------------------
# 端到端夹具（与 test_e2e_api.py 同款）：SQLite 内存库 + LLM mock
# ---------------------------------------------------------------------------

_TEST_DB_URL = "sqlite:///file:context_budget_test?mode=memory&cache=shared&uri=true"


@pytest.fixture(scope="module")
def sqlite_engine():
    engine = create_engine(_TEST_DB_URL, future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def _patch_db(sqlite_engine):
    factory = scoped_session(
        sessionmaker(bind=sqlite_engine, autoflush=False, autocommit=False, expire_on_commit=False)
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
def _clear_db(sqlite_engine, _patch_db):
    with sqlite_engine.connect() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
        conn.commit()
    yield


@pytest.fixture(autouse=True)
def _mock_all_llm(_patch_db):
    """memory 模式 chat 只需要 QA LLM；工厂类三个入口都要拦（导入顺序无关）。"""
    from app.main import app  # noqa: F401  先真实导入，再打补丁（顺序脆弱点，见 e2e 注释）

    mock_tongyi = MagicMock()
    mock_tongyi.invoke.return_value = SimpleNamespace(content="这是一段模拟的回答内容。")
    patches = [
        patch("langchain_community.chat_models.ChatTongyi", return_value=mock_tongyi),
        patch("app.core.llm_factory.FallbackChatModel", return_value=mock_tongyi),
        patch("app.core.llm_factory.CompatibleFallbackChatModel", return_value=mock_tongyi),
        patch(
            "app.services.context_compression_service.ContextCompressionService._get_llm",
            return_value=mock_tongyi,
        ),
        patch(
            "app.services.context_verification_service.ContextVerificationService.generate_verification_report",
            return_value={
                "verification": {"risk_level": "low", "issues": []},
                "cited_answer": "这是一段模拟的回答内容。",
            },
        ),
    ]
    for item in patches:
        item.start()
    yield
    for item in patches:
        item.stop()


@pytest.fixture()
def client(_patch_db):
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app, raise_server_exceptions=False)


def _create_conversation(client, mode="memory"):
    resp = client.post("/api/v1/conversation/create", json={"title": "预算测试", "mode": mode})
    body = resp.json()
    assert body["code"] == "success"
    return body["data"]


# ---------------------------------------------------------------------------
# query 长度预算（API 层）
# ---------------------------------------------------------------------------


class TestQueryLengthBudget:
    def test_oversized_query_rejected_on_chat(self, client, monkeypatch):
        monkeypatch.setattr(settings, "chat_query_max_chars", 50)
        conv = _create_conversation(client)
        resp = client.post("/api/v1/conversation/chat", json={
            "conversation_id": conv["conversation_id"], "query": "a" * 51, "mode": "memory",
        })
        body = resp.json()
        assert body["code"] == 400
        assert "长度上限" in body["message"]

    def test_query_at_limit_passes_on_chat(self, client, monkeypatch):
        monkeypatch.setattr(settings, "chat_query_max_chars", 50)
        conv = _create_conversation(client)
        resp = client.post("/api/v1/conversation/chat", json={
            "conversation_id": conv["conversation_id"], "query": "a" * 50, "mode": "memory",
        })
        assert resp.json()["code"] == "success"

    def test_oversized_query_rejected_on_stream(self, client, monkeypatch):
        monkeypatch.setattr(settings, "chat_query_max_chars", 50)
        conv = _create_conversation(client)
        resp = client.post("/api/v1/conversation/chat/stream", json={
            "conversation_id": conv["conversation_id"], "query": "a" * 51, "mode": "memory",
        })
        body = resp.json()
        assert body["code"] == 400
        assert "长度上限" in body["message"]

    def test_query_at_limit_passes_on_stream(self, client, monkeypatch):
        monkeypatch.setattr(settings, "chat_query_max_chars", 50)
        conv = _create_conversation(client)
        resp = client.post("/api/v1/conversation/chat/stream", json={
            "conversation_id": conv["conversation_id"], "query": "a" * 50, "mode": "memory",
        })
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert "event: done" in resp.text

    def test_zero_limit_means_unlimited(self, client, monkeypatch):
        monkeypatch.setattr(settings, "chat_query_max_chars", 0)
        conv = _create_conversation(client)
        resp = client.post("/api/v1/conversation/chat", json={
            "conversation_id": conv["conversation_id"], "query": "a" * 100_000, "mode": "memory",
        })
        assert resp.json()["code"] == "success"


# ---------------------------------------------------------------------------
# 检索上下文预算（_format_context）
# ---------------------------------------------------------------------------


def _doc(content, source=None, name="a.txt"):
    metadata = {"original_name": name}
    if source:
        metadata["source"] = source
    return Document(page_content=content, metadata=metadata)


class TestFormatContextBudget:
    def _service(self):
        return DocumentIndexService(builtin_knowledge_service=None)

    def test_user_docs_take_priority_over_kb(self):
        service = self._service()
        docs = [
            _doc("U" * 6000, name="简历.txt"),
            _doc("U" * 6000, name="经历.txt"),
            _doc("K" * 4000, source=service._BUILTIN_KB_SOURCE, name="KB一"),
            _doc("K" * 4000, source=service._BUILTIN_KB_SOURCE, name="KB二"),
        ]
        context = service._format_context(docs, max_chars=8000)
        # 用户文档优先：第一篇完整保留，第二篇用剩余预算截断
        assert context.count("U") == 8000
        assert "…（已截断）" in context
        # KB 全部被挤出：没有 KB 分区
        assert "K" * 100 not in context
        assert "内置知识库参考" not in context
        # 上限 + 分区头部固定开销容差
        assert len(context) <= 8000 + 400

    def test_kb_gets_remaining_budget(self):
        service = self._service()
        docs = [
            _doc("U" * 3000, name="简历.txt"),
            _doc("K" * 4000, source=service._BUILTIN_KB_SOURCE, name="条目一"),
            _doc("K" * 4000, source=service._BUILTIN_KB_SOURCE, name="条目二"),
        ]
        context = service._format_context(docs, max_chars=8000)
        # 用户 3000 → 剩 5000：KB一 完整，KB二 截断到 1000
        assert context.count("K") == 5000
        assert "…（已截断）" in context
        # 标题只列实际纳入的条目
        assert "条目：条目一、条目二" in context

    def test_zero_budget_matches_legacy_formatting(self):
        """0 = 不限：输出与旧实现逐字符一致（手写旧格式串对照）。"""
        service = self._service()
        kb_source = service._BUILTIN_KB_SOURCE
        user = [_doc("用户内容一", name="简历.txt"), _doc("用户内容二", name="经历.txt")]
        kb = [_doc("知识条目一", source=kb_source, name="KB一"), _doc("知识条目二", source=kb_source, name="KB二")]
        docs = user + kb

        context = service._format_context(docs, max_chars=0)
        expected = (
            "===== 用户上传的文档（事实来源，可直接引用）=====\n"
            "用户内容一\n\n用户内容二\n\n"
            "===== 内置知识库参考（通用方法论，不是用户的真实经历）=====\n"
            "条目：KB一、KB二\n"
            "这些内容只能用于解释方法、给建议或补充背景知识；"
            "严禁把其中的项目、公司、数字、技术栈当作用户的经历引用或写进简历。\n"
            "知识条目一\n\n知识条目二"
        )
        assert context == expected

    def test_default_limit_comes_from_settings(self, monkeypatch):
        monkeypatch.setattr(settings, "rag_context_max_chars", 100)
        context = self._service()._format_context([_doc("U" * 500)])
        assert len(context) <= 100 + 200
        assert "…（已截断）" in context

    def test_truncated_flag_recorded_in_trace(self, monkeypatch):
        monkeypatch.setattr(settings, "rag_context_max_chars", 100)
        with pt.trace_scope("chat") as trace:
            self._service()._format_context([_doc("U" * 500)])
        assert trace.attrs["context_truncated"] is True

    def test_no_truncation_flag_when_under_budget(self):
        with pt.trace_scope("chat") as trace:
            self._service()._format_context([_doc("短内容")])
        assert "context_truncated" not in trace.attrs


# ---------------------------------------------------------------------------
# 工具结果回灌预算（_clip_tool_result + 两条循环）
# ---------------------------------------------------------------------------


class TestClipToolResult:
    def test_long_result_keeps_head_and_tail(self):
        content = "A" * 30000 + "B" * 30000
        clipped = _clip_tool_result(content)
        assert len(clipped) < len(content)
        assert clipped.startswith("A")
        assert clipped.endswith("B")
        assert "已省略" in clipped

    def test_within_limit_and_non_string_pass_through(self):
        assert _clip_tool_result("短内容") == "短内容"
        obj = {"k": 1}
        assert _clip_tool_result(obj) is obj

    def test_zero_limit_disables_clipping(self, monkeypatch):
        monkeypatch.setattr(settings, "tool_result_max_chars", 0)
        content = "x" * 50000
        assert _clip_tool_result(content) == content

    def test_default_limit_respected(self, monkeypatch):
        monkeypatch.setattr(settings, "tool_result_max_chars", 100)
        assert len(_clip_tool_result("y" * 500)) <= 100 + 40


class TestToolResultClipInLoop:
    """回灌截断要保住两条语义：artifact 用原始内容解析；ToolMessage 里是被截断的版本。"""

    def _make_service(self, tool_result_content):
        svc = ConversationChatService(
            conversation_store_service=MagicMock(), document_index_service=MagicMock()
        )
        svc._ensure_initialized = lambda: None
        tool = MagicMock()
        tool.name = "big_tool"
        tool.invoke.return_value = tool_result_content
        svc.tool_dic = {"big_tool": tool}
        llm = MagicMock()
        llm.invoke.side_effect = [
            AIMessage(content="", tool_calls=[{"name": "big_tool", "args": {}, "id": "t1"}]),
            AIMessage(content="完成"),
        ]
        svc._get_agent_llm = lambda: llm
        svc._get_qa_llm = lambda: llm
        return svc

    def _run(self, svc, streaming):
        messages = [HumanMessage(content="q")]
        if streaming:
            result: dict = {}
            list(svc._run_tool_rounds(messages, result, "q", None, budget=AgentBudget()))
            return result, messages
        answer, files, warnings = svc._invoke_agent(messages, "q", budget=AgentBudget())
        return {"answer": answer, "files": files, "warnings": warnings}, messages

    @pytest.mark.parametrize("streaming", [False, True])
    def test_artifact_parsed_from_original_and_message_clipped(self, monkeypatch, streaming):
        monkeypatch.setattr(settings, "tool_result_max_chars", 100)
        # 长字段放在 artifact 旁边：原始 content 整体仍是可解析 JSON，
        # _collect_artifact 用原始内容就能拿到文件
        payload = json.dumps(
            {
                "artifact": {"name": "resume.html", "url": "/f/resume.html", "size": 10, "format": "html"},
                "padding": "P" * 5000,
            },
            ensure_ascii=False,
        )
        content = payload
        svc = self._make_service(content)
        result, messages = self._run(svc, streaming)

        # artifact 用原始内容解析，文件产物不因截断丢失
        assert result["files"] and result["files"][0]["name"] == "resume.html"
        assert result["answer"] == "完成"
        tool_messages = [m for m in messages if isinstance(m, ToolMessage)]
        assert len(tool_messages) == 1
        # 回灌的 ToolMessage 是截断后的版本
        assert len(tool_messages[0].content) < len(content)
        assert "已省略" in tool_messages[0].content
