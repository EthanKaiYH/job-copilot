"""业务代码推演（ICT）训练轮次的持久化。

一张表 `ict_rounds` 保存每轮训练从开局到归档的完整状态机：

- `question_set_json`：开局时的不可变题目快照（公开面 + 私有判题面分离）；
- `answers_json`：首答原文、提示/揭晓状态与判题结果；
- `review_json`：交卷后的确定性判题结果、复盘 Markdown 与归档入参；
- `archive_json`：上游 `archive_round.py` 成功后的产物信息与失败原因；
- `owner_key` / `owner_hash`：归属与数据目录哈希（绝不落原始访客 ID 作目录名）；
- `active_key`：活跃轮次占用标记（= conversation_id，完成后置空），
  配合唯一索引保证"同一会话同一时间只允许一个活跃训练"。

`active_key` 在 MySQL 与 SQLite 中允许多个 NULL，因此已完成的历史轮次不会
互相冲突，也不会阻塞同会话的新一轮训练。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, asc, desc, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.repositories.mysql_base import Base

ROUND_MODE_SIMULATION = "simulation"
ROUND_MODE_SINGLE = "single"
ROUND_MODE_RETRY = "retry"
ROUND_MODES = (ROUND_MODE_SIMULATION, ROUND_MODE_SINGLE, ROUND_MODE_RETRY)

ROUND_STATE_ANSWERING = "answering"
ROUND_STATE_REVIEWING = "reviewing"
ROUND_STATE_COMPLETED = "completed"
ROUND_STATES = (ROUND_STATE_ANSWERING, ROUND_STATE_REVIEWING, ROUND_STATE_COMPLETED)
ACTIVE_ROUND_STATES = (ROUND_STATE_ANSWERING, ROUND_STATE_REVIEWING)


class IctRound(Base):
    """一轮 ICT 训练（二面模拟 / 单题练习 / 错题复练）。"""

    __tablename__ = "ict_rounds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    round_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    conversation_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # 归属：storage_owner_key(owner_key)；管理员写入存 "admin"，绝不存 "*"
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # 数据目录名：由服务端对归属 key 做哈希得到，原始 owner / 访客 ID / 用户 ID 不直接落目录名
    owner_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    skill_name: Mapped[str] = mapped_column(String(64), nullable=False, default="interview-code-tracing")
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default=ROUND_MODE_SIMULATION)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default=ROUND_STATE_ANSWERING)
    parent_round_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    directions: Mapped[str] = mapped_column(Text, nullable=False, default="")
    requested_question_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    actual_question_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    question_set_json: Mapped[str] = mapped_column(Text, nullable=False, default="")
    answers_json: Mapped[str] = mapped_column(Text, nullable=False, default="")
    answered_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    correct_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    incorrect_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    hinted_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    review_json: Mapped[str] = mapped_column(Text, nullable=False, default="")
    archive_json: Mapped[str] = mapped_column(Text, nullable=False, default="")
    data_root: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    score_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # 活跃占用键：活跃时等于 conversation_id，完成后置 NULL（唯一索引允许 NULL）
    active_key: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True, default=None)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)


class IctRoundRepository:
    """ict_rounds 表的查询与写入（事务由调用方 Service 控制）。"""

    def create(self, session: Session, **kwargs) -> IctRound:
        entity = IctRound(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    def get_by_round_id(self, session: Session, round_id: str, *, for_update: bool = False) -> IctRound | None:
        stmt = select(IctRound).where(IctRound.round_id == round_id)
        if for_update:
            stmt = stmt.with_for_update()
        return session.execute(stmt).scalar_one_or_none()

    def get_active_by_conversation(
        self, session: Session, conversation_id: str, *, for_update: bool = False
    ) -> IctRound | None:
        stmt = (
            select(IctRound)
            .where(IctRound.conversation_id == conversation_id)
            .where(IctRound.state.in_(ACTIVE_ROUND_STATES))
            .order_by(desc(IctRound.id))
            .limit(1)
        )
        if for_update:
            stmt = stmt.with_for_update()
        return session.execute(stmt).scalar_one_or_none()

    def list_by_conversation(self, session: Session, conversation_id: str) -> list[IctRound]:
        stmt = (
            select(IctRound)
            .where(IctRound.conversation_id == conversation_id)
            .order_by(asc(IctRound.id))
        )
        return list(session.execute(stmt).scalars().all())

    def list_recent_by_owner(self, session: Session, owner_key: str, limit: int = 20) -> list[IctRound]:
        stmt = (
            select(IctRound)
            .where(IctRound.owner_key == owner_key)
            .order_by(desc(IctRound.id))
            .limit(limit)
        )
        return list(session.execute(stmt).scalars().all())

    def list_owned_round_ids(
        self, session: Session, round_ids: set[str], owner_key: str
    ) -> set[str]:
        if not round_ids or not owner_key:
            return set()
        stmt = (
            select(IctRound.round_id)
            .where(IctRound.round_id.in_(round_ids))
            .where(IctRound.owner_key == owner_key)
        )
        return set(session.execute(stmt).scalars().all())

    def save(self, session: Session, entity: IctRound, now: datetime | None = None) -> IctRound:
        """统一入口：每次写操作递增乐观锁版本号并刷新 updated_at。"""
        entity.version = (entity.version or 0) + 1
        entity.updated_at = now or datetime.now()
        session.add(entity)
        session.flush()
        return entity