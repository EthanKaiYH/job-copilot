"""带计量的 DashScope embedding 客户端。

为什么不用 `langchain_community.DashScopeEmbeddings`：它的 `embed_documents`
只把 `resp.output["embeddings"]` 交出去，**把 `resp.usage` 丢了**，而它内部又
按 `BATCH_SIZE` 自己分批——调用次数和 token 数在外面都拿不到。要按"以后都用
这个做测评"的口径计量，只能自己调一次 API 拿一次 usage。

对外仍然是 `Embeddings` 接口：`FAISS.from_texts` / `similarity_search` 按
`isinstance(..., Embeddings)` 分流，所以必须继承，不能鸭子类型。

计量口径：
- `tokens` = DashScope 返回的 `usage.total_tokens`，供应商计数，非估算；
- 一次 HTTP 调用记一行，`texts_count` 是本批送进去的文本条数；
- 失败调用也记一行（`tokens=None`），不能因为失败就从账本上消失。
"""

from __future__ import annotations

import logging
import time
from typing import Any, List

from langchain_core.embeddings import Embeddings

from app.core.config import settings
from app.core.embedding_usage import record_embedding_usage

logger = logging.getLogger(__name__)

# v3 默认沿用 langchain 的保守批量 6；同步接口单次请求硬上限为 10。
DEFAULT_BATCH_SIZE = 6
_V3_MAX_BATCH_SIZE = 10
# 429 / 5xx 才重试；400/401 重试多少次都是错的
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class EmbeddingCallError(RuntimeError):
    """embedding 调用失败。消息里只放 code/message，不放 api key。"""


class MeteredDashScopeEmbeddings(Embeddings):
    """DashScope embedding 的计量封装。

    `caller` 只为测试注入：默认解析成 `dashscope.TextEmbedding.call`。
    """

    def __init__(
        self,
        model: str | None = None,
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
        max_retries: int = 2,
        retry_base_seconds: float = 0.5,
        caller: Any = None,
        api_key: str | None = None,
    ) -> None:
        resolved_model = (model or settings.embedding_model or "qwen3.7-text-embedding-flash").strip()
        self.model = resolved_model
        effective_batch_size = max(1, int(batch_size))
        if resolved_model == "text-embedding-v3" and effective_batch_size > _V3_MAX_BATCH_SIZE:
            logger.warning(
                "text-embedding-v3 batch_size=%s 超过单次请求上限，本次钳制为 %s",
                effective_batch_size,
                _V3_MAX_BATCH_SIZE,
            )
            effective_batch_size = _V3_MAX_BATCH_SIZE
        self.batch_size = effective_batch_size
        self.max_retries = max(0, int(max_retries))
        self.retry_base_seconds = retry_base_seconds
        self._caller = caller
        # None 时保持 SDK 原有凭据解析；显式 Key 只用于本次物理请求。
        self.api_key = api_key

    # ------------------------------------------------------------------
    # Embeddings 接口
    # ------------------------------------------------------------------

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        return self._embed(texts, text_type="document")

    def embed_query(self, text: str) -> List[float]:
        vectors = self._embed([text], text_type="query")
        return vectors[0] if vectors else []

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _resolve_caller(self):
        if self._caller is None:
            from dashscope import TextEmbedding

            self._caller = TextEmbedding.call
        return self._caller

    def _embed(self, texts: List[str], *, text_type: str) -> List[List[float]]:
        if not texts:
            return []

        caller = self._resolve_caller()
        vectors: List[List[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = texts[start : start + self.batch_size]
            vectors.extend(self._embed_batch(caller, batch, text_type))
        return vectors

    def _embed_batch(self, caller, batch: List[str], text_type: str) -> List[List[float]]:
        attempt = 0
        while True:
            started = time.perf_counter()
            request = {"model": self.model, "input": batch, "text_type": text_type}
            if self.api_key is not None:
                request["api_key"] = self.api_key
            try:
                resp = caller(**request)
            except Exception as exc:  # 网络层直接抛（超时、连接重置）
                elapsed = (time.perf_counter() - started) * 1000.0
                _safe_record(
                    model=self.model,
                    text_type=text_type,
                    texts_count=len(batch),
                    tokens=None,
                    duration_ms=elapsed,
                    error=type(exc).__name__,
                )
                if attempt < self.max_retries:
                    attempt += 1
                    self._sleep(attempt)
                    continue
                raise EmbeddingCallError(f"embedding 调用异常：{type(exc).__name__}") from exc

            elapsed = (time.perf_counter() - started) * 1000.0
            status = getattr(resp, "status_code", 0) or 0

            if status == 200:
                items = (getattr(resp, "output", None) or {}).get("embeddings") or []
                # 供应商按 text_index 标注序号，不保证返回顺序；排序后再取，避免
                # 向量与文本错位（错位不会报错，只会让检索结果莫名其妙）
                ordered = sorted(items, key=lambda item: item.get("text_index", 0))
                _safe_record(
                    model=self.model,
                    text_type=text_type,
                    texts_count=len(batch),
                    tokens=_extract_total_tokens(resp),
                    duration_ms=elapsed,
                    error=None,
                )
                return [item["embedding"] for item in ordered]

            _safe_record(
                model=self.model,
                text_type=text_type,
                texts_count=len(batch),
                # 错误响应若仍带供应商 usage，也保留真实值；没有才是 unknown。
                tokens=_extract_total_tokens(resp),
                duration_ms=elapsed,
                error=f"HTTP {status}",
            )
            if status in _RETRYABLE_STATUS and attempt < self.max_retries:
                attempt += 1
                self._sleep(attempt)
                continue

            code = getattr(resp, "code", "") or ""
            message = getattr(resp, "message", "") or ""
            raise EmbeddingCallError(
                f"embedding 调用失败：HTTP {status} {code} {message}".strip()
            )

    def _sleep(self, attempt: int) -> None:
        time.sleep(self.retry_base_seconds * (2 ** (attempt - 1)))


def _safe_record(**kwargs) -> None:
    """计量绝不允许挂业务。

    `record_embedding_usage` 自己已经吞了落库/写文件的异常，但导入失败、
    配置读炸这类硬错误仍会冒出来；这里再兜一层，保证 embedding 返回不受影响。
    """
    try:
        record_embedding_usage(**kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.warning("embedding 计量记录失败（不影响业务）：%s", exc)


def _extract_total_tokens(resp: Any) -> int | None:
    """从响应里取 usage.total_tokens；取不到就是 None，不能当成 0。"""
    usage = getattr(resp, "usage", None)
    if isinstance(usage, dict):
        value = usage.get("total_tokens")
    else:
        value = getattr(usage, "total_tokens", None)
    return int(value) if isinstance(value, int) else None


__all__ = ["MeteredDashScopeEmbeddings", "EmbeddingCallError", "DEFAULT_BATCH_SIZE"]
