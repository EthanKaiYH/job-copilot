"""AgentBudget 单元测试 + 两条工具循环的预算行为测试（ISSUE-05）。

直接测循环函数（`_run_tool_rounds` / `_invoke_agent`），不碰数据库；
假模型/假工具的构造方式参照 test_perf_trace 与 test_steering_checkpoint。
流式与非流式用同一组参数化用例（runner 夹具），保证两条循环行为一致。
"""

from __future__ import annotations

import threading
import time
from contextvars import ContextVar
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.core.config import settings
from app.services import agent_runtime
from app.services.agent_budget import AgentBudget
from app.services.conversation_chat_service import ConversationChatService


# ---------------------------------------------------------------------------
# Part 1 · AgentBudget 纯单元测试
# ---------------------------------------------------------------------------


def test_from_settings_reads_all_limits():
    budget = AgentBudget.from_settings()
    assert budget.deadline_s == settings.agent_deadline_seconds
    assert budget.max_model_calls == settings.agent_max_model_calls
    assert budget.max_tool_calls == settings.agent_max_tool_calls
    assert budget.max_tool_calls_per_round == settings.agent_max_tool_calls_per_round
    assert budget.max_total_tokens == settings.agent_max_total_tokens
    assert budget.tool_timeout_s == settings.agent_tool_timeout_seconds


def test_disabled_switch_gives_unlimited_budget(monkeypatch):
    monkeypatch.setattr(settings, "agent_budget_enabled", False)
    budget = AgentBudget.from_settings()
    assert budget.deadline_s == 0
    assert budget.max_model_calls == 0
    assert budget.max_tool_calls == 0
    assert budget.max_tool_calls_per_round == 0
    assert budget.max_total_tokens == 0
    assert budget.tool_timeout_s == 0
    assert budget.check_before_model() == ""
    assert budget.check_before_tool() == ""


def test_zero_limits_mean_unlimited():
    budget = AgentBudget()
    budget.model_calls = 999
    budget.tool_calls = 999
    budget.tokens = 999_999
    assert budget.check_before_model() == ""
    assert budget.check_before_tool() == ""
    assert budget.remaining_s() is None


def test_deadline_hit_and_first_reason_wins():
    budget = AgentBudget(deadline_s=60, max_model_calls=5)
    budget.started_at = time.monotonic() - 120  # 已超时
    assert budget.check_before_model() == "整轮时限已到"
    assert budget.reason == "整轮时限已到"
    # 首因固定：之后的检查命中别的限制也不改写 reason
    budget.started_at = time.monotonic()
    budget.model_calls = 5
    assert budget.check_before_model() == "模型调用次数已达上限"
    assert budget.reason == "整轮时限已到"


def test_model_call_cap():
    budget = AgentBudget(max_model_calls=2)
    budget.note_model_call(AIMessage(content="x"))
    budget.note_model_call(AIMessage(content="y"))
    assert budget.model_calls == 2
    assert budget.check_before_model() == "模型调用次数已达上限"


def test_tool_call_cap():
    budget = AgentBudget(max_tool_calls=3)
    for _ in range(3):
        budget.note_tool_call()
    assert budget.tool_calls == 3
    assert budget.check_before_tool() == "工具调用次数已达上限"


def test_token_count_uses_usage_metadata_total():
    budget = AgentBudget()
    budget.note_model_call(
        AIMessage(
            content="x",
            usage_metadata={"input_tokens": 60, "output_tokens": 40, "total_tokens": 100},
        )
    )
    assert budget.tokens == 100


def test_token_count_falls_back_to_input_plus_output():
    from types import SimpleNamespace

    budget = AgentBudget()
    # langchain 的 AIMessage 校验器强制 usage_metadata 必须带 total_tokens，
    # "缺 total" 的响应用 SimpleNamespace 模拟（部分供应商只回 input/output）
    budget.note_model_call(
        SimpleNamespace(content="x", tool_calls=None, usage_metadata={"input_tokens": 30, "output_tokens": 20})
    )
    assert budget.tokens == 50


def test_token_count_estimates_when_usage_missing():
    """usage_metadata 为 None（单测 AIMessage 常态）时按字符粗估，且不报错。"""
    budget = AgentBudget()
    args = {"k": "v" * 20}
    budget.note_model_call(
        AIMessage(content="a" * 30, tool_calls=[{"name": "t", "args": args, "id": "1"}])
    )
    expected = int(30 / 1.5) + int(len(str(args)) / 2)
    assert budget.tokens == expected


def test_remaining_s_and_elapsed():
    budget = AgentBudget(deadline_s=100)
    budget.started_at = time.monotonic() - 40
    assert 59 <= budget.remaining_s() <= 61
    assert 39 <= budget.elapsed() <= 41


# ---------------------------------------------------------------------------
# Part 2 · 两条工具循环的预算行为（流式与非流式参数化）
# ---------------------------------------------------------------------------


class _SlowTool:
    name = "slow_tool"

    def __init__(self, seconds):
        self.seconds = seconds

    def invoke(self, args):
        time.sleep(self.seconds)
        return "慢工具终于返回了"


class _DeadlineWarpTool:
    name = "warp_tool"

    def __init__(self, budget):
        self.budget = budget

    def invoke(self, args):
        # 把预算起点往前拨过 deadline，模拟"整轮时间在工具执行期间耗尽"
        self.budget.started_at = time.monotonic() - (self.budget.deadline_s + 10)
        return "工具结果"


def _make_service(responses, tool=None):
    """假模型 + 假工具的循环测试服务（不碰数据库）。"""
    svc = ConversationChatService(
        conversation_store_service=MagicMock(), document_index_service=MagicMock()
    )
    svc._ensure_initialized = lambda: None
    svc.tool_dic = {tool.name: tool} if tool is not None else {}
    llm = MagicMock()
    llm.invoke.side_effect = list(responses)
    svc._get_agent_llm = lambda: llm
    svc._get_qa_llm = lambda: llm
    return svc, llm


def _run_streaming(svc, budget, initial_tool_calls=None):
    messages = [HumanMessage(content="用户问题")]
    result: dict = {}
    list(
        svc._run_tool_rounds(
            messages, result, "用户问题", None,
            initial_tool_calls=initial_tool_calls, budget=budget,
        )
    )
    return result, messages


def _run_nonstreaming(svc, budget):
    messages = [HumanMessage(content="用户问题")]
    answer, files, warnings = svc._invoke_agent(messages, "用户问题", budget=budget)
    return {"answer": answer, "files": files, "warnings": warnings}, messages


@pytest.fixture(params=["streaming", "nonstreaming"])
def runner(request):
    if request.param == "streaming":
        return _run_streaming
    return _run_nonstreaming


def test_tool_timeout_keeps_loop_alive(runner):
    """单工具超时：回灌超时文案、告警可见、循环继续拿到最终回答。"""
    responses = [
        AIMessage(content="", tool_calls=[{"name": "slow_tool", "args": {}, "id": "t1"}]),
        AIMessage(content="最终回答"),
    ]
    svc, _llm = _make_service(responses, tool=_SlowTool(2))
    result, messages = runner(svc, AgentBudget(tool_timeout_s=0.3))
    assert result["answer"] == "最终回答"
    tool_messages = [m for m in messages if isinstance(m, ToolMessage)]
    assert len(tool_messages) == 1
    assert "工具超时" in tool_messages[0].content
    assert "slow_tool" in tool_messages[0].content
    assert any("工具 slow_tool 执行失败" in w for w in result["warnings"])


def test_deadline_triggers_degraded_finalize(runner):
    """整轮 deadline：触发降级收尾，用已执行工具的结果汇总作答。"""
    budget = AgentBudget(deadline_s=60)
    responses = [
        AIMessage(content="", tool_calls=[{"name": "warp_tool", "args": {}, "id": "t1"}]),
    ]
    svc, _llm = _make_service(responses, tool=_DeadlineWarpTool(budget))
    qa = MagicMock()
    qa.invoke.return_value = AIMessage(content="汇总后的回答")
    svc._get_qa_llm = lambda: qa
    result, _messages = runner(svc, budget)
    assert result["answer"] == "汇总后的回答"
    assert any("工具调用预算已耗尽" in w and "整轮时限已到" in w for w in result["warnings"])
    if runner is _run_streaming:
        assert result["exhausted"] is True


def test_per_round_tool_cap_fills_unexecuted(runner):
    """单轮工具数上限：只真正执行前 N 个，其余每个都有配对的"未执行"ToolMessage。"""
    calls = [{"name": "fast_tool", "args": {}, "id": f"t{i}"} for i in range(5)]
    responses = [AIMessage(content="", tool_calls=calls), AIMessage(content="最终回答")]
    tool = MagicMock()
    tool.name = "fast_tool"
    tool.invoke.return_value = "结果"
    svc, _llm = _make_service(responses, tool=tool)
    result, messages = runner(svc, AgentBudget(max_tool_calls_per_round=2))
    assert tool.invoke.call_count == 2
    tool_messages = [m for m in messages if isinstance(m, ToolMessage)]
    # 每个 tool_call 都必须有配对的 ToolMessage，否则下一次调模型序列非法
    assert len(tool_messages) == 5
    unexecuted = [m for m in tool_messages if "未执行：超过单轮工具数上限" in m.content]
    assert len(unexecuted) == 3
    assert any("单轮工具调用数超过上限" in w for w in result["warnings"])
    assert result["answer"] == "最终回答"


def test_total_tool_budget_exhaustion(runner):
    """总工具数上限：新一轮的工具全部补"预算已耗尽"结果并降级收尾。"""
    responses = [
        AIMessage(
            content="",
            tool_calls=[
                {"name": "fast_tool", "args": {}, "id": "t1"},
                {"name": "fast_tool", "args": {}, "id": "t2"},
            ],
        ),
        AIMessage(
            content="",
            tool_calls=[
                {"name": "fast_tool", "args": {}, "id": "t3"},
                {"name": "fast_tool", "args": {}, "id": "t4"},
            ],
        ),
    ]
    tool = MagicMock()
    tool.name = "fast_tool"
    tool.invoke.return_value = "结果"
    svc, _llm = _make_service(responses, tool=tool)
    qa = MagicMock()
    qa.invoke.return_value = AIMessage(content="汇总后的回答")
    svc._get_qa_llm = lambda: qa
    result, messages = runner(svc, AgentBudget(max_tool_calls=2))
    assert tool.invoke.call_count == 2
    tool_messages = [m for m in messages if isinstance(m, ToolMessage)]
    assert len(tool_messages) == 4
    assert all("预算已耗尽（工具调用次数已达上限）" in m.content for m in tool_messages[2:])
    assert any("工具调用次数已达上限" in w for w in result["warnings"])
    assert result["answer"] == "汇总后的回答"


def test_model_call_budget_exhaustion(runner):
    """模型调用数上限：达到上限后不再调用模型，直接收尾。"""
    responses = [
        AIMessage(content="", tool_calls=[{"name": "fast_tool", "args": {}, "id": "t1"}]),
        AIMessage(content="", tool_calls=[{"name": "fast_tool", "args": {}, "id": "t2"}]),
    ]
    tool = MagicMock()
    tool.name = "fast_tool"
    tool.invoke.return_value = "结果"
    svc, llm = _make_service(responses, tool=tool)
    qa = MagicMock()
    qa.invoke.return_value = AIMessage(content="汇总后的回答")
    svc._get_qa_llm = lambda: qa
    result, _messages = runner(svc, AgentBudget(max_model_calls=2))
    assert llm.invoke.call_count == 2
    assert tool.invoke.call_count == 2
    assert any("模型调用次数已达上限" in w for w in result["warnings"])
    assert result["answer"] == "汇总后的回答"


def test_token_budget_exhaustion(runner):
    """Token 上限：usage_metadata 的 total_tokens 累计命中后停止调用模型。"""
    responses = [
        AIMessage(
            content="",
            tool_calls=[{"name": "fast_tool", "args": {}, "id": "t1"}],
            usage_metadata={"input_tokens": 600, "output_tokens": 400, "total_tokens": 1000},
        ),
    ]
    tool = MagicMock()
    tool.name = "fast_tool"
    tool.invoke.return_value = "结果"
    svc, _llm = _make_service(responses, tool=tool)
    qa = MagicMock()
    qa.invoke.return_value = AIMessage(content="汇总后的回答")
    svc._get_qa_llm = lambda: qa
    result, _messages = runner(svc, AgentBudget(max_total_tokens=1000))
    assert tool.invoke.call_count == 1
    assert any("Token 预算已用完" in w for w in result["warnings"])
    assert result["answer"] == "汇总后的回答"


def test_budget_disabled_keeps_old_behavior(runner, monkeypatch):
    """开关关闭：from_settings 返回全 0 预算，慢工具不会被超时（= 旧行为）。"""
    monkeypatch.setattr(settings, "agent_budget_enabled", False)
    budget = AgentBudget.from_settings()
    assert budget.tool_timeout_s == 0
    responses = [
        AIMessage(content="", tool_calls=[{"name": "slow_tool", "args": {}, "id": "t1"}]),
        AIMessage(content="最终回答"),
    ]
    svc, _llm = _make_service(responses, tool=_SlowTool(1))
    result, messages = runner(svc, budget)
    tool_messages = [m for m in messages if isinstance(m, ToolMessage)]
    assert tool_messages[0].content == "慢工具终于返回了"
    assert result["answer"] == "最终回答"
    assert result["warnings"] == []


def test_budget_exhausted_finalize_failure_returns_last_text(runner):
    """收尾调用失败：返回最近一段中间文本，warning 带上预算原因。"""
    budget = AgentBudget(deadline_s=60)
    responses = [
        AIMessage(
            content="中间文本",
            tool_calls=[{"name": "warp_tool", "args": {}, "id": "t1"}],
        ),
    ]
    svc, _llm = _make_service(responses, tool=_DeadlineWarpTool(budget))
    qa = MagicMock()
    qa.invoke.side_effect = RuntimeError("收尾挂了")
    svc._get_qa_llm = lambda: qa
    result, _messages = runner(svc, budget)
    assert result["answer"] == "中间文本"
    assert any(
        "工具调用预算已耗尽" in w and "返回的是中间内容" in w for w in result["warnings"]
    )
    if runner is _run_streaming:
        assert result["exhausted"] is True


def test_execute_tool_call_old_signature_still_works():
    """旧签名（只传 tool_call）可用，且走默认超时配置的线程路径。"""
    marker = ContextVar("w1_budget_marker", default="")
    seen = {}

    class _CtxTool:
        name = "ctx_tool"

        def invoke(self, args):
            seen["value"] = marker.get()
            return "ok"

    svc = ConversationChatService(
        conversation_store_service=MagicMock(), document_index_service=MagicMock()
    )
    svc._ensure_initialized = lambda: None
    svc.tool_dic = {"ctx_tool": _CtxTool()}
    token = marker.set("outer-value")
    try:
        content, failed = svc._execute_tool_call({"name": "ctx_tool", "args": {}})
    finally:
        marker.reset(token)
    assert (content, failed) == ("ok", False)
    # 线程里必须能读到调用方设置的 contextvars（请求作用域依赖这一行为）
    assert seen["value"] == "outer-value"


def test_abandoned_thread_guard_rejects_new_calls():
    """同一工具已有 2 个"放弃中"线程时，新调用直接拒绝，不再提交线程。"""
    tool = MagicMock()
    tool.invoke.return_value = "不该被调用"
    svc = ConversationChatService(
        conversation_store_service=MagicMock(), document_index_service=MagicMock()
    )
    svc._ensure_initialized = lambda: None
    svc.tool_dic = {"guarded_tool": tool}
    with agent_runtime._ABANDONED_LOCK:
        agent_runtime._ABANDONED_TOOL_THREADS["guarded_tool"] = 2
    try:
        content, failed = svc._execute_tool_call(
            {"name": "guarded_tool", "args": {}}, budget=AgentBudget(tool_timeout_s=5)
        )
    finally:
        with agent_runtime._ABANDONED_LOCK:
            agent_runtime._ABANDONED_TOOL_THREADS.pop("guarded_tool", None)
    assert failed is True
    assert "工具暂时不可用" in content
    tool.invoke.assert_not_called()


def test_event_controlled_abandoned_threads_recover_and_join(monkeypatch):
    """D4：真实超时到阈值，释放后计数归零、调用恢复且线程全部退出。"""
    pool = agent_runtime.ToolPool(2)
    monkeypatch.setattr(agent_runtime, "_pool", pool)
    name = "event_controlled_tool"
    release = threading.Event()
    drained = threading.Event()
    started = [threading.Event(), threading.Event()]
    worker_threads = []
    actual_calls = []

    def invoke(args):
        index = len(actual_calls)
        actual_calls.append(args)
        worker_threads.append(threading.current_thread())
        if index < len(started):
            started[index].set()
            # 测试失败的兜底：即使主线程提前退出，也不能留下永久阻塞线程。
            release.wait(5)
        return "event tool done"

    tool = MagicMock()
    tool.name = name
    tool.invoke.side_effect = invoke
    svc = ConversationChatService(
        conversation_store_service=MagicMock(), document_index_service=MagicMock()
    )
    svc._ensure_initialized = lambda: None
    svc.tool_dic = {name: tool}
    budget = AgentBudget(tool_timeout_s=0.05)

    def abandoned_count():
        with agent_runtime._ABANDONED_LOCK:
            return agent_runtime._ABANDONED_TOOL_THREADS.get(name, 0)

    original_release = agent_runtime._release_abandoned_tool_thread

    def observed_release(tool_name):
        original_release(tool_name)
        if tool_name == name and abandoned_count() == 0:
            drained.set()

    with agent_runtime._ABANDONED_LOCK:
        agent_runtime._ABANDONED_TOOL_THREADS.pop(name, None)
    agent_runtime._release_abandoned_tool_thread = observed_release
    try:
        first = svc._execute_tool_call({"name": name, "args": {"n": 1}}, budget=budget)
        assert first[1] is True
        assert started[0].wait(1)
        assert abandoned_count() == 1

        second = svc._execute_tool_call({"name": name, "args": {"n": 2}}, budget=budget)
        assert second[1] is True
        assert started[1].wait(1)
        assert abandoned_count() == 2

        rejected = svc._execute_tool_call({"name": name, "args": {"n": 3}}, budget=budget)
        assert rejected[1] is True
        assert "工具暂时不可用" in rejected[0]
        assert tool.invoke.call_count == 2

        release.set()
        # done callback 的真实完成事件，而非固定 sleep 猜测计数已经回落。
        assert drained.wait(2)
        assert abandoned_count() == 0

        recovered = svc._execute_tool_call({"name": name, "args": {"n": 4}}, budget=budget)
        assert recovered == ("event tool done", False)
        assert tool.invoke.call_count == 3
        assert abandoned_count() == 0
    finally:
        release.set()
        if actual_calls:
            drained.wait(2)
        pool.executor.shutdown(wait=True)
        for worker in worker_threads:
            worker.join(timeout=2)
        with agent_runtime._ABANDONED_LOCK:
            agent_runtime._ABANDONED_TOOL_THREADS.pop(name, None)
        agent_runtime._release_abandoned_tool_thread = original_release
        assert all(not worker.is_alive() for worker in worker_threads)


def test_shared_tool_capacity_held_until_real_exit(monkeypatch):
    pool = agent_runtime.ToolPool(1)
    monkeypatch.setattr(agent_runtime, "_pool", pool)
    release = threading.Event()
    started = threading.Event()
    slow, other = MagicMock(), MagicMock()

    def wait(args):
        started.set()
        release.wait(4)

    slow.invoke.side_effect = wait
    other.invoke.return_value = "ok"
    tools = {"slow": slow, "other": other}
    try:
        assert agent_runtime.execute_tool(tools, {"name": "slow"}, AgentBudget(tool_timeout_s=0.1))[1]
        assert started.wait(1)
        result, failed = agent_runtime.execute_tool(tools, {"name": "other"})
        assert failed and "并发已满" in result
        other.invoke.assert_not_called()
        release.set()
        assert pool.slots.acquire(timeout=2)
        pool.slots.release()
        assert agent_runtime.execute_tool(tools, {"name": "other"}) == ("ok", False)
    finally:
        release.set()
        pool.executor.shutdown(wait=True)


def test_chat_and_stream_share_capacity_and_cleanup(monkeypatch):
    from app.core.stream_lifecycle import stream_lifecycle_scope

    monkeypatch.setattr(agent_runtime, "_chat_slots", threading.BoundedSemaphore(1))

    @agent_runtime.limit_stream
    def stream():
        yield "meta"

    @agent_runtime.limit_chat
    def chat():
        return "ok"

    with stream_lifecycle_scope():
        iterator = stream()
        assert next(iterator) == "meta"
        with pytest.raises(ValueError, match="已达上限"):
            chat()
    assert chat() == "ok"
    iterator.close()
    assert chat() == "ok"
