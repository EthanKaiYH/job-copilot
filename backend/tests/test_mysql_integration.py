"""真实 MySQL 集成测试（`-m mysql`）。

SQLite 内存库测不出来的三类行为在这里验证：
1. `DatabaseManager._ensure_columns` 对旧表补列补索引（MySQL DDL）；
2. `SELECT ... FOR UPDATE` 行锁的并发互斥（SQLite 会整库串行写，掩盖锁语义）；
3. utf8mb4 中文与 emoji 的四字节往返。

连接目标默认是 `deploy/docker-compose.dev.yml` 起的 127.0.0.1:3307 测试库；
端口不可达时整个模块跳过——没起容器的机器上默认 `pytest` 仍然全绿。
"""

from __future__ import annotations

import os
import socket
import threading

import pytest
from sqlalchemy import inspect, text

from _db_guard import assert_local_db
from app.core.config import settings
from app.repositories.mysql_base import DatabaseManager

pytestmark = pytest.mark.mysql

_TEST_HOST = os.environ.get("TEST_MYSQL_HOST", "127.0.0.1")
_TEST_PORT = int(os.environ.get("TEST_MYSQL_PORT", "3307"))
_TEST_USER = os.environ.get("TEST_MYSQL_USER", "jc_test")
_TEST_PASSWORD = os.environ.get("TEST_MYSQL_PASSWORD", "jc_test_only")
_TEST_DATABASE = os.environ.get("TEST_MYSQL_DATABASE", "job_copilot_test")


@pytest.fixture(scope="module", autouse=True)
def _mysql_test_env():
    """探测测试库端口并把 settings/DatabaseManager 指向它；不可达则整模块跳过。"""
    try:
        with socket.create_connection((_TEST_HOST, _TEST_PORT), timeout=1):
            pass
    except OSError:
        pytest.skip(
            f"测试 MySQL 不可达（{_TEST_HOST}:{_TEST_PORT}）——"
            "docker compose -p jc-dev-mysql -f deploy/docker-compose.dev.yml up -d --wait",
            allow_module_level=True,
        )

    # 双保险：即使有人用 ALLOW_REMOTE_DB_TESTS 放行了 conftest 护栏，
    # 集成测试的目标库也必须回环地址。
    assert_local_db(_TEST_HOST)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(settings, "mysql_host", _TEST_HOST)
    monkeypatch.setattr(settings, "mysql_port", _TEST_PORT)
    monkeypatch.setattr(settings, "mysql_user", _TEST_USER)
    monkeypatch.setattr(settings, "mysql_password", _TEST_PASSWORD)
    monkeypatch.setattr(settings, "mysql_database", _TEST_DATABASE)

    # mysql_base 按配置指纹重建引擎：清掉旧指纹让下一次 get_session 走新配置。
    # 原值保存回来，避免污染同进程里后续的其他测试。
    saved = {
        name: getattr(DatabaseManager, name)
        for name in ("_engine", "_session_factory", "_config_fingerprint", "_tables_ready")
    }
    for name in saved:
        setattr(DatabaseManager, name, None)
    DatabaseManager._tables_ready = False
    test_engine = None
    try:
        DatabaseManager._ensure_engine()
        test_engine = DatabaseManager._engine
        yield
    finally:
        if test_engine is not None:
            test_engine.dispose()
        for name, value in saved.items():
            setattr(DatabaseManager, name, value)
        monkeypatch.undo()


@pytest.fixture(autouse=True)
def _fresh_test_db():
    """每个用例前清空测试库（只动表，权限最小）。

    防误删总闸：库名不以 _test 结尾就拒绝执行。
    """
    database = settings.mysql_database
    if not database.endswith("_test"):
        pytest.fail(f"拒绝清库：目标库 {database} 不是 *_test 测试库")
    engine = DatabaseManager._engine
    if engine is None:
        DatabaseManager._ensure_engine()
        engine = DatabaseManager._engine
    tables = inspect(engine).get_table_names()
    if tables:
        with engine.begin() as connection:
            for table in reversed(tables):
                connection.execute(text(f"DROP TABLE IF EXISTS `{table}`"))
    # 清完表必须重置就绪标记，否则 ensure_tables 不会重建 schema
    DatabaseManager._tables_ready = False
    yield


# ---------------------------------------------------------------------------
# 1. 旧表补列补索引
# ---------------------------------------------------------------------------


def test_ensure_columns_patches_old_conversations_table():
    """没有迁移框架的世界里，_ensure_columns 是旧表升级的唯一通道。

    造一张缺 pinned_at / owner_key 的 conversations 旧表（列定义对照
    Conversation 模型），ensure_tables 后两列和 idx_conversations_owner 必须补齐。
    """
    engine = DatabaseManager._engine
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE conversations ("
                " id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,"
                " conversation_id VARCHAR(64) NOT NULL UNIQUE,"
                " title VARCHAR(255) NOT NULL,"
                " mode VARCHAR(32) NOT NULL,"
                " message_count INT NOT NULL,"
                " last_message_preview VARCHAR(500) NOT NULL,"
                " context_summary TEXT NOT NULL,"
                " summarized_until_id INT NOT NULL,"
                " created_at DATETIME NOT NULL,"
                " updated_at DATETIME NOT NULL"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
            )
        )

    DatabaseManager.ensure_tables()

    inspector = inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("conversations")}
    assert "pinned_at" in columns
    assert "owner_key" in columns
    indexes = {index["name"] for index in inspector.get_indexes("conversations")}
    assert "idx_conversations_owner" in indexes


def test_ensure_columns_patches_old_knowledge_entries_table():
    """旧版 knowledge_entries 缺 version/updated_at/updated_by 三列时补齐（ISSUE-03b）。

    列定义对照 KnowledgeEntry 模型；旧行不迁移数据——补的列带默认值
    （version=1、updated_by=''），已有条目从 version=1 起算。
    """
    engine = DatabaseManager._engine
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE knowledge_entries ("
                " id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,"
                " entry_id VARCHAR(64) NOT NULL UNIQUE,"
                " title VARCHAR(255) NOT NULL,"
                " category VARCHAR(32) NOT NULL,"
                " content TEXT NOT NULL,"
                " source VARCHAR(16) NOT NULL,"
                " status VARCHAR(16) NOT NULL,"
                " review_reason TEXT NOT NULL,"
                " created_at DATETIME NOT NULL"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
            )
        )

    DatabaseManager.ensure_tables()

    inspector = inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("knowledge_entries")}
    assert "version" in columns
    assert "updated_at" in columns
    assert "updated_by" in columns


# ---------------------------------------------------------------------------
# 1b. 恢复演练：种子导入 → 导出 → 清空 → 导入 → 导出（ISSUE-16b）
# ---------------------------------------------------------------------------


def test_kb_restore_drill_roundtrip(tmp_path, monkeypatch):
    """备份→清库→恢复后，两次导出的 sha256 必须一致（exported_at 不参与哈希）。

    走真实脚本函数（seed_builtin_knowledge / kb_export / kb_import），
    验证的是 JSONL + manifest + plan_import(preserve_identity) 的完整链路，
    而不是服务层方法的孤立调用。
    """
    import hashlib
    import json

    from app.repositories.knowledge_entry_repository import KnowledgeEntry
    from app.services.builtin_knowledge_service import BuiltinKnowledgeService
    from scripts.kb_export import write_export
    from scripts.kb_import import load_jsonl_with_manifest, main as import_main
    from scripts.seed_builtin_knowledge import seed_knowledge

    # 演练验证数据往返（JSONL+manifest+判定逻辑），embedding 重建不在范围：
    # 打桩成 no-op，否则 --apply 末尾的 rebuild_index 会真调 DashScope
    monkeypatch.setattr(BuiltinKnowledgeService, "rebuild_index", lambda self: {"chunk_count": 0})

    # 1. 种子导入（幂等，空库 → 23 条种子）
    seeded = seed_knowledge(apply=True)
    assert seeded["added"] > 0

    # 2. 导出 JSONL + manifest
    backup_path = tmp_path / "drill_backup.jsonl"
    manifest = write_export(BuiltinKnowledgeService().export_entries("approved")["entries"], backup_path)
    assert manifest["count"] == seeded["total"]

    # 3. 清空 knowledge_entries
    engine = DatabaseManager._engine
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM knowledge_entries"))

    # 4. 导入：先 dry-run（校验 manifest），再 apply
    # 快照目录指到 tmp_path：--apply 会自动导出导入前快照，不能污染仓库工作区
    assert import_main([str(backup_path)]) == 0  # dry-run 校验通过，不落库
    assert import_main([str(backup_path), "--apply", "--snapshot-dir", str(tmp_path / "snapshots")]) == 0

    # 5. 再次导出，sha256 与备份 manifest 一致（除 exported_at 外内容全同）
    entries_after = load_jsonl_with_manifest(backup_path)
    after_manifest = write_export(
        BuiltinKnowledgeService().export_entries("approved")["entries"],
        tmp_path / "drill_after.jsonl",
    )
    canonical = json.dumps(entries_after, sort_keys=True, ensure_ascii=False)
    assert after_manifest["sha256"] == manifest["sha256"]
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == manifest["sha256"]

    # 恢复后的行保留身份字段：source=seed 是常量抑制的基石
    session = DatabaseManager.get_session()
    try:
        seed_rows = session.query(KnowledgeEntry).filter(KnowledgeEntry.source == "seed").count()
    finally:
        DatabaseManager.remove_session()
    assert seed_rows == manifest["count"]


# ---------------------------------------------------------------------------
# 2. FOR UPDATE 行锁并发互斥
# ---------------------------------------------------------------------------


def test_start_run_is_mutually_exclusive_under_concurrency():
    """两个线程同时 start_run：恰好一个成功，另一个 AgentRunActive。

    语义靠 conversations 行锁串行化"查活跃任务 → 建任务"的读-改-写；
    SQLite 单测会整库串行写，掩盖不了也测不出这里真正的锁行为。
    """
    from app.services.agent_run_service import AgentRunActive, AgentRunService
    from app.services.conversation_store_service import ConversationStoreService

    store = ConversationStoreService()
    conversation_id = store.create_conversation(owner_key="*")["conversation_id"]

    service = AgentRunService()
    results: list[dict] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait()
        try:
            results.append(service.start_run(conversation_id, "*"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 1, f"应恰好一个成功，实际 {len(results)} 个：{results}"
    assert len(errors) == 1
    assert isinstance(errors[0], AgentRunActive)


# ---------------------------------------------------------------------------
# 3. utf8mb4 往返
# ---------------------------------------------------------------------------


def test_utf8mb4_roundtrip():
    """中文 + emoji（四字节）写进去读出来必须一字不差。"""
    from app.services.conversation_store_service import ConversationStoreService

    store = ConversationStoreService()
    conversation_id = store.create_conversation(owner_key="*")["conversation_id"]

    content = "你好，帮我改简历 👋 目标岗位：后端工程师 🚀✅"
    store.begin_turn(conversation_id, content, "agent")

    detail = store.get_conversation_detail(conversation_id, owner_key="*")
    assert detail["messages"][0]["content"] == content


# ---------------------------------------------------------------------------
# 4. embedding 计量表（新增表必须能由 ensure_tables 建出来）
# ---------------------------------------------------------------------------


def test_embedding_usage_table_created_and_roundtrip(monkeypatch):
    """`embedding_usage` 是后加的表：只靠 create_all，验证建表 + 落行 + 汇总。

    这条要真库：SQLite 下 `create_all` 也能建表，但字符集/索引行为不同，
    而这张表要跟现网一样按 utf8mb4 存中文 purpose。
    """
    from datetime import datetime

    from app.core import embedding_usage
    from app.core.config import settings
    from app.repositories.embedding_usage_repository import (
        EmbeddingUsage,
        EmbeddingUsageRepository,
    )

    DatabaseManager.ensure_tables()
    tables = inspect(DatabaseManager._engine).get_table_names()
    assert "embedding_usage" in tables

    # 单测夹具默认关掉计量；这一条要显式打开，并且不能走 sink。
    monkeypatch.setattr(settings, "llm_usage_log", True)
    monkeypatch.setattr(settings, "embedding_usage_sink", "")
    embedding_usage._reset_breaker_for_tests()

    embedding_usage.record_embedding_usage(
        model="text-embedding-v3",
        text_type="document",
        texts_count=7,
        tokens=321,
        duration_ms=88.8,
    )
    embedding_usage.record_embedding_usage(
        model="text-embedding-v3",
        text_type="document",
        texts_count=2,
        tokens=None,
        duration_ms=5.0,
        error="HTTP 500",
    )

    session = DatabaseManager.get_session()
    try:
        rows = session.query(EmbeddingUsage).order_by(EmbeddingUsage.id.asc()).all()
        assert len(rows) == 2
        assert rows[0].tokens == 321 and rows[0].texts_count == 7
        # 失败行 tokens 必须是 NULL：填 0 就成了"确认没有消耗"的假事实
        assert rows[1].tokens is None and rows[1].error == "HTTP 500"
        # 汇总口径：NULL 按 0 计入，不抛错
        total = EmbeddingUsageRepository().sum_tokens_since(
            session, datetime(2000, 1, 1)
        )
        assert total == 321
    finally:
        DatabaseManager.remove_session()


# ---------------------------------------------------------------------------
# 5. R3：跨线程 finalization 的独立 Session / 计量事务边界
# ---------------------------------------------------------------------------


def _mysql_usage_rows(model):
    from sqlalchemy import select
    from sqlalchemy.orm import sessionmaker

    session = sessionmaker(bind=DatabaseManager._engine, future=True)()
    try:
        return list(session.execute(select(model).order_by(model.id)).scalars())
    finally:
        session.close()


def _mysql_sentinel_exists(message_id: str) -> bool:
    from sqlalchemy import select
    from sqlalchemy.orm import sessionmaker

    from app.repositories import ConversationMessage

    session = sessionmaker(bind=DatabaseManager._engine, future=True)()
    try:
        return session.execute(
            select(ConversationMessage.message_id).where(
                ConversationMessage.message_id == message_id
            )
        ).scalar_one_or_none() is not None
    finally:
        session.close()


def test_abandon_run_in_mysql_preserves_victim_orm_transaction():
    """P0 的 MySQL 证据：A 收尾独立写 run，B 的活事务与 ORM 取行不被 close。"""
    import threading
    import uuid
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime

    from app.repositories import AgentRun, ConversationMessage, MessageRepository
    from app.services.agent_run_service import AgentRunService
    from app.services.conversation_store_service import ConversationStoreService
    from sqlalchemy import select

    store = ConversationStoreService()
    conversation_a = store.create_conversation(owner_key="v_mysql_a")["conversation_id"]
    conversation_b = store.create_conversation(owner_key="v_mysql_b")["conversation_id"]
    run_service = AgentRunService()
    run_a = run_service.start_run(conversation_a, "v_mysql_a")["run_id"]
    run_b = run_service.start_run(conversation_b, "v_mysql_b")["run_id"]
    sentinel = ConversationMessage(
        message_id=f"msg_mysql_b_{uuid.uuid4().hex}",
        conversation_id=conversation_b,
        role="user",
        content="MYSQL-B-UNCOMMITTED",
        created_at=datetime.now(),
    )

    def victim_request():
        thread_b = threading.get_ident()
        victim = DatabaseManager.get_session()
        victim.begin()
        victim.add(sentinel)
        victim.flush()  # MySQL 下真实未提交写；A 使用另一连接写 agent_runs。
        try:
            run_service.abandon_run(run_a, "R3 MySQL late finalization")
            assert victim.in_transaction()
            assert sentinel in victim
            rows = MessageRepository().list_by_conversation_id(victim, conversation_b)
            assert sentinel in rows, "A 收尾后 B 的 ORM identity map/取行失效"
            victim.rollback()

            DatabaseManager.remove_session()
            fresh = DatabaseManager.get_session()
            try:
                assert fresh.execute(text("SELECT 1")).scalar_one() == 1
            finally:
                DatabaseManager.remove_session()
            return thread_b
        finally:
            DatabaseManager.remove_session()

    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(victim_request).result(timeout=10) > 0

    session = DatabaseManager.get_session()
    try:
        statuses = dict(
            session.execute(
                select(AgentRun.run_id, AgentRun.status).where(
                    AgentRun.run_id.in_([run_a, run_b])
                )
            ).all()
        )
    finally:
        DatabaseManager.remove_session()
    assert statuses == {run_a: "failed", run_b: "running"}
    assert not _mysql_sentinel_exists(sentinel.message_id)


@pytest.mark.parametrize("commit_victim", [True, False], ids=["victim-commit", "victim-rollback"])
def test_stream_gc_usage_in_mysql_is_independent_and_keeps_original_attribution(
    monkeypatch, commit_victim
):
    """P1 的 MySQL 证据：独立连接提前持久化，B rollback 不丢 A 的调用行。"""
    import gc
    import threading
    import uuid
    import weakref
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime

    from langchain_community.chat_models.tongyi import ChatTongyi
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    from app.core import llm_usage
    from app.core.llm_factory import FallbackChatModel
    from app.core.ownership import request_owner_scope
    from app.core.perf_trace import trace_scope
    from app.repositories import ConversationMessage, MessageRepository
    from app.repositories.llm_usage_repository import LlmUsage

    monkeypatch.setattr(settings, "llm_usage_log", True)
    llm_usage._consecutive_failures = 0
    llm_usage._disabled_until = 0.0
    provider_calls = []

    def fake_stream(self, messages, stop=None, run_manager=None, **kwargs):
        provider_calls.append(self.model_name)
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content="A-1",
                usage_metadata={"input_tokens": 11, "output_tokens": 4, "total_tokens": 15},
            )
        )
        yield ChatGenerationChunk(message=AIMessageChunk(content="A-2"))

    monkeypatch.setattr(ChatTongyi, "_stream", fake_stream)
    llm = FallbackChatModel(
        model="qwen-plus", temperature=0.1, max_retries=0, fallback_models=[]
    )
    messages = []
    with request_owner_scope("v_mysql_a"), trace_scope(
        "chat_stream", conversation_id="conv_mysql_a", mode="agent"
    ) as trace_a:
        stream = llm._stream(messages)
        next(stream)
        trace_a_id = trace_a.trace_id

    messages.append(stream)
    finalized_in = []
    stream_ref = weakref.ref(stream, lambda _ref: finalized_in.append(threading.get_ident()))
    anchor = [stream]
    del stream, messages
    sentinel = ConversationMessage(
        message_id=f"msg_mysql_b_{uuid.uuid4().hex}",
        conversation_id="conv_mysql_b",
        role="user",
        content="MYSQL-B-UNCOMMITTED",
        created_at=datetime.now(),
    )
    trace_b = None
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        def victim_request():
            nonlocal trace_b
            thread_b = threading.get_ident()
            factory = DatabaseManager._session_factory
            victim = DatabaseManager.get_session()
            victim.begin()
            victim.add(sentinel)
            victim.flush()
            try:
                with request_owner_scope("v_mysql_b"), trace_scope(
                    "chat_stream", conversation_id="conv_mysql_b", mode="agent"
                ) as trace_b:
                    anchor.clear()
                    gc.collect()
                    assert finalized_in == [thread_b]
                    assert victim.in_transaction()
                    assert factory.registry.has() and factory() is victim
                    rows = MessageRepository().list_by_conversation_id(
                        victim, "conv_mysql_b"
                    )
                    assert sentinel in rows
                    visible_before = len(_mysql_usage_rows(LlmUsage))
                    sentinel_visible_before = _mysql_sentinel_exists(sentinel.message_id)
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
    rows = _mysql_usage_rows(LlmUsage)
    assert visible_before == 1, "计量没有在 B 的 commit/rollback 决定前独立持久化"
    assert not sentinel_visible_before, "计量提前提交了 B 的业务哨兵"
    assert len(rows) == 1
    row = rows[0]
    assert (row.owner_key, row.trace_id, row.model, row.purpose) == (
        "v_mysql_a",
        trace_a_id,
        "qwen-plus",
        "chat_stream",
    )
    assert (row.in_tokens, row.out_tokens, row.error) == (11, 4, "GeneratorExit")
    assert trace_a.llm_summary()[0] == 1
    assert trace_b.llm_summary()[0] == 0
    assert _mysql_sentinel_exists(sentinel.message_id) is commit_victim


def test_owned_session_without_caller_leaves_no_scoped_registry_entry():
    """无外层 Session 时，辅助入口只创建并清理自己的模板，不留线程注册项。"""
    factory = DatabaseManager._session_factory
    DatabaseManager.remove_session()
    owned = DatabaseManager.get_owned_session()
    try:
        assert owned is not None
        assert owned.execute(text("SELECT 1")).scalar_one() == 1
        assert not factory.registry.has()
    finally:
        owned.close()
    assert not factory.registry.has()


def test_concurrent_finish_saves_exactly_one_answer():
    from concurrent.futures import ThreadPoolExecutor

    from app.services.agent_run_service import AgentRunService
    from app.services.conversation_store_service import ConversationStoreService

    store = ConversationStoreService()
    cid = store.create_conversation(owner_key="*")["conversation_id"]
    service = AgentRunService()
    run_id = service.start_run(cid, "*")["run_id"]
    store.begin_turn(cid, "问题", "agent")
    barrier = threading.Barrier(2)

    def finish(answer):
        barrier.wait(timeout=5)
        return service.finish_run(run_id, answer=answer, mode="agent")["status"]

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(finish, ["甲", "乙"])) == ["completed", "completed"]
    detail = store.get_conversation_detail(cid, owner_key="*")
    assert detail["message_count"] == 2
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
    assert detail["messages"][-1]["content"] in {"甲", "乙"}


def test_mysql_login_migration_and_device_logout():
    from fastapi.testclient import TestClient
    from app.main import app
    from app.core.ownership import USER_COOKIE_NAME
    from app.services.agent_run_service import AgentRunService

    with_user = TestClient(app)
    another = TestClient(app)
    try:
        cid = with_user.post("/api/v1/conversation/create", json={}).json()["data"]["conversation_id"]
        credentials = {"username": "mysql_user", "password": "demo-mysql-only"}
        account = with_user.post("/api/v1/user/register", json=credentials).json()["data"]
        assert another.post("/api/v1/user/login", json=credentials).json()["data"] == account
        assert with_user.cookies[USER_COOKIE_NAME] != another.cookies[USER_COOKIE_NAME]
        assert another.get("/api/v1/conversation/detail", params={"conversation_id": cid}).json()["code"] == "success"
        service = AgentRunService()
        run_id = service.start_run(cid, account["owner_key"])["run_id"]
        assert with_user.post("/api/v1/user/logout").json()["code"] == "success"
        stop = f"/api/v1/conversation/runs/{run_id}/abandon"
        assert with_user.post(stop).json()["code"] == 404
        assert another.post(stop).json()["data"]["status"] == "failed"
    finally:
        with_user.close()
        another.close()
