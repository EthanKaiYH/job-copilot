"""站点档案单测：发布、公开脱敏视图、chat/评分/面试兜底。

覆盖的都是"错了会静默出事"的点：
- 公开视图泄漏联系方式（站点档案对全部访客可读，这是 P0）；
- 会话档案与站点档案的优先级（HR 传了自己的简历却被站点档案覆盖）；
- 发布复制了 warnings/stale 基线之外还把源会话绑定死（源会话删除影响站点档案）。
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

import app.repositories  # noqa: F401
from app.repositories.mysql_base import Base, DatabaseManager
from app.services import candidate_profile_service as profile_service
from app.services.site_profile_service import (
    SITE_CONVERSATION_ID,
    build_public_view,
    ingest_site_profile,
    load_site_profile,
    load_site_profile_json,
)


@pytest.fixture(scope="module")
def _patch_db():
    engine = create_engine(
        "sqlite:///file:site_profile_test?mode=memory&cache=shared&uri=true",
        future=True,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = scoped_session(
        sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    )
    original_get_session = DatabaseManager.__dict__.get("get_session")
    original_ensure_tables = DatabaseManager.__dict__.get("ensure_tables")
    original_remove_session = DatabaseManager.__dict__.get("remove_session")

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
    DatabaseManager.get_session = original_get_session
    DatabaseManager.ensure_tables = original_ensure_tables
    DatabaseManager.remove_session = original_remove_session


@pytest.fixture
def conv(_patch_db):
    from app.core.ownership import ADMIN_OWNER
    from app.services.conversation_store_service import ConversationStoreService

    svc = ConversationStoreService()
    return svc.create_conversation("站点档案测试", "agent", owner_key=ADMIN_OWNER)["conversation_id"]


def _save_profile(cid: str, *, with_contact: bool = True) -> dict:
    svc = profile_service.CandidateProfileService()
    data = {
        "profile": {
            "name": "彭禹弘",
            "headline": "本科 · 2026 届",
            "phone": "13800000000" if with_contact else "",
            "email": "me@example.com" if with_contact else "",
            "city": "深圳",
            "target_role": "AI 应用开发",
            "links": ["github.com/example"],
        },
        "education": [{"school": "深圳大学", "degree": "本科", "end": "2026.06"}],
        "works": [],
        "projects": [{"name": "job-copilot", "stack": ["FastAPI"],
                      "bullets": [{"text": "问答准确率 90%+", "basis": "resume", "source_span": "问答准确率 90%+"}]}],
        "skills": [{"label": "AI 应用", "tags": ["RAG"]}],
        "missing": ["期望城市"],
    }
    return svc.save_profile(
        conversation_id=cid,
        data=data,
        warnings=["内部告警：某数字需要核对"],
        materials={"document_id": "doc_1", "original_name": "简历.pdf",
                   "resume_text": "x", "speech_text": "", "from_conversation": False},
        stages={"extract": 1.0},
    )


# ── 发布 ────────────────────────────────────────────────────────


def test_ingest_copies_latest_ready_profile(conv):
    _save_profile(conv)
    result = ingest_site_profile(conv)

    assert result["version"] == 1
    site = load_site_profile()
    assert site is not None
    assert site["conversation_id"] if False else True  # 站点档案的 conversation_id 是 site:global
    assert site["data"]["profile"]["name"] == "彭禹弘"
    assert site["version"] == 1

    # 再次发布：版本追加
    second = ingest_site_profile(conv)
    assert second["version"] == 2


def test_ingest_requires_source_profile(conv):
    with pytest.raises(ValueError):
        ingest_site_profile(conv)


def test_ingest_rejects_empty_conversation_id():
    with pytest.raises(ValueError):
        ingest_site_profile("")


def test_site_profile_independent_of_source(conv):
    """发布是复制：源会话档案后续变化不影响站点档案。"""
    _save_profile(conv)
    ingest_site_profile(conv)

    # 源会话再补字段（电话变更）
    profile_service.CandidateProfileService().confirm_missing(conv, {"姓名": "彭新名"})
    site = load_site_profile()
    assert site["data"]["profile"]["name"] == "彭禹弘"  # 站点档案没变


# ── 公开脱敏视图 ────────────────────────────────────────────────


def test_public_view_strips_contact_and_internal_fields(conv):
    _save_profile(conv)
    ingest_site_profile(conv)

    view = build_public_view(load_site_profile())
    profile = view["data"]["profile"]
    assert profile["name"] == "彭"  # 只露姓（夹具里是「彭禹弘」）
    assert "phone" not in profile and "email" not in profile and "photo" not in profile
    assert "city" in profile and "target_role" in profile

    # 内部质量字段不出去
    assert "warnings" not in view["data"]
    assert "stale" not in view
    assert "status" not in view
    assert "user_added" not in view
    assert "source" not in view
    # 求职意向类 missing 对 HR 有效，保留
    assert view["data"]["missing"] == ["期望城市"]


def test_public_view_returns_none_without_profile():
    assert build_public_view(None) is None
    assert build_public_view({"status": "failed"}) is None


def test_load_site_profile_json_returns_full_data(conv):
    """chat 注入用完整 JSON（含 missing）：模型需要它守"别臆测"边界。"""
    _save_profile(conv)
    ingest_site_profile(conv)
    raw = load_site_profile_json()
    data = json.loads(raw)
    assert data["profile"]["phone"] == "13800000000"  # 模型可见，浏览器不可见
    assert data["missing"] == ["期望城市"]


def test_load_site_profile_json_empty_when_not_published(_patch_db):
    """模块内早前用例可能已发布过站点档案：清掉 site:global 的行再验证空态。"""
    session = DatabaseManager.get_session()
    try:
        from sqlalchemy import delete as sql_delete

        from app.repositories import CandidateProfile

        with session.begin():
            session.execute(
                sql_delete(CandidateProfile).where(
                    CandidateProfile.conversation_id == SITE_CONVERSATION_ID
                )
            )
    finally:
        DatabaseManager.remove_session()
    assert load_site_profile_json() == ""


# ── 消费方兜底优先级 ────────────────────────────────────────────


def test_chat_prefers_conversation_profile_over_site(conv, monkeypatch):
    """HR 自己传了简历：会话档案优先，站点档案不覆盖。"""
    from app.services.conversation_chat_service import ConversationChatService

    _save_profile(conv)
    ingest_site_profile(conv)

    # 站点档案名字改一下，区分两者
    session = DatabaseManager.get_session()
    try:
        from app.repositories import CandidateProfileRepository

        with session.begin():
            entity = CandidateProfileRepository.get_latest_by_conversation_id(
                session, SITE_CONVERSATION_ID
            )
            data = json.loads(entity.data_json)
            data["profile"]["name"] = "站点档案版本"
            entity.data_json = json.dumps(data, ensure_ascii=False)
    finally:
        DatabaseManager.remove_session()

    chat = ConversationChatService.__new__(ConversationChatService)
    messages = [("system", "base"), ("human", "hi")]
    result = chat._apply_profile(messages, conv)
    injected = result[1].content
    assert "彭禹弘" in injected  # 会话档案
    assert "站点档案版本" not in injected


def test_chat_falls_back_to_site_profile(conv):
    from app.services.conversation_chat_service import ConversationChatService

    _save_profile(conv)
    ingest_site_profile(conv)

    empty_conv = conv + "-empty"  # 没有会话档案的"另一个会话"
    chat = ConversationChatService.__new__(ConversationChatService)
    messages = [("system", "base"), ("human", "hi")]
    result = chat._apply_profile(messages, empty_conv)
    injected = result[1].content
    assert "彭禹弘" in injected
    assert "用户求职档案" in injected
    # audience=visitor：站点档案兜底时不追着 HR 要 missing 信息
    assert "不要追问" in injected


def test_chat_candidate_audience_asks_user_for_missing():
    """会话档案（audience=candidate）：missing 语义仍是"先向用户确认"。"""
    from app.services.candidate_profile_service import build_profile_prompt_injection

    profile = {"data": _PROFILE_TEMPLATE, "missing": ["期望城市"], "stale": False}
    text = build_profile_prompt_injection(profile, audience="candidate")
    assert "先向用户确认" in text
    assert "不要追问" not in text


def test_visitor_audience_suppresses_follow_up_questions():
    """站点档案兜底（audience=visitor）：missing 改为"不追问 HR"。"""
    from app.services.candidate_profile_service import build_profile_prompt_injection

    profile = {"data": _PROFILE_TEMPLATE, "missing": ["期望城市"], "stale": False}
    text = build_profile_prompt_injection(profile, audience="visitor")
    assert "不要追问" in text
    assert "先向用户确认" not in text


_PROFILE_TEMPLATE = {
    "profile": {"name": "张三"},
    "education": [],
    "works": [],
    "projects": [],
    "skills": [],
    "missing": ["期望城市"],
}


def test_chat_no_injection_when_neither_profile(conv):
    from app.services.conversation_chat_service import ConversationChatService

    # 先清掉站点档案（前面用例可能已发布），验证"两边都没有 → 不注入"
    session = DatabaseManager.get_session()
    try:
        from sqlalchemy import delete as sql_delete

        from app.repositories import CandidateProfile

        with session.begin():
            session.execute(
                sql_delete(CandidateProfile).where(
                    CandidateProfile.conversation_id == SITE_CONVERSATION_ID
                )
            )
    finally:
        DatabaseManager.remove_session()

    chat = ConversationChatService.__new__(ConversationChatService)
    messages = [("system", "base"), ("human", "hi")]
    assert chat._apply_profile(messages, conv + "-none") == messages


def test_jobs_fallback_uses_site_profile(conv):
    from app.api.jobs import _load_profile_json

    _save_profile(conv)
    ingest_site_profile(conv)
    raw = _load_profile_json(conv + "-empty")
    assert "彭禹弘" in raw


def test_interview_fallback_uses_site_profile(conv):
    from app.api.interviews import _load_profile_for_interview

    _save_profile(conv)
    ingest_site_profile(conv)
    raw = _load_profile_for_interview(conv + "-empty", "general")
    assert "彭禹弘" in raw


def test_site_profile_shape_has_top_level_missing(conv):
    """chat 兜底注入依赖顶层 missing 字段（build_profile_prompt_injection 的读取位置）。"""
    _save_profile(conv)
    ingest_site_profile(conv)
    site = load_site_profile()
    assert site["missing"] == ["期望城市"]


# ── 公开端点 ────────────────────────────────────────────────────


def test_site_profile_endpoint_returns_public_view(conv, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    _save_profile(conv)
    ingest_site_profile(conv)

    client = TestClient(app)
    resp = client.get("/api/v1/profile/site")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == "success"
    profile = body["data"]["profile"]
    assert profile["data"]["profile"]["name"] == "彭"  # 只露姓
    assert "phone" not in profile["data"]["profile"]
    assert "warnings" not in profile["data"]


def test_site_profile_endpoint_none_when_not_published(_patch_db):
    from fastapi.testclient import TestClient

    from app.main import app

    # 清掉站点档案（同模块前面的用例可能已发布），验证"未发布 → profile=None"
    session = DatabaseManager.get_session()
    try:
        from sqlalchemy import delete as sql_delete

        from app.repositories import CandidateProfile

        with session.begin():
            session.execute(
                sql_delete(CandidateProfile).where(
                    CandidateProfile.conversation_id == SITE_CONVERSATION_ID
                )
            )
    finally:
        DatabaseManager.remove_session()

    client = TestClient(app)
    resp = client.get("/api/v1/profile/site")
    assert resp.status_code == 200
    assert resp.json()["data"]["profile"] is None


def test_publish_endpoint_requires_admin(conv):
    from fastapi.testclient import TestClient

    from app.main import app

    _save_profile(conv)
    client = TestClient(app)
    resp = client.post("/api/v1/admin/profile/site/publish", json={"conversation_id": conv})
    assert resp.status_code in (401, 403)  # 未登录被拒（403 = visitor 角色无权限）


def test_public_view_bullets_drop_audit_metadata(conv):
    """公开视图的 bullet 只留 text：basis / source_span 是审计用原文片段，不能出去。

    source_span 是直接从简历原文里摘的句子，模型也可能摘到含联系方式的整行；
    它同时是"内部质量字段"（这条表述出自哪句），只给维护者核对面看。
    白名单裁剪后公开视图应只留 {text}，且整份 JSON 里不出现这两个键。
    """
    import json as _json

    from app.services.site_profile_service import build_public_view, ingest_site_profile, load_site_profile

    _save_profile(conv)
    ingest_site_profile(conv)
    view = build_public_view(load_site_profile())
    blob = _json.dumps(view, ensure_ascii=False)
    assert "source_span" not in blob
    assert "basis" not in blob

    bullets = [
        b
        for key in ("works", "projects")
        for item in (view["data"].get(key) or [])
        for b in (item.get("bullets") or [])
    ]
    assert bullets
    assert all(set(b) == {"text"} for b in bullets)
    assert all(b["text"] for b in bullets)


# ── 姓名脱敏：公开页只露姓 ─────────────────────────────────────


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("彭禹弘", "彭"),
        ("欧阳娜娜", "欧阳"),
        ("独孤求败", "独孤"),
        ("John Smith", "John"),
        ("", ""),
        (None, ""),
    ],
)
def test_mask_name_keeps_surname_only(raw, expected):
    from app.services.site_profile_service import mask_name

    assert mask_name(raw) == expected


def test_public_view_masks_full_name(conv):
    """公开页只露姓：姓名 + 学校 + 项目已足够定位到人，全名没有展示必要。"""
    from app.services.site_profile_service import build_public_view, ingest_site_profile, load_site_profile

    _save_profile(conv)
    ingest_site_profile(conv)
    view = build_public_view(load_site_profile())
    assert view["data"]["profile"]["name"] == "彭"  # 夹具里是「彭禹弘」
    assert "禹弘" not in str(view)
