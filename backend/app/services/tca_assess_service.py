"""TCA ASSESS 检测服务（计划 §8 / §10.4 / §12）。

编排：创建会话 → 出题（题面与 rubric 分离）→ 提交回答（幂等落库）→
评估（LLM 结构化建议 + 服务端确定性策略）→ 追问或覆盖足够 → 报告 →
用户确认后更新个人能力账本。

纪律：
- 题面 API 绝不返回 rubric（§12.3 白名单序列化）；
- 没有真实作答不记录 H0（§4.9）；
- 答案暴露未确认一律 unknown（§4.9）；
- H 级别由服务器已记录事件计算，客户端不能洗白（§11.4）；
- LLM 失败不记 0 分：保留原始答案，标记评估待重试（§12.4）。
"""

from __future__ import annotations

import json
import logging
import uuid

from sqlalchemy.orm import Session

from app.core.config import settings
from app.prompts import tca_evaluation, tca_question
from app.repositories import (
    TcaAssessmentSession,
    TcaAssessmentSessionRepository,
    TcaCompetencyRecordRepository,
    TcaDimensionEvidenceRepository,
    TcaEvidenceRepository,
    TcaHelpEventRepository,
    TcaKnowledgePoint,
    TcaKnowledgePointRepository,
    TcaLevelHistoryRepository,
    TcaProject,
    TcaProjectRepository,
    TcaQuestion,
    TcaQuestionAttempt,
    TcaQuestionAttemptRepository,
    TcaQuestionRepository,
)
from app.utils import tca_policy

logger = logging.getLogger(__name__)

# 状态机（§8.2）
SESSION_CREATED = "session_created"
QUESTION_PREPARED = "question_prepared"
QUESTION_PRESENTED = "question_presented"
WAITING_ANSWER = "waiting_for_user_answer"
ANSWER_SAVED = "answer_saved"
ANSWER_EVALUATED = "answer_evaluated"
FOLLOWUP = "need_followup"
COVERAGE_SUFFICIENT = "coverage_sufficient"
REPORT_PREPARED = "report_ready"
USER_REVIEW = "user_review"
LEDGER_UPDATED = "ledger_updated"
PAUSED = "paused"
FINISHED = "finished"

EVALUATION_PENDING = "evaluation_pending"  # attempt.evaluation 中的降级标记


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


def _question_out(question: TcaQuestion) -> dict:
    """题面白名单序列化（§12.3）：绝不包含 rubric。"""
    return {
        "question_id": question.question_id,
        "knowledge_id": question.knowledge_id,
        "order_no": question.order_no,
        "question_type": question.question_type,
        "stem": question.stem,
        "conditions": question.conditions,
        "coverage": question.coverage,
        "answered": bool(question.answered),
    }


def _help_level_for_attempt(session: Session, session_id: str, question_id: str) -> str:
    """H 级别由服务器已记录事件计算（§11.4），客户端无法洗白。

    H4（看过参考答案/讲解）> H3 > H2 > H1（澄清）> H0（独立作答）。
    """
    events = TcaHelpEventRepository.list_by_session(session, session_id)
    levels = [
        e.help_level
        for e in events
        if e.question_id == question_id and e.help_level in {"H1", "H2", "H3", "H4"}
    ]
    for level in ("H4", "H3", "H2", "H1"):
        if level in levels:
            return level
    return "H0"


# ---------------------------------------------------------------------------
# 会话创建与出题
# ---------------------------------------------------------------------------


def create_session(
    session: Session,
    project: TcaProject,
    knowledge_ids: list[str],
    owner_key: str,
    *,
    conditions: str = "closed",
    allowed_materials: list[str] | None = None,
    use_history: bool = False,
) -> TcaAssessmentSession:
    """创建 ASSESS 会话并准备第一题（§8.1）。

    只接受已确认（confirmed）的 KP；没有有效 KP 时拒绝并提示先扫描/确认。
    """
    if conditions not in {"closed", "open"}:
        raise ValueError(f"非法测试条件：{conditions}")
    kps: list[TcaKnowledgePoint] = []
    for kid in knowledge_ids:
        kp = TcaKnowledgePointRepository.get_by_knowledge_id(session, kid)
        if kp is None or (owner_key != "*" and kp.owner_key != owner_key):
            raise ValueError(f"知识点不存在或不属于当前用户：{kid}")
        if kp.review_status != "confirmed":
            raise ValueError(f"知识点未确认，不能出题：{kid}（先完成人工确认）")
        if kp not in kps:
            kps.append(kp)
    if not kps:
        raise ValueError("没有可用的已确认知识点：请先上传项目 ZIP 完成扫描并确认知识点")

    from app.repositories import TcaScanSnapshotRepository

    baseline = TcaScanSnapshotRepository.latest_by_project(
        session, project.project_id, owner_key
    )
    session_row = TcaAssessmentSessionRepository.create(
        session,
        session_id=_new_id("sess"),
        project_id=project.project_id,
        owner_key=owner_key,
        mode="ASSESS",
        status=SESSION_CREATED,
        conditions=conditions,
        allowed_materials=_dumps(allowed_materials or []),
        use_history=bool(use_history),
        knowledge_ids=_dumps([kp.knowledge_id for kp in kps]),
        scan_baseline=baseline.scan_id if baseline else "",
        started_at=_now(),
    )
    _prepare_next_question(session, session_row, kps[0], next_order=1)
    TcaAssessmentSessionRepository.update_fields(
        session_row, status=QUESTION_PRESENTED, current_question_id=session_row.current_question_id
    )
    return session_row


def _prepare_next_question(
    session: Session,
    sess: TcaAssessmentSession,
    kp: TcaKnowledgePoint,
    *,
    next_order: int,
    followup_text: str | None = None,
) -> TcaQuestion | None:
    """生成下一题：LLM 出题 + rubric；失败返回 None 并把错误留在会话 errors。"""
    question = _generate_question(session, sess, kp, next_order, followup_text)
    if question is None:
        return None
    TcaQuestionRepository.create(
        session,
        question_id=question["question_id"],
        session_id=sess.session_id,
        knowledge_id=kp.knowledge_id,
        project_id=sess.project_id,
        order_no=next_order,
        question_type=question["question_type"],
        stem=question["stem"],
        conditions=sess.conditions,
        coverage=question["coverage"],
        rubric=_dumps(question["rubric"]),
        rubric_status=question["rubric"]["verification_status"],
        answered=False,
        created_at=_now(),
    )
    TcaAssessmentSessionRepository.update_fields(
        sess, current_question_id=question["question_id"], status=QUESTION_PRESENTED
    )
    return TcaQuestionRepository.get_by_question_id(session, question["question_id"])


def _generate_question(
    session: Session,
    sess: TcaAssessmentSession,
    kp: TcaKnowledgePoint,
    order: int,
    followup_text: str | None,
) -> dict | None:
    """调用 LLM 生成题面与独立参考要点（§12.1）。"""
    if not settings.tca_assess_enabled:
        return None
    try:
        from app.core.llm_factory import build_chat_llm

        llm = build_chat_llm(
            settings.llm_model,
            temperature=tca_question.QUESTION_TEMPERATURE,
            enable_thinking=False,
            max_tokens=tca_question.QUESTION_MAX_TOKENS,
            timeout=settings.llm_request_timeout,
        )
        evidence_rows = [
            {
                "file_path": e.file_path,
                "symbol": e.symbol,
                "line_start": e.line_start,
                "line_end": e.line_end,
            }
            for e in TcaEvidenceRepository.list_by_project(
                session, sess.project_id, sess.owner_key, limit=12
            )
            if e.file_path
        ]
        project = TcaProjectRepository.get_by_project_id(session, sess.project_id)
        user_prompt = tca_question.build_question_prompt(
            project_name=project.name if project else sess.project_id,
            project_slug=project.slug if project else "",
            knowledge_title=kp.title,
            knowledge_id=kp.knowledge_id,
            concepts=_loads(kp.concepts_to_assess, []),
            evidence=evidence_rows,
            readme_context="",
        )
        if followup_text:
            user_prompt += f"\n\n用户上一轮回答暴露的缺口（据此生成一个最关键的追问）：\n{followup_text}"
        raw = llm.invoke(
            [
                {"role": "system", "content": tca_question.SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ]
        )
        text = getattr(raw, "content", raw)
        if isinstance(text, list):
            text = " ".join(
                str(getattr(m, "content", m) if not isinstance(m, str) else m) for m in text
            )
        parsed = tca_question.parse_question_output(str(text))
        if parsed is None:
            return None
        parsed["question_id"] = _new_id("q")
        return parsed
    except Exception as exc:  # noqa: BLE001 出题失败不伪造题目
        logger.warning("TCA 出题失败（%s）：%s", type(exc).__name__, exc)
        return None


# ---------------------------------------------------------------------------
# 会话读取 / 提示 / 澄清
# ---------------------------------------------------------------------------


def get_session_detail(session: Session, session_id: str, owner_key: str) -> dict | None:
    """会话详情（§11.2）：状态 + 当前题面（不含 rubric）+ 进度。"""
    sess = TcaAssessmentSessionRepository.get_by_session_id(session, session_id)
    if sess is None or (owner_key != "*" and sess.owner_key != owner_key):
        return None
    question = None
    if sess.current_question_id:
        question = TcaQuestionRepository.get_by_question_id(session, sess.current_question_id)
    attempts = []
    if question is not None:
        attempts = TcaQuestionAttemptRepository.list_by_question(
            session, question.question_id
        )
    return {
        "session_id": sess.session_id,
        "project_id": sess.project_id,
        "mode": sess.mode,
        "status": sess.status,
        "conditions": sess.conditions,
        "allowed_materials": _loads(sess.allowed_materials, []),
        "knowledge_ids": _loads(sess.knowledge_ids, []),
        "scan_baseline": sess.scan_baseline,
        "started_at": sess.started_at,
        "updated_at": sess.updated_at,
        "ended_at": sess.ended_at,
        "current_question": _question_out(question) if question else None,
        "attempts": [
            {
                "attempt_id": a.attempt_id,
                "attempt_no": a.attempt_no,
                "help_level": a.help_level,
                "answer_exposure": a.answer_exposure,
                "answered_at": a.answered_at,
            }
            for a in attempts
        ],
        "help_events": [
            {
                "event_id": e.event_id,
                "help_level": e.help_level,
                "kind": e.kind,
            }
            for e in TcaHelpEventRepository.list_by_session(session, session_id)
            if question is None or e.question_id == question.question_id
        ],
    }


def request_hint(session: Session, session_id: str, owner_key: str, level: str) -> dict:
    """请求提示并记录 H2/H3（§8.6）。提示内容暂存事件，不自动给出答案。"""
    sess = _owned_session(session, session_id, owner_key)
    if level not in {"H2", "H3"}:
        raise ValueError("提示级别只支持 H2/H3；H1 走 clarify，H4 走查看参考要点")
    _require_waiting(sess)
    question = _current_question(session, sess)
    TcaHelpEventRepository.create(
        session,
        event_id=_new_id("hev"),
        session_id=session_id,
        question_id=question.question_id,
        help_level=level,
        kind="hint",
        content=f"方向性提示（{level}）",
        material_refs="[]",
        recorded_at=_now(),
    )
    session.commit()
    return {
        "recorded": level,
        "help_level": level,
        "content": f"方向性提示（{level}）",
        "help_events": [
            {
                "event_id": hev.event_id,
                "help_level": hev.help_level,
                "kind": hev.kind,
            }
            for hev in TcaHelpEventRepository.list_by_session(session, session_id)
            if hev.question_id == question.question_id
        ],
    }


def clarify(session: Session, session_id: str, owner_key: str) -> dict:
    """澄清当前题并记录 H1（§8.6）。"""
    sess = _owned_session(session, session_id, owner_key)
    _require_waiting(sess)
    question = _current_question(session, sess)
    TcaHelpEventRepository.create(
        session,
        event_id=_new_id("hev"),
        session_id=session_id,
        question_id=question.question_id,
        help_level="H1",
        kind="clarify",
        content="题目澄清/重述",
        material_refs="[]",
        recorded_at=_now(),
    )
    session.commit()
    return {"recorded": "H1"}


def view_reference(session: Session, session_id: str, owner_key: str) -> dict:
    """查看参考要点：记录 H4 与答案暴露（§8.6 / §12.3）。

    返回 rubric 供前端展示；此后该题作答按 H4 计，不能作为 L3/L4 关键证据。
    """
    sess = _owned_session(session, session_id, owner_key)
    question = _current_question(session, sess)
    TcaHelpEventRepository.create(
        session,
        event_id=_new_id("hev"),
        session_id=session_id,
        question_id=question.question_id,
        help_level="H4",
        kind="reference_or_teaching",
        content="查看参考要点",
        material_refs="[]",
        recorded_at=_now(),
    )
    session.commit()
    return {
        "recorded": "H4",
        "rubric": _loads(question.rubric, {}),
        "warning": "已记录答案暴露（H4）；本作答不能作为 L3/L4 升级的独立关键证据",
    }


# ---------------------------------------------------------------------------
# 提交回答与评估
# ---------------------------------------------------------------------------


def submit_answer(
    session: Session,
    session_id: str,
    owner_key: str,
    *,
    raw_answer: str,
    idempotency_key: str,
    materials_consulted: list[str] | None = None,
    exposure_declaration: str = "unknown",
) -> dict:
    """提交当前题答案（§10.4 / §10.6）。

    - 幂等：相同 idempotency_key 直接返回已存 attempt，不重复落库；
    - H 级别由服务器事件计算；没有真实作答不记录 H0；
    - 答案暴露未确认一律 unknown；
    - LLM 评估失败：保留原文、标记 evaluation_pending，允许重试，不记 0 分。
    """
    sess = _owned_session(session, session_id, owner_key)

    existing = TcaQuestionAttemptRepository.get_by_idempotency_key(session, idempotency_key)
    if existing is not None:
        return {"attempt_id": existing.attempt_id, "duplicate": True,
                "question_id": existing.question_id, "duplicate_of": existing.attempt_id}

    _require_waiting(sess)
    question = _current_question(session, sess)

    if not raw_answer.strip():
        raise ValueError("回答内容为空")

    help_level = _help_level_for_attempt(session, session_id, question.question_id)
    exposure = exposure_declaration if exposure_declaration in {"yes", "no", "unknown"} else "unknown"
    if exposure == "unknown":
        # 查看过参考要点 → 答案已暴露，按 yes 记录（§12.3）
        ref_events = [
            e
            for e in TcaHelpEventRepository.list_by_session(session, session_id)
            if e.question_id == question.question_id
        ]
        if any(e.kind == "reference_or_teaching" for e in ref_events):
            exposure = "yes"
            exposure_source = "reference_viewed"
        else:
            exposure_source = ""
    else:
        exposure_source = "user_declaration"

    attempt = TcaQuestionAttemptRepository.create(
        session,
        attempt_id=_new_id("att"),
        question_id=question.question_id,
        session_id=session_id,
        knowledge_id=question.knowledge_id,
        attempt_no=len(TcaQuestionAttemptRepository.list_by_question(session, question.question_id)) + 1,
        conditions=sess.conditions,
        materials_consulted=_dumps(materials_consulted or []),
        answer_exposure=exposure,
        exposure_source=exposure_source,
        help_level=help_level,
        raw_answer=raw_answer,
        revisions="[]",
        evaluation="{}",
        dimension_refs="[]",
        answered_at=_now(),
        idempotency_key=idempotency_key,
    )

    try:
        evaluation = _evaluate_answer(session, sess, question, attempt)
    except Exception as exc:  # LLM 失败：保留原文、标记评估挂起，允许重试，不记 0 分（§10.6）
        TcaQuestionAttemptRepository.update_fields(
            attempt,
            evaluation='{"EVALUATION_PENDING": true, "error": %s}' % _dumps(type(exc).__name__),
        )
        TcaAssessmentSessionRepository.update_fields(
            sess, status=ANSWER_SAVED
        )
        session.commit()
        return {
            "attempt": _attempt_out(attempt),
            "attempt_id": attempt.attempt_id,
            "question_id": question.question_id,
            "help_level": attempt.help_level,
            "answer_exposure": attempt.answer_exposure,
            "evaluation_pending": True,
            "error": type(exc).__name__,
            "status": sess.status,
            "current_question": _question_out(question),
        }
    TcaQuestionAttemptRepository.update_fields(
        attempt,
        evaluation=_dumps(evaluation),
        dimension_refs=_dumps(
            [
                {"attempt_id": attempt.attempt_id, "question_id": question.question_id, **{d: evaluation.get("dimension_scores", {}).get(d) for d in tca_policy.DIMENSIONS}}
            ]
        ),
    )
    TcaAssessmentSessionRepository.update_fields(
        sess, status=ANSWER_SAVED
    )
    session.commit()
    return _answer_result(session, sess, question, attempt, evaluation)


def retry_evaluation(session: Session, session_id: str, owner_key: str, attempt_id: str) -> dict:
    """对已保存的 attempt 重试评估（§10.6：AI 调用失败后允许重试，不重复落库）。"""
    sess = _owned_session(session, session_id, owner_key)
    attempt = next(
        (
            a
            for a in TcaQuestionAttemptRepository.list_by_question(
                session, sess.current_question_id
            )
            if a.attempt_id == attempt_id
        ),
        None,
    )
    if attempt is None:
        raise ValueError("attempt 不存在或不属于当前会话的当前题")
    question = _current_question(session, sess)
    evaluation = _evaluate_answer(session, sess, question, attempt)
    TcaQuestionAttemptRepository.update_fields(
        attempt,
        evaluation=_dumps(evaluation),
        dimension_refs=_dumps(
            [
                {"attempt_id": attempt.attempt_id, "question_id": question.question_id, **{d: evaluation.get("dimension_scores", {}).get(d) for d in tca_policy.DIMENSIONS}}
            ]
        ),
    )
    session.commit()
    return _answer_result(session, sess, question, attempt, evaluation)


def _evaluate_answer(
    session: Session,
    sess: TcaAssessmentSession,
    question: TcaQuestion,
    attempt: TcaQuestionAttempt,
) -> dict:
    """LLM 结构化评估 + 服务端确定性策略（§8.4 / §8.5）。"""
    rubric = _loads(question.rubric, {})
    if rubric.get("verification_status") != "ready":
        # 参考要点未核验：维度强制 pending（§4.11 / §8.4）
        evaluation = {
            "claims": [],
            "dimension_scores": {d: None for d in tca_policy.DIMENSIONS},
            "dimension_reasons": {},
            "correct_points": [],
            "gaps": ["参考要点核验状态非 ready，本轮评估不作评分"],
            "needs_followup": True,
            "next_question": "",
            "confidence": "low",
            "rubric_status": rubric.get("verification_status", "pending"),
        }
        _store_evaluation(session, attempt, evaluation, question)
        return evaluation

    if not settings.tca_assess_enabled:
        evaluation = {
            "claims": [],
            "dimension_scores": {d: None for d in tca_policy.DIMENSIONS},
            "dimension_reasons": {},
            "correct_points": [],
            "gaps": ["ASSESS LLM 评估已关闭（tca_assess_enabled=false）"],
            "needs_followup": True,
            "next_question": "",
            "confidence": "low",
            "rubric_status": "ready",
        }
        _store_evaluation(session, attempt, evaluation, question)
        return evaluation

    try:
        from app.core.llm_factory import build_chat_llm

        llm = build_chat_llm(
            settings.llm_small_model,
            temperature=tca_evaluation.EVALUATION_TEMPERATURE,
            enable_thinking=False,
            max_tokens=tca_evaluation.EVALUATION_MAX_TOKENS,
            timeout=settings.llm_request_timeout,
        )
        evidence_rows = [
            {
                "file_path": e.file_path,
                "symbol": e.symbol,
                "line_start": e.line_start,
                "line_end": e.line_end,
            }
            for e in TcaEvidenceRepository.list_by_project(
                session, sess.project_id, sess.owner_key, limit=12
            )
            if e.file_path
        ]
        kp = TcaKnowledgePointRepository.get_by_knowledge_id(session, question.knowledge_id)
        user_prompt = tca_evaluation.build_evaluation_prompt(
            project_name=sess.project_id,
            knowledge_title=kp.title if kp else question.knowledge_id,
            stem=question.stem,
            rubric=rubric,
            evidence=evidence_rows,
            answer=attempt.raw_answer,
        )
        raw = llm.invoke(
            [
                {"role": "system", "content": tca_evaluation.SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ]
        )
        text = getattr(raw, "content", raw)
        if isinstance(text, list):
            text = " ".join(
                str(getattr(m, "content", m) if not isinstance(m, str) else m) for m in text
            )
        parsed = tca_evaluation.parse_evaluation_output(str(text))
        if parsed is None:
            raise ValueError("LLM 评估输出无法解析")
        parsed["rubric_status"] = rubric.get("verification_status", "ready")
        _store_evaluation(session, attempt, parsed, question)
        return parsed
    except Exception as exc:  # noqa: BLE001 模型失败不记 0 分
        logger.warning("TCA 评估失败（%s）：%s", type(exc).__name__, exc)
        evaluation = {
            "claims": [],
            "dimension_scores": {d: None for d in tca_policy.DIMENSIONS},
            "dimension_reasons": {},
            "correct_points": [],
            "gaps": [f"评估待重试：{type(exc).__name__}: {exc}"],
            "needs_followup": True,
            "next_question": "",
            "confidence": "low",
            "rubric_status": rubric.get("verification_status", "ready"),
            EVALUATION_PENDING: True,
        }
        _store_evaluation(session, attempt, evaluation, question)
        return evaluation


def _store_evaluation(
    session: Session,
    attempt: TcaQuestionAttempt,
    evaluation: dict,
    question: TcaQuestion,
) -> None:
    """落库评估结果 + 五维证据行（§10.4）。"""
    TcaQuestionAttemptRepository.update_fields(
        attempt,
        evaluation=_dumps(evaluation),
    )
    dim_refs: list[str] = []
    for dim in tca_policy.DIMENSIONS:
        score = evaluation.get("dimension_scores", {}).get(dim)
        reason = evaluation.get("dimension_reasons", {}).get(dim, "")
        dim_refs.append(
            TcaDimensionEvidenceRepository.create(
                session,
                evidence_id=_new_id("dev"),
                attempt_id=attempt.attempt_id,
                session_id=attempt.session_id,
                dimension=dim,
                score="pending" if score is None else str(score),
                reason=str(reason)[:1000],
                answer_refs=_dumps(
                    [c["claim"][:200] for c in evaluation.get("claims", [])][:10]
                ),
                created_at=_now(),
            ).evidence_id
        )
    TcaQuestionAttemptRepository.update_fields(
        attempt, dimension_refs=_dumps(dim_refs)
    )
    question.answered = True
    session.flush()


def _attempt_out(attempt: TcaQuestionAttempt) -> dict:
    return {
        "attempt_id": attempt.attempt_id,
        "help_level": attempt.help_level,
        "answer_exposure": attempt.answer_exposure,
    }


def _answer_result(
    session: Session,
    sess: TcaAssessmentSession,
    question: TcaQuestion,
    attempt: TcaQuestionAttempt,
    evaluation: dict,
) -> dict:
    """根据评估推进状态机：追问 → 新题；否则覆盖足够 → 摘要。"""
    if evaluation.get(EVALUATION_PENDING):
        TcaAssessmentSessionRepository.update_fields(
            sess, status=ANSWER_SAVED
        )
        return {
            "attempt": _attempt_out(attempt),
            "attempt_id": attempt.attempt_id,
            "question_id": question.question_id,
            "help_level": attempt.help_level,
            "answer_exposure": attempt.answer_exposure,
            "evaluation_pending": True,
            "status": sess.status,
            "current_question": _question_out(question),
        }

    kps = [
        kp
        for kp in (
            TcaKnowledgePointRepository.get_by_knowledge_id(session, kid)
            for kid in _loads(sess.knowledge_ids, [])
        )
        if kp is not None
    ]
    kp = next((k for k in kps if k.knowledge_id == question.knowledge_id), kps[0] if kps else None)

    if evaluation.get("needs_followup") and evaluation.get("next_question"):
        order = question.order_no + 1
        if order > settings.tca_assess_max_questions:
            TcaAssessmentSessionRepository.update_fields(
                sess, status=COVERAGE_SUFFICIENT
            )
            return _summary_result(session, sess, attempt, evaluation, question)
        new_question = _prepare_next_question(
            session, sess, kp, next_order=order, followup_text=evaluation["next_question"]
        )
        if new_question is None:
            TcaAssessmentSessionRepository.update_fields(
                sess, status=ANSWER_EVALUATED
            )
            return {
                "attempt": _attempt_out(attempt),
                "attempt_id": attempt.attempt_id,
                "question_id": question.question_id,
                "help_level": attempt.help_level,
                "answer_exposure": attempt.answer_exposure,
                "evaluation": evaluation,
                "followup_failed": True,
                "status": sess.status,
                "current_question": _question_out(question),
            }
        TcaAssessmentSessionRepository.update_fields(sess, status=WAITING_ANSWER)
        return {
            "attempt": _attempt_out(attempt),
            "attempt_id": attempt.attempt_id,
            "question_id": question.question_id,
            "help_level": attempt.help_level,
            "answer_exposure": attempt.answer_exposure,
            "evaluation": evaluation,
            "status": sess.status,
            "current_question": _question_out(new_question),
        }

    TcaAssessmentSessionRepository.update_fields(
        sess, status=COVERAGE_SUFFICIENT
    )
    return _summary_result(session, sess, attempt, evaluation, question)


def _summary_result(session: Session, sess: TcaAssessmentSession, attempt, evaluation, question=None) -> dict:
    """覆盖足够：进入知识点摘要，等待用户结束（§8.2）。"""
    TcaAssessmentSessionRepository.update_fields(
        sess, status=COVERAGE_SUFFICIENT
    )
    return {
        "attempt": _attempt_out(attempt),
        "attempt_id": attempt.attempt_id,
        "question_id": getattr(question, "question_id", None),
        "help_level": attempt.help_level,
        "answer_exposure": attempt.answer_exposure,
        "evaluation": evaluation,
        "status": sess.status,
        "current_question": None,
    }


# ---------------------------------------------------------------------------
# 暂停 / 恢复 / 结束 / 账本确认
# ---------------------------------------------------------------------------


def pause(session: Session, session_id: str, owner_key: str) -> dict:
    sess = _owned_session(session, session_id, owner_key)
    if sess.status in {PAUSED, FINISHED, LEDGER_UPDATED}:
        raise ValueError(f"会话已处于终态/暂停：{sess.status}")
    TcaAssessmentSessionRepository.update_fields(
        sess, status=PAUSED, paused_from=sess.status
    )
    session.commit()
    return {"status": PAUSED}


def resume(session: Session, session_id: str, owner_key: str) -> dict:
    sess = _owned_session(session, session_id, owner_key)
    if sess.status != PAUSED:
        raise ValueError(f"会话未处于暂停状态：{sess.status}")
    TcaAssessmentSessionRepository.update_fields(
        sess, status=sess.paused_from or WAITING_ANSWER
    )
    session.commit()
    return {"status": sess.status}


def finish(session: Session, session_id: str, owner_key: str) -> dict:
    """结束会话并生成报告（§4.12 / §8.7）。账本变更建议待用户确认。"""
    sess = _owned_session(session, session_id, owner_key)
    if sess.status == LEDGER_UPDATED:
        return _build_report(session, sess)
    if sess.status not in {COVERAGE_SUFFICIENT, ANSWER_EVALUATED, WAITING_ANSWER}:
        raise ValueError(f"会话状态不允许结束：{sess.status}")

    report = _build_report(session, sess)
    TcaAssessmentSessionRepository.update_fields(
        sess,
        status=REPORT_PREPARED,
        ended_at=_now(),
    )
    session.commit()
    return report


def _build_report(session: Session, sess: TcaAssessmentSession) -> dict:
    """按 §4.12 九项组装报告；等级由确定性策略计算（§8.5）。"""
    questions = TcaQuestionRepository.list_by_session(session, sess.session_id)
    attempts_by_question: dict[str, list[TcaQuestionAttempt]] = {}
    for q in questions:
        attempts_by_question[q.question_id] = TcaQuestionAttemptRepository.list_by_question(
            session, q.question_id
        )

    help_levels: list[str] = []
    last_exposure = "unknown"
    scores: dict[str, int | None] = {d: None for d in tca_policy.DIMENSIONS}
    reasons: dict[str, str] = {}
    claim_lines: list[str] = []
    correct_points: list[str] = []
    gaps: list[str] = []

    # 查看过参考要点 → 答案已暴露（§12.3），报告按 yes 记录
    help_events = TcaHelpEventRepository.list_by_session(session, sess.session_id)
    reference_viewed = any(e.kind == "reference_or_teaching" for e in help_events)

    for q in questions:
        for a in attempts_by_question.get(q.question_id, []):
            help_levels.append(a.help_level)
            if a.answer_exposure in {"yes", "unknown"}:
                last_exposure = a.answer_exposure
            try:
                evaluation = _loads(a.evaluation, {})
            except (json.JSONDecodeError, TypeError):
                evaluation = {}
            for dim in tca_policy.DIMENSIONS:
                value = evaluation.get("dimension_scores", {}).get(dim)
                if value is not None and (scores[dim] is None or value > scores[dim]):
                    scores[dim] = value
                    reasons[dim] = evaluation.get("dimension_reasons", {}).get(dim, "")
            for claim in evaluation.get("claims", []):
                claim_lines.append(f"[{claim.get('support', 'unverified')}] {claim.get('claim', '')}")
            correct_points.extend(evaluation.get("correct_points", []))
            gaps.extend(evaluation.get("gaps", []))

    decision = tca_policy.decide_level(
        scores,
        help_levels=help_levels,
        exposure="yes" if reference_viewed else last_exposure,
        has_transfer_variant=any(q.coverage == "transfer" for q in questions),
    )

    kp_rows = [
        TcaKnowledgePointRepository.get_by_knowledge_id(session, kid)
        for kid in _loads(sess.knowledge_ids, [])
    ]
    kp_rows = [k for k in kp_rows if k is not None]

    return {
        "session_id": sess.session_id,
        "project_id": sess.project_id,
        "status": REPORT_PREPARED,
        "conditions": sess.conditions,
        "knowledge_points": [
            {
                "knowledge_id": k.knowledge_id,
                "title": k.title,
                "level_before": k.personal_level,
            }
            for k in kp_rows
        ],
        "attempts": [
            {
                "question_id": q.question_id,
                "order_no": q.order_no,
                "attempt_id": a.attempt_id,
                "help_level": a.help_level,
                "answer_exposure": a.answer_exposure,
                "answered_at": a.answered_at,
            }
            for q in questions
            for a in attempts_by_question.get(q.question_id, [])
        ],
        "claims": claim_lines,
        "correct_points": correct_points[:20],
        "gaps": list(dict.fromkeys(gaps))[:20],
        "dimension_scores": scores,
        "dimension_reasons": reasons,
        "decision": decision,
        "answer_exposure": "yes" if reference_viewed else last_exposure,
        "ledger_proposal": {
            "knowledge_id": kp_rows[0].knowledge_id if kp_rows else "",
            "level_before": kp_rows[0].personal_level if kp_rows else "L0",
            # 验收报告 TCA-BUG-02：总分 pending 时 level=None，不得用 "L0"
            # 兜底把用户等级误降；保持原等级（level_before）。
            "level_after": decision["level"] or (kp_rows[0].personal_level if kp_rows else "L0"),
            "confidence": decision["confidence"],
            "reasons": decision["reasons"],
            "requires_user_confirmation": True,
        },
        "report_markdown": _report_markdown(sess, scores, decision, claim_lines, correct_points, gaps),
    }


def _report_markdown(sess, scores, decision, claims, correct, gaps) -> str:
    lines = [
        "# TCA 能力评估报告",
        "",
        f"- 会话：{sess.session_id}",
        f"- 测试条件：{'开卷' if sess.conditions == 'open' else '闭卷'}",
        f"- 五维总分：{sum(v for v in scores.values() if v is not None) if decision['total'] else 'pending'}/20",
        "",
        "## 五维评分",
        "",
    ]
    for dim in tca_policy.DIMENSIONS:
        value = scores.get(dim)
        lines.append(f"- {dim}: {value if value is not None else 'pending'}")
    lines += [
        "",
        "## 等级决策（确定性策略）",
        "",
        f"- 等级：{decision['level'] or 'pending（不升级）'}",
        f"- 置信度：{decision['confidence']}",
        f"- 依据：{'；'.join(decision['reasons'])}",
        "",
        "## 关键主张",
        "",
    ]
    lines += [f"- {c}" for c in claims] or ["-（无）"]
    lines += ["", "## 正确点", ""] + [f"- {c}" for c in correct] or ["-（无）"]
    lines += ["", "## 缺口", ""] + [f"- {g}" for g in gaps] or ["-（无）"]
    return "\n".join(lines)


def confirm_ledger(session: Session, session_id: str, owner_key: str) -> dict:
    """用户确认后更新个人能力账本（§8.2 ledger_updated）。

    TcaLevelHistory 只追加；当前值 upsert（§10.5）。
    """
    sess = _owned_session(session, session_id, owner_key)
    if sess.status != REPORT_PREPARED:
        raise ValueError(f"会话未处于报告待确认状态：{sess.status}")

    report = _build_report(session, sess)
    proposal = report["ledger_proposal"]
    kp = TcaKnowledgePointRepository.get_by_knowledge_id(session, proposal["knowledge_id"])
    if kp is None:
        raise ValueError("账本建议引用的知识点不存在")
    level_after = proposal["level_after"]
    level_from = kp.personal_level

    TcaCompetencyRecordRepository.upsert(
        session,
        owner_key=owner_key,
        knowledge_id=kp.knowledge_id,
        current_level=level_after,
        confidence=proposal["confidence"],
    )
    # 验收报告 TCA-BUG-02：等级未变化时不写历史（只追加语义 = 有变化才追加），
    # 避免 pending 报告把 L2 误记为 L0→L2 的回落史。
    level_changed = level_after != level_from
    if level_changed:
        TcaLevelHistoryRepository.create(
            session,
            history_id=_new_id("lhi"),
            owner_key=owner_key,
            knowledge_id=kp.knowledge_id,
            level_from=kp.personal_level,
            level_to=level_after,
            reason="；".join(proposal["reasons"])[:2000],
            attempt_refs=_dumps(
                [a["attempt_id"] for a in report["attempts"]]
            ),
            changed_at=_now(),
        )
    TcaKnowledgePointRepository.update_review(
        session, kp, personal_level=level_after, review_status="confirmed"
    )
    TcaAssessmentSessionRepository.update_fields(sess, status=LEDGER_UPDATED)
    session.commit()
    return {
        "status": LEDGER_UPDATED,
        "knowledge_id": kp.knowledge_id,
        "level_from": level_from,
        "level_to": level_after,
        "confidence": proposal["confidence"],
        "history_appended": level_changed,
    }


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _owned_session(session: Session, session_id: str, owner_key: str) -> TcaAssessmentSession:
    sess = TcaAssessmentSessionRepository.get_by_session_id(session, session_id)
    if sess is None or (owner_key != "*" and sess.owner_key != owner_key):
        raise LookupError("会话不存在或不属于当前用户")
    return sess


def _require_waiting(sess: TcaAssessmentSession) -> None:
    # QUESTION_PRESENTED 是出题后的瞬态，语义上等同等待作答
    if sess.status not in (WAITING_ANSWER, QUESTION_PRESENTED):
        raise ValueError(f"会话当前状态不接受该操作：{sess.status}")


def _current_question(session: Session, sess: TcaAssessmentSession) -> TcaQuestion:
    if not sess.current_question_id:
        raise ValueError("会话当前没有待答主问题")
    question = TcaQuestionRepository.get_by_question_id(session, sess.current_question_id)
    if question is None:
        raise ValueError("当前题不存在")
    return question
