"""ISSUE-09：BM25 分词策略可配置（char / char_bigram / jieba，默认 char）。

锁定四件事：char 与改动前逐字一致（硬编码样例）；char_bigram 的二元组规则；
jieba 的过滤口径与缺失回退；建库与查询共用同一策略（检索排序可用）。
"""

from __future__ import annotations

from app.services.index_integrity import save_trusted_index
import logging
import sys

import pytest
from langchain_community.vectorstores import FAISS
from langchain_core.embeddings import Embeddings

import app.services.document_index_service as dis
from app.core.config import settings
from app.services.document_index_service import DocumentIndexService


class DeterministicFakeEmbeddings(Embeddings):
    """确定性假向量，让 FAISS 单测不依赖 DashScope 网络。"""

    @staticmethod
    def _embed(text: str) -> list[float]:
        seed = sum(ord(char) for char in text) or 1
        return [float((seed * (index + 1)) % 17) for index in range(8)]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


# ---------------------------------------------------------------------------
# char：与改动前的正则逐字一致（硬编码样例锁定，防止"顺手优化"破坏历史索引兼容）
# ---------------------------------------------------------------------------
CHAR_SAMPLES = [
    ("突发流量！Kafka 削峰 QPS 8000。",
     ["突", "发", "流", "量", "kafka", "削", "峰", "qps", "8000"]),
    ("RAG（检索增强生成）2024",
     ["rag", "检", "索", "增", "强", "生", "成", "2024"]),
    ("B+树 索引！", ["b", "树", "索", "引"]),
    ("Ｋａｆｋａ", []),  # 全角字母不在历史字符集内，保持丢弃（兼容旧索引口径）
    ("!!！！", []),
    ("", []),
]


@pytest.mark.parametrize("text,expected", CHAR_SAMPLES)
def test_char_matches_legacy_output(text, expected, monkeypatch):
    monkeypatch.setattr(settings, "bm25_tokenizer", "char")
    # 静态方法保持两种调用方式都可用（既有测试两种都在用）
    assert DocumentIndexService._tokenize(text) == expected
    assert DocumentIndexService()._tokenize(text) == expected


def test_char_equals_original_regex_for_free_text(monkeypatch):
    """任意样例上与改动前的原始实现逐项一致。"""
    monkeypatch.setattr(settings, "bm25_tokenizer", "char")
    import re
    samples = ["他怎么扛住突发流量的，Kafka 削峰 QPS 8000", "MiXeDCase123 中文English混排"]
    for text in samples:
        assert DocumentIndexService._tokenize(text) == re.findall(r"[一-鿿]|[a-zA-Z0-9]+", text.lower())


# ---------------------------------------------------------------------------
# char_bigram
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text,expected", [
    ("突发流量", ["突发", "发流", "流量"]),
    ("Kafka 削峰 QPS 8000", ["kafka", "削峰", "qps", "8000"]),
    ("突发流量！Kafka", ["突发", "发流", "流量", "kafka"]),
    ("人", ["人"]),          # 单个汉字取该字
    ("OK好", ["ok", "好"]),  # 英文词保持原样
    ("", []),
])
def test_char_bigram(text, expected, monkeypatch):
    monkeypatch.setattr(settings, "bm25_tokenizer", "char_bigram")
    assert DocumentIndexService._tokenize(text) == expected


# ---------------------------------------------------------------------------
# jieba
# ---------------------------------------------------------------------------
def test_jieba_filters_punctuation_and_lowercases(monkeypatch):
    pytest.importorskip("jieba")
    monkeypatch.setattr(settings, "bm25_tokenizer", "jieba")
    monkeypatch.setattr(dis, "_jieba_module", None)
    monkeypatch.setattr(dis, "_jieba_import_failed", False)

    tokens = DocumentIndexService._tokenize("你好！世界。Kafka")

    assert tokens == ["你好", "世界", "kafka"]


def test_jieba_empty_and_punctuation_only(monkeypatch):
    pytest.importorskip("jieba")
    monkeypatch.setattr(settings, "bm25_tokenizer", "jieba")
    monkeypatch.setattr(dis, "_jieba_module", None)
    monkeypatch.setattr(dis, "_jieba_import_failed", False)

    assert DocumentIndexService._tokenize("") == []
    assert DocumentIndexService._tokenize("!!！！。，") == []


def test_jieba_missing_falls_back_to_char(monkeypatch, caplog):
    """jieba 导入失败：回退按字切分，只警告一次，不抛异常。"""
    monkeypatch.setattr(settings, "bm25_tokenizer", "jieba")
    monkeypatch.setattr(dis, "_jieba_module", None)
    monkeypatch.setattr(dis, "_jieba_import_failed", False)
    monkeypatch.setitem(sys.modules, "jieba", None)  # 让 import jieba 抛 ImportError

    with caplog.at_level(logging.WARNING, logger="app.services.document_index_service"):
        first = DocumentIndexService._tokenize("突发流量")
        second = DocumentIndexService._tokenize("第二次调用")

    assert first == ["突", "发", "流", "量"]
    assert second == ["第", "二", "次", "调", "用"]
    warnings = [r for r in caplog.records if "jieba" in r.message]
    assert len(warnings) == 1  # 只在第一次失败时警告


# ---------------------------------------------------------------------------
# 非法配置：回退 char 并只警告一次
# ---------------------------------------------------------------------------
def test_illegal_config_falls_back_to_char_and_warns_once(monkeypatch, caplog):
    monkeypatch.setattr(settings, "bm25_tokenizer", "bogus")
    monkeypatch.setattr(dis, "_tokenizer_config_warned", False)

    with caplog.at_level(logging.WARNING, logger="app.services.document_index_service"):
        first = DocumentIndexService._tokenize("突发流量")
        DocumentIndexService._tokenize("第二次")

    assert first == ["突", "发", "流", "量"]
    warnings = [r for r in caplog.records if "BM25_TOKENIZER" in r.message]
    assert len(warnings) == 1


# ---------------------------------------------------------------------------
# 建库与查询必须共用同一分词器（小语料上目标文档应排第一）
# ---------------------------------------------------------------------------
_CORPUS = [
    "数据库索引使用 B+ 树提高查询速度",
    "大促期间通过限流和缓存扛住突发流量",
    "今天天气不错适合出门散步",
]


def _build_and_query(tmp_path, conv_id, query):
    index_dir = tmp_path / conv_id
    save_trusted_index(FAISS.from_texts(_CORPUS, DeterministicFakeEmbeddings()), str(index_dir))
    service = DocumentIndexService()
    service._get_conversation_index_dir = lambda cid: str(index_dir)
    data = service._get_or_build_bm25_index(conv_id)
    assert data is not None
    docs = service._bm25_retrieve(conv_id, query, k=3)
    return data, docs


def test_bm25_build_and_query_share_tokenizer_char_bigram(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "bm25_tokenizer", "char_bigram")
    _, docs = _build_and_query(tmp_path, "conv_bigram", "突发流量")
    assert docs, "char_bigram 下应命中目标文档"
    assert "突发流量" in docs[0].page_content


def test_bm25_build_and_query_share_tokenizer_jieba(tmp_path, monkeypatch):
    pytest.importorskip("jieba")
    monkeypatch.setattr(settings, "bm25_tokenizer", "jieba")
    monkeypatch.setattr(dis, "_jieba_module", None)
    monkeypatch.setattr(dis, "_jieba_import_failed", False)
    _, docs = _build_and_query(tmp_path, "conv_jieba", "突发流量")
    assert docs, "jieba 下应命中目标文档"
    assert "突发流量" in docs[0].page_content


def test_bm25_build_and_query_share_tokenizer_char(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "bm25_tokenizer", "char")
    data, docs = _build_and_query(tmp_path, "conv_char", "流量")
    assert docs
    assert "突发流量" in docs[0].page_content
    # 建库确实用了同一策略：avgdl 与"当前策略切出的语料 token 均长"一致
    expected_avg = sum(len(DocumentIndexService._tokenize(t)) for t in _CORPUS) / len(_CORPUS)
    assert abs(data["bm25"].avgdl - expected_avg) < 1e-6


def test_warm_tokenizer_noop_for_non_jieba(monkeypatch):
    """非 jieba 配置下预热必须是无操作（lifespan 每次启动都调它）。"""
    monkeypatch.setattr(settings, "bm25_tokenizer", "char")
    dis.warm_tokenizer()  # 不应导入 jieba、不应抛异常
