"""ISSUE-08：入库与检索去重（开关 rag_dedup_enabled，W3-B 起默认开启）。

锁定四件事：规范化函数本身的语义；同批/跨次入库去重；
检索合并与知识库追加的跨源去重；以及"开关关闭时行为与改动前一致"（对照用例）。
默认值的依据见 docs/audit-remediation/baseline/EXPERIMENT_DEDUP.md；
对照用例一律显式把开关打桩为 False，不依赖当前默认值。
"""

from __future__ import annotations

from app.services.index_integrity import save_trusted_index
import os
import tempfile
import unittest
from unittest.mock import patch

from langchain_community.vectorstores import FAISS
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings

from app.core.config import settings
from app.services.document_index_service import (
    DocumentIndexService,
    content_hash,
    normalize_for_dedup,
)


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


class NormalizeForDedupTest(unittest.TestCase):
    def test_strips_filename_prefix_and_unifies_case_and_whitespace(self):
        self.assertEqual(
            normalize_for_dedup("文件名：我的简历.docx\nRAG 是检索增强生成"),
            "rag 是检索增强生成",
        )

    def test_same_content_different_prefix_and_whitespace_collide(self):
        # 同一份内容，换文件名 + 空白差异 + 大小写差异 → 规范化后必须相同
        a = normalize_for_dedup("文件名：a.txt\nHello  World")
        b = normalize_for_dedup("文件名：b.txt\nhello world")
        self.assertEqual(a, b)

    def test_text_without_prefix_is_kept_intact(self):
        self.assertEqual(normalize_for_dedup("纯文本内容"), "纯文本内容")

    def test_content_hash_is_deterministic_hex256(self):
        first = content_hash("abc")
        self.assertEqual(first, content_hash("abc"))
        self.assertEqual(len(first), 64)
        int(first, 16)  # 十六进制可解析
        self.assertNotEqual(first, content_hash("abd"))


class _IndexFixture(unittest.TestCase):
    """共享的打桩：索引目录指向临时目录，embedding 用确定性假向量。"""

    def setUp(self):
        self.service = DocumentIndexService()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.index_dir = os.path.join(self._tmp.name, "index")
        os.makedirs(self.index_dir, exist_ok=True)
        for target, replacement in [
            ("_get_conversation_index_dir", lambda cid: self.index_dir),
            ("_ensure_embeddings", lambda: DeterministicFakeEmbeddings()),
            ("_chunk_text", lambda text: [text]),
        ]:
            patcher = patch.object(self.service, target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _make_document(self, doc_id: str, content: str) -> dict:
        parsed_text_path = os.path.join(self._tmp.name, f"{doc_id}.txt")
        with open(parsed_text_path, "w", encoding="utf-8") as f:
            f.write(content)
        return {
            "document_id": doc_id,
            "original_name": f"{doc_id}.txt",
            "parsed_text_path": parsed_text_path,
        }

    def _build_existing_index(self, texts: list[str]) -> None:
        metas = [{"original_name": f"existing_{i}.txt"} for i in range(len(texts))]
        save_trusted_index(FAISS.from_texts(texts, DeterministicFakeEmbeddings(), metadatas=metas), self.index_dir)


class IngestDedupTest(_IndexFixture):
    def test_same_batch_duplicate_chunks_kept_once(self):
        """开关开：同批两个文档内容相同（仅文件名前缀不同）→ 只保留 1 片。"""
        docs = [self._make_document("doc_1", "重复内容"), self._make_document("doc_2", "重复内容")]
        with patch.object(settings, "rag_dedup_enabled", True):
            texts, metadatas = self.service._build_chunks("conv_x", docs)
        self.assertEqual(len(texts), 1)
        self.assertEqual(metadatas[0]["document_id"], "doc_1")  # 保留先到者

    def test_same_batch_duplicate_chunks_kept_when_disabled(self):
        """开关关（对照）：行为与改动前一致，两片都保留。"""
        docs = [self._make_document("doc_1", "重复内容"), self._make_document("doc_2", "重复内容")]
        with patch.object(settings, "rag_dedup_enabled", False):
            texts, _ = self.service._build_chunks("conv_x", docs)
        self.assertEqual(len(texts), 2)

    def test_reupload_same_content_with_new_document_id_is_deduped(self):
        """同一文件重复上传拿到不同 document_id：doc_id 去重拦不住，内容去重拦得住。"""
        self._build_existing_index(["文件名：doc_1.txt\n独有内容"])
        new_doc = self._make_document("doc_9", "独有内容")
        with patch.object(settings, "rag_dedup_enabled", True):
            result = self.service.add_document_to_index("conv_x", new_doc, [new_doc])
        self.assertEqual(result, {"chunk_count": 0, "mode": "deduped"})

    def test_reupload_same_content_is_incremental_when_disabled(self):
        """开关关（对照）：重复内容照常入库，行为与改动前一致。"""
        self._build_existing_index(["文件名：doc_1.txt\n独有内容"])
        new_doc = self._make_document("doc_9", "独有内容")
        with patch.object(settings, "rag_dedup_enabled", False):
            result = self.service.add_document_to_index("conv_x", new_doc, [new_doc])
        self.assertEqual(result, {"chunk_count": 1, "mode": "incremental"})


class RetrievalDedupTest(_IndexFixture):
    def _retrieve(self, vector_docs, bm25_docs):
        self.service._search_conversation_docs = lambda db, query, limit: vector_docs
        self.service._bm25_retrieve = lambda conversation_id, query, k: bm25_docs
        # 重排直接截断，只考察合并去重的结果
        self.service._rerank_docs = lambda query, docs, top_k, lists=None: docs[:top_k]
        return self.service._hybrid_retrieve(None, "conv_x", "任意查询", 4)

    def test_normalized_duplicates_merged_across_channels(self):
        """开关开：两路召回的"规范化同文"分片（原文大小写不同）合并成一条。"""
        vector_docs = [Document(page_content="文件名：a.txt\nKafka 削峰")]
        bm25_docs = [Document(page_content="kafka 削峰")]
        with patch.object(settings, "rag_dedup_enabled", True):
            merged = self._retrieve(vector_docs, bm25_docs)
        self.assertEqual([doc.page_content for doc in merged], ["文件名：a.txt\nKafka 削峰"])

    def test_normalized_duplicates_kept_when_disabled(self):
        """开关关（对照）：只按 page_content 精确去重，原文不同则两条都保留。"""
        vector_docs = [Document(page_content="文件名：a.txt\nKafka 削峰")]
        bm25_docs = [Document(page_content="kafka 削峰")]
        with patch.object(settings, "rag_dedup_enabled", False):
            merged = self._retrieve(vector_docs, bm25_docs)
        self.assertEqual(len(merged), 2)

    def test_identical_page_content_still_deduped_when_disabled(self):
        """开关关（对照）：原有精确去重语义保持——完全同文只留一条。"""
        vector_docs = [Document(page_content="同文分片")]
        bm25_docs = [Document(page_content="同文分片")]
        with patch.object(settings, "rag_dedup_enabled", False):
            merged = self._retrieve(vector_docs, bm25_docs)
        self.assertEqual(len(merged), 1)


class KbCrossSourceDedupTest(_IndexFixture):
    def _service_with_kb(self, items):
        class FakeBuiltin:
            def __init__(self):
                self.items = items

            def retrieve(self, query, k=3, category=None, score_threshold=None):
                return self.items[:k]

        self.service.builtin_knowledge_service = FakeBuiltin()

    def test_kb_entry_same_content_as_user_doc_is_filtered(self):
        """开关开：知识库条目与用户文档规范化同文时不再重复注入。"""
        user_docs = [Document(page_content="文件名：a.txt\nRAG 是检索增强生成")]
        self._service_with_kb([
            {"title": "RAG 基础", "category": "agent_rag", "content": "rag 是检索增强生成", "score": 0.9},
        ])
        with patch.object(settings, "rag_dedup_enabled", True):
            result = self.service._supplement_with_builtin_knowledge(user_docs, "什么是 RAG")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].metadata.get("source", ""), "")  # 只剩用户文档

    def test_kb_entry_kept_when_disabled(self):
        """开关关（对照）：与用户文档同文的 KB 条目照旧追加，行为与改动前一致。"""
        user_docs = [Document(page_content="文件名：a.txt\nRAG 是检索增强生成")]
        self._service_with_kb([
            {"title": "RAG 基础", "category": "agent_rag", "content": "rag 是检索增强生成", "score": 0.9},
        ])
        with patch.object(settings, "rag_dedup_enabled", False):
            result = self.service._supplement_with_builtin_knowledge(user_docs, "什么是 RAG")
        self.assertEqual(len(result), 2)
        self.assertEqual(result[1].metadata.get("source"), "builtin_knowledge_base")

    def test_kb_entry_different_content_is_kept_when_enabled(self):
        """开关开：内容不同的 KB 条目照常注入，别把功能打死。"""
        user_docs = [Document(page_content="文件名：a.txt\nRAG 是检索增强生成")]
        self._service_with_kb([
            {"title": "装饰器", "category": "python_backend", "content": "装饰器是高阶函数", "score": 0.9},
        ])
        with patch.object(settings, "rag_dedup_enabled", True):
            result = self.service._supplement_with_builtin_knowledge(user_docs, "什么是装饰器")
        self.assertEqual(len(result), 2)


if __name__ == "__main__":
    unittest.main()
