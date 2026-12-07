from typing import Any, Type

import requests
from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field

from app.core.config import settings

DEEPSEEK_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
DEEPSEEK_SEARCH_COUNT = 10
DEEPSEEK_SEARCH_TIMEOUT = 30


class WebSearchInput(BaseModel):
    query: str = Field(description="需要搜索的关键词或问题")


class WebSearchTool(BaseTool):
    """基于 DeepSeek 官方搜索引擎的网页搜索工具。"""

    name: str = "web_search_tool"
    description: str = "当需要查询最新网页信息、新闻、官网说明或互联网资料时使用该工具"
    args_schema: Type[BaseModel] = WebSearchInput

    @staticmethod
    def _error_detail(response: requests.Response) -> str:
        try:
            payload = response.json()
        except ValueError:
            return ""
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict):
            return str(error.get("message") or "").strip()
        if error:
            return str(error).strip()
        return str(payload.get("message") or "").strip() if isinstance(payload, dict) else ""

    def _run(self, *args: Any, **kwargs: Any) -> str:
        query = (kwargs.get("query") or "").strip()
        if not query:
            return "错误：缺少搜索关键词 query。"

        # 官方 Search API 的 query 上限为 128 个字符。
        query = query[:128]
        api_key = settings.deepseek_api_key
        if not api_key:
            return "错误：未配置 DEEPSEEK_API_KEY，无法执行网页搜索。"

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        payload = {
            "query": query,
            "count": DEEPSEEK_SEARCH_COUNT,
            "need_content": False,
        }

        try:
            response = requests.post(
                DEEPSEEK_SEARCH_URL,
                headers=headers,
                json=payload,
                timeout=DEEPSEEK_SEARCH_TIMEOUT,
            )
            response.raise_for_status()
            result = response.json()
        except requests.HTTPError as exc:
            response = exc.response
            status = response.status_code if response is not None else "unknown"
            detail = self._error_detail(response) if response is not None else ""
            suffix = f" {detail}" if detail else ""
            return f"搜索接口返回错误: HTTP {status}{suffix}"
        except requests.RequestException as exc:
            return f"搜索时发生网络错误: {exc}"
        except ValueError as exc:
            return f"搜索结果解析失败: {exc}"

        records = (result.get("results") or []) if isinstance(result, dict) else []
        if not records:
            return "未检索到相关网页结果。"

        snippets = []
        for index, item in enumerate(records[:5], start=1):
            if not isinstance(item, dict):
                continue
            title = item.get("title") or "无标题"
            summary = item.get("summary") or item.get("snippet") or item.get("content") or "无摘要"
            url = item.get("url") or ""
            date = item.get("published_date") or item.get("published_at") or item.get("date") or ""
            site = item.get("site_name") or ""

            entry = f"[{index}] {title}"
            if site:
                entry += f"（{site}）"
            entry += f"\n{summary}"
            if date:
                entry += f"\n时间: {date}"
            if url:
                entry += f"\n链接: {url}"
            snippets.append(entry)

        return "\n\n".join(snippets) if snippets else "未检索到相关网页结果。"
