"""业务代码推演（ICT）训练工具：主 Agent 与 ICT Service 的唯一交互入口。

工具只负责取当前会话上下文（conversation_id / owner_key）并转发给
`IctTrainingService`，所有判分、题库、首答、归档逻辑在服务端完成。
错误按约定以 JSON 字符串返回，不抛异常。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Literal, Type

from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field

from app.core.model_scope import current_conversation_id
from app.core.ownership import current_owner_key

logger = logging.getLogger(__name__)


class IctAnswerItem(BaseModel):
    question_id: str = Field(
        default="",
        description="题号：题库题号（如 T05）或本轮显示题号（如第 3 题传 '3'）",
    )
    choice: str = Field(
        default="",
        description="用户明确选择的选项字母 A/B/C/D；用户只给选项时只传这个",
    )
    conclusion: str = Field(
        default="",
        description="用户写出的最终结论或自写输出（原样传入，不要替用户改写）",
    )
    reasoning: str = Field(
        default="",
        description="用户给出的理由/关键步骤（原样传入；用户没给理由就留空）",
    )
    final: bool = Field(
        default=True,
        description="用户是否已明确提交最终结论；只是草拟或还在犹豫时传 false，不会记为首答",
    )


class IctTrainingInput(BaseModel):
    action: Literal["start", "answer", "hint", "reveal", "submit", "retry", "resume", "status", "void"] = Field(
        description="操作：start 开局 / answer 记录首答 / hint 提示 / reveal 直接看答案 / submit 交卷判题 / retry 错题复练 / resume 恢复轮次 / status 查看状态 / void 作废有误题目"
    )
    mode: Literal["simulation", "single", "retry"] = Field(
        default="simulation",
        description="start 时的模式：simulation=二面模拟（默认 5 题），single=单题练习；retry 请直接用一个 action='retry'",
    )
    directions: list[str] = Field(
        default_factory=list,
        description="可选。限定业务方向（如 ['时段与报表']），需在题库 12 个方向内；留空按最少练过的方向选题",
    )
    language: str = Field(default="", description="可选。限定语言：python 或 sql；留空不限定")
    difficulty: str = Field(default="", description="可选。题库未分级，仅支持 standard/留空；其他值会明确说明无法满足")
    position: str = Field(default="", description="可选。用户指定的岗位；题库未按岗位标注，会在 notes 里说明")
    question_count: int = Field(default=0, description="可选。模拟题数；0 表示默认 5 题")
    question_id: str = Field(default="", description="单题练习/复练/提示/看答案/作废时的题号，如 T05 或本轮 '1'")
    round_id: str = Field(default="", description="可选。指定轮次（resume/status/submit 等）；留空取当前会话活跃轮次")
    parent_round_id: str = Field(
        default="", description="retry 时可选：指定从哪一轮的错题派生复练；留空取当前会话最近一轮有错题的完成轮次"
    )
    answers: list[IctAnswerItem] = Field(
        default_factory=list, description="answer 时必填：用户明确提交的答案列表"
    )
    export: bool = Field(
        default=False,
        description="submit 时可选：单题练习/错题复练默认不归档，只有用户明确要求导出/归档时才传 true；二面模拟总是自动归档",
    )
    reason: str = Field(default="", description="void 时必填：作废原因（如结果与所有选项冲突/关键条件缺失）")


class IctTrainingTool(BaseTool):
    """业务代码推演（ICT）训练：发题、首答、提示、交卷判题、错题复练与归档"""

    name: str = "ict_training_tool"
    description: str = (
        "业务代码推演（ICT / interview-code-tracing）训练工具：手推 Python 与 SQLite SQL，"
        "记录首答、判题复盘、错题复练并归档。"
        "当用户显式选择 interview-code-tracing（ICT）技能，或要求「开始二面模拟」「单题练习 / 练习第 T05 题」"
        "「按某方向出 N 题」「错题复练」「交卷」「看复盘」「继续/恢复 ICT 轮次」「查看 ICT 状态」时，"
        "必须调用本工具，不要自己出题、判分或编造正确率。"
        "action：start=开局（mode=simulation 默认 5 题 / mode=single 单题，可带 directions、language、question_count、question_id）；"
        "answer=记录用户明确提交的首答（answers 列表：question_id、choice 或 conclusion、reasoning，草拟传 final=false）；"
        "hint=用户明确要提示时给一步思路；reveal=用户明示要直接看答案（答前查看按规则记跳过）；"
        "submit=交卷判题并生成复盘（二面模拟自动归档；单题/复练仅在用户要求导出归档时传 export=true；"
        "归档失败时同一 action 重试会沿用原轮次和原判题结果）；"
        "retry=错题复练（从当前或指定轮次错题派生同方向已校验变式的新轮次，parent_round_id/question_id 可选；无变式会明确说明）；"
        "resume=按 round_id 恢复轮次（新会话也可，会重新校验归属）；status=查看当前或指定轮次状态；"
        "void=作废有误的已发题（question_id、reason；模拟模式自动补位同难度题）。"
        "发题时只向用户展示工具返回的 questions_markdown，复盘前不得透露标准答案、判题卡或提示；"
        "复盘与归档链接只使用工具返回的真实结果，归档失败时不得声称已归档。"
    )
    args_schema: Type[BaseModel] = IctTrainingInput

    def _run(self, *args: Any, **kwargs: Any) -> Any:
        action = str(kwargs.get("action") or "").strip()
        try:
            conversation_id = current_conversation_id()
            owner_key = current_owner_key()
            if not conversation_id:
                return self._json(
                    {"ok": False, "error": "缺少会话上下文，无法执行 ICT 训练操作。"}
                )
            # 延迟导入：app.services.__init__ 会导入 conversation_chat_service，
            # 后者又导入 app.tools；顶层导入 IctTrainingService 会形成循环依赖。
            from app.services.ict_training_service import IctTrainingService

            service = IctTrainingService()
            result: dict[str, Any]
            if action == "start":
                result = service.start(
                    conversation_id,
                    owner_key,
                    mode=kwargs.get("mode") or "simulation",
                    directions=kwargs.get("directions") or [],
                    language=kwargs.get("language") or "",
                    difficulty=kwargs.get("difficulty") or "",
                    question_count=int(kwargs.get("question_count") or 0),
                    question_id=kwargs.get("question_id") or "",
                    position=kwargs.get("position") or "",
                )
            elif action == "answer":
                raw_answers = kwargs.get("answers") or []
                answers = []
                for item in raw_answers:
                    if isinstance(item, dict):
                        answers.append(item)
                    elif hasattr(item, "model_dump"):
                        answers.append(item.model_dump())
                    else:
                        answers.append(dict(item))
                result = service.answer(
                    conversation_id,
                    owner_key,
                    answers,
                    round_id=kwargs.get("round_id") or "",
                )
            elif action == "hint":
                result = service.hint(
                    conversation_id,
                    owner_key,
                    kwargs.get("question_id") or "",
                    round_id=kwargs.get("round_id") or "",
                )
            elif action == "reveal":
                result = service.reveal(
                    conversation_id,
                    owner_key,
                    kwargs.get("question_id") or "",
                    round_id=kwargs.get("round_id") or "",
                )
            elif action == "submit":
                result = service.submit(
                    conversation_id,
                    owner_key,
                    round_id=kwargs.get("round_id") or "",
                    export=bool(kwargs.get("export") or False),
                )
            elif action == "retry":
                result = service.retry(
                    conversation_id,
                    owner_key,
                    parent_round_id=kwargs.get("parent_round_id") or kwargs.get("round_id") or "",
                    question_id=kwargs.get("question_id") or "",
                )
            elif action == "resume":
                result = service.resume(
                    conversation_id, owner_key, kwargs.get("round_id") or ""
                )
            elif action == "status":
                result = service.status(
                    conversation_id, owner_key, kwargs.get("round_id") or ""
                )
            elif action == "void":
                result = service.void(
                    conversation_id,
                    owner_key,
                    kwargs.get("question_id") or "",
                    kwargs.get("reason") or "",
                    round_id=kwargs.get("round_id") or "",
                )
            else:
                result = {"ok": False, "error": f"不支持的 action：{action!r}"}
            return self._json(result)
        except PermissionError as exc:
            return self._json({"ok": False, "action": action, "error": str(exc)})
        except ValueError as exc:
            # IctError / QuestionBankError 都是 ValueError 子类：业务错误直接给用户看
            return self._json({"ok": False, "action": action, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - 工具边界统一兜底为字符串
            logger.exception("ict_training_tool failed: action=%s", action)
            return self._json(
                {"ok": False, "action": action, "error": f"ICT 训练执行失败：{type(exc).__name__}"}
            )

    @staticmethod
    def _json(result: dict[str, Any]) -> str:
        return json.dumps(result, ensure_ascii=False)


ict_training_tool = IctTrainingTool()