"""内置技能（ASu-skills）加载器与工具的回归测试。"""

from pathlib import Path

import pytest

from app.utils import ResourceUtils
from app.utils.skill_loader import (
    catalog_prompt,
    list_references,
    list_skills,
    load_reference,
    load_skill,
)
from app.tools.skill import SkillTool


@pytest.fixture
def real_skills_root():
    """技能单测使用仓库内真实 resources/skills（conftest 默认指向临时目录）。"""
    old = ResourceUtils._RESOURCE_PATH
    ResourceUtils.init(str(Path(__file__).resolve().parents[1] / "resources"))
    yield
    ResourceUtils._RESOURCE_PATH = old


def test_list_skills_hides_module_owned_and_unextendable(real_skills_root):
    """interview / make-resume 由专用模块承接，job-apply / contributor 后端跑不了，
    offer 没有对应存储与视图——这五类不进接口、也不进系统提示的技能目录。
    新增的 interview-code-tracing（ICT）走 ict_training_tool，可见入口进面板。"""
    names = {s["name"] for s in list_skills()}
    assert names == {
        "job-match",
        "great-resume",
        "project-guide",
        "evidence-recap",
        "requirement-clarification-coach",
        "interview-code-tracing",
    }
    for s in list_skills():
        assert s["title"] and s["group"] and s["summary"], f"{s['name']} 缺展示字段"
    rcc = next(s for s in list_skills() if s["name"] == "requirement-clarification-coach")
    assert (rcc["title"], rcc["group"], rcc["summary"]) == (
        "需求澄清教练（RCC）",
        "技术面试训练",
        "练习模糊需求追问、复述冻结与证据复盘",
    )


def test_list_skills_all_includes_eleven(real_skills_root):
    """全量模式（体检脚本用）仍能看到全部 9 个旧技能 + vendor 的 RCC 与 ICT（共 11 个）。"""
    names = {s["name"] for s in list_skills(visible_only=False)}
    assert {"job-match", "great-resume", "make-resume", "interview", "offer",
            "project-guide", "evidence-recap", "contributor", "job-apply",
            "requirement-clarification-coach", "interview-code-tracing"} <= names
    for s in list_skills(visible_only=False):
        assert s["description"], f"{s['name']} 缺少 description"
    for s in list_skills(visible_only=False):
        assert s["description"], f"{s['name']} 缺少 description"


def test_load_skill_returns_full_guide(real_skills_root):
    content = load_skill("job-match")
    assert "# /job-match" in content
    assert "匹配状态" in content  # 证据矩阵关键词


def test_load_skill_rejects_traversal_and_unknown(real_skills_root):
    with pytest.raises(ValueError):
        load_skill("../secrets")
    with pytest.raises(FileNotFoundError):
        load_skill("no-such-skill")


def test_skill_tool_errors_as_string(real_skills_root):
    tool = SkillTool()
    result = tool.invoke({"skill_name": "no-such-skill"})
    assert isinstance(result, str) and result.startswith("错误") and "job-match" in result


def test_skill_tool_list_mode(real_skills_root):
    tool = SkillTool()
    result = tool.invoke({"skill_name": "list"})
    assert "job-match" in result and "great-resume" in result
    assert "requirement-clarification-coach" in result
    assert "interview-code-tracing" in result and "手推 Python" in result
    assert "offer" not in result


def test_rcc_reference_template_and_resource_guard(real_skills_root):
    from app.utils import skill_loader

    tool = SkillTool()
    # references 与 templates 均可读，加载 SKILL.md 时列表包含二者
    listing = tool.invoke({"skill_name": "requirement-clarification-coach"})
    assert "references/interview-simulator.md" in listing
    assert "templates/card.md" in listing
    answer = tool.invoke(
        {
            "skill_name": "requirement-clarification-coach",
            "reference": "references/handoff-schema.md",
        }
    )
    assert "handoff" in answer.lower() or "交接" in answer
    tpl = tool.invoke({"skill_name": "requirement-clarification-coach", "reference": "templates/card.md"})
    assert "status" in tpl
    # scripts、隐藏文件、越界路径一律拒绝
    for bad in (
        "scripts/validate_handoff.py",
        "../requirements-clarification-coach/SKILL.md",
        "../evidence-recap/SKILL.md",
        "references/../../evidence-recap/SKILL.md",
        "evals/test_v13.py",
        "README.md",
    ):
        out = tool.invoke({"skill_name": "requirement-clarification-coach", "reference": bad})
        assert out.startswith("错误"), (bad, out)
    # 原有 load_skill 语义未削弱
    assert "需求澄清" in skill_loader.load_skill("requirement-clarification-coach")
    with pytest.raises(ValueError):
        skill_loader.load_resource("requirement-clarification-coach", "scripts/validate_handoff.py")


# ---------------------------------------------------------------------------
# ICT-ACC-01：ICT 私有判题卡题库不得经 load_skill / skill_loader 公开
# ---------------------------------------------------------------------------

_QUESTION_BANK_VARIANTS = (
    "references/question-bank.md",
    "./references/question-bank.md",
    "references\\question-bank.md",
    "references/./question-bank.md",
    "REFERENCES/QUESTION-BANK.MD",
    "references/Question-Bank.md",
)


def test_ict_question_bank_is_not_listed_as_reference(real_skills_root):
    refs = list_references("interview-code-tracing")
    assert "references/question-bank.md" not in refs
    assert "references/archive.md" in refs
    # 其他技能不受影响
    assert isinstance(list_references("job-match"), list)


def test_load_reference_rejects_private_question_bank_variants(real_skills_root):
    for variant in _QUESTION_BANK_VARIANTS:
        with pytest.raises(ValueError) as excinfo:
            load_reference("interview-code-tracing", variant)
        message = str(excinfo.value)
        assert "ict_training_tool" in message, variant
        assert "### 判题卡" not in message and "正解：" not in message, variant
    # 正常 reference 仍可读
    assert load_reference("interview-code-tracing", "references/archive.md").strip()


def test_load_skill_ict_redacts_private_question_bank_reference(real_skills_root):
    content = load_skill("interview-code-tracing")
    assert "question-bank.md" not in content
    assert "question-bank" not in content.lower()
    assert "references/archive.md" in content  # 公开 reference 仍保留
    assert "### 判题卡" not in content


def test_skill_tool_blocks_private_question_bank_and_never_leaks_answers(real_skills_root):
    tool = SkillTool()
    for variant in _QUESTION_BANK_VARIANTS:
        result = tool.invoke({"skill_name": "interview-code-tracing", "reference": variant})
        assert isinstance(result, str) and result.startswith("错误"), (variant, result[:80])
        assert "ict_training_tool" in result, variant
        assert "### 判题卡" not in result and "正解：" not in result, variant
        assert "展柜登记" not in result and "### T01" not in result, variant

    loaded = tool.invoke({"skill_name": "interview-code-tracing"})
    assert isinstance(loaded, str) and "# 业务代码推演教练" in loaded
    assert "question-bank.md" not in loaded
    assert "question-bank" not in loaded.lower()
    assert "references/archive.md" in loaded
    assert "### 判题卡" not in loaded


def test_catalog_prompt_builds_lines(real_skills_root):
    prompt = catalog_prompt()
    assert "- job-match：" in prompt
    assert "- requirement-clarification-coach：" in prompt
    assert "- interview-code-tracing：" in prompt
    # 6 个可见技能 => 至少 5 个换行
    assert prompt.count("\n") >= 5
    assert "- make-resume：" not in prompt
    assert "- interview：" not in prompt
    assert "- offer：" not in prompt


def test_agent_system_prompt_is_template_safe(real_skills_root, monkeypatch):
    """回归：技能摘要含 {简称} 等花括号文本时，系统提示必须转义，
    否则 ChatPromptTemplate 会把它们当成模板变量，所有 agent 请求报错。

    摘要现在是 SKILL_META 手写的，本身不含花括号，所以这里造一个含花括号的
    技能目录来守住这条防线（将来新增技能写了个模板占位符就会踩到）。
    """
    from langchain_core.prompts import ChatPromptTemplate

    from app.services.conversation_chat_service import build_agent_system_prompt
    from app.utils import skill_loader

    monkeypatch.setattr(
        skill_loader, "catalog_prompt", lambda: "- fake-skill：生成 导学-{简称}.md"
    )

    system = build_agent_system_prompt()
    prompt = ChatPromptTemplate.from_messages([
        ("system", system),
        ("human", "{query}"),
    ])
    rendered = prompt.invoke({"query": "测试"}).to_messages()[0].content
    assert "fake-skill" in rendered
    # 转义后花括号应原样保留在渲染结果里
    assert "{简称}" in rendered
