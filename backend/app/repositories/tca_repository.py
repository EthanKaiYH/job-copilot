"""TCA（Technical Competency Auditor）Repository。

Phase 1 只建项目元数据与扫描快照两张表（对应计划 §10.1 的 TcaProject /
TcaScanSnapshot）。评估会话、题目、账本等表随 Phase 2–4 增量加入。

归属约定与 conversations 一致：owner_key 存真实归属值（访客 v_xxx /
注册用户 u_<id> / admin），查询一律按 owner 过滤；管理员视角用哨兵 "*"。
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, desc, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column, object_session

from app.repositories.mysql_base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _flush(entity: object) -> None:
    """flush 实体所在会话；实体未入会话时静默跳过（防御 detached 场景）。"""
    sess = object_session(entity)
    if sess is not None:
        sess.flush()


class TcaProject(Base):
    __tablename__ = "tca_projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(128), nullable=False)
    source_type: Mapped[str] = mapped_column(String(16), nullable=False, default="zip")

    # 项目基线（§10.3）：不泄露本机绝对路径，只存文件名
    source_file_name: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    branch: Mapped[str] = mapped_column(String(128), nullable=False, default="unknown")
    commit: Mapped[str] = mapped_column(String(64), nullable=False, default="unknown")
    snapshot_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    scan_scope: Mapped[str] = mapped_column(Text, nullable=False, default="")
    scan_status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    tca_version: Mapped[str] = mapped_column(String(32), nullable=False, default="1.0.2-flow.4")

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class TcaScanSnapshot(Base):
    __tablename__ = "tca_scan_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scan_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    skipped_files: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    errors: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    # Phase 2 扫描统计与快照比较结果（§7.4）
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    symbol_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    evidence_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    kp_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    diff_summary: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    # 本次清点的文件路径索引（供下一快照做真实 diff；TEXT 可容纳数千条）
    file_index: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


class TcaProjectRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaProject:
        entity = TcaProject(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def get_by_project_id(session: Session, project_id: str) -> TcaProject | None:
        stmt = select(TcaProject).where(TcaProject.project_id == project_id)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_owner(
        session: Session, owner_key: str, *, admin: bool = False, limit: int = 50
    ) -> list[TcaProject]:
        stmt = select(TcaProject).order_by(desc(TcaProject.created_at), desc(TcaProject.id))
        if not admin:
            stmt = stmt.where(TcaProject.owner_key == owner_key)
        return list(session.execute(stmt.limit(limit)).scalars())

    @staticmethod
    def update(session: Session, entity: TcaProject, **kwargs) -> TcaProject:
        for key, value in kwargs.items():
            if hasattr(entity, key):
                setattr(entity, key, value)
        entity.updated_at = _utcnow()
        session.flush()
        return entity


class TcaScanSnapshotRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaScanSnapshot:
        entity = TcaScanSnapshot(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def get_by_scan_id(session: Session, scan_id: str) -> TcaScanSnapshot | None:
        stmt = select(TcaScanSnapshot).where(TcaScanSnapshot.scan_id == scan_id)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_project(
        session: Session, project_id: str, owner_key: str, *, limit: int = 20
    ) -> list[TcaScanSnapshot]:
        stmt = (
            select(TcaScanSnapshot)
            .where(TcaScanSnapshot.project_id == project_id)
            .order_by(desc(TcaScanSnapshot.created_at), desc(TcaScanSnapshot.id))
        )
        if owner_key:
            stmt = stmt.where(TcaScanSnapshot.owner_key == owner_key)
        return list(session.execute(stmt.limit(limit)).scalars())

    @staticmethod
    def update_fields(entity: TcaScanSnapshot, **kwargs) -> TcaScanSnapshot:
        for key, value in kwargs.items():
            if hasattr(entity, key):
                setattr(entity, key, value)
        _flush(entity)
        return entity

    @staticmethod
    def latest_by_project(
        session: Session, project_id: str, owner_key: str
    ) -> TcaScanSnapshot | None:
        rows = TcaScanSnapshotRepository.list_by_project(session, project_id, owner_key, limit=1)
        return rows[0] if rows else None


class TcaEvidence(Base):
    """证据登记表（§10.2）：扫描阶段登记"代码里有什么"。

    fact_status 对扫描证据恒为 VERIFIED（存在性由代码库直接确认）；
    PARTIALLY_VERIFIED / INFERRED / UNVERIFIED / CONTRADICTED 由评估阶段写入。
    证据格式：file_path:line_start-line_end — symbol — kind（§10.2）。
    """

    __tablename__ = "tca_evidence"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    evidence_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    scan_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    file_path: Mapped[str] = mapped_column(String(512), nullable=False)
    symbol: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    line_start: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    line_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    evidence_type: Mapped[str] = mapped_column(String(32), nullable=False, default="code")
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="implementation")
    fact_status: Mapped[str] = mapped_column(String(32), nullable=False, default="VERIFIED")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


class TcaKnowledgePoint(Base):
    """知识点登记表（§7.4 / §10.3）：扫描产出的候选知识点。

    personal_level 新知识点一律 L0（扫描只证明项目里有，不证明人会）；
    review_status: draft / confirmed / ignored / stale。
    """

    __tablename__ = "tca_knowledge_points"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    knowledge_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    scan_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    domain: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    topic_slug: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    importance: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    interview_relevance: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    project_usage: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    concepts_to_assess: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    source_evidence_ids: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    implementation_status: Mapped[str] = mapped_column(String(32), nullable=False, default="present")
    verification_status: Mapped[str] = mapped_column(String(32), nullable=False, default="unverified")
    personal_level: Mapped[str] = mapped_column(String(8), nullable=False, default="L0")
    review_status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class TcaEvidenceRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaEvidence:
        entity = TcaEvidence(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def get_by_evidence_id(session: Session, evidence_id: str) -> TcaEvidence | None:
        stmt = select(TcaEvidence).where(TcaEvidence.evidence_id == evidence_id)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_project(
        session: Session,
        project_id: str,
        owner_key: str,
        *,
        evidence_type: str | None = None,
        limit: int = 200,
    ) -> list[TcaEvidence]:
        stmt = select(TcaEvidence).where(
            TcaEvidence.project_id == project_id,
            TcaEvidence.owner_key == owner_key,
        )
        if evidence_type:
            stmt = stmt.where(TcaEvidence.evidence_type == evidence_type)
        stmt = stmt.order_by(desc(TcaEvidence.id)).limit(limit)
        return list(session.execute(stmt).scalars())

    @staticmethod
    def find_duplicate(
        session: Session,
        project_id: str,
        scan_id: str,
        file_path: str,
        symbol: str,
        line_start: int,
        line_end: int | None,
    ) -> TcaEvidence | None:
        """同一扫描内同路径+同符号+同行号的证据只登记一次（幂等）。

        去重键含 scan_id：每次扫描保留完整证据快照（验收报告 P1-6），
        复扫同一 ZIP 时 evidence_count 不为 0。
        """
        stmt = select(TcaEvidence).where(
            TcaEvidence.project_id == project_id,
            TcaEvidence.scan_id == scan_id,
            TcaEvidence.file_path == file_path,
            TcaEvidence.symbol == symbol,
            TcaEvidence.line_start == line_start,
            TcaEvidence.line_end == line_end,
        )
        return session.execute(stmt).scalars().first()

    @staticmethod
    def list_by_scan(session: Session, scan_id: str, *, limit: int = 500) -> list[TcaEvidence]:
        stmt = (
            select(TcaEvidence)
            .where(TcaEvidence.scan_id == scan_id)
            .order_by(desc(TcaEvidence.id))
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())


class TcaKnowledgePointRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaKnowledgePoint:
        entity = TcaKnowledgePoint(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def update_fields(entity: TcaKnowledgePoint, **kwargs) -> TcaKnowledgePoint:
        for key, value in kwargs.items():
            if hasattr(entity, key):
                setattr(entity, key, value)
        _flush(entity)
        return entity

    @staticmethod
    def get_by_knowledge_id(session: Session, knowledge_id: str) -> TcaKnowledgePoint | None:
        stmt = select(TcaKnowledgePoint).where(TcaKnowledgePoint.knowledge_id == knowledge_id)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_project(
        session: Session,
        project_id: str,
        owner_key: str,
        *,
        review_status: str | None = None,
        limit: int = 200,
    ) -> list[TcaKnowledgePoint]:
        stmt = select(TcaKnowledgePoint).where(
            TcaKnowledgePoint.project_id == project_id,
            TcaKnowledgePoint.owner_key == owner_key,
        )
        if review_status:
            stmt = stmt.where(TcaKnowledgePoint.review_status == review_status)
        stmt = stmt.order_by(desc(TcaKnowledgePoint.id)).limit(limit)
        return list(session.execute(stmt).scalars())

    @staticmethod
    def list_by_owner(
        session: Session, owner_key: str, *, limit: int = 200
    ) -> list[TcaKnowledgePoint]:
        """owner 的全部知识点（跨项目）：TRAIN/计划默认入口。"""
        stmt = (
            select(TcaKnowledgePoint)
            .where(TcaKnowledgePoint.owner_key == owner_key)
            .order_by(desc(TcaKnowledgePoint.id))
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def update_review(
        session: Session, entity: TcaKnowledgePoint, **kwargs
    ) -> TcaKnowledgePoint:
        for key, value in kwargs.items():
            if hasattr(entity, key):
                setattr(entity, key, value)
        entity.updated_at = _utcnow()
        session.flush()
        return entity


# ---------------------------------------------------------------------------
# Phase 3：ASSESS 会话与评估记录（§10.1）
# ---------------------------------------------------------------------------


class TcaAssessmentSession(Base):
    """评估会话（§8.2 状态机）：一次 ASSESS 检测。

    status 为状态机节点；paused_from 保存暂停前的状态供恢复。
    current_question_id 指向当前唯一待答主问题（同一 session 同时最多一个）。
    """

    __tablename__ = "tca_assessment_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="ASSESS")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="session_created")
    paused_from: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    current_question_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    # 检测启动参数（§8.1）
    conditions: Mapped[str] = mapped_column(String(16), nullable=False, default="closed")
    allowed_materials: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    use_history: Mapped[bool] = mapped_column(default=False)
    knowledge_ids: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    scan_baseline: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    tca_version: Mapped[str] = mapped_column(String(32), nullable=False, default="1.0.2-flow.4")

    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class TcaQuestion(Base):
    """检测题（§4.11）：题面与参考要点分开存储。

    stem 只含题面（白名单序列化，不含 rubric）；
    rubric 为独立参考要点 JSON（可接受要点/证据/核验状态），绝不进入题面响应。
    """

    __tablename__ = "tca_questions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    question_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    knowledge_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    order_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    question_type: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    stem: Mapped[str] = mapped_column(Text, nullable=False)
    conditions: Mapped[str] = mapped_column(String(16), nullable=False, default="closed")
    coverage: Mapped[str] = mapped_column(String(32), nullable=False, default="principle")
    rubric: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    rubric_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    answered: Mapped[bool] = mapped_column(default=False)

    # RETEST 变式链接（§9.3）：指向被复测的原题 question_id；普通题为 None。
    variant_of: Mapped[str] = mapped_column(String(64), nullable=False, default="", index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


class TcaQuestionAttempt(Base):
    """一次真实作答（§10.4）：追加写入，幂等键防重复落库。

    raw_answer 保存用户原文（禁止只存 AI 总结）；
    answer_exposure 未确认时一律 unknown，绝不下推 H0。
    """

    __tablename__ = "tca_question_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    attempt_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    question_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    knowledge_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)

    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    conditions: Mapped[str] = mapped_column(String(16), nullable=False, default="closed")
    materials_consulted: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    answer_exposure: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown")
    exposure_source: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    help_level: Mapped[str] = mapped_column(String(8), nullable=False, default="pending")

    raw_answer: Mapped[str] = mapped_column(Text, nullable=False, default="")
    revisions: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    evaluation: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    dimension_refs: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    answered_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)


class TcaHelpEvent(Base):
    """提示/暴露事件（§4.9 / §8.6）：H1–H4 追加写入。

    kind: clarify(H1) / hint(H2-H3) / reference_or_teaching(H4) / exposure(H4)。
    """

    __tablename__ = "tca_help_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    question_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    help_level: Mapped[str] = mapped_column(String(8), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    material_refs: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    recorded_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class TcaDimensionEvidence(Base):
    """五维评分证据（§4.7 / §10.4）：每维分数 + 理由 + 回答证据引用。"""

    __tablename__ = "tca_dimension_evidence"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    evidence_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    attempt_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    dimension: Mapped[str] = mapped_column(String(16), nullable=False)
    score: Mapped[str] = mapped_column(String(8), nullable=False, default="pending")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    answer_refs: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


class TcaCompetencyRecord(Base):
    """个人能力账本当前值（§10.5）：owner + knowledge_id 唯一定位。"""

    __tablename__ = "tca_competency_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    knowledge_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)

    current_level: Mapped[str] = mapped_column(String(8), nullable=False, default="L0")
    confidence: Mapped[str] = mapped_column(String(16), nullable=False, default="low")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint("owner_key", "knowledge_id", name="uq_tca_competency_owner_kp"),
    )


class TcaLevelHistory(Base):
    """等级变化历史（§10.5）：只追加，不覆盖。"""

    __tablename__ = "tca_level_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    history_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    knowledge_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)

    level_from: Mapped[str] = mapped_column(String(8), nullable=False, default="L0")
    level_to: Mapped[str] = mapped_column(String(8), nullable=False, default="L0")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    attempt_refs: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    changed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class TcaTeachingEvent(Base):
    """讲解事件（§5.1 讲解归档 / Phase 5）：讲解与评分分开。

    AI 讲解本身不产生独立掌握证据；用户实际看到讲解后写入 exposure（H4）。
    """

    __tablename__ = "tca_teaching_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    knowledge_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    seen: Mapped[bool] = mapped_column(default=False)
    exposure_recorded: Mapped[bool] = mapped_column(default=False)
    attempt_refs: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class TcaTrainingPlan(Base):
    """学习计划（§5.1 / Phase 5）：缺口诊断 → 讲解/阅读/练习/复测步骤。

    steps 为 JSON 数组：[{step_id, kind: teach|read|practice|retest,
    knowledge_id, title, status: pending|done, evidence_refs}]。
    """

    __tablename__ = "tca_training_plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plan_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, default="", index=True)
    knowledge_ids: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    steps: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class TcaInterviewReport(Base):
    """四维面试报告（§5.1 / Phase 5）：不直接替代五维个人等级。

    dimension_scores：{technical_correctness, project_relevance,
    expression_clarity, evidence_credibility}，每项 0–4 或 null（未测）。
    todos：训练待办 JSON，每项带真实回答依据 attempt_refs。
    """

    __tablename__ = "tca_interview_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    report_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, default="", index=True)
    knowledge_ids: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    dimension_scores: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    todos: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


# ---------------------------------------------------------------------------
# Phase 3 Repository
# ---------------------------------------------------------------------------


class TcaAssessmentSessionRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaAssessmentSession:
        entity = TcaAssessmentSession(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def get_by_session_id(session: Session, session_id: str) -> TcaAssessmentSession | None:
        stmt = select(TcaAssessmentSession).where(
            TcaAssessmentSession.session_id == session_id
        )
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_owner(
        session: Session, owner_key: str, *, limit: int = 50
    ) -> list[TcaAssessmentSession]:
        stmt = (
            select(TcaAssessmentSession)
            .where(TcaAssessmentSession.owner_key == owner_key)
            .order_by(desc(TcaAssessmentSession.updated_at), desc(TcaAssessmentSession.id))
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def list_by_project(
        session: Session,
        project_id: str,
        owner_key: str,
        *,
        limit: int = 50,
    ) -> list[TcaAssessmentSession]:
        """项目下会话（验收报告 P1-5：归档待答题池按项目过滤需要它）。"""
        stmt = (
            select(TcaAssessmentSession)
            .where(
                TcaAssessmentSession.project_id == project_id,
                TcaAssessmentSession.owner_key == owner_key,
            )
            .order_by(desc(TcaAssessmentSession.updated_at), desc(TcaAssessmentSession.id))
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def update_fields(entity: TcaAssessmentSession, **kwargs) -> TcaAssessmentSession:
        for key, value in kwargs.items():
            if hasattr(entity, key):
                setattr(entity, key, value)
        entity.updated_at = _utcnow()
        _flush(entity)
        return entity


class TcaQuestionRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaQuestion:
        entity = TcaQuestion(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def get_by_question_id(session: Session, question_id: str) -> TcaQuestion | None:
        stmt = select(TcaQuestion).where(TcaQuestion.question_id == question_id)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_session(
        session: Session, session_id: str, *, limit: int = 100
    ) -> list[TcaQuestion]:
        stmt = (
            select(TcaQuestion)
            .where(TcaQuestion.session_id == session_id)
            .order_by(TcaQuestion.order_no, TcaQuestion.id)
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def list_by_knowledge(
        session: Session, knowledge_id: str, *, limit: int = 50
    ) -> list[TcaQuestion]:
        """某知识点的全部题目（按时间序）：RETEST 读取原题与暴露历史的入口。"""
        stmt = (
            select(TcaQuestion)
            .where(TcaQuestion.knowledge_id == knowledge_id)
            .order_by(TcaQuestion.id)
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def update_fields(entity: TcaQuestion, **kwargs) -> TcaQuestion:
        for key, value in kwargs.items():
            if hasattr(entity, key):
                setattr(entity, key, value)
        _flush(entity)
        return entity


class TcaQuestionAttemptRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaQuestionAttempt:
        entity = TcaQuestionAttempt(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def get_by_idempotency_key(
        session: Session, key: str
    ) -> TcaQuestionAttempt | None:
        stmt = select(TcaQuestionAttempt).where(
            TcaQuestionAttempt.idempotency_key == key
        )
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def get_by_attempt_id(
        session: Session, attempt_id: str
    ) -> TcaQuestionAttempt | None:
        stmt = select(TcaQuestionAttempt).where(
            TcaQuestionAttempt.attempt_id == attempt_id
        )
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_question(
        session: Session, question_id: str, *, limit: int = 50
    ) -> list[TcaQuestionAttempt]:
        stmt = (
            select(TcaQuestionAttempt)
            .where(TcaQuestionAttempt.question_id == question_id)
            .order_by(TcaQuestionAttempt.attempt_no, TcaQuestionAttempt.id)
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def list_by_session(
        session: Session, session_id: str, *, limit: int = 100
    ) -> list[TcaQuestionAttempt]:
        """某会话的全部作答（按时间序）：TRAIN/INTERVIEW 状态读取入口。"""
        stmt = (
            select(TcaQuestionAttempt)
            .where(TcaQuestionAttempt.session_id == session_id)
            .order_by(TcaQuestionAttempt.id)
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def update_fields(entity: TcaQuestionAttempt, **kwargs) -> TcaQuestionAttempt:
        for key, value in kwargs.items():
            if hasattr(entity, key):
                setattr(entity, key, value)
        _flush(entity)
        return entity


class TcaHelpEventRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaHelpEvent:
        entity = TcaHelpEvent(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def list_by_session(
        session: Session, session_id: str, *, limit: int = 200
    ) -> list[TcaHelpEvent]:
        stmt = (
            select(TcaHelpEvent)
            .where(TcaHelpEvent.session_id == session_id)
            .order_by(TcaHelpEvent.recorded_at, TcaHelpEvent.id)
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())


class TcaDimensionEvidenceRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaDimensionEvidence:
        entity = TcaDimensionEvidence(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def list_by_attempt(
        session: Session, attempt_id: str, *, limit: int = 10
    ) -> list[TcaDimensionEvidence]:
        stmt = (
            select(TcaDimensionEvidence)
            .where(TcaDimensionEvidence.attempt_id == attempt_id)
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())


class TcaCompetencyRecordRepository:
    @staticmethod
    def get(session: Session, owner_key: str, knowledge_id: str) -> TcaCompetencyRecord | None:
        stmt = select(TcaCompetencyRecord).where(
            TcaCompetencyRecord.owner_key == owner_key,
            TcaCompetencyRecord.knowledge_id == knowledge_id,
        )
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def create(session: Session, **kwargs) -> TcaCompetencyRecord:
        entity = TcaCompetencyRecord(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def upsert(session: Session, owner_key: str, knowledge_id: str, **kwargs) -> TcaCompetencyRecord:
        """当前值 upsert（历史在 TcaLevelHistory 只追加）。"""
        entity = TcaCompetencyRecordRepository.get(session, owner_key, knowledge_id)
        if entity is None:
            entity = TcaCompetencyRecordRepository.create(
                session,
                owner_key=owner_key,
                knowledge_id=knowledge_id,
                **kwargs,
            )
            return entity
        for key, value in kwargs.items():
            if hasattr(entity, key):
                setattr(entity, key, value)
        entity.updated_at = _utcnow()
        session.flush()
        return entity

    @staticmethod
    def get_by_owner_and_kp(
        session: Session, owner_key: str, knowledge_id: str
    ) -> TcaCompetencyRecord | None:
        """个人账本某 KP 的当前值（INTERVIEW 只读两份账本用）。"""
        stmt = select(TcaCompetencyRecord).where(
            TcaCompetencyRecord.owner_key == owner_key,
            TcaCompetencyRecord.knowledge_id == knowledge_id,
        )
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_owner(
        session: Session, owner_key: str, *, limit: int = 200
    ) -> list[TcaCompetencyRecord]:
        """个人账本当前值（§10.5）：跨项目按 knowledge_id 分组。"""
        stmt = (
            select(TcaCompetencyRecord)
            .where(TcaCompetencyRecord.owner_key == owner_key)
            .order_by(TcaCompetencyRecord.updated_at.desc(), TcaCompetencyRecord.id)
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())


class TcaLevelHistoryRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaLevelHistory:
        entity = TcaLevelHistory(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def list_by_owner_and_kp(
        session: Session, owner_key: str, knowledge_id: str, *, limit: int = 100
    ) -> list[TcaLevelHistory]:
        stmt = (
            select(TcaLevelHistory)
            .where(
                TcaLevelHistory.owner_key == owner_key,
                TcaLevelHistory.knowledge_id == knowledge_id,
            )
            .order_by(TcaLevelHistory.changed_at, TcaLevelHistory.id)
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def list_by_knowledge(
        session: Session, knowledge_id: str, *, owner_key: str | None = None, limit: int = 100
    ) -> list[TcaLevelHistory]:
        """按知识点查等级历史（可限定 owner；owner_key 为空则不限属主）。"""
        stmt = select(TcaLevelHistory).where(TcaLevelHistory.knowledge_id == knowledge_id)
        if owner_key is not None:
            stmt = stmt.where(TcaLevelHistory.owner_key == owner_key)
        stmt = stmt.order_by(TcaLevelHistory.changed_at, TcaLevelHistory.id).limit(limit)
        return list(session.execute(stmt).scalars())


# ---------------------------------------------------------------------------
# Phase 5 Repository：讲解 / 学习计划 / 面试报告
# ---------------------------------------------------------------------------


class TcaTeachingEventRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaTeachingEvent:
        entity = TcaTeachingEvent(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def get_by_event_id(session: Session, event_id: str) -> TcaTeachingEvent | None:
        stmt = select(TcaTeachingEvent).where(TcaTeachingEvent.event_id == event_id)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_session(
        session: Session, session_id: str, *, limit: int = 100
    ) -> list[TcaTeachingEvent]:
        stmt = (
            select(TcaTeachingEvent)
            .where(TcaTeachingEvent.session_id == session_id)
            .order_by(TcaTeachingEvent.id)
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def list_by_knowledge(
        session: Session, knowledge_id: str, *, owner_key: str | None = None, limit: int = 50
    ) -> list[TcaTeachingEvent]:
        """某知识点的讲解历史（讲解原文与 exposure 留痕，§5.1）。"""
        stmt = select(TcaTeachingEvent).where(TcaTeachingEvent.knowledge_id == knowledge_id)
        if owner_key is not None:
            stmt = stmt.where(TcaTeachingEvent.owner_key == owner_key)
        stmt = stmt.order_by(TcaTeachingEvent.id).limit(limit)
        return list(session.execute(stmt).scalars())

    @staticmethod
    def update_fields(entity: TcaTeachingEvent, **kwargs) -> TcaTeachingEvent:
        for key, value in kwargs.items():
            if hasattr(entity, key):
                setattr(entity, key, value)
        _flush(entity)
        return entity


class TcaTrainingPlanRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaTrainingPlan:
        entity = TcaTrainingPlan(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def get_by_plan_id(session: Session, plan_id: str) -> TcaTrainingPlan | None:
        stmt = select(TcaTrainingPlan).where(TcaTrainingPlan.plan_id == plan_id)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_owner(
        session: Session, owner_key: str, *, limit: int = 50
    ) -> list[TcaTrainingPlan]:
        stmt = (
            select(TcaTrainingPlan)
            .where(TcaTrainingPlan.owner_key == owner_key)
            .order_by(desc(TcaTrainingPlan.updated_at), desc(TcaTrainingPlan.id))
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def update_fields(entity: TcaTrainingPlan, **kwargs) -> TcaTrainingPlan:
        for key, value in kwargs.items():
            if hasattr(entity, key):
                setattr(entity, key, value)
        entity.updated_at = _utcnow()
        _flush(entity)
        return entity


class TcaInterviewReportRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaInterviewReport:
        entity = TcaInterviewReport(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def get_by_report_id(session: Session, report_id: str) -> TcaInterviewReport | None:
        stmt = select(TcaInterviewReport).where(TcaInterviewReport.report_id == report_id)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_session(
        session: Session, session_id: str, *, limit: int = 20
    ) -> list[TcaInterviewReport]:
        stmt = (
            select(TcaInterviewReport)
            .where(TcaInterviewReport.session_id == session_id)
            .order_by(TcaInterviewReport.id.desc())
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def list_by_owner(
        session: Session, owner_key: str, *, limit: int = 50
    ) -> list[TcaInterviewReport]:
        stmt = (
            select(TcaInterviewReport)
            .where(TcaInterviewReport.owner_key == owner_key)
            .order_by(desc(TcaInterviewReport.created_at), desc(TcaInterviewReport.id))
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())


class TcaAnswerArchive(Base):
    """作答/讲解归档（Phase 6）：只追加，按来源分角色。

    source: user（用户原始作答）/ ai（AI 参考答案）/ user_followup（用户补问）。
    content 保留原始 Markdown；content_sha 用于同一附件去重追加。
    """

    __tablename__ = "tca_answer_archives"
    __table_args__ = (
        UniqueConstraint(
            "question_id", "source", "content_sha", name="uq_tca_archive_dedupe"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    archive_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    question_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, default="", index=True)
    knowledge_id: Mapped[str] = mapped_column(String(128), nullable=False, default="", index=True)

    source: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    content_sha: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    attempt_refs: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


class TcaAnswerArchiveRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaAnswerArchive:
        entity = TcaAnswerArchive(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def find_duplicate(
        session: Session, question_id: str, source: str, content_sha: str
    ) -> TcaAnswerArchive | None:
        stmt = select(TcaAnswerArchive).where(
            TcaAnswerArchive.question_id == question_id,
            TcaAnswerArchive.source == source,
            TcaAnswerArchive.content_sha == content_sha,
        )
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def get_by_archive_id(session: Session, archive_id: str) -> TcaAnswerArchive | None:
        stmt = select(TcaAnswerArchive).where(TcaAnswerArchive.archive_id == archive_id)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_question(
        session: Session, question_id: str, *, limit: int = 100
    ) -> list[TcaAnswerArchive]:
        stmt = (
            select(TcaAnswerArchive)
            .where(TcaAnswerArchive.question_id == question_id)
            .order_by(TcaAnswerArchive.id)
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())

    @staticmethod
    def list_by_owner(
        session: Session, owner_key: str, *, limit: int = 200
    ) -> list[TcaAnswerArchive]:
        stmt = (
            select(TcaAnswerArchive)
            .where(TcaAnswerArchive.owner_key == owner_key)
            .order_by(desc(TcaAnswerArchive.created_at), desc(TcaAnswerArchive.id))
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())


class TcaCollabSession(Base):
    """AI-COLLAB 会话（Phase 7）：围绕真实项目/代码/测试证据的协作任务。"""

    __tablename__ = "tca_collab_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    collab_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    topic: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")  # open | done
    contribution_statement: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


class TcaCollabTask(Base):
    """AI-COLLAB 任务：LLM 辅助生成 + 人工核对；失败标记 pending 不伪造输出。"""

    __tablename__ = "tca_collab_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    collab_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    task_type: Mapped[str] = mapped_column(String(32), nullable=False)
    input_markdown: Mapped[str] = mapped_column(Text, nullable=False, default="")
    output_markdown: Mapped[str] = mapped_column(Text, nullable=False, default="")
    evidence_refs: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    # pending（LLM 未完成/失败待重试）| generated（已生成待核对）| confirmed（人工核对）
    error: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


class TcaCollabSessionRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaCollabSession:
        entity = TcaCollabSession(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def get_by_collab_id(session: Session, collab_id: str) -> TcaCollabSession | None:
        stmt = select(TcaCollabSession).where(TcaCollabSession.collab_id == collab_id)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_owner(
        session: Session, owner_key: str, *, limit: int = 50
    ) -> list[TcaCollabSession]:
        stmt = (
            select(TcaCollabSession)
            .where(TcaCollabSession.owner_key == owner_key)
            .order_by(desc(TcaCollabSession.created_at), desc(TcaCollabSession.id))
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())


class TcaCollabTaskRepository:
    @staticmethod
    def create(session: Session, **kwargs) -> TcaCollabTask:
        entity = TcaCollabTask(**kwargs)
        session.add(entity)
        session.flush()
        return entity

    @staticmethod
    def get_by_task_id(session: Session, task_id: str) -> TcaCollabTask | None:
        stmt = select(TcaCollabTask).where(TcaCollabTask.task_id == task_id)
        return session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def list_by_collab(
        session: Session, collab_id: str, *, limit: int = 100
    ) -> list[TcaCollabTask]:
        stmt = (
            select(TcaCollabTask)
            .where(TcaCollabTask.collab_id == collab_id)
            .order_by(TcaCollabTask.id)
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())
