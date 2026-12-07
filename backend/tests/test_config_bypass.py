"""ISSUE-02：清理绕过 Settings 的读取点后的行为验证。

- tools/web_search.py 改读 settings.deepseek_api_key：未配置时返回错误文本（不联网）；
- utils/api_key_checker._get_api_key 改以 settings 为准：来源描述与优先级
  （环境变量 > .env），config_dev 兜底已删除。
"""

from __future__ import annotations

from app.core.config import settings


def test_web_search_unconfigured_returns_error_text(monkeypatch):
    from app.tools.web_search import WebSearchTool

    monkeypatch.setattr(settings, "deepseek_api_key", "")
    result = WebSearchTool()._run(query="Python 3.12 新特性")
    assert "未配置 DEEPSEEK_API_KEY" in result


def test_get_api_key_prefers_env_variable(monkeypatch):
    from app.utils.api_key_checker import _get_api_key

    monkeypatch.setattr(settings, "dashscope_api_key", "sk-from-dotenv-123456")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-from-envvar-123456")

    key, masked, sources = _get_api_key()

    assert key == "sk-from-envvar-123456"
    assert sources == ["环境变量 DASHSCOPE_API_KEY"]
    # _mask_key 只回显前缀与长度，不回显尾部（防离线爆破验证位）
    assert masked.startswith("sk-f") and "****" in masked and "envvar" not in masked


def test_get_api_key_falls_back_to_settings(monkeypatch):
    from app.utils.api_key_checker import _get_api_key

    monkeypatch.setattr(settings, "dashscope_api_key", "sk-from-dotenv-123456")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)

    key, _, sources = _get_api_key()

    assert key == "sk-from-dotenv-123456"
    assert sources == [".env（由 Settings 加载）"]


def test_get_api_key_unconfigured(monkeypatch):
    from app.utils.api_key_checker import _get_api_key

    monkeypatch.setattr(settings, "dashscope_api_key", "")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)

    key, masked, sources = _get_api_key()

    assert key is None
    assert masked == "--未配置--"
    assert sources == []


def test_check_all_report_mentions_env_not_config_dev(monkeypatch):
    """第 216 行附近的报错文案：config_dev.py（不存在的 Flask 原型遗留）→ .env。"""
    from app.utils.api_key_checker import check_all

    monkeypatch.setattr(settings, "dashscope_api_key", "")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)

    report = check_all()

    assert not report.all_passed
    assert "config_dev" not in report.results[0].message
    assert ".env" in report.results[0].message
