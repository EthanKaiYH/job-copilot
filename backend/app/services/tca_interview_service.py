"""TCA INTERVIEW 压力面服务（计划 §8.4 / §5.1）。

纪律：
- 按上游优先级选择 KP；只读两份账本和必要源码；
- 无提示连续深挖：一轮一个主要问题，不给提示、不先讲解；
- 用户说「不知道」时如实记缺口并推进；
- 结束后输出四维报告（技术正确性/项目结合度/表达清晰度/证据可信度）与训练待办；
- 面试表达结果不直接改个人五维等级：报告独立存储，不触碰
  TcaCompetencyRecord / TcaLevelHistory。
"""

from __future__ import annotations

import json
import logging
import uuid

from sqlalchemy.orm import Session

from app.core.config import settings
from app.prompts import tca_interview
from app.repositories import (
    TcaAssessmentSession,
    TcaAssessmentSessionRepository,
    TcaCompetencyRecordRepository,
    TcaInterviewReport,
    TcaInterviewReportRepository,
    TcaKnowledgePoint,
    TcaKnowledgePointRepository,
    TcaProject,
    TcaQuestion,
    TcaQuestionAttempt,
    TcaQuestionAttemptRepository,
    TcaQuestionRepository,
)

logger = logging.getLogger(__name__)

INTERVIEW_SESSION_CREATED = "interview_created"
INTERVIEW_QUESTION_READY = "interview_question_ready"
INTERVIEW_ANSWER_SAVED = "interview_answer_saved"
INTERVIEW_REPORT_READY = "interview_report_ready"

GAP_ANSWERS = {"不知道", "不知道。", "不清楚", "没答", "no idea", "i don't know"}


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
    if sess.mode != "INTERVIEW":
        raise ValueError("会话不是 INTERVIEW 会话")
    return sess


def _owned_kp(session: Session, knowledge_id: str, owner_key: str) -> TcaKnowledgePoint:
    kp = TcaKnowledgePointRepository.get_by_knowledge_id(session, knowledge_id)
    if kp is None or (owner_key != "*" and kp.owner_key != owner_key):
        raise ValueError(f"知识点不存在或不属于当前用户：{knowledge_id}")
    return kp


def _personal_level(session: Session, knowledge_id: str, owner_key: str) -> str:
    """只读个人账本当前等级（§8.4：只读两份账本，不写）。"""
    record = TcaCompetencyRecordRepository.get_by_owner_and_kp(
        session, owner_key, knowledge_id
    )
    return record.current_level if record else "L0"


# ---------------------------------------------------------------------------
# 会话启动与出题（无提示）
# ---------------------------------------------------------------------------


def start_interview(
    session: Session,
    project: TcaProject,
    knowledge_ids: list[str],
    owner_key: str,
) -> TcaAssessmentSession:
    """创建 INTERVIEW 会话并准备第一道深挖题（§8.4）。"""
    kps: list[TcaKnowledgePoint] = []
    for kid in knowledge_ids:
        kp = _owned_kp(session, kid, owner_key)
        if kp.review_status != "confirmed":
            raise ValueError(f"知识点未确认，不能面试：{kid}")
        if kp not in kps:
            kps.append(kp)
    if not kps:
        raise ValueError("没有可用的已确认知识点：请先完成扫描与确认")

    sess = TcaAssessmentSessionRepository.create(
        session,
        session_id=_new_id("sess"),
        project_id=project.project_id,
        owner_key=owner_key,
        mode="INTERVIEW",
        status=INTERVIEW_SESSION_CREATED,
        conditions="closed",
        allowed_materials="[]",
        use_history=False,
        knowledge_ids=_dumps([kp.knowledge_id for kp in kps]),
        scan_baseline="",
        started_at=_now(),
    )
    question = _prepare_next_question(session, sess, kps[0], next_order=1)
    if question is None:
        # 出题失败必须显式报错，不得静默返回 200 无题会话（验收报告 P0-4）
        raise ValueError(
            "压力面出题失败：LLM 不可用或输出不合规，请检查 TCA_ASSESS_ENABLED 与模型配置"
        )
    return sess


def _prepare_next_question(
    session: Session,
    sess: TcaAssessmentSession,
    kp: TcaKnowledgePoint,
    *,
    next_order: int,
) -> TcaQuestion | None:
    question = _generate_question(session, sess, kp, next_order)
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
        rubric="{}",
        rubric_status="pending",
        answered=False,
        created_at=_now(),
    )
    TcaAssessmentSessionRepository.update_fields(
        sess, current_question_id=question["question_id"], status=INTERVIEW_QUESTION_READY
    )
    return TcaQuestionRepository.get_by_question_id(session, question["question_id"])


def _generate_question(
    session: Session,
    sess: TcaAssessmentSession,
    kp: TcaKnowledgePoint,
    order: int,
) -> dict | None:
    """LLM 生成无提示深挖题（§8.4：题面不含提示/讲解/参考答案）。"""
    if not settings.tca_assess_enabled:
        return None
    try:
        from app.core.llm_factory import build_chat_llm

        llm = build_chat_llm(
            settings.llm_small_model,
            temperature=tca_interview.INTERVIEW_QUESTION_TEMPERATURE,
            enable_thinking=False,
            max_tokens=tca_interview.INTERVIEW_QUESTION_MAX_TOKENS,
            timeout=settings.llm_request_timeout,
        )
        raw_concepts = kp.concepts_to_assess or "[]"
        concepts = (
            json.loads(raw_concepts)
            if isinstance(raw_concepts, str)
            else (raw_concepts or [])
        )
        user_msg = tca_interview.build_question_prompt(
            project_name=sess.project_id,
            knowledge_title=kp.title,
            knowledge_id=kp.knowledge_id,
            concepts=list(concepts)[:10],
        )
        parsed = tca_interview.parse_question_output(
            _chat(llm, tca_interview.QUESTION_SYSTEM_PROMPT, user_msg)
        )
        if parsed is None:
            return None
        return {
            "question_id": _new_id("q"),
            **parsed,
        }
    except Exception as exc:
        logger.warning("INTERVIEW 出题失败：%s", exc)
        return None


# ---------------------------------------------------------------------------
# 作答（不知道 → 如实记缺口并推进）
# ---------------------------------------------------------------------------


def submit_answer(
    session: Session,
    sess: TcaAssessmentSession,
    owner_key: str,
    *,
    raw_answer: str,
    idempotency_key: str,
) -> dict:
    """保存压力面作答；「不知道」如实记缺口（§8.4）。"""
    question = _current_question(session, sess)
    if question is None:
        raise ValueError("当前会话没有待答问题")

    existing = TcaQuestionAttemptRepository.get_by_idempotency_key(
        session, idempotency_key
    )
    if existing is not None:
        return _attempt_out(existing, duplicate_of=True)

    answer = (raw_answer or "").strip()
    is_gap = answer == "" or answer in GAP_ANSWERS
    evaluation = {
        "is_gap": is_gap,
        "note": "用户表示不知道，如实记缺口" if is_gap else "已作答",
    }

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
        raw_answer=raw_answer or "",
        revisions="[]",
        evaluation=_dumps(evaluation),
        dimension_refs="[]",
        answered_at=_now(),
        idempotency_key=idempotency_key,
    )
    TcaQuestionRepository.update_fields(question, answered=True)
    next_kp = _next_knowledge(session, sess)
    if next_kp is not None:
        # 还有下一个知识点：换题，状态回到就绪
        TcaAssessmentSessionRepository.update_fields(
            sess, status=INTERVIEW_QUESTION_READY
        )
        _prepare_next_question(session, sess, next_kp, next_order=question.order_no + 1)
        session.commit()
        return {
            **_attempt_out(attempt),
            "status": INTERVIEW_QUESTION_READY,
            "current_question": _question_brief(_current_question(session, sess)),
            "next": True,
        }
    # 验收报告 TCA-BUG-03：最后一题答完必须清空 current_question_id，
    # 否则前端一直显示旧题面、结束按钮不出现。列 NOT NULL（default=""），用空串。
    TcaAssessmentSessionRepository.update_fields(
        sess, status=INTERVIEW_ANSWER_SAVED, current_question_id=""
    )
    session.commit()
    return {**_attempt_out(attempt), "status": INTERVIEW_ANSWER_SAVED, "next": False}


# ---------------------------------------------------------------------------
# 结束：四维报告 + 训练待办（不改五维等级）
# ---------------------------------------------------------------------------


def finish_interview(
    session: Session, session_id: str, owner_key: str
) -> dict:
    """生成四维面试报告与训练待办（§8.4）。

    报告独立存 TcaInterviewReport；个人五维等级一律不动。
    """
    sess = _owned_session(session, session_id, owner_key)
    questions = TcaQuestionRepository.list_by_session(session, sess.session_id)
    digest_parts: list[str] = []
    for q in questions:
        attempts = TcaQuestionAttemptRepository.list_by_question(session, q.question_id)
        for a in attempts:
            evaluation = _loads(a.evaluation, {})
            digest_parts.append(
                f"题 {q.question_id}（{q.knowledge_id}）：\n"
                f"- 用户原文：{(a.raw_answer or '')[:600]}\n"
                f"- 缺口标记：{evaluation.get('is_gap', False)}"
            )
    if not digest_parts:
        raise ValueError("没有作答记录，不能生成面试报告")

    if not settings.tca_assess_enabled:
        raise RuntimeError("LLM 不可用，无法生成四维报告")

    from app.core.llm_factory import build_chat_llm

    llm = build_chat_llm(
        settings.llm_small_model,
        temperature=tca_interview.INTERVIEW_REPORT_TEMPERATURE,
        enable_thinking=False,
        max_tokens=tca_interview.INTERVIEW_REPORT_MAX_TOKENS,
        timeout=settings.llm_request_timeout,
    )
    parsed = tca_interview.parse_report_output(
        _chat(
            llm,
            tca_interview.REPORT_SYSTEM_PROMPT,
            tca_interview.build_report_prompt(
                project_name=sess.project_id, attempt_digest="\n".join(digest_parts)
            ),
        )
    )
    if parsed is None:
        raise RuntimeError("四维报告生成失败（LLM 输出不合规）")

    report = TcaInterviewReportRepository.create(
        session,
        report_id=_new_id("irpt"),
        session_id=sess.session_id,
        owner_key=owner_key,
        project_id=sess.project_id,
        knowledge_ids=sess.knowledge_ids,
        dimension_scores=_dumps(parsed["dimension_scores"]),
        notes=parsed["notes"],
        todos=_dumps(parsed["todos"]),
        created_at=_now(),
    )
    TcaAssessmentSessionRepository.update_fields(
        sess, status=INTERVIEW_REPORT_READY, ended_at=_now()
    )
    session.commit()
    return _report_out(report, parsed)


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------


def get_interview_state(session: Session, session_id: str, owner_key: str) -> dict:
    sess = _owned_session(session, session_id, owner_key)
    question = _current_question(session, sess)
    attempts = TcaQuestionAttemptRepository.list_by_session(session, sess.session_id, limit=50)
    return {
        "session_id": sess.session_id,
        "mode": sess.mode,
        "status": sess.status,
        "knowledge_ids": _loads(sess.knowledge_ids, []),
        "current_question": _question_brief(question) if question else None,
        "attempts": [_attempt_out(a) for a in attempts],
    }


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _current_question(session: Session, sess: TcaAssessmentSession) -> TcaQuestion | None:
    if not sess.current_question_id:
        return None
    return TcaQuestionRepository.get_by_question_id(session, sess.current_question_id)


def _next_knowledge(
    session: Session, sess: TcaAssessmentSession
) -> TcaKnowledgePoint | None:
    """按会话知识点顺序推进；全部答完返回 None。"""
    kids = _loads(sess.knowledge_ids, [])
    answered_kids = {
        q.knowledge_id
        for q in TcaQuestionRepository.list_by_session(session, sess.session_id)
        if q.answered
    }
    for kid in kids:
        if kid not in answered_kids:
            kp = TcaKnowledgePointRepository.get_by_knowledge_id(session, kid)
            if kp is not None:
                return kp
    return None


def _question_brief(question: TcaQuestion | None) -> dict | None:
    if question is None:
        return None
    return {
        "question_id": question.question_id,
        "knowledge_id": question.knowledge_id,
        "question_type": question.question_type,
        "stem": question.stem,
    }


def _attempt_out(attempt: TcaQuestionAttempt, *, duplicate_of: bool = False) -> dict:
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


def _report_out(report: TcaInterviewReport, parsed: dict) -> dict:
    return {
        "report_id": report.report_id,
        "session_id": report.session_id,
        "knowledge_ids": _loads(report.knowledge_ids, []),
        "dimension_scores": parsed["dimension_scores"],
        "notes": parsed["notes"],
        "todos": parsed["todos"],
        "created_at": report.created_at.isoformat() if report.created_at else "",
    }


def _chat(llm, system_prompt: str, user_msg: str) -> str:
    """LLM 对话：系统提示词与用户消息都要发送（验收报告 P0-3）。"""
    try:
        result = llm.invoke(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_msg},
            ]
        )
        return result.content if hasattr(result, "content") else str(result)
    except Exception:
        raise
