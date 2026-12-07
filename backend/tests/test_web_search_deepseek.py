"""DeepSeek 官方 Search API 工具测试。"""

from __future__ import annotations

from unittest.mock import MagicMock

import requests

from app.core.config import settings
from app.tools.web_search import DEEPSEEK_SEARCH_URL, WebSearchTool


def _response(payload, status_code=200):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload
    if status_code >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
    else:
        response.raise_for_status.return_value = None
    return response


def test_unconfigured_key_returns_error_without_network(monkeypatch):
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    post = MagicMock()
    monkeypatch.setattr("app.tools.web_search.requests.post", post)

    result = WebSearchTool()._run(query="DeepSeek 搜索")

    assert "未配置 DEEPSEEK_API_KEY" in result
    post.assert_not_called()


def test_search_uses_official_endpoint_and_formats_results(monkeypatch):
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-test")
    post = MagicMock(
        return_value=_response(
            {
                "results": [
                    {
                        "title": "DeepSeek Search",
                        "url": "https://api-docs.deepseek.com/guides/search/",
                        "summary": "官方搜索接口说明。",
                        "snippet": "短摘要",
                        "site_name": "DeepSeek Docs",
                        "published_date": "2026-10-17",
                    }
                ]
            }
        )
    )
    monkeypatch.setattr("app.tools.web_search.requests.post", post)

    result = WebSearchTool()._run(query="DeepSeek Search")

    post.assert_called_once()
    args, kwargs = post.call_args
    assert args == (DEEPSEEK_SEARCH_URL,)
    assert kwargs["headers"]["Authorization"] == "Bearer sk-test"
    assert kwargs["json"] == {"query": "DeepSeek Search", "count": 10, "need_content": False}
    assert kwargs["timeout"] == 30
    assert "DeepSeek Search" in result
    assert "官方搜索接口说明" in result
    assert "https://api-docs.deepseek.com/guides/search/" in result


def test_empty_results_return_friendly_text(monkeypatch):
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-test")
    monkeypatch.setattr("app.tools.web_search.requests.post", MagicMock(return_value=_response({"results": []})))

    assert WebSearchTool()._run(query="no results") == "未检索到相关网页结果。"


def test_http_error_returns_status_and_message(monkeypatch):
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-test")
    response = _response({"error": {"message": "invalid key"}}, status_code=401)
    monkeypatch.setattr("app.tools.web_search.requests.post", MagicMock(return_value=response))

    result = WebSearchTool()._run(query="test")

    assert "HTTP 401" in result
    assert "invalid key" in result


def test_long_query_is_truncated_to_api_limit(monkeypatch):
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-test")
    post = MagicMock(return_value=_response({"results": []}))
    monkeypatch.setattr("app.tools.web_search.requests.post", post)

    WebSearchTool()._run(query="x" * 200)

    assert len(post.call_args.kwargs["json"]["query"]) == 128
