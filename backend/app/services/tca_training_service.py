"""TCA TRAIN 训练服务（计划 §8.3 / §5.1）。

纪律：
- 根据具体缺口解释原理、引用已确认源码、安排代码阅读与最小练习；
- 学习材料显示时记录 exposure（H4）：讲解被用户看到即写入；
- 学习结束必须以新变式复测（create_retest_for_knowledge）；
- TRAIN 本身不自动升级个人等级：作答只留证据，等级变更只走
  ASSESS/RETEST 的确定性策略或账本确认。
"""

from __future__ import annotations

import json
import logging
import uuid

from sqlalchemy.orm import Session

from app.core.config import settings
from app.prompts import tca_training
from app.repositories import (
    TcaAssessmentSession,
    TcaAssessmentSessionRepository,
    TcaEvidenceRepository,
    TcaHelpEventRepository,
    TcaKnowledgePoint,
    TcaKnowledgePointRepository,
    TcaProject,
    TcaQuestion,
    TcaQuestionAttemptRepository,
    TcaQuestionRepository,
    TcaTeachingEvent,
    TcaTeachingEventRepository,
    TcaTrainingPlan,
    TcaTrainingPlanRepository,
)

logger = logging.getLogger(__name__)

TRAIN_SESSION_CREATED = "train_created"
TRAIN_QUESTION_READY = "train_question_ready"
TRAIN_ANSWER_SAVED = "train_answer_saved"
TRAIN_PLAN_READY = "plan_ready"
TRAIN_DONE = "train_done"

PLAN_ACTIVE = "active"
PLAN_DONE = "done"


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _now():
    from app.repositories.tca_repository import _utcnow

    return _utcnow()


def _loads(value: str, default):
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return default


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _owned_session(session: Session, session_id: str, owner_key: str) -> TcaAssessmentSession:
    sess = TcaAssessmentSessionRepository.get_by_session_id(session, session_id)
    if sess is None or (owner_key != "*" and sess.owner_key != owner_key):
        raise LookupError("会话不存在或不属于当前用户")
    if sess.mode != "TRAIN":
        raise ValueError("会话不是 TRAIN 会话")
    return sess


def _owned_kp(session: Session, knowledge_id: str, owner_key: str) -> TcaKnowledgePoint:
    kp = TcaKnowledgePointRepository.get_by_knowledge_id(session, knowledge_id)
    if kp is None or (owner_key != "*" and kp.owner_key != owner_key):
        raise ValueError(f"知识点不存在或不属于当前用户：{knowledge_id}")
    return kp


# ---------------------------------------------------------------------------
# 会话启动
# ---------------------------------------------------------------------------


def start_training(
    session: Session,
    project: TcaProject,
    knowledge_ids: list[str],
    owner_key: str,
    *,
    conditions: str = "closed",
    allowed_materials: str = "[]",
    use_history: bool = False,
) -> TcaAssessmentSession:
    """创建 TRAIN 会话（§8.3）：只接受已确认 KP。"""
    kps: list[TcaKnowledgePoint] = []
    for kid in knowledge_ids:
        kp = _owned_kp(session, kid, owner_key)
        if kp.review_status != "confirmed":
            raise ValueError(f"知识点未确认，不能训练：{kid}")
        if kp not in kps:
            kps.append(kp)
    if not kps:
        raise ValueError("没有可用的已确认知识点：请先完成扫描与确认")

    sess = TcaAssessmentSessionRepository.create(
        session,
        session_id=_new_id("sess"),
        project_id=project.project_id,
        owner_key=owner_key,
        mode="TRAIN",
        status=TRAIN_SESSION_CREATED,
        conditions=conditions,
        allowed_materials=allowed_materials,
        use_history=use_history,
        knowledge_ids=_dumps([kp.knowledge_id for kp in kps]),
        scan_baseline="",
        started_at=_now(),
    )
    session.commit()
    return sess


# ---------------------------------------------------------------------------
# 讲解（teach → 用户查看 → exposure H4）
# ---------------------------------------------------------------------------


def teach(
    session: Session,
    sess: TcaAssessmentSession,
    knowledge_id: str,
    owner_key: str,
) -> dict:
    """生成结构化讲解（§8.3）：讲解与评分分开，不产生掌握证据。

    讲解事件先以 seen=False 落库；用户实际查看后调用 mark_teaching_seen
    写入 exposure（H4）。
    """
    kp = _owned_kp(session, knowledge_id, owner_key)
    gaps = _gaps_digest(session, knowledge_id)
    # 证据表无 knowledge_id 列，经扫描快照关联（§7.4 证据 ↔ 知识点同源于 scan）
    evidence_rows = [
        {
            "file_path": e.file_path,
            "symbol": e.symbol,
            "line_start": e.line_start,
            "line_end": e.line_end,
        }
        for e in TcaEvidenceRepository.list_by_scan(session, kp.scan_id, limit=20)
    ]
    if not settings.tca_assess_enabled:
        raise RuntimeError("LLM 不可用，无法生成讲解")

    from app.core.llm_factory import build_chat_llm

    llm = build_chat_llm(
        settings.llm_small_model,
        temperature=tca_training.TRAIN_TEACH_TEMPERATURE,
        enable_thinking=False,
        max_tokens=tca_training.TRAIN_TEACH_MAX_TOKENS,
        timeout=settings.llm_request_timeout,
    )
    user_msg = tca_training.build_teach_prompt(
        project_name=sess.project_id,
        knowledge_title=kp.title,
        knowledge_id=kp.knowledge_id,
        gaps=gaps,
        evidence=evidence_rows,
    )
    parsed = tca_training.parse_teach_output(
        _chat(llm, tca_training.TEACH_SYSTEM_PROMPT, user_msg)
    )
    if parsed is None:
        raise RuntimeError("讲解生成失败（LLM 输出不合规）")

    event = TcaTeachingEventRepository.create(
        session,
        event_id=_new_id("teach"),
        session_id=sess.session_id,
        knowledge_id=kp.knowledge_id,
        owner_key=owner_key,
        content=_dumps(parsed),
        seen=False,
        exposure_recorded=False,
        attempt_refs="[]",
        created_at=_now(),
    )
    session.commit()
    return _teaching_out(event, parsed)


def mark_teaching_seen(
    session: Session, event_id: str, owner_key: str
) -> dict:
    """用户实际查看讲解后写入 exposure（H4，§4.9 / §8.3）。

    - teaching.seen=True；
    - 追加 TcaHelpEvent（kind=teaching_viewed, help_level=H4），
      使 _exposure_summary / 账本链路能查到该 KP 已按 H4 暴露。
    """
    event = TcaTeachingEventRepository.get_by_event_id(session, event_id)
    if event is None or (owner_key != "*" and event.owner_key != owner_key):
        raise LookupError("讲解事件不存在或不属于当前用户")
    if event.seen:
        return _teaching_out(event, _loads(event.content, {}))

    TcaTeachingEventRepository.update_fields(
        event, seen=True, seen_at=_now(), exposure_recorded=True
    )
    TcaHelpEventRepository.create(
        session,
        event_id=_new_id("hevt"),
        session_id=event.session_id,
        question_id="",
        help_level="H4",
        kind="teaching_viewed",
        content=f"teaching:{event.event_id}",
        material_refs="[]",
        recorded_at=_now(),
    )
    session.commit()
    return _teaching_out(event, _loads(event.content, {}))


# ---------------------------------------------------------------------------
# 练习（讲解中安排的代码阅读 + 最小练习）
# ---------------------------------------------------------------------------


def exercise(
    session: Session,
    sess: TcaAssessmentSession,
    owner_key: str,
) -> dict:
    """把最近一次讲解里安排的练习落成 TcaQuestion（type=exercise）。

    知识点取会话中最近讲解事件的 knowledge_id（讲解后会话暂无题目）。
    题面只含任务；参考要点（verify_hint）独立保存，不进入题面响应。
    """
    teachings = TcaTeachingEventRepository.list_by_session(session, sess.session_id)
    if not teachings:
        raise ValueError("该会话还没有讲解：请先调用 teach 生成讲解")
    latest = teachings[-1]
    knowledge_id = latest.knowledge_id
    kp = _owned_kp(session, knowledge_id, owner_key)
    parsed = _loads(latest.content, {})
    ex = parsed.get("exercise") or {}

    question = TcaQuestionRepository.create(
        session,
        question_id=_new_id("q"),
        session_id=sess.session_id,
        knowledge_id=kp.knowledge_id,
        project_id=sess.project_id,
        order_no=1,
        question_type="exercise",
        stem=str(ex.get("task") or "完成讲解中安排的最小练习"),
        conditions="closed",
        coverage="practice",
        rubric=_dumps(
            {
                "acceptable_points": [str(ex.get("verify_hint") or "练习完成")],
                "project_evidence": [],
                "key_mechanisms": [],
                "common_misconceptions": [],
                "verification_status": "pending",
                "verification_scope": "static",
            }
        ),
        rubric_status="pending",
        answered=False,
        created_at=_now(),
    )
    TcaAssessmentSessionRepository.update_fields(
        sess, status=TRAIN_QUESTION_READY, current_question_id=question.question_id
    )
    session.commit()
    return {
        "question_id": question.question_id,
        "title": str(ex.get("title") or "最小练习"),
        "stem": question.stem,
        "verify_hint": str(ex.get("verify_hint") or ""),
        "teaching_event_id": latest.event_id,
    }


def submit_training_answer(
    session: Session,
    sess: TcaAssessmentSession,
    owner_key: str,
    *,
    raw_answer: str,
    idempotency_key: str,
) -> dict:
    """保存练习作答（§10.4：原文留痕、幂等防重）。

    TRAIN 不评级：evaluation 只留诊断摘要，等级一律不动。
    """
    question = _current_question(session, sess)
    if question is None:
        raise ValueError("当前会话没有待答练习")
    existing = TcaQuestionAttemptRepository.get_by_idempotency_key(
        session, idempotency_key
    )
    if existing is not None:
        return _attempt_out(existing, duplicate_of=True)

    attempt = TcaQuestionAttemptRepository.create(
        session,
        attempt_id=_new_id("att"),
        question_id=question.question_id,
        session_id=sess.session_id,
        knowledge_id=question.knowledge_id,
        attempt_no=1,
        conditions=question.conditions,
        materials_consulted="[]",
        answer_exposure="no",
        exposure_source="",
        help_level="H0",
        raw_answer=raw_answer,
        revisions="[]",
        evaluation=_dumps({"gaps": [], "note": "TRAIN 练习作答，不评级"}),
        dimension_refs="[]",
        answered_at=_now(),
        idempotency_key=idempotency_key,
    )
    TcaQuestionRepository.update_fields(question, answered=True)
    TcaAssessmentSessionRepository.update_fields(sess, status=TRAIN_ANSWER_SAVED)
    session.commit()
    return _attempt_out(attempt)


# ---------------------------------------------------------------------------
# 变式复测（学习结束必须复测，§8.3）
# ---------------------------------------------------------------------------


def retest(
    session: Session,
    project: TcaProject,
    knowledge_id: str,
    owner_key: str,
) -> dict | None:
    """学习结束以新变式复测（§8.3）：委托 RETEST 服务。

    已暴露（看过讲解/答案）必须生成真正改变条件/故障/推导对象的变式。
    """
    from app.services import tca_retest_service

    sess = tca_retest_service.create_retest_for_knowledge(
        session, project, knowledge_id, owner_key
    )
    session.commit()
    # 返回变式详情（题面/variant_of/changed_aspect），前端直接渲染复测题
    return tca_retest_service.retest_detail(session, sess.session_id, owner_key)


# ---------------------------------------------------------------------------
# 学习计划（缺口诊断 → 步骤，§8.3）
# ---------------------------------------------------------------------------


def generate_plan(
    session: Session,
    owner_key: str,
    *,
    knowledge_ids: list[str] | None = None,
    project_id: str | None = None,
) -> dict:
    """LLM 把缺口整理成 teach→read→practice→retest 学习计划。"""
    if knowledge_ids is None:
        kps = [
            kp
            for kp in TcaKnowledgePointRepository.list_by_owner(session, owner_key, limit=50)
            if kp.review_status == "confirmed"
        ]
        knowledge_ids = [kp.knowledge_id for kp in kps]
    if not knowledge_ids:
        raise ValueError("没有可用的已确认知识点，无法生成学习计划")

    if not settings.tca_assess_enabled:
        raise RuntimeError("LLM 不可用，无法生成学习计划")

    gaps_digest = "\n".join(
        f"- {kid}: {_gaps_digest(session, kid) or '（暂无评估缺口记录）'}"
        for kid in knowledge_ids[:10]
    )

    from app.core.llm_factory import build_chat_llm

    llm = build_chat_llm(
        settings.llm_small_model,
        temperature=tca_training.TRAIN_PLAN_TEMPERATURE,
        enable_thinking=False,
        max_tokens=tca_training.TRAIN_PLAN_MAX_TOKENS,
        timeout=settings.llm_request_timeout,
    )
    parsed = tca_training.parse_plan_output(
        _chat(llm, tca_training.PLAN_SYSTEM_PROMPT, tca_training.build_plan_prompt(knowledge_gaps=gaps_digest))
    )
    if parsed is None:
        raise RuntimeError("学习计划生成失败（LLM 输出不合规）")

    plan = TcaTrainingPlanRepository.create(
        session,
        plan_id=_new_id("plan"),
        owner_key=owner_key,
        project_id=project_id or "",
        knowledge_ids=_dumps(knowledge_ids),
        steps=_dumps(parsed["steps"]),
        status=PLAN_ACTIVE,
        created_at=_now(),
    )
    session.commit()
    return _plan_out(plan, parsed["steps"])


def list_plans(session: Session, owner_key: str, *, limit: int = 20) -> list[dict]:
    return [_plan_out(p, _loads(p.steps, [])) for p in TcaTrainingPlanRepository.list_by_owner(session, owner_key, limit=limit)]


def mark_step_done(session: Session, plan_id: str, step_id: str, owner_key: str) -> dict:
    plan = TcaTrainingPlanRepository.get_by_plan_id(session, plan_id)
    if plan is None or (owner_key != "*" and plan.owner_key != owner_key):
        raise LookupError("学习计划不存在或不属于当前用户")
    steps = _loads(plan.steps, [])
    for step in steps:
        if step.get("step_id") == step_id:
            step["status"] = "done"
    all_done = bool(steps) and all(s.get("status") == "done" for s in steps)
    TcaTrainingPlanRepository.update_fields(
        plan, steps=_dumps(steps), status=PLAN_DONE if all_done else PLAN_ACTIVE
    )
    session.commit()
    return _plan_out(plan, steps)


# ---------------------------------------------------------------------------
# 状态读取
# ---------------------------------------------------------------------------


def get_training_state(session: Session, session_id: str, owner_key: str) -> dict:
    sess = _owned_session(session, session_id, owner_key)
    question = _current_question(session, sess)
    teachings = TcaTeachingEventRepository.list_by_session(session, sess.session_id)
    attempts = TcaQuestionAttemptRepository.list_by_session(session, sess.session_id, limit=50)
    return {
        "session_id": sess.session_id,
        "mode": sess.mode,
        "status": sess.status,
        "knowledge_ids": _loads(sess.knowledge_ids, []),
        "current_question": (
            {
                "question_id": question.question_id,
                "question_type": question.question_type,
                "stem": question.stem,
            }
            if question
            else None
        ),
        "teaching_events": [_teaching_out(t, _loads(t.content, {})) for t in teachings],
        "attempts": [_attempt_out(a) for a in attempts],
    }


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _current_question(session: Session, sess: TcaAssessmentSession) -> TcaQuestion | None:
    if not sess.current_question_id:
        return None
    return TcaQuestionRepository.get_by_question_id(session, sess.current_question_id)


def _next_knowledge_to_teach(
    session: Session, sess: TcaAssessmentSession
) -> str | None:
    """会话中尚未讲解的第一个知识点；全部讲过则回到首个。"""
    kids = _loads(sess.knowledge_ids, [])
    if not kids:
        return None
    taught = {
        t.knowledge_id
        for t in TcaTeachingEventRepository.list_by_session(session, sess.session_id)
    }
    for kid in kids:
        if kid not in taught:
            return kid
    return kids[0]


def _gaps_digest(session: Session, knowledge_id: str) -> str:
    """汇总该知识点的缺口与误区（讲解/计划设计的输入）。"""
    gaps: list[str] = []
    for q in TcaQuestionRepository.list_by_knowledge(session, knowledge_id, limit=20):
        for a in TcaQuestionAttemptRepository.list_by_question(session, q.question_id, limit=10):
            evaluation = _loads(a.evaluation, {})
            for gap in evaluation.get("gaps", []):
                if gap and gap not in gaps:
                    gaps.append(str(gap)[:300])
            if a.answer_exposure in {"yes", "unknown"}:
                gaps.append("答案已暴露，需新变式复测")
    for teaching in TcaTeachingEventRepository.list_by_knowledge(
        session, knowledge_id, limit=20
    ):
        if teaching.seen:
            gaps.append("已查看讲解，按 H4 暴露处理")
    return "\n".join(gaps[:12]) or "（暂无缺口记录：从原理开始讲解）"


def _teaching_out(event: TcaTeachingEvent, parsed: dict) -> dict:
    return {
        "event_id": event.event_id,
        "knowledge_id": event.knowledge_id,
        "seen": event.seen,
        "exposure_recorded": event.exposure_recorded,
        "principle": parsed.get("principle", ""),
        "code_reading": parsed.get("code_reading", {}),
        "exercise": parsed.get("exercise", {}),
        "source_refs": parsed.get("source_refs", []),
        "created_at": event.created_at.isoformat() if event.created_at else "",
    }


def _attempt_out(attempt, *, duplicate_of: bool = False) -> dict:
    result = {
        "attempt_id": attempt.attempt_id,
        "idempotency_key": attempt.idempotency_key,
        "question_id": attempt.question_id,
        "knowledge_id": attempt.knowledge_id,
        "help_level": attempt.help_level,
        "answer_exposure": attempt.answer_exposure,
        "answered_at": attempt.answered_at.isoformat() if attempt.answered_at else "",
        "evaluation": _loads(attempt.evaluation, {}),
    }
    if duplicate_of:
        result["duplicate_of"] = True
    return result


def _plan_out(plan: TcaTrainingPlan, parsed_steps: list[dict]) -> dict:
    return {
        "plan_id": plan.plan_id,
        "project_id": plan.project_id,
        "knowledge_ids": _loads(plan.knowledge_ids, []),
        "steps": parsed_steps,
        "status": plan.status,
        "created_at": plan.created_at.isoformat() if plan.created_at else "",
    }


def _chat(llm, system_prompt: str, user_msg: str) -> str:
    """LLM 对话：系统提示词与用户消息都要发送（验收报告 P0-3）。

    只发 user 消息会让模型丢失全部角色约束（讲解官/计划设计官），输出不合规。
    """
    try:
        result = llm.invoke(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_msg},
            ]
        )
        return result.content if hasattr(result, "content") else str(result)
    except Exception as exc:
        logger.warning("TRAIN LLM 调用失败：%s", exc)
        raise
