"""ISSUE-10（10a）：种子入库、索引同步自检与 /knowledge/status 增强。

覆盖：_all_corpus 按内容去重；种子脚本幂等 + dry-run + 线上库护栏；
index_status 三种状态；/knowledge/status 新增字段；lifespan 自检不抛异常。
"""

from __future__ import annotations

from app.services.index_integrity import save_trusted_index
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from langchain_community.vectorstores import FAISS
from langchain_core.embeddings import Embeddings
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

import app.repositories  # noqa: F401  确保所有模型注册到 Base
from app.core.config import settings
from app.repositories.knowledge_entry_repository import KnowledgeEntry, KnowledgeEntryRepository
from app.repositories.mysql_base import Base, DatabaseManager
from app.services.builtin_knowledge_service import BUILTIN_KNOWLEDGE, BuiltinKnowledgeService


class DeterministicFakeEmbeddings(Embeddings):
    """确定性假向量，让 FAISS 单测不依赖 DashScope 网络。"""

    @staticmethod
    def _embed(text: str) -> list[float]:
        seed = sum(ord(char) for char in text) or 1
        return [float((seed * (index + 1)) % 17) for index in range(8)]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


@pytest.fixture(scope="module")
def _patch_db():
    engine = create_engine(
        "sqlite:///file:kb_lifecycle_test?mode=memory&cache=shared&uri=true",
        future=True,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = scoped_session(
        sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    )
    original = {name: DatabaseManager.__dict__.get(name) for name in
                ("get_session", "ensure_tables", "remove_session")}

    @classmethod
    def _get(cls):
        return factory()

    @classmethod
    def _ensure(cls):
        pass

    @classmethod
    def _remove(cls):
        factory.remove()

    DatabaseManager.get_session = _get
    DatabaseManager.ensure_tables = _ensure
    DatabaseManager.remove_session = _remove
    yield
    factory.remove()
    for name, impl in original.items():
        setattr(DatabaseManager, name, impl)


@pytest.fixture
def _clean_entries(_patch_db):
    yield
    session = DatabaseManager.get_session()
    try:
        # begin 必须先于查询：查询会自动开启事务，之后再 begin 会报错
        with session.begin():
            for row in session.query(KnowledgeEntry).all():
                session.delete(row)
    finally:
        DatabaseManager.remove_session()


def _insert_entry(entry_id: str, content: str, title: str = "数据库行") -> None:
    session = DatabaseManager.get_session()
    try:
        with session.begin():
            KnowledgeEntryRepository.create(
                session,
                entry_id=entry_id,
                title=title,
                category="database",
                content=content,
                source="user",
                status="approved",
                review_reason="测试插入",
                created_at=datetime.now(),
            )
    finally:
        DatabaseManager.remove_session()


def _count_entries() -> int:
    session = DatabaseManager.get_session()
    try:
        return session.query(KnowledgeEntry).count()
    finally:
        DatabaseManager.remove_session()


# ---------------------------------------------------------------------------
# _all_corpus 内容去重（无条件生效）
# ---------------------------------------------------------------------------
def test_all_corpus_dedups_db_rows_matching_constants(_patch_db, _clean_entries):
    builtin = BUILTIN_KNOWLEDGE[0]
    # 与常量同内容、不同标题的 DB 行：应被去重，不重复计入
    _insert_entry("ke_dup_1", builtin["content"], title="重复条目")
    # 内容不同的 DB 行：正常计入
    _insert_entry("ke_new_1", "这是一条全新的独特内容，不在常量里", title="新增条目")

    corpus = BuiltinKnowledgeService()._all_corpus()

    assert len(corpus) == len(BUILTIN_KNOWLEDGE) + 1
    # 保留的是常量条目（先到者），DB 重复行被丢弃
    contents = [item["content"] for item in corpus]
    assert contents.count(builtin["content"].strip()) == 1
    assert "这是一条全新的独特内容，不在常量里" in contents


# ---------------------------------------------------------------------------
# 种子脚本：dry-run / 幂等 / 护栏
# ---------------------------------------------------------------------------
def test_seed_script_dry_run_writes_nothing(_patch_db, _clean_entries):
    from scripts.seed_builtin_knowledge import seed_knowledge

    result = seed_knowledge(apply=False)

    assert result["applied"] is False
    assert result["total"] == len(BUILTIN_KNOWLEDGE)
    assert result["added"] == len(BUILTIN_KNOWLEDGE)
    assert result["skipped"] == 0
    assert _count_entries() == 0  # dry-run 不落库


def test_seed_script_apply_is_idempotent(_patch_db, _clean_entries):
    from scripts.seed_builtin_knowledge import seed_knowledge

    first = seed_knowledge(apply=True)
    assert first["added"] == len(BUILTIN_KNOWLEDGE)
    assert _count_entries() == len(BUILTIN_KNOWLEDGE)

    second = seed_knowledge(apply=True)
    assert second["added"] == 0
    assert second["skipped"] == len(BUILTIN_KNOWLEDGE)
    assert _count_entries() == len(BUILTIN_KNOWLEDGE)  # 幂等：条目数不变

    session = DatabaseManager.get_session()
    try:
        row = session.query(KnowledgeEntry).first()
    finally:
        DatabaseManager.remove_session()
    assert row.entry_id.startswith("ke_seed_")
    assert row.source == "seed"
    assert row.status == "approved"
    assert row.review_reason == "内置种子条目"


def test_seed_script_guard_rejects_apply_without_ack(_patch_db):
    from scripts.seed_builtin_knowledge import main

    assert main(["--apply"]) == 2  # 未带 --i-know-this-is-a-local-db


def test_seed_script_guard_rejects_non_loopback(_patch_db, monkeypatch):
    from scripts.seed_builtin_knowledge import main

    monkeypatch.setattr(settings, "mysql_host", "10.0.0.5")
    assert main(["--apply", "--i-know-this-is-a-local-db"]) == 2  # 非回环地址


# ---------------------------------------------------------------------------
# index_status：无索引 / 已同步 / 不同步
# ---------------------------------------------------------------------------
def _corpus_of(n: int) -> list[dict]:
    return [{"title": f"条目{i}", "category": "c", "content": f"内容{i}的正文"} for i in range(n)]


def _make_service_with_index(tmp_path, indexed: int):
    index_dir = tmp_path / f"kb_index_{indexed}"
    texts = [f"标题：条目{i}\n分类：c\n\n内容{i}的正文" for i in range(indexed)]
    save_trusted_index(FAISS.from_texts(texts, DeterministicFakeEmbeddings()), str(index_dir))
    service = BuiltinKnowledgeService()
    service._get_index_dir = lambda: str(index_dir)
    service._ensure_embeddings = lambda: DeterministicFakeEmbeddings()
    return service


def test_index_status_without_index(tmp_path):
    service = BuiltinKnowledgeService()
    service._get_index_dir = lambda: str(tmp_path / "missing")
    service._all_corpus = lambda: _corpus_of(2)

    status = service.index_status()

    assert status == {"index_exists": False, "indexed_count": None,
                      "corpus_count": 2, "synced": False}


def test_index_status_synced(tmp_path):
    service = _make_service_with_index(tmp_path, indexed=2)
    service._all_corpus = lambda: _corpus_of(2)

    status = service.index_status()

    assert status["index_exists"] is True
    assert status["indexed_count"] == 2
    assert status["synced"] is True


def test_index_status_out_of_sync(tmp_path):
    service = _make_service_with_index(tmp_path, indexed=2)
    service._all_corpus = lambda: _corpus_of(3)  # 语料比索引多一条

    status = service.index_status()

    assert status["indexed_count"] == 2
    assert status["corpus_count"] == 3
    assert status["synced"] is False


# ---------------------------------------------------------------------------
# /knowledge/status 新增字段（既有字段不动）
# ---------------------------------------------------------------------------
class _FakeStatusService:
    def corpus_stats(self):
        return {"total": 25, "categories": {"python_backend": 6, "agent_rag": 6}}

    def index_status(self):
        return {"index_exists": True, "indexed_count": 25,
                "corpus_count": 25, "synced": True}


def test_knowledge_status_endpoint_appends_new_fields(monkeypatch):
    from app.main import app

    monkeypatch.setattr(
        "app.api.knowledge.get_builtin_knowledge_service", lambda: _FakeStatusService()
    )
    client = TestClient(app, raise_server_exceptions=False)

    body = client.get("/api/v1/knowledge/status").json()

    assert body["code"] == "success"
    data = body["data"]
    # 既有字段仍在（index_exists 由文件系统推导，值随环境变化，只断言存在）
    assert "index_exists" in data
    assert data["total_documents"] == 25
    assert "categories" in data
    # 新增字段来自 index_status
    assert data["indexed_count"] == 25
    assert data["index_synced"] is True


# ---------------------------------------------------------------------------
# lifespan 自检：不抛异常；kb_auto_rebuild=true 时后台重建
# ---------------------------------------------------------------------------
class _FakeLifespanKB:
    def __init__(self):
        self.checked = 0
        self.rebuilt = threading.Event()

    def index_status(self):
        self.checked += 1
        return {"index_exists": False, "indexed_count": None,
                "corpus_count": 23, "synced": False}

    def rebuild_index(self):
        self.rebuilt.set()
        return {"chunk_count": 23}


@pytest.fixture
def _patch_lifespan_externals(monkeypatch):
    """lifespan 里除了被测的 KB 自检，其余外呼（Key 检测/Agent 收尾）全部打桩。"""
    monkeypatch.setattr(
        "app.main.check_all",
        lambda: SimpleNamespace(all_passed=True, results=[]),
    )
    from app.services.agent_run_service import AgentRunService
    monkeypatch.setattr(AgentRunService, "fail_orphaned_runs", lambda self: 0)
    # lifespan 会调 ResourceUtils.init(settings.resources_root) 把资源目录改回真实路径，
    # 覆盖 conftest 的 session 级隔离目录，污染后续测试——monkeypatch 记录当前值，测完恢复
    from app.utils import ResourceUtils
    monkeypatch.setattr(ResourceUtils, "_RESOURCE_PATH", ResourceUtils._RESOURCE_PATH)
    fake = _FakeLifespanKB()
    monkeypatch.setattr("app.core.deps.get_builtin_knowledge_service", lambda: fake)
    return fake


def test_lifespan_kb_self_check_runs_without_raising(monkeypatch, _patch_db, _patch_lifespan_externals):
    from app.main import app

    with TestClient(app, raise_server_exceptions=False):
        pass

    assert _patch_lifespan_externals.checked == 1


def test_lifespan_kb_auto_rebuild_runs_in_background(
    monkeypatch, _patch_db, _patch_lifespan_externals
):
    from app.main import app

    monkeypatch.setattr(settings, "kb_auto_rebuild", True)
    with TestClient(app, raise_server_exceptions=False):
        assert _patch_lifespan_externals.rebuilt.wait(timeout=5), "后台重建线程应已执行"

    assert _patch_lifespan_externals.checked == 1
