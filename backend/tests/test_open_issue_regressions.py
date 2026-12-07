"""Real compatible-client streaming, unmodified lifespan diagnostics, and DOCX delivery."""

from __future__ import annotations

import io
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage
from sqlalchemy import create_engine, select
from sqlalchemy.orm import scoped_session, sessionmaker

from app.core import embedding_usage, llm_usage
from app.core.config import settings
from app.core.exceptions import register_exception_handlers
from app.core.llm_factory import CompatibleFallbackChatModel
from app.core.model_scope import request_conversation_scope
from app.core.ownership import get_owner_key, request_owner_scope
from app.core.perf_trace import trace_scope
from app.repositories.embedding_usage_repository import EmbeddingUsage
from app.repositories.llm_usage_repository import LlmUsage
from app.repositories.mysql_base import Base, DatabaseManager
from app.utils import ResourceUtils


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'regression.db').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = scoped_session(sessionmaker(bind=engine, expire_on_commit=False))
    monkeypatch.setattr(DatabaseManager, "_session_factory", factory)
    monkeypatch.setattr(DatabaseManager, "ensure_tables", classmethod(lambda cls: None))
    monkeypatch.setattr(settings, "llm_usage_log", True)
    monkeypatch.setattr(settings, "embedding_usage_sink", "")
    monkeypatch.setattr(settings, "resources_root", str(tmp_path / "resources"))
    monkeypatch.setattr(llm_usage, "_consecutive_failures", 0)
    monkeypatch.setattr(llm_usage, "_disabled_until", 0.0)
    embedding_usage._reset_breaker_for_tests()
    ResourceUtils.init(settings.resources_root)
    yield engine
    factory.remove()
    engine.dispose()


def _rows(engine, model):
    with sessionmaker(bind=engine)() as session:
        return list(session.execute(select(model).order_by(model.id)).scalars())


def _compatible_client():
    # Exercise ChatOpenAI.stream + bind_tools, not a replacement parent _stream.
    def respond(request):
        chunks = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "short"}}]},
            {"choices": [{"index": 0, "delta": {"content": " answer"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}},
        ]
        body = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)

    return CompatibleFallbackChatModel(
        model="qwen3.8-flash", api_key="test-disabled", base_url="http://model.test/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(respond)),
        streaming=True, max_retries=0, fallback_models=[],
    )


def test_compatible_stream_is_accounted_before_consumer_releases_iterator(isolated_db):
    client = _compatible_client().bind_tools([
        {"type": "function", "function": {"name": "noop", "parameters": {"type": "object"}}}
    ])
    with request_owner_scope("v_original"), trace_scope("chat_stream") as trace:
        stream = client.stream([HumanMessage(content="short answer")])
        try:
            assert next(stream).content == "short"
            # A callback/wrapper may retain the iterator after the HTTP client disconnects.
            # Accounting must already exist, without relying on eventual close/GC.
            rows = _rows(isolated_db, LlmUsage)
            assert len(rows) == 1
            assert (rows[0].owner_key, rows[0].trace_id) == ("v_original", trace.trace_id)
        finally:
            stream.close()
    assert len(_rows(isolated_db, LlmUsage)) == 1


def test_complete_compatible_stream_updates_one_row_with_vendor_usage(isolated_db):
    with request_owner_scope("v_original"), trace_scope("chat_stream"):
        chunks = list(_compatible_client().stream([HumanMessage(content="short answer")]))
    assert "".join(c.content for c in chunks) == "short answer"
    rows = _rows(isolated_db, LlmUsage)
    assert len(rows) == 1
    assert (rows[0].in_tokens, rows[0].out_tokens, rows[0].error) == (7, 2, None)


def test_request_owner_settles_retained_stream_before_gc(isolated_db, monkeypatch):
    from app.core.stream_lifecycle import stream_lifecycle_scope

    with request_owner_scope("v_original"), trace_scope("chat_stream") as trace:
        with stream_lifecycle_scope() as lifecycle:
            stream = _compatible_client().stream([HumanMessage(content="short answer")])
            next(stream)
            lifecycle.finish("ClientDisconnected")
            row = _rows(isolated_db, LlmUsage)[0]
            assert row.error == "ClientDisconnected" and row.trace_id == trace.trace_id

    def forbidden_finalizer_io(*args, **kwargs):
        raise AssertionError("late GC must not acquire a DB Session")

    monkeypatch.setattr(DatabaseManager, "get_owned_session", forbidden_finalizer_io)
    stream.close()
    assert len(_rows(isolated_db, LlmUsage)) == 1


def test_late_missing_usage_does_not_erase_known_vendor_tokens(isolated_db):
    usage_id = llm_usage.start_usage(model="qwen3.8-flash")
    llm_usage.record_usage(
        model="qwen3.8-flash", duration_ms=2, usage_id=usage_id,
        in_tokens=7, out_tokens=2,
    )
    llm_usage.record_usage(
        model="qwen3.8-flash", duration_ms=3, usage_id=usage_id,
        error="ClientDisconnected",
    )
    rows = _rows(isolated_db, LlmUsage)
    assert len(rows) == 1
    assert (rows[0].in_tokens, rows[0].out_tokens) == (7, 2)


def test_usage_arriving_during_disconnect_keeps_original_context(isolated_db, monkeypatch):
    from app.core import llm_factory
    from app.core.stream_lifecycle import stream_lifecycle_scope

    cleanup_started, release_cleanup = Event(), Event()
    original_record = llm_factory._record_llm

    def paused_cleanup(*args, **kwargs):
        if kwargs.get("error") == "ClientDisconnected":
            cleanup_started.set()
            assert release_cleanup.wait(5), "cleanup was not released"
        return original_record(*args, **kwargs)

    monkeypatch.setattr(llm_factory, "_record_llm", paused_cleanup)
    with request_owner_scope("v_original"), trace_scope("chat_stream") as original_trace:
        with stream_lifecycle_scope() as lifecycle, ThreadPoolExecutor(max_workers=1) as pool:
            stream = _compatible_client().stream([HumanMessage(content="short answer")])
            next(stream)
            cleanup = pool.submit(lifecycle.finish, "ClientDisconnected")
            try:
                assert cleanup_started.wait(5), "cleanup did not start"
                # A worker can still deliver vendor usage while the HTTP owner settles.
                with request_owner_scope("v_unrelated"), trace_scope("chat_stream"):
                    list(stream)
            finally:
                release_cleanup.set()
                cleanup.result(timeout=5)
                stream.close()
    rows = _rows(isolated_db, LlmUsage)
    assert len(rows) == 1
    assert (rows[0].owner_key, rows[0].trace_id) == ("v_original", original_trace.trace_id)
    assert (rows[0].in_tokens, rows[0].out_tokens, rows[0].error) == (
        7, 2, "ClientDisconnected",
    )


@pytest.mark.parametrize("fresh_instance", range(3))
def test_unmodified_lifespan_persists_both_diagnostic_calls(
    isolated_db, monkeypatch, fresh_instance
):
    import dashscope
    from app import main
    from app.api import auth
    from app.services import builtin_knowledge_service, document_index_service

    calls = []

    def embedding(**kwargs):
        calls.append("embedding")
        return SimpleNamespace(
            status_code=200,
            output={"embeddings": [{"text_index": 0, "embedding": [0.1, 0.2]}]},
            usage={"total_tokens": 0},
        )

    def multimodal(**kwargs):
        calls.append("multimodal")
        return SimpleNamespace(status_code=200, usage={"input_tokens": 9, "output_tokens": 25})

    monkeypatch.setattr(settings, "dashscope_api_key", "test-disabled")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-disabled")
    monkeypatch.setattr(dashscope.TextEmbedding, "call", embedding)
    monkeypatch.setattr(dashscope.MultiModalConversation, "call", multimodal)
    monkeypatch.setattr(auth, "ensure_initial_admin", lambda: None)
    monkeypatch.setattr(main, "configure_perf_logging", lambda: None)
    monkeypatch.setattr(document_index_service, "cleanup_stale_tmp_indexes", lambda: 0)
    monkeypatch.setattr(
        builtin_knowledge_service.BuiltinKnowledgeService, "index_status",
        lambda self: {"synced": True},
    )
    # Do not replace check_all: both SDK call counters and committed rows are required.
    with TestClient(main.app):
        assert main.app.state.keys_ok is True
        assert calls == ["embedding", "multimodal"]
        llm = _rows(isolated_db, LlmUsage)
        emb = _rows(isolated_db, EmbeddingUsage)
        assert len(llm) == len(emb) == 1
        assert (llm[0].in_tokens, llm[0].out_tokens, llm[0].purpose, llm[0].trace_id) == (
            9, 25, "background", "",
        )
        assert (emb[0].tokens, emb[0].text_type) == (0, "query")


def test_chinese_word_request_produces_registered_downloadable_artifact(isolated_db):
    from app.api import conversations
    from app.services.conversation_store_service import ConversationStoreService
    from app.services.generated_file_service import lookup_generated_file
    from app.tools.word_document import WordDocumentTool

    conversation_id = ConversationStoreService().create_conversation(
        title="synthetic", owner_key="v_author",
    )["conversation_id"]
    with request_conversation_scope(conversation_id):
        result = WordDocumentTool().invoke({
            "file_name": "张测试-后端开发工程师-简历.docx",
            "title": "合成简历", "content": "只有FastAPI和MySQL，样本37条。",
        })
    artifact = json.loads(result)["artifact"]
    assert lookup_generated_file(artifact["name"]) == conversation_id

    app = FastAPI()
    app.include_router(conversations.router)
    register_exception_handlers(app)
    app.dependency_overrides[get_owner_key] = lambda: "v_author"
    with TestClient(app) as client:
        response = client.get(artifact["url"])
        assert response.status_code == 200
        assert response.headers["content-disposition"].startswith("attachment;")
        assert response.headers["x-content-type-options"] == "nosniff"
        assert len(response.content) == artifact["size"]
        text = "\n".join(p.text for p in Document(io.BytesIO(response.content)).paragraphs)
        assert "合成简历" in text and "样本37条" in text
        app.dependency_overrides[get_owner_key] = lambda: "v_other"
        denied = client.get(artifact["url"]).json()
        missing = client.get("/api/v1/conversation/file/missing.docx").json()
        assert denied == missing
        assert denied["code"] == 404


def test_word_requests_cannot_overwrite_another_conversations_artifact(isolated_db):
    from app.tools.word_document import WordDocumentTool

    tool = WordDocumentTool()
    first = json.loads(tool.invoke({"file_name": "same.docx", "title": "A", "content": "A"}))
    second = json.loads(tool.invoke({"file_name": "same.docx", "title": "B", "content": "B"}))
    assert first["artifact"]["name"] != second["artifact"]["name"]
