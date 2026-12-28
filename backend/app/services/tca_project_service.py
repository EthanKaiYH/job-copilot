"""TCA 项目元数据 Service（Phase 1 骨架）。

只负责项目创建 / 查询的确定性逻辑；扫描与评估逻辑在 Phase 2 起增量加入。
归属解析沿用 conversations / interviews 的模式：get_owner_key（管理员返回
哨兵 `*`，其余返回中间件解析出的身份），写入时用 storage_owner_key 归一。
"""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.ownership import ADMIN_OWNER, storage_owner_key
from app.repositories import TcaProjectRepository
from app.schemas.tca import TcaProjectCreate, TcaProjectOut


def _generate_project_id() -> str:
    return uuid.uuid4().hex[:12]


def _to_out(entity) -> TcaProjectOut:
    return TcaProjectOut(
        id=entity.id,
        project_id=entity.project_id,
        name=entity.name,
        slug=entity.slug,
        source_type=entity.source_type,
        source_file_name=entity.source_file_name,
        branch=entity.branch,
        commit=entity.commit,
        snapshot_hash=entity.snapshot_hash,
        scan_scope=entity.scan_scope,
        scan_status=entity.scan_status,
        tca_version=entity.tca_version,
        created_at=entity.created_at,
        updated_at=entity.updated_at,
    )


def create_tca_project(session: Session, data: TcaProjectCreate, owner_key: str) -> TcaProjectOut:
    entity = TcaProjectRepository.create(
        session,
        project_id=_generate_project_id(),
        owner_key=storage_owner_key(owner_key),
        name=data.name,
        slug=data.slug,
        source_type=data.source_type,
        scan_status="pending",
    )
    return _to_out(entity)


def list_tca_projects(session: Session, owner_key: str, *, limit: int = 50) -> list[TcaProjectOut]:
    if owner_key == ADMIN_OWNER:
        entities = TcaProjectRepository.list_by_owner(session, ADMIN_OWNER, admin=True, limit=limit)
    else:
        entities = TcaProjectRepository.list_by_owner(session, owner_key, admin=False, limit=limit)
    return [_to_out(entity) for entity in entities]


def get_tca_project(session: Session, project_id: str, owner_key: str) -> TcaProjectOut | None:
    entity = TcaProjectRepository.get_by_project_id(session, project_id)
    if entity is None:
        return None
    if owner_key != ADMIN_OWNER and entity.owner_key != owner_key:
        return None  # 越权一律视为不存在
    return _to_out(entity)


def get_tca_project_entity(session: Session, project_id: str, owner_key: str):
    """同 get_tca_project，但返回 ORM 实体（扫描等需要写库的服务用）。"""
    entity = TcaProjectRepository.get_by_project_id(session, project_id)
    if entity is None:
        return None
    if owner_key != ADMIN_OWNER and entity.owner_key != owner_key:
        return None  # 越权一律视为不存在
    return entity


# 项目删除时一并清理的 TCA 表。
# 验收报告 TCA-BUG-05：只有 8 张表有直接 project_id 列，其余表必须按
# 外键子查询定位（否则 DELETE ... WHERE project_id 直接 500）。
# 子表先删（依赖父表主键定位），父表后删，最后删项目本身。
_DIRECT_PROJECT_TABLES = (
    "tca_collab_sessions",
    "tca_interview_reports",
    "tca_training_plans",
    "tca_questions",
    "tca_assessment_sessions",
    "tca_knowledge_points",
    "tca_evidence",
    "tca_scan_snapshots",
)

# (子表, 子表外键列, 父表, 父表主键列)
_SUBQUERY_TABLES = (
    ("tca_collab_tasks", "collab_id", "tca_collab_sessions", "collab_id"),
    ("tca_answer_archives", "question_id", "tca_questions", "question_id"),
    ("tca_teaching_events", "session_id", "tca_assessment_sessions", "session_id"),
    ("tca_level_history", "knowledge_id", "tca_knowledge_points", "knowledge_id"),
    ("tca_competency_records", "knowledge_id", "tca_knowledge_points", "knowledge_id"),
    ("tca_dimension_evidence", "session_id", "tca_assessment_sessions", "session_id"),
    ("tca_help_events", "session_id", "tca_assessment_sessions", "session_id"),
    ("tca_question_attempts", "session_id", "tca_assessment_sessions", "session_id"),
)


def delete_tca_project(session: Session, project_id: str, owner_key: str) -> bool:
    """删除项目及其全部 TCA 关联数据（验收报告 P1-9 / TCA-BUG-05）。

    越权一律视为不存在（返回 False），不泄露存在性。
    """
    entity = get_tca_project_entity(session, project_id, owner_key)
    if entity is None:
        return False
    # 子表：DELETE FROM sub WHERE fk IN (SELECT pk FROM parent WHERE project_id=:pid)
    for sub, fk, parent, pk in _SUBQUERY_TABLES:
        session.execute(
            text(
                f"DELETE FROM {sub} WHERE {fk} IN "
                f"(SELECT {pk} FROM {parent} WHERE project_id = :pid)"
            ),
            {"pid": project_id},
        )
    # 父表：直接 project_id
    for table in _DIRECT_PROJECT_TABLES:
        session.execute(
            text(f"DELETE FROM {table} WHERE project_id = :pid"), {"pid": project_id}
        )
    session.execute(
        text("DELETE FROM tca_projects WHERE project_id = :pid"), {"pid": project_id}
    )
    session.commit()
    return True
