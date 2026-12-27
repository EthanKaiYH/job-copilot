"""内置求职技能（ASu-skills，MIT）的加载器。

来源：https://github.com/Hisn00w/ASu-skills
每个技能是一个目录：SKILL.md（YAML frontmatter 含 name/description + 正文指南）+ references/。

采用"渐进式加载"模式：技能目录清单（名称 + 一句话描述，每条几十 token）由
catalog_prompt() 生成进 Agent 系统提示；模型判断用户任务匹配某技能时，
通过 load_skill 按需加载完整指南再执行，避免把全部指南常驻上下文。
"""

from __future__ import annotations

import os
import posixpath
import re

from app.utils import ResourceUtils

_SKILL_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")

# 私有 / 禁止经技能工具公开读取的 reference（技能名, 相对技能目录的路径）。
# 比对前一律做 realpath + normcase 归一化，防止 ./、..、反斜杠、大小写变体绕过。
# interview-code-tracing 的题库含全部 ### 判题卡与标准答案，只由 ict_training_tool
# 服务端（app/services/ict_question_bank.py）内部读取，不随 load_skill 公开。
_PRIVATE_REFERENCES: frozenset[tuple[str, str]] = frozenset({
    ("interview-code-tracing", "references/question-bank.md"),
})
_PRIVATE_REFERENCE_REASON = (
    "该题库含私有判题卡与标准答案，仅由 ict_training_tool 服务端托管，禁止经 load_skill 读取"
)
_PRIVATE_REFERENCE_PLACEHOLDER = "私有判题卡（仅由 ict_training_tool 服务端托管）"


def _canonical_fs_path(path: str) -> str:
    """realpath 解析 ./、..、符号链接与分隔符，再统一大小写（跨平台比对用）。"""
    return os.path.normcase(os.path.realpath(path)).casefold()


def _private_reference_targets(name: str | None = None) -> set[str]:
    """私有 reference 的归一化绝对路径集合；传 name 时只取该技能下的条目。"""
    targets: set[str] = set()
    root = _skills_root()
    for skill_name, relative in _PRIVATE_REFERENCES:
        if name is not None and skill_name != name:
            continue
        targets.add(_canonical_fs_path(os.path.join(root, skill_name, relative)))
    return targets


def _private_reference_hit(target: str) -> str:
    """target 命中私有 reference 时返回其相对路径（用于拒绝文案），否则空串。"""
    canonical = _canonical_fs_path(target)
    root = _skills_root()
    for skill_name, relative in _PRIVATE_REFERENCES:
        if canonical == _canonical_fs_path(os.path.join(root, skill_name, relative)):
            return relative
    return ""


def _redact_private_references(name: str, content: str) -> str:
    """输出前脱敏：vendor 的 SKILL.md 原文不改，但返回内容里不暴露私有 reference 路径。"""
    for skill_name, relative in _PRIVATE_REFERENCES:
        if skill_name != name:
            continue
        pattern = re.compile(re.escape(relative).replace("/", r"[\\/]"), re.IGNORECASE)
        content = pattern.sub(_PRIVATE_REFERENCE_PLACEHOLDER, content)
    return content

# 技能的展示元信息。exposed=False 表示**对外不暴露**：
# 既不进 /api/v1/skills，也不进系统提示的技能目录。
# 三类原因：①本产品已有专用模块 + 确定性流水线承接（interview、make-resume），
# 让用户再选一遍等于绕开模块的状态机和模板渲染；
# ②后端没有对应执行能力（job-apply 要浏览器、contributor 要 GitHub 写权限）；
# ③产出无处可放（offer 是一份本地进度表，本产品没有对应的存储与视图）。
# title/group 由后端给，前端不要硬编码。
SKILL_META: dict[str, dict] = {
    "job-match": {
        "title": "岗位匹配分析",
        "group": "求职判断",
        "summary": "对照 JD 逐项找证据，判断值不值得投",
    },
    "great-resume": {
        "title": "简历经历提升",
        "group": "求职判断",
        "summary": "把真实经历改写成经得起追问的表达",
    },
    "project-guide": {
        "title": "项目导学与面经",
        "group": "面试准备",
        "summary": "把项目整理成源码课程与面经",
    },
    "evidence-recap": {
        "title": "交付证据复盘",
        "group": "面试准备",
        "summary": "把交付过程还原成可核验的证据链",
    },
    # 来源：https://github.com/EthanKaiYH/agent-interview-toolkit（MIT），
    # 冻结提交 68900b4c7fa579d20db2a31ca890acec8f1a119a 整目录 vendor。
    # 训练流程由 ict_training_tool 服务端托管，题库判题卡不随技能清单公开。
    "interview-code-tracing": {
        "title": "业务代码推演（ICT）",
        "group": "技术面试训练",
        "summary": "手推 Python 与 SQLite SQL，记录首答并复盘错题",
    },
    "offer": {
        "title": "秋招进度管理",
        "group": "过程管理",
        "summary": "记录投递、面试与 Offer 进度",
        "exposed": False,
    },
    "interview": {
        "title": "模拟面试",
        "group": "面试准备",
        "summary": "见左侧「模拟面试」模块",
        "exposed": False,
    },
    "make-resume": {
        "title": "制作简历文件",
        "group": "交付文件",
        "summary": "见左侧「简历生成」模块",
        "exposed": False,
    },
    "job-apply": {"title": "求职申请填写", "group": "过程管理", "exposed": False},
    "contributor": {"title": "开源贡献", "group": "过程管理", "exposed": False},
    # TCA（Technical Competency Auditor）：产品已有专用评估模块（/api/v1/tca）
    # 承接全部状态机与账本，用户再从聊天技能里选一遍等于绕开模块——与 interview、
    # make-resume 同类原因，exposed=False。原文只读加载，见 PROVENANCE.md。
    "technical-competency-auditor": {
        "title": "技术掌握度评估",
        "group": "能力评估",
        "summary": "扫描项目源码建立知识地图，检测个人真实掌握程度",
        "exposed": False,
    },
    "requirement-clarification-coach": {
        "title": "需求澄清教练（RCC）",
        "group": "技术面试训练",
        "summary": "练习模糊需求追问、复述冻结与证据复盘",
    },
}


def skill_meta(name: str) -> dict:
    """取技能展示元信息，未登记的名字兜底成自身。"""
    meta = SKILL_META.get(name) or {}
    return {
        "title": meta.get("title") or name,
        "group": meta.get("group") or "其他",
        "summary": meta.get("summary") or "",
        "exposed": meta.get("exposed", True),
    }


def _auto_summary(description: str) -> str:
    """未登记 summary 的技能：取 description 首句并截断。

    面板一行放不下整句（最长的一条 78 字），所以登记的技能都手写 summary，
    这里只是兜底，保证新加的 SKILL.md 不会显示一整段。
    """
    text = (description or "").split("；")[0].split("。")[0].strip()
    head, sep, tail = text.partition("：")
    # "中文岗位匹配分析技能：xxx" 这类前缀信息量为零（title 已经说了）
    if sep and len(head) <= 16 and tail:
        text = tail
    return text if len(text) <= 46 else text[:45].rstrip("，、；") + "…"



def _skills_root() -> str:
    return ResourceUtils.get_resource_path("skills")


def _parse_frontmatter(path: str) -> dict:
    """解析 SKILL.md 头部的 YAML frontmatter（只取 name/description 两个标量字段）。"""
    front: dict[str, str] = {}
    with open(path, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()
    if not lines or lines[0].strip() != "---":
        return front
    for line in lines[1:]:
        if line.strip() == "---":
            break
        match = re.match(r"^([a-zA-Z_]+):\s*(.*)$", line)
        if match:
            front[match.group(1)] = match.group(2).strip()
    return front


def list_skills(visible_only: bool = True) -> list[dict]:
    """扫描 resources/skills/*/SKILL.md，返回技能目录清单。

    visible_only=True（默认）跳过 exposed=False 的技能，让接口、系统提示、
    工具提示三处自动保持一致——否则会出现"用户看不到、模型还在系统提示里看到"。
    需要全量（例如体检脚本）时传 False。
    """
    skills: list[dict] = []
    root = _skills_root()
    if not os.path.isdir(root):
        return skills
    for dirname in sorted(os.listdir(root)):
        path = os.path.join(root, dirname, "SKILL.md")
        if not os.path.isfile(path):
            continue
        front = _parse_frontmatter(path)
        name = front.get("name") or dirname
        description = front.get("description", "")
        meta = skill_meta(name)
        if visible_only and not meta["exposed"]:
            continue
        skills.append({
            "name": name,
            "title": meta["title"],
            "group": meta["group"],
            "summary": meta["summary"] or _auto_summary(description),
            "description": description,
            "dirname": dirname,
        })
    # 按 SKILL_META 的登记顺序输出（产品排序），未登记的技能排在最后。
    # 前端按原顺序平铺渲染，键盘上下键不需要再做一次排序。
    order = {name: index for index, name in enumerate(SKILL_META)}
    skills.sort(key=lambda item: (order.get(item["name"], 999), item["name"]))
    return skills


def load_skill(name: str) -> str:
    """按名称加载技能完整指南（SKILL.md 原文）。

    name 只允许小写字母/数字/连字符，防止路径穿越。
    技能不存在抛 FileNotFoundError。
    """
    name = (name or "").strip()
    if not _SKILL_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"非法技能名: {name!r}")
    path = os.path.join(_skills_root(), name, "SKILL.md")
    if not os.path.isfile(path):
        raise FileNotFoundError(name)
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    return _redact_private_references(name, content)


def list_references(name: str) -> list[str]:
    """列出某个技能下的 reference 文件相对路径（如 references/page-balance-qa.md）。

    技能不存在或没有 references/ 时返回空列表；名称非法抛 ValueError。
    私有 reference（如 ICT 判题卡题库）不会出现在列表里。
    """
    name = (name or "").strip()
    if not _SKILL_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"非法技能名: {name!r}")
    skill_dir = os.path.join(_skills_root(), name)
    refs_dir = os.path.join(skill_dir, "references")
    if not os.path.isdir(refs_dir):
        return []
    private_targets = _private_reference_targets(name)
    found: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(refs_dir):
        for filename in sorted(filenames):
            if not filename.endswith(".md"):
                continue
            full = os.path.join(dirpath, filename)
            if _canonical_fs_path(full) in private_targets:
                continue
            found.append(os.path.relpath(full, skill_dir).replace("\\", "/"))
    return sorted(found)


def load_reference(name: str, reference: str) -> str:
    """加载技能下某个 reference 的正文。

    reference 为相对于技能目录的路径，只允许引用 references/ 下的 .md 文件，
    防止路径穿越。命中私有 reference 抛 ValueError，文件不存在抛 FileNotFoundError。
    """
    name = (name or "").strip()
    if not _SKILL_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"非法技能名: {name!r}")
    skill_dir = os.path.realpath(os.path.join(_skills_root(), name))
    relative = (reference or "").strip().replace("\\", "/")
    target = os.path.realpath(os.path.join(skill_dir, relative))
    if not target.startswith(skill_dir + os.sep):
        raise ValueError(f"越界的 reference 路径: {reference!r}")
    private_relative = _private_reference_hit(target)
    if private_relative:
        raise ValueError(f"禁止读取 {private_relative}：{_PRIVATE_REFERENCE_REASON}")
    if not target.startswith(os.path.join(skill_dir, "references") + os.sep):
        raise ValueError("reference 必须位于技能目录的 references/ 下")
    if not target.endswith(".md") or not os.path.isfile(target):
        raise FileNotFoundError(reference)
    with open(target, "r", encoding="utf-8") as f:
        return f.read()


def list_templates(name: str) -> list[str]:
    """列出某个技能 templates/ 直接下级的 .md 文件相对路径（如 templates/card.md）。

    只暴露 templates/*.md，不递归子目录；名称非法抛 ValueError。
    """
    name = (name or "").strip()
    if not _SKILL_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"非法技能名: {name!r}")
    templates_dir = os.path.join(_skills_root(), name, "templates")
    if not os.path.isdir(templates_dir):
        return []
    found = [
        f"templates/{filename}"
        for filename in sorted(os.listdir(templates_dir))
        if filename.endswith(".md") and os.path.isfile(os.path.join(templates_dir, filename))
    ]
    return found


def load_template(name: str, template: str) -> str:
    """加载技能 templates/*.md 的正文；保持与 load_reference 相同的防穿越语义。

    只允许 templates/ 直接下级的 .md 文件（不接受子目录、绝对路径、.. 或反斜杠逃逸）。
    """
    name = (name or "").strip()
    if not _SKILL_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"非法技能名: {name!r}")
    skill_dir = os.path.realpath(os.path.join(_skills_root(), name))
    templates_dir = os.path.realpath(os.path.join(skill_dir, "templates"))
    raw = (template or "").strip()
    if not raw or raw != raw.replace("\\", "/"):
        raise ValueError(f"越界的 template 路径: {template!r}")
    target = os.path.realpath(os.path.join(skill_dir, raw))
    if not target.startswith(templates_dir + os.sep):
        raise ValueError(f"越界的 template 路径: {template!r}")
    if os.path.dirname(target) != templates_dir:
        raise ValueError("template 必须位于技能目录的 templates/ 直接下")
    if not target.endswith(".md") or not os.path.isfile(target):
        raise FileNotFoundError(template)
    with open(target, "r", encoding="utf-8") as f:
        return f.read()


def load_resource(name: str, relative_path: str) -> str:
    """按白名单读取技能资源：只允许 references/**/*.md 与 templates/*.md。

    scripts/、evals/、SKILL.md 本身都不在可读白名单内。
    """
    rel = (relative_path or "").strip().replace("\\", "/")
    # 归一化 ./、内部 ../ 后再匹配白名单前缀；最终路径仍由 load_reference/load_template 校验。
    rel = posixpath.normpath(rel)
    if rel.lower().startswith("references/"):
        return load_reference(name, rel)
    if rel.startswith("templates/") and rel.count("/") == 1:
        return load_template(name, rel)
    raise ValueError("只允许读取 references/**/*.md 或 templates/*.md")


def catalog_prompt() -> str:
    """生成进系统提示的技能清单文本（名称 + 一句话描述）。"""
    lines = []
    for skill in list_skills():
        lines.append(f"- {skill['name']}：{skill['summary']}")
    return "\n".join(lines)
