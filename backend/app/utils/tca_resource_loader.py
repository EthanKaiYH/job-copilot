"""TCA 受限资源加载器：只读加载 technical-competency-auditor 的 references/templates。

为什么单独一个 loader 而不是复用 skill_loader.load_reference：
load_reference 只允许 references/ 下的 .md；TCA 的模板（templates/*.md）走另一条
受限通道，同样只允许 .md、同样 realpath 校验目录边界。

安全边界（与 skill_loader 同级）：
- 技能名只允许小写字母/数字/连字符（与 _SKILL_NAME_PATTERN 一致），防路径穿越；
- 模板路径必须落在 <skill_dir>/templates/ 目录内（realpath 后前缀校验）；
- 只允许 .md 后缀；绝不加载 .py/.sh 等可执行文件，绝不执行任何内容；
- 只读打开，不做任何写操作。
"""

from __future__ import annotations

import os
import re

from app.utils import ResourceUtils

_SKILL_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_TCA_SKILL = "technical-competency-auditor"
_TEMPLATE_SUFFIX = ".md"


def _skill_dir() -> str:
    return os.path.realpath(os.path.join(ResourceUtils.get_resource_path("skills"), _TCA_SKILL))


def list_templates() -> list[str]:
    """列出 TCA 技能 templates/ 下的 .md 相对路径（如 templates/assessment-report.md）。"""
    templates_dir = os.path.join(_skill_dir(), "templates")
    if not os.path.isdir(templates_dir):
        return []
    found: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(templates_dir):
        for filename in sorted(filenames):
            if not filename.endswith(_TEMPLATE_SUFFIX):
                continue
            full = os.path.join(dirpath, filename)
            found.append(os.path.relpath(full, _skill_dir()).replace("\\", "/"))
    return sorted(found)


def load_template(reference: str) -> str:
    """加载 TCA 技能 templates/ 下的单个 .md 模板正文。

    reference 为相对于技能目录的路径（如 templates/assessment-report.md）。
    越界、非 .md 或不存在时抛 ValueError/FileNotFoundError，绝不执行文件内容。
    """
    name = (reference or "").strip()
    if not _SKILL_NAME_PATTERN.fullmatch(name) and not name.startswith("templates/"):
        # 允许 "templates/xxx.md" 形态；技能名固定为 TCA，不再接受任意技能名
        raise ValueError(f"非法的模板路径: {reference!r}")
    skill_dir = _skill_dir()
    target = os.path.realpath(os.path.join(skill_dir, name))
    templates_root = os.path.join(skill_dir, "templates") + os.sep
    if not target.startswith(templates_root):
        raise ValueError(f"越界的模板路径: {reference!r}")
    if not target.endswith(_TEMPLATE_SUFFIX) or not os.path.isfile(target):
        raise FileNotFoundError(reference)
    with open(target, "r", encoding="utf-8") as f:
        return f.read()
