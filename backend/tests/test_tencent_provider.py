"""腾讯云 TokenHub 通道（第二条 provider）单元测试。

不依赖网络：只验证工厂的分流、参数拼装与配置护栏。
真实可用性（六个模型都能 tool_call / 流式）在 2026-11-18 手工实测过，
结论写进了 config.py 的注释与 llm_factory 的模块 docstring。
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.core.llm_factory import (
    CompatibleFallbackChatModel,
    PROVIDER_DASHSCOPE_COMPAT,
    PROVIDER_DASHSCOPE_NATIVE,
    PROVIDER_TENCENT,
    TencentChatModel,
    build_chat_llm,
    resolve_model_provider,
)

TENCENT_MODEL = "hy4"
# 认得 thinking={"type":"disabled"} 的模型
TENCENT_THINKING_OFF_MODEL = "hy4"
# 关不掉思考的模型（传了会被忽略或 400）
TENCENT_THINKING_STUCK_MODEL = "glm-5.3-flash"


@pytest.fixture(autouse=True)
def _clear_factory_cache():
    build_chat_llm.cache_clear()
    yield
    build_chat_llm.cache_clear()


@pytest.fixture(autouse=True)
def _tencent_key(monkeypatch):
    monkeypatch.setattr(settings, "tencent_tokenhub_api_key", "sk-test-tencent", raising=False)
    monkeypatch.setattr(settings, "dashscope_api_key", "sk-test-dashscope", raising=False)


@pytest.fixture(autouse=True)
def _restore_model_list(monkeypatch):
    """生产清单已清空（2026-12-22）；这里显式填回以验证通道代码本身仍可用。"""
    monkeypatch.setattr(
        settings,
        "tencent_tokenhub_models",
        [
            "hy4",
            "hy3",
            "hy4-flash",
            "glm-5.3-flash",
            "deepseek/deepseek-flash",
            "minimax-m3.1-flash",
        ],
        raising=False,
    )


# ---------------------------------------------------------------------------
# 1. provider 解析
# ---------------------------------------------------------------------------

def test_resolve_model_provider_three_ways():
    assert resolve_model_provider("qwen-plus") == PROVIDER_DASHSCOPE_NATIVE
    assert resolve_model_provider("qwen3.8-max") == PROVIDER_DASHSCOPE_COMPAT
    for model in settings.tencent_tokenhub_models:
        assert resolve_model_provider(model) == PROVIDER_TENCENT
    # 未知模型按百炼原生处理（与改动前一致：不在兼容清单就走 ChatTongyi）
    assert resolve_model_provider("some-unknown-model") == PROVIDER_DASHSCOPE_NATIVE
    assert resolve_model_provider("") == PROVIDER_DASHSCOPE_NATIVE


# ---------------------------------------------------------------------------
# 2. 客户端构造
# ---------------------------------------------------------------------------

def test_tencent_model_uses_own_base_url_and_key():
    llm = build_chat_llm(TENCENT_MODEL)
    assert isinstance(llm, TencentChatModel)
    assert str(llm.openai_api_base).rstrip("/") == settings.tencent_tokenhub_base_url.rstrip("/")
    assert llm.openai_api_key.get_secret_value() == "sk-test-tencent"
    # 模型名里的斜杠（deepseek/deepseek-flash）要原样保留，不能被 URL 拼接改写
    slash_llm = build_chat_llm("deepseek/deepseek-flash")
    assert slash_llm.model_name == "deepseek/deepseek-flash"


def test_tencent_channel_never_falls_back():
    """管理员选项按「不降级」交付：链条恒为自身，不会静默跨到百炼模型。"""
    llm = build_chat_llm(TENCENT_MODEL)
    assert llm.fallback_models == []
    assert llm._model_chain == [TENCENT_MODEL]


def test_dashscope_chain_excludes_tencent_models(monkeypatch):
    """即使有人把腾讯模型写进 LLM_FALLBACK_MODELS，也不能挂到百炼链上。"""
    monkeypatch.setattr(
        settings,
        "llm_fallback_models",
        ["hy4", "qwen3.8-flash"],
        raising=False,
    )
    llm = build_chat_llm("qwen3.8-max")
    assert isinstance(llm, CompatibleFallbackChatModel)
    assert llm.fallback_models == ["qwen3.8-flash"]


def test_missing_tencent_key_raises(monkeypatch):
    monkeypatch.setattr(settings, "tencent_tokenhub_api_key", "", raising=False)
    monkeypatch.delenv("TENCENT_TOKENHUB_API_KEY", raising=False)
    with pytest.raises(ValueError, match="TENCENT_TOKENHUB_API_KEY"):
        build_chat_llm(TENCENT_MODEL)


# ---------------------------------------------------------------------------
# 3. 思考参数：两条通道写法不同，不能混用
# ---------------------------------------------------------------------------

def test_tencent_thinking_disabled_uses_thinking_type():
    llm = build_chat_llm(TENCENT_THINKING_OFF_MODEL, enable_thinking=False)
    assert llm.extra_body == {"thinking": {"type": "disabled"}}
    # 百炼那套参数在腾讯通道完全无效，不能顺手带上
    assert "enable_thinking" not in (llm.extra_body or {})


def test_tencent_thinking_on_does_not_send_param():
    """腾讯通道没有「显式开启」的写法（默认就开），传 True 应不下传。"""
    llm = build_chat_llm(TENCENT_MODEL, enable_thinking=True)
    assert llm.extra_body is None


def test_tencent_model_that_cannot_disable_thinking_sends_nothing():
    """glm / minimax 带上 thinking 字段会被忽略或 400，所以宁可不传。"""
    llm = build_chat_llm(TENCENT_THINKING_STUCK_MODEL, enable_thinking=False)
    assert llm.extra_body is None


def test_dashscope_thinking_param_unchanged():
    """百炼兼容链路行为不变：qwen3 系仍走 enable_thinking。"""
    llm = build_chat_llm("qwen3.8-max", enable_thinking=False)
    assert llm.extra_body == {"enable_thinking": False}
    # 非 qwen3 模型不下传
    llm2 = build_chat_llm("deepseek-v4.1-flash", enable_thinking=False)
    assert llm2.extra_body is None


# ---------------------------------------------------------------------------
# 4. max_tokens 兜底：关不掉思考时小预算会被思考吃光
# ---------------------------------------------------------------------------

def test_max_tokens_raised_when_thinking_cannot_be_disabled():
    """实测 hy4 max_tokens=200 → out=190 / content=""，必须抬高到下限。"""
    llm = build_chat_llm(TENCENT_THINKING_STUCK_MODEL, enable_thinking=False, max_tokens=200)
    assert llm.max_tokens == settings.tencent_reasoning_min_max_tokens


def test_max_tokens_untouched_when_unlimited():
    """None = 不限制，强加下限会把简历 HTML 这类长输出截断。"""
    llm = build_chat_llm(TENCENT_THINKING_STUCK_MODEL, enable_thinking=False, max_tokens=None)
    assert llm.max_tokens is None


def test_max_tokens_kept_when_thinking_can_be_disabled():
    llm = build_chat_llm(TENCENT_THINKING_OFF_MODEL, enable_thinking=False, max_tokens=200)
    assert llm.max_tokens == 200


def test_max_tokens_kept_when_caller_did_not_ask_to_disable_thinking():
    """没要求关思考时不该替调用方放大预算（那是行为变更不是兜底）。"""
    llm = build_chat_llm(TENCENT_THINKING_STUCK_MODEL, max_tokens=200)
    assert llm.max_tokens == 200


# ---------------------------------------------------------------------------
# 5. 流式计量
# ---------------------------------------------------------------------------

def test_streaming_enables_stream_usage():
    llm = build_chat_llm(TENCENT_MODEL, streaming=True)
    assert llm.stream_usage is True
    # 非流式不该带 include_usage 相关的开关
    llm2 = build_chat_llm(TENCENT_MODEL, streaming=False)
    assert llm2.stream_usage is None
