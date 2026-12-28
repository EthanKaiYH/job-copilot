"""TCA 账本读取服务（计划 §10.5 / §11.3）。

- Project Ledger：数据库记录项目 KP、实现证据、验证证据、基线、风险与待验证项；
- Personal Ledger：数据库记录用户跨项目能力等级、attempt、H 级别、曝光、
  置信度、复测日期与薄弱项；
- 权威数据按 owner_key 存储；Markdown 导出由 tca_export_service 生成，
  不写进仓库或公共目录（§10.5）。
"""

from __future__ import annotations

import json

from sqlalchemy.orm import Session

from app.repositories import (
    TcaCompetencyRecordRepository,
    TcaEvidenceRepository,
    TcaKnowledgePointRepository,
    TcaLevelHistoryRepository,
    TcaProject,
    TcaQuestionAttemptRepository,
    TcaQuestionRepository,
)


def _loads(value: str, default):
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return default


def project_ledger(session: Session, project: TcaProject, owner_key: str) -> dict:
    """项目知识账本（§10.5）：KP + 实现/验证状态 + 证据 + 基线。"""
    from app.repositories import TcaScanSnapshotRepository

    snapshots = TcaScanSnapshotRepository.list_by_project(session, project.project_id, owner_key)
    kps = TcaKnowledgePointRepository.list_by_project(session, project.project_id, owner_key)
    # 验收报告 TCA-BUG-11：账本只展示基线（最新）扫描的证据；同一 ZIP 复扫时
    # 旧扫描的证据不重复计入（否则两次扫描 27+27=54 条）。
    baseline_scan_id = snapshots[0].scan_id if snapshots else ""
    evidence = TcaEvidenceRepository.list_by_project(
        session, project.project_id, owner_key, limit=10000
    )
    if baseline_scan_id:
        evidence = [e for e in evidence if e.scan_id == baseline_scan_id]
    return {
        "project_id": project.project_id,
        "name": project.name,
        "slug": project.slug,
        "source_type": project.source_type,
        "scan_baseline": snapshots[0].scan_id if snapshots else "",
        "scan_count": len(snapshots),
        "knowledge_points": [
            {
                "knowledge_id": k.knowledge_id,
                "title": k.title,
                "domain": k.domain,
                "importance": k.importance,
                "implementation_status": k.implementation_status,
                "verification_status": k.verification_status,
                "personal_level": k.personal_level,
                "review_status": k.review_status,
                "source_evidence_ids": _loads(k.source_evidence_ids, []),
                "concepts_to_assess": _loads(k.concepts_to_assess, []),
            }
            for k in kps
        ],
        "evidence": [
            {
                "evidence_id": e.evidence_id,
                "file_path": e.file_path,
                "symbol": e.symbol,
                "line_start": e.line_start,
                "line_end": e.line_end,
                "evidence_type": e.evidence_type,
                "fact_status": e.fact_status,
            }
            for e in evidence
        ],
        "pending_verification": [
            {
                "knowledge_id": k.knowledge_id,
                "title": k.title,
                "reason": "验证状态为 pending：测试文件存在不代表执行通过（§4.3）",
            }
            for k in kps
            if k.verification_status == "pending"
        ],
    }


def personal_ledger(session: Session, owner_key: str) -> dict:
    """个人能力账本（§10.5）：跨项目按 knowledge_id 分组。

    同名 KP 在不同项目下是不同 knowledge_id（项目限定），项目实现证据不跨项目继承；
    跨项目同名 KP 不会自动 VERIFIED（§10.1 / Phase 4 验收）。
    """
    records = TcaCompetencyRecordRepository.list_by_owner(session, owner_key)
    grouped: dict[str, dict] = {}
    for rec in records:
        item = grouped.setdefault(
            rec.knowledge_id,
            {
                "knowledge_id": rec.knowledge_id,
                "current_level": rec.current_level,
                "confidence": rec.confidence,
                "updated_at": rec.updated_at,
                "projects": [],
            },
        )
        kp = TcaKnowledgePointRepository.get_by_knowledge_id(session, rec.knowledge_id)
        if kp is not None and kp.project_id not in item["projects"]:
            item["projects"].append(kp.project_id)

    # 关联 attempt 统计：H 级别分布与答案暴露（§10.5）
    attempt_stats: dict[str, dict] = {}
    for kid in grouped:
        stats = {"attempts": 0, "help_levels": {}, "exposure": {"yes": 0, "no": 0, "unknown": 0}}
        for q in TcaQuestionRepository.list_by_knowledge(session, kid, limit=50):
            for a in TcaQuestionAttemptRepository.list_by_question(session, q.question_id, limit=50):
                stats["attempts"] += 1
                stats["help_levels"][a.help_level] = stats["help_levels"].get(a.help_level, 0) + 1
                stats["exposure"][a.answer_exposure] = stats["exposure"].get(
                    a.answer_exposure, 0
                ) + 1
        attempt_stats[kid] = stats

    items = []
    for kid, item in grouped.items():
        stats = attempt_stats.get(kid, {})
        history = TcaLevelHistoryRepository.list_by_owner_and_kp(session, owner_key, kid)
        item["attempt_stats"] = stats
        item["level_history_count"] = len(history)
        item["latest_change"] = {
            "level_from": history[-1].level_from,
            "level_to": history[-1].level_to,
            "changed_at": history[-1].changed_at,
        } if history else None
        item["weaknesses"] = _weaknesses(session, kid)
        items.append(item)
    return {
        "owner_key": owner_key,
        "knowledge_points": items,
        "summary": {
            "total": len(items),
            "levels": {
                level: sum(1 for i in items if i["current_level"] == level)
                for level in ("L0", "L1", "L2", "L3", "L4")
            },
        },
    }


def _weaknesses(session: Session, knowledge_id: str) -> list[str]:
    """薄弱项：最近一次评估的缺口（只作展示，不自动改等级）。"""
    gaps: list[str] = []
    for q in TcaQuestionRepository.list_by_knowledge(session, knowledge_id, limit=10):
        for a in TcaQuestionAttemptRepository.list_by_question(session, q.question_id, limit=3):
            evaluation = _loads(a.evaluation, {})
            for gap in evaluation.get("gaps", []):
                if gap and gap not in gaps:
                    gaps.append(str(gap)[:300])
    return gaps[:5]


def knowledge_history(
    session: Session, owner_key: str, knowledge_id: str
) -> list[dict] | None:
    """某 KP 的等级变化历史；不存在或不属于该 owner 时返回 None（§11.4 不泄露存在性）。"""
    kp = TcaKnowledgePointRepository.get_by_knowledge_id(session, knowledge_id)
    if kp is None or (owner_key != "*" and kp.owner_key != owner_key):
        return None
    return [
        {
            "history_id": r.history_id,
            "knowledge_id": r.knowledge_id,
            "level_from": r.level_from,
            "level_to": r.level_to,
            "reason": r.reason,
            "attempt_refs": _loads(r.attempt_refs, []),
            "changed_at": r.changed_at,
        }
        for r in TcaLevelHistoryRepository.list_by_owner_and_kp(session, owner_key, knowledge_id)
    ]
