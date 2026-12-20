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


# 项目删除时一并清理的 TCA 表（按依赖顺序；评估链路的表以字符串
# project_id 关联，不设外键，删项目后必须清理避免孤儿数据）。
_DELETE_TABLES = (
    "tca_collab_tasks",
    "tca_collab_sessions",
    "tca_answer_archives",
    "tca_interview_reports",
    "tca_training_plans",
    "tca_teaching_events",
    "tca_level_history",
    "tca_competency_records",
    "tca_dimension_evidence",
    "tca_help_events",
    "tca_question_attempts",
    "tca_questions",
    "tca_assessment_sessions",
    "tca_knowledge_points",
    "tca_evidence",
    "tca_scan_snapshots",
)


def delete_tca_project(session: Session, project_id: str, owner_key: str) -> bool:
    """删除项目及其全部 TCA 关联数据（验收报告 P1-9）。

    越权一律视为不存在（返回 False），不泄露存在性。
    """
    entity = get_tca_project_entity(session, project_id, owner_key)
    if entity is None:
        return False
    for table in _DELETE_TABLES:
        session.execute(
            text(f"DELETE FROM {table} WHERE project_id = :pid"), {"pid": project_id}
        )
    session.execute(
        text("DELETE FROM tca_projects WHERE project_id = :pid"), {"pid": project_id}
    )
    session.commit()
    return True
