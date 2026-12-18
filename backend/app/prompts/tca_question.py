"""TCA 题目生成 Prompt 模块（计划 §12.1 tca_question_prompt）。

生成一道主问题 + 独立参考要点（rubric）。题面绝不包含答案/关键结论（§12.3）；
rubric 必须带核验状态，pending/disputed 的要点不得用于正式评分（§4.11）。
"""

from __future__ import annotations

import json
import re

QUESTION_TEMPERATURE = 0.3
QUESTION_MAX_TOKENS = 3000

QUESTION_ID_RE = re.compile(r"^q_\d{4,}$")

SYSTEM_PROMPT = """你是 TCA（技术能力审计）的出题官。

任务：给定项目知识点（已确认）与项目证据，生成一道用于正式检测的主问题，
以及一份独立的参考要点（rubric）。

规则：
1. 一次只生成一道主问题；题面开放、先问原理或机制，不泄露参考答案、
   关键结论、会泄露待测分支的流程图或实现细节。
2. 题面必须绑定当前项目与该知识点；允许要求用户定位源码并展示分析过程，
   但不得要求死记 bug 编号、事故日期或精确参数（§4.10）。
3. rubric 独立保存，包含：
   - acceptable_points：可接受要点/替代解法（数组）；
   - project_evidence：对应项目证据（文件/符号，来自给定输入，禁编造）；
   - key_mechanisms：关键机制步骤；
   - common_misconceptions：常见误区；
   - verification_status：ready/pending/disputed（你没把握核验的标 pending）；
   - verification_scope：static 或 runtime 的区分。
4. pending/disputed 的要点不得用于扣分或升级（§4.11）。
5. 不评级；只输出 JSON：{"question_type": "...", "coverage": "...",
   "stem": "...", "rubric": {...}}，不要任何解释文字。"""

USER_TEMPLATE = """项目：{project_name}（{project_slug}）
知识点：{knowledge_title}
knowledge_id：{knowledge_id}
待考察概念：{concepts}
项目证据（仅用于出题与核验，不得写进题面）：
{evidence_json}
README 上下文（可能过时，只作背景）：
{readme_context}

生成一道主问题与独立参考要点 JSON。"""


def build_question_prompt(
    *,
    project_name: str,
    project_slug: str,
    knowledge_title: str,
    knowledge_id: str,
    concepts: list[str],
    evidence: list[dict],
    readme_context: str,
) -> str:
    """组装 Question prompt 的 user 消息。"""
    return USER_TEMPLATE.format(
        project_name=project_name,
        project_slug=project_slug,
        knowledge_title=knowledge_title,
        knowledge_id=knowledge_id,
        concepts=json.dumps(concepts, ensure_ascii=False)[:2000],
        evidence_json=json.dumps(evidence[:12], ensure_ascii=False)[:8000],
        readme_context=(readme_context or "")[:3000],
    )


def parse_question_output(raw: str) -> dict | None:
    """解析 LLM 输出为 {question_type, coverage, stem, rubric}；坏输出返回 None。"""
    if not raw:
        return None
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    else:
        brace = text.find("{")
        if brace >= 0:
            text = text[brace:]

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        try:
            data = json.loads(re.sub(r",\s*([}\]])", r"\1", text))
        except json.JSONDecodeError:
            return None
    if not isinstance(data, dict):
        return None

    stem = str(data.get("stem") or "").strip()
    if not stem:
        return None
    question_type = str(data.get("question_type") or "open").strip()[:32]
    coverage = str(data.get("coverage") or "principle").strip()[:32]
    rubric = data.get("rubric")
    if not isinstance(rubric, dict):
        rubric = {}
    rubric = _clean_rubric(rubric)
    return {
        "question_type": question_type,
        "coverage": coverage,
        "stem": stem[:8000],
        "rubric": rubric,
    }


def _clean_rubric(rubric: dict) -> dict:
    def _str_list(value, limit: int = 12, item_limit: int = 400) -> list[str]:
        if not isinstance(value, list):
            return []
        return [str(v).strip()[:item_limit] for v in value if str(v).strip()][:limit]

    status = str(rubric.get("verification_status") or "pending").strip().lower()
    if status not in {"ready", "pending", "disputed"}:
        status = "pending"
    return {
        "acceptable_points": _str_list(rubric.get("acceptable_points")),
        "project_evidence": _str_list(rubric.get("project_evidence")),
        "key_mechanisms": _str_list(rubric.get("key_mechanisms")),
        "common_misconceptions": _str_list(rubric.get("common_misconceptions")),
        "verification_status": status,
        "verification_scope": str(rubric.get("verification_scope") or "static").strip()[:16],
    }
