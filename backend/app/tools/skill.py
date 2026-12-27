"""内置技能工具：按需加载内置技能的完整操作指南（SKILL.md）。

工具结果给的是"怎么做这件事的方法论"，模型拿到后结合会话内已有材料
（简历、JD、检索上下文）按指南执行。错误按约定以字符串返回，不抛异常。
除了 references/**/*.md，还允许受控读取 templates/*.md；scripts/ 等不是可读资源。
"""

from typing import Any, Type

from pydantic import BaseModel, Field
from langchain_core.tools import BaseTool

from app.utils import skill_loader


class LoadSkillInput(BaseModel):
    skill_name: str = Field(description="技能名称，如 job-match、make-resume、interview、requirement-clarification-coach")
    reference: str = Field(
        default="",
        description=(
            "可选。技能目录下的资源相对路径，只允许 references/**/*.md 或 templates/*.md，"
            "例如 references/page-balance-qa.md、templates/card.md；留空则加载 SKILL.md 正文"
        ),
    )


class SkillTool(BaseTool):
    """加载内置技能指南"""

    name: str = "load_skill"
    description: str = (
        "加载内置技能的完整操作指南（含 ASu-skills 求职技能与 agent-interview-toolkit 的 RCC、ICT 技能）。"
        "当用户任务匹配某个技能场景时（岗位匹配判断 job-match、简历经历改写 great-resume、"
        "项目讲解与面经 project-guide、开发过程证据整理 evidence-recap），"
        "必须先调用本工具加载对应指南，再严格按指南执行。"
        "需求澄清训练 requirement-clarification-coach（RCC）触发场景：用户要求开始独立模拟/追问特训/机制特训、"
        "结束澄清、结束机制讲述、冻结交接、复盘、给 MVP、继续 RCC 轮次或查看训练状态；"
        "若本轮主指南已由系统提示注入，不要重复读取 SKILL.md，只按阶段用 reference 参数读取 references/templates。"
        "制作 HTML 简历请用 resume_generate_tool，模拟面试请用 mock_interview_tool——"
        "这两个能力已内置在工具里，不要 load_skill。"
        "业务代码推演（interview-code-tracing / ICT）训练由 ict_training_tool 托管出题、"
        "记录首答与判题复盘，请直接调用 ict_training_tool；不要用 load_skill 读取它的 "
        "references/question-bank.md（含全部判题卡，复盘前读取会泄露答案），"
        "也不要自行按它的归档脚本写文件。"
        "参数 skill_name 为技能名称；不确定有哪些技能时，可传 skill_name='list' 查看目录。"
        "SKILL.md 中提到某个 reference 或 template 时，把相对路径传进 reference 参数即可读取该细化规则。"
    )
    args_schema: Type[BaseModel] = LoadSkillInput

    def _run(self, *args: Any, **kwargs: Any) -> Any:
        try:
            skill_name = (kwargs.get("skill_name") or "").strip()
            reference = (kwargs.get("reference") or "").strip()
            if not skill_name or skill_name.lower() == "list":
                skills = skill_loader.list_skills()
                lines = [f"- {s['name']}：{s['summary']}" for s in skills]
                return "可用技能列表：\n" + "\n".join(lines)
            if reference:
                return skill_loader.load_resource(skill_name, reference)
            content = skill_loader.load_skill(skill_name)
            resources = skill_loader.list_references(skill_name) + skill_loader.list_templates(skill_name)
            if resources:
                content += (
                    "\n\n---\n\n本技能还有以下细化 reference / template，需要阶段细则或模板时用 "
                    "reference 参数按需读取（不要一次性全读）：\n"
                    + "\n".join(f"- {item}" for item in resources)
                )
            return content
        except FileNotFoundError:
            available = "、".join(s["name"] for s in skill_loader.list_skills())
            return f"错误：技能 {kwargs.get('skill_name')!r} 或资源 {kwargs.get('reference')!r} 不存在。可用技能：{available}"
        except ValueError as exc:
            return f"错误：{exc}"
        except Exception as exc:
            return f"错误：加载技能失败：{exc}"


skill_tool = SkillTool()
