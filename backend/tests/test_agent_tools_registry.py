"""工具注册表快照测试（ISSUE-12）。

锁住两件事：
1. multiply_tool 删除后，注册表是确定的 9 个工具；
2. 系统提示里提到的每个工具名都在注册表里——防止以后再出现
   "提示里有、注册里没有"（模型会去调一个不存在的工具）。
"""

from __future__ import annotations

import re
from unittest.mock import MagicMock

from app.services.conversation_chat_service import (
    ConversationChatService,
    build_agent_system_prompt,
)


def _make_service():
    """真实构造工具注册表：build_chat_llm 桩掉，避免创建真实 LLM 客户端。"""
    from app.services import conversation_chat_service as ccs

    original = ccs.build_chat_llm
    ccs.build_chat_llm = lambda **kwargs: MagicMock()
    try:
        svc = ConversationChatService(
            conversation_store_service=MagicMock(), document_index_service=MagicMock()
        )
        svc._ensure_initialized()
    finally:
        ccs.build_chat_llm = original
    return svc


def test_registry_has_nine_tools_without_multiply():
    svc = _make_service()
    assert len(svc.tools) == 9
    assert "multiply_tool" not in svc.tool_dic


def test_system_prompt_tools_are_all_registered():
    svc = _make_service()
    prompt = build_agent_system_prompt()
    # 系统提示的"可用工具"清单：形如 "- web_search_tool：搜索最新网页信息"
    mentioned = set(re.findall(r"^- ([a-z_]+)：", prompt, flags=re.MULTILINE))
    assert mentioned, "未能从系统提示中解析出工具清单"
    missing = mentioned - set(svc.tool_dic)
    assert not missing, f"系统提示提到但注册表里没有的工具：{sorted(missing)}"
