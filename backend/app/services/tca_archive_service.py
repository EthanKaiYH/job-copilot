"""TCA 作答/讲解归档服务（Phase 6）。

按上游 question-archive.md 的要求：
- 待答题池：未作答题目按完整 question_id 恢复题面；
- 题面与参考答案分开（stem 在 TcaQuestion，rubric/参考答案独立保存）；
- 用户答案 / AI 答案 / 用户补问按来源与原文归档（source 角色）；
- 分批上传、去重追加（同一 question+source+内容哈希不重复归档）；
- 原始 Markdown 保留格式（content 原样存储，不转义）；
- 讲解笔记按 teaching-note-v2 结构生成，与 attempt/exposure 关联；
- 既有记录不覆盖（只追加，find_duplicate 命中即跳过）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.repositories.tca_repository import (
    TcaAnswerArchiveRepository,
    TcaQuestionAttemptRepository,
    TcaQuestionRepository,
    TcaTeachingEventRepository,
)

# 来源角色（按 question-archive.md）：用户原始作答 / AI 参考答案 / 用户补问
ANSWER_SOURCE_USER = "user"
ANSWER_SOURCE_AI = "ai"
ANSWER_SOURCE_USER_FOLLOWUP = "user_followup"
VALID_SOURCES = (ANSWER_SOURCE_USER, ANSWER_SOURCE_AI, ANSWER_SOURCE_USER_FOLLOWUP)

PENDING_ANSWER = "pending_answer"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{hashlib.sha256(f'{prefix}:{_now().isoformat()}'.encode()).hexdigest()[:16]}"


def _loads(value: str, default):
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, type(default)) else default
    except (TypeError, ValueError):
        return default


def _content_sha(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 待答题池与题面恢复
# ---------------------------------------------------------------------------


def pending_pool(
    session: Session, owner_key: str, project_id: str | None = None, *, limit: int = 50
) -> list[dict]:
    """待答题池（§Phase 6）：未作答题目，保持 pending_answer 状态。

    返回完整 question_id，前端按 question_id 恢复题面，不存在歧义。
    """
    from app.repositories.tca_repository import TcaAssessmentSessionRepository

    sessions = (
        TcaAssessmentSessionRepository.list_by_owner(session, owner_key, limit=200)
        if project_id is None
        else TcaAssessmentSessionRepository.list_by_project(
            session, project_id, owner_key, limit=200
        )
    )
    seen: set[str] = set()
    pool: list[dict] = []
    for sess in sessions:
        for question in TcaQuestionRepository.list_by_session(
            session, sess.session_id, limit=50
        ):
            if question.answered or question.question_id in seen:
                continue
            seen.add(question.question_id)
            pool.append(
                {
                    "question_id": question.question_id,
                    "session_id": question.session_id,
                    "knowledge_id": question.knowledge_id,
                    "project_id": question.project_id,
                    "question_type": question.question_type,
                    "stem": question.stem,
                    "conditions": question.conditions,
                    "status": PENDING_ANSWER,
                }
            )
            if len(pool) >= limit:
                return pool
    return pool


def restore_question(session: Session, question_id: str, owner_key: str) -> dict:
    """按完整 question_id 恢复题面（含参考答案的独立字段，供归档核对）。"""
    from app.repositories.tca_repository import (
        TcaAssessmentSessionRepository,
        TcaKnowledgePointRepository,
    )

    question = TcaQuestionRepository.get_by_question_id(session, question_id)
    if question is None:
        raise LookupError(f"题号不存在：{question_id}")
    sess = TcaAssessmentSessionRepository.get_by_session_id(
        session, question.session_id
    )
    if sess is None or (owner_key != "*" and sess.owner_key != owner_key):
        raise LookupError("题目不存在或不属于当前用户")
    kp = TcaKnowledgePointRepository.get_by_knowledge_id(
        session, question.knowledge_id
    )
    return {
        "question_id": question.question_id,
        "session_id": question.session_id,
        "knowledge_id": question.knowledge_id,
        "project_id": question.project_id,
        "question_type": question.question_type,
        "stem": question.stem,
        "conditions": question.conditions,
        "coverage": question.coverage,
        # 题面与参考答案分开：rubric 独立字段，恢复时不拼进题面
        "rubric": _loads(question.rubric, {}),
        "answered": bool(question.answered),
        "knowledge_title": kp.title if kp else "",
    }


# ---------------------------------------------------------------------------
# 作答归档（分批上传、去重追加、只追加）
# ---------------------------------------------------------------------------


def archive_answers(
    session: Session,
    question_id: str,
    owner_key: str,
    items: list[dict],
) -> dict:
    """批量归档作答记录（§Phase 6）。

    items: [{source: user|ai|user_followup, content: 原始 Markdown}]。
    同一 (question_id, source, content_sha) 已存在则跳过（不覆盖、不重复）。
    返回 {archived: [...], duplicates: [...], total: n}。
    """
    question = TcaQuestionRepository.get_by_question_id(session, question_id)
    if question is None:
        raise LookupError(f"题号不存在：{question_id}")

    archived: list[str] = []
    duplicates: list[str] = []
    for item in items:
        source = str(item.get("source") or "").strip()
        if source not in VALID_SOURCES:
            raise ValueError(f"来源角色非法：{source}（允许 {VALID_SOURCES}）")
        content = str(item.get("content") or "")
        if not content.strip():
            raise ValueError("归档内容为空")

        sha = _content_sha(content)
        if (
            TcaAnswerArchiveRepository.find_duplicate(
                session, question_id, source, sha
            )
            is not None
        ):
            duplicates.append(f"{source}:{sha[:8]}")
            continue

        archive = TcaAnswerArchiveRepository.create(
            session,
            archive_id=_new_id("arc"),
            owner_key=owner_key,
            question_id=question_id,
            session_id=question.session_id,
            knowledge_id=question.knowledge_id,
            source=source,
            content=content,
            content_sha=sha,
            attempt_refs="[]",
            created_at=_now(),
        )
        archived.append(archive.archive_id)
    session.commit()
    return {
        "question_id": question_id,
        "archived": archived,
        "duplicates": duplicates,
        "total": len(archived) + len(duplicates),
    }


def list_archives(session: Session, question_id: str, owner_key: str) -> list[dict]:
    """某题的归档记录（按时间与来源角色排序，原文保留）。"""
    archives = TcaAnswerArchiveRepository.list_by_question(session, question_id)
    return [
        {
            "archive_id": a.archive_id,
            "source": a.source,
            "content": a.content,
            "created_at": a.created_at.isoformat() if a.created_at else "",
        }
        for a in archives
    ]


# ---------------------------------------------------------------------------
# 讲解笔记（teaching-note-v2）
# ---------------------------------------------------------------------------


def teaching_note(session: Session, teaching_event_id: str, owner_key: str) -> str:
    """按 teaching-note-v2 结构生成讲解笔记 Markdown。

    与 attempt/exposure 关联：attempt_refs 与 exposure（seen）状态写入
    frontmatter；正文保留教学事件原文（原始 Markdown）。
    """
    event = TcaTeachingEventRepository.get_by_event_id(
        session, teaching_event_id
    )
    if event is None:
        raise LookupError(f"讲解事件不存在：{teaching_event_id}")
    if owner_key != "*" and event.owner_key != owner_key:
        raise LookupError("讲解事件不存在或不属于当前用户")

    # 关联作答：经 session 找该知识点下的 attempt
    from app.repositories.tca_repository import TcaAssessmentSessionRepository

    related: list[dict] = []
    for sess in TcaAssessmentSessionRepository.list_by_owner(
        session, owner_key, limit=100
    ):
        if sess.session_id != event.session_id:
            continue
        for att in TcaQuestionAttemptRepository.list_by_session(
            session, sess.session_id, limit=50
        ):
            if att.knowledge_id == event.knowledge_id:
                related.append(
                    {
                        "attempt_id": att.attempt_id,
                        "help_level": att.help_level,
                        "answered_at": att.answered_at.isoformat()
                        if att.answered_at
                        else "",
                    }
                )

    lines: list[str] = [
        "---",
        f"teaching_event_id: {event.event_id}",
        f"knowledge_id: {event.knowledge_id}",
        f"session_id: {event.session_id}",
        f"owner_key: {event.owner_key}",
        f"seen: {'true' if event.seen else 'false'}",
        f"exposure_recorded: {'true' if event.exposure_recorded else 'false'}",
        f"generated_at: {_now().isoformat()}",
        "note_format: teaching-note-v2",
        "---",
        "",
        "# 讲解笔记",
        "",
        "## 知识点定位",
        f"- knowledge_id: `{event.knowledge_id}`",
        f"- 来源讲解事件: `{event.event_id}`",
        "",
        "## 讲解正文（原始 Markdown）",
        "",
        event.content or "（无正文）",
        "",
        "## 关联作答（attempt）",
        "",
    ]
    if related:
        for r in related:
            lines.append(
                f"- {r['attempt_id']} · help_level={r['help_level']} · {r['answered_at']}"
            )
    else:
        lines.append("- （暂无直接关联作答）")
    lines += [
        "",
        "## 暴露记录（exposure）",
        "",
        f"- seen: {'是' if event.seen else '否'}",
        f"- exposure_recorded: {'是' if event.exposure_recorded else '否'}",
        "",
    ]
    return "\n".join(lines)
