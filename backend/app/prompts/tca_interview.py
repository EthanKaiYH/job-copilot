"""TCA INTERVIEW 压力面 Prompt 模块（计划 §12.1 tca_interview_prompt / §8.4）。

核心纪律（§8.4 / §4.10）：
- 不给提示、不先讲解；一轮一个主要追问；
- 用户说「不知道」时如实记缺口并推进；
- 结束后输出四维面试报告（技术正确性/项目结合度/表达清晰度/证据可信度），
  未观察到的维度标未测；报告不直接改个人五维等级。
"""

from __future__ import annotations

import json
import re

INTERVIEW_QUESTION_TEMPERATURE = 0.5
INTERVIEW_QUESTION_MAX_TOKENS = 2500
INTERVIEW_REPORT_TEMPERATURE = 0.2
INTERVIEW_REPORT_MAX_TOKENS = 3000

QUESTION_SYSTEM_PROMPT = """你是 TCA（技术能力审计）的压力面面试官。

任务：针对一个知识点提出一道开放式深挖题。

规则：
1. 只给题面，不给任何提示、讲解或参考答案；不出现会泄露待测机制答案的流程图。
2. 一轮一个主要问题；题面应要求用户结合本项目源码展开（允许按测试条件定位源码并展示分析过程），
   但不得要求死记 bug 编号、事故日期或精确参数。
3. 输出 JSON：{"question_type": "...", "coverage": "...", "stem": "..."}，不要任何解释文字。"""

QUESTION_USER_TEMPLATE = """项目：{project_name}
知识点：{knowledge_title}
knowledge_id：{knowledge_id}
待考察概念：{concepts}

生成一道压力面深挖题 JSON。"""

REPORT_SYSTEM_PROMPT = """你是 TCA（技术能力审计）的面试报告官。

任务：依据压力面中的真实作答记录，输出四维面试反馈与训练待办。

规则：
1. 四维：technical_correctness（技术正确性）、project_relevance（项目结合度）、
   expression_clarity（表达清晰度）、evidence_credibility（证据可信度），每项 0–4 分；
   没有观察到作答依据的维度给 null（未测），不得虚构分数。
2. 用户说「不知道」或未作答的部分如实记为缺口，不扣分不升级。
3. 不评级、不改五维等级；只输出面试反馈。
4. todos 每项必须引用真实 attempt 依据（attempt_id 或题面摘要）。
5. 输出 JSON：{"dimension_scores": {...}, "notes": "...",
   "todos": [{"title": "...", "knowledge_id": "...", "attempt_refs": [...]}]}，
   不要任何解释文字。"""

REPORT_USER_TEMPLATE = """项目：{project_name}
逐题作答记录（用户原文与评估摘要）：
{attempt_digest}

生成四维面试报告 JSON。"""


def _loads_lenient(text: str) -> dict | None:
    if not text:
        return None
    body = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", body, re.DOTALL)
    if fence:
        body = fence.group(1)
    else:
        brace = body.find("{")
        if brace >= 0:
            body = body[brace:]
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        try:
            data = json.loads(re.sub(r",\s*([}\]])", r"\1", body))
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def build_question_prompt(
    *,
    project_name: str,
    knowledge_title: str,
    knowledge_id: str,
    concepts: list[str],
) -> str:
    """组装压力面出题 prompt 的 user 消息。"""
    return QUESTION_USER_TEMPLATE.format(
        project_name=project_name,
        knowledge_title=knowledge_title,
        knowledge_id=knowledge_id,
        concepts=json.dumps(concepts, ensure_ascii=False)[:2000],
    )


def parse_question_output(raw: str) -> dict | None:
    """解析出题 JSON；坏输出 None。"""
    data = _loads_lenient(raw)
    if not data:
        return None
    stem = str(data.get("stem") or "").strip()
    if not stem:
        return None
    return {
        "question_type": str(data.get("question_type") or "open").strip()[:32],
        "coverage": str(data.get("coverage") or "principle").strip()[:32],
        "stem": stem[:8000],
    }


def build_report_prompt(*, project_name: str, attempt_digest: str) -> str:
    """组装四维报告 prompt 的 user 消息。"""
    return REPORT_USER_TEMPLATE.format(
        project_name=project_name,
        attempt_digest=(attempt_digest or "")[:8000],
    )


INTERVIEW_DIMENSIONS = (
    "technical_correctness",
    "project_relevance",
    "expression_clarity",
    "evidence_credibility",
)


def parse_report_output(raw: str) -> dict | None:
    """解析四维报告 JSON；坏输出 None。

    dimension_scores 每项必须是 0–4 int 或 None（未测）；非法项一律 None。
    todos 缺 attempt_refs 的项剔除（待办必须有真实回答依据）。
    """
    data = _loads_lenient(raw)
    if not data:
        return None
    raw_scores = data.get("dimension_scores")
    scores: dict[str, int | None] = {}
    if isinstance(raw_scores, dict):
        for dim in INTERVIEW_DIMENSIONS:
            value = raw_scores.get(dim)
            if isinstance(value, bool) or not isinstance(value, int):
                scores[dim] = None
            else:
                scores[dim] = value if 0 <= value <= 4 else None
    else:
        scores = {dim: None for dim in INTERVIEW_DIMENSIONS}

    todos: list[dict] = []
    raw_todos = data.get("todos")
    if isinstance(raw_todos, list):
        for todo in raw_todos:
            if not isinstance(todo, dict):
                continue
            refs = todo.get("attempt_refs")
            if not isinstance(refs, list) or not refs:
                continue  # 没有真实依据的待办不输出
            todos.append(
                {
                    "title": str(todo.get("title") or "训练待办")[:200],
                    "knowledge_id": str(todo.get("knowledge_id") or "")[:128],
                    "attempt_refs": [str(r)[:64] for r in refs][:10],
                }
            )

    return {
        "dimension_scores": scores,
        "notes": str(data.get("notes") or "")[:4000],
        "todos": todos,
    }
