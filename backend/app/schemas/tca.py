"""TCA（Technical Competency Auditor）Schema。

Phase 1 骨架：只定义项目元数据与扫描快照的最小契约；评估会话、题目、
账本等 Schema 随 Phase 2–4 增量加入。所有契约沿用项目现有 Pydantic 风格。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class TcaProjectCreate(BaseModel):
    """创建 TCA 项目元数据。source_type 与 scan_scope 在 Phase 2 扫描时补齐。"""

    name: str = Field(min_length=1, max_length=255)
    slug: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9-]*$")
    source_type: Literal["zip", "local_cli", "manual"] = "zip"


class TcaProjectOut(BaseModel):
    """项目详情（含当前扫描快照摘要）。"""

    id: int
    project_id: str
    name: str
    slug: str
    source_type: str
    source_file_name: str
    branch: str
    commit: str
    snapshot_hash: str
    scan_scope: str
    scan_status: str
    tca_version: str
    created_at: datetime
    updated_at: datetime


class TcaScanSnapshotOut(BaseModel):
    """扫描快照摘要（Phase 2 填充完整扫描结果）。"""

    scan_id: str
    status: str
    started_at: datetime | None = None
    completed_at: datetime | None = None
    skipped_files: int = 0
    errors: list[str] = Field(default_factory=list)


# —— Phase 2：扫描 / 证据 / 知识点 ——


class TcaScanDetailOut(BaseModel):
    """扫描详情：状态 + 统计 + diff + 跳过样本。"""

    scan_id: str
    status: str
    started_at: datetime | None = None
    completed_at: datetime | None = None
    skipped_files: int = 0
    errors: list[str] = Field(default_factory=list)
    file_count: int = 0
    symbol_count: int = 0
    evidence_count: int = 0
    kp_count: int = 0
    summary: dict = Field(default_factory=dict)
    diff: dict = Field(default_factory=dict)
    skipped_sample: dict = Field(default_factory=dict)


class TcaEvidenceOut(BaseModel):
    """证据条目（§10.2）：file:lines — symbol — kind。"""

    evidence_id: str
    project_id: str
    scan_id: str
    file_path: str
    symbol: str
    line_start: int
    line_end: int | None = None
    evidence_type: str
    category: str
    fact_status: str


class TcaKnowledgePointOut(BaseModel):
    """知识点条目（§7.4）。personal_level 新知识点一律 L0。"""

    knowledge_id: str
    project_id: str
    scan_id: str
    domain: str
    topic_slug: str
    title: str
    importance: int
    interview_relevance: str
    project_usage: str
    concepts_to_assess: list[str] = Field(default_factory=list)
    source_evidence_ids: list[str] = Field(default_factory=list)
    implementation_status: str
    verification_status: str
    personal_level: str
    review_status: str


class TcaKnowledgePointUpdate(BaseModel):
    """人工审核（§7.4）：确认 / 忽略 / 标记过期，可顺手改标题与等级。"""

    review_status: Literal["draft", "confirmed", "ignored", "stale"] | None = None
    personal_level: Literal["L0", "L1", "L2", "L3", "L4"] | None = None
    title: str | None = Field(default=None, min_length=1, max_length=255)
    importance: int | None = Field(default=None, ge=1, le=5)
    project_usage: str | None = Field(default=None, max_length=512)


# —— Phase 3：ASSESS 会话与检测 ——


class TcaSessionCreate(BaseModel):
    """创建 ASSESS 会话（§8.1）：只接受已确认 KP。"""

    project_id: str
    knowledge_ids: list[str] = Field(min_length=1, max_length=10)
    conditions: Literal["closed", "open"] = "closed"
    allowed_materials: list[str] = Field(default_factory=list, max_length=20)
    use_history: bool = False


class TcaQuestionOut(BaseModel):
    """题面白名单（§12.3）：绝不包含 rubric / 参考要点。"""

    question_id: str
    knowledge_id: str
    order_no: int
    question_type: str
    stem: str
    conditions: str
    coverage: str
    answered: bool


class TcaSessionOut(BaseModel):
    """会话详情：状态 + 当前题面（不含答案要点）+ 作答进度。"""

    session_id: str
    project_id: str
    mode: str
    status: str
    conditions: str
    allowed_materials: list[str] = Field(default_factory=list)
    knowledge_ids: list[str] = Field(default_factory=list)
    scan_baseline: str
    started_at: datetime
    updated_at: datetime
    ended_at: datetime | None = None
    current_question: TcaQuestionOut | None = None
    attempts: list[dict] = Field(default_factory=list)


class TcaAnswerIn(BaseModel):
    """提交回答（§10.4）：客户端不能指定 H 级别（§11.4 由服务器计算）。"""

    raw_answer: str = Field(min_length=1, max_length=20000)
    idempotency_key: str = Field(min_length=8, max_length=64, pattern=r"^[a-z0-9_-]+$")
    materials_consulted: list[str] = Field(default_factory=list, max_length=20)
    exposure_declaration: Literal["yes", "no", "unknown"] = "unknown"


class TcaHintIn(BaseModel):
    """请求 H2/H3 提示（§8.6）；H1 走 clarify，H4 走查看参考要点。"""

    level: Literal["H2", "H3"]


class TcaReportOut(BaseModel):
    """评估报告（§4.12）：五维证据 + 等级决策 + 账本变更建议。"""

    session_id: str
    project_id: str
    status: str
    conditions: str
    knowledge_points: list[dict] = Field(default_factory=list)
    attempts: list[dict] = Field(default_factory=list)
    claims: list[str] = Field(default_factory=list)
    correct_points: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    dimension_scores: dict = Field(default_factory=dict)
    dimension_reasons: dict = Field(default_factory=dict)
    decision: dict = Field(default_factory=dict)
    answer_exposure: str
    ledger_proposal: dict = Field(default_factory=dict)
    report_markdown: str = ""


# —— Phase 4：RETEST / 账本 / 导出 ——


class TcaRetestCreate(BaseModel):
    """创建 RETEST 会话（§9.3）：基于既有 ASSESS 会话；knowledge_id 可选（默认首个）。"""

    prior_session_id: str = Field(min_length=8, max_length=64)
    knowledge_id: str | None = Field(default=None, max_length=64)


class TcaRetestSessionOut(BaseModel):
    """RETEST 会话详情：当前变式题面（不含 rubric）+ variant_of + 原题暴露摘要。"""

    session_id: str
    project_id: str
    mode: str
    status: str
    conditions: str
    knowledge_ids: list[str] = Field(default_factory=list)
    current_question: TcaQuestionOut | None = None
    variant_of: str = ""
    prior_exposure: dict = Field(default_factory=dict)
    started_at: datetime
    updated_at: datetime


# —— Phase 5：TRAIN / INTERVIEW ——


class TcaTrainStartIn(BaseModel):
    """启动 TRAIN 会话（§8.3）：只接受已确认 KP。"""

    project_id: str
    knowledge_ids: list[str] = Field(min_length=1, max_length=10)
    conditions: Literal["closed", "open"] = "closed"
    allowed_materials: list[str] = Field(default_factory=list, max_length=20)
    use_history: bool = False


class TcaTeachIn(BaseModel):
    """请求针对性讲解（§8.3）：只讲缺口，安排代码阅读与最小练习。"""

    raw_answer: str = Field(min_length=1, max_length=20000)
    idempotency_key: str = Field(min_length=8, max_length=64, pattern=r"^[a-z0-9_-]+$")


class TcaTrainingEventOut(BaseModel):
    """讲解事件：seen=False 尚未查看；TRAIN 不评级（§8.3）。"""

    event_id: str
    knowledge_id: str
    knowledge_title: str
    content: list[dict] = Field(default_factory=list)
    practice: dict = Field(default_factory=dict)
    seen: bool
    exposure_recorded: bool


class TcaExerciseOut(BaseModel):
    """练习题（§8.3）：rubric 留 pending，verify_hint 单独保存。"""

    question_id: str
    knowledge_id: str
    exercise: str
    verify_hint: str


class TcaAnswerResult(BaseModel):
    """TRAIN 作答结果：诊断留痕，等级不动（§8.3）。"""

    attempt_id: str
    question_id: str
    knowledge_id: str
    evaluation: dict = Field(default_factory=dict)
    status: str
    next: bool


class TcaRetestFromTrainIn(BaseModel):
    """TRAIN 侧变式复测入口（§8.3）：不依赖 ASSESS 会话。"""

    knowledge_id: str


class TcaPlanStepOut(BaseModel):
    """学习计划步骤（§8.3）：teach | read | practice | retest。"""

    step_id: str
    kind: str
    knowledge_id: str
    title: str
    status: str


class TcaInterviewStartIn(BaseModel):
    """启动 INTERVIEW 压力面（§8.4）：只接受已确认 KP。"""

    project_id: str
    knowledge_ids: list[str] = Field(min_length=1, max_length=10)
    conditions: Literal["closed", "open"] = "closed"
    allowed_materials: list[str] = Field(default_factory=list, max_length=20)
    use_history: bool = False


class TcaInterviewAnswerIn(BaseModel):
    """压力面作答（§8.4）：「不知道」如实记缺口；幂等。"""

    raw_answer: str = Field(min_length=1, max_length=20000)
    idempotency_key: str = Field(min_length=8, max_length=64, pattern=r"^[a-z0-9_-]+$")


class TcaInterviewReportOut(BaseModel):
    """四维面试报告（§8.4）：不直接改个人五维等级。"""

    report_id: str
    session_id: str
    knowledge_ids: list[str] = Field(default_factory=list)
    dimension_scores: dict = Field(default_factory=dict)
    notes: str = ""
    todos: list[dict] = Field(default_factory=list)
    created_at: datetime


class TcaArchiveAnswerItem(BaseModel):
    """归档记录条目（Phase 6）：来源角色 + 原始 Markdown。"""

    source: Literal["user", "ai", "user_followup"]
    content: str = Field(min_length=1, max_length=100000)


class TcaArchiveAnswerIn(BaseModel):
    """分批上传归档（Phase 6）：去重追加，同一内容重复提交不重复归档。"""

    items: list[TcaArchiveAnswerItem] = Field(min_length=1, max_length=50)


class TcaArchiveAnswerOut(BaseModel):
    """归档结果：新增的 archive_id 与跳过的重复项。"""

    question_id: str
    archived: list[str] = Field(default_factory=list)
    duplicates: list[str] = Field(default_factory=list)
    total: int = 0


# —— AI-COLLAB（Phase 7）——


class TcaCollabCreate(BaseModel):
    """创建 AI-COLLAB 会话（§15 Phase 7）：必须挂真实项目。"""

    project_id: str = Field(min_length=1, max_length=64)
    topic: str = Field(default="", max_length=255)


class TcaCollabTaskCreate(BaseModel):
    """登记任务：task_type 必须是五种任务之一，输入材料不能为空。"""

    task_type: str = Field(min_length=1, max_length=32)
    input_markdown: str = Field(min_length=1, max_length=20_000)


class TcaCollabTaskOut(BaseModel):
    task_id: str
    collab_id: str
    task_type: str
    input_markdown: str
    output_markdown: str
    evidence_refs: list[str] = Field(default_factory=list)
    status: str  # pending | generated | confirmed
    error: str
    created_at: str = ""
    updated_at: str = ""


class TcaCollabOut(BaseModel):
    collab_id: str
    project_id: str
    topic: str
    status: str  # open | done
    contribution_statement: str
    created_at: str = ""
    updated_at: str = ""


# ---------- Phase 7：Obsidian 同步（可选集成） ----------

class TcaObsidianSyncIn(BaseModel):
    markdown: str = Field(min_length=1)
    filename: str = Field(min_length=1, max_length=120)


class TcaObsidianSyncOut(BaseModel):
    status: str  # synced | not_configured | failed
    path: str = ""
    deduplicated: bool = False
    error: str = ""
