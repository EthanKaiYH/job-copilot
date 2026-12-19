"""TCA RETEST 变式题生成 Prompt 模块（计划 §12.1 tca_retest_prompt / §9.3）。

核心纪律（§9.3）：
- 已暴露题必须真正改变条件、边界、故障或推导对象，重复原题不算独立新证据；
- 新题记录自己的 question_id 与 variant link；
- 逐题独立记录帮助级别；历史证据只追加不覆盖。
"""

from __future__ import annotations

import json
import re

RETEST_TEMPERATURE = 0.4
RETEST_MAX_TOKENS = 2500

SYSTEM_PROMPT = """你是 TCA（技术能力审计）的复测出题官。

任务：针对一个知识点，基于用户此前作答与暴露情况，生成一道变式复测题。

规则：
1. 必须真正改变条件、边界、故障或推导对象：换输入规模、换依赖故障、换失败路径、
   换数据形态、换业务约束等。不得换汤不换药地重复原题（同一题面复述不算独立新证据）。
2. 变式题必须仍然绑定当前项目与该知识点，允许要求用户定位源码并展示分析过程，
   但不得要求死记 bug 编号、事故日期或精确参数。
3. 题面不泄露参考答案与关键结论；rubric 独立保存，含 verification_status
   （ready/pending/disputed，没把握核验的标 pending）。
4. rubric 的 acceptable_points 必须覆盖替代解法；project_evidence 只能来自给定输入。
5. 不评级；只输出 JSON：{"question_type": "...", "coverage": "...",
   "stem": "...", "changed_aspect": "...", "rubric": {...}}，不要任何解释文字。
   changed_aspect 说明本题相对原题改变了什么（条件/边界/故障/推导对象）。"""

USER_TEMPLATE = """项目：{project_name}
知识点：{knowledge_title}
knowledge_id：{knowledge_id}
待考察概念：{concepts}
原题题面（仅用于避免重复，不得复述原题）：
{original_stem}
用户此前作答摘要（缺口与误区，据此设计变式）：
{prior_gaps}

生成一道变式复测题 JSON。"""


def build_retest_prompt(
    *,
    project_name: str,
    knowledge_title: str,
    knowledge_id: str,
    concepts: list[str],
    original_stem: str,
    prior_gaps: str,
) -> str:
    """组装 RETEST prompt 的 user 消息。"""
    return USER_TEMPLATE.format(
        project_name=project_name,
        knowledge_title=knowledge_title,
        knowledge_id=knowledge_id,
        concepts=json.dumps(concepts, ensure_ascii=False)[:2000],
        original_stem=(original_stem or "")[:3000],
        prior_gaps=(prior_gaps or "")[:3000],
    )


def parse_retest_output(raw: str) -> dict | None:
    """解析 LLM 输出为 {question_type, coverage, stem, changed_aspect, rubric}；坏输出 None。"""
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
    changed_aspect = str(data.get("changed_aspect") or "").strip()[:200]
    if not changed_aspect:
        # 没有说明改变维度：拒绝，避免「换汤不换药」的伪变式（§9.3）
        return None
    rubric = data.get("rubric") if isinstance(data.get("rubric"), dict) else {}
    from app.prompts.tca_question import _clean_rubric

    return {
        "question_type": str(data.get("question_type") or "open").strip()[:32],
        "coverage": str(data.get("coverage") or "principle").strip()[:32],
        "stem": stem[:8000],
        "changed_aspect": changed_aspect,
        "rubric": _clean_rubric(dict(rubric)),
    }
