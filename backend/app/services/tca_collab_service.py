"""AI-COLLAB 服务（计划 §15 Phase 7）。

任务类型：需求拆解 / 技术方案比较 / AI 生成代码审查 / 测试设计与结果核对 /
纠错证据与最终贡献说明。纪律：
- 依赖真实案例/代码/测试证据，Prompt 熟练度不能单独得高等级；
- LLM 失败不伪造输出：保留输入、标记 pending、记录错误，人工重试；
- 贡献说明与案例报告汇总人工核对过的任务证据。
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.core.config import settings
from app.prompts import tca_collab
from app.repositories import (
    TcaCollabSessionRepository,
    TcaCollabTaskRepository,
    TcaEvidenceRepository,
    TcaKnowledgePointRepository,
    TcaProjectRepository,
)

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _loads(raw: str | None, default: list) -> list:
    try:
        value = json.loads(raw or "[]")
        return value if isinstance(value, list) else default
    except json.JSONDecodeError:
        return default


def create_collab(
    session: Session,
    project_id: str,
    owner_key: str,
    topic: str,
) -> dict:
    """创建 AI-COLLAB 会话（§15 Phase 7）：必须挂真实项目。"""
    project = TcaProjectRepository.get_by_project_id(session, project_id)
    if project is None or (owner_key != "*" and project.owner_key != owner_key):
        raise LookupError(f"项目不存在：{project_id}")

    collab = TcaCollabSessionRepository.create(
        session,
        collab_id=_new_id("collab"),
        owner_key=owner_key,
        project_id=project.project_id,
        topic=topic.strip()[:255],
        status="open",
        created_at=_now(),
        updated_at=_now(),
    )
    return _collab_out(collab)


def add_task(
    session: Session,
    collab_id: str,
    owner_key: str,
    task_type: str,
    input_markdown: str,
) -> dict:
    """登记任务并 LLM 辅助生成；LLM 失败保留输入、标记 pending（§12.4 同款）。"""
    if task_type not in tca_collab.TASK_TYPES:
        raise ValueError(
            f"任务类型非法：{task_type}（允许 {', '.join(tca_collab.TASK_TYPES)}）"
        )
    collab = TcaCollabSessionRepository.get_by_collab_id(session, collab_id)
    if collab is None or (owner_key != "*" and collab.owner_key != owner_key):
        raise LookupError(f"AI-COLLAB 会话不存在：{collab_id}")

    input_text = (input_markdown or "").strip()
    if not input_text:
        raise ValueError("任务输入材料不能为空")

    task = TcaCollabTaskRepository.create(
        session,
        task_id=_new_id("ctask"),
        collab_id=collab_id,
        task_type=task_type,
        input_markdown=input_text,
        output_markdown="",
        evidence_refs="[]",
        status="pending",
        error="",
        created_at=_now(),
        updated_at=_now(),
    )

    if not settings.tca_collab_enabled:
        task.error = "AI-COLLAB 已关闭（tca_collab_enabled=false），仅保存输入"
        task.status = "pending"
        session.commit()
        return _task_out(task)

    output, refs, error = _generate(
        session, collab.project_id, owner_key, task_type, input_text
    )
    if output is None:
        task.error = (error or "LLM 生成失败")[:500]
        task.status = "pending"
    else:
        task.output_markdown = output
        task.evidence_refs = json.dumps(refs, ensure_ascii=False)
        task.status = "generated"
        task.error = ""
    session.commit()
    return _task_out(task)


def _generate(
    session: Session,
    project_id: str,
    owner_key: str,
    task_type: str,
    input_text: str,
) -> tuple[str | None, list[str], str | None]:
    """调用 LLM 生成任务输出；返回 (output, refs, error)。"""
    try:
        from app.core.llm_factory import build_chat_llm

        llm = build_chat_llm(
            settings.llm_model,
            temperature=tca_collab.TEMPERATURE,
            enable_thinking=False,
            max_tokens=tca_collab.MAX_TOKENS,
            timeout=settings.llm_request_timeout,
        )
        project = TcaProjectRepository.get_by_project_id(session, project_id)
        evidence_rows = [
            {
                "file_path": e.file_path,
                "symbol": e.symbol,
                "line_start": e.line_start,
                "line_end": e.line_end,
                "evidence_type": e.evidence_type,
            }
            for e in TcaEvidenceRepository.list_by_project(
                session, project_id, owner_key, limit=12
            )
            if e.file_path
        ]
        kp_rows = TcaKnowledgePointRepository.list_by_project(
            session, project_id, owner_key, review_status="confirmed", limit=5
        )
        user_prompt = tca_collab.build_task_prompt(
            task_type=task_type,
            project_name=project.name if project else project_id,
            knowledge_title="；".join(kp.title for kp in kp_rows) or "（未确认知识点）",
            input_markdown=input_text,
            evidence=evidence_rows,
        )
        raw = llm.invoke(
            [
                {"role": "system", "content": tca_collab.SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ]
        )
        text = getattr(raw, "content", raw)
        if isinstance(text, list):
            text = " ".join(
                str(getattr(m, "content", m) if not isinstance(m, str) else m)
                for m in text
            )
        parsed = tca_collab.parse_collab_output(str(text))
        if parsed is None:
            return None, [], "LLM 输出无法解析为结构化结果"
        return parsed["output_markdown"], parsed["evidence_refs"], None
    except Exception as exc:  # noqa: BLE001 LLM 失败不伪造输出
        logger.warning("TCA AI-COLLAB 生成失败（%s）：%s", type(exc).__name__, exc)
        return None, [], f"{type(exc).__name__}: {exc}"[:500]


def confirm_task(session: Session, task_id: str, owner_key: str) -> dict:
    """人工核对任务（§15 Phase 7：真实案例核对后才进贡献说明）。"""
    task = TcaCollabTaskRepository.get_by_task_id(session, task_id)
    if task is None:
        raise LookupError(f"任务不存在：{task_id}")
    collab = TcaCollabSessionRepository.get_by_collab_id(session, task.collab_id)
    if collab is None or (owner_key != "*" and collab.owner_key != owner_key):
        raise LookupError(f"任务不存在：{task_id}")
    if task.status != "generated":
        raise ValueError("任务尚未生成输出，无法核对（先重试生成）")
    task.status = "confirmed"
    task.updated_at = _now()
    session.commit()
    return _task_out(task)


def retry_task(session: Session, task_id: str, owner_key: str) -> dict:
    """重试生成（LLM 失败恢复）：保留既有输入，重新调用 LLM。"""
    task = TcaCollabTaskRepository.get_by_task_id(session, task_id)
    if task is None:
        raise LookupError(f"任务不存在：{task_id}")
    collab = TcaCollabSessionRepository.get_by_collab_id(session, task.collab_id)
    if collab is None or (owner_key != "*" and collab.owner_key != owner_key):
        raise LookupError(f"任务不存在：{task_id}")

    task.status = "pending"
    task.error = ""
    output, refs, error = _generate(
        session, collab.project_id, owner_key, task.task_type, task.input_markdown
    )
    if output is None:
        task.error = (error or "LLM 生成失败")[:500]
    else:
        task.output_markdown = output
        task.evidence_refs = json.dumps(refs, ensure_ascii=False)
        task.status = "generated"
    session.commit()
    return _task_out(task)


def finalize_contribution(session: Session, collab_id: str, owner_key: str) -> dict:
    """汇总人工核对过的任务生成最终贡献说明（§15 Phase 7）。"""
    collab = TcaCollabSessionRepository.get_by_collab_id(session, collab_id)
    if collab is None or (owner_key != "*" and collab.owner_key != owner_key):
        raise LookupError(f"AI-COLLAB 会话不存在：{collab_id}")

    tasks = TcaCollabTaskRepository.list_by_collab(session, collab_id)
    confirmed = [t for t in tasks if t.status == "confirmed"]
    pending = [t for t in tasks if t.status != "confirmed"]
    if not confirmed:
        raise ValueError("尚无人工核对过的任务，不能生成贡献说明")

    lines = [
        f"# 最终贡献说明 · {collab.topic or collab.project_id}",
        "",
        f"- 会话：`{collab.collab_id}`；项目：`{collab.project_id}`",
        f"- 人工核对任务数：{len(confirmed)}；待处理：{len(pending)}",
        "",
    ]
    for idx, task in enumerate(confirmed, start=1):
        refs = _loads(task.evidence_refs, [])
        lines += [
            f"## 任务 {idx}：{tca_collab.TASK_LABELS.get(task.task_type, task.task_type)}",
            "",
            f"- task_id：`{task.task_id}`",
            f"- 证据引用：{('; '.join(refs)) if refs else '（未附证据，不得据此评定等级）'}",
            "",
            "```markdown",
            task.output_markdown,
            "```",
            "",
        ]
    collab.contribution_statement = "\n".join(lines)
    collab.status = "done"
    collab.updated_at = _now()
    session.commit()
    return _collab_out(collab)


def list_tasks(session: Session, collab_id: str, owner_key: str) -> list[dict]:
    collab = TcaCollabSessionRepository.get_by_collab_id(session, collab_id)
    if collab is None or (owner_key != "*" and collab.owner_key != owner_key):
        raise LookupError(f"AI-COLLAB 会话不存在：{collab_id}")
    return [_task_out(t) for t in TcaCollabTaskRepository.list_by_collab(session, collab_id)]


def list_collabs(session: Session, owner_key: str) -> list[dict]:
    """当前用户的 AI-COLLAB 会话列表。"""
    return [
        _collab_out(c)
        for c in TcaCollabSessionRepository.list_by_owner(session, owner_key)
    ]


def _collab_out(collab: object) -> dict:
    return {
        "collab_id": collab.collab_id,
        "project_id": collab.project_id,
        "topic": collab.topic,
        "status": collab.status,
        "contribution_statement": collab.contribution_statement,
        "created_at": collab.created_at.isoformat() if collab.created_at else "",
        "updated_at": collab.updated_at.isoformat() if collab.updated_at else "",
    }


def _task_out(task: object) -> dict:
    return {
        "task_id": task.task_id,
        "collab_id": task.collab_id,
        "task_type": task.task_type,
        "input_markdown": task.input_markdown,
        "output_markdown": task.output_markdown,
        "evidence_refs": _loads(task.evidence_refs, []),
        "status": task.status,
        "error": task.error,
        "created_at": task.created_at.isoformat() if task.created_at else "",
        "updated_at": task.updated_at.isoformat() if task.updated_at else "",
    }
