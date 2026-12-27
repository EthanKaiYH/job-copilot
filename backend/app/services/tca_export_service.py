"""TCA Markdown 导出（计划 §10.5 / §11.3）。

- 导出是临时视图：权威账本始终在数据库；
- report_markdown 复用 tca_assess_service 的报告构建逻辑（不另写一套结论）；
- 导出内容按 owner_key 隔离，不写进仓库或公共目录。
"""

from __future__ import annotations

import json

from sqlalchemy.orm import Session

from app.repositories import (
    TcaAssessmentSessionRepository,
    TcaProjectRepository,
)
from app.services import tca_assess_service, tca_ledger_service


def _loads(value: str, default):
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return default


def export_project_ledger(session: Session, project_id: str, owner_key: str) -> dict:
    project = TcaProjectRepository.get_by_project_id(session, project_id)
    if project is None or (owner_key != "*" and project.owner_key != owner_key):
        return {"error": "项目不存在"}
    ledger = tca_ledger_service.project_ledger(session, project, owner_key)
    lines = [
        f"# 项目知识账本：{ledger['name']}",
        "",
        f"- 项目：{ledger['slug']}（{ledger['source_type']}）",
        f"- 扫描基线：{ledger['scan_baseline'] or '（无）'}",
        f"- 知识点：{len(ledger['knowledge_points'])} 条；证据：{len(ledger['evidence'])} 条",
        "",
        "## 知识点",
        "",
        "| 知识点 | 领域 | 重要性 | 实现状态 | 验证状态 | 个人等级 |",
        "|---|---|---|---|---|---|",
    ]
    for k in ledger["knowledge_points"]:
        lines.append(
            f"| {k['title']} | {k['domain'] or '—'} | {k['importance']} | "
            f"{k['implementation_status']} | {k['verification_status']} | {k['personal_level'] or '—'} |"
        )
    lines += ["", "## 证据", ""]
    for e in ledger["evidence"]:
        lines.append(
            f"- `{e['evidence_id']}` {e['file_path']}（{e['symbol'] or ''} "
            f"L{e['line_start']}-{e['line_end']}）{e['evidence_type']}/{e['fact_status']}"
        )
    if ledger["pending_verification"]:
        lines += ["", "## 待验证", ""]
        for p in ledger["pending_verification"]:
            lines.append(f"- {p['title']}：{p['reason']}")
    return {"filename": f"tca_project_ledger_{project_id}.md", "markdown": "\n".join(lines)}


def export_personal_ledger(session: Session, owner_key: str) -> dict:
    ledger = tca_ledger_service.personal_ledger(session, owner_key)
    lines = [f"# 个人能力账本（{owner_key}）", ""]
    summary = ledger["summary"]
    lines += [
        f"- 知识点：{summary['total']} 条",
        "| 等级 | 数量 |",
        "|---|---|",
    ]
    for level in ("L0", "L1", "L2", "L3", "L4"):
        lines.append(f"| {level} | {summary['levels'].get(level, 0)} |")
    lines += ["", "## 知识点", ""]
    for item in ledger["knowledge_points"]:
        stats = item.get("attempt_stats", {})
        help_txt = ", ".join(
            f"{k}:{v}" for k, v in sorted(stats.get("help_levels", {}).items())
        ) or "—"
        lines.append(
            f"- **{item['knowledge_id']}**（{item['current_level']}，置信度 {item['confidence']}）"
            f"项目：{', '.join(item['projects']) or '—'}；attempts：{stats.get('attempts', 0)}；提示：{help_txt}"
        )
        for w in item.get("weaknesses", []):
            lines.append(f"  - 缺口：{w}")
    return {"filename": "tca_personal_ledger.md", "markdown": "\n".join(lines)}


def export_report(session: Session, session_id: str, owner_key: str) -> dict:
    """导出评估报告 Markdown：复用 tca_assess_service._build_report（§10.5 报告引用账本）。"""
    sess = TcaAssessmentSessionRepository.get_by_session_id(session, session_id)
    if sess is None or (owner_key != "*" and sess.owner_key != owner_key):
        return {"error": "会话不存在"}
    if sess.mode == "RETEST":
        return {"error": "RETEST 会话无独立报告；请导出原 ASSESS 会话报告"}
    if sess.status not in {"report_ready", "ledger_updated"}:
        return {"error": "会话尚未结束（报告未生成），不能导出报告"}
    report = tca_assess_service._build_report(session, sess)
    markdown = report.get("report_markdown") or ""
    if not markdown:
        return {"error": "报告尚未生成"}
    return {"filename": f"tca_report_{session_id}.md", "markdown": markdown}
