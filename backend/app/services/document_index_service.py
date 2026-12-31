from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable

from app.services.bm25_index import BM25Cache, build_bm25

from langchain_community.vectorstores import FAISS
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

from app.core.config import settings
from app.core.perf_trace import set_attr, span
from app.services.index_integrity import save_trusted_index, trusted_index_exists
from app.utils import ResourceUtils

logger = logging.getLogger(__name__)

# 单 worker 下只允许一个会话索引写入，失败回退全量重建时允许重入。
index_write_lock = threading.RLock()


def normalize_for_dedup(text: str) -> str:
    """规范化文本用于内容去重（ISSUE-08）。

    只服务去重比较，不参与索引与检索本身：去掉 `_build_index_text` 加的
    "文件名：…\\n"前缀、统一小写、把所有空白折叠成单个空格并去首尾——
    同一份文件换个文件名/空白差异重复上传时，规范化后哈希才相同。
    放在模块级便于内置知识库侧复用（同一份实现，避免两处漂移）。
    """
    without_prefix = re.sub(r"^文件名：[^\n]*\n", "", text)
    return re.sub(r"\s+", " ", without_prefix.lower()).strip()


def content_hash(text: str) -> str:
    """规范化文本的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ----------------------------------------------------------------------
# BM25 分词（ISSUE-09）。建库与查询必须共用同一策略（都经 DocumentIndexService._tokenize）；
# BM25 索引只缓存在内存，分词器变更后重启进程或清 _bm25_indexes 即可，无持久化迁移问题。
# ----------------------------------------------------------------------
_jieba_module = None          # 惰性导入结果缓存
_jieba_import_failed = False  # 导入失败只警告一次
_tokenizer_config_warned = False  # 非法配置只警告一次


def _tokenize_char(text: str) -> list[str]:
    """按字切分（历史默认，与改动前逐字一致）：中文单字、英文/数字整词。"""
    return re.findall(r"[一-鿿]|[a-zA-Z0-9]+", text.lower())


def _tokenize_char_bigram(text: str) -> list[str]:
    """中文相邻二元组：连续汉字段 ≥2 取所有相邻二元组（"突发流量"→突发/发流/流量），
    段长为 1 取该字；英文/数字词保持原样。标点与空白同 char 策略一样丢弃。"""
    tokens: list[str] = []
    for block in re.findall(r"[一-鿿]+|[a-zA-Z0-9]+", text.lower()):
        if len(block) == 1 or not re.match(r"[一-鿿]", block):
            tokens.append(block)
        else:
            tokens.extend(block[i:i + 2] for i in range(len(block) - 1))
    return tokens


def _tokenize_jieba(text: str) -> list[str]:
    """jieba 搜索引擎模式：strip + 统一小写，丢弃纯标点/纯空白。

    "字母/数字"的口径与 char 策略一致（ASCII a-zA-Z0-9 或汉字），全角字母数字
    同样丢弃，保证各策略字符集口径统一。导入失败只警告一次并回退按字切分，
    不抛异常——BM25 分词不能让检索链路挂掉。
    """
    global _jieba_module, _jieba_import_failed
    if _jieba_module is None and not _jieba_import_failed:
        try:
            import jieba as _jieba
            _jieba_module = _jieba
        except ImportError:
            _jieba_import_failed = True
            logger.warning(
                "jieba 未安装，BM25 分词回退按字切分（BM25_TOKENIZER=jieba 需先安装 jieba==0.42.1）"
            )
    if _jieba_module is None:
        return _tokenize_char(text)
    tokens: list[str] = []
    for raw in _jieba_module.cut_for_search(text):
        token = str(raw).strip().lower()
        if token and re.search(r"[一-鿿a-zA-Z0-9]", token):
            tokens.append(token)
    return tokens


def warm_tokenizer() -> None:
    """BM25 分词器预热（lifespan 启动时调用，ISSUE-09）。

    配置为 jieba 时预先完成导入与词典加载（首次实测约 0.5s），不让首个
    检索请求承担这笔耗时；char / char_bigram 是纯正则，无需预热。
    """
    if (settings.bm25_tokenizer or "char").strip().lower() != "jieba":
        return
    _tokenize_jieba("初始化")


def cleanup_stale_tmp_indexes(max_age_seconds: int = 3600) -> int:
    """清理 faiss_index_uploads/ 下重建中断遗留的 .tmp 临时目录（ISSUE-11）。

    只扫描直接子目录：名字以 .tmp 结尾且最后修改超过 max_age_seconds 才删除。
    返回删除数量。lifespan 启动时调用一次；测试请指向临时目录，
    不要对真实的 backend/resources 运行。
    """
    uploads_root = ResourceUtils.get_resource_path("faiss_index_uploads")
    if not os.path.isdir(uploads_root):
        return 0
    now = time.time()
    cleaned = 0
    for name in os.listdir(uploads_root):
        path = os.path.join(uploads_root, name)
        if not name.endswith(".tmp") or not os.path.isdir(path):
            continue
        try:
            stale = now - os.path.getmtime(path) > max_age_seconds
        except OSError:
            continue
        if stale:
            shutil.rmtree(path, ignore_errors=True)
            cleaned += 1
    return cleaned


@dataclass
class DocumentIndexService:
    builtin_knowledge_service: Any | None = None
    authorize_read: Callable[[str], None] | None = None
    indexed_document_ids: Callable[[str], set[str]] | None = None
    _bm25_indexes: BM25Cache = field(default_factory=BM25Cache, init=False)

    def __post_init__(self):
        self.embeddings = None
        self.public_db = None
        self._bge_reranker = None
        # 固定数量的分段锁，避免为每个历史会话永久保留锁。
        self._locks = tuple(threading.RLock() for _ in range(64))
        # FAISS 对象 LRU 缓存（conversation_index_cache_size>0 才启用）：
        # 键 conversation_id，值 (index.faiss mtime_ns, FAISS 对象)
        self._index_cache: OrderedDict[str, tuple[int, Any]] = OrderedDict()
        self._cache_guard = threading.Lock()

    # ============================================================
    # 索引构建
    # ============================================================

    def rebuild_conversation_index(self, conversation_id: str, documents: list[dict]) -> dict:
        # 并发重建同一会话时 rmtree+rename 会竞态出损坏索引：整个函数体在会话锁内（ISSUE-11）
        with index_write_lock, self._conversation_lock(conversation_id):
            return self._rebuild_conversation_index_locked(conversation_id, documents)

    def _rebuild_conversation_index_locked(self, conversation_id: str, documents: list[dict]) -> dict:
        index_dir = self._get_conversation_index_dir(conversation_id)
        tmp_dir = index_dir + ".tmp"
        texts, metadatas = self._build_chunks(conversation_id, documents)

        # 先把新索引写到临时目录，构建成功后再替换旧目录。
        # 旧版先删后建：embedding API 一失败旧索引就没了，会话检索瘫痪到重新上传。
        if os.path.isdir(tmp_dir):
            shutil.rmtree(tmp_dir)

        if not texts:
            if os.path.isdir(index_dir):
                shutil.rmtree(index_dir)
            os.makedirs(index_dir, exist_ok=True)
            self._bm25_indexes.invalidate(conversation_id)
            self._cache_invalidate(conversation_id)
            return {"chunk_count": 0}

        try:
            db = FAISS.from_texts(texts, self._ensure_embeddings(), metadatas=metadatas)
            save_trusted_index(db, tmp_dir)
        except Exception:
            if os.path.isdir(tmp_dir):
                shutil.rmtree(tmp_dir)
            raise

        if os.path.isdir(index_dir):
            shutil.rmtree(index_dir)
        os.rename(tmp_dir, index_dir)
        # 清理缓存的 BM25 索引与 FAISS 对象缓存，重建后重新生成
        self._bm25_indexes.invalidate(conversation_id)
        self._cache_invalidate(conversation_id)
        return {"chunk_count": len(texts)}

    def add_document_to_index(self, conversation_id: str, document: dict, all_documents: list[dict]) -> dict:
        # 与 rebuild/delete 互斥（ISSUE-11）；内部失败退回 rebuild，RLock 允许重入
        with index_write_lock, self._conversation_lock(conversation_id):
            return self._add_document_to_index_locked(conversation_id, document, all_documents)

    def _add_document_to_index_locked(self, conversation_id: str, document: dict, all_documents: list[dict]) -> dict:
        """A12 增量更新：上传时只对新文档切分 + embedding，追加进现有索引。

        - 已有索引 → FAISS.add_texts 追加，临时目录 + 原子替换（复用已付费的 embedding）
        - 无索引 / 现有索引损坏 / 追加失败 → 退回全量重建（用 all_documents）
        - 按 document_id 去重：重试上传不会把同一文档入库两遍
        删除文档仍走全量重建（删除语义下增量成本更高）。
        """
        texts, metadatas = self._build_chunks(conversation_id, [document])
        if not texts:
            return {"chunk_count": 0, "mode": "noop"}

        doc_id = document.get("document_id")
        try:
            # 绕过缓存直接读盘：这里会把 db 原地修改后再落盘，走缓存会把
            # 未落盘的中间态污染给后续读请求（ISSUE-11）
            db = self._load_conversation_db_no_cache(conversation_id)
        except Exception:
            logger.warning("会话 %s 现有索引加载失败，退回全量重建", conversation_id, exc_info=True)
            db = None

        if db is not None:
            # docstore 是 InMemoryDocstore，_dict 里是已入库的 Document
            existing_ids = {
                (getattr(doc, "metadata", None) or {}).get("document_id")
                for doc in db.docstore._dict.values()
            }
            if doc_id and doc_id in existing_ids:
                logger.info("文档 %s 已在会话 %s 索引中，跳过重复入库", doc_id, conversation_id)
                return {"chunk_count": 0, "mode": "deduped"}
            if settings.rag_dedup_enabled:
                # 内容级去重（ISSUE-08）：同一文件重复上传会拿到不同 document_id，
                # doc_id 去重拦不住；与现有索引规范化内容相同的分片直接丢弃。
                existing_hashes = {
                    content_hash(normalize_for_dedup(doc.page_content))
                    for doc in db.docstore._dict.values()
                }
                kept_texts, kept_metadatas = [], []
                for text, metadata in zip(texts, metadatas):
                    key = content_hash(normalize_for_dedup(text))
                    if key in existing_hashes:
                        continue
                    existing_hashes.add(key)
                    kept_texts.append(text)
                    kept_metadatas.append(metadata)
                if not kept_texts:
                    logger.info("文档 %s 的全部分片与会话 %s 现有索引内容重复，跳过入库", doc_id, conversation_id)
                    return {"chunk_count": 0, "mode": "deduped"}
                texts, metadatas = kept_texts, kept_metadatas
            try:
                db.add_texts(texts, metadatas=metadatas)
                index_dir = self._get_conversation_index_dir(conversation_id)
                tmp_dir = index_dir + ".tmp"
                if os.path.isdir(tmp_dir):
                    shutil.rmtree(tmp_dir)
                try:
                    save_trusted_index(db, tmp_dir)
                except Exception:
                    if os.path.isdir(tmp_dir):
                        shutil.rmtree(tmp_dir)
                    raise
                if os.path.isdir(index_dir):
                    shutil.rmtree(index_dir)
                os.rename(tmp_dir, index_dir)
                self._bm25_indexes.invalidate(conversation_id)
                self._cache_invalidate(conversation_id)
                return {"chunk_count": len(texts), "mode": "incremental"}
            except Exception:
                logger.warning("会话 %s 增量追加失败，退回全量重建", conversation_id, exc_info=True)

        result = self.rebuild_conversation_index(conversation_id, all_documents)
        result["mode"] = "full_rebuild"
        return result

    def _build_chunks(self, conversation_id: str, documents: list[dict]) -> tuple[list[str], list[dict]]:
        """文档列表 → (index texts, metadatas)。增量与全量共用。"""
        texts = []
        metadatas = []
        # 去重开关开启时：同一批内规范化内容相同的分片只保留第一个（ISSUE-08）。
        # chunk_index 保留分片在原文档里的真实序号，跳过的分片不重排。
        seen_hashes: set[str] | None = set() if settings.rag_dedup_enabled else None
        for document in documents:
            parsed_text_path = document.get("parsed_text_path")
            if not parsed_text_path or not os.path.exists(parsed_text_path):
                continue
            with open(parsed_text_path, "r", encoding="utf-8") as text_file:
                content = text_file.read().strip()
            if not content:
                continue

            for chunk_index, chunk in enumerate(self._chunk_text(content)):
                index_text = self._build_index_text(document, chunk)
                if seen_hashes is not None:
                    key = content_hash(normalize_for_dedup(index_text))
                    if key in seen_hashes:
                        continue
                    seen_hashes.add(key)
                texts.append(index_text)
                metadatas.append({
                    "conversation_id": conversation_id,
                    "document_id": document.get("document_id"),
                    "chunk_index": chunk_index,
                    "original_name": document.get("original_name", ""),
                })
        return texts, metadatas

    # ============================================================
    # 上下文检索入口（含混合检索 + Reranking）
    # ============================================================

    def get_context(self, conversation_id: str, query: str, limit: int = 4) -> str:
        """获取检索上下文。

        策略：会话文档（混合检索 + Reranking）→ 公共全局索引，
        内置知识库作为常驻补充（Top-2）——聊天中询问面试知识时，
        AI 可结合知识库与自身知识作答。
        """
        docs = []
        if self.authorize_read is not None:
            self.authorize_read(conversation_id)
        conversation_db = self._load_conversation_db(conversation_id)
        if conversation_db is not None:
            docs = self._hybrid_retrieve(conversation_db, conversation_id, query, limit)

        if not docs:
            public_retriever = self._load_public_retriever()
            if public_retriever is not None:
                docs = public_retriever.get_relevant_documents(query)

        docs = self._supplement_with_builtin_knowledge(docs, query)
        return self._format_context(docs)

    def get_context_with_details(self, conversation_id: str, query: str, limit: int = 4) -> dict:
        """获取检索上下文及详细引用信息。"""
        docs = []
        source = ""
        if self.authorize_read is not None:
            self.authorize_read(conversation_id)
        conversation_db = self._load_conversation_db(conversation_id)
        if conversation_db is not None:
            with span("retrieve.conversation"):
                docs = self._hybrid_retrieve(conversation_db, conversation_id, query, limit)
            source = "conversation"

        if not docs:
            public_retriever = self._load_public_retriever()
            if public_retriever is not None:
                with span("retrieve.public"):
                    docs = public_retriever.get_relevant_documents(query)
                source = "public"

        with span("retrieve.builtin"):
            docs = self._supplement_with_builtin_knowledge(docs, query)

        return {
            "context": self._format_context(docs),
            "source": source,
            "documents": [
                {
                    "content": doc.page_content,
                    "source_name": doc.metadata.get("original_name", "未知文档"),
                    "score": doc.metadata.get("score"),
                    # 三种策略的 score 语义不同（0-10 打分 / 序位 / RRF 融合分），
                    # 前端据此选择文案，避免把序位当相关性分数展示
                    "score_source": doc.metadata.get("score_source"),
                }
                for doc in docs
            ],
        }

    # 内置知识库条目的来源标记：用于把"通用方法论"和"用户真实经历"分区。
    # 不加类型注解，避免被 dataclass 当成字段。
    _BUILTIN_KB_SOURCE = "builtin_knowledge_base"

    def _supplement_with_builtin_knowledge(self, docs: list[Document], query: str) -> list[Document]:
        """内置知识库补充：命中相关性门槛才追加 Top-K，写简历类任务一律不注入。

        2026-10-22 之前是「无论命中与否都追加 Top-2」，而门槛只有 0.3，
        拦不住弱相关条目（实测问「介绍本 Job Copilot 项目」会命中「Flask 项目结构模式」，
        真实相关性 0.336）。后果是这些通用知识被模型当成了用户经历写进简历。
        现在两道闸：相关性门槛 + 简历任务直接跳过。
        """
        if self.builtin_knowledge_service is None or not settings.builtin_kb_enabled:
            return docs
        if self._is_resume_task(query):
            return docs

        results = self.builtin_knowledge_service.retrieve(query, k=settings.builtin_kb_top_k)
        if not results:
            return docs

        kb_docs = [
            Document(
                page_content=item.get("content", ""),
                metadata={
                    "original_name": item.get("title") or "内置知识库",
                    "source": self._BUILTIN_KB_SOURCE,
                    "score": item.get("score"),
                },
            )
            for item in results
        ]
        if settings.rag_dedup_enabled:
            # 跨源去重（ISSUE-08）：知识库条目与用户文档规范化内容相同时不重复注入
            doc_hashes = {
                content_hash(normalize_for_dedup(doc.page_content)) for doc in docs
            }
            kb_docs = [
                doc for doc in kb_docs
                if content_hash(normalize_for_dedup(doc.page_content)) not in doc_hashes
            ]
        return docs + kb_docs

    @staticmethod
    def _is_resume_task(query: str) -> bool:
        """是否为「写/改简历」类任务。

        这类任务只该用用户提供的真实经历；注入通用知识等于给模型递编造素材。
        """
        keywords = [
            item.strip().lower()
            for item in settings.builtin_kb_resume_block_keywords.split(",")
            if item.strip()
        ]
        text = (query or "").lower()
        return any(kw in text for kw in keywords)

    def _format_context(self, docs: list[Document], max_chars: int | None = None) -> str:
        """把用户文档与内置知识库**分区**拼接，而不是简单 join。

        两者性质不同：用户文档是"候选人的真实经历"，内置知识库是"通用方法论"。
        混成一段时模型无法区分，会把后者当经历写进简历（实测出现过用户从未提供的
        「企业级 AI 智能问答平台」）。分区并显式声明边界后才能靠 prompt 约束兜住。

        总长度受 `rag_context_max_chars` 预算约束（0 = 不限，与旧实现逐字符一致）：
        用户文档优先占用预算，内置知识库用剩余预算；单条放不下就地截断并追加
        "…（已截断）"，预算耗尽后其余条目不再加入。分区头部是固定开销，
        不计入条目预算。发生截断时记日志并标记 `context_truncated`（perf trace）。
        """
        if max_chars is None:
            max_chars = settings.rag_context_max_chars

        user_docs = [
            d for d in docs if self._doc_meta(d).get("source") != self._BUILTIN_KB_SOURCE
        ]
        kb_docs = [
            d for d in docs if self._doc_meta(d).get("source") == self._BUILTIN_KB_SOURCE
        ]

        if max_chars == 0:
            return self._format_context_unlimited(user_docs, kb_docs)

        remaining = max_chars
        truncated = False

        def _consume(text: str) -> str:
            """把条目文本放进剩余预算：完整放下原样返回；放不下截断；预算尽返回空串。"""
            nonlocal truncated, remaining
            if not text:
                return ""
            if remaining <= 0:
                truncated = True
                return ""
            if len(text) <= remaining:
                remaining -= len(text)
                return text
            truncated = True
            clipped = text[:remaining] + "…（已截断）"
            remaining = 0
            return clipped

        # —— 用户文档优先占用预算 ——
        kept_user: list[str] = []
        for doc in user_docs:
            piece = _consume(getattr(doc, "page_content", ""))
            if piece:
                kept_user.append(piece)

        # —— 内置知识库用剩余预算 ——
        kept_kb: list[tuple[str, str]] = []
        for doc in kb_docs:
            piece = _consume(getattr(doc, "page_content", ""))
            if piece:
                meta = self._doc_meta(doc)
                kept_kb.append((meta.get("original_name") or "内置知识库", piece))

        if truncated:
            logger.info(
                "检索上下文超出预算已截断：limit=%s, docs=%s, user_docs=%s, kb_docs=%s",
                max_chars, len(docs), len(user_docs), len(kb_docs),
            )
            set_attr("context_truncated", True)

        parts: list[str] = []
        if kept_user:
            parts.append(
                "===== 用户上传的文档（事实来源，可直接引用）=====\n"
                + "\n\n".join(kept_user)
            )
        if kept_kb:
            titles = "、".join(title for title, _ in kept_kb)
            parts.append(
                "===== 内置知识库参考（通用方法论，不是用户的真实经历）=====\n"
                f"条目：{titles}\n"
                "这些内容只能用于解释方法、给建议或补充背景知识；"
                "严禁把其中的项目、公司、数字、技术栈当作用户的经历引用或写进简历。\n"
                + "\n\n".join(text for _, text in kept_kb)
            )
        return "\n\n".join(parts)

    def _format_context_unlimited(self, user_docs: list[Document], kb_docs: list[Document]) -> str:
        """预算关闭（max_chars=0）时的拼接：与旧实现逐字符一致。"""
        parts: list[str] = []
        if user_docs:
            parts.append(
                "===== 用户上传的文档（事实来源，可直接引用）=====\n"
                + "\n\n".join(getattr(d, "page_content", "") for d in user_docs)
            )
        if kb_docs:
            titles = "、".join(
                self._doc_meta(d).get("original_name") or "内置知识库" for d in kb_docs
            )
            parts.append(
                "===== 内置知识库参考（通用方法论，不是用户的真实经历）=====\n"
                f"条目：{titles}\n"
                "这些内容只能用于解释方法、给建议或补充背景知识；"
                "严禁把其中的项目、公司、数字、技术栈当作用户的经历引用或写进简历。\n"
                + "\n\n".join(getattr(d, "page_content", "") for d in kb_docs)
            )
        return "\n\n".join(parts)

    @staticmethod
    def _doc_meta(doc: Any) -> dict:
        """安全取 metadata：测试替身与自定义 Document 未必带这个属性。"""
        return getattr(doc, "metadata", None) or {}

    # ============================================================
    # 混合检索（向量检索 + BM25 关键词检索 + Reranking）
    # ============================================================

    def _hybrid_retrieve(self, conversation_db, conversation_id: str, query: str, limit: int) -> list[Document]:
        """混合检索：向量检索 + BM25 关键词检索 → 合并 → Reranking。"""
        # 第一路：向量相似度检索（阈值优先，相似度兜底）
        vector_docs = self._search_conversation_docs(conversation_db, query, limit=limit * 2)

        # 第二路：BM25 关键词检索
        bm25_docs = self._bm25_retrieve(conversation_id, query, k=limit * 2)

        # 在送往远端重排之前过滤两路候选，RRF 回退也只能看到有效文档。
        # 应用工厂注入数据库查询，离线评测可直接使用独立索引。
        if self.indexed_document_ids is not None:
            valid = self.indexed_document_ids(conversation_id)
            def visible(doc):
                return (doc.metadata.get("conversation_id") == conversation_id
                        and doc.metadata.get("document_id") in valid)

            vector_docs = [doc for doc in vector_docs if visible(doc)]
            bm25_docs = [doc for doc in bm25_docs if visible(doc)]

        # 合并去重。开关开启时按规范化内容哈希去重（ISSUE-08）：文件名前缀/空白/
        # 大小写不同的同文分片也会被合并；关闭时保持原有 page_content 精确去重。
        if settings.rag_dedup_enabled:
            seen_keys: set[str] = set()
            merged_docs = []
            for doc in vector_docs + bm25_docs:
                key = content_hash(normalize_for_dedup(doc.page_content))
                if key not in seen_keys:
                    seen_keys.add(key)
                    merged_docs.append(doc)
        else:
            seen_contents = set()
            merged_docs = []
            for doc in vector_docs + bm25_docs:
                if doc.page_content not in seen_contents:
                    seen_contents.add(doc.page_content)
                    merged_docs.append(doc)

        if not merged_docs:
            return []

        # Reranking：默认 listwise 单次调用排序，失败降级 RRF
        return self._rerank_docs(
            query, merged_docs, top_k=limit, lists=[vector_docs, bm25_docs]
        )

    def _hyde_expand(self, query: str) -> str:
        """HyDE：让小模型对问题写一段假想答案，用于扩展向量检索输入（ISSUE-07）。

        必须在函数体内 `from app.core.llm_factory import build_chat_llm`：
        评测脚本在这一层替换网关，与 _rerank_with_listwise 同款写法。
        HyDE 是增益路径，任何异常或空输出都回退原 query，不能让检索挂掉。
        """
        from app.core.llm_factory import build_chat_llm

        try:
            llm = build_chat_llm(
                model=settings.llm_small_model,
                temperature=0.3,
                # 假想答案只要 2–3 句话；开着思考会把输出预算耗在推理过程上
                enable_thinking=False,
                max_tokens=settings.rag_hyde_max_tokens,
            )
            prompt = f"请用 2–3 句话直接回答下面的问题，不要解释、不要客套：\n{query}"
            hypo = (llm.invoke(prompt).content or "").strip()
        except Exception as exc:
            logger.warning("HyDE 假想答案生成失败，回退原始 query: %s", exc)
            return query
        if not hypo:
            logger.warning("HyDE 假想答案为空，回退原始 query")
            return query
        return hypo

    def _search_conversation_docs(self, conversation_db, query: str, limit: int) -> list[Document]:
        """向量检索：阈值 > 0 时走两级（阈值 + 相似度兜底），否则直出 top-k 送入混合重排。"""
        # HyDE（ISSUE-07）：只作用于向量通道；BM25 与重排仍用原始 query
        #（见 _hybrid_retrieve）。开关关闭时这里是纯判断，路径与之前完全一致。
        vector_query = query
        if settings.rag_hyde_enabled:
            hypo = self._hyde_expand(query)
            # 失败时 _hyde_expand 回退的就是原 query，此时不把问题拼两遍
            if hypo and hypo != query:
                vector_query = f"{query}\n{hypo}"

        threshold = float(settings.conversation_vector_score_threshold or 0.0)
        if threshold > 0:
            threshold_retriever = conversation_db.as_retriever(
                search_type="similarity_score_threshold",
                search_kwargs={"k": limit, "score_threshold": threshold},
            )
            docs = threshold_retriever.get_relevant_documents(vector_query)
            if docs:
                return docs

        # 直出 top-k 相似度候选：避免高门槛造成候选池截断与二次重复 embed_query 调用
        fallback_retriever = conversation_db.as_retriever(
            search_type="similarity",
            search_kwargs={"k": limit},
        )
        return fallback_retriever.get_relevant_documents(vector_query)

    # ============================================================
    # BM25 关键词检索
    # ============================================================

    def _bm25_retrieve(self, conversation_id: str, query: str, k: int = 4) -> list[Document]:
        """BM25 关键词检索（基于 rank_bm25）。"""
        # 可用性探测：BM25Okapi 真正的使用在 _get_or_build_bm25_index 里，
        # 这里只判断依赖装没装。find_spec 不触发模块加载，比空 import 探测干净。
        from importlib.util import find_spec

        if find_spec("rank_bm25") is None:
            logger.warning("rank_bm25 未安装，跳过 BM25 检索。请执行: pip install rank_bm25")
            return []

        bm25_data = self._get_or_build_bm25_index(conversation_id)
        if bm25_data is None:
            return []

        tokenized_query = self._tokenize(query)
        if not tokenized_query:
            return []

        scores = bm25_data["bm25"].get_scores(tokenized_query)
        doc_texts = bm25_data["texts"]
        metadatas = bm25_data["metadatas"]

        # 按 BM25 得分排序，取 top-k（score 为 0 说明词完全没命中，直接丢弃）
        indexed = sorted(enumerate(scores), key=lambda item: item[1], reverse=True)
        score_by_idx = dict(indexed)
        top_indices = [idx for idx, score in indexed[:k] if score > 0]

        docs = []
        for idx in top_indices:
            # Document 不允许动态挂属性，得分统一放进 metadata["score"]
            metadata = dict(metadatas[idx])
            metadata["score"] = float(score_by_idx.get(idx, 0.0))
            docs.append(Document(
                page_content=doc_texts[idx],
                metadata=metadata,
            ))
        return docs

    def _get_or_build_bm25_index(self, conversation_id: str) -> dict | None:
        # 与同会话写入互斥，避免重建前的旧对象在失效后重新进入缓存。
        with self._conversation_lock(conversation_id):
            cached = self._bm25_indexes.get(conversation_id)
            if cached is not None:
                return cached
            data = build_bm25(self._get_conversation_index_dir(conversation_id), self._tokenize)
            if data is not None:
                self._bm25_indexes.put(conversation_id, data)
            return data

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        """按配置策略分词（BM25 建库与查询共用，见 settings.bm25_tokenizer）。"""
        strategy = (settings.bm25_tokenizer or "char").strip().lower()
        if strategy == "char_bigram":
            return _tokenize_char_bigram(text)
        if strategy == "jieba":
            return _tokenize_jieba(text)
        if strategy != "char":
            global _tokenizer_config_warned
            if not _tokenizer_config_warned:
                logger.warning(
                    "BM25_TOKENIZER=%s 非法（合法值 char/char_bigram/jieba），按 char 处理",
                    settings.bm25_tokenizer,
                )
                _tokenizer_config_warned = True
        return _tokenize_char(text)

    # ============================================================
    # Reranking（基于 LLM 的语义重排序）
    # ============================================================

    def _rerank_docs(
        self,
        query: str,
        docs: list[Document],
        top_k: int = 4,
        lists: list[list[Document]] | None = None,
    ) -> list[Document]:
        """重排入口：真正需要重排（会走 RRF/BGE/LLM）时才给整段计时。"""
        if len(docs) <= 1:
            # 一篇以下没有"顺序"可言。注意早退条件不能是 len(docs) <= top_k：
            # top_k >= 候选池上限（默认 10）时，这道闸门会与 listwise 层的闸门
            # 叠加，把重排静默短路。top_k 只决定返回几条，不决定是否重排。
            return docs[:top_k]
        strategy = (settings.rerank_strategy or "dashscope").strip().lower()
        if strategy == "off":
            return docs[:top_k]
        with span("rerank", strategy=strategy, docs=len(docs)):
            return self._rerank_docs_untimed(query, docs, top_k, lists)

    def _rerank_docs_untimed(
        self,
        query: str,
        docs: list[Document],
        top_k: int = 4,
        lists: list[list[Document]] | None = None,
    ) -> list[Document]:
        """按配置策略重排检索结果。

        Args:
            lists: 各路召回的原始结果。RRF 需要按"在每路中的排名"融合，
                   仅凭合并后的 docs 无法还原排名，故由调用方传入。
        """
        if len(docs) <= 1:
            # 与 _rerank_docs 的早退同一语义：≤1 篇没有顺序可言，其余一律真的重排
            return docs[:top_k]

        strategy = (settings.rerank_strategy or "dashscope").strip().lower()
        if strategy == "off":
            return docs[:top_k]
        if strategy == "rrf":
            return self._rrf_fuse(lists or [docs], top_k=top_k)

        try:
            # 方案一：BGE Reranker（需安装 FlagEmbedding），命中则优先用
            reranked = self._rerank_with_bge(query, docs)
            if reranked is not None:
                return reranked[:top_k]
        except Exception as exc:
            # 旧代码这里是 debug 级，生产环境完全看不到降级原因
            logger.warning("BGE Reranker 不可用，降级到 %s: %s", strategy, exc)

        # 方案二：百炼专用 Cross-Encoder 重排（默认）或 LLM 重排
        try:
            if strategy == "dashscope":
                return self._rerank_with_dashscope(query, docs, top_k)
            if strategy == "per_doc":
                return self._rerank_with_llm(query, docs, top_k)
            return self._rerank_with_listwise(query, docs, top_k)
        except Exception as exc:
            logger.warning("%s 重排失败，降级到 RRF: %s", strategy, exc)
            return self._rrf_fuse(lists or [docs], top_k=top_k)

    def _rerank_with_dashscope(
        self, query: str, docs: list[Document], top_k: int = 4
    ) -> list[Document]:
        """使用百炼专用重排模型（默认 qwen3.7-text-rerank）对候选分片全文重排。

        不截断到 llm_rerank_char_limit（300 字）：2026-12-31 实测 300 字截断会让
        qwen3.7-text-rerank 的 MRR 从 0.955 暴跌至 0.776（切掉了 700 字分片后半段答案），
        传完整分片则仅多 ~15ms 延迟即可拿到最高排序质量。
        """
        import dashscope

        candidates = self._limit_candidates(docs)
        if len(candidates) <= 1:
            return candidates[:top_k]

        api_key = settings.dashscope_api_key or os.environ.get("DASHSCOPE_API_KEY") or None
        call_kwargs: dict = {
            "model": settings.rerank_model,
            "query": query,
            "documents": [doc.page_content for doc in candidates],
            "top_n": min(top_k, len(candidates)),
        }
        if api_key:
            call_kwargs["api_key"] = api_key

        resp = dashscope.TextReRank.call(**call_kwargs)
        status = getattr(resp, "status_code", 0) or 0
        if status != 200:
            code = getattr(resp, "code", "") or ""
            message = getattr(resp, "message", "") or ""
            raise RuntimeError(f"DashScope TextReRank HTTP {status} {code} {message}".strip())

        output = getattr(resp, "output", None) or {}
        results = output.get("results") or []
        if not results:
            raise ValueError("DashScope TextReRank 返回空结果")

        ranked: list[Document] = []
        seen: set[int] = set()
        for item in results:
            try:
                index = int(item["index"])
                score = float(item.get("relevance_score", 0.0))
            except (KeyError, TypeError, ValueError):
                continue
            if 0 <= index < len(candidates) and index not in seen:
                seen.add(index)
                doc = candidates[index]
                doc.metadata["score"] = score
                doc.metadata["score_source"] = "dashscope_rerank"
                ranked.append(doc)
                if len(ranked) >= top_k:
                    break

        # 供应商返回条目不足 top_k 时按原召回顺序补齐并单独标明来源
        for index, doc in enumerate(candidates):
            if len(ranked) >= top_k:
                break
            if index not in seen:
                seen.add(index)
                doc.metadata["score"] = 0.0
                doc.metadata["score_source"] = "rerank_fallback_order"
                ranked.append(doc)
        return ranked

    def _rerank_with_bge(self, query: str, docs: list[Document]) -> list[Document] | None:
        """使用 BGE Reranker 模型进行重排序（需要 FlagEmbedding 库）。

        模型实例懒加载后缓存在服务实例上：旧版每次检索都重新加载一次
        数百 MB 的模型，是检索延迟的主要浪费点。
        """
        try:
            from FlagEmbedding import FlagReranker
        except ImportError:
            logger.debug("FlagEmbedding 未安装，跳过 BGE Reranker")
            return None
        try:
            if self._bge_reranker is None:
                self._bge_reranker = FlagReranker("BAAI/bge-reranker-v2-m3", use_fp16=False)
            pairs = [[query, doc.page_content] for doc in docs]
            scores = self._bge_reranker.compute_score(pairs)
            ranked = sorted(zip(docs, scores), key=lambda x: x[1], reverse=True)
            for doc, score in ranked:
                doc.metadata["score"] = float(score)
            return [doc for doc, _ in ranked]
        except Exception as exc:
            logger.warning("BGE Reranker 调用失败: %s", exc)
            return None

    def _rerank_with_listwise(self, query: str, docs: list[Document], top_k: int = 4) -> list[Document]:
        """单次 LLM 调用直接输出排序结果（默认策略）。

        实测相对逐篇打分提速 5.8x（3.7s vs 21.4s），Top-4 重合 0.71。
        比"批量打分"更优的原因：批量打分会出现分数退化（多篇都给 8 分），
        排序退化为近似随机；直接要求输出编号顺序能强制产生严格序，
        且输出更短所以更快。
        """
        import json
        import re

        from app.core.llm_factory import build_chat_llm

        candidates = self._limit_candidates(docs)
        # 候选池上限与 top_k 解耦：只要有 ≥2 篇候选就重排（返回集合可能不变，
        # 但顺序有价值），top_k 只决定返回几条
        if len(candidates) <= 1:
            return candidates[:top_k]

        llm = build_chat_llm(
            model=settings.llm_small_model,
            temperature=0.1,
            top_p=0.5,
            # 重排输出只是一个编号数组，不需要思考；开着思考会把输出预算耗在推理过程上
            enable_thinking=False,
            max_tokens=120,
        )

        char_limit = settings.llm_rerank_char_limit
        numbered = [f"[{i}] {doc.page_content[:char_limit]}" for i, doc in enumerate(candidates)]
        prompt = (
            "你是文档相关性排序专家。下面是用户问题和若干候选文档。\n\n"
            f"用户问题：{query}\n\n候选文档：\n" + "\n".join(numbered) + "\n\n"
            f"请按与用户问题的相关程度从高到低排序，输出最相关的 {top_k} 篇文档编号。"
            "只输出 JSON 数组，不要任何其他内容：\n[3, 1, 7, 2]"
        )

        raw = llm.invoke(prompt).content.strip()
        match = re.search(r"\[.*\]", raw, re.DOTALL)
        if not match:
            raise ValueError(f"无法从输出中解析编号数组：{raw[:200]}")
        parsed = json.loads(match.group(0))

        ordered: list[int] = []
        llm_ranked: set[int] = set()
        seen: set[int] = set()
        for item in parsed:
            try:
                index = int(item)
            except (TypeError, ValueError):
                continue
            if 0 <= index < len(candidates) and index not in seen:
                seen.add(index)
                ordered.append(index)
                llm_ranked.add(index)
        # 模型漏给或给了非法编号时，按原召回顺序补齐
        for index in range(len(candidates)):
            if len(ordered) >= top_k:
                break
            if index not in seen:
                seen.add(index)
                ordered.append(index)

        ranked = []
        for rank, index in enumerate(ordered[:top_k]):
            doc = candidates[index]
            doc.metadata["score"] = float(top_k - rank)
            # 位置来源如实区分：模型返回空数组（能解析成功但等于没重排）或
            # 只排出一部分编号时，补齐的位置不冒充模型排序结果
            doc.metadata["score_source"] = (
                "llm_listwise" if index in llm_ranked else "rerank_fallback_order"
            )
            ranked.append(doc)
        return ranked

    @staticmethod
    def _limit_candidates(docs: list[Document]) -> list[Document]:
        """控制参与 LLM 重排的文档数，避免 prompt 过长。"""
        limit = settings.llm_rerank_max_docs
        if limit and limit > 0 and len(docs) > limit:
            return docs[:limit]
        return docs

    @staticmethod
    def _rrf_fuse(lists: list[list[Document]], top_k: int = 4) -> list[Document]:
        """倒排秩融合（Reciprocal Rank Fusion），零 LLM 调用。

        仅在 LLM 重排失败或显式配置 rrf 时使用：它不看 query-doc 语义，
        完全依赖各路召回的排名，本项目 BM25 按字切分导致召回质量有限，
        因此不作为默认策略。
        """
        k = settings.rerank_rrf_k or 60
        scores: dict[str, float] = {}
        doc_by_content: dict[str, Document] = {}
        for docs in lists:
            for rank, doc in enumerate(docs):
                key = doc.page_content
                scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank + 1)
                doc_by_content.setdefault(key, doc)

        ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        out = []
        for key, score in ranked[:top_k]:
            doc = doc_by_content[key]
            doc.metadata["score"] = float(score)
            doc.metadata["score_source"] = "rrf"
            out.append(doc)
        return out

    def _rerank_with_llm(self, query: str, docs: list[Document], top_k: int = 4) -> list[Document]:
        """逐篇打分的 LLM 重排（per_doc 策略）。

        保留用于效果对比与回退：每篇文档一次 LLM 往返，文档多时很慢。
        """
        from app.core.llm_factory import build_chat_llm

        llm = build_chat_llm(
            model=settings.llm_small_model,
            temperature=0.1,
            top_p=0.5,
            # 重排输出只是一个编号数组，不需要思考；开着思考会把输出预算耗在推理过程上
            enable_thinking=False,
            max_tokens=120,
        )

        # 分批评分，每批最多 10 个文档
        scored_docs = []
        batch_size = 10
        for i in range(0, len(docs), batch_size):
            batch = docs[i:i + batch_size]
            batch_scores = self._score_batch_with_llm(llm, query, batch)
            for doc, score in zip(batch, batch_scores):
                scored_docs.append((doc, score))

        # 打分失败的（score 为 None）排到最后
        scored_docs.sort(key=lambda x: -1.0 if x[1] is None else x[1], reverse=True)
        ranked = []
        for doc, score in scored_docs[:top_k]:
            doc.metadata["score"] = score
            doc.metadata["score_source"] = "llm_per_doc"
            ranked.append(doc)
        return ranked

    def _score_batch_with_llm(self, llm, query: str, batch: list[Document]) -> list[float | None]:
        """用 LLM 评估一批文档与查询的相关性，返回 0-10 的分数列表。

        打分失败返回 None。旧代码返回 5.0 伪造一个"中等相关"，
        会让前端显示一个看起来合理、实际与相关性无关的假分数。
        """
        scores = []
        for doc in batch:
            try:
                prompt = (
                    f"你是一个文档相关性评估专家。请判断以下文档内容与用户问题是否相关。\n\n"
                    f"用户问题：{query}\n\n"
                    f"文档内容：{doc.page_content[:500]}\n\n"
                    f"请只输出一个 0-10 的整数分数（0=完全不相关，10=高度相关），不要输出其他内容："
                )
                result = llm.invoke(prompt).content.strip()
                score = float(result)
                if score < 0 or score > 10:
                    score = None
            except Exception as exc:
                logger.warning("Rerank 打分失败: %s", exc)
                score = None
            scores.append(score)
        return scores

    # ============================================================
    # 工具方法
    # ============================================================

    @staticmethod
    def _build_index_text(document: dict, chunk: str) -> str:
        original_name = (document.get("original_name") or "").strip()
        if not original_name:
            return chunk
        return f"文件名：{original_name}\n{chunk}"

    def delete_conversation_index(self, conversation_id: str) -> None:
        # 与 rebuild/add 互斥（ISSUE-11）
        with self._conversation_lock(conversation_id):
            index_dir = self._get_conversation_index_dir(conversation_id)
            if os.path.isdir(index_dir):
                shutil.rmtree(index_dir)
            self._bm25_indexes.invalidate(conversation_id)
            self._cache_invalidate(conversation_id)

    def _chunk_text(self, content: str) -> list[str]:
        """语义切分：使用 RecursiveCharacterTextSplitter 保留自然边界。"""
        chunk_size = settings.conversation_index_chunk_size
        chunk_overlap = settings.conversation_index_chunk_overlap
        splitter = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            separators=["\n\n", "\n", "。", "；", "，", " ", ""],
            keep_separator=False,
        )
        return splitter.split_text(content)

    def _ensure_embeddings(self):
        if self.embeddings is None:
            # 同 builtin_knowledge_service：换成带计量的封装，否则上传建索引的
            # embedding 消耗在账本里是零行（不是零消耗）
            from app.core.metered_embeddings import MeteredDashScopeEmbeddings

            self.embeddings = MeteredDashScopeEmbeddings(model=settings.embedding_model)
        return self.embeddings

    def _conversation_lock(self, conversation_id: str) -> threading.RLock:
        return self._locks[hash(conversation_id) % len(self._locks)]

    def _load_conversation_db(self, conversation_id: str):
        """读检索入口。conversation_index_cache_size>0 时走 LRU 缓存：
        命中且 index.faiss 的 mtime 未变才复用，否则重新读盘。"""
        if settings.conversation_index_cache_size > 0:
            cached = self._cache_get(conversation_id)
            if cached is not None:
                return cached
            db = self._load_conversation_db_no_cache(conversation_id)
            if db is not None:
                self._cache_put(conversation_id, db)
            return db
        return self._load_conversation_db_no_cache(conversation_id)

    def _load_conversation_db_no_cache(self, conversation_id: str):
        """直接读盘加载（原实现）。add_document_to_index 的追加必须走这里：
        它会把返回的 db 原地修改后再落盘，走缓存会把未落盘的中间态污染给后续读请求。"""
        index_dir = self._get_conversation_index_dir(conversation_id)
        if not os.path.isdir(index_dir):
            return None
        if not trusted_index_exists(index_dir):
            return None
        return FAISS.load_local(
            index_dir,
            self._ensure_embeddings(),
            allow_dangerous_deserialization=True,
        )

    def _cache_get(self, conversation_id: str):
        entry = self._index_cache.get(conversation_id)
        if entry is None:
            return None
        mtime_ns, db = entry
        faiss_path = os.path.join(self._get_conversation_index_dir(conversation_id), "index.faiss")
        try:
            unchanged = os.stat(faiss_path).st_mtime_ns == mtime_ns
        except OSError:
            unchanged = False
        if not unchanged:
            self._cache_invalidate(conversation_id)
            return None
        with self._cache_guard:
            self._index_cache.move_to_end(conversation_id)
        return db

    def _cache_put(self, conversation_id: str, db) -> None:
        faiss_path = os.path.join(self._get_conversation_index_dir(conversation_id), "index.faiss")
        try:
            mtime_ns = os.stat(faiss_path).st_mtime_ns
        except OSError:
            return  # 索引文件不在磁盘上，没有可缓存的依据
        with self._cache_guard:
            self._index_cache.pop(conversation_id, None)
            self._index_cache[conversation_id] = (mtime_ns, db)
            size = settings.conversation_index_cache_size
            while len(self._index_cache) > max(size, 0):
                self._index_cache.popitem(last=False)

    def _cache_invalidate(self, conversation_id: str) -> None:
        with self._cache_guard:
            self._index_cache.pop(conversation_id, None)

    def _load_public_retriever(self):
        # 公共索引已默认退役（ISSUE-17B）：开关关着时即使目录存在也不参与检索
        if not settings.public_index_enabled:
            return None
        public_path = ResourceUtils.get_resource_path("faiss_index")
        if not trusted_index_exists(public_path):
            return None
        if self.public_db is None:
            self.public_db = FAISS.load_local(
                public_path,
                self._ensure_embeddings(),
                allow_dangerous_deserialization=True,
            )
        return self.public_db.as_retriever(
            search_type="similarity_score_threshold",
            search_kwargs={"k": 3, "score_threshold": 0.4},
        )

    @staticmethod
    def _get_conversation_index_dir(conversation_id: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", conversation_id):
            raise ValueError("Invalid conversation ID")
        return ResourceUtils.get_resource_path(os.path.join("faiss_index_uploads", conversation_id))