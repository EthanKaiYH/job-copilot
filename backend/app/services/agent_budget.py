"""Agent 工具循环的预算对象（ISSUE-05）。

一次请求内的工具循环（流式 `_run_tool_rounds` / 非流式 `_invoke_agent`）共用同一个
实例：调用方在请求开头创建，两条循环共享计数，"整轮"语义才成立——否则收尾轮
（`_MAX_SEAL_ROUNDS` 重开的循环）会各自拿到一份全新预算，上限形同虚设。

所有"上限"字段为 0 表示不限制；`agent_budget_enabled=False` 时 `from_settings`
返回全 0 的无限预算，行为与旧实现一致（总开关，便于回滚）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from app.core.config import settings


@dataclass
class AgentBudget:
    """一次请求内工具循环的时间/次数/Token 预算与计数器。"""

    # —— 上限（0 = 不限）——
    deadline_s: float = 0
    max_model_calls: int = 0
    max_tool_calls: int = 0
    max_tool_calls_per_round: int = 0
    max_total_tokens: int = 0
    tool_timeout_s: float = 0
    # —— 计数器 ——
    started_at: float = field(default_factory=time.monotonic)
    model_calls: int = 0
    tool_calls: int = 0
    tokens: int = 0
    # 首个耗尽原因；空串 = 未耗尽。后续检查只读不写，保证告警说的是第一个触发的限制
    reason: str = ""

    @classmethod
    def from_settings(cls) -> "AgentBudget":
        """按 Settings 组装；开关关闭时返回全 0 的无限预算（= 旧逻辑）。"""
        if not settings.agent_budget_enabled:
            return cls()
        return cls(
            deadline_s=settings.agent_deadline_seconds,
            max_model_calls=settings.agent_max_model_calls,
            max_tool_calls=settings.agent_max_tool_calls,
            max_tool_calls_per_round=settings.agent_max_tool_calls_per_round,
            max_total_tokens=settings.agent_max_total_tokens,
            tool_timeout_s=settings.agent_tool_timeout_seconds,
        )

    def elapsed(self) -> float:
        return time.monotonic() - self.started_at

    def remaining_s(self) -> float | None:
        """距整轮 deadline 的剩余秒数；未设 deadline（0）时返回 None。"""
        if self.deadline_s <= 0:
            return None
        return self.deadline_s - self.elapsed()

    def _exhaust(self, reason: str) -> str:
        if not self.reason:
            self.reason = reason
        return reason

    def check_before_model(self) -> str:
        """模型调用前检查。命中返回原因文案并记录首因；未命中返回空串。"""
        remaining = self.remaining_s()
        if remaining is not None and remaining <= 0:
            return self._exhaust("整轮时限已到")
        if self.max_model_calls > 0 and self.model_calls >= self.max_model_calls:
            return self._exhaust("模型调用次数已达上限")
        if self.max_total_tokens > 0 and self.tokens >= self.max_total_tokens:
            return self._exhaust("Token 预算已用完")
        return ""

    def check_before_tool(self) -> str:
        """工具执行前检查。命中返回原因文案并记录首因；未命中返回空串。"""
        remaining = self.remaining_s()
        if remaining is not None and remaining <= 0:
            return self._exhaust("整轮时限已到")
        if self.max_tool_calls > 0 and self.tool_calls >= self.max_tool_calls:
            return self._exhaust("工具调用次数已达上限")
        return ""

    def note_model_call(self, response) -> None:
        self.model_calls += 1
        self.tokens += self._count_tokens(response)

    def note_tool_call(self) -> None:
        self.tool_calls += 1

    @staticmethod
    def _count_tokens(response) -> int:
        """一次模型响应的 token 计入量。

        优先读 `usage_metadata`（langchain 标准字段）；取不到时按字符数粗估：
        普通文本 ≈1.5 字符/token，工具参数 JSON 更稀疏按 ≈2 字符/token。
        这是预算护栏用的粗估，不是计量口径（计量见 core/llm_usage）。
        单测里的 AIMessage 的 usage_metadata 通常是 None，不能因此报错。
        """
        usage = getattr(response, "usage_metadata", None)
        if isinstance(usage, dict):
            total = usage.get("total_tokens")
            if isinstance(total, int) and total > 0:
                return total
            total = (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)
            if isinstance(total, int) and total > 0:
                return total
        content = getattr(response, "content", "")
        estimate = int(len(str(content)) / 1.5)
        tool_calls = getattr(response, "tool_calls", None)
        if isinstance(tool_calls, list):
            for call in tool_calls:
                args = call.get("args") if isinstance(call, dict) else None
                estimate += int(len(str(args)) / 2)
        return estimate
