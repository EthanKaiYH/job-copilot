"""TCA（Technical Competency Auditor）API 路由。

Phase 1：项目元数据端点；Phase 2：扫描 / 证据 / 知识点端点。
权限沿用 interviews 的 get_owner_key + storage_owner_key 模式。
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app.core.deps import get_db
from app.core.response import ok
from app.core.ownership import get_owner_key
from app.schemas.tca import (
    TcaAnswerIn,
    TcaArchiveAnswerIn,
    TcaCollabCreate,
    TcaCollabTaskCreate,
    TcaEvidenceOut,
    TcaHintIn,
    TcaInterviewAnswerIn,
    TcaInterviewStartIn,
    TcaKnowledgePointOut,
    TcaKnowledgePointUpdate,
    TcaObsidianSyncIn,
    TcaObsidianSyncOut,
    TcaPlanStepOut,
    TcaProjectCreate,
    TcaRetestCreate,
    TcaRetestFromTrainIn,
    TcaSessionCreate,
    TcaTeachIn,
    TcaTrainStartIn,
)
from app.services import (
    tca_archive_service,
    tca_assess_service,
    tca_collab_service,
    tca_export_service,
    tca_interview_service,
    tca_ledger_service,
    tca_obsidian_service,
    tca_project_service,
    tca_retest_service,
    tca_scan_service,
    tca_training_service,
)

router = APIRouter(prefix="/api/v1/tca", tags=["TCA"])


@router.post("/projects")
async def create_project(
    data: TcaProjectCreate,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    project = tca_project_service.create_tca_project(session, data, owner_key)
    session.commit()
    return ok(project)


@router.get("/projects")
async def list_projects(
    limit: int = Query(50, ge=1, le=200),
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    return ok({"items": tca_project_service.list_tca_projects(session, owner_key, limit=limit)})


@router.get("/projects/{project_id}")
async def get_project(
    project_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    project = tca_project_service.get_tca_project(session, project_id, owner_key)
    if project is None:
        raise HTTPException(status_code=404, detail="TCA project not found")
    return ok(project)


@router.post("/projects/{project_id}/delete")
async def delete_project(
    project_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """删除项目及其全部 TCA 关联数据（验收报告 P1-9：前端 remove 调用的路由）。"""
    deleted = tca_project_service.delete_tca_project(session, project_id, owner_key)
    if not deleted:
        raise HTTPException(status_code=404, detail="TCA project not found")
    return ok({"deleted": True, "project_id": project_id})


def _load_project(session: Session, project_id: str, owner_key: str):
    project = tca_project_service.get_tca_project_entity(session, project_id, owner_key)
    if project is None:
        raise HTTPException(status_code=404, detail="TCA project not found")
    return project


@router.post("/projects/{project_id}/scans")
async def create_scan(
    project_id: str,
    file: UploadFile = File(...),
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """上传项目 ZIP 并执行扫描（§7.2 安全解压 → §7.3 清点 → §7.4 知识点候选）。"""
    project = _load_project(session, project_id, owner_key)
    filename = file.filename or "project.zip"
    if not filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="只接受 .zip 项目包")
    zip_bytes = await file.read()
    scan = tca_scan_service.run_project_scan(session, project, zip_bytes, owner_key)
    session.commit()
    return ok(tca_scan_service.get_scan_detail(session, scan))


@router.get("/scans/{scan_id}")
async def get_scan(
    scan_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    from app.repositories import TcaScanSnapshotRepository

    scan = TcaScanSnapshotRepository.get_by_scan_id(session, scan_id)
    if scan is None or (owner_key != "*" and scan.owner_key != owner_key):
        raise HTTPException(status_code=404, detail="TCA scan not found")
    return ok(tca_scan_service.get_scan_detail(session, scan))


@router.get("/projects/{project_id}/knowledge")
async def list_knowledge(
    project_id: str,
    review_status: str | None = Query(default=None),
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    project = _load_project(session, project_id, owner_key)
    rows = tca_scan_service.list_knowledge_points(
        session, project, owner_key, review_status=review_status
    )
    return ok({"items": [_kp_out(row) for row in rows]})


@router.patch("/knowledge/{knowledge_id}")
async def update_knowledge(
    knowledge_id: str,
    data: TcaKnowledgePointUpdate,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    from app.repositories import TcaKnowledgePointRepository

    entity = TcaKnowledgePointRepository.get_by_knowledge_id(session, knowledge_id)
    if entity is None or (owner_key != "*" and entity.owner_key != owner_key):
        raise HTTPException(status_code=404, detail="TCA knowledge point not found")
    updates = data.model_dump(exclude_unset=True)
    try:
        entity = tca_scan_service.update_knowledge_point(session, entity, updates)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    session.commit()
    return ok(_kp_out(entity))


@router.get("/evidence/{evidence_id}")
async def get_evidence(
    evidence_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    entity = tca_scan_service.get_evidence(session, evidence_id, owner_key)
    if entity is None:
        raise HTTPException(status_code=404, detail="TCA evidence not found")
    return ok(TcaEvidenceOut(
        evidence_id=entity.evidence_id,
        project_id=entity.project_id,
        scan_id=entity.scan_id,
        file_path=entity.file_path,
        symbol=entity.symbol,
        line_start=entity.line_start,
        line_end=entity.line_end,
        evidence_type=entity.evidence_type,
        category=entity.category,
        fact_status=entity.fact_status,
    ))


def _kp_out(entity) -> TcaKnowledgePointOut:
    import json

    def _loads(value: str, default):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return default

    return TcaKnowledgePointOut(
        knowledge_id=entity.knowledge_id,
        project_id=entity.project_id,
        scan_id=entity.scan_id,
        domain=entity.domain,
        topic_slug=entity.topic_slug,
        title=entity.title,
        importance=entity.importance,
        interview_relevance=entity.interview_relevance,
        project_usage=entity.project_usage,
        concepts_to_assess=_loads(entity.concepts_to_assess, []),
        source_evidence_ids=_loads(entity.source_evidence_ids, []),
        implementation_status=entity.implementation_status,
        verification_status=entity.verification_status,
        personal_level=entity.personal_level,
        review_status=entity.review_status,
    )


# —— Phase 3：ASSESS 会话（§11.2）——


@router.post("/sessions")
async def create_session(
    data: TcaSessionCreate,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """创建 ASSESS 会话并准备第一题（§8.1）。只接受已确认 KP。"""
    project = _load_project(session, data.project_id, owner_key)
    try:
        sess = tca_assess_service.create_session(
            session,
            project,
            data.knowledge_ids,
            owner_key,
            conditions=data.conditions,
            allowed_materials=data.allowed_materials,
            use_history=data.use_history,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    session.commit()
    return ok(tca_assess_service.get_session_detail(session, sess.session_id, owner_key))


@router.get("/sessions")
async def list_sessions(
    limit: int = Query(50, ge=1, le=200),
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    from app.repositories import TcaAssessmentSessionRepository

    rows = TcaAssessmentSessionRepository.list_by_owner(session, owner_key, limit=limit)
    return ok(
        [
            tca_assess_service.get_session_detail(session, row.session_id, owner_key)
            for row in rows
        ]
    )


@router.get("/sessions/{session_id}")
async def get_session(
    session_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """会话详情：当前题面不含 rubric（§12.3 白名单）。"""
    detail = tca_assess_service.get_session_detail(session, session_id, owner_key)
    if detail is None:
        raise HTTPException(status_code=404, detail="TCA session not found")
    return ok(detail)


@router.post("/sessions/{session_id}/answers")
async def submit_answer(
    session_id: str,
    data: TcaAnswerIn,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """提交当前题答案：幂等落库，H 级别由服务器计算（§10.4 / §11.4）。"""
    try:
        result = tca_assess_service.submit_answer(
            session,
            session_id,
            owner_key,
            raw_answer=data.raw_answer,
            idempotency_key=data.idempotency_key,
            materials_consulted=data.materials_consulted,
            exposure_declaration=data.exposure_declaration,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session.commit()
    return ok(result)


@router.post("/sessions/{session_id}/answers/{attempt_id}/retry")
async def retry_answer_evaluation(
    session_id: str,
    attempt_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """评估失败后对同一 attempt 重试（§10.6：不重复落库，不记 0 分）。"""
    try:
        result = tca_assess_service.retry_evaluation(session, session_id, owner_key, attempt_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session.commit()
    return ok(result)


@router.post("/sessions/{session_id}/hints")
async def request_hint(
    session_id: str,
    data: TcaHintIn,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """请求 H2/H3 提示并记录（§8.6）。"""
    try:
        result = tca_assess_service.request_hint(session, session_id, owner_key, data.level)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ok(result)


@router.post("/sessions/{session_id}/clarify")
async def clarify_question(
    session_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """澄清当前题并记录 H1（§8.6）。"""
    try:
        result = tca_assess_service.clarify(session, session_id, owner_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ok(result)


@router.post("/sessions/{session_id}/reference")
async def view_reference(
    session_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """查看参考要点：记录 H4 与答案暴露（§12.3）。"""
    try:
        result = tca_assess_service.view_reference(session, session_id, owner_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ok(result)


@router.post("/sessions/{session_id}/pause")
async def pause_session(
    session_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    try:
        result = tca_assess_service.pause(session, session_id, owner_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session.commit()
    return ok(result)


@router.post("/sessions/{session_id}/resume")
async def resume_session(
    session_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    try:
        result = tca_assess_service.resume(session, session_id, owner_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session.commit()
    return ok(result)


@router.post("/sessions/{session_id}/finish")
async def finish_session(
    session_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """结束会话并生成报告（§4.12）；账本变更建议待用户确认。"""
    try:
        result = tca_assess_service.finish(session, session_id, owner_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session.commit()
    return ok(result)


# —— Phase 4：RETEST / 账本 / 导出（§9.3 / §10.5 / §11.3）——


@router.get("/retest/{session_id}")
async def retest_detail(
    session_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """RETEST 会话详情：当前变式题面（不含 rubric）+ variant_of + 原题暴露摘要。"""
    detail = tca_retest_service.retest_detail(session, session_id, owner_key)
    if detail is None:
        raise HTTPException(status_code=404, detail="RETEST session not found")
    return ok(detail)


@router.post("/retest")
async def create_retest(
    data: TcaRetestCreate,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """基于既有 ASSESS 会话创建 RETEST：只复测已确认 KP；已暴露题必须变式（§9.3）。"""
    from app.repositories import TcaAssessmentSessionRepository

    prior = TcaAssessmentSessionRepository.get_by_session_id(session, data.prior_session_id)
    if prior is None or (owner_key != "*" and prior.owner_key != owner_key):
        raise HTTPException(status_code=404, detail="prior session not found")
    if prior.mode != "ASSESS":
        raise HTTPException(status_code=400, detail="RETEST 只能基于 ASSESS 会话")
    try:
        sess = tca_retest_service.create_retest(
            session,
            prior,
            owner_key,
            knowledge_id=data.knowledge_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    session.commit()
    return ok(tca_retest_service.retest_detail(session, sess.session_id, owner_key))


@router.get("/ledger/project/{project_id}")
async def project_ledger_route(
    project_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """项目知识账本（§10.5）：KP + 证据 + 基线 + 待验证项。"""
    project = _load_project(session, project_id, owner_key)
    return ok(tca_ledger_service.project_ledger(session, project, owner_key))


@router.get("/ledger/personal")
async def personal_ledger_route(
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """个人能力账本（§10.5）：跨项目按 knowledge_id 分组的等级 / attempt / 暴露摘要。"""
    return ok(tca_ledger_service.personal_ledger(session, owner_key))


@router.get("/ledger/history/{knowledge_id}")
async def knowledge_history_route(
    knowledge_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """某知识点的等级变化历史（§10.5 只追加）；不存在或不属于 owner 时 404。"""
    history = tca_ledger_service.knowledge_history(session, owner_key, knowledge_id)
    if history is None:
        raise HTTPException(status_code=404, detail="knowledge point not found")
    return ok({"history": history})


@router.get("/ledger/export/{kind}")
async def export_route(
    kind: str,
    session_id: str | None = None,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """导出 Markdown（§10.5）：kind = project / personal / report；内容为临时视图。"""
    if kind == "project":
        if not session_id:
            raise HTTPException(status_code=400, detail="project export requires project_id")
        result = tca_export_service.export_project_ledger(session, session_id, owner_key)
    elif kind == "personal":
        result = tca_export_service.export_personal_ledger(session, owner_key)
    elif kind == "report":
        if not session_id:
            raise HTTPException(status_code=400, detail="report export requires session_id")
        result = tca_export_service.export_report(session, session_id, owner_key)
    else:
        raise HTTPException(status_code=400, detail="kind must be project / personal / report")
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return PlainTextResponse(result["markdown"])


@router.post("/sessions/{session_id}/ledger-confirm")
async def confirm_ledger(
    session_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """用户确认后更新个人能力账本（§8.2：账本历史只追加）。"""
    try:
        result = tca_assess_service.confirm_ledger(session, session_id, owner_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session.commit()
    return ok(result)


# —— Phase 5：TRAIN / INTERVIEW（§8.3 / §8.4）——


@router.post("/train")
async def create_train_session(
    data: TcaTrainStartIn,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """启动 TRAIN 会话（§8.3）：只接受已确认 KP。"""
    project = _load_project(session, data.project_id, owner_key)
    try:
        sess = tca_training_service.start_training(
            session,
            project,
            data.knowledge_ids,
            owner_key,
            conditions=data.conditions,
            allowed_materials=json.dumps(data.allowed_materials, ensure_ascii=False),
            use_history=data.use_history,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    session.commit()
    return ok(tca_training_service.get_training_state(session, sess.session_id, owner_key))


@router.get("/train/{session_id}")
async def train_session_state(
    session_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """TRAIN 会话状态：当前题面 + 作答进度（不含 rubric）。"""
    try:
        result = tca_training_service.get_training_state(session, session_id, owner_key)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ok(result)


@router.post("/train/{session_id}/teach")
async def teach(
    session_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """针对性讲解（§8.3）：只讲缺口，安排代码阅读与最小练习；TRAIN 不评级。

    knowledge_id 取会话中尚未讲解的第一个知识点（全部讲过则回到首个）。
    """
    try:
        sess = tca_training_service._owned_session(session, session_id, owner_key)
        knowledge_id = tca_training_service._next_knowledge_to_teach(session, sess)
        if knowledge_id is None:
            raise ValueError("当前会话没有可训练的知识点")
        result = tca_training_service.teach(session, sess, knowledge_id, owner_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    session.commit()
    return ok(result)


@router.post("/train/{session_id}/teach/{event_id}/seen")
async def teach_seen(
    session_id: str,
    event_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """标记讲解已查看（§8.3）：后续复述原题的证据会记 H4（§4.9）。"""
    try:
        result = tca_training_service.mark_teaching_seen(session, event_id, owner_key)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session.commit()
    return ok(result)


@router.post("/train/{session_id}/exercise")
async def exercise(
    session_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """把最近讲解的练习落成练习题（§8.3）：rubric 留 pending。"""
    try:
        sess = tca_training_service._owned_session(session, session_id, owner_key)
        result = tca_training_service.exercise(session, sess, owner_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session.commit()
    return ok(result)


@router.post("/train/{session_id}/answers")
async def train_answer(
    session_id: str,
    data: TcaTeachIn,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """TRAIN 作答（§8.3）：原文留痕、诊断留痕，等级不动。幂等。"""
    try:
        sess = tca_training_service._owned_session(session, session_id, owner_key)
        result = tca_training_service.submit_training_answer(
            session,
            sess,
            owner_key,
            raw_answer=data.raw_answer,
            idempotency_key=data.idempotency_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session.commit()
    return ok(result)


@router.post("/train/{session_id}/retest")
async def train_retest(
    session_id: str,
    data: TcaRetestFromTrainIn,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """TRAIN 侧变式复测（§8.3）：强制变式（must_vary=True），不依赖 ASSESS 会话。"""
    try:
        sess = tca_training_service._owned_session(session, session_id, owner_key)
        project = tca_project_service.get_tca_project_entity(session, sess.project_id, owner_key)
        if project is None:
            raise LookupError("项目不存在")
        result = tca_training_service.retest(
            session, project, data.knowledge_id, owner_key
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session.commit()
    if result is None:
        raise HTTPException(status_code=404, detail="复测会话不存在")
    return ok(result)


@router.post("/train/plan")
async def train_plan(
    project_id: str,
    knowledge_ids: list[str] = Query(min_length=1, max_length=10),
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """生成学习计划（§8.3）：teach → read → practice → retest。"""
    _load_project(session, project_id, owner_key)
    try:
        result = tca_training_service.generate_plan(
            session,
            owner_key,
            knowledge_ids=knowledge_ids,
            project_id=project_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    session.commit()
    return ok(result)


@router.get("/train/plans")
async def train_plans(
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """查询学习计划（owner_key 来自认证，前端不传）。"""
    rows = tca_training_service.list_plans(session, owner_key)
    return ok([TcaPlanStepOut(**item) for item in rows])


@router.post("/train/plans/{plan_id}/steps/{step_id}/done")
async def train_step_done(
    plan_id: str,
    step_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """标记学习计划步骤完成（§8.3）。"""
    try:
        result = tca_training_service.mark_step_done(session, plan_id, step_id, owner_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    session.commit()
    return ok(result)


@router.post("/interview")
async def create_interview_session(
    data: TcaInterviewStartIn,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """启动 INTERVIEW 压力面（§8.4）：只接受已确认 KP。"""
    project = _load_project(session, data.project_id, owner_key)
    try:
        sess = tca_interview_service.start_interview(
            session,
            project,
            data.knowledge_ids,
            owner_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    session.commit()
    return ok(tca_interview_service.get_interview_state(session, sess.session_id, owner_key))


@router.get("/interview/{session_id}")
async def interview_state(
    session_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """INTERVIEW 会话状态：当前无提示题面 + 作答进度。"""
    try:
        result = tca_interview_service.get_interview_state(session, session_id, owner_key)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ok(result)


@router.post("/interview/{session_id}/answers")
async def interview_answer(
    session_id: str,
    data: TcaInterviewAnswerIn,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """压力面作答（§8.4）：「不知道」如实记缺口并推进；幂等。"""
    try:
        sess = tca_interview_service._owned_session(session, session_id, owner_key)
        result = tca_interview_service.submit_answer(
            session,
            sess,
            owner_key,
            raw_answer=data.raw_answer,
            idempotency_key=data.idempotency_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session.commit()
    return ok(result)


@router.post("/interview/{session_id}/finish")
async def interview_finish(
    session_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """结束压力面并生成四维报告（§8.4）：不直接改个人五维等级。"""
    try:
        result = tca_interview_service.finish_interview(session, session_id, owner_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    session.commit()
    return ok(result)


# —— 作答/讲解归档（Phase 6）——


@router.get("/archive/pending")
async def archive_pending_pool(
    project_id: str | None = Query(default=None),
    limit: int = Query(50, ge=1, le=200),
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """待答题池（Phase 6）：未作答题目，保持 pending_answer，按完整 question_id 恢复。"""
    return ok(tca_archive_service.pending_pool(session, owner_key, project_id, limit=limit))


@router.get("/archive/question/{question_id}")
async def archive_restore_question(
    question_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """按完整 question_id 恢复题面；题面与参考答案分开返回。"""
    try:
        return ok(tca_archive_service.restore_question(session, question_id, owner_key))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/archive/question/{question_id}/answers")
async def archive_answers(
    question_id: str,
    data: TcaArchiveAnswerIn,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """分批上传归档（Phase 6）：按来源角色归档原始 Markdown，去重追加不覆盖。"""
    try:
        result = tca_archive_service.archive_answers(
            session, question_id, owner_key, [item.model_dump() for item in data.items]
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ok(result)


@router.get("/archive/question/{question_id}/answers")
async def list_archived_answers(
    question_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """某题的归档记录（用户/AI/补问按来源与原文保留）。"""
    try:
        return ok(tca_archive_service.list_archives(session, question_id, owner_key))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/archive/teaching-note/{event_id}")
async def archive_teaching_note(
    event_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """讲解笔记（teaching-note-v2）：与 attempt/exposure 关联的 Markdown。"""
    try:
        markdown = tca_archive_service.teaching_note(session, event_id, owner_key)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ok({"markdown": markdown})


# —— AI-COLLAB（Phase 7）——


@router.post("/collab")
async def create_collab(
    data: TcaCollabCreate,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """创建 AI-COLLAB 会话（§15 Phase 7）：必须挂真实项目。"""
    try:
        # 验收报告 TCA-BUG-04：创建后必须 commit，否则下一请求 404
        result = tca_collab_service.create_collab(
            session, data.project_id, owner_key, data.topic
        )
        session.commit()
        return ok(result)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/collab")
async def list_collab(
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """当前用户的 AI-COLLAB 会话列表。"""
    return ok(tca_collab_service.list_collabs(session, owner_key))


@router.post("/collab/{collab_id}/tasks")
async def add_collab_task(
    collab_id: str,
    data: TcaCollabTaskCreate,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """登记任务并 LLM 辅助生成；LLM 失败保留输入、标记 pending 待重试。"""
    try:
        return ok(tca_collab_service.add_task(
            session, collab_id, owner_key, data.task_type, data.input_markdown
        ))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/collab/{collab_id}/tasks")
async def list_collab_tasks(
    collab_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    try:
        return ok(tca_collab_service.list_tasks(session, collab_id, owner_key))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/collab/tasks/{task_id}/confirm")
async def confirm_collab_task(
    task_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """人工核对任务：只有 generated 状态可核对（§15 Phase 7）。"""
    try:
        return ok(tca_collab_service.confirm_task(session, task_id, owner_key))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/collab/tasks/{task_id}/retry")
async def retry_collab_task(
    task_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """重试生成（LLM 失败恢复）：保留既有输入，重新调用 LLM。"""
    try:
        return ok(tca_collab_service.retry_task(session, task_id, owner_key))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/collab/{collab_id}/finalize")
async def finalize_collab(
    collab_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """汇总人工核对过的任务生成最终贡献说明（§15 Phase 7）。"""
    try:
        return ok(tca_collab_service.finalize_contribution(session, collab_id, owner_key))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/collab/{collab_id}/export", response_class=PlainTextResponse)
async def export_collab(
    collab_id: str,
    session: Session = Depends(get_db),
    owner_key: str = Depends(get_owner_key),
):
    """导出最终贡献说明 Markdown（未配置 Obsidian 同步时的替代交付，§15 Phase 7）。"""
    try:
        collab = tca_collab_service.finalize_contribution(session, collab_id, owner_key)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PlainTextResponse(collab["contribution_statement"])


# ---------- Phase 7：Obsidian 同步（可选集成，默认关闭） ----------

@router.post("/obsidian/sync")
async def obsidian_sync(
    payload: TcaObsidianSyncIn,
    owner_key: str = Depends(get_owner_key),
):
    """把 Markdown 同步到 Obsidian vault（仅本机部署且用户显式配置并开启时）。

    未配置/未开启返回 not_configured（不写文件、不虚报）；云端部署请用各导出端点下载。
    """
    result = tca_obsidian_service.sync_note(payload.markdown, payload.filename)
    return ok(TcaObsidianSyncOut(
        status=result.get("status", "failed"),
        path=result.get("path", ""),
        deduplicated=bool(result.get("deduplicated", False)),
        error=result.get("error", ""),
    ))


@router.get("/obsidian/status")
async def obsidian_status(owner_key: str = Depends(get_owner_key)):
    """只读检查 vault 配置状态（不写任何文件）。"""
    check = tca_obsidian_service.read_only_check()
    return ok(TcaObsidianSyncOut(
        status="synced" if check.get("writable") else "not_configured",
        path=check.get("vault", ""),
        error=check.get("reason", ""),
    ))
