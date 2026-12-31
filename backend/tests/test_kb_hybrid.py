"""ISSUE-10（10b）：知识库混合检索（kb_hybrid_enabled，默认关闭）+ RRF 融合。

全部用假 db（similarity_search_with_relevance_scores 返回固定列表）+ 真 BM25Okapi
（语料来自假 docstore），不依赖 DashScope 网络。
"""

from __future__ import annotations

import pytest
from langchain_core.documents import Document

from app.core.config import settings
from app.services.builtin_knowledge_service import BuiltinKnowledgeService, _rrf_merge


class FakeDocstore:
    def __init__(self, docs: list[Document]):
        self._dict = {str(i): doc for i, doc in enumerate(docs)}


class FakeDb:
    """向量路返回固定列表；BM25 路走真 BM25Okapi（语料 = docstore 里的文档）。"""

    def __init__(self, docs: list[Document], pairs: list[tuple]):
        self.docstore = FakeDocstore(docs)
        self._pairs = pairs

    def similarity_search_with_relevance_scores(self, query, k=4):
        return self._pairs[:k]


def _doc(content: str, title: str, category: str) -> Document:
    return Document(page_content=content, metadata={"title": title, "category": category})


DOCS = [
    _doc("RAG 检索增强生成 上下文 大模型", "RAG 基础", "agent_rag"),
    _doc("突发流量 限流 削峰 QPS 保护", "限流削峰", "python_backend"),
    _doc("Redis 缓存与突发流量保护", "Redis 基础", "database"),
]
# 向量路固定返回：A 强相关 0.90；B 中间 0.25（≥ floor 0.20、< 主门槛 0.30）；C 弱 0.10（< floor）
PAIRS = [(DOCS[0], 0.90), (DOCS[1], 0.25), (DOCS[2], 0.10)]


def _service(pairs=PAIRS) -> BuiltinKnowledgeService:
    service = BuiltinKnowledgeService()
    service._load_db = lambda: FakeDb(list(DOCS), pairs)
    return service


def test_rrf_merge_order_and_tiebreak():
    """两路排名的 RRF：b 在两路都靠前应排第一；并列时稳定。"""
    from types import SimpleNamespace

    a = SimpleNamespace(page_content="a")
    b = SimpleNamespace(page_content="b")
    c = SimpleNamespace(page_content="c")
    merged = _rrf_merge([[a, b, c], [b, c, a]], k=60)
    assert merged == [b, a, c]

    assert _rrf_merge([[c, b, a]], k=60) == [c, b, a]  # 单路 = 原序
    assert _rrf_merge([], k=60) == []


def test_flag_off_matches_legacy_vector_only():
    """开关关（默认）：与旧实现等价——只有 ≥ 主门槛的条目按向量序返回。"""
    assert settings.kb_hybrid_enabled is False
    results = _service().retrieve("任意", k=3)
    assert [r["title"] for r in results] == ["RAG 基础"]
    assert results[0]["score"] == pytest.approx(0.9, abs=1e-3)


def test_hybrid_admits_bm25_hit_with_mid_vector_score_and_blocks_weak():
    """开关开：B（向量 0.25 ≥ floor 0.20 且 BM25 top-k）被放行；C（向量 0.10 < floor）被拦；
    入选条目按 RRF 融合排序，score 仍返回向量分。"""
    service = _service()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "kb_hybrid_enabled", True)
        results = service.retrieve("突发流量", k=3)
    # B：BM25 第 1 + 向量第 2 → 融合分最高排前；A：仅向量路 → 排后；C：< floor 被拦
    assert [r["title"] for r in results] == ["限流削峰", "RAG 基础"]
    assert results[0]["score"] == pytest.approx(0.25, abs=1e-3)
    assert results[1]["score"] == pytest.approx(0.9, abs=1e-3)


def test_hybrid_category_filter_and_k_truncation_unchanged():
    """category 过滤与 k 截断语义与开关关闭时一致。"""
    service = _service()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "kb_hybrid_enabled", True)
        results = service.retrieve("突发流量", k=1, category="agent_rag")
    assert [r["title"] for r in results] == ["RAG 基础"]
    assert all(r["category"] == "agent_rag" for r in results)


def test_hybrid_falls_back_to_vector_when_rank_bm25_missing(monkeypatch):
    """rank_bm25 缺失：退回纯向量（语义同开关关闭），不抛异常。"""
    import importlib.util

    original = importlib.util.find_spec

    def fake_find_spec(name, *args, **kwargs):
        if name == "rank_bm25":
            return None
        return original(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    service = _service()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "kb_hybrid_enabled", True)
        results = service.retrieve("突发流量", k=3)
    assert [r["title"] for r in results] == ["RAG 基础"]


def test_hybrid_uses_same_tokenizer_as_conversation_retrieval(monkeypatch):
    """BM25 语料分词跟随 BM25_TOKENIZER 配置：切到 char_bigram 后仍能命中目标条目。"""
    monkeypatch.setattr(settings, "bm25_tokenizer", "char_bigram")
    service = _service()
    service._kb_bm25 = None  # 换分词器必须重建（对齐运行中改配置需清缓存的口径）
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "kb_hybrid_enabled", True)
        results = service.retrieve("突发流量", k=3)
    assert "限流削峰" in [r["title"] for r in results]
