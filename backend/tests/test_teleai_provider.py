"""中国电信天翼（TeleAI）通道（第五条 provider）单元测试。

不依赖网络：只验证工厂分流、base_url/api_key 拼装、思考参数与「不降级」口径。
真实链路（1M 上下文 / tool_call / 流式 usage / 关思考生效）在 2026-11-30
用 .env 里的真实 Key 手工实测过，结论写进了 config.py 的注释与
llm_factory 的模块 docstring。

与腾讯通道的差别只有两处，也在这里断言：
1. 它对普通用户开放（model_policy.USER_SELECTABLE_MODELS）；
2. 关思考真的生效，所以没有腾讯那套 max_tokens 抬高兜底。
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.core.llm_factory import (
    CompatibleFallbackChatModel,
    PROVIDER_DASHSCOPE_COMPAT,
    PROVIDER_DASHSCOPE_NATIVE,
    PROVIDER_TELEAI,
    PROVIDER_TENCENT,
    TeleaiChatModel,
    build_chat_llm,
    resolve_model_provider,
)
from app.core.model_policy import ROLE_ADMIN, ROLE_USER, allowed_models, resolve_model

TELEAI_MODEL = "xing4.1-preview"


@pytest.fixture(autouse=True)
def _clear_factory_cache():
    build_chat_llm.cache_clear()
    yield
    build_chat_llm.cache_clear()


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setattr(settings, "teleai_api_key", "sk-test-teleai", raising=False)
    monkeypatch.setattr(settings, "dashscope_api_key", "sk-test-dashscope", raising=False)
    monkeypatch.setattr(settings, "tencent_tokenhub_api_key", "sk-test-tencent", raising=False)
    # 腾讯清单生产默认已清空；provider 分流断言需要一个已知的腾讯模型名
    monkeypatch.setattr(settings, "tencent_tokenhub_models", ["hy4"], raising=False)


# ---------------------------------------------------------------------------
# 1. provider 解析
# ---------------------------------------------------------------------------

def test_teleai_models_resolve_to_own_provider():
    for model in settings.teleai_models:
        assert resolve_model_provider(model) == PROVIDER_TELEAI
    # 其余通道不受影响（新增分支不能吞掉别人的模型）
    assert resolve_model_provider("qwen3.8-max") == PROVIDER_DASHSCOPE_COMPAT
    assert resolve_model_provider("qwen-plus") == PROVIDER_DASHSCOPE_NATIVE
    assert resolve_model_provider("hy4") == PROVIDER_TENCENT
    assert resolve_model_provider("some-unknown-model") == PROVIDER_DASHSCOPE_NATIVE


# ---------------------------------------------------------------------------
# 2. 客户端构造
# ---------------------------------------------------------------------------

def test_teleai_model_uses_own_base_url_and_key():
    llm = build_chat_llm(TELEAI_MODEL)
    assert isinstance(llm, TeleaiChatModel)
    assert str(llm.openai_api_base).rstrip("/") == settings.teleai_base_url.rstrip("/")
    assert llm.openai_api_key.get_secret_value() == "sk-test-teleai"
    assert llm.model_name == TELEAI_MODEL


def test_teleai_channel_never_falls_back():
    """不降级：跨 provider 切换要换 base_url/api_key，混链会把模型名发错网关。"""
    llm = build_chat_llm(TELEAI_MODEL)
    assert llm.fallback_models == []
    assert llm._model_chain == [TELEAI_MODEL]


def test_dashscope_chain_excludes_teleai_models(monkeypatch):
    """即使有人把天翼模型写进 LLM_FALLBACK_MODELS，也不能挂到百炼链上。"""
    monkeypatch.setattr(
        settings,
        "llm_fallback_models",
        [TELEAI_MODEL, "qwen3.8-flash"],
        raising=False,
    )
    llm = build_chat_llm("qwen3.8-max")
    assert isinstance(llm, CompatibleFallbackChatModel)
    assert llm.fallback_models == ["qwen3.8-flash"]


def test_missing_teleai_key_raises(monkeypatch):
    monkeypatch.setattr(settings, "teleai_api_key", "", raising=False)
    monkeypatch.delenv("TELEAI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="TELEAI_API_KEY"):
        build_chat_llm(TELEAI_MODEL)


# ---------------------------------------------------------------------------
# 3. 思考参数（实测 thinking={"type":"disabled"} 生效）
# ---------------------------------------------------------------------------

def test_teleai_thinking_disabled_uses_thinking_type():
    llm = build_chat_llm(TELEAI_MODEL, enable_thinking=False)
    assert llm.extra_body == {"thinking": {"type": "disabled"}}
    # 百炼那套 enable_thinking 在本通道也认，但统一只用一种写法
    assert "enable_thinking" not in (llm.extra_body or {})


def test_teleai_thinking_on_does_not_send_param():
    llm = build_chat_llm(TELEAI_MODEL, enable_thinking=True)
    assert llm.extra_body is None


def test_teleai_does_not_raise_max_tokens():
    """关思考有效 → 不需要腾讯那套「抬高 max_tokens 兜住正文」。"""
    llm = build_chat_llm(TELEAI_MODEL, enable_thinking=False, max_tokens=200)
    assert llm.max_tokens == 200


# ---------------------------------------------------------------------------
# 4. 流式计量
# ---------------------------------------------------------------------------

def test_streaming_enables_stream_usage():
    llm = build_chat_llm(TELEAI_MODEL, streaming=True)
    assert llm.stream_usage is True
    llm2 = build_chat_llm(TELEAI_MODEL, streaming=False)
    assert llm2.stream_usage is None


# ---------------------------------------------------------------------------
# 5. 白名单：对所有账号开放
# ---------------------------------------------------------------------------

def test_teleai_open_to_every_account():
    """2026-11-30 产品要求：天翼对所有账号开放（含未登录访客）。"""
    for role in (ROLE_USER, ROLE_ADMIN):
        assert TELEAI_MODEL in allowed_models(role)
        assert resolve_model(role, TELEAI_MODEL) == TELEAI_MODEL
    # 开放给用户不等于改默认：普通用户默认仍是 qwen3.8-flash
    assert resolve_model(ROLE_USER, None) == "qwen3.8-flash"
