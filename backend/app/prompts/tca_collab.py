"""AI-COLLAB prompt 与输出解析（计划 §15 Phase 7）。

任务类型：
- requirement_breakdown 需求拆解；
- solution_compare 技术方案比较；
- code_review AI 生成代码审查；
- test_design 测试设计与结果核对；
- correction_evidence 纠错证据与最终贡献说明。

纪律：
- 依赖真实案例/代码/测试证据，Prompt 熟练度不能单独得高等级；
- LLM 失败不伪造输出：保留输入、标记 pending，人工重试。
"""

from __future__ import annotations

import json
import re

SYSTEM_PROMPT = (
    "你是 Technical Competency Auditor 的 AI-COLLAB 助手。"
    "你协助需求拆解、技术方案比较、AI 生成代码审查、测试设计与结果核对、纠错证据整理。"
    "所有结论必须引用真实代码文件与行号、测试输出或可核对的证据；"
    "没有证据时明确写「证据不足」，不得用 Prompt 熟练度或泛泛而谈冒充能力证明。"
    "输出严格为 JSON：{\"output_markdown\": \"...\", \"evidence_refs\": [\"...\"]}。"
)

TASK_TYPES = (
    "requirement_breakdown",
    "solution_compare",
    "code_review",
    "test_design",
    "correction_evidence",
)

TASK_LABELS = {
    "requirement_breakdown": "需求拆解",
    "solution_compare": "技术方案比较",
    "code_review": "AI 生成代码审查",
    "test_design": "测试设计与结果核对",
    "correction_evidence": "纠错证据与最终贡献说明",
}

MAX_TOKENS = 2048
TEMPERATURE = 0.2


def build_task_prompt(
    task_type: str,
    project_name: str,
    knowledge_title: str,
    input_markdown: str,
    evidence: list[dict] | None = None,
) -> str:
    """构造单任务 prompt：任务类型 + 输入材料 + 证据清单（§12.1 同款纪律）。"""
    evidence_rows = evidence or []
    evidence_text = (
        "无"
        if not evidence_rows
        else "\n".join(
            f"- {e.get('file_path', '')}:{e.get('line_start', '?')}-{e.get('line_end', '?')} "
            f"{e.get('symbol', '')}（{e.get('evidence_type', '')}）"
            for e in evidence_rows[:12]
        )
    )
    return (
        f"## 任务类型\n{TASK_LABELS.get(task_type, task_type)}\n\n"
        f"## 项目\n{project_name}\n\n"
        f"## 关联知识点\n{knowledge_title}\n\n"
        f"## 输入材料（用户提供）\n{input_markdown or '（空）'}\n\n"
        f"## 可引用证据（SCAN 已核实的代码事实）\n{evidence_text}\n\n"
        "请完成该任务：结论必须落到上述证据或测试输出；引用真实文件与行号；"
        "证据不足时如实说明。输出 JSON："
        '{"output_markdown": "...", "evidence_refs": ["文件:行号", ...]}。'
    )


def parse_collab_output(text: str) -> dict | None:
    """解析 LLM 输出为 {output_markdown, evidence_refs}；解析失败返回 None。"""
    if not text or not text.strip():
        return None
    candidate = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", candidate, re.S)
    if fence:
        candidate = fence.group(1)
    else:
        brace = candidate.find("{")
        if brace >= 0:
            candidate = candidate[brace:]

    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        # 兜底：首行 JSON 对象可能被截断，取第一个完整对象
        try:
            decoder = json.JSONDecoder()
            data, _ = decoder.raw_decode(candidate.lstrip())
        except ValueError:
            return None

    if not isinstance(data, dict):
        return None
    output = str(data.get("output_markdown") or "").strip()
    refs = data.get("evidence_refs")
    if not output:
        return None
    if not isinstance(refs, list):
        refs = []
    return {
        "output_markdown": output,
        "evidence_refs": [str(r) for r in refs if str(r).strip()][:20],
    }
