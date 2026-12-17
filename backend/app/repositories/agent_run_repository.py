"""Agent 运行任务与运行中追加消息的持久化。

两张表解决的是同一个问题：**一轮问答不再只有一问一答**。运行中的追加指令
要先入队、再在安全检查点被消费，这中间有明确的状态机，不能只靠内存变量——
断线、进程重启、前端刷新之后必须还能说清"这条指令到底被处理了没有"。

与 `conversation_messages` 的分工：

- `conversation_messages` 是**展示用**的聊天历史，前端看到的就是它；
- `agent_run_messages` 是**调度用**的队列，只记状态，内容另存一份链接过去。

两份内容会不一致，所以队列行只存 `message_id` 指针，不重复存一份正文。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, asc, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.repositories.mysql_base import Base

# 任务状态
RUN_RUNNING = "running"
RUN_COMPLETED = "completed"
RUN_FAILED = "failed"

# 追加指令状态
MSG_PENDING = "pending"
MSG_APPLIED = "applied"
MSG_FAILED = "failed"


class AgentRun(Base):
    """一次 Agent 任务的生命周期。

    单独建表而不是往 `conversations` 加一列当前状态：同一会话会跑很多轮，
    历史轮次的收尾结果（尤其是 failed）在排查"消息为什么没被处理"时是证据。
    只存当前状态等于每轮都覆盖掉上一次的失败原因。
    """

    __tablename__ = "agent_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    conversation_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # 冗余存一份归属：追加接口拿到的是 run_id 而不是 conversation_id，
    # 按会话再查一次才能判权限，多一次往返也多一个出错点。
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=RUN_RUNNING)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class AgentRunMessage(Base):
    """运行中追加的用户指令。

    `(run_id, client_message_id)` 唯一：客户端重试（网络超时后自动重发）
    不能变成两条指令，否则模型会把同一句话看两遍。
    """

    __tablename__ = "agent_run_messages"
    __table_args__ = (
        UniqueConstraint("run_id", "client_message_id", name="uq_agent_run_messages_client"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    client_message_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # 指向 conversation_messages.message_id：入队时顺带写入的展示消息。
    # 消费时只更新状态，不重复插入用户消息。
    message_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=MSG_PENDING)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class AgentRunRepository:
    """纯 SQL 层。

    加锁一律走 `_lock`：`SELECT ... FOR UPDATE` 在 MySQL 上是行锁，
    在 SQLite（单测）上被方言静默忽略——SQLite 本来就整库串行写，
    语义仍然成立，所以不需要按方言分支。
    """

    def create_run(
        self, session: Session, *, run_id: str, conversation_id: str, owner_key: str, now: datetime
    ) -> AgentRun:
        entity = AgentRun(
            run_id=run_id,
            conversation_id=conversation_id,
            owner_key=owner_key,
            status=RUN_RUNNING,
            created_at=now,
            updated_at=now,
        )
        session.add(entity)
        session.flush()
        return entity

    def get_by_run_id(
        self, session: Session, run_id: str, *, lock: bool = False
    ) -> AgentRun | None:
        stmt = select(AgentRun).where(AgentRun.run_id == run_id)
        if lock:
            stmt = stmt.with_for_update()
        return session.execute(stmt).scalar_one_or_none()

    def get_active_by_conversation(
        self, session: Session, conversation_id: str, *, lock: bool = False
    ) -> AgentRun | None:
        """当前仍在跑的任务。同一会话最多一条（由服务层在事务内保证）。"""
        stmt = (
            select(AgentRun)
            .where(
                AgentRun.conversation_id == conversation_id,
                AgentRun.status == RUN_RUNNING,
            )
            .order_by(asc(AgentRun.id))
            .limit(1)
        )
        if lock:
            stmt = stmt.with_for_update()
        return session.execute(stmt).scalar_one_or_none()

    def count_by_run(self, session: Session, run_id: str) -> int:
        """本任务累计入队的指令条数（不限状态）。用于上限判断。

        只增不减：已 applied 的指令已经花过模型调用，不能因为"处理完了"
        就把额度还回去，否则一个长任务可以被无限追加。
        """
        stmt = select(func.count(AgentRunMessage.id)).where(AgentRunMessage.run_id == run_id)
        return int(session.execute(stmt).scalar_one())

    def list_running(self, session: Session) -> list[AgentRun]:
        """全部 running 任务。只在启动清理时用。"""
        stmt = select(AgentRun).where(AgentRun.status == RUN_RUNNING).order_by(asc(AgentRun.id))
        return list(session.execute(stmt).scalars())

    def get_message_by_client_id(
        self, session: Session, run_id: str, client_message_id: str
    ) -> AgentRunMessage | None:
        stmt = select(AgentRunMessage).where(
            AgentRunMessage.run_id == run_id,
            AgentRunMessage.client_message_id == client_message_id,
        )
        return session.execute(stmt).scalar_one_or_none()

    def append_message(
        self,
        session: Session,
        *,
        run_id: str,
        client_message_id: str,
        message_id: str,
        content: str,
        now: datetime,
    ) -> AgentRunMessage:
        entity = AgentRunMessage(
            run_id=run_id,
            client_message_id=client_message_id,
            message_id=message_id,
            content=content,
            status=MSG_PENDING,
            created_at=now,
        )
        session.add(entity)
        session.flush()
        return entity

    def list_pending(self, session: Session, run_id: str) -> list[AgentRunMessage]:
        """按入队顺序返回待消费指令。

        必须按 id 排序：用户连发三条时，模型看到的顺序要与用户输入顺序一致。
        """
        stmt = (
            select(AgentRunMessage)
            .where(
                AgentRunMessage.run_id == run_id,
                AgentRunMessage.status == MSG_PENDING,
            )
            .order_by(asc(AgentRunMessage.id))
        )
        return list(session.execute(stmt).scalars())

    def mark_status(
        self, session: Session, entities: list[AgentRunMessage], status: str
    ) -> int:
        changed = 0
        for entity in entities:
            if entity.status == status:
                continue
            entity.status = status
            changed += 1
        return changed

    def finish(self, session: Session, run: AgentRun, status: str, now: datetime) -> None:
        run.status = status
        run.updated_at = now
