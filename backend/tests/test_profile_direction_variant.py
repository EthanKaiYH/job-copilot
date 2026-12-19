"""方向变体单测：归一化、骨架构建、输出收敛、事实层重排、落库与视图。

覆盖的都是"错了会静默坏掉"的点：
- 变体里出现档案没有的项目名（模型发明事实的入口，必须丢弃）；
- apply_variant 改了 bullet/数字（变体越权改事实——P0 级）；
- 重生成变体意外新建档案版本（版本数失去含义）；
- highlight 与 demote 同名互斥没处理（项目被同时提前和靠后）。
"""

from __future__ import annotations

import json

import pytest

from app.services import candidate_profile_service as profile_service
from app.services.profile_direction_variant import (
    apply_variant,
    build_variant_user_prompt,
    normalize_direction,
    normalize_variant,
    load_direction_variants,
)


# ── 方向归一化 ───────────────────────────────────────────────────


def test_normalize_direction_accepts_valid():
    assert normalize_direction("python_backend") == "python_backend"
    assert normalize_direction(" ai_agent ") == "ai_agent"
    assert normalize_direction("ai_fullstack") == "ai_fullstack"


def test_normalize_direction_rejects_unknown():
    assert normalize_direction("general") == ""
    assert normalize_direction("frontend") == ""
    assert normalize_direction("") == ""
    assert normalize_direction(None) == ""


# ── 骨架与 prompt ────────────────────────────────────────────────


def _data() -> dict:
    return {
        "profile": {"name": "张三", "target_role": "AI 应用开发"},
        "works": [{"company": "某某科技", "role": "实习生",
                   "bullets": [{"text": "做了订单接口", "basis": "resume", "source_span": ""}]}],
        "projects": [
            {"name": "RAG 问答平台", "stack": ["FastAPI", "LangChain"], "bullets": []},
            {"name": "企业官网", "stack": ["Vue 3"], "bullets": []},
        ],
        "skills": [{"label": "语言", "tags": ["Go"]}, {"label": "AI 应用", "tags": ["RAG"]}],
        "missing": [],
    }


def test_skeleton_contains_names_and_labels_but_not_bullets():
    prompt = build_variant_user_prompt(_data(), "python_backend")
    assert "RAG 问答平台" in prompt
    assert "企业官网" in prompt
    assert "某某科技" in prompt
    assert "语言" in prompt and "AI 应用" in prompt
    # bullet 细节不进骨架：排序决策不需要，也防模型抄进变体
    assert "订单接口" not in prompt


def test_skeleton_empty_raises():
    with pytest.raises(ValueError):
        build_variant_user_prompt({"projects": []}, "ai_agent")


# ── 变体输出收敛 ─────────────────────────────────────────────────


def test_normalize_variant_drops_invented_names():
    """highlight/demote 只能收敛白名单结构；发明项目名的拦截在 apply 前由
    generate_variant 的解析完成，这里验证 normalize 的结构收敛与互斥。"""
    variant = normalize_variant({
        "target_role": "x" * 50,
        "highlight_projects": ["A", "A", "B", "", "C", "D", "E"],
        "demote_projects": ["B", "C"],
        "skill_order": ["语言", "不存在的组"],
        "note": "y" * 100,
    })
    assert variant["target_role"] == "x" * 32
    assert variant["highlight_projects"] == ["A", "B", "C", "D"]  # 去重、截到 4
    assert variant["demote_projects"] == []  # B、C 与 highlight 互斥，全部剔除
    assert variant["skill_order"] == ["语言", "不存在的组"]
    assert len(variant["note"]) <= 60


def test_normalize_variant_rejects_non_dict():
    assert normalize_variant(None)["highlight_projects"] == []
    assert normalize_variant("not a dict")["demote_projects"] == []


# ── 事实层重排 ───────────────────────────────────────────────────


_VARIANT = {
    "target_role": "Python 后端开发",
    "highlight_projects": ["后端网关"],
    "demote_projects": ["企业官网"],
    "skill_order": ["后端", "语言"],
    "note": "后端方向",
}


def _full_data() -> dict:
    return {
        "profile": {"name": "张三", "target_role": "AI 应用开发"},
        "works": [{"company": "某某科技", "role": "实习生",
                   "bullets": [{"text": "问答准确率 90%+", "basis": "resume", "source_span": "问答准确率 90%+"}]}],
        "projects": [
            {"name": "企业官网", "stack": ["Vue 3"],
             "bullets": [{"text": "官网前端 3 天上线", "basis": "resume", "source_span": ""}]},
            {"name": "RAG 问答平台", "stack": ["FastAPI"],
             "bullets": [{"text": "响应 ≤2s", "basis": "resume", "source_span": ""}]},
            {"name": "后端网关", "stack": ["MySQL"],
             "bullets": [{"text": "QPS 75", "basis": "resume", "source_span": ""}]},
        ],
        "skills": [
            {"label": "AI 应用", "tags": ["RAG"]},
            {"label": "后端", "tags": ["FastAPI"]},
            {"label": "语言", "tags": ["Go"]},
        ],
        "missing": ["期望城市"],
        "direction_variants": {"python_backend": _VARIANT},
    }


def test_apply_variant_reorders_without_touching_facts():
    result = apply_variant(_full_data(), _VARIANT)

    # highlight 提前、demote 最后、其余居中（原相对顺序）
    names = [p["name"] for p in result["projects"]]
    assert names == ["后端网关", "RAG 问答平台", "企业官网"]

    # 技能分组按 order 排前
    labels = [g["label"] for g in result["skills"]]
    assert labels == ["后端", "语言", "AI 应用"]

    # target_role 换成方向表述
    assert result["profile"]["target_role"] == "Python 后端开发"

    # 事实层逐字不动
    gateway = result["projects"][0]
    assert gateway["bullets"][0]["text"] == "QPS 75"
    assert gateway["stack"] == ["MySQL"]
    assert result["works"][0]["bullets"][0]["text"] == "问答准确率 90%+"

    # 变体元数据不进视图
    assert "direction_variants" not in result
    assert result["missing"] == ["期望城市"]


def test_apply_variant_does_not_mutate_input():
    import copy

    data = _full_data()
    before = copy.deepcopy(data)
    apply_variant(data, _VARIANT)
    assert data == before


def test_apply_variant_empty_variant_is_noop():
    result = apply_variant(_full_data(), {})
    names = [p["name"] for p in result["projects"]]
    assert names == ["企业官网", "RAG 问答平台", "后端网关"]
    assert result["profile"]["target_role"] == "AI 应用开发"


def test_apply_variant_ignores_unknown_project_names():
    variant = {**_VARIANT, "highlight_projects": ["不存在的研究生项目"], "demote_projects": ["也不存在"]}
    result = apply_variant(_full_data(), variant)
    # 谁都没匹配上：保持原顺序
    assert [p["name"] for p in result["projects"]] == ["企业官网", "RAG 问答平台", "后端网关"]


# ── 落库与视图（SQLite 内存库）─────────────────────────────────


@pytest.fixture(scope="module")
def _patch_db():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import scoped_session, sessionmaker

    import app.repositories  # noqa: F401
    from app.repositories.mysql_base import Base, DatabaseManager

    engine = create_engine(
        "sqlite:///file:variant_test?mode=memory&cache=shared&uri=true",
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
    # 与 test_resume_persistence 相同：恢复必须在类上完成，且只恢复本模块
    # 真正捕获到的对象。__dict__ 里取到的已是 classmethod 对象，直接赋回；
    # 再包一层 classmethod() 会把坏方法留给后续模块（'classmethod' object
    # is not callable）。
    DatabaseManager.get_session = original_get_session
    DatabaseManager.ensure_tables = original_ensure_tables
    DatabaseManager.remove_session = original_remove_session


@pytest.fixture
def store(_patch_db):
    from app.core.ownership import ADMIN_OWNER
    from app.services.conversation_store_service import ConversationStoreService

    svc = ConversationStoreService()
    cid = svc.create_conversation("变体测试", "agent", owner_key=ADMIN_OWNER)["conversation_id"]
    yield cid


def _save_profile(cid: str) -> dict:
    svc = profile_service.CandidateProfileService()
    return svc.save_profile(
        conversation_id=cid,
        data=_full_data(),
        warnings=[],
        materials={"document_id": "doc_1", "original_name": "简历.pdf",
                   "resume_text": "x", "speech_text": "", "from_conversation": False},
        stages={"extract": 1.0},
    )


def test_generate_variant_persists_without_new_version(store, monkeypatch):
    _save_profile(store)
    svc = profile_service.CandidateProfileService()

    fake_variant = normalize_variant({
        "target_role": "AI Agent 开发",
        "highlight_projects": ["RAG 问答平台"],
        "demote_projects": ["企业官网"],
        "skill_order": ["AI 应用"],
        "note": "agent 方向",
    })
    monkeypatch.setattr(
        profile_service, "generate_variant", lambda data, direction, model: (fake_variant, 0.5)
    )

    result = svc.generate_direction_variant(store, "ai_agent")
    assert result["version"] == 1  # 不新建版本
    variants = result["data"]["direction_variants"]
    assert variants["ai_agent"]["target_role"] == "AI Agent 开发"
    assert result["stages"]["variant_ai_agent"] == 0.5

    # 再生成同一方向：覆盖，版本仍不变
    second = svc.generate_direction_variant(store, "ai_agent")
    assert second["version"] == 1
    assert second["data"]["direction_variants"]["ai_agent"]["note"] == "agent 方向"


def test_generate_variant_unknown_direction_raises(store):
    _save_profile(store)
    with pytest.raises(ValueError):
        profile_service.CandidateProfileService().generate_direction_variant(store, "frontend")


def test_get_direction_variant_returns_reordered_view(store):
    _save_profile(store)
    svc = profile_service.CandidateProfileService()
    fake_variant = normalize_variant({
        "target_role": "AI Agent 开发",
        "highlight_projects": ["RAG 问答平台"],
        "skill_order": ["AI 应用"],
    })
    monkey_latest = fake_variant

    class _Stub(profile_service.CandidateProfileService):
        def load_latest(self, conversation_id):
            profile = super().load_latest(conversation_id)
            profile["data"] = {**profile["data"], "direction_variants": {"ai_agent": monkey_latest}}
            return profile

    view = _Stub().get_direction_variant(store, "ai_agent")
    assert view["direction"] == "ai_agent"
    assert [p["name"] for p in view["data"]["projects"]] == ["RAG 问答平台", "企业官网", "后端网关"]
    assert "direction_variants" not in view["data"]

    # 档案本体未被改动
    raw = svc.load_latest(store)
    assert [p["name"] for p in raw["data"]["projects"]] == ["企业官网", "RAG 问答平台", "后端网关"]


def test_get_direction_variant_missing_raises(store):
    _save_profile(store)
    with pytest.raises(ValueError):
        profile_service.CandidateProfileService().get_direction_variant(store, "ai_fullstack")


def test_extract_profile_with_direction_attaches_variant(store, monkeypatch):
    """extract 带 direction：变体挂进 data_json.direction_variants；变体失败不阻断。"""
    svc = profile_service.CandidateProfileService()

    monkeypatch.setattr(
        profile_service, "collect_resume_materials",
        lambda conversation_id, **kwargs: {
            "document_id": "doc_1", "original_name": "简历.pdf",
            "resume_text": "张三 深圳大学", "jd_brief": "",
            "speech_text": "", "from_conversation": False,
        },
    )

    class _FakeLLM:
        def invoke(self, messages):
            class _Resp:
                content = json.dumps({
                    **{k: v for k, v in _full_data().items() if k != "direction_variants"},
                }, ensure_ascii=False)
            return _Resp()

    monkeypatch.setattr(profile_service, "build_chat_llm", lambda model, **kwargs: _FakeLLM())
    monkeypatch.setattr(
        profile_service, "generate_variant",
        lambda data, direction, model: (normalize_variant({"target_role": "Python 后端"}), 0.3),
    )

    result = svc.extract_profile(store, direction="python_backend")
    assert result["data"]["direction_variants"]["python_backend"]["target_role"] == "Python 后端"
    assert "variant" in result["stages"]


def test_load_direction_variants_tolerates_dirty_json():
    assert load_direction_variants(None) == {}
    assert load_direction_variants("{bad") == {}
    assert load_direction_variants('{"a":1}') == {"a": 1}
