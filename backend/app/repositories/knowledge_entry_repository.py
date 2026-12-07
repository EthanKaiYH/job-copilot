from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.repositories.mysql_base import Base


class KnowledgeEntry(Base):
    """知识库动态条目：经 AI 审核后入库的内容（内置 23 条之外的增量）。"""

    __tablename__ = "knowledge_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entry_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="general")
    content: Mapped[str] = mapped_column(Text, nullable=False)

    # source: seed（内置种子）/ user（用户提交）/ ai（AI 自主扩充）/ import（管理员批量导入）/ builtin（导出视图中的常量）
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="user")
    # status: approved（审核通过，参与检索）/ rejected（未通过或被管理员软删，仅留审计）
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="approved")
    review_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # 变更追踪（ISSUE-03b）：管理员编辑/软删都会 version+1 并记录操作者
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class KnowledgeEntryRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> KnowledgeEntry:
        entity = KnowledgeEntry(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def get_by_entry_id(session: Session, entry_id: str) -> KnowledgeEntry | None:
        from sqlalchemy import select
        stmt = select(KnowledgeEntry).where(KnowledgeEntry.entry_id == entry_id)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_status(session: Session, status: str, limit: int = 100) -> list[KnowledgeEntry]:
        from sqlalchemy import desc, select
        stmt = (
            select(KnowledgeEntry)
            .where(KnowledgeEntry.status == status)
            .order_by(desc(KnowledgeEntry.id))
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def list_all(session: Session, limit: int = 2000) -> list[KnowledgeEntry]:
        """全部条目（不限状态），按 id 升序——导出与种子抑制需要看到被拒/软删行。"""
        from sqlalchemy import select
        stmt = select(KnowledgeEntry).order_by(KnowledgeEntry.id).limit(limit)
        return list(session.execute(stmt).scalars())

    @staticmethod
    def existing_entry_ids(session: Session, entry_ids: list[str]) -> set[str]:
        """给定 entry_id 中已存在于库里的子集（不限状态）——种子抑制的判据。"""
        from sqlalchemy import select
        if not entry_ids:
            return set()
        stmt = select(KnowledgeEntry.entry_id).where(KnowledgeEntry.entry_id.in_(entry_ids))
        return set(session.execute(stmt).scalars())

    @staticmethod
    def delete(session: Session, entity: KnowledgeEntry) -> None:
        session.delete(entity)
