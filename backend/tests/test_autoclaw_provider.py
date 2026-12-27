"""AutoClaw 本地桥梁（ollama 18880 / llamacpp 18879，第三、四条 provider）单元测试。

不依赖网络：只验证工厂的分流、base_url/api_key 拼装、白名单与「不降级」口径。
真实链路（function-calling / 流式 usage / 思考内容）在 2026-11-29 对同源代码的
18879 桥（llamacpp 车道）手工实测过，结论写进了 config.py 的注释与
llm_factory 的模块 docstring。
"""

from __future__ import annotations

import pytest

from app.core.config import AUTOCLAW_LLAMACPP_PREFIX, settings
from app.core.llm_factory import (
    AutoclawChatModel,
    CompatibleFallbackChatModel,
    PROVIDER_AUTOCLAW,
    PROVIDER_AUTOCLAW_LLAMACPP,
    PROVIDER_DASHSCOPE_COMPAT,
    PROVIDER_DASHSCOPE_NATIVE,
    PROVIDER_TENCENT,
    build_chat_llm,
    resolve_model_provider,
)
from app.core.model_policy import ROLE_ADMIN, ROLE_USER, allowed_models, resolve_model

AUTOCLAW_MODEL = "zai_glm-5.3-flash"
AUTOCLAW_FLAGSHIP = "zai_glm-x-preview"
LLAMACPP_MODEL = f"{AUTOCLAW_LLAMACPP_PREFIX}{AUTOCLAW_MODEL}"


@pytest.fixture(autouse=True)
def _clear_factory_cache():
    build_chat_llm.cache_clear()
    yield
    build_chat_llm.cache_clear()


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setattr(settings, "autoclaw_ollama_api_key", "sk-test-autoclaw", raising=False)
    monkeypatch.setattr(settings, "autoclaw_llamacpp_api_key", "sk-test-llamacpp", raising=False)
    monkeypatch.setattr(settings, "dashscope_api_key", "sk-test-dashscope", raising=False)
    monkeypatch.setattr(settings, "tencent_tokenhub_api_key", "sk-test-tencent", raising=False)


@pytest.fixture(autouse=True)
def _restore_model_lists(monkeypatch):
    """生产清单已清空（2026-12-22）；这里显式填回以验证通道代码本身仍可用。"""
    base = [
        "zai_glm-5.3-flash",
        "zai_glm-x-preview",
        "zai_glm-5.3-flashx-legal",
        "zaicoding_glm-5.3",
        "zai_auto",
        "zai_auto-fast",
    ]
    monkeypatch.setattr(settings, "autoclaw_ollama_models", base, raising=False)
    monkeypatch.setattr(
        settings,
        "autoclaw_llamacpp_models",
        [f"{AUTOCLAW_LLAMACPP_PREFIX}{m}" for m in base],
        raising=False,
    )
    monkeypatch.setattr(
        settings, "tencent_tokenhub_models", ["hy4", "glm-5.3-flash"], raising=False
    )


# ---------------------------------------------------------------------------
# 1. provider 解析
# ---------------------------------------------------------------------------

def test_autoclaw_models_resolve_to_own_provider():
    for model in settings.autoclaw_ollama_models:
        assert resolve_model_provider(model) == PROVIDER_AUTOCLAW
    for model in settings.autoclaw_llamacpp_models:
        assert resolve_model_provider(model) == PROVIDER_AUTOCLAW_LLAMACPP


def test_other_channels_unchanged():
    assert resolve_model_provider("qwen-plus") == PROVIDER_DASHSCOPE_NATIVE
    assert resolve_model_provider("qwen3.8-max") == PROVIDER_DASHSCOPE_COMPAT
    assert resolve_model_provider("hy4") == PROVIDER_TENCENT


def test_tencent_and_autoclaw_glm_ids_do_not_collide():
    """腾讯的 glm-5.3-flash 与 AutoClaw 的 zai_glm-5.3-flash 是两个通道的两个模型。"""
    assert resolve_model_provider("glm-5.3-flash") == PROVIDER_TENCENT
    assert resolve_model_provider(AUTOCLAW_MODEL) == PROVIDER_AUTOCLAW
    # 两台 AutoClaw 桥暴露同一批模型 id，靠前缀区分车道
    assert resolve_model_provider(LLAMACPP_MODEL) == PROVIDER_AUTOCLAW_LLAMACPP
    assert LLAMACPP_MODEL not in settings.autoclaw_ollama_models


# ---------------------------------------------------------------------------
# 2. 客户端构造
# ---------------------------------------------------------------------------

def test_autoclaw_model_uses_bridge_base_url_and_key():
    llm = build_chat_llm(AUTOCLAW_MODEL)
    assert isinstance(llm, AutoclawChatModel)
    assert str(llm.openai_api_base).rstrip("/") == settings.autoclaw_ollama_base_url.rstrip("/")
    assert llm.openai_api_key.get_secret_value() == "sk-test-autoclaw"


def test_llamacpp_model_uses_18879_and_strips_prefix():
    """llamacpp 车道：换端口、换 key，并且前缀不能发给桥（桥上只认 zai_*）。"""
    llm = build_chat_llm(LLAMACPP_MODEL)
    assert isinstance(llm, AutoclawChatModel)
    assert str(llm.openai_api_base).rstrip("/") == settings.autoclaw_llamacpp_base_url.rstrip("/")
    assert llm.openai_api_key.get_secret_value() == "sk-test-llamacpp"
    assert llm.model_name == AUTOCLAW_MODEL
    assert llm._model_chain == [AUTOCLAW_MODEL]


def test_two_lanes_are_independent_clients():
    """同一模型的两种车道写法必须是两个客户端实例，不能命中同一个 lru_cache 项。"""
    ollama_llm = build_chat_llm(AUTOCLAW_MODEL)
    llamacpp_llm = build_chat_llm(LLAMACPP_MODEL)
    assert ollama_llm is not llamacpp_llm
    assert ollama_llm.openai_api_base != llamacpp_llm.openai_api_base


def test_missing_key_falls_back_to_placeholder(monkeypatch):
    """本机桥不校验 Authorization，但 ChatOpenAI 要求 key 非空。"""
    monkeypatch.setattr(settings, "autoclaw_ollama_api_key", "", raising=False)
    monkeypatch.setattr(settings, "autoclaw_llamacpp_api_key", "", raising=False)
    monkeypatch.delenv("AUTOCLAW_OLLAMA_API_KEY", raising=False)
    monkeypatch.delenv("AUTOCLAW_LLAMACPP_API_KEY", raising=False)
    assert build_chat_llm(AUTOCLAW_FLAGSHIP).openai_api_key.get_secret_value() == "autoclaw-local"
    assert build_chat_llm(LLAMACPP_MODEL).openai_api_key.get_secret_value() == "autoclaw-local"


def test_autoclaw_channel_never_falls_back():
    for model in (AUTOCLAW_MODEL, LLAMACPP_MODEL):
        llm = build_chat_llm(model)
        assert llm.fallback_models == []
        # llamacpp 车道对外是带前缀的 id，发上游时已剥成 zai_*
        assert llm._model_chain == [AUTOCLAW_MODEL if model == LLAMACPP_MODEL else model]


def test_dashscope_chain_excludes_autoclaw_models(monkeypatch):
    """AutoClaw 模型被误写进 LLM_FALLBACK_MODELS 时也不能挂到百炼链上。"""
    monkeypatch.setattr(
        settings,
        "llm_fallback_models",
        [AUTOCLAW_MODEL, LLAMACPP_MODEL, "qwen3.8-flash"],
        raising=False,
    )
    llm = build_chat_llm("qwen3.8-max")
    assert isinstance(llm, CompatibleFallbackChatModel)
    assert llm.fallback_models == ["qwen3.8-flash"]


# ---------------------------------------------------------------------------
# 3. 思考参数：这条通道关不掉思考，一个字段都不该传
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("thinking", [False, True])
@pytest.mark.parametrize("model", [AUTOCLAW_MODEL, LLAMACPP_MODEL])
def test_no_thinking_param_is_sent(model, thinking):
    llm = build_chat_llm(model, enable_thinking=thinking)
    assert llm.extra_body is None


# ---------------------------------------------------------------------------
# 4. 流式计量
# ---------------------------------------------------------------------------

def test_streaming_enables_stream_usage():
    for model in (AUTOCLAW_MODEL, LLAMACPP_MODEL):
        assert build_chat_llm(model, streaming=True).stream_usage is True
        assert build_chat_llm(model, streaming=False).stream_usage is None


# ---------------------------------------------------------------------------
# 5. 角色白名单：只给管理员，普通用户看不到也选不了
# ---------------------------------------------------------------------------

def test_admin_sees_autoclaw_models():
    admin_models = allowed_models(ROLE_ADMIN)
    for model in settings.autoclaw_ollama_models + settings.autoclaw_llamacpp_models:
        assert model in admin_models
    # 四条通道合并后不允许出现重复项
    assert len(admin_models) == len(set(admin_models))


def test_user_never_sees_autoclaw_models():
    user_models = allowed_models(ROLE_USER)
    for model in settings.autoclaw_ollama_models + settings.autoclaw_llamacpp_models:
        assert model not in user_models


def test_user_cannot_select_autoclaw_model():
    for model in (AUTOCLAW_MODEL, LLAMACPP_MODEL):
        with pytest.raises(ValueError):
            resolve_model(ROLE_USER, model)
        assert resolve_model(ROLE_ADMIN, model) == model
