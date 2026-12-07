"""R2：SSE 同步生成器与线程本地 Session 的确定性清理回归。"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import scoped_session, sessionmaker

from app.api import conversations
from app.api.conversations import _next_or_none, conversation_chat_stream
from app.core import embedding_usage, llm_usage
from app.core.config import settings
from app.core.embedding_usage import record_embedding_usage
from app.core.llm_usage import record_usage
from app.repositories.mysql_base import Base, DatabaseManager
from app.services.agent_run_service import AgentRunService
from app.services.conversation_chat_service import ConversationChatService
from app.services.conversation_store_service import ConversationStoreService


@pytest.fixture()
def db(monkeypatch):
    """只替换 session factory，仍执行 DatabaseManager 的真实 get/remove 逻辑。"""
    name = f"r2_stream_cleanup_{uuid.uuid4().hex}"
    engine = create_engine(
        f"sqlite:///file:{name}?mode=memory&cache=shared&uri=true",
        future=True,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = scoped_session(
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    )
    monkeypatch.setattr(DatabaseManager, "_session_factory", factory)
    monkeypatch.setattr(DatabaseManager, "ensure_tables", classmethod(lambda cls: None))
    yield factory
    try:
        factory.remove()
    except Exception:
        # 修复前用例会故意留下失效连接；清理测试环境不能掩盖业务断言。
        factory.registry.clear()
    engine.dispose()


def _invalidate_connection(session) -> None:
    """模拟失效连接导致 Session.close 抛错，且错误不能被后续 close 自愈。"""
    session.execute(text("SELECT 1"))

    def broken_close():
        raise RuntimeError("simulated invalid connection")

    session.close = broken_close


def _read_one() -> int:
    session = DatabaseManager.get_session()
    try:
        return int(session.execute(text("SELECT 1")).scalar_one())
    finally:
        session.close()


def test_next_removes_owned_session_in_actual_worker_thread(db):
    """正常 yield 后也要清 worker registry；session.close 不等于 scoped remove。"""

    def stream():
        session = DatabaseManager.get_session()
        session.execute(text("SELECT 1"))
        session.close()
        yield {"event": "meta"}

    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(_next_or_none, stream()).result() == {"event": "meta"}
        assert pool.submit(db.registry.has).result() is False


def test_next_cleans_invalid_owned_session_before_worker_reuse(db):
    """旧清理留下失效 Session 时，同一 worker 的后续读取会失败。"""

    def broken_stream():
        session = DatabaseManager.get_session()
        try:
            _invalidate_connection(session)
            raise RuntimeError("simulated stream failure")
        finally:
            session.close()
        yield {"event": "unreachable"}  # pragma: no cover

    with ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(Exception):
            pool.submit(_next_or_none, broken_stream()).result()
        assert pool.submit(_read_one).result() == 1


def test_next_preserves_borrowed_active_transaction(db):
    """执行单元入口已有活跃事务时，清理不得 rollback/remove 调用方事务。"""

    def unit():
        session = DatabaseManager.get_session()
        session.execute(text("SELECT 1"))

        def stream():
            yield {"event": "meta"}

        assert _next_or_none(stream()) == {"event": "meta"}
        assert DatabaseManager.get_session() is session
        assert session.in_transaction()
        session.rollback()
        session.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(unit).result(timeout=5)


@pytest.mark.asyncio
async def test_api_stream_close_runs_real_abandon_and_cleans_event_loop_session(
    db, monkeypatch
):
    """只消费 meta 就关闭，真实 API finally 会 abandon；收尾线程也必须清理。"""
    store = ConversationStoreService()
    conversation_id = store.create_conversation(owner_key="*")["conversation_id"]
    DatabaseManager.remove_session()
    service = ConversationChatService(
        conversation_store_service=store,
        document_index_service=MagicMock(),
        agent_run_service=AgentRunService(),
    )
    # 在真实 generator 的首个 meta 之后停止，不进入模型调用。
    monkeypatch.setattr(conversations, "get_conversation_chat_service", lambda: service)
    monkeypatch.setattr(conversations, "check_chat_quota", lambda **kwargs: None)
    payload = SimpleNamespace(
        conversation_id=conversation_id,
        query="测试停止",
        image_urls=[],
        skill="",
        skill_option="",
        mode="agent",
        model=None,
    )

    response = conversation_chat_stream(payload, role="user", owner_key="*")
    body = response.body_iterator
    first = await body.__anext__()
    assert "event: meta" in first
    await body.aclose()

    assert db.registry.has() is False
    # registry 清理之外，再从真实库确认运行已按既有 abandon 契约进入 failed。
    session = DatabaseManager.get_session()
    try:
        from app.repositories.agent_run_repository import AgentRun

        statuses = list(session.execute(select(AgentRun.status)).scalars())
        assert statuses == ["failed"]
    finally:
        DatabaseManager.remove_session()


def test_llm_usage_owned_failure_removes_invalid_session(db, monkeypatch):
    monkeypatch.setattr(settings, "llm_usage_log", True)
    llm_usage._consecutive_failures = 0
    llm_usage._disabled_until = 0.0

    def poison_write(self, session, **kwargs):
        _invalidate_connection(session)
        raise RuntimeError("local usage write failed")

    monkeypatch.setattr(
        "app.repositories.llm_usage_repository.LlmUsageRepository.create",
        poison_write,
    )
    record_usage(model="qwen-test", duration_ms=1.0, in_tokens=1, out_tokens=1)

    assert db.registry.has() is False
    assert _read_one() == 1
    DatabaseManager.remove_session()


def test_llm_usage_borrowed_failure_preserves_caller_transaction(db, monkeypatch):
    monkeypatch.setattr(settings, "llm_usage_log", True)
    session = DatabaseManager.get_session()
    session.execute(text("SELECT 1"))

    def fail_write(self, session, **kwargs):
        raise RuntimeError("local usage write failed")

    monkeypatch.setattr(
        "app.repositories.llm_usage_repository.LlmUsageRepository.create",
        fail_write,
    )
    record_usage(model="qwen-test", duration_ms=1.0)

    assert DatabaseManager.get_session() is session
    assert session.in_transaction()
    assert session.execute(text("SELECT 1")).scalar_one() == 1
    session.rollback()
    DatabaseManager.remove_session()


def test_embedding_usage_owned_failure_removes_invalid_session(db, monkeypatch):
    monkeypatch.setattr(settings, "llm_usage_log", True)
    monkeypatch.setattr(embedding_usage, "_sink_path", lambda: None)
    embedding_usage._reset_breaker_for_tests()

    def poison_write(self, session, **kwargs):
        _invalidate_connection(session)
        raise RuntimeError("local embedding usage write failed")

    monkeypatch.setattr(
        "app.repositories.embedding_usage_repository.EmbeddingUsageRepository.create",
        poison_write,
    )
    record_embedding_usage(
        model="text-embedding-v3",
        text_type="document",
        texts_count=1,
        tokens=1,
        duration_ms=1.0,
    )

    assert db.registry.has() is False
    assert _read_one() == 1
    DatabaseManager.remove_session()
