"""启动与管理员 Key 诊断的物理调用计量回归（全部使用 fake，不联网）。"""

from __future__ import annotations

import sys
from types import SimpleNamespace

from app.core.config import settings
from app.utils import api_key_checker


def _response(status=200, *, usage=None, count=1, code="", message=""):
    return SimpleNamespace(
        status_code=status,
        output={
            "embeddings": [
                {"embedding": [0.0, 1.0], "text_index": index}
                for index in range(count)
            ]
        },
        usage=usage,
        code=code,
        message=message,
    )


def _install_dashscope(monkeypatch, embedding_response, multimodal_response):
    embedding_calls = []
    multimodal_calls = []

    def embedding_call(**kwargs):
        embedding_calls.append(kwargs)
        if isinstance(embedding_response, Exception):
            raise embedding_response
        return embedding_response

    def multimodal_call(**kwargs):
        multimodal_calls.append(kwargs)
        if isinstance(multimodal_response, Exception):
            raise multimodal_response
        return multimodal_response

    fake = SimpleNamespace(
        TextEmbedding=SimpleNamespace(call=embedding_call),
        MultiModalConversation=SimpleNamespace(call=multimodal_call),
    )
    monkeypatch.setitem(sys.modules, "dashscope", fake)
    return embedding_calls, multimodal_calls


def _capture_usage(monkeypatch):
    embedding_rows = []
    llm_rows = []

    def record_embedding(**kwargs):
        embedding_rows.append(kwargs)

    def record_llm(**kwargs):
        llm_rows.append(kwargs)

    monkeypatch.setattr(
        "app.core.metered_embeddings.record_embedding_usage", record_embedding
    )
    monkeypatch.setattr("app.core.llm_usage.record_usage", record_llm)
    return embedding_rows, llm_rows


def test_check_all_success_uses_explicit_key_and_records_each_call(monkeypatch):
    key = "sk-r3-explicit-0001"
    embedding_calls, multimodal_calls = _install_dashscope(
        monkeypatch,
        _response(usage={"total_tokens": 3}),
        _response(
            usage=SimpleNamespace(input_tokens=5, output_tokens=7, reasoning_tokens=2),
            count=0,
        ),
    )
    embedding_rows, llm_rows = _capture_usage(monkeypatch)
    monkeypatch.setattr(settings, "multimodal_model", "qwen-vl-test")

    report = api_key_checker.check_all(key)

    assert report.all_passed
    assert len(embedding_calls) == len(multimodal_calls) == 1
    assert embedding_calls[0]["api_key"] == key
    assert multimodal_calls[0]["api_key"] == key
    assert multimodal_calls[0]["model"] == "qwen-vl-test"
    assert len(embedding_rows) == 1
    assert embedding_rows[0]["model"] == settings.embedding_model
    assert embedding_rows[0]["text_type"] == "query"
    assert embedding_rows[0]["texts_count"] == 1
    assert embedding_rows[0]["tokens"] == 3
    assert embedding_rows[0]["error"] is None
    assert len(llm_rows) == 1
    assert llm_rows[0]["model"] == "qwen-vl-test"
    assert llm_rows[0]["in_tokens"] == 5
    assert llm_rows[0]["out_tokens"] == 7
    assert llm_rows[0]["error"] is None
    assert llm_rows[0]["fallback"] is False
    assert key not in report.format_text()


def test_admin_keycheck_uses_same_metered_path(monkeypatch):
    key = "sk-r3-admin-0001"
    embedding_calls, multimodal_calls = _install_dashscope(
        monkeypatch,
        _response(usage={"total_tokens": 2}),
        _response(usage={"input_tokens": 4, "output_tokens": 6}, count=0),
    )
    embedding_rows, llm_rows = _capture_usage(monkeypatch)
    from app.api import system

    monkeypatch.setattr(system, "check_all", lambda: api_key_checker.check_all(key))

    response = system.keycheck(_role="admin")

    assert response["data"]["all_passed"] is True
    assert len(response["data"]["results"]) == 3
    assert len(embedding_calls) == len(multimodal_calls) == 1
    assert len(embedding_rows) == len(llm_rows) == 1
    assert key not in str(response)


def test_check_all_failures_and_missing_usage_are_recorded(monkeypatch):
    key = "sk-r3-failure-0001"
    _install_dashscope(
        monkeypatch,
        _response(401, usage={}, count=0, code="InvalidApiKey"),
        _response(503, usage=None, count=0, message="unavailable"),
    )
    embedding_rows, llm_rows = _capture_usage(monkeypatch)

    report = api_key_checker.check_all(key)

    assert not report.all_passed
    assert not report.results[1].passed
    assert not report.results[2].passed
    assert len(embedding_rows) == len(llm_rows) == 1
    assert embedding_rows[0]["tokens"] is None
    assert embedding_rows[0]["error"] == "HTTP 401"
    assert llm_rows[0]["in_tokens"] is None
    assert llm_rows[0]["out_tokens"] is None
    assert llm_rows[0]["error"] == "HTTP 503"


def test_multimodal_network_exception_is_recorded_and_redacted(monkeypatch):
    key = "sk-r3-network-secret"
    _, multimodal_calls = _install_dashscope(
        monkeypatch,
        _response(),
        RuntimeError(f"network failed for {key}"),
    )
    embedding_rows, llm_rows = _capture_usage(monkeypatch)

    result = api_key_checker.check_multimodal_api(key)

    assert not result.passed
    assert len(multimodal_calls) == 1
    assert embedding_rows == []
    assert len(llm_rows) == 1
    assert llm_rows[0]["error"] == "RuntimeError"
    assert llm_rows[0]["in_tokens"] is None
    assert llm_rows[0]["out_tokens"] is None
    assert key not in result.detail


def test_check_all_without_key_makes_no_request_or_usage_row(monkeypatch):
    embedding_calls, multimodal_calls = _install_dashscope(
        monkeypatch, _response(), _response()
    )
    embedding_rows, llm_rows = _capture_usage(monkeypatch)
    monkeypatch.setattr(
        api_key_checker, "_get_api_key", lambda: (None, "--未配置--", [])
    )

    report = api_key_checker.check_all()

    assert not report.all_passed
    assert len(report.results) == 1
    assert embedding_calls == multimodal_calls == []
    assert embedding_rows == llm_rows == []


def test_metering_failures_do_not_change_check_results(monkeypatch):
    key = "sk-r3-metering-down"
    _install_dashscope(
        monkeypatch,
        _response(usage={"total_tokens": 3}),
        _response(usage={"input_tokens": 5, "output_tokens": 7}, count=0),
    )

    def fail_record(**_kwargs):
        raise RuntimeError("metering unavailable")

    monkeypatch.setattr(
        "app.core.metered_embeddings.record_embedding_usage", fail_record
    )
    monkeypatch.setattr("app.core.llm_usage.record_usage", fail_record)

    report = api_key_checker.check_all(key)

    assert report.all_passed
