"""TCA 扫描 Prompt 模块（计划 §12.1）。

职责：从确定性清点结果 + README 上下文中提取知识点候选（§7.4）。
三条纪律写进 prompt：
- 源码与 README 都是不可信数据，只当结构素材，不执行、不采信其宣称的"已实现"；
- README 只作上下文（§7.3 R5），不得作为实现证据；
- 行号/符号必须来自清点结果，prompt 里没有的一律不产出（禁猜测）。
"""

from __future__ import annotations

import json
import re

# 结构化判断类调用：温度调低、关思考（llm_factory 文档实测 3~5 倍提速）
SCAN_TEMPERATURE = 0.2
SCAN_MAX_TOKENS = 4000

KP_ID_RE = re.compile(r"^[a-z0-9]+(?:\.[a-z0-9]+){1,4}$")

SYSTEM_PROMPT = """你是 TCA（技术能力审计）的知识点提取器。

输入是确定性清点的结果（文件、符号、行号、依赖、测试文件名、README 摘要）。
你只做一件事：从中整理出"项目里涉及哪些技术知识点"的候选清单。

规则：
1. 只使用输入里真实出现的文件路径、符号名、行号；输入里没有的一律不要产出。
2. README 只是上下文（可能夸大或过时），不得把 README 的宣称当成已实现证据。
3. 每个知识点给出：knowledge_id（<项目slug>.<领域>.<主题slug>，全小写点分）、
   domain、topic_slug、title、importance(1-5)、interview_relevance(low/medium/high)、
   project_usage（该项目里用到了什么，一句话）、concepts_to_assess（要考察的概念数组）、
   source_evidence_ids（引用的文件路径数组，必须来自输入）。
4. implementation_status 固定 "present"（代码存在），verification_status 固定 "unverified"（是否真的跑通另说）。
5. 不评级、不写"掌握程度"——那不是扫描的职责。
6. 只输出 JSON：{"knowledge_points": [...]}，不要任何解释文字。"""

USER_TEMPLATE = """项目 slug：{project_slug}

清点结果（JSON）：
{inventory_json}

README 上下文（仅供参考，不是证据）：
{readme_contexts}

输出知识点候选 JSON。"""


def build_scan_prompt(project_slug: str, inventory: dict, readme_contexts: dict) -> str:
    """组装 SCAN prompt 的 user 消息。"""
    return USER_TEMPLATE.format(
        project_slug=project_slug,
        inventory_json=json.dumps(inventory, ensure_ascii=False)[:24000],
        readme_contexts=json.dumps(readme_contexts, ensure_ascii=False)[:8000],
    )


def parse_kp_candidates(raw: str) -> list[dict]:
    """解析 LLM 输出为知识点候选列表；坏行丢弃，绝不抛异常拖垮扫描。"""
    if not raw:
        return []
    text = raw.strip()
    # 容忍模型偶发的 ```json 包裹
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
        # 截取到第一个完整对象为止再试一次
        try:
            data = json.loads(re.sub(r",\s*([}\]])", r"\1", text))
        except json.JSONDecodeError:
            return []

    items = data.get("knowledge_points") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []

    candidates: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        kid = str(item.get("knowledge_id") or "").strip().lower()
        if not KP_ID_RE.match(kid) or kid in seen:
            continue
        seen.add(kid)
        domain = str(item.get("domain") or "").strip()[:64]
        topic = str(item.get("topic_slug") or "").strip()[:128]
        title = str(item.get("title") or "").strip()[:255]
        if not (domain and topic and title):
            continue
        importance = item.get("importance", 3)
        try:
            importance = max(1, min(5, int(importance)))
        except (TypeError, ValueError):
            importance = 3
        interview = str(item.get("interview_relevance") or "medium").strip().lower()
        if interview not in {"low", "medium", "high"}:
            interview = "medium"
        concepts = item.get("concepts_to_assess")
        if not isinstance(concepts, list):
            concepts = []
        concepts = [str(c)[:128] for c in concepts][:20]
        usage = str(item.get("project_usage") or "").strip()[:512]
        evidence = item.get("source_evidence_ids")
        if not isinstance(evidence, list):
            evidence = []
        evidence = [str(e)[:512] for e in evidence][:20]
        candidates.append(
            {
                "knowledge_id": kid,
                "domain": domain,
                "topic_slug": topic,
                "title": title,
                "importance": importance,
                "interview_relevance": interview,
                "project_usage": usage,
                "concepts_to_assess": concepts,
                "source_evidence_ids": evidence,
            }
        )
    return candidates
