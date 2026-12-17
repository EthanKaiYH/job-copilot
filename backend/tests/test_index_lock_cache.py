"""ISSUE-11：会话索引的写锁、可选 LRU 缓存与 .tmp 临时目录清理。

锁定：并发重建不产生损坏索引；缓存命中后 FAISS.load_local 只调一次、mtime
变化后重读、add/delete 正确失效；add 绕过缓存不污染；清理只删过期的 .tmp 目录。
"""

from __future__ import annotations

import os
import threading
import time

import pytest
from langchain_core.embeddings import Embeddings

import app.services.document_index_service as dis
from app.core.config import settings
from app.services.document_index_service import (
    DocumentIndexService,
    cleanup_stale_tmp_indexes,
)
from app.utils import ResourceUtils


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


@pytest.fixture
def service(tmp_path, monkeypatch):
    svc = DocumentIndexService()
    index_dir = tmp_path / "index"
    index_dir.mkdir()
    monkeypatch.setattr(svc, "_get_conversation_index_dir", lambda cid: str(index_dir), raising=False)
    monkeypatch.setattr(svc, "_ensure_embeddings", lambda: DeterministicFakeEmbeddings())
    monkeypatch.setattr(svc, "_chunk_text", lambda text: [text])
    svc._index_dir_path = str(index_dir)  # 供断言用
    return svc


def _make_document(tmp_path: str, doc_id: str, content: str) -> dict:
    parsed_text_path = os.path.join(tmp_path, f"{doc_id}.txt")
    with open(parsed_text_path, "w", encoding="utf-8") as f:
        f.write(content)
    return {
        "document_id": doc_id,
        "original_name": f"{doc_id}.txt",
        "parsed_text_path": parsed_text_path,
    }


def _stored_contents(db) -> list[str]:
    return [doc.page_content for doc in db.docstore._dict.values()]


# ---------------------------------------------------------------------------
# 写锁：并发重建
# ---------------------------------------------------------------------------
def test_concurrent_rebuilds_produce_valid_index(service, tmp_path):
    documents = [_make_document(str(tmp_path), "doc_a", "并发重建内容")]
    errors: list[Exception] = []

    def worker():
        try:
            service.rebuild_conversation_index("conv_cc", documents)
        except Exception as exc:  # 并发竞态会让 save_local/rename 失败
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"并发重建出现异常：{errors}"
    db = service._load_conversation_db("conv_cc")
    assert db is not None
    assert len(_stored_contents(db)) == 1  # 全部线程写同一份文档 → 1 片
    assert not os.path.isdir(service._index_dir_path + ".tmp")  # 无遗留临时目录


# ---------------------------------------------------------------------------
# LRU 缓存（默认关闭；开启后命中/失效行为）
# ---------------------------------------------------------------------------
def _count_load_local(monkeypatch) -> dict:
    original = dis.FAISS.load_local
    calls = {"n": 0}

    def counting(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(dis.FAISS, "load_local", counting)
    return calls


def test_cache_hit_avoids_reload(service, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "conversation_index_cache_size", 2)
    documents = [_make_document(str(tmp_path), "doc_a", "缓存命中内容")]
    service.rebuild_conversation_index("conv_c1", documents)
    # 固定 mtime，保证"未变化"判断确定
    os.utime(os.path.join(service._index_dir_path, "index.faiss"), ns=(12345, 12345))
    calls = _count_load_local(monkeypatch)

    first = service._load_conversation_db("conv_c1")
    second = service._load_conversation_db("conv_c1")
    third = service._load_conversation_db("conv_c1")

    assert calls["n"] == 1  # 只有第一次真正读盘
    assert first is second is third


def test_cache_reloads_after_mtime_change(service, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "conversation_index_cache_size", 2)
    service.rebuild_conversation_index("conv_c2", [_make_document(str(tmp_path), "doc_a", "旧内容")])
    os.utime(os.path.join(service._index_dir_path, "index.faiss"), ns=(12345, 12345))
    assert [d.page_content for d in service._load_conversation_db("conv_c2").docstore._dict.values()] \
        == ["文件名：doc_a.txt\n旧内容"]

    service.rebuild_conversation_index("conv_c2", [_make_document(str(tmp_path), "doc_a", "新内容")])
    os.utime(os.path.join(service._index_dir_path, "index.faiss"), ns=(67890, 67890))

    db = service._load_conversation_db("conv_c2")
    assert [d.page_content for d in db.docstore._dict.values()] == ["文件名：doc_a.txt\n新内容"]


def test_add_document_does_not_pollute_cache(service, tmp_path, monkeypatch):
    """add 绕过缓存读盘、写完失效缓存：缓存里的旧对象不被原地修改，后续读到新内容。"""
    monkeypatch.setattr(settings, "conversation_index_cache_size", 2)
    service.rebuild_conversation_index("conv_c3", [_make_document(str(tmp_path), "doc_1", "已有内容")])
    cached_db = service._load_conversation_db("conv_c3")
    assert len(cached_db.docstore._dict) == 1

    result = service.add_document_to_index(
        "conv_c3", _make_document(str(tmp_path), "doc_2", "全新内容"), []
    )

    assert result["mode"] == "incremental"
    assert len(cached_db.docstore._dict) == 1  # 旧缓存对象未被 add 原地污染
    fresh = service._load_conversation_db("conv_c3")
    assert len(_stored_contents(fresh)) == 2  # 缓存已失效，读到落盘后的新状态


def test_delete_invalidates_cache(service, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "conversation_index_cache_size", 2)
    service.rebuild_conversation_index("conv_c4", [_make_document(str(tmp_path), "doc_a", "待删除")])
    assert service._load_conversation_db("conv_c4") is not None

    service.delete_conversation_index("conv_c4")

    assert service._load_conversation_db("conv_c4") is None


def test_cache_disabled_by_default_keeps_load_every_time(service, tmp_path, monkeypatch):
    """默认（容量 0）：行为与改动前一致，每次都读盘。"""
    documents = [_make_document(str(tmp_path), "doc_a", "默认无缓存")]
    service.rebuild_conversation_index("conv_c5", documents)
    calls = _count_load_local(monkeypatch)

    service._load_conversation_db("conv_c5")
    service._load_conversation_db("conv_c5")

    assert calls["n"] == 2


# ---------------------------------------------------------------------------
# .tmp 临时目录清理
# ---------------------------------------------------------------------------
def test_cleanup_stale_tmp_indexes(tmp_path, monkeypatch):
    monkeypatch.setattr(ResourceUtils, "_RESOURCE_PATH", str(tmp_path))
    uploads = tmp_path / "faiss_index_uploads"
    uploads.mkdir()
    stale_tmp = uploads / "conv_old.tmp"
    stale_tmp.mkdir()
    (stale_tmp / "index.faiss").write_text("x", encoding="utf-8")
    fresh_tmp = uploads / "conv_new.tmp"
    fresh_tmp.mkdir()
    normal_old = uploads / "conv_normal"
    normal_old.mkdir()
    tmp_file = uploads / "not_a_dir.tmp"
    tmp_file.write_text("x", encoding="utf-8")

    now = time.time()
    os.utime(stale_tmp, (now - 7200, now - 7200))
    os.utime(normal_old, (now - 7200, now - 7200))  # 非 .tmp 结尾，即使过期也不删

    cleaned = cleanup_stale_tmp_indexes(max_age_seconds=3600)

    assert cleaned == 1
    assert not stale_tmp.exists()
    assert fresh_tmp.exists()      # .tmp 但未过期 → 保留
    assert normal_old.exists()     # 过期但不是 .tmp → 保留
    assert tmp_file.exists()       # .tmp 但是文件 → 保留


def test_cleanup_noop_when_uploads_dir_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(ResourceUtils, "_RESOURCE_PATH", str(tmp_path))
    assert cleanup_stale_tmp_indexes() == 0


def test_failed_rebuild_filters_stale_faiss_and_bm25_before_rerank(service, tmp_path, monkeypatch):
    from langchain_core.documents import Document

    removed = _make_document(str(tmp_path), "removed", "旧简历")
    kept = _make_document(str(tmp_path), "kept", "新简历")
    service.rebuild_conversation_index("c", [removed, kept])
    os.unlink(removed["parsed_text_path"])

    def fail(*args, **kwargs):
        raise RuntimeError("embedding offline")

    monkeypatch.setattr(dis.FAISS, "from_texts", fail)
    with pytest.raises(RuntimeError, match="embedding offline"):
        service.rebuild_conversation_index("c", [kept])
    db = service._load_conversation_db("c")
    stale = db.similarity_search("简历", k=2)
    assert {doc.metadata["document_id"] for doc in stale} == {"kept", "removed"}
    service.indexed_document_ids = lambda cid: {"kept"}
    service._search_conversation_docs = lambda *a, **kw: stale
    service._bm25_retrieve = lambda *a, **kw: stale + [Document(page_content="无归属")]

    def check(query, docs, top_k, lists):
        for group in [docs, *lists]:
            assert [doc.metadata["document_id"] for doc in group] == ["kept"]
        return docs

    service._rerank_docs = check
    assert len(service._hybrid_retrieve(db, "c", "简历", 4)) == 1
    service.indexed_document_ids = lambda cid: set()
    assert service._hybrid_retrieve(db, "c", "简历", 4) == []


def test_delete_rebuild_failure_removes_old_index(service, tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    from app.api import documents

    removed = _make_document(str(tmp_path), "removed", "旧简历")
    kept = _make_document(str(tmp_path), "kept", "新简历")
    service.rebuild_conversation_index("c", [removed, kept])
    store = MagicMock()
    store.remove_document.return_value = dict(removed, conversation_id="c")
    store.get_conversation_documents.return_value = [kept]
    monkeypatch.setattr(documents, "get_conversation_store_service", lambda: store)
    monkeypatch.setattr(documents, "get_document_index_service", lambda: service)
    service.rebuild_conversation_index = MagicMock(side_effect=RuntimeError("offline"))
    result = documents.delete_document(documents.DeleteDocumentRequest(document_id="removed"), "*")
    assert result["degraded"] and result["code"] == "success"
    assert service._load_conversation_db("c") is None


def test_bm25_budget_ttl_and_lru(monkeypatch):
    from app.services import bm25_index

    monkeypatch.setattr(settings, "bm25_cache_entries", 2)
    monkeypatch.setattr(settings, "bm25_cache_max_chars", 6)
    monkeypatch.setattr(settings, "bm25_cache_ttl_seconds", 5)
    now = [1]
    monkeypatch.setattr(bm25_index.time, "monotonic", lambda: now[0])
    cache = bm25_index.BM25Cache()
    data = {"texts": ["ab"]}
    cache.put("a", data)
    cache.put("b", data)
    assert cache.get("a") is data
    cache.put("c", data)
    assert cache.get("b") is None
    cache.put("d", {"texts": ["12345"]})
    assert cache.get("a") is cache.get("c") is None
    cache.put("large", {"texts": ["1234567"]})
    assert cache.get("large") is None and cache.get("d")
    now[0] += 5
    assert cache.get("d") is None
    monkeypatch.setattr(settings, "bm25_cache_entries", 0)
    cache.put("disabled", data)
    assert cache.get("disabled") is None


def test_bm25_rejects_unsigned_snapshot_before_deserialization(tmp_path, monkeypatch):
    import pickle

    from app.services.bm25_index import build_bm25

    (tmp_path / "index.pkl").write_bytes(b"unsigned")
    (tmp_path / "index.faiss").write_bytes(b"unsigned")
    calls = []
    monkeypatch.setattr(pickle, "load", lambda *args: calls.append(True))
    assert build_bm25(str(tmp_path), list) is None
    assert calls == []
