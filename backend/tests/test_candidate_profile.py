"""求职档案模块单测：提取落库、读取、stale 判定、confirm-missing、注入文本。

覆盖的都是"错了会静默坏掉"的点：
- 档案 version 并发重复（重新提取时最容易漏）；
- stale 误判（阈值边界）——误判会让简历生成白白多抽一次；
- confirm-missing 认不出键时瞎猜落点；
- 注入文本把 missing 清单丢掉（模型失去"别臆测"清单）。

数据库用 SQLite 内存库替换 MySQL（与 tests/test_resume_persistence.py 同一套打法）。
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

import app.repositories  # noqa: F401  确保所有模型注册到 Base.metadata
from app.core.ownership import ADMIN_OWNER
from app.repositories.mysql_base import Base, DatabaseManager
from app.services import candidate_profile_service as profile_service
from app.services import resume_generation_service as resume_service
from app.services.candidate_profile_service import (
    CandidateProfileService,
    build_profile_prompt_injection,
    collect_resume_materials,
)
from app.services.conversation_store_service import ConversationStoreService


# ── 夹具 ────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def sqlite_engine():
    engine = create_engine(
        "sqlite:///file:profile_test?mode=memory&cache=shared&uri=true",
        future=True,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture(scope="module", autouse=True)
def _patch_db(sqlite_engine):
    factory = scoped_session(
        sessionmaker(bind=sqlite_engine, autoflush=False, autocommit=False, expire_on_commit=False)
    )
    original_get_session = DatabaseManager.__dict__.get("get_session")
    original_ensure_tables = DatabaseManager.__dict__.get("ensure_tables")
    original_remove_session = DatabaseManager.__dict__.get("remove_session")

    @classmethod
    def _test_get_session(cls):
        return factory()

    @classmethod
    def _test_ensure_tables(cls):
        pass

    @classmethod
    def _test_remove_session(cls):
        factory.remove()

    DatabaseManager.get_session = _test_get_session
    DatabaseManager.ensure_tables = _test_ensure_tables
    DatabaseManager.remove_session = _test_remove_session
    yield
    factory.remove()
    # 三个类方法都要还原：漏掉 ensure/remove 会把桩泄漏给排在后面的模块
    # （真实 get_session + no-op ensure_tables = _session_factory None 的 TypeError）。
    # __dict__.get 捕获的是 classmethod 描述符本身，原样赋回即正确还原。
    DatabaseManager.get_session = original_get_session
    DatabaseManager.ensure_tables = original_ensure_tables
    DatabaseManager.remove_session = original_remove_session


@pytest.fixture
def store():
    svc = ConversationStoreService()
    cid = svc.create_conversation("档案测试", "agent", owner_key=ADMIN_OWNER)["conversation_id"]
    yield svc, cid


@pytest.fixture
def svc():
    return CandidateProfileService()


_PROFILE_DATA = resume_service.normalize_resume_data({
    "profile": {"name": "张三", "target_role": "AI 应用开发工程师", "city": "深圳"},
    "education": [{"school": "深圳大学", "degree": "本科", "end": "2026.06"}],
    "works": [{"company": "某某科技", "role": "实习生", "start": "2025.07", "end": "至今",
               "bullets": [{"text": "问答准确率 90%+", "basis": "resume", "source_span": "问答准确率 90%+"}]}],
    "projects": [],
    "skills": [{"label": "语言", "items": ["Go", "Python"]}],
    "missing": ["期望城市"],
})

_MATERIALS = {
    "document_id": "doc_1",
    "original_name": "简历.pdf",
    "resume_text": "张三 深圳大学 问答准确率 90%+",
    "jd_brief": "",
    "speech_text": "",
    "from_conversation": False,
}


def _save(conversation_id: str, *, svc: CandidateProfileService | None = None,
          data=None, materials=None) -> dict:
    service = svc or CandidateProfileService()
    return service.save_profile(
        conversation_id=conversation_id,
        data=data if data is not None else _PROFILE_DATA,
        warnings=[],
        materials=materials if materials is not None else dict(_MATERIALS),
        stages={"extract": 1.0},
    )


# ── 落库与版本 ───────────────────────────────────────────────────


def test_save_profile_persists_and_versions(store):
    _, cid = store
    svc = CandidateProfileService()
    first = _save(cid, svc=svc)
    second = _save(cid, svc=svc)

    assert first["profile_id"].startswith("cpf_")
    assert first["version"] == 1
    assert second["version"] == 2
    assert first["status"] == "ready"
    assert first["data"]["profile"]["name"] == "张三"
    assert first["source_document_id"] == "doc_1"
    assert first["model"]  # 记录了提取模型


def test_load_latest_returns_newest_version(store):
    _, cid = store
    svc = CandidateProfileService()
    _save(cid, svc=svc)
    second = _save(cid, svc=svc)

    loaded = svc.load_latest(cid)
    assert loaded["profile_id"] == second["profile_id"]
    assert loaded["version"] == 2
    assert loaded["stale"] is False


def test_load_latest_returns_none_when_empty(store):
    _, cid = store
    assert CandidateProfileService().load_latest(cid) is None


def test_list_profiles_excludes_body(store):
    _, cid = store
    _save(cid)
    items = CandidateProfileService().list_profiles(cid)
    assert len(items) == 1
    assert items[0]["missing_count"] == 1
    assert "data" not in items[0]


# ── stale 判定 ───────────────────────────────────────────────────


def _patch_speech(monkeypatch, value):
    """打桩 ResumeGenerationService.collect_user_speech（档案 stale 判定的口述来源）。"""
    monkeypatch.setattr(
        resume_service.ResumeGenerationService,
        "collect_user_speech",
        lambda self, conversation_id, limit=12, store_service=None: value,
    )


def test_stale_when_speech_grows_beyond_threshold(store, monkeypatch):
    store_svc, cid = store
    svc = CandidateProfileService(conversation_store_service=store_svc)
    # 提取时口述基线 100 字
    _save(cid, svc=svc, materials={**_MATERIALS, "speech_text": "a" * 100})

    _patch_speech(monkeypatch, "b" * (100 + 300))
    loaded = svc.load_latest(cid)
    assert loaded["stale"] is True
    assert "重新提取" in loaded["stale_reason"]


def test_not_stale_below_threshold(store, monkeypatch):
    store_svc, cid = store
    svc = CandidateProfileService(conversation_store_service=store_svc)
    _save(cid, svc=svc, materials={**_MATERIALS, "speech_text": "a" * 100})

    # 只增长了 299 字：几句话的澄清不触发
    _patch_speech(monkeypatch, "b" * 399)
    assert svc.load_latest(cid)["stale"] is False


def test_not_stale_when_baseline_absent(store, monkeypatch):
    """文档来源的档案（speech 基线 0）：少量口述不该触发 stale。"""
    store_svc, cid = store
    svc = CandidateProfileService(conversation_store_service=store_svc)
    _save(cid, svc=svc, materials={**_MATERIALS, "speech_text": ""})

    _patch_speech(monkeypatch, "b" * 100)
    assert svc.load_latest(cid)["stale"] is False


def test_stale_check_survives_store_failure(store, monkeypatch):
    """读取口述抛异常时按"不 stale"处理，不能让详情接口 500。"""
    _, cid = store
    svc = CandidateProfileService()
    _save(cid, svc=svc)

    def _boom(self, conversation_id, limit=12, store_service=None):
        raise RuntimeError("db down")

    monkeypatch.setattr(
        resume_service.ResumeGenerationService, "collect_user_speech", _boom
    )
    assert svc.load_latest(cid)["stale"] is False


# ── confirm-missing ──────────────────────────────────────────────


def test_confirm_missing_applies_and_records_user_added(store):
    _, cid = store
    svc = CandidateProfileService()
    _save(cid, svc=svc)

    result = svc.confirm_missing(cid, {"期望城市": "杭州", "姓名": "张三丰"})
    assert set(result["applied_fields"]) == {"期望城市", "姓名"}
    assert result["ignored_fields"] == []
    assert result["missing"] == []  # 期望城市补齐后摘掉

    loaded = svc.load_latest(cid)
    assert loaded["data"]["profile"]["name"] == "张三丰"
    assert loaded["user_added"]["姓名"] == "张三丰"


def test_confirm_missing_ignores_unknown_keys(store):
    _, cid = store
    svc = CandidateProfileService()
    _save(cid, svc=svc)

    result = svc.confirm_missing(cid, {"身高": "180cm"})
    assert result["applied_fields"] == []
    assert result["ignored_fields"] == ["身高"]
    assert svc.load_latest(cid)["data"]["profile"]["name"] == "张三"


def test_confirm_missing_without_profile_raises(store):
    _, cid = store
    with pytest.raises(ValueError):
        CandidateProfileService().confirm_missing(cid, {"姓名": "李四"})


# ── 简历生成消费档案 ─────────────────────────────────────────────


def test_resume_generation_uses_profile(store, monkeypatch):
    """有可用档案时：跳过 extract（0 次 LLM），数据直接来自档案。"""
    _, cid = store
    svc = CandidateProfileService()
    _save(cid, svc=svc)  # document_id=doc_1

    gen = resume_service.ResumeGenerationService()
    monkeypatch.setattr(
        gen, "collect_materials",
        lambda conversation_id, **kwargs: {
            "document_id": "doc_1",
            "original_name": "简历.pdf",
            "resume_text": "张三 深圳大学 问答准确率 90%+",
            "jd_brief": "",
        },
    )
    called = {"extract": False}

    def _boom(*args, **kwargs):
        called["extract"] = True
        raise AssertionError("有可用档案时不应再调 extract")

    monkeypatch.setattr(gen, "extract", _boom)

    data, meta = gen._load_profile_data(cid, "doc_1")
    assert data is not None
    assert meta["profile_id"].startswith("cpf_")


def test_resume_generation_rejects_stale_profile(store, monkeypatch):
    store_svc, cid = store
    svc = CandidateProfileService(conversation_store_service=store_svc)
    _save(cid, svc=svc, materials={**_MATERIALS, "speech_text": "a" * 100})

    _patch_speech(monkeypatch, "b" * 1000)
    gen = resume_service.ResumeGenerationService()
    data, meta = gen._load_profile_data(cid, "doc_1")
    assert data is None
    assert meta.get("profile_skipped") == "stale"


def test_resume_generation_rejects_document_mismatch(store, monkeypatch):
    """上传了新简历但档案还没重提：旧档案必须拒用。"""
    _, cid = store
    svc = CandidateProfileService()
    _save(cid, svc=svc)  # 基于 doc_1

    gen = resume_service.ResumeGenerationService()
    data, meta = gen._load_profile_data(cid, "doc_2")
    assert data is None
    assert meta.get("profile_skipped") == "document_mismatch"


# ── 素材收集（共享版）───────────────────────────────────────────


def test_collect_materials_requires_material(store):
    """无文档且口述不足 → ValueError（不产空档案）。"""
    _, cid = store
    store_svc = ConversationStoreService()
    with pytest.raises(ValueError):
        collect_resume_materials(cid, store_service=store_svc)


def test_collect_materials_speech_fallback(store, monkeypatch):
    """无文档时退回口述材料，且 speech_text 作为 stale 基线带回。"""
    _, cid = store
    store_svc = ConversationStoreService()
    speech = "我在深圳大学读书，做过一个 RAG 问答项目，问答准确率 90%+。" * 3
    _patch_speech(monkeypatch, speech)

    materials = collect_resume_materials(cid, store_service=store_svc)
    assert materials["from_conversation"] is True
    assert materials["document_id"] == ""
    assert materials["speech_text"] == speech
    assert materials["resume_text"].startswith("我在深圳大学读书")


def test_extract_profile_uses_small_model(store, monkeypatch):
    """档案提取必须走小模型（settings.llm_small_model），不占请求模型作用域。"""
    _, cid = store
    svc = CandidateProfileService()

    monkeypatch.setattr(
        profile_service, "collect_resume_materials",
        lambda conversation_id, **kwargs: dict(_MATERIALS, resume_text="张三 深圳大学 问答准确率 90%+"),
    )

    captured = {}

    def _fake_build_chat_llm(model, **kwargs):
        captured["model"] = model
        class _FakeLLM:
            def invoke(self, messages):
                class _Resp:
                    content = json.dumps(_PROFILE_DATA, ensure_ascii=False)
                return _Resp()
        return _FakeLLM()

    monkeypatch.setattr(profile_service, "build_chat_llm", _fake_build_chat_llm)

    result = svc.extract_profile(cid)
    assert captured["model"] == profile_service.settings.llm_small_model
    assert result["profile_id"].startswith("cpf_")
    assert result["stages"]["extract"] >= 0
    assert result["data"]["profile"]["name"] == "张三"


# ── 注入文本 ─────────────────────────────────────────────────────


def test_prompt_injection_contains_facts_and_missing():
    profile = {
        "data": _PROFILE_DATA,
        "missing": ["期望城市"],
        "stale": False,
    }
    text = build_profile_prompt_injection(profile)
    assert "张三" in text
    assert "深圳大学" in text
    assert "期望城市" in text
    assert "先向用户确认" in text
    assert "优先级" not in text  # 无关元数据不进 prompt


def test_prompt_injection_notes_stale():
    profile = {"data": _PROFILE_DATA, "missing": [], "stale": True}
    text = build_profile_prompt_injection(profile)
    assert "最近" in text  # 提示模型档案可能缺最近补充的信息


def test_prompt_injection_empty_data_returns_empty():
    assert build_profile_prompt_injection({"data": {}, "missing": []}) == ""


def test_agent_system_prompt_mentions_profile():
    """系统提示要告诉模型档案的优先级与 missing 语义。"""
    from app.services.conversation_chat_service import build_agent_system_prompt

    prompt = build_agent_system_prompt()
    assert "用户求职档案" in prompt
    assert "missing" in prompt


# ── 注入截断守门 ────────────────────────────────────────────────


def test_apply_profile_skips_oversized_profile(store, monkeypatch):
    """异常大的档案（>6k 字符）整段不注入：半份事实比没有档案更危险。"""
    from app.services.conversation_chat_service import ConversationChatService

    _, cid = store
    svc = CandidateProfileService()
    big_data = resume_service.normalize_resume_data(
        {**json.loads(json.dumps(_PROFILE_DATA)),
         "projects": [{"name": "P" + "x" * 8000, "bullets": []}]}
    )
    _save(cid, svc=svc, data=big_data)

    chat = ConversationChatService(
        conversation_store_service=ConversationStoreService(),
        document_index_service=None,
    )
    messages = [("system", "base"), ("human", "hi")]
    result = chat._apply_profile(messages, cid)
    assert result == messages  # 不注入


# ── 抽取耗时守门（输出格式约束） ────────────────────────────────


def test_profile_prompt_asks_for_compact_json():
    """抽取耗时与输出 token 成正比：紧凑 JSON 与短出处必须写进 prompt。

    2026-11-08 线上实测同一份简历：pretty JSON + 整句出处 1979 token / 12.7s，
    紧凑单行 + 10–20 字出处 1003 token / 7.7s。这行约束被"顺手清理"掉，
    抽取耗时会静默翻倍，所以用断言钉住。
    """
    from app.services.candidate_profile_service import build_profile_system_prompt

    prompt = build_profile_system_prompt()
    assert "紧凑单行 JSON" in prompt
    assert "不要缩进" in prompt
    assert "40 字以内" in prompt
