"""embedding 调用计量。

三件事：
1. `record_embedding_usage`：把每次 embedding HTTP 调用的 token 落一行。
   数据源是 DashScope 响应的 `usage.total_tokens`（供应商口径），不是估算。
2. 落点二选一：配了 `embedding_usage_sink` 就写 JSONL 文件（评测用，不碰数据库）；
   否则写 `embedding_usage` 表（线上用，跟着 `llm_usage_log` 总开关）。
3. `admin_summary`：按模型/用途聚合，供监控页或验收对账。

三条设计约束，和 `llm_usage` 保持一致的理由：
- 计量绝不能影响业务：落库/写文件失败只告警。连续失败后熔断停写 5 分钟，
  避免 DB 不可用时每次 embedding 都白等一次连接超时。
- DB 计量使用独立短事务：不借用、不提交、不关闭调用方的 scoped 事务。
- 失败调用的 tokens 是 NULL，不能填 0 —— 0 会变成"确认没有消耗"的假事实。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from app.core.config import settings

logger = logging.getLogger(__name__)

_FAILURE_LOCK = threading.Lock()
_consecutive_failures = 0
_disabled_until = 0.0
_FAILURE_THRESHOLD = 3
_RETRY_AFTER_SECONDS = 300


@contextmanager
def _usage_session():
    """与 LLM 计量一致：独立短事务提交，不借用或关闭调用方事务。"""
    from app.repositories import DatabaseManager

    session = DatabaseManager.get_owned_session()
    try:
        with session.begin():
            yield session
    finally:
        session.close()


def _record_allowed() -> bool:
    return time.monotonic() >= _disabled_until


def _mark_success() -> None:
    global _consecutive_failures
    with _FAILURE_LOCK:
        _consecutive_failures = 0


def _mark_failure(what: str) -> None:
    global _consecutive_failures, _disabled_until
    with _FAILURE_LOCK:
        _consecutive_failures += 1
        if _consecutive_failures == _FAILURE_THRESHOLD:
            _disabled_until = time.monotonic() + _RETRY_AFTER_SECONDS
            logger.warning(
                "%s 连续 %d 次写入失败，停写 %d 秒后自动恢复",
                what,
                _FAILURE_THRESHOLD,
                _RETRY_AFTER_SECONDS,
            )


def _reset_breaker_for_tests() -> None:
    """单测用：把熔断状态清回初始值，避免用例间互相影响。"""
    global _consecutive_failures, _disabled_until
    with _FAILURE_LOCK:
        _consecutive_failures = 0
        _disabled_until = 0.0


def _sink_path() -> Path | None:
    raw = (settings.embedding_usage_sink or "").strip()
    return Path(raw) if raw else None


def _append_sink(path: Path, row: dict) -> None:
    """评测用 sink：一行一条 JSONL，追加写。

    选 JSONL 而不是 CSV：一次评测可能中途崩，行级追加能保住已发生的用量，
    CSV 半行会让整份账本不可读。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def record_embedding_usage(
    *,
    model: str,
    text_type: str,
    texts_count: int,
    tokens: int | None,
    duration_ms: float,
    error: str | None = None,
) -> None:
    """记录一次 embedding 调用。任何异常都不允许传播——计量挂了不能挂业务。"""
    if not _record_allowed():
        return

    from app.core import perf_trace
    from app.core.ownership import current_owner_key

    trace = perf_trace.current_trace()
    row = {
        "created_at": datetime.now(),
        "owner_key": current_owner_key() or "",
        "model": model,
        "purpose": trace.kind if trace is not None else "background",
        "text_type": text_type,
        "texts_count": int(texts_count),
        "tokens": tokens,
        "duration_ms": round(duration_ms, 1),
        "error": error,
        "trace_id": trace.trace_id if trace is not None else "",
    }

    sink = _sink_path()
    if sink is not None:
        # 配了 sink 就只写文件：评测不该往生产表里留行。
        try:
            serializable = dict(row)
            serializable["created_at"] = row["created_at"].isoformat(timespec="seconds")
            _append_sink(sink, serializable)
            _mark_success()
        except Exception as exc:
            _mark_failure("embedding_usage sink")
            logger.warning("embedding_usage sink 写入失败（不影响业务）：%s", exc)
        return

    if not settings.llm_usage_log:
        # 与 llm_usage 共用一个总开关：关掉计量时两边都不落库，避免只关一半
        return

    from app.repositories.embedding_usage_repository import EmbeddingUsageRepository

    try:
        with _usage_session() as session:
            EmbeddingUsageRepository().create(session, **row)
        _mark_success()
    except Exception as exc:
        _mark_failure("embedding_usage")
        logger.warning("embedding_usage 落库失败（不影响业务）：%s", exc)


def admin_summary(since: datetime | None = None) -> dict:
    """按模型/用途聚合 embedding 用量，供监控页与验收对账。"""
    from datetime import time as dt_time

    start = since or datetime.combine(datetime.now().date(), dt_time.min)
    from app.repositories.embedding_usage_repository import EmbeddingUsageRepository

    with _usage_session() as session:
        rows = EmbeddingUsageRepository().list_since(session, start)

    by_model: dict[str, dict] = {}
    by_purpose: dict[str, dict] = {}
    total = 0
    unknown = 0
    errors = 0
    for r in rows:
        # tokens 保留旧字段名以兼容调用方，但它只是已知小计；unknown 不能填 0。
        known = r.tokens if isinstance(r.tokens, int) else None
        if known is None:
            unknown += 1
        else:
            total += known
        if r.error:
            errors += 1
        entry = by_model.setdefault(
            r.model,
            {
                "model": r.model,
                "calls": 0,
                "tokens": 0,
                "known_tokens": 0,
                "unknown_calls": 0,
                "texts": 0,
                "errors": 0,
            },
        )
        entry["calls"] += 1
        entry["unknown_calls"] += 1 if known is None else 0
        if known is not None:
            entry["tokens"] += known
            entry["known_tokens"] += known
        entry["texts"] += r.texts_count or 0
        entry["errors"] += 1 if r.error else 0
        purpose = by_purpose.setdefault(
            r.purpose,
            {
                "purpose": r.purpose,
                "calls": 0,
                "tokens": 0,
                "known_tokens": 0,
                "unknown_calls": 0,
            },
        )
        purpose["calls"] += 1
        purpose["unknown_calls"] += 1 if known is None else 0
        if known is not None:
            purpose["tokens"] += known
            purpose["known_tokens"] += known

    return {
        "since": start.strftime("%Y-%m-%d %H:%M:%S"),
        "rows": len(rows),
        "tokens": total,
        "known_tokens": total,
        "unknown_calls": unknown,
        "errors": errors,
        "by_model": sorted(by_model.values(), key=lambda item: item["tokens"], reverse=True),
        "by_purpose": sorted(by_purpose.values(), key=lambda item: item["tokens"], reverse=True),
    }


def summarize_sink(path) -> dict:
    """读评测 sink，汇总调用次数与 token。

    文件不存在 = 本次没有发生 embedding 调用（缓存全命中），不是错误。
    `unknown_calls` 是没拿到供应商 usage 的调用数——为了让论文/报告能
    如实写"有 N 次调用未计量"，而不是把它算成 0 token。
    """
    calls = 0
    tokens = 0
    unknown = 0
    target = Path(path)
    if target.exists():
        for line in target.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            calls += 1
            value = row.get("tokens")
            if isinstance(value, int):
                tokens += value
            else:
                unknown += 1
    return {
        "sink": str(target),
        "calls": calls,
        "tokens": tokens,
        "known_tokens": tokens,
        "unknown_calls": unknown,
    }


__all__ = ["record_embedding_usage", "admin_summary", "summarize_sink"]
