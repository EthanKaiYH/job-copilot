"""会话级 BM25 构建与按语料字符数、条数及空闲时间限制的 LRU。"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import OrderedDict
from typing import Any

from app.core.config import settings
from app.services.index_integrity import trusted_index_exists

logger = logging.getLogger(__name__)


class BM25Cache:
    def __init__(self):
        self._lock = threading.Lock()
        self._entries = OrderedDict()
        self._chars = 0

    def _drop(self, key):
        item = self._entries.pop(key, None)
        if item is not None:
            self._chars -= item[1]

    def invalidate(self, key):
        with self._lock:
            self._drop(key)

    def _prune(self, now):
        while self._entries:
            key = next(iter(self._entries))
            touched = self._entries[key][0]
            if (len(self._entries) <= settings.bm25_cache_entries
                    and self._chars <= settings.bm25_cache_max_chars
                    and now - touched < settings.bm25_cache_ttl_seconds):
                break
            self._drop(key)

    def get(self, key):
        with self._lock:
            now = time.monotonic()
            self._prune(now)
            item = self._entries.pop(key, None)
            if item is None:
                return None
            _, chars, value = item
            self._entries[key] = (now, chars, value)
            return value

    def put(self, key, value):
        chars = sum(map(len, value["texts"]))
        with self._lock:
            self._drop(key)
            now = time.monotonic()
            if chars <= settings.bm25_cache_max_chars:
                self._entries[key] = (now, chars, value)
                self._chars += chars
            self._prune(now)


def build_bm25(index_dir, tokenize):
    # 从 FAISS 索引文件中读取存储的文本
    if not os.path.isdir(index_dir):
        return None

    try:
        import pickle
        texts = []
        metadatas = []
        # FAISS 持久化时会在同一目录生成 index.pkl
        store_path = os.path.join(index_dir, "index.pkl")
        if trusted_index_exists(index_dir):
            with open(store_path, "rb") as f:
                store_data = pickle.load(f)
            for doc in _extract_store_documents(store_data):
                if isinstance(doc, dict):
                    page_content = doc.get("page_content", "")
                    metadata = doc.get("metadata", {})
                else:
                    page_content = getattr(doc, "page_content", "")
                    metadata = getattr(doc, "metadata", {}) or {}
                if page_content:
                    texts.append(page_content)
                    metadatas.append(metadata)

        if not texts:
            logger.warning("无法从 index.pkl 加载文本，跳过 BM25 索引构建")
            return None

        from rank_bm25 import BM25Okapi
        tokenized_corpus = [tokenize(t) for t in texts]
        bm25 = BM25Okapi(tokenized_corpus)
        return {
            "bm25": bm25,
            "texts": texts,
            "metadatas": metadatas,
        }
    except Exception as exc:
        logger.warning("构建 BM25 索引失败: %s", exc)
        return None


def _extract_store_documents(store_data: Any) -> list[Any]:
    """从 FAISS save_local 的序列化数据中提取文档对象列表。

    index.pkl 的实际结构是 (docstore, index_to_docstore_id) 元组，
    文档本体存放在 InMemoryDocstore 的 _dict 中；同时兼容旧的
    文档列表 / 单个字典两种序列化形态。
    """
    if isinstance(store_data, tuple) and len(store_data) == 2:
        raw_docs = getattr(store_data[0], "_dict", None)
        return list(raw_docs.values()) if isinstance(raw_docs, dict) else []
    if isinstance(store_data, list):
        return store_data
    if isinstance(store_data, dict):
        return [store_data]
    return []
