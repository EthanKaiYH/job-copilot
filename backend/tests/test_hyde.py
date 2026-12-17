"""ISSUE-07：HyDE 查询扩展（开关 rag_hyde_enabled，默认关闭）。

锁定四件事：开关关闭时代码路径与改动前一致；开启时只有向量通道拿到
「问题 + 假想答案」，BM25 与重排仍用原始 query；LLM 异常/空输出回退原 query；
build_chat_llm 的参数（model/temperature/enable_thinking/max_tokens）按配置传入。
默认关闭：是否启用由离线评测对照（exp-hyde vs baseline-main）决定。
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.documents import Document

from app.core.config import settings
from app.services.document_index_service import DocumentIndexService


class _CapturingRetriever:
    """记录 get_relevant_documents 收到的 query，返回预先准备好的文档。"""

    def __init__(self, docs):
        self.docs = docs
        self.queries: list[str] = []

    def get_relevant_documents(self, query, **kwargs):
        self.queries.append(query)
        return list(self.docs)


class _CapturingDB:
    """假 FAISS 库：按 search_type 分发到对应的捕获 retriever。"""

    def __init__(self, docs=None):
        self.docs = docs or []
        self.threshold = _CapturingRetriever(self.docs)
        self.fallback = _CapturingRetriever(self.docs)

    def as_retriever(self, search_type, **kwargs):
        if search_type == "similarity_score_threshold":
            return self.threshold
        return self.fallback


class HydeExpandTest(unittest.TestCase):
    """_hyde_expand 本身的契约：成功返回假想答案，异常/空输出回退原 query。"""

    def setUp(self):
        self.service = DocumentIndexService()

    def _patch_llm(self, response=None, exc=None):
        llm = SimpleNamespace(invoke=self._invoke(response, exc))
        captured: dict = {}

        def factory(**kwargs):
            captured.update(kwargs)
            return llm

        patcher = patch("app.core.llm_factory.build_chat_llm", side_effect=factory)
        return patcher, captured

    @staticmethod
    def _invoke(response, exc):
        def _inner(prompt):
            if exc:
                raise exc
            return SimpleNamespace(content=response)

        return _inner

    def test_returns_hypothesis_on_success(self):
        patcher, _ = self._patch_llm(response="假想答案内容。")
        with patcher:
            self.assertEqual(self.service._hyde_expand("什么是 RAG？"), "假想答案内容。")

    def test_exception_falls_back_to_original_query(self):
        patcher, _ = self._patch_llm(exc=RuntimeError("网络炸了"))
        with patcher, self.assertLogs("app.services.document_index_service", level="WARNING"):
            self.assertEqual(self.service._hyde_expand("原始问题"), "原始问题")

    def test_blank_output_falls_back_to_original_query(self):
        for blank in ("", "   "):
            with self.subTest(blank=blank):
                patcher, _ = self._patch_llm(response=blank)
                with patcher, self.assertLogs(
                    "app.services.document_index_service", level="WARNING"
                ):
                    self.assertEqual(self.service._hyde_expand("原始问题"), "原始问题")

    def test_build_chat_llm_receives_settings_parameters(self):
        patcher, captured = self._patch_llm(response="答案")
        with patcher, patch.object(settings, "rag_hyde_max_tokens", 77):
            self.service._hyde_expand("问题")
        self.assertEqual(captured["model"], settings.llm_small_model)
        self.assertEqual(captured["temperature"], 0.3)
        self.assertIs(captured["enable_thinking"], False)
        self.assertEqual(captured["max_tokens"], 77)


class VectorChannelHydeTest(unittest.TestCase):
    """开关语义：关闭路径不变；开启只改向量通道的检索输入。"""

    def setUp(self):
        self.service = DocumentIndexService()
        self.docs = [Document(page_content="向量分片", metadata={"score": 0.9})]

    def test_disabled_uses_original_query_and_never_calls_llm(self):
        db = _CapturingDB(docs=self.docs)
        with patch.object(settings, "rag_hyde_enabled", False), patch(
            "app.core.llm_factory.build_chat_llm"
        ) as mock_factory:
            docs = self.service._search_conversation_docs(db, "原始问题", limit=4)
        self.assertEqual([d.page_content for d in docs], ["向量分片"])
        self.assertEqual(db.threshold.queries, ["原始问题"])
        mock_factory.assert_not_called()

    def test_enabled_vector_channel_receives_query_plus_hypothesis(self):
        db = _CapturingDB(docs=self.docs)
        llm = SimpleNamespace(invoke=lambda prompt: SimpleNamespace(content="假想答案。"))
        with patch.object(settings, "rag_hyde_enabled", True), patch(
            "app.core.llm_factory.build_chat_llm", return_value=llm
        ):
            self.service._search_conversation_docs(db, "什么是 RAG？", limit=4)
        self.assertEqual(db.threshold.queries, ["什么是 RAG？\n假想答案。"])

    def test_enabled_llm_failure_falls_back_to_original_query(self):
        db = _CapturingDB(docs=self.docs)

        def boom(prompt):
            raise RuntimeError("LLM 不可用")

        llm = SimpleNamespace(invoke=boom)
        with patch.object(settings, "rag_hyde_enabled", True), patch(
            "app.core.llm_factory.build_chat_llm", return_value=llm
        ), self.assertLogs("app.services.document_index_service", level="WARNING"):
            self.service._search_conversation_docs(db, "原始问题", limit=4)
        self.assertEqual(db.threshold.queries, ["原始问题"])

    def test_enabled_bm25_and_rerank_receive_original_query(self):
        db = _CapturingDB(docs=self.docs)
        bm25_queries: list[str] = []
        llm = SimpleNamespace(invoke=lambda prompt: SimpleNamespace(content="假想答案。"))
        with patch.object(settings, "rag_hyde_enabled", True), patch.object(
            settings, "rerank_strategy", "off"
        ), patch.object(
            self.service,
            "_bm25_retrieve",
            side_effect=lambda cid, query, k: bm25_queries.append(query)
            or [Document(page_content="BM25 分片", metadata={"score": 1.0})],
        ), patch(
            "app.core.llm_factory.build_chat_llm", return_value=llm
        ):
            merged = self.service._hybrid_retrieve(db, "conv_1", "原始问题", limit=4)
        # 向量通道拿到「问题 + 假想答案」，BM25 通道拿到原 query
        self.assertEqual(db.threshold.queries, ["原始问题\n假想答案。"])
        self.assertEqual(bm25_queries, ["原始问题"])
        self.assertEqual(
            sorted(d.page_content for d in merged), ["BM25 分片", "向量分片"]
        )


if __name__ == "__main__":
    unittest.main()
