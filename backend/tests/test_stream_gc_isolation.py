"""R3：未结束流在无关请求线程 GC 时的 Session 所有权回归。

使用真实 ConversationChatService.chat_stream 与 FallbackChatModel._stream，
只把供应商父类换成受控分片。请求 A 的生成器形成引用环，最后引用在线程 B
释放；B 已持有另一请求的活跃事务。弱引用回调和工厂计量探针共同证明实际
finalization 发生在 B，而不是仅证明 gc.collect() 被调用。
"""

from __future__ import annotations

import gc
import threading
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import MagicMock

import pytest
from langchain_community.chat_models.tongyi import ChatTongyi
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import scoped_session, sessionmaker

from app.core import llm_factory
from app.core.llm_factory import FallbackChatModel
from app.core.ownership import current_owner_key, request_owner_scope
from app.core.perf_trace import current_trace, trace_scope
from app.repositories import (
    AgentRun,
    AgentRunRepository,
    ConversationMessage,
    DatabaseManager,
    MessageRepository,
)
from app.repositories.mysql_base import Base
from app.services.agent_run_service import AgentRunService
from app.services.conversation_chat_service import ConversationChatService
from app.services.conversation_store_service import ConversationStoreService


@pytest.fixture()
def db(monkeypatch, tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'stream_gc_isolation.db'}",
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
    yield engine, factory
    factory.remove()
    engine.dispose()


def _chunk(text: str) -> ChatGenerationChunk:
    return ChatGenerationChunk(message=AIMessageChunk(content=text))


def _build_service(monkeypatch, owner_key: str):
    store = ConversationStoreService()
    conversation_id = store.create_conversation(owner_key=owner_key)["conversation_id"]
    run_service = AgentRunService()
    service = ConversationChatService(
        conversation_store_service=store,
        document_index_service=MagicMock(),
        agent_run_service=run_service,
    )
    service._STEERING_POLL_INTERVAL = 0
    service._prepare_chat = lambda *args, **kwargs: (
        "agent",
        "受控断流问题",
        [],
        [],
        "",
        [],
        "受控断流问题",
    )
    service._ensure_initialized = lambda: None
    service._apply_profile = lambda messages, _conversation_id: messages
    service.agent_prompt = MagicMock()
    service.agent_prompt.invoke.return_value.to_messages.return_value = []
    llm = FallbackChatModel(
        model="qwen-plus", temperature=0.1, max_retries=0, fallback_models=[]
    )
    service._get_agent_llm = lambda: llm
    service._get_qa_llm = lambda: llm
    return service, run_service, conversation_id


def _patch_provider(monkeypatch, texts=("A-1", "A-2")):
    def fake_stream(self, messages, stop=None, run_manager=None, **kwargs):
        for value in texts:
            yield _chunk(value)

    monkeypatch.setattr(ChatTongyi, "_stream", fake_stream)


def _run_status(engine, run_id: str) -> str:
    session = sessionmaker(bind=engine, future=True)()
    try:
        return session.execute(
            select(AgentRun.status).where(AgentRun.run_id == run_id)
        ).scalar_one()
    finally:
        session.close()


@pytest.mark.parametrize("commit_victim", [True, False], ids=["victim-commit", "victim-rollback"])
def test_gc_finalization_does_not_touch_victim_request_transaction(
    db, monkeypatch, commit_victim
):
    engine, factory = db
    _patch_provider(monkeypatch)
    service, run_service, conversation_a = _build_service(monkeypatch, "v_request_a")
    conversation_b = ConversationStoreService().create_conversation(owner_key="v_request_b")[
        "conversation_id"
    ]

    abandon_calls = []
    factory_finalizations = []
    original_abandon = run_service.abandon_run
    original_record = llm_factory._record_llm

    def abandon_spy(run_id, reason=""):
        abandon_calls.append((run_id, threading.get_ident()))
        return original_abandon(run_id, reason)

    def record_spy(*args, **kwargs):
        trace = current_trace()
        factory_finalizations.append(
            (threading.get_ident(), current_owner_key(), trace.trace_id if trace else "")
        )
        return original_record(*args, **kwargs)

    monkeypatch.setattr(run_service, "abandon_run", abandon_spy)
    monkeypatch.setattr(llm_factory, "_record_llm", record_spy)

    with request_owner_scope("v_request_a"), trace_scope(
        "chat_stream", conversation_id=conversation_a, mode="agent"
    ) as trace_a:
        stream = service.chat_stream(conversation_a, "受控断流问题", "agent", [])
        meta = next(stream)
        delta = next(stream)
        run_a = meta["data"]["run_id"]
        assert delta == {"event": "delta", "data": {"text": "A-1"}}
        trace_a_id = trace_a.trace_id

    # chat_stream 的 first 字典同时被内层 _stream_first_round 引用，形成真实生产
    # 生成器环。弱引用不延长生命周期；anchor 是唯一的外部强引用。
    stream.gi_yieldfrom.gi_frame.f_locals["first"]["_gc_cycle"] = stream
    finalized_in = []
    stream_ref = weakref.ref(stream, lambda _ref: finalized_in.append(threading.get_ident()))
    anchor = [stream]
    del stream

    sentinel_id = f"msg_b_{uuid.uuid4().hex}"
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        def victim_request():
            thread_b = threading.get_ident()
            run_b = run_service.start_run(conversation_b, "v_request_b")["run_id"]
            victim = DatabaseManager.get_session()
            victim.begin()
            sentinel = ConversationMessage(
                message_id=sentinel_id,
                conversation_id=conversation_b,
                role="user",
                content="B-UNCOMMITTED-SENTINEL",
                created_at=datetime.now(),
            )
            # 活跃事务中尚未 flush 的哨兵不会向 SQLite 其他连接加写锁；旧代码仍会因
            # with session.begin() 重入并 finally close 而确定性破坏 B。
            victim.add(sentinel)
            assert victim.in_transaction()
            try:
                with request_owner_scope("v_request_b"), trace_scope(
                    "chat_stream", conversation_id=conversation_b, mode="agent"
                ):
                    anchor.clear()
                    gc.collect()
                    assert finalized_in == [thread_b], "A 的 Service 生成器未在 B 回收"
                    assert any(call[0] == run_a and call[1] == thread_b for call in abandon_calls)
                    assert any(call[0] == thread_b for call in factory_finalizations), (
                        "A 的 Factory 子生成器未在 B 执行 finally"
                    )

                assert victim.in_transaction(), "A 的 GC 收尾关闭/回滚了 B 的事务"
                assert sentinel in victim, "A 的 GC 收尾清空了 B 的 identity map"
                victim.flush()
                rows = MessageRepository().list_by_conversation_id(victim, conversation_b)
                assert sentinel in rows, "B 在 GC 后无法继续 ORM 取行"
                b_run = AgentRunRepository().get_by_run_id(victim, run_b)
                assert b_run.status == "running", "A 的收尾改写了 B 的 run"

                if commit_victim:
                    victim.commit()
                else:
                    victim.rollback()

                # 同一 AnyIO worker 后续请求必须还能建立自己的 Session 并执行 SQL。
                DatabaseManager.remove_session()
                fresh = DatabaseManager.get_session()
                try:
                    assert fresh.execute(text("SELECT 1")).scalar_one() == 1
                finally:
                    DatabaseManager.remove_session()
                return thread_b, run_b
            finally:
                DatabaseManager.remove_session()

        with ThreadPoolExecutor(max_workers=1) as pool:
            thread_b, run_b = pool.submit(victim_request).result(timeout=10)
    finally:
        anchor.clear()
        if gc_was_enabled:
            gc.enable()
        gc.collect()

    assert stream_ref() is None
    assert _run_status(engine, run_a) == "failed", "A 自己的断流 run 必须进入 failed"
    assert _run_status(engine, run_b) == "running", "A 不得改变 B 的 run 终态"

    check = sessionmaker(bind=engine, future=True)()
    try:
        persisted_sentinel = check.execute(
            select(ConversationMessage).where(ConversationMessage.message_id == sentinel_id)
        ).scalar_one_or_none()
        assert (persisted_sentinel is not None) is commit_victim
        assistant_a = check.execute(
            select(ConversationMessage).where(
                ConversationMessage.conversation_id == conversation_a,
                ConversationMessage.role == "assistant",
            )
        ).scalars().all()
        assert assistant_a == [], "断流 A 不得晚到写入助手消息"
    finally:
        check.close()

    # 本阶段只证明 Factory finally 的执行线程；原始 owner/trace 的持久归属属于 T2。
    assert trace_a_id
    assert factory_finalizations[-1][0] == thread_b


def test_direct_service_close_owns_fallback_finalization(db, monkeypatch):
    engine, _factory = db
    _patch_provider(monkeypatch)
    service, _run_service, conversation_id = _build_service(monkeypatch, "v_direct_close")

    with request_owner_scope("v_direct_close"):
        stream = service.chat_stream(conversation_id, "受控断流问题", "agent", [])
        run_id = next(stream)["data"]["run_id"]
        assert next(stream)["event"] == "delta"
        stream.close()

    assert _run_status(engine, run_id) == "failed"


def test_direct_service_normal_completion_seals_before_done(db, monkeypatch):
    engine, _factory = db
    _patch_provider(monkeypatch)
    service, _run_service, conversation_id = _build_service(monkeypatch, "v_normal_done")

    with request_owner_scope("v_normal_done"):
        events = list(service.chat_stream(conversation_id, "受控断流问题", "agent", []))

    names = [event["event"] for event in events]
    run_id = events[0]["data"]["run_id"]
    assert names == ["meta", "delta", "delta", "done"]
    assert events[-1]["data"]["answer"] == "A-1A-2"
    assert _run_status(engine, run_id) == "completed"
