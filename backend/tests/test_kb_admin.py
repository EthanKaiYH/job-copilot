"""ISSUE-03b：管理员编辑/批量导入（dry-run）/导出与种子条目的编辑、软删语义。

覆盖的都是"错了会静默出事"的点：
- 种子抑制：管理员编辑/软删种子后，代码常量不能在下次语料组装时"复活"；
- 导入 dry-run 不落库、只写 new、整个批次只重建一次索引；
- 导出 sha256 与条目一致，导出→清库→导入后 corpus_stats 与导出时一致。

rebuild_index 一律打桩成计数器：真实重建会调 DashScope embedding（网络 + 密钥），
本文件只验证"何时重建、重建几次"。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

import app.repositories  # noqa: F401  确保所有模型注册到 Base
from app.repositories.knowledge_entry_repository import KnowledgeEntry, KnowledgeEntryRepository
from app.repositories.mysql_base import Base, DatabaseManager
from app.services.builtin_knowledge_service import (
    BUILTIN_KNOWLEDGE,
    BuiltinKnowledgeService,
    seed_entry_id,
)


@pytest.fixture(scope="module")
def _patch_db():
    engine = create_engine(
        "sqlite:///file:kb_admin_test?mode=memory&cache=shared&uri=true",
        future=True,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = scoped_session(
        sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    )
    original = {
        name: DatabaseManager.__dict__.get(name)
        for name in ("get_session", "ensure_tables", "remove_session")
    }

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
        with session.begin():
            for row in session.query(KnowledgeEntry).all():
                session.delete(row)
    finally:
        DatabaseManager.remove_session()


@pytest.fixture
def _rebuild_counter(monkeypatch):
    """把 rebuild_index 打桩成计数器（对象级），返回 [service, 调用次数列表]。"""
    calls: list[int] = []
    service = BuiltinKnowledgeService()
    monkeypatch.setattr(service, "rebuild_index", lambda: calls.append(1) or {"chunk_count": 0})
    return service, calls


def _get_row(entry_id: str) -> KnowledgeEntry | None:
    session = DatabaseManager.get_session()
    try:
        return KnowledgeEntryRepository.get_by_entry_id(session, entry_id)
    finally:
        DatabaseManager.remove_session()


def _seed_all() -> None:
    from scripts.seed_builtin_knowledge import seed_knowledge

    result = seed_knowledge(apply=True)
    assert result["added"] == len(BUILTIN_KNOWLEDGE)


# ---------------------------------------------------------------------------
# seed_entry_id：种子脚本与语料抑制的唯一实现
# ---------------------------------------------------------------------------
def test_seed_entry_id_matches_seed_script_row(_patch_db, _clean_entries):
    from scripts.seed_builtin_knowledge import build_seed_entries

    builtin = BUILTIN_KNOWLEDGE[0]
    rows = build_seed_entries()
    assert rows[0]["entry_id"] == seed_entry_id(builtin["title"].strip(), builtin["content"].strip())


# ---------------------------------------------------------------------------
# 种子抑制：编辑 / 软删后常量不复活
# ---------------------------------------------------------------------------
def test_seeded_constants_are_not_duplicated_in_corpus(_patch_db, _clean_entries):
    _seed_all()
    corpus = BuiltinKnowledgeService()._all_corpus()
    # 23 条常量种入 DB 后被逐条抑制，语料就是 DB 里那 23 行，不翻倍
    assert len(corpus) == len(BUILTIN_KNOWLEDGE)


def test_edited_seed_replaces_constant_in_corpus(_patch_db, _clean_entries, _rebuild_counter):
    service, calls = _rebuild_counter
    _seed_all()
    first = BUILTIN_KNOWLEDGE[0]
    entry_id = seed_entry_id(first["title"].strip(), first["content"].strip())

    result = service.update_entry(entry_id, content="管理员编辑后的全新内容，替换原常量")

    assert result["version"] == 2
    assert result["updated_by"] == "admin"
    assert len(calls) == 1  # 编辑成功后重建一次索引
    corpus = service._all_corpus()
    contents = [item["content"] for item in corpus]
    assert "管理员编辑后的全新内容，替换原常量" in contents
    # 旧常量内容不再出现：抑制按 entry_id 判定，与内容无关
    assert first["content"].strip() not in contents


def test_soft_deleted_seed_does_not_revive(_patch_db, _clean_entries, _rebuild_counter):
    service, calls = _rebuild_counter
    _seed_all()
    first = BUILTIN_KNOWLEDGE[0]
    entry_id = seed_entry_id(first["title"].strip(), first["content"].strip())

    service.remove_entry(entry_id)

    assert len(calls) == 1  # 软删也要重建索引
    row = _get_row(entry_id)
    assert row is not None  # 不物理删除
    assert row.status == "rejected"
    assert row.review_reason == "管理员删除种子条目"
    assert row.version == 2
    corpus = service._all_corpus()
    assert first["content"].strip() not in [item["content"] for item in corpus]


def test_non_seed_entry_is_physically_deleted(_patch_db, _clean_entries, _rebuild_counter):
    service, _ = _rebuild_counter
    session = DatabaseManager.get_session()
    try:
        with session.begin():
            KnowledgeEntryRepository.create(
                session,
                entry_id="ke_user_del1",
                title="用户条目",
                category="general",
                content="普通用户条目，删除应物理移除",
                source="user",
                status="approved",
                review_reason="",
                created_at=datetime.now(),
            )
    finally:
        DatabaseManager.remove_session()

    service.remove_entry("ke_user_del1")

    assert _get_row("ke_user_del1") is None


# ---------------------------------------------------------------------------
# update_entry 校验
# ---------------------------------------------------------------------------
def test_update_entry_validations(_patch_db, _clean_entries, _rebuild_counter):
    service, _ = _rebuild_counter
    with pytest.raises(ValueError, match="条目不存在"):
        service.update_entry("ke_missing", content="x")
    _seed_all()
    entry_id = seed_entry_id(
        BUILTIN_KNOWLEDGE[0]["title"].strip(), BUILTIN_KNOWLEDGE[0]["content"].strip()
    )
    with pytest.raises(ValueError, match="内容不能为空"):
        service.update_entry(entry_id, content="   ")
    with pytest.raises(ValueError, match="内容过长"):
        service.update_entry(entry_id, content="长" * 4001)
    with pytest.raises(ValueError, match="非法分类"):
        service.update_entry(entry_id, category="not_a_category")


def test_update_entry_partial_fields(_patch_db, _clean_entries, _rebuild_counter):
    service, calls = _rebuild_counter
    _seed_all()
    first = BUILTIN_KNOWLEDGE[0]
    entry_id = seed_entry_id(first["title"].strip(), first["content"].strip())

    result = service.update_entry(entry_id, category="algorithm")

    assert result["category"] == "algorithm"
    assert result["title"] == first["title"].strip()
    assert result["content"] == first["content"].strip()
    assert result["version"] == 2
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 批量导入
# ---------------------------------------------------------------------------
def _import_entries() -> list[dict]:
    return [
        # 注意：规范化把连续空白折叠成单个空格（不删除），批内重复条目靠这一点与第一条同哈希
        {"title": "导入条目一", "category": "general", "content": "导入条目一的 正文内容，讲一件具体的事"},
        {"title": "导入条目二", "category": "database", "content": "导入条目二的正文内容，讲另一件事"},
    ]


def test_import_dry_run_writes_nothing(_patch_db, _clean_entries, _rebuild_counter):
    service, calls = _rebuild_counter

    result = service.import_entries(_import_entries(), dry_run=True)

    assert result["dry_run"] is True
    assert result["new"] == 2
    assert result["duplicate"] == 0
    assert result["invalid"] == 0
    assert calls == []  # dry-run 不重建索引
    session = DatabaseManager.get_session()
    try:
        assert session.query(KnowledgeEntry).count() == 0  # dry-run 不落库
    finally:
        DatabaseManager.remove_session()


def test_import_applies_only_new_and_rebuilds_once(_patch_db, _clean_entries, _rebuild_counter):
    service, calls = _rebuild_counter
    _seed_all()
    batch = _import_entries() + [
        # 与批内第一条内容重复（仅空白差异，规范化折叠后同哈希）
        {"title": "批内重复", "category": "general", "content": "导入条目一的  正文内容，讲一件具体的事"},
        # 与现有语料重复（与常量同内容）
        {"title": "与常量重复", "category": "python_backend", "content": BUILTIN_KNOWLEDGE[0]["content"]},
        # 非法分类
        {"title": "分类非法", "category": "music", "content": "分类不在枚举里，应被判无效"},
        # 缺字段
        {"title": "缺正文", "category": "general", "content": ""},
    ]

    result = service.import_entries(batch, dry_run=False)

    assert result["dry_run"] is False
    assert result["new"] == 2
    assert result["duplicate"] == 2
    assert result["invalid"] == 2
    assert len(calls) == 1  # 整个导入只重建一次索引
    session = DatabaseManager.get_session()
    try:
        rows = (
            session.query(KnowledgeEntry)
            .filter(KnowledgeEntry.source == "import")
            .all()
        )
        assert {row.title for row in rows} == {"导入条目一", "导入条目二"}
        for row in rows:
            assert row.status == "approved"
            assert row.version == 1
    finally:
        DatabaseManager.remove_session()
    # index 2 = 批内重复条目；index 3 = 与常量同内容的条目，两者都不落库
    assert result["details"][2]["status"] == "duplicate"
    assert result["details"][3]["status"] == "duplicate"


def test_import_rejects_over_batch_limit(_patch_db, _clean_entries, _rebuild_counter):
    service, calls = _rebuild_counter
    batch = [
        {"title": f"条目{i}", "category": "general", "content": f"第{i}条正文内容"} for i in range(201)
    ]
    with pytest.raises(ValueError, match="最多导入"):
        service.import_entries(batch, dry_run=False)
    assert calls == []


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------
def test_export_contains_unseeded_constants_and_sha256_matches(_patch_db, _clean_entries):
    service = BuiltinKnowledgeService()
    data = service.export_entries()

    assert data["schema_version"] == 1
    assert data["count"] == len(data["entries"])
    assert data["count"] == len(BUILTIN_KNOWLEDGE)  # 未种入 DB 时导出全部常量
    first = data["entries"][0]
    assert first["source"] == "builtin"
    assert first["entry_id"] == seed_entry_id(first["title"], first["content"])
    canonical = json.dumps(data["entries"], sort_keys=True, ensure_ascii=False)
    assert data["sha256"] == hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_apply_import_without_rebuild_skips_reindex(_patch_db, _clean_entries, _rebuild_counter):
    """无 DashScope Key 的运维机恢复：rebuild=False 只写数据不重建索引。"""
    service, calls = _rebuild_counter
    data = service.export_entries()["entries"]

    session = DatabaseManager.get_session()
    try:
        with session.begin():
            for row in session.query(KnowledgeEntry).all():
                session.delete(row)
    finally:
        DatabaseManager.remove_session()

    result = service.apply_import_entries(data, rebuild=False)

    assert result["new"] == len(data)
    assert calls == []  # 未重建索引
    assert service.corpus_stats()["total"] == len(data)  # 数据已完整写入


def test_export_status_filter(_patch_db, _clean_entries, _rebuild_counter):
    service, _ = _rebuild_counter
    _seed_all()
    first_id = seed_entry_id(
        BUILTIN_KNOWLEDGE[0]["title"].strip(), BUILTIN_KNOWLEDGE[0]["content"].strip()
    )
    service.remove_entry(first_id)  # 软删一个种子 → rejected

    approved = service.export_entries("approved")
    rejected = service.export_entries("rejected")
    all_statuses = service.export_entries("all")

    assert all(item["status"] == "approved" for item in approved["entries"])
    assert [item["entry_id"] for item in rejected["entries"]] == [first_id]
    assert all_statuses["count"] == approved["count"] + rejected["count"]
    with pytest.raises(ValueError, match="status"):
        service.export_entries("weird")


def test_export_import_roundtrip_keeps_corpus_stats(_patch_db, _clean_entries, _rebuild_counter):
    """导出 → 清空 knowledge_entries → 导入 → corpus_stats 与导出时一致（恢复演练的服务层等价物）。"""
    service, _ = _rebuild_counter
    _seed_all()
    # 再加一条用户条目，让导出同时覆盖 builtin 与 DB 两种来源
    session = DatabaseManager.get_session()
    try:
        with session.begin():
            KnowledgeEntryRepository.create(
                session,
                entry_id="ke_user_roundtrip",
                title="往返条目",
                category="agent_rag",
                content="往返测试的唯一正文，验证导出导入后分类分布不变",
                source="user",
                status="approved",
                review_reason="",
                created_at=datetime.now(),
            )
    finally:
        DatabaseManager.remove_session()

    before_export = service.export_entries("approved")
    before_stats = service.corpus_stats()

    session = DatabaseManager.get_session()
    try:
        with session.begin():
            for row in session.query(KnowledgeEntry).all():
                session.delete(row)
    finally:
        DatabaseManager.remove_session()

    service.apply_import_entries(before_export["entries"])

    after_export = service.export_entries("approved")
    after_stats = service.corpus_stats()
    # sha256 稳定（除 exported_at 外）：身份字段（entry_id/source/version）原样往返
    assert after_export["sha256"] == before_export["sha256"]
    assert after_stats["total"] == before_stats["total"]
    assert after_stats["categories"] == before_stats["categories"]
