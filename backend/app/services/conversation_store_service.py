from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime

from app.core.ownership import (
    NOT_FOUND_MESSAGE,
    READONLY_MESSAGE,
    can_access,
    is_readonly,
    visible_owner_keys,
)
from app.repositories import (
    DatabaseManager,
    AgentRun,
    AgentRunMessage,
    ConversationDocument,
    ConversationMessage,
    ConversationMessageMeta,
    ConversationRepository,
    InterviewMessage,
    InterviewSession,
    InterviewSessionRepository,
    JobAnalysis,
    MessageMetaRepository,
    MessageRepository,
    DocumentRepository,
    ResumeGeneration,
    ResumeVersion,
    CandidateProfile,
    RccRound,
    IctRound,
)


@dataclass
class ConversationStoreService:
    _IMAGE_MARKDOWN_PATTERN = re.compile(r"!\[[^\]]*\]\((/conversation/image/[^)\s]+)\)")

    def __post_init__(self):
        self.database_manager = DatabaseManager()
        self.conversation_repository = ConversationRepository()
        self.message_repository = MessageRepository()
        self.message_meta_repository = MessageMetaRepository()
        self.document_repository = DocumentRepository()

    def create_conversation(
        self, title: str = "新对话", mode: str = "agent", *, owner_key: str
    ) -> dict:
        """建会话。owner_key 是 keyword-only 且无默认值。

        漏传应当直接 TypeError，而不是静默落成 legacy——后者会让「忘了传归属」
        变成一个只有管理员看得见的静默 bug，比崩溃难查得多。
        """
        session = self.database_manager.get_session()
        now = datetime.now()
        conversation_id = f"conv_{now.strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"
        try:
            with session.begin():
                entity = self.conversation_repository.create(
                    session,
                    conversation_id=conversation_id,
                    title=(title or "新对话").strip()[:255] or "新对话",
                    mode=(mode or "agent").strip() or "agent",
                    message_count=0,
                    last_message_preview="",
                    created_at=now,
                    updated_at=now,
                    owner_key=owner_key,
                )
            return self._conversation_to_dict(entity)
        finally:
            session.close()

    def list_conversations(self, limit: int = 50, *, owner_key: str) -> list[dict]:
        session = self.database_manager.get_session()
        try:
            conversations = self.conversation_repository.list_recent(
                session, limit=limit, owner_keys=visible_owner_keys(owner_key)
            )
            items = [self._conversation_to_dict(item, viewer=owner_key) for item in conversations]
            self._attach_tree_badges(session, items)
            return items
        finally:
            session.close()

    @staticmethod
    def _attach_tree_badges(session, items: list[dict]) -> None:
        """为会话列表附加四类子节点徽标（面试/JD 分析/项目优化/简历）。

        每类一条 GROUP BY 聚合查询，避免前端树形列表按会话逐个请求造成 N+1。
        """
        from sqlalchemy import case, func, select

        from app.repositories import ProjectRewrite

        ids = [item["conversation_id"] for item in items]
        if not ids:
            return

        def _count_map(stmt_result):
            return {cid: int(total or 0) for cid, total in stmt_result}

        interview_rows = _count_map(session.execute(
            select(
                InterviewSession.conversation_id,
                func.count(InterviewSession.id),
            )
            .where(InterviewSession.conversation_id.in_(ids))
            .group_by(InterviewSession.conversation_id)
        ).all())
        ongoing_rows = _count_map(session.execute(
            select(
                InterviewSession.conversation_id,
                func.sum(case((InterviewSession.status == "in_progress", 1), else_=0)),
            )
            .where(InterviewSession.conversation_id.in_(ids))
            .group_by(InterviewSession.conversation_id)
        ).all())
        analysis_rows = _count_map(session.execute(
            select(JobAnalysis.conversation_id, func.count(JobAnalysis.id))
            .where(JobAnalysis.conversation_id.in_(ids))
            .group_by(JobAnalysis.conversation_id)
        ).all())
        rewrite_rows = _count_map(session.execute(
            select(ProjectRewrite.conversation_id, func.count(ProjectRewrite.id))
            .where(ProjectRewrite.conversation_id.in_(ids))
            .group_by(ProjectRewrite.conversation_id)
        ).all())
        resume_rows = _count_map(session.execute(
            select(ResumeGeneration.conversation_id, func.count(ResumeGeneration.id))
            .where(ResumeGeneration.conversation_id.in_(ids))
            .group_by(ResumeGeneration.conversation_id)
        ).all())

        for item in items:
            cid = item["conversation_id"]
            item["interview_count"] = interview_rows.get(cid, 0)
            item["interview_in_progress"] = ongoing_rows.get(cid, 0)
            item["analysis_count"] = analysis_rows.get(cid, 0)
            item["rewrite_count"] = rewrite_rows.get(cid, 0)
            item["resume_count"] = resume_rows.get(cid, 0)

    def get_conversation_detail(self, conversation_id: str, *, owner_key: str) -> dict:
        session = self.database_manager.get_session()
        try:
            conversation = self.conversation_repository.get_by_conversation_id(session, conversation_id)
            # 不存在与越权共用同一个错误文案，否则等于给了一个存在性探针
            if conversation is None or not can_access(conversation.owner_key, owner_key):
                raise ValueError(NOT_FOUND_MESSAGE)
            messages = self.message_repository.list_by_conversation_id(session, conversation_id)
            documents = self.document_repository.list_by_conversation_id(session, conversation_id)
            meta_map = self.message_meta_repository.map_payloads_by_conversation_id(
                session, conversation_id
            )
            return {
                **self._conversation_to_dict(conversation, viewer=owner_key),
                "messages": [
                    self._message_to_dict(item, self._parse_meta(meta_map.get(item.message_id)))
                    for item in messages
                ],
                "documents": [self._document_to_dict(item) for item in documents],
            }
        finally:
            session.close()

    def ensure_conversation_exists(self, conversation_id: str, *, owner_key: str) -> str:
        """存在 + 当前身份可见。上传、分析、面试等链路的前置校验统一走这里。

        返回归属值，让需要区分只读的调用方省掉一次重复查询。
        """
        session = self.database_manager.get_session()
        try:
            conversation = self.conversation_repository.get_by_conversation_id(session, conversation_id)
            if conversation is None or not can_access(conversation.owner_key, owner_key):
                raise ValueError(NOT_FOUND_MESSAGE)
            return conversation.owner_key or ""
        finally:
            session.close()

    def ensure_conversation_writable(self, conversation_id: str, *, owner_key: str) -> None:
        """可见 + 可写。对话入口必须用它。

        只做"可见"是不够的：演示样本对所有访客可见，但对话会往
        `conversation_messages` 里写行——不拦的话第一个访客就能把样本聊脏，
        后面所有人看到的都是他留下的内容。
        """
        owner = self.ensure_conversation_exists(conversation_id, owner_key=owner_key)
        if is_readonly(owner, owner_key):
            raise PermissionError(READONLY_MESSAGE)

    def get_conversation_messages(self, conversation_id: str) -> list[dict]:
        """会话消息（含卡片载荷）。

        注意：调用方普遍把它当"给模型看的历史"用，`meta` 只影响展示、
        不进正文，所以带不带都不改变模型输入。
        """
        session = self.database_manager.get_session()
        try:
            messages = self.message_repository.list_by_conversation_id(session, conversation_id)
            meta_map = self.message_meta_repository.map_payloads_by_conversation_id(
                session, conversation_id
            )
            return [
                self._message_to_dict(item, self._parse_meta(meta_map.get(item.message_id)))
                for item in messages
            ]
        finally:
            session.close()

    def get_messages_after(self, conversation_id: str, after_id: int) -> list[dict]:
        """只加载 id > after_id 的消息，用于增量摘要。"""
        session = self.database_manager.get_session()
        try:
            messages = self.message_repository.list_after_id(session, conversation_id, after_id)
            meta_map = self.message_meta_repository.map_payloads_by_conversation_id(
                session, conversation_id
            )
            return [
                self._message_to_dict(item, self._parse_meta(meta_map.get(item.message_id)))
                for item in messages
            ]
        finally:
            session.close()

    def get_conversation_summary(self, conversation_id: str) -> tuple[str, int]:
        """读取持久化的摘要和水位线。"""
        session = self.database_manager.get_session()
        try:
            conv = self.conversation_repository.get_by_conversation_id(session, conversation_id)
            if conv is None:
                return ("", 0)
            return (conv.context_summary or "", conv.summarized_until_id or 0)
        finally:
            session.close()

    def save_conversation_summary(self, conversation_id: str, summary: str, until_id: int) -> None:
        """持久化增量摘要，乐观锁防止回退。"""
        session = self.database_manager.get_session()
        try:
            with session.begin():
                self.conversation_repository.update_context_summary(
                    session, conversation_id, summary, until_id
                )
        finally:
            session.close()

    def indexed_document_ids(self, conversation_id: str) -> set[str]:
        """以当前已提交的有效文档为准，不复用请求内较早的事务快照。"""
        session = self.database_manager.get_owned_session()
        try:
            return self.document_repository.indexed_ids(session, conversation_id)
        finally:
            session.close()

    def get_conversation_documents(self, conversation_id: str) -> list[dict]:
        session = self.database_manager.get_session()
        try:
            documents = self.document_repository.list_by_conversation_id(session, conversation_id)
            return [self._document_to_dict(item) for item in documents]
        finally:
            session.close()

    def append_message_pair(self, conversation_id: str, user_content: str, assistant_content: str, mode: str) -> None:
        self.append_pair_with_meta(conversation_id, user_content, assistant_content, mode=mode)
        return None

    def append_pair_with_meta(
        self,
        conversation_id: str,
        user_content: str,
        assistant_content: str,
        mode: str | None = None,
        assistant_meta: dict | None = None,
    ) -> dict:
        """写入一问一答，可选给助手消息附带结构化载荷（用于主会话里嵌卡片）。

        载荷单独存 `conversation_message_meta`（见该表 docstring 的选择理由）。
        同一事务内写消息、载荷与会话摘要，不会出现"卡片在、消息不在"。
        `mode` 传 None 时不改会话原有 mode（简历生成不是对话模式，不该覆盖它）。
        """
        session = self.database_manager.get_session()
        now = datetime.now()
        try:
            with session.begin():
                conversation = self.conversation_repository.get_by_conversation_id(session, conversation_id)
                if conversation is None:
                    raise ValueError("会话不存在")
                return self._append_pair(
                    session,
                    conversation,
                    conversation_id,
                    user_content,
                    assistant_content,
                    mode,
                    now,
                    assistant_meta=assistant_meta,
                )
        finally:
            session.close()

    def _append_pair(
        self,
        session,
        conversation,
        conversation_id: str,
        user_content: str,
        assistant_content: str,
        mode: str | None,
        now: datetime,
        assistant_meta: dict | None = None,
    ) -> dict:
        user_entity = self._create_message(session, conversation_id, "user", user_content, now)
        assistant_entity = self._create_assistant(
            session, conversation_id, assistant_content, now, assistant_meta
        )

        title = self._auto_title(conversation, user_content)
        self.conversation_repository.update_summary(
            conversation,
            title=title,
            mode=mode,
            message_count=conversation.message_count + 2,
            last_message_preview=assistant_content.strip().replace("\n", " ")[:500],
            updated_at=now,
        )
        return {
            "user_message_id": user_entity.message_id,
            "assistant_message_id": assistant_entity.message_id,
        }

    # ------------------------------------------------------------------
    # 一次问答拆成两段写
    #
    # 原先只有 `append_message_pair`：回答生成完才把一问一答一起落库。运行中
    # 追加指令之后这个前提不成立了——追加的用户消息必然排在"回答写完"之前落库，
    # 于是它的自增 id 会小于本轮提问的 id，刷新后历史顺序变成
    # 「追问 → 原问题 → 回答」。所以提问必须在生成开始前就写下去。
    #
    # 顺序：`_prepare_chat()`（读历史）→ `begin_turn()`（写提问）→ 生成
    # → `append_assistant()`（写回答）。**不能反过来**：先写提问再读历史，
    # 本轮提问会被当成历史再喂一次模型。
    # ------------------------------------------------------------------

    def begin_turn(self, conversation_id: str, user_content: str, mode: str | None = None) -> dict:
        """在生成开始前落用户消息，返回它的 message_id。

        `mode` 与旧行为一致：非对话场景（简历生成）传 None，不覆盖会话模式。
        """
        session = self.database_manager.get_session()
        try:
            with session.begin():
                return self.add_user_message(session, conversation_id, user_content, mode)
        finally:
            session.close()

    def add_user_message(
        self,
        session,
        conversation_id: str,
        user_content: str,
        mode: str | None = None,
        now: datetime | None = None,
    ) -> dict:
        """在**调用方的事务里**写一条用户消息。

        单独暴露是因为运行中追加指令要求"入队 + 写消息"在同一个事务里，
        而 `begin_turn` 自己开会话自己关——`Session.close()` 会把外层正在进行的
        事务一起回滚，表现为追加偶尔静默丢消息。事务内一律用这个版本。
        """
        now = now or datetime.now()
        conversation = self.conversation_repository.get_by_conversation_id(session, conversation_id)
        if conversation is None:
            raise ValueError("会话不存在")
        user_entity = self._create_message(session, conversation_id, "user", user_content, now)
        self.conversation_repository.update_summary(
            conversation,
            title=self._auto_title(conversation, user_content),
            mode=mode,
            message_count=conversation.message_count + 1,
            # 回答还没出来，先拿提问做列表预览，比停留在一轮之前的内容更贴近现状
            last_message_preview=user_content.strip().replace("\n", " ")[:500],
            updated_at=now,
        )
        return {"message_id": user_entity.message_id}

    def append_assistant(
        self,
        conversation_id: str,
        assistant_content: str,
        mode: str | None = None,
        assistant_meta: dict | None = None,
    ) -> dict:
        """写下助手回答（`begin_turn` 之后的配对方）。"""
        session = self.database_manager.get_session()
        try:
            with session.begin():
                return self.append_assistant_in_transaction(
                    session, conversation_id, assistant_content, mode, assistant_meta
                )
        finally:
            session.close()

    def append_assistant_in_transaction(
        self, session, conversation_id, assistant_content, mode=None, assistant_meta=None
    ) -> dict:
        """调用者负责事务。任务收尾与回答、会话摘要共用同一次提交。"""
        now = datetime.now()
        conversation = self.conversation_repository.get_by_conversation_id_for_update(session, conversation_id)
        if conversation is None:
            raise ValueError("会话不存在")
        assistant_entity = self._create_assistant(
            session, conversation_id, assistant_content, now, assistant_meta
        )
        self.conversation_repository.update_summary(
            conversation,
            mode=mode,
            message_count=conversation.message_count + 1,
            last_message_preview=assistant_content.strip().replace("\n", " ")[:500],
            updated_at=now,
        )
        return {"assistant_message_id": assistant_entity.message_id}

    def remove_message(self, conversation_id: str, message_id: str) -> bool:
        """撤掉一条刚写入的消息，用于"提问写下去了但生成彻底失败"。

        旧代码在失败时两条都不落库，外部看不到半轮对话。提问提前写之后
        必须留一个撤销口子，否则失败的请求会在历史里留下一条永远没有回答的提问。
        """
        session = self.database_manager.get_session()
        try:
            with session.begin():
                conversation = self.conversation_repository.get_by_conversation_id(session, conversation_id)
                entity = self.message_repository.get_by_message_id(session, conversation_id, message_id)
                if conversation is None or entity is None:
                    return False
                self.message_repository.delete(session, entity)
                remaining = max(conversation.message_count - 1, 0)
                # 首条消息被撤掉后标题是它自动生成的，留着会让会话在列表里
                # 显示一个其实不存在的提问
                self.conversation_repository.update_summary(
                    conversation,
                    title="新对话" if remaining == 0 else None,
                    message_count=remaining,
                    last_message_preview="" if remaining == 0 else None,
                    updated_at=datetime.now(),
                )
                return True
        finally:
            session.close()

    def _create_message(
        self, session, conversation_id: str, role: str, content: str, now: datetime
    ):
        return self.message_repository.create(
            session,
            message_id=f"msg_{uuid.uuid4().hex[:16]}",
            conversation_id=conversation_id,
            role=role,
            content=content,
            created_at=now,
        )

    def _create_assistant(
        self,
        session,
        conversation_id: str,
        content: str,
        now: datetime,
        assistant_meta: dict | None = None,
    ):
        entity = self._create_message(session, conversation_id, "assistant", content, now)
        if assistant_meta:
            self.message_meta_repository.create(
                session,
                message_id=entity.message_id,
                conversation_id=conversation_id,
                kind=str(assistant_meta.get("kind") or ""),
                payload_json=json.dumps(assistant_meta, ensure_ascii=False),
                created_at=now,
            )
        return entity

    def _auto_title(self, conversation, user_content: str) -> str:
        """首轮用提问的前 20 字做标题；已有标题时原样返回。"""
        if conversation.message_count == 0 and conversation.title == "新对话":
            text_for_title = self._strip_image_markdown(user_content).replace("\n", " ").strip()
            return text_for_title[:20] or "图片消息"
        return conversation.title

    def bind_document(self, conversation_id: str, parsed_document: dict, status: str = "parsed") -> dict:
        session = self.database_manager.get_session()
        now = datetime.now()
        try:
            with session.begin():
                conversation = self.conversation_repository.get_by_conversation_id(session, conversation_id)
                if conversation is None:
                    raise ValueError("会话不存在")

                document = self.document_repository.create(
                    session,
                    document_id=parsed_document["document_id"],
                    conversation_id=conversation_id,
                    original_name=parsed_document["original_name"],
                    stored_name=parsed_document["stored_name"],
                    stored_path=parsed_document["stored_path"],
                    parsed_text_path=parsed_document["parsed_text_path"],
                    file_type=parsed_document["file_type"],
                    status=status,
                    char_count=parsed_document["char_count"],
                    created_at=now,
                    updated_at=now,
                )
                # 纯上传建出来的会话（空态选文件 → 前端自动建会话 → 上传）没有消息，
                # append_message_pair 里的自动标题永远不会触发，列表里一直叫「新对话」，
                # 事后根本认不出是哪个。这里用文档名补一个概要，条件与自动标题一致：
                # 只在没有消息、标题仍是默认值时生效，用户先发言再上传时不会覆盖。
                title = conversation.title
                if conversation.message_count == 0 and title == "新对话":
                    stem = os.path.splitext(parsed_document["original_name"] or "")[0].strip()
                    if stem:
                        title = stem[:20]
                self.conversation_repository.update_summary(conversation, title=title, updated_at=now)
            return self._document_to_dict(document)
        finally:
            session.close()

    def update_document_status(self, document_id: str, status: str) -> dict:
        session = self.database_manager.get_session()
        now = datetime.now()
        try:
            with session.begin():
                document = self.document_repository.get_by_document_id(session, document_id)
                if document is None:
                    raise ValueError("文档不存在")
                document.status = status
                document.updated_at = now
            return self._document_to_dict(document)
        finally:
            session.close()

    def remove_document(self, document_id: str, *, owner_key: str) -> dict:
        """删文档。

        这是第三层授权的典型：入参是 document_id，不经过 conversation_id，
        必须回查父会话才知道归属。越权时返回「文档不存在」而不是「无权限」——
        否则等于告诉对方这个 document_id 是真的。
        """
        session = self.database_manager.get_session()
        try:
            with session.begin():
                document = self.document_repository.get_by_document_id(session, document_id)
                if document is None:
                    raise ValueError("文档不存在")
                conversation = self.conversation_repository.get_by_conversation_id(session, document.conversation_id)
                if conversation is None or not can_access(conversation.owner_key, owner_key):
                    raise ValueError("文档不存在")
                if is_readonly(conversation.owner_key, owner_key):
                    raise PermissionError(READONLY_MESSAGE)
                payload = self._document_to_dict(document)
                self.document_repository.delete(session, document)
                if conversation is not None:
                    self.conversation_repository.update_summary(conversation, updated_at=datetime.now())
            return payload
        finally:
            session.close()

    @staticmethod
    def _conversation_to_dict(item, viewer: str = "") -> dict:
        owner = getattr(item, "owner_key", "") or ""
        return {
            "conversation_id": item.conversation_id,
            "title": item.title,
            "mode": item.mode,
            "message_count": item.message_count,
            "last_message_preview": item.last_message_preview,
            "created_at": item.created_at.isoformat(),
            "updated_at": item.updated_at.isoformat(),
            # 前端只关心"有没有置顶"，但要给时间：同一次置顶内的先后顺序由它决定
            "pinned_at": item.pinned_at.isoformat() if item.pinned_at else None,
            # 归属标识原样下发：管理员靠它分辨"这条是谁在用"，
            # 访客只会看到自己的 v_xxx 与 demo，不构成泄漏
            "owner_key": owner,
            # 只读标记在服务端算好，前端不必知道 demo 这个约定的存在
            "readonly": is_readonly(owner, viewer) if viewer else False,
        }

    def set_conversation_pinned(self, conversation_id: str, pinned: bool, *, owner_key: str) -> dict:
        """置顶 / 取消置顶，幂等。演示样本同样禁止——它不是访客自己的列表。"""
        session = self.database_manager.get_session()
        try:
            with session.begin():
                conversation = self.conversation_repository.get_by_conversation_id(
                    session, conversation_id
                )
                if conversation is None or not can_access(conversation.owner_key, owner_key):
                    raise ValueError(NOT_FOUND_MESSAGE)
                if is_readonly(conversation.owner_key, owner_key):
                    raise PermissionError(READONLY_MESSAGE)
                self.conversation_repository.set_pinned(session, conversation, pinned)
            return {
                "conversation_id": conversation_id,
                "pinned_at": conversation.pinned_at.isoformat() if conversation.pinned_at else None,
            }
        finally:
            session.close()

    @staticmethod
    def _message_to_dict(item, meta: dict | None = None) -> dict:
        data = {
            "id": item.id,
            "message_id": item.message_id,
            "conversation_id": item.conversation_id,
            "role": item.role,
            "content": item.content,
            "created_at": item.created_at.isoformat(),
        }
        # 绝大多数消息没有载荷，不额外下发 null，省一点带宽也少一层前端判断
        if meta:
            data["meta"] = meta
        return data

    @staticmethod
    def _parse_meta(payload_json: str | None) -> dict | None:
        """解析消息载荷。脏数据只丢卡片，不能连带整个会话详情 500。"""
        if not payload_json:
            return None
        try:
            value = json.loads(payload_json)
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    @staticmethod
    def _document_to_dict(item) -> dict:
        return {
            "document_id": item.document_id,
            "conversation_id": item.conversation_id,
            "original_name": item.original_name,
            "stored_name": item.stored_name,
            "stored_path": item.stored_path,
            "parsed_text_path": item.parsed_text_path,
            "file_type": item.file_type,
            "status": item.status,
            "char_count": item.char_count,
            "created_at": item.created_at.isoformat(),
            "updated_at": item.updated_at.isoformat(),
        }

    def delete_conversation(self, conversation_id: str, *, owner_key: str) -> dict:
        """删除会话及全部关联数据（消息/文档/评分/简历版本/面试会话与问答）。

        单事务级联删除；文件与向量索引由路由层在事务成功后清理。
        """
        from sqlalchemy import delete as sql_delete
        from sqlalchemy import select as sql_select

        rcc_cleanup: list[dict[str, str]] = []
        ict_cleanup: list[dict[str, str]] = []
        session = self.database_manager.get_session()
        try:
            with session.begin():
                conversation = self.conversation_repository.get_by_conversation_id(session, conversation_id)
                if conversation is None or not can_access(conversation.owner_key, owner_key):
                    raise ValueError(NOT_FOUND_MESSAGE)
                if is_readonly(conversation.owner_key, owner_key):
                    raise PermissionError(READONLY_MESSAGE)

                session_ids = [
                    s.session_id
                    for s in InterviewSessionRepository.list_by_conversation_id(
                        session, conversation_id, limit=1000
                    )
                ]
                if session_ids:
                    session.execute(
                        sql_delete(InterviewMessage).where(InterviewMessage.session_id.in_(session_ids))
                    )
                    session.execute(
                        sql_delete(InterviewSession).where(InterviewSession.conversation_id == conversation_id)
                    )
                session.execute(sql_delete(JobAnalysis).where(JobAnalysis.conversation_id == conversation_id))
                session.execute(sql_delete(ResumeVersion).where(ResumeVersion.conversation_id == conversation_id))
                session.execute(
                    sql_delete(ResumeGeneration).where(ResumeGeneration.conversation_id == conversation_id)
                )
                session.execute(
                    sql_delete(CandidateProfile).where(CandidateProfile.conversation_id == conversation_id)
                )
                rcc_cleanup = [
                    {
                        "round_id": row.round_id,
                        "data_root": row.data_root,
                        "owner_hash": row.owner_hash,
                        "round_relpath": row.round_relpath,
                    }
                    for row in session.execute(
                        sql_select(RccRound).where(RccRound.conversation_id == conversation_id)
                    ).scalars().all()
                ]
                ict_cleanup = [
                    {
                        "round_id": row.round_id,
                        "data_root": row.data_root,
                        "owner_hash": row.owner_hash,
                    }
                    for row in session.execute(
                        sql_select(IctRound).where(IctRound.conversation_id == conversation_id)
                    ).scalars().all()
                ]
                session.execute(sql_delete(RccRound).where(RccRound.conversation_id == conversation_id))
                session.execute(sql_delete(IctRound).where(IctRound.conversation_id == conversation_id))
                # Agent 任务与追加队列：它们没有外键，不级联就会变成永远没人清的孤儿行。
                # 队列表只认 run_id，所以要先按会话取 run_id 再删。
                run_ids = [
                    row[0]
                    for row in session.execute(
                        sql_select(AgentRun.run_id).where(AgentRun.conversation_id == conversation_id)
                    ).all()
                ]
                if run_ids:
                    session.execute(
                        sql_delete(AgentRunMessage).where(AgentRunMessage.run_id.in_(run_ids))
                    )
                    session.execute(sql_delete(AgentRun).where(AgentRun.run_id.in_(run_ids)))
                session.execute(
                    sql_delete(ConversationMessageMeta).where(
                        ConversationMessageMeta.conversation_id == conversation_id
                    )
                )
                session.execute(
                    sql_delete(ConversationMessage).where(ConversationMessage.conversation_id == conversation_id)
                )
                session.execute(
                    sql_delete(ConversationDocument).where(ConversationDocument.conversation_id == conversation_id)
                )
                session.delete(conversation)
        finally:
            session.close()
        return {
            "conversation_id": conversation_id,
            "_cleanup": {
                "rcc_rounds": rcc_cleanup,
                "ict_rounds": ict_cleanup,
            },
        }

    @classmethod
    def _strip_image_markdown(cls, content: str) -> str:
        return cls._IMAGE_MARKDOWN_PATTERN.sub("", content or "")