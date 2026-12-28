"""TCA RETEST 复测服务（计划 §9.3 / §10.4）。

纪律：
- 已暴露题必须改变条件、边界、故障或推导对象，重复原题不算独立新证据；
- 新题记录自己的 question_id 与 variant_of 链接；
- 读取原题 exposure；历史证据只追加不覆盖，不修改旧题/旧 attempt/旧报告。
"""

from __future__ import annotations

import json
import logging
import uuid

from sqlalchemy.orm import Session

from app.core.config import settings
from app.prompts import tca_retest
from app.repositories import (
    TcaAssessmentSession,
    TcaAssessmentSessionRepository,
    TcaKnowledgePoint,
    TcaKnowledgePointRepository,
    TcaProject,
    TcaProjectRepository,
    TcaQuestionAttemptRepository,
    TcaQuestionRepository,
    TcaTeachingEventRepository,
)

logger = logging.getLogger(__name__)

RETEST_SESSION_CREATED = "retest_created"
RETEST_QUESTION_READY = "retest_question_ready"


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


def _prior_gaps(session: Session, knowledge_id: str) -> str:
    """汇总该知识点此前作答的缺口与误区（供变式设计参考）。"""
    gaps: list[str] = []
    for q in TcaQuestionRepository.list_by_knowledge(session, knowledge_id, limit=20):
        for a in TcaQuestionAttemptRepository.list_by_question(session, q.question_id, limit=10):
            evaluation = _loads(a.evaluation, {})
            for gap in evaluation.get("gaps", []):
                if gap and gap not in gaps:
                    gaps.append(str(gap)[:300])
    return "\n".join(gaps[:12])


def _exposure_summary(session: Session, knowledge_id: str) -> dict:
    """读取原题 exposure（§9.3）：答案暴露与 H 级别决定复测必须变式。

    讲解事件（TRAIN 讲解被用户看到）同样计入 H4 暴露：看过讲解后
    复述原题也不算独立新证据（§4.9）。
    """
    exposed_questions: list[str] = []
    help_levels: list[str] = []
    for q in TcaQuestionRepository.list_by_knowledge(session, knowledge_id, limit=20):
        for a in TcaQuestionAttemptRepository.list_by_question(session, q.question_id, limit=10):
            help_levels.append(a.help_level)
            if a.answer_exposure in {"yes", "unknown"}:
                exposed_questions.append(q.question_id)
    for teaching in TcaTeachingEventRepository.list_by_knowledge(
        session, knowledge_id, limit=50
    ):
        if teaching.seen:
            help_levels.append("H4")
    return {
        "exposed_question_ids": exposed_questions,
        "help_levels": help_levels,
        "must_vary": bool(exposed_questions) or any(h in {"H2", "H3", "H4"} for h in help_levels),
    }


def create_retest(
    session: Session,
    prior_session: TcaAssessmentSession,
    owner_key: str,
    *,
    knowledge_id: str | None = None,
) -> TcaAssessmentSession:
    """基于既有 ASSESS 会话创建 RETEST 会话并准备变式题（§9.3）。

    - 只复测已确认 KP；
    - 若原题已暴露（answer_exposure yes/unknown 或 H2+ 提示），强制变式：
      新题必须改变条件/边界/故障/推导对象，重复原题不算独立新证据；
    - 新题记录 variant_of 链接；旧题/旧 attempt/旧报告不动。
    """
    if prior_session.mode != "ASSESS":
        raise ValueError("RETEST 只能基于 ASSESS 会话创建")

    kp: TcaKnowledgePoint | None = None
    target_id = knowledge_id
    if target_id is None:
        kids = _loads(prior_session.knowledge_ids, [])
        if not kids:
            raise ValueError("原会话没有知识点，无法复测")
        target_id = kids[0]
    kp = TcaKnowledgePointRepository.get_by_knowledge_id(session, target_id)
    if kp is None or (owner_key != "*" and kp.owner_key != owner_key):
        raise ValueError("知识点不存在或不属于当前用户")
    if kp.review_status != "confirmed":
        raise ValueError("知识点未确认，不能复测")

    prior_questions = TcaQuestionRepository.list_by_knowledge(session, target_id, limit=20)
    prior_stem = ""
    original_question_id = ""
    for q in reversed(prior_questions):
        attempts = TcaQuestionAttemptRepository.list_by_question(session, q.question_id)
        if any(
            _loads(a.evaluation, {}).get("dimension_scores", {}).get("principle") is not None
            or _loads(a.evaluation, {}).get("claims")
            for a in attempts
        ):
            prior_stem = q.stem
            original_question_id = q.question_id
            break

    project = TcaProjectRepository.get_by_project_id(session, prior_session.project_id)
    sess = TcaAssessmentSessionRepository.create(
        session,
        session_id=_new_id("sess"),
        project_id=prior_session.project_id,
        owner_key=owner_key,
        mode="RETEST",
        status=RETEST_SESSION_CREATED,
        conditions=prior_session.conditions,
        allowed_materials=prior_session.allowed_materials,
        use_history=True,
        knowledge_ids=_dumps([target_id]),
        scan_baseline=prior_session.scan_baseline,
        started_at=_now(),
    )

    _prepare_retest(
        session,
        sess,
        project,
        kp,
        target_id=target_id,
        prior_stem=prior_stem,
        original_question_id=original_question_id,
    )
    session.flush()
    return sess


def create_retest_for_knowledge(
    session: Session,
    project: TcaProject,
    knowledge_id: str,
    owner_key: str,
    *,
    conditions: str = "closed",
) -> TcaAssessmentSession:
    """TRAIN 侧变式复测入口（§8.3）：不依赖既有 ASSESS 会话。

    学习结束后必须以新变式复测：读取该 KP 的 exposure/讲解历史，
    已暴露（看过讲解或答案）必须生成真正改变条件/故障/推导对象的变式。
    """
    kp = TcaKnowledgePointRepository.get_by_knowledge_id(session, knowledge_id)
    if kp is None or (owner_key != "*" and kp.owner_key != owner_key):
        raise ValueError("知识点不存在或不属于当前用户")
    if kp.review_status != "confirmed":
        raise ValueError("知识点未确认，不能复测")

    sess = TcaAssessmentSessionRepository.create(
        session,
        session_id=_new_id("sess"),
        project_id=project.project_id,
        owner_key=owner_key,
        mode="RETEST",
        status=RETEST_SESSION_CREATED,
        conditions=conditions,
        allowed_materials="[]",
        use_history=False,
        knowledge_ids=_dumps([knowledge_id]),
        scan_baseline="",
        started_at=_now(),
    )
    prior_questions = TcaQuestionRepository.list_by_knowledge(session, knowledge_id)
    original_question_id = prior_questions[-1].question_id if prior_questions else ""
    prior_stem = prior_questions[-1].stem if prior_questions else ""
    _prepare_retest(
        session,
        sess,
        project,
        kp,
        target_id=knowledge_id,
        prior_stem=prior_stem,
        original_question_id=original_question_id,
    )
    session.flush()
    return sess


def _prepare_retest(
    session: Session,
    sess: TcaAssessmentSession,
    project: TcaProject | None,
    kp: TcaKnowledgePoint,
    *,
    target_id: str,
    prior_stem: str,
    original_question_id: str,
) -> None:
    """生成变式题并挂到 RETEST 会话（§9.3）。失败抛 ValueError。"""
    variant = _generate_variant(
        session,
        sess,
        project,
        kp,
        prior_stem=prior_stem,
        original_question_id=original_question_id,
        prior_gaps=_prior_gaps(session, target_id),
        must_vary=True,
    )
    if variant is None:
        raise ValueError(
            "变式题生成失败（LLM 不可用或输出不合规）；RETEST 会话已创建但未出题，"
            "可稍后重试。已暴露原题不会直接重复出题。"
        )

    variant_rubric = dict(variant["rubric"])
    variant_rubric["changed_aspect"] = variant.get("changed_aspect", "")
    question = TcaQuestionRepository.create(
        session,
        question_id=variant["question_id"],
        session_id=sess.session_id,
        knowledge_id=target_id,
        project_id=sess.project_id,
        order_no=1,
        question_type=variant["question_type"],
        stem=variant["stem"],
        conditions=sess.conditions,
        coverage=variant["coverage"],
        rubric=_dumps(variant_rubric),
        rubric_status=variant["rubric"]["verification_status"],
        answered=False,
        variant_of=original_question_id,
        created_at=_now(),
    )
    TcaAssessmentSessionRepository.update_fields(
        sess,
        status=RETEST_QUESTION_READY,
        current_question_id=question.question_id,
    )


def _generate_variant(
    session: Session,
    sess: TcaAssessmentSession,
    project: TcaProject | None,
    kp: TcaKnowledgePoint,
    *,
    prior_stem: str,
    original_question_id: str,
    prior_gaps: str,
    must_vary: bool,
) -> dict | None:
    """LLM 生成变式题；服务器校验 changed_aspect 与题面不得重复原题。"""
    if not settings.tca_assess_enabled:
        return None
    try:
        from app.core.llm_factory import build_chat_llm

        llm = build_chat_llm(
            settings.llm_small_model,
            temperature=tca_retest.RETEST_TEMPERATURE,
            enable_thinking=False,
            max_tokens=tca_retest.RETEST_MAX_TOKENS,
            timeout=settings.llm_request_timeout,
        )
        user_prompt = tca_retest.build_retest_prompt(
            project_name=project.name if project else sess.project_id,
            knowledge_title=kp.title,
            knowledge_id=kp.knowledge_id,
            concepts=_loads(kp.concepts_to_assess, []),
            original_stem=prior_stem,
            prior_gaps=prior_gaps,
        )
        if must_vary:
            user_prompt += (
                "\n\n注意：原题答案已暴露或已有 H2+ 提示，本次必须生成真正改变条件的变式题，"
                "禁止复述或改写原题面。"
            )
        raw = llm.invoke(
            [
                {"role": "system", "content": tca_retest.SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ]
        )
        text = getattr(raw, "content", raw)
        if isinstance(text, list):
            text = " ".join(
                str(getattr(m, "content", m) if not isinstance(m, str) else m) for m in text
            )
        parsed = tca_retest.parse_retest_output(str(text))
        if parsed is None:
            return None
        # 服务器复核：题面不得与原题雷同（§9.3 重复原题不算独立证据）
        normalized = "".join(parsed["stem"].split()).lower()
        if normalized and normalized == "".join(prior_stem.split()).lower():
            return None
        parsed["question_id"] = _new_id("q")
        return parsed
    except Exception as exc:  # noqa: BLE001 变式生成失败不伪造题目
        logger.warning("TCA 变式题生成失败（%s）：%s", type(exc).__name__, exc)
        return None


def retest_detail(session: Session, session_id: str, owner_key: str) -> dict | None:
    """RETEST 会话详情：当前变式题面（不含 rubric）+ 原题暴露摘要。"""
    sess = TcaAssessmentSessionRepository.get_by_session_id(session, session_id)
    if sess is None or (owner_key != "*" and sess.owner_key != owner_key):
        return None
    question = None
    variant_link = ""
    if sess.current_question_id:
        row = TcaQuestionRepository.get_by_question_id(session, sess.current_question_id)
        if row is not None:
            question = {
                "question_id": row.question_id,
                "knowledge_id": row.knowledge_id,
                "order_no": row.order_no,
                "question_type": row.question_type,
                "stem": row.stem,
                "conditions": row.conditions,
                "coverage": row.coverage,
                "answered": bool(row.answered),
                "variant_of": row.variant_of,
            }
            variant_link = row.variant_of
    exposure = {}
    changed_aspect = ""
    if sess.current_question_id:
        exposure = _exposure_summary(session, _loads(sess.knowledge_ids, [""])[0])
        row = TcaQuestionRepository.get_by_question_id(session, sess.current_question_id)
        if row is not None:
            changed_aspect = _loads(row.rubric, {}).get("changed_aspect", "")
    return {
        "session_id": sess.session_id,
        "project_id": sess.project_id,
        "mode": sess.mode,
        "status": sess.status,
        "conditions": sess.conditions,
        "knowledge_ids": _loads(sess.knowledge_ids, []),
        "current_question": question,
        "variant_of": variant_link,
        "changed_aspect": changed_aspect,
        "prior_exposure": exposure,
        "started_at": sess.started_at,
        "updated_at": sess.updated_at,
    }


def level_history(session: Session, owner_key: str, knowledge_id: str) -> list[dict]:
    """某知识点的等级变化历史（§10.5 只追加）。"""
    from app.repositories import TcaLevelHistoryRepository

    rows = TcaLevelHistoryRepository.list_by_owner_and_kp(session, owner_key, knowledge_id)
    return [
        {
            "history_id": r.history_id,
            "level_from": r.level_from,
            "level_to": r.level_to,
            "reason": r.reason,
            "attempt_refs": _loads(r.attempt_refs, []),
            "changed_at": r.changed_at,
        }
        for r in rows
    ]
