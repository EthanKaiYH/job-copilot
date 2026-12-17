"""求职档案（Candidate Profile）的持久化。

与 `resume_generations` 的区别：那张表是「会话内素材 → 生成 A4 简历成品」的版本线，
本表是「上传简历/口述 → 结构化事实档案」的版本线。档案是后续评分、面试、
对话、简历生成的**统一事实来源**（见 docs/2026-11-08-求职档案模块开发计划.md），
两者语义不同，刻意不复用。

`data_json` 是唯一真相：结构与简历生成的 ResumeData 一致（profile/education/
works/projects/skills/missing），因此简历生成可以直接消费、零转换。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, desc, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.repositories.mysql_base import Base


class CandidateProfile(Base):
    __tablename__ = "candidate_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    profile_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    conversation_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # P3（跨会话一人一档）的技术预留：现在恒为空串，升级时只动查询条件
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    # 提取自哪份文档；口述来源为空串
    source_document_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    # ready / failed。stale 不落库：口述是否增长是动态事实，读取时现算
    # （见 candidate_profile_service._is_stale），避免读路径写库。
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ready")

    # 档案全量 JSON（normalize_resume_data 输出）。实测约 6–10KB，TEXT(64KB) 足够
    data_json: Mapped[str] = mapped_column(Text, nullable=False)
    warnings_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    missing_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    # 用户通过 confirm-missing 补的字段（key=中文标签, value=值），语义 basis=user
    user_added_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    # 提取时的素材指纹（document_id / original_name / resume_chars / speech_chars / has_jd）。
    # speech_chars 是 stale 判定的基线
    source_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    stages_json: Mapped[str] = mapped_column(String(255), nullable=False, default="{}")

    model: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    # 同会话内的第几版。重新提取 = 新增一版而不是覆盖，可回看上一版
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class CandidateProfileRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> CandidateProfile:
        entity = CandidateProfile(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def get_by_profile_id(session: Session, profile_id: str) -> CandidateProfile | None:
        stmt = select(CandidateProfile).where(CandidateProfile.profile_id == profile_id)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def get_latest_by_conversation_id(
        session: Session, conversation_id: str
    ) -> CandidateProfile | None:
        stmt = (
            select(CandidateProfile)
            .where(CandidateProfile.conversation_id == conversation_id)
            .order_by(desc(CandidateProfile.version))
            .limit(1)
        )
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_conversation_id(
        session: Session, conversation_id: str, limit: int = 50
    ) -> list[CandidateProfile]:
        stmt = (
            select(CandidateProfile)
            .where(CandidateProfile.conversation_id == conversation_id)
            .order_by(desc(CandidateProfile.id))
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def next_version(session: Session, conversation_id: str) -> int:
        stmt = (
            select(CandidateProfile.version)
            .where(CandidateProfile.conversation_id == conversation_id)
            .order_by(desc(CandidateProfile.version))
            .limit(1)
        )
        latest = session.execute(stmt).scalar_one_or_none()
        return int(latest or 0) + 1
