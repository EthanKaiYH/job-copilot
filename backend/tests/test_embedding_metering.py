"""embedding 计量的单测：不联网、不连库。

覆盖三件事：
1. `MeteredDashScopeEmbeddings` 拿到的确实是供应商 `usage.total_tokens`，
   而不是估算；分批、重试、乱序返回都要对。
2. 计量落库/写文件失败不能影响业务（embedding 必须照常返回向量）。
3. 评测模式（配 sink）只写文件、不写库；总开关关掉时两边都不写。
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace

import pytest
from langchain_core.embeddings import Embeddings

from app.core import embedding_usage
from app.core.config import settings
from app.core.embedding_usage import record_embedding_usage
from app.core.metered_embeddings import EmbeddingCallError, MeteredDashScopeEmbeddings


# ---------------------------------------------------------------------------
# 假 client：按脚本返回响应，并记录每次调用的入参
# ---------------------------------------------------------------------------


class FakeResp:
    def __init__(self, status_code=200, tokens=10, count=1, code="", message="", reverse=False):
        items = [
            {"embedding": [float(i), float(i + 1)], "text_index": i} for i in range(count)
        ]
        if reverse:
            items = list(reversed(items))
        self.status_code = status_code
        self.output = {"embeddings": items}
        self.usage = {"total_tokens": tokens} if tokens is not None else {}
        self.code = code
        self.message = message


def make_caller(responses):
    calls = []

    def caller(**kwargs):
        calls.append(kwargs)
        return responses.pop(0)

    caller.calls = calls
    return caller


def make_v3_batch_boundary_caller():
    """模拟 v3 同步接口：单次超过 10 条明确返回 400，其余保留文本身份。"""
    calls = []

    def caller(**kwargs):
        calls.append(kwargs)
        texts = kwargs["input"]
        if len(texts) > 10:
            return FakeResp(
                status_code=400,
                tokens=None,
                count=0,
                code="InvalidParameter",
                message="batch size must not be larger than 10",
            )
        items = []
        for text_index, text in enumerate(texts):
            identity = int(text.removeprefix("text-"))
            items.append(
                {
                    "embedding": [float(identity), float(identity) + 0.5],
                    "text_index": text_index,
                }
            )
        return SimpleNamespace(
            status_code=200,
            output={"embeddings": items},
            usage={"total_tokens": len(texts)},
        )

    caller.calls = calls
    return caller


# ---------------------------------------------------------------------------
# 夹具：把落库替换成内存捕获，避免真的连 MySQL
# ---------------------------------------------------------------------------


@pytest.fixture()
def recorded(monkeypatch):
    captured: list[dict] = []

    @contextmanager
    def _fake_session():
        yield SimpleNamespace()

    class _FakeRepo:
        def create(self, session, **kwargs):
            captured.append(kwargs)
            return SimpleNamespace(**kwargs)

    import app.repositories.embedding_usage_repository as repo_module

    monkeypatch.setattr(repo_module, "EmbeddingUsageRepository", _FakeRepo)
    monkeypatch.setattr(embedding_usage, "_usage_session", _fake_session)
    monkeypatch.setattr(settings, "llm_usage_log", True)
    monkeypatch.setattr(settings, "embedding_usage_sink", "")
    embedding_usage._reset_breaker_for_tests()
    return captured


# ---------------------------------------------------------------------------
# 1. 计量口径
# ---------------------------------------------------------------------------


def test_uses_vendor_total_tokens(recorded):
    caller = make_caller([FakeResp(tokens=42, count=2)])
    emb = MeteredDashScopeEmbeddings(caller=caller)

    vectors = emb.embed_documents(["a", "b"])

    assert vectors == [[0.0, 1.0], [1.0, 2.0]]
    assert len(recorded) == 1
    assert recorded[0]["tokens"] == 42
    assert recorded[0]["texts_count"] == 2
    assert recorded[0]["text_type"] == "document"
    assert recorded[0]["error"] is None
    assert recorded[0]["model"] == "qwen3.7-text-embedding-flash"


def test_missing_usage_is_none_not_zero(recorded):
    caller = make_caller([FakeResp(tokens=None, count=1)])
    emb = MeteredDashScopeEmbeddings(caller=caller)

    emb.embed_documents(["a"])

    assert recorded[0]["tokens"] is None


def test_query_uses_query_text_type(recorded):
    caller = make_caller([FakeResp(tokens=7, count=1)])
    emb = MeteredDashScopeEmbeddings(caller=caller)

    vector = emb.embed_query("查询语句")

    assert vector == [0.0, 1.0]
    assert caller.calls[0]["text_type"] == "query"
    assert recorded[0]["text_type"] == "query"
    assert recorded[0]["texts_count"] == 1


def test_batches_split_and_each_call_recorded(recorded):
    calls = []

    def caller(**kwargs):
        calls.append(kwargs)
        return FakeResp(tokens=100, count=len(kwargs["input"]))

    emb = MeteredDashScopeEmbeddings(model="text-embedding-v3", caller=caller, batch_size=25)

    vectors = emb.embed_documents([f"t{i}" for i in range(60)])

    assert len(calls) == 6
    assert [len(c["input"]) for c in calls] == [10, 10, 10, 10, 10, 10]
    assert len(vectors) == 60
    assert [row["tokens"] for row in recorded] == [100, 100, 100, 100, 100, 100]
    assert [row["texts_count"] for row in recorded] == [10, 10, 10, 10, 10, 10]


@pytest.mark.parametrize("size", [0, 1, 6, 10, 11, 12, 24, 25, 60])
def test_default_v3_batches_respect_api_limit_and_text_identity(recorded, size):
    """默认构造按 6 条分批，且任何物理请求都不能超过 v3 的 10 条上限。"""
    caller = make_v3_batch_boundary_caller()
    emb = MeteredDashScopeEmbeddings(model="text-embedding-v3", caller=caller)
    texts = [f"text-{i}" for i in range(size)]

    vectors = emb.embed_documents(texts)

    expected_sizes = [
        len(texts[start : start + 6]) for start in range(0, size, 6)
    ]
    assert [len(call["input"]) for call in caller.calls] == expected_sizes
    assert all(0 < len(call["input"]) <= 10 for call in caller.calls)
    assert len(recorded) == len(caller.calls)
    assert len(vectors) == size
    assert vectors == [[float(i), float(i) + 0.5] for i in range(size)]


def test_explicit_v3_batch_size_25_is_clamped_with_warning(recorded, caplog):
    caller = make_v3_batch_boundary_caller()
    with caplog.at_level(logging.WARNING, logger="app.core.metered_embeddings"):
        emb = MeteredDashScopeEmbeddings(model="text-embedding-v3", caller=caller, batch_size=25)

    vectors = emb.embed_documents([f"text-{i}" for i in range(25)])

    assert emb.batch_size == 10
    assert [len(call["input"]) for call in caller.calls] == [10, 10, 5]
    assert vectors == [[float(i), float(i) + 0.5] for i in range(25)]
    assert "text-embedding-v3" in caplog.text
    assert "batch_size=25" in caplog.text
    assert "10" in caplog.text


def test_non_v3_explicit_batch_size_is_not_clamped(recorded):
    """未核验其它模型的 10 条限制，显式非 v3 配置保持原行为。"""
    caller = make_caller([FakeResp(tokens=25, count=25)])
    emb = MeteredDashScopeEmbeddings(
        model="text-embedding-v2",
        caller=caller,
        batch_size=25,
    )

    vectors = emb.embed_documents([f"text-{i}" for i in range(25)])

    assert len(vectors) == 25
    assert [len(call["input"]) for call in caller.calls] == [25]


def test_out_of_order_items_are_realigned(recorded):
    """返回顺序不保证；按 text_index 排回来，否则向量会与文本错位。"""
    caller = make_caller([FakeResp(tokens=3, count=3, reverse=True)])
    emb = MeteredDashScopeEmbeddings(caller=caller)

    vectors = emb.embed_documents(["a", "b", "c"])

    assert vectors == [[0.0, 1.0], [1.0, 2.0], [2.0, 3.0]]


def test_empty_input_skips_call(recorded):
    caller = make_caller([])
    emb = MeteredDashScopeEmbeddings(caller=caller)

    assert emb.embed_documents([]) == []
    assert caller.calls == []
    assert recorded == []


def test_is_langchain_embeddings_instance():
    """FAISS 按 isinstance(..., Embeddings) 分流，继承关系不能丢。"""
    assert isinstance(MeteredDashScopeEmbeddings(caller=object()), Embeddings)


# ---------------------------------------------------------------------------
# 2. 失败路径
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 401])
def test_client_error_records_null_tokens_and_raises(recorded, status):
    caller = make_caller([FakeResp(status_code=status, tokens=None, count=0, code="InvalidApiKey")])
    emb = MeteredDashScopeEmbeddings(caller=caller, retry_base_seconds=0)

    with pytest.raises(EmbeddingCallError) as excinfo:
        emb.embed_documents(["a"])

    assert str(status) in str(excinfo.value)
    assert len(caller.calls) == 1  # 400/401 不重试
    assert recorded[0]["tokens"] is None
    assert recorded[0]["error"] == f"HTTP {status}"


@pytest.mark.parametrize("status", [429, 503])
def test_retryable_status_retries_then_succeeds(recorded, status):
    caller = make_caller([FakeResp(status_code=status, tokens=None, count=0), FakeResp(tokens=9, count=1)])
    emb = MeteredDashScopeEmbeddings(caller=caller, max_retries=2, retry_base_seconds=0)

    vectors = emb.embed_documents(["a"])

    assert vectors == [[0.0, 1.0]]
    assert len(caller.calls) == 2
    # 每次物理尝试都记一行；只有成功的第二行携带供应商 usage。
    assert len(recorded) == 2
    assert [row["tokens"] for row in recorded] == [None, 9]
    assert [row["error"] for row in recorded] == [f"HTTP {status}", None]


def test_retryable_error_response_usage_is_not_discarded(recorded):
    caller = make_caller([FakeResp(status_code=503, tokens=4, count=0), FakeResp(tokens=9, count=1)])
    emb = MeteredDashScopeEmbeddings(caller=caller, max_retries=1, retry_base_seconds=0)

    emb.embed_documents(["a"])

    assert [row["tokens"] for row in recorded] == [4, 9]


def test_network_retry_records_failure_before_success(recorded):
    responses = [TimeoutError("read timeout"), FakeResp(tokens=9, count=1)]
    calls = []

    def caller(**kwargs):
        calls.append(kwargs)
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    emb = MeteredDashScopeEmbeddings(caller=caller, max_retries=1, retry_base_seconds=0)

    assert emb.embed_documents(["a"]) == [[0.0, 1.0]]
    assert len(calls) == 2
    assert [row["tokens"] for row in recorded] == [None, 9]
    assert [row["error"] for row in recorded] == ["TimeoutError", None]


def test_retry_exhaustion_records_every_physical_attempt(recorded):
    caller = make_caller(
        [FakeResp(status_code=503, tokens=None, count=0) for _ in range(3)]
    )
    emb = MeteredDashScopeEmbeddings(caller=caller, max_retries=2, retry_base_seconds=0)

    with pytest.raises(EmbeddingCallError):
        emb.embed_documents(["a"])

    assert len(caller.calls) == 3
    assert len(recorded) == 3
    assert [row["error"] for row in recorded] == ["HTTP 503"] * 3
    assert all(row["tokens"] is None for row in recorded)


def test_explicit_api_key_is_forwarded_to_the_physical_request(recorded):
    caller = make_caller([FakeResp(tokens=1, count=1)])
    emb = MeteredDashScopeEmbeddings(caller=caller, api_key="sk-explicit-test")

    emb.embed_query("ping")

    assert caller.calls[0]["api_key"] == "sk-explicit-test"


def test_exception_from_client_is_wrapped_and_recorded(recorded):
    def boom(**kwargs):
        raise TimeoutError("read timeout")

    emb = MeteredDashScopeEmbeddings(caller=boom, max_retries=0, retry_base_seconds=0)

    with pytest.raises(EmbeddingCallError):
        emb.embed_documents(["a"])

    assert recorded[0]["tokens"] is None
    assert recorded[0]["error"] == "TimeoutError"


def test_record_failure_does_not_break_embedding(monkeypatch):
    """计量挂了也不能挂业务：记账抛异常时向量照常返回。"""
    caller = make_caller([FakeResp(tokens=5, count=1)])

    def boom(**_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr("app.core.metered_embeddings.record_embedding_usage", boom)
    emb = MeteredDashScopeEmbeddings(caller=caller)

    assert emb.embed_documents(["a"]) == [[0.0, 1.0]]


# ---------------------------------------------------------------------------
# 3. 落点选择：sink / 数据库 / 都不写
# ---------------------------------------------------------------------------


def test_sink_writes_jsonl_and_skips_db(recorded, tmp_path, monkeypatch):
    """评测模式：配了 sink 就只写文件，不往库里插行。"""
    sink = tmp_path / "logs" / "emb_usage.jsonl"
    monkeypatch.setattr(settings, "embedding_usage_sink", str(sink))

    record_embedding_usage(
        model="text-embedding-v3",
        text_type="document",
        texts_count=7,
        tokens=123,
        duration_ms=45.6,
    )

    assert recorded == []  # 没走数据库
    lines = sink.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    assert '"tokens": 123' in lines[0]
    assert '"texts_count": 7' in lines[0]


def test_database_path_when_sink_absent(recorded):
    record_embedding_usage(
        model="text-embedding-v3",
        text_type="query",
        texts_count=1,
        tokens=8,
        duration_ms=12.0,
    )

    assert len(recorded) == 1
    assert recorded[0]["tokens"] == 8


def test_master_switch_off_writes_nothing(recorded, monkeypatch):
    """llm_usage_log 关掉时两边都不落，避免只关一半。"""
    monkeypatch.setattr(settings, "llm_usage_log", False)

    record_embedding_usage(
        model="text-embedding-v3",
        text_type="document",
        texts_count=1,
        tokens=5,
        duration_ms=1.0,
    )

    assert recorded == []


def test_explicit_sink_is_used_even_when_db_logging_is_disabled(recorded, monkeypatch, tmp_path):
    sink = tmp_path / "usage.jsonl"
    monkeypatch.setattr(settings, "embedding_usage_sink", str(sink))
    monkeypatch.setattr(settings, "llm_usage_log", False)

    record_embedding_usage(
        model="text-embedding-v3",
        text_type="query",
        texts_count=1,
        tokens=5,
        duration_ms=1.0,
    )

    assert recorded == []
    assert len(sink.read_text(encoding="utf-8").splitlines()) == 1


def test_sink_summary_exposes_known_subtotal_and_unknown_calls(tmp_path):
    sink = tmp_path / "usage.jsonl"
    rows = [{"tokens": 5}, {"tokens": None}, {"tokens": "not-an-int"}]
    sink.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )

    summary = embedding_usage.summarize_sink(sink)

    assert summary["calls"] == 3
    assert summary["tokens"] == 5  # 兼容旧字段：仅已知小计
    assert summary["known_tokens"] == 5
    assert summary["unknown_calls"] == 2


def test_admin_summary_exposes_unknown_calls_without_changing_known_tokens(
    monkeypatch,
):
    rows = [
        SimpleNamespace(
            model="text-embedding-v3",
            purpose="startup",
            texts_count=1,
            tokens=5,
            error=None,
        ),
        SimpleNamespace(
            model="text-embedding-v3",
            purpose="startup",
            texts_count=1,
            tokens=None,
            error="HTTP 503",
        ),
    ]

    @contextmanager
    def fake_session():
        yield SimpleNamespace()

    class FakeRepo:
        def list_since(self, session, since):
            return rows

    import app.repositories.embedding_usage_repository as repo_module

    monkeypatch.setattr(embedding_usage, "_usage_session", fake_session)
    monkeypatch.setattr(repo_module, "EmbeddingUsageRepository", FakeRepo)

    summary = embedding_usage.admin_summary(datetime(2026, 11, 16))

    assert summary["rows"] == 2
    assert summary["tokens"] == 5  # 兼容旧字段：仅已知小计
    assert summary["known_tokens"] == 5
    assert summary["unknown_calls"] == 1
    assert summary["by_model"][0]["known_tokens"] == 5
    assert summary["by_model"][0]["unknown_calls"] == 1
    assert summary["by_purpose"][0]["known_tokens"] == 5
    assert summary["by_purpose"][0]["unknown_calls"] == 1


def test_breaker_opens_observably_and_skips_further_sink_writes(
    recorded, monkeypatch, tmp_path, caplog
):
    monkeypatch.setattr(settings, "embedding_usage_sink", str(tmp_path / "usage.jsonl"))
    attempts = []

    def fail_append(path, row):
        attempts.append((path, row))
        raise OSError("disk unavailable")

    monkeypatch.setattr(embedding_usage, "_append_sink", fail_append)
    embedding_usage._reset_breaker_for_tests()

    with caplog.at_level(logging.WARNING, logger="app.core.embedding_usage"):
        for _ in range(4):
            record_embedding_usage(
                model="text-embedding-v3",
                text_type="query",
                texts_count=1,
                tokens=None,
                duration_ms=1.0,
            )

    assert len(attempts) == 3
    assert "停写" in caplog.text
    assert embedding_usage._disabled_until > 0
    embedding_usage._reset_breaker_for_tests()
