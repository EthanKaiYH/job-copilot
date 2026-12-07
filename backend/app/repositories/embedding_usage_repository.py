"""embedding 用量的落库模型。

与 `llm_usage` 分开建表是有意的：embedding 的计量维度不一样——没有输出 token、
按"文本条数 × 批次"计、一次索引重建会产生几十上百次调用。混进 `llm_usage`
会让按模型/按用途的生成统计失真，而配额熔断读的正是那张表。

代价也要认：`check_chat_quota` 只读 `llm_usage`，所以 embedding 消耗**不进**
全站每日 token 熔断。要看 embedding 花了多少，读这张表（或管理员摘要）。

`tokens` 取 DashScope 响应的 `usage.total_tokens`，是供应商口径的权威值，
不是本地 tokenizer 估算。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Float, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from .mysql_base import Base


class EmbeddingUsage(Base):
    __tablename__ = "embedding_usage"
    __table_args__ = (
        Index("idx_embedding_usage_owner_time", "owner_key", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    # 归属：访客 id（v_xxx）/ admin；后台任务（索引重建、知识库扩充）落空串
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    # 用途：取自请求级 trace 的 kind；没有请求作用域时为 background
    purpose: Mapped[str] = mapped_column(String(32), nullable=False, default="background")
    # document / query：同样一批文本，检索侧与建索引侧要能分开看
    text_type: Mapped[str] = mapped_column(String(16), nullable=False, default="document")
    # 本次请求里送进去的文本条数（不是字符数）
    texts_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 供应商返回的 total_tokens；失败调用为 NULL，不能填 0
    tokens: Mapped[int] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    error: Mapped[str] = mapped_column(String(64), nullable=True)
    trace_id: Mapped[str] = mapped_column(String(16), nullable=False, default="")


class EmbeddingUsageRepository:
    def create(self, session, **kwargs) -> EmbeddingUsage:
        entity = EmbeddingUsage(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    def sum_tokens_since(self, session, since: datetime) -> int:
        """该时间点之后的 embedding token 总量。失败行是 NULL，sum 时按 0 计。"""
        from sqlalchemy import func, select

        stmt = select(func.coalesce(func.sum(EmbeddingUsage.tokens), 0)).where(
            EmbeddingUsage.created_at >= since
        )
        return int(session.execute(stmt).scalar() or 0)

    def list_since(self, session, since: datetime, cap: int = 8000) -> list[EmbeddingUsage]:
        from sqlalchemy import select

        stmt = (
            select(EmbeddingUsage)
            .where(EmbeddingUsage.created_at >= since)
            .order_by(EmbeddingUsage.id.asc())
            .limit(cap)
        )
        return list(session.execute(stmt).scalars().all())
