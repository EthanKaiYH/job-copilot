"""求职方向变体：一份事实档案 × 多个求职方向的排序与详略元数据。

设计（docs/2026-11-08-求职档案模块开发计划.md P2）：

1. **方向变体不是第二份事实。** works/projects/bullets/数字全部共用档案事实层，
   变体只回答"这个方向该突出什么、淡化什么、技能分组怎么排"。
   按方向各抽一遍事实等于 3 次 LLM 产出 3 个可能互相矛盾的版本，
   与"统一事实来源"的目标背道而驰。

2. **方向枚举与既有口径对齐。** python_backend / ai_agent / ai_fullstack 三个值
   与 docs/简历项目亮点-{Python后端,实习生三方向,AI全栈实习生}.md 的三方向文档、
   模拟面试 INTERVIEW_START_SYSTEM_PROMPT 的 direction 枚举保持同一口径。
   general（面试已有值）表示不出变体。

3. **变体由小模型产出，输入只有事实层的"骨架"**（条目名 + 技能分组名，不含 bullet
   全文）——排序决策不需要逐字事实，骨架输入把输出锁死在元数据层面，
   模型想编新事实也没有位置可写。
"""

from __future__ import annotations

import json
import logging

from app.core.json_utils import parse_llm_json

logger = logging.getLogger(__name__)

# 与面试出题 prompt / 三方向亮点文档对齐的方向枚举
PROFILE_DIRECTIONS: tuple[str, ...] = ("python_backend", "ai_agent", "ai_fullstack")
DIRECTION_LABELS: dict[str, str] = {
    "python_backend": "Python 后端",
    "ai_agent": "AI Agent / AI 应用开发",
    "ai_fullstack": "AI 全栈",
}

# 每个方向的排序侧重说明（给小模型的稳定口径，与三方向文档一致）
_DIRECTION_FOCUS: dict[str, str] = {
    "python_backend": (
        "Python 后端方向：优先突出 FastAPI/SQLAlchemy/MySQL 等后端框架与数据库、"
        "事务与架构分层、接口工程（SSE/限流/部署）、性能压测与稳定性保障的项目；"
        "纯前端或纯算法项目靠后。技能分组把语言/框架/数据库排前。"
    ),
    "ai_agent": (
        "AI Agent / AI 应用方向：优先突出 LLM 应用、RAG、Agent 工具循环、"
        "Prompt 工程、多模态、模型路由与降级的项目；纯 CRUD 后端项目靠后。"
        "技能分组把 AI 应用相关组排前。"
    ),
    "ai_fullstack": (
        "AI 全栈方向：优先突出从前端到后端到部署的完整交付链路项目"
        "（前端框架 + 后端服务 + 数据库 + 上线运维一体）；单一层面的项目靠后。"
        "技能分组兼顾前后端，工程工具类排前。"
    ),
}

_VARIANT_SYSTEM_PROMPT = """你是一位简历排版策略助手。你只会得到候选人的**项目/经历骨架**
（名称 + 一句话主题 + 技能分组名）和一个求职方向。你的唯一任务是给出**排序与详略决策**，
返回严格的 JSON：

- `target_role` (str): 该方向下简历顶部的求职方向表述（8 字以内，如 "Python 后端开发"）
- `highlight_projects` (list[str]): 该方向应放前排、写详细的项目名列表（2-4 个，按优先级排序）
- `demote_projects` (list[str]): 该方向应靠后或省略的项目名列表（0-3 个）
- `skill_order` (list[str]): 技能分组的展示顺序（用给定的分组名，可以只列前几组）
- `note` (str): 一句话说明为什么这样排（30 字以内）

硬约束：
1. highlight 与 demote 的项目名**必须逐字来自输入骨架**，不得发明、改写或合并项目名。
2. 同一个项目不能同时出现在 highlight 与 demote 里。
3. 你没有收到任何 bullet 细节，**不要输出任何具体经历、数字或技术栈**。
4. 输出纯 JSON，不要 markdown 代码块，不要解释。
"""


def normalize_direction(value: str) -> str:
    """归一化方向参数：空白/未知值返回空串（表示不出变体），合法值原样返回。"""
    text = (value or "").strip()
    return text if text in PROFILE_DIRECTIONS else ""


def profile_directions() -> tuple[str, ...]:
    """返回合法方向枚举（副本语义：tuple 本身不可变）。"""
    return PROFILE_DIRECTIONS


def _skeleton_from_data(data: dict) -> str:
    """从档案事实层提取骨架（条目名 + 一句话主题 + 技能分组名），不含 bullet 细节。"""
    lines: list[str] = []

    for item in data.get("works") or []:
        company = (item.get("company") or "").strip()
        role = (item.get("role") or "").strip()
        if company:
            # 只给名称与岗位，不带 bullet：排序决策不需要逐字事实，
            # 骨架里没有的位置模型就写不进编造的事实
            lines.append(f"- 工作经历：{company}（{role or "岗位未知"}）")

    for item in data.get("projects") or []:
        name = (item.get("name") or "").strip()
        if name:
            stack = "、".join(item.get("stack") or [])
            lines.append(f"- 项目：{name}{f"（技术栈：{stack}）" if stack else ""}")

    groups = [g.get("label") for g in data.get("skills") or [] if (g.get("label") or "").strip()]
    if groups:
        lines.append("技能分组：" + "、".join(str(g) for g in groups))

    if not lines:
        return ""
    return "\n".join(lines)


def build_variant_user_prompt(data: dict, direction: str) -> str:
    """组装变体生成的 user prompt：方向侧重说明 + 事实骨架。"""
    focus = _DIRECTION_FOCUS[direction]
    label = DIRECTION_LABELS[direction]
    skeleton = _skeleton_from_data(data)
    if not skeleton:
        raise ValueError("档案里没有可排序的项目/经历条目")
    return (
        f"## 求职方向\n{label}\n\n{focus}\n\n"
        f"## 候选人经历骨架\n{skeleton}\n\n"
        "请给出该方向的排序与详略决策 JSON。"
    )


def normalize_variant(raw) -> dict:
    """把模型输出收敛成稳定变体结构。

    项目名不在骨架里的条目丢弃（防模型发明）；两列表互斥（同名的从 demote 剔除）；
    skill_order 只保留档案里真实存在的分组名。
    """
    if not isinstance(raw, dict):
        raw = {}
    variant = {
        "target_role": str(raw.get("target_role") or "").strip()[:32],
        "highlight_projects": [],
        "demote_projects": [],
        "skill_order": [],
        "note": str(raw.get("note") or "").strip()[:60],
    }

    def _name_list(value, limit: int) -> list[str]:
        if not isinstance(value, list):
            return []
        out: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if text and text not in out:
                out.append(text)
        return out[:limit]

    variant["highlight_projects"] = _name_list(raw.get("highlight_projects"), 4)
    variant["demote_projects"] = _name_list(raw.get("demote_projects"), 3)
    # 互斥：highlight 优先，同名从 demote 剔除
    variant["demote_projects"] = [
        name for name in variant["demote_projects"]
        if name not in variant["highlight_projects"]
    ]
    variant["skill_order"] = _name_list(raw.get("skill_order"), 8)
    return variant


def generate_variant(data: dict, direction: str, model: str) -> tuple[dict, float]:
    """调小模型产出方向变体，返回 (variant, 耗时秒)。失败抛 ValueError。

    输入只有骨架、输出经 normalize 白名单收敛：事实层不可能被这个调用改变。
    """
    from datetime import datetime

    from langchain_core.messages import HumanMessage, SystemMessage

    from app.core.llm_factory import build_chat_llm

    direction = normalize_direction(direction)
    if not direction:
        raise ValueError(f"未知方向：{direction}，可选 {'/'.join(PROFILE_DIRECTIONS)}")

    user_prompt = build_variant_user_prompt(data, direction)
    llm = build_chat_llm(
        model=model,
        temperature=0.2,
        enable_thinking=False,
        max_tokens=300,
    )
    started = datetime.now()
    response = llm.invoke([
        SystemMessage(content=_VARIANT_SYSTEM_PROMPT),
        HumanMessage(content=user_prompt),
    ])
    elapsed = (datetime.now() - started).total_seconds()

    raw = response.content or ""
    logger.info("方向变体原始输出：%s", raw[:300])
    variant = normalize_variant(parse_llm_json(raw, "方向变体返回格式异常"))
    if not variant["highlight_projects"] and not variant["demote_projects"]:
        raise ValueError("方向变体为空（模型未给出有效排序）")
    return variant, elapsed


def apply_variant(data: dict, variant: dict) -> dict:
    """按变体重排档案事实层，返回**新对象**（不改入参）。

    只做三件事：
    1. profile.target_role 换成方向表述（变体给了才换）；
    2. projects/works 按变体重排：highlight 提前、demote 靠后，其余保持原相对顺序；
    3. skills 分组按 skill_order 重排（未提及的组保持原相对顺序排在后面）。

    direction_variants 键从重排视图里剥掉：视图是给消费方的干净数据，
    变体元数据跟着走只会让下游困惑。

    bullets/stack/数字一律不动——变体没有改事实的权限。
    """
    import copy

    reordered = copy.deepcopy(data)
    reordered.pop("direction_variants", None)

    profile = reordered.get("profile")
    if isinstance(profile, dict) and variant.get("target_role"):
        profile["target_role"] = variant["target_role"]

    highlight = [str(n) for n in variant.get("highlight_projects") or []]
    demote = [str(n) for n in variant.get("demote_projects") or []]

    def _rank(section: str, name_key: str) -> None:
        items = reordered.get(section)
        if not isinstance(items, list) or (not highlight and not demote):
            return
        front, middle, back = [], [], []
        for item in items:
            if not isinstance(item, dict):
                middle.append(item)
                continue
            name = str(item.get(name_key) or "").strip()
            if name in highlight:
                front.append(item)
            elif name in demote:
                back.append(item)
            else:
                middle.append(item)
        # highlight 按变体给定的优先级排；middle/back 保持原相对顺序
        front.sort(key=lambda it: highlight.index(str(it.get(name_key) or "").strip()))
        reordered[section] = front + middle + back

    _rank("projects", "name")
    _rank("works", "company")

    order = [str(n) for n in variant.get("skill_order") or []]
    skills = reordered.get("skills")
    if isinstance(skills, list) and order:
        front, back = [], []
        for group in skills:
            label = str((group or {}).get("label") or "").strip()
            if label in order:
                front.append(group)
            else:
                back.append(group)
        front.sort(key=lambda g: order.index(str((g or {}).get("label") or "").strip()))
        reordered["skills"] = front + back

    return reordered


def direction_variants_to_json(variants: dict) -> str:
    """变体字典 → 落库 JSON 字符串（键为方向，值为变体元数据）。"""
    return json.dumps(variants, ensure_ascii=False)


def load_direction_variants(raw: str | None) -> dict:
    """从 data_json.direction_variants 读变体；脏数据返回空 dict。"""
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}
