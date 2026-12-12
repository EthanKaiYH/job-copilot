"""进程级对话限流与工具执行。超时只停止等待，实际退出后才归还容量。"""
from __future__ import annotations

import concurrent.futures
import contextvars
import logging
import threading
from contextlib import contextmanager
from functools import wraps

from app.core.config import settings
from app.core.perf_trace import span
from app.core.stream_lifecycle import current_stream_lifecycle
from app.repositories import DatabaseManager
from app.services.agent_budget import AgentBudget

logger = logging.getLogger(__name__)
_chat_slots = threading.BoundedSemaphore(settings.chat_max_concurrency)


@contextmanager
def _chat_slot(streaming):
    if not _chat_slots.acquire(blocking=False):
        raise ValueError("当前对话数量已达上限，请稍后重试")
    # SSE 可能跨线程迭代，断线清理由请求显式执行，不能依赖生成器 GC。
    slots = _chat_slots
    lifecycle = current_stream_lifecycle() if streaming else None
    if lifecycle is not None:
        lifecycle.register(lambda reason: slots.release())
    try:
        yield
    finally:
        if lifecycle is None:
            slots.release()


def limit_chat(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        with _chat_slot(False):
            return fn(*args, **kwargs)
    return call


def limit_stream(fn):
    @wraps(fn)
    def stream(*args, **kwargs):
        with _chat_slot(True):
            yield from fn(*args, **kwargs)
    return stream


class ToolPool:
    """提交前申请名额，避免 ThreadPoolExecutor 内部队列无限增长。"""

    def __init__(self, size):
        self.slots = threading.BoundedSemaphore(size)
        self.executor = concurrent.futures.ThreadPoolExecutor(size, thread_name_prefix="agent-tool")

    def submit(self, tool, args):
        if not self.slots.acquire(blocking=False):
            return None
        try:
            ctx = contextvars.copy_context()
            future = self.executor.submit(ctx.run, self._invoke, tool, args)
        except BaseException:
            self.slots.release()
            raise
        future.add_done_callback(lambda _: self.slots.release())
        return future

    @staticmethod
    def _invoke(tool, args):
        try:
            return tool.invoke(args)
        finally:
            DatabaseManager.remove_session()


_pool = ToolPool(settings.tool_pool_size)

# 单工具超时的固有限制：Python 线程无法强杀，超时放弃等待后，该工具线程仍会
# 在后台把调用跑完（结果被丢弃）。为防止慢工具被反复触发把线程拖爆，这里按
# 工具名维护"放弃中"线程计数：同一工具已有 _ABANDONED_THREAD_LIMIT 个在后台时，
# 新调用直接返回"工具暂时不可用"。线程真正结束时（done callback）计数减一。
_ABANDONED_TOOL_THREADS: dict[str, int] = {}
_ABANDONED_LOCK = threading.Lock()
_ABANDONED_THREAD_LIMIT = 2


def _release_abandoned_tool_thread(name: str) -> None:
    with _ABANDONED_LOCK:
        count = _ABANDONED_TOOL_THREADS.get(name, 0)
        if count <= 1:
            _ABANDONED_TOOL_THREADS.pop(name, None)
        else:
            _ABANDONED_TOOL_THREADS[name] = count - 1


def _resolve_tool_timeout(budget: AgentBudget | None) -> float:
    """单工具超时秒数；0 = 不设超时。"""
    if budget is None:
        if not settings.agent_budget_enabled:
            return 0
        return float(settings.agent_tool_timeout_seconds)
    timeout = float(budget.tool_timeout_s)
    remaining = budget.remaining_s()
    if timeout > 0 and remaining is not None and remaining < timeout:
        # 整轮 deadline 比 per-call 超时更紧时以 deadline 为准；
        # 已过临界点时保底 0.05s，避免归零被误判成"不设超时"反而挂死
        timeout = max(remaining, 0.05)
    return timeout


def execute_tool(tool_dic, tool_call: dict, budget: AgentBudget | None = None) -> tuple[str, bool]:
    name = tool_call.get("name") or ""
    tool = tool_dic.get(name)
    if tool is None:
        return f"工具不存在：{name}", True
    timeout = _resolve_tool_timeout(budget)
    try:
        with span(f"tool.{name}"):
            with _ABANDONED_LOCK:
                if timeout > 0 and _ABANDONED_TOOL_THREADS.get(name, 0) >= _ABANDONED_THREAD_LIMIT:
                    return "工具暂时不可用（前序调用仍在后台运行）", True
            future = _pool.submit(tool, tool_call.get("args"))
            if future is None:
                return "工具暂时不可用（并发已满），请稍后重试", True
            try:
                return future.result(timeout=timeout if timeout > 0 else None), False
            except concurrent.futures.TimeoutError:
                if future.done():
                    # 工具本身也可能抛 TimeoutError，不能误计为遗留线程。
                    return future.result(), False
                with _ABANDONED_LOCK:
                    _ABANDONED_TOOL_THREADS[name] = _ABANDONED_TOOL_THREADS.get(name, 0) + 1
                future.add_done_callback(lambda _: _release_abandoned_tool_thread(name))
                return f"工具超时：{name} 超过 {timeout:g} 秒未返回，已放弃等待。请换一种方式或缩小任务。", True
    except Exception as exc:
        logger.warning("工具 %s 执行异常: %s", name, exc)
        return f"工具执行失败：{exc}", True
