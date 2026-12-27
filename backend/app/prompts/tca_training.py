"""TCA TRAIN 训练 Prompt 模块（计划 §12.1 tca_training_prompt / §8.3）。

核心纪律（§8.3 / §4.10）：
- 根据具体缺口解释原理、引用已确认源码、安排代码阅读与最小练习；
- 学习材料显示时记录 exposure（H4）；
- 学习结束必须以新变式复测，TRAIN 本身不自动升级；
- 讲解与评分分开：AI 讲解不产生独立掌握证据。
"""

from __future__ import annotations

import json
import re

TRAIN_TEACH_TEMPERATURE = 0.3
TRAIN_TEACH_MAX_TOKENS = 3000
TRAIN_PLAN_TEMPERATURE = 0.2
TRAIN_PLAN_MAX_TOKENS = 2000

TEACH_SYSTEM_PROMPT = """你是 TCA（技术能力审计）的训练讲解官。

任务：针对用户在某知识点上的具体缺口，给出结构化讲解。

规则：
1. 只讲解给定缺口相关的原理；引用已确认的项目源码（file:symbol:line），不得编造证据。
2. 讲解末尾安排：一段代码阅读任务 + 一个最小练习（可独立完成、可验证）。
3. 不评级、不下结论「用户已掌握」；掌握与否由后续变式复测验证。
4. 输出 JSON：{"principle": "...", "code_reading": {"file": "...", "symbols": [...]},
   "exercise": {"title": "...", "task": "...", "verify_hint": "..."},
   "source_refs": ["file:symbol:line", ...]}，不要任何解释文字。"""

TEACH_USER_TEMPLATE = """项目：{project_name}
知识点：{knowledge_title}
knowledge_id：{knowledge_id}
缺口与误区（来自此前评估，只讲这些）：
{gaps}
项目证据（只能引用这些）：
{evidence}

生成讲解 JSON。"""


PLAN_SYSTEM_PROMPT = """你是 TCA（技术能力审计）的学习计划设计官。

任务：把一组知识点的缺口整理成可执行的学习计划。

规则：
1. 每个知识点生成按序步骤：teach（讲解）→ read（代码阅读）→ practice（最小练习）→ retest（变式复测）。
2. 只使用给定的缺口与知识点；不得虚构未观察到的缺口。
3. retest 必须强调用未暴露的新变式，不重复原题。
4. 输出 JSON：{"plan_title": "...", "steps": [{"step_id": "...",
   "kind": "teach|read|practice|retest", "knowledge_id": "...",
   "title": "...", "rationale": "..."}]}，不要任何解释文字。"""

PLAN_USER_TEMPLATE = """owner 的知识点与缺口（来自评估报告/面试待办）：
{knowledge_gaps}

生成学习计划 JSON（按知识点顺序，teach→read→practice→retest）。"""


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


def build_teach_prompt(
    *,
    project_name: str,
    knowledge_title: str,
    knowledge_id: str,
    gaps: str,
    evidence: list[dict],
) -> str:
    """组装 TRAIN 讲解 prompt 的 user 消息。"""
    return TEACH_USER_TEMPLATE.format(
        project_name=project_name,
        knowledge_title=knowledge_title,
        knowledge_id=knowledge_id,
        gaps=(gaps or "")[:3000],
        evidence=json.dumps(evidence[:20], ensure_ascii=False)[:3000],
    )


def parse_teach_output(raw: str) -> dict | None:
    """解析讲解 JSON；坏输出 None。"""
    data = _loads_lenient(raw)
    if not data:
        return None
    principle = str(data.get("principle") or "").strip()
    if not principle:
        return None
    exercise = data.get("exercise") if isinstance(data.get("exercise"), dict) else {}
    reading = data.get("code_reading") if isinstance(data.get("code_reading"), dict) else {}
    return {
        "principle": principle[:8000],
        "code_reading": {
            "file": str(reading.get("file") or "")[:500],
            "symbols": [str(s)[:200] for s in (reading.get("symbols") or [])][:10],
        },
        "exercise": {
            "title": str(exercise.get("title") or "最小练习")[:200],
            "task": str(exercise.get("task") or "")[:2000],
            "verify_hint": str(exercise.get("verify_hint") or "")[:500],
        },
        "source_refs": [str(r)[:300] for r in (data.get("source_refs") or [])][:10],
    }


def build_plan_prompt(*, knowledge_gaps: str) -> str:
    """组装学习计划 prompt 的 user 消息。"""
    return PLAN_USER_TEMPLATE.format(knowledge_gaps=(knowledge_gaps or "")[:6000])


def parse_plan_output(raw: str) -> dict | None:
    """解析学习计划 JSON；坏输出 None。"""
    data = _loads_lenient(raw)
    if not data:
        return None
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        return None
    cleaned: list[dict] = []
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        kind = str(step.get("kind") or "").strip()
        if kind not in {"teach", "read", "practice", "retest"}:
            continue
        kid = str(step.get("knowledge_id") or "").strip()
        if not kid:
            continue
        cleaned.append(
            {
                "step_id": str(step.get("step_id") or f"step-{idx + 1}")[:64],
                "kind": kind,
                "knowledge_id": kid[:128],
                "title": str(step.get("title") or kind)[:200],
                "rationale": str(step.get("rationale") or "")[:500],
            }
        )
    if not cleaned:
        return None
    return {
        "plan_title": str(data.get("plan_title") or "学习计划")[:200],
        "steps": cleaned,
    }
