"""R3/T2：物理模型调用的独立事务、原始归属与幂等计量回归。"""

from __future__ import annotations

import gc
import threading
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
from langchain_community.chat_models.tongyi import ChatTongyi
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from sqlalchemy import create_engine, select
from sqlalchemy.orm import scoped_session, sessionmaker

from app.core import embedding_usage, llm_factory, llm_usage
from app.core.config import settings
from app.core.llm_factory import FallbackChatModel, _is_quota_error
from app.core.ownership import request_owner_scope
from app.core.perf_trace import trace_scope
from app.repositories import ConversationMessage, DatabaseManager
from app.repositories.embedding_usage_repository import EmbeddingUsage
from app.repositories.llm_usage_repository import LlmUsage
from app.repositories.mysql_base import Base


@pytest.fixture()
def db(monkeypatch, tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'usage_transaction_isolation.db'}",
        future=True,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = scoped_session(
        sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    )
    monkeypatch.setattr(DatabaseManager, "_engine", engine)
    monkeypatch.setattr(DatabaseManager, "_session_factory", factory)
    monkeypatch.setattr(DatabaseManager, "ensure_tables", classmethod(lambda cls: None))
    monkeypatch.setattr(settings, "llm_usage_log", True)
    monkeypatch.setattr(settings, "embedding_usage_sink", "")
    llm_usage._consecutive_failures = 0
    llm_usage._disabled_until = 0.0
    embedding_usage._reset_breaker_for_tests()
    yield engine, factory
    factory.remove()
    engine.dispose()


def _chunk(text: str, tokens: tuple[int, int] | None = None) -> ChatGenerationChunk:
    usage = None
    if tokens is not None:
        usage = {
            "input_tokens": tokens[0],
            "output_tokens": tokens[1],
            "total_tokens": tokens[0] + tokens[1],
        }
    return ChatGenerationChunk(message=AIMessageChunk(content=text, usage_metadata=usage))


def _llm() -> FallbackChatModel:
    return FallbackChatModel(
        model="qwen-plus", temperature=0.1, max_retries=0, fallback_models=[]
    )


def _sentinel() -> ConversationMessage:
    return ConversationMessage(
        message_id=f"msg_b_{uuid.uuid4().hex}",
        conversation_id="conv_victim_b",
        role="user",
        content="B-UNCOMMITTED-SENTINEL",
        created_at=datetime.now(),
    )


def _rows(engine, model):
    session = sessionmaker(bind=engine, future=True)()
    try:
        return list(session.execute(select(model).order_by(model.id)).scalars())
    finally:
        session.close()


def _sentinel_exists(engine, message_id: str) -> bool:
    session = sessionmaker(bind=engine, future=True)()
    try:
        return session.execute(
            select(ConversationMessage.message_id).where(
                ConversationMessage.message_id == message_id
            )
        ).scalar_one_or_none() is not None
    finally:
        session.close()


@pytest.mark.parametrize("commit_victim", [True, False], ids=["victim-commit", "victim-rollback"])
def test_stream_gc_usage_is_independently_committed_with_original_attribution(
    db, monkeypatch, commit_victim
):
    """A 的 Factory 在 B 活事务中 GC：计量不随 B 回滚，也不写成 B 的 owner/trace。"""
    engine, factory = db
    provider_calls = []

    def fake_stream(self, messages, stop=None, run_manager=None, **kwargs):
        provider_calls.append(self.model_name)
        yield _chunk("A-1", (11, 4))
        yield _chunk("A-2")

    monkeypatch.setattr(ChatTongyi, "_stream", fake_stream)
    llm = _llm()
    messages = []
    with request_owner_scope("v_request_a"), trace_scope(
        "chat_stream", conversation_id="conv_request_a", mode="agent"
    ) as trace_a:
        stream = llm._stream(messages)
        assert next(stream).message.usage_metadata["input_tokens"] == 11
        trace_a_id = trace_a.trace_id

    # 生产生成器 frame 与父 iterator 都持有 messages；messages 再持有生成器，
    # 因而只有 GC 能触发这条 late finalization 路径。
    messages.append(stream)
    finalized_in = []
    stream_ref = weakref.ref(stream, lambda _ref: finalized_in.append(threading.get_ident()))
    anchor = [stream]
    del stream, messages
    sentinel = _sentinel()
    sentinel_id = sentinel.message_id
    trace_b = None

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        def victim_request():
            nonlocal trace_b
            thread_b = threading.get_ident()
            victim = DatabaseManager.get_session()
            victim.begin()
            victim.add(sentinel)
            assert victim.in_transaction()
            try:
                with request_owner_scope("v_request_b"), trace_scope(
                    "chat_stream", conversation_id="conv_request_b", mode="agent"
                ) as trace_b:
                    anchor.clear()
                    gc.collect()
                    assert finalized_in == [thread_b]
                    # 计量不得关闭、提交或移除 B 的 scoped Session/事务。
                    assert victim.in_transaction()
                    assert factory.registry.has() and factory() is victim
                    visible_before = len(_rows(engine, LlmUsage))
                    sentinel_visible_before = _sentinel_exists(engine, sentinel_id)
                victim.flush()
                if commit_victim:
                    victim.commit()
                else:
                    victim.rollback()
                return visible_before, sentinel_visible_before
            finally:
                DatabaseManager.remove_session()

        with ThreadPoolExecutor(max_workers=1) as pool:
            visible_before, sentinel_visible_before = pool.submit(victim_request).result(timeout=10)
    finally:
        anchor.clear()
        if was_enabled:
            gc.enable()
        gc.collect()

    assert stream_ref() is None
    assert provider_calls == ["qwen-plus"]
    rows = _rows(engine, LlmUsage)
    actual = {
        "rows": len(rows),
        "owners": [row.owner_key for row in rows],
        "traces": [row.trace_id for row in rows],
        "models": [row.model for row in rows],
        "tokens": [(row.in_tokens, row.out_tokens) for row in rows],
        "errors": [row.error for row in rows],
        "visible_before_victim_decision": visible_before,
        "sentinel_visible_before": sentinel_visible_before,
        "trace_a_calls": trace_a.llm_summary()[0],
        "trace_b_calls": trace_b.llm_summary()[0],
        "sentinel_persisted": _sentinel_exists(engine, sentinel_id),
    }
    assert actual == {
        "rows": 1,
        "owners": ["v_request_a"],
        "traces": [trace_a_id],
        "models": ["qwen-plus"],
        "tokens": [(11, 4)],
        "errors": ["GeneratorExit"],
        "visible_before_victim_decision": 1,
        "sentinel_visible_before": False,
        "trace_a_calls": 1,
        "trace_b_calls": 0,
        "sentinel_persisted": commit_victim,
    }
    assert rows[0].purpose == "chat_stream"


@pytest.mark.parametrize("commit_victim", [True, False], ids=["victim-commit", "victim-rollback"])
def test_embedding_usage_has_the_same_independent_transaction_boundary(
    db, commit_victim
):
    engine, factory = db
    victim = DatabaseManager.get_session()
    victim.begin()
    sentinel = _sentinel()
    victim.add(sentinel)
    try:
        with request_owner_scope("v_embedding_a"), trace_scope("chat") as trace_a:
            embedding_usage.record_embedding_usage(
                model="text-embedding-v3",
                text_type="document",
                texts_count=2,
                tokens=17,
                duration_ms=3.0,
            )
        assert victim.in_transaction() and factory() is victim
        visible_before = len(_rows(engine, EmbeddingUsage))
        assert not _sentinel_exists(engine, sentinel.message_id)
        victim.flush()
        if commit_victim:
            victim.commit()
        else:
            victim.rollback()
    finally:
        DatabaseManager.remove_session()

    rows = _rows(engine, EmbeddingUsage)
    assert visible_before == 1
    assert len(rows) == 1
    assert (rows[0].owner_key, rows[0].trace_id, rows[0].tokens) == (
        "v_embedding_a",
        trace_a.trace_id,
        17,
    )
    assert _sentinel_exists(engine, sentinel.message_id) is commit_victim


@pytest.fixture()
def usage_calls(monkeypatch):
    captured = []
    monkeypatch.setattr(
        llm_factory.llm_usage,
        "record_usage",
        lambda **kwargs: captured.append(kwargs),
    )
    return captured


@pytest.mark.parametrize("with_usage", [True, False], ids=["vendor-usage", "missing-usage"])
def test_normal_stream_records_one_attempt_with_nullable_usage(monkeypatch, usage_calls, with_usage):
    provider_calls = []

    def fake_stream(self, messages, stop=None, run_manager=None, **kwargs):
        provider_calls.append(self.model_name)
        yield _chunk("ok", (7, 3) if with_usage else None)

    monkeypatch.setattr(ChatTongyi, "_stream", fake_stream)
    chunks = list(_llm()._stream([]))

    assert len(chunks) == 1 and provider_calls == ["qwen-plus"]
    assert len(usage_calls) == 1
    assert (usage_calls[0]["in_tokens"], usage_calls[0]["out_tokens"]) == (
        (7, 3) if with_usage else (None, None)
    )
    assert usage_calls[0]["error"] is None


def test_before_first_chunk_exception_records_the_sent_attempt(monkeypatch, usage_calls):
    provider_calls = []

    def fake_stream(self, messages, stop=None, run_manager=None, **kwargs):
        provider_calls.append(self.model_name)
        raise ValueError("before first chunk")
        yield  # pragma: no cover

    monkeypatch.setattr(ChatTongyi, "_stream", fake_stream)
    with pytest.raises(ValueError, match="before first chunk"):
        list(_llm()._stream([]))

    assert provider_calls == ["qwen-plus"]
    assert len(usage_calls) == 1
    assert usage_calls[0]["error"] == "ValueError"
    assert usage_calls[0]["in_tokens"] is None


def test_after_first_chunk_close_records_cancellation_once(monkeypatch, usage_calls):
    def fake_stream(self, messages, stop=None, run_manager=None, **kwargs):
        yield _chunk("partial", (5, 2))
        yield _chunk("late")

    monkeypatch.setattr(ChatTongyi, "_stream", fake_stream)
    stream = _llm()._stream([])
    next(stream)
    stream.close()
    stream.close()
    del stream
    gc.collect()

    assert len(usage_calls) == 1
    assert usage_calls[0]["error"] == "GeneratorExit"
    assert (usage_calls[0]["in_tokens"], usage_calls[0]["out_tokens"]) == (5, 2)


def test_upstream_close_error_does_not_skip_metering_or_hide_business_error(
    monkeypatch, usage_calls
):
    def fake_stream(self, messages, stop=None, run_manager=None, **kwargs):
        try:
            yield _chunk("partial", (5, 2))
            yield _chunk("late")
        finally:
            raise RuntimeError("upstream close exploded")

    monkeypatch.setattr(ChatTongyi, "_stream", fake_stream)
    stream = _llm()._stream([])
    next(stream)
    with pytest.raises(RuntimeError, match="upstream close exploded"):
        stream.close()

    assert len(usage_calls) == 1
    assert usage_calls[0]["error"] == "RuntimeError"


def test_unstarted_stream_has_no_provider_call_and_no_usage_row(monkeypatch, usage_calls):
    provider_calls = []

    def fake_stream(self, messages, stop=None, run_manager=None, **kwargs):
        provider_calls.append(self.model_name)
        yield _chunk("never")

    monkeypatch.setattr(ChatTongyi, "_stream", fake_stream)
    stream = _llm()._stream([])
    stream.close()
    del stream
    gc.collect()

    assert provider_calls == []
    assert usage_calls == []


def test_fallback_records_each_physical_attempt_exactly_once(monkeypatch, usage_calls):
    provider_calls = []

    def fake_stream(self, messages, stop=None, run_manager=None, **kwargs):
        provider_calls.append(self.model_name)
        if self.model_name == "qwen-plus":
            raise ValueError("code: Arrearage model=qwen-plus")
        yield _chunk("fallback-ok", (13, 6))

    monkeypatch.setattr(ChatTongyi, "_stream", fake_stream)
    llm = FallbackChatModel(
        model="qwen-plus",
        temperature=0.1,
        max_retries=0,
        fallback_models=["qwen-flash"],
    )
    chunks = list(llm._stream([]))

    assert len(chunks) == 1 and _is_quota_error(ValueError("Arrearage"))
    assert provider_calls == ["qwen-plus", "qwen-flash"]
    assert [(row["model"], row["fallback"], row["error"]) for row in usage_calls] == [
        ("qwen-plus", False, "ValueError"),
        ("qwen-flash", True, None),
    ]
    assert (usage_calls[1]["in_tokens"], usage_calls[1]["out_tokens"]) == (13, 6)


def test_generate_delegating_to_stream_still_records_one_usage_row(monkeypatch, usage_calls):
    def fake_stream(self, messages, stop=None, run_manager=None, **kwargs):
        yield _chunk("ok", (9, 4))

    def fake_generate(self, messages, stop=None, run_manager=None, **kwargs):
        chunks = list(self._stream(messages))
        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(content="".join(c.message.content for c in chunks))
                )
            ],
            llm_output={"token_usage": {"input_tokens": 9, "output_tokens": 4}},
        )

    monkeypatch.setattr(ChatTongyi, "_stream", fake_stream)
    monkeypatch.setattr(ChatTongyi, "_generate", fake_generate)
    result = _llm().invoke("hi")

    assert result.content == "ok"
    assert len(usage_calls) == 1
    assert (usage_calls[0]["in_tokens"], usage_calls[0]["out_tokens"]) == (9, 4)
