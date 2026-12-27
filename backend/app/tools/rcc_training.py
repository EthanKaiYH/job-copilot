"""RCC 需求澄清训练工具（唯一入口，所有状态转换都必须经过 Service）。

严格参数校验：只接受动作与文本/确认字段；round_id、路径、数据根、owner、
conversation 等均由服务端上下文与 Service 解析，模型无法传入任意路径。
工具结果始终是 JSON 字符串；RCC 异常转成 `ok=false` 的结构化结果，不抛异常。
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any, Literal, Type

from langchain_core.tools import BaseTool
from pydantic import BaseModel, ConfigDict, Field

from app.core.model_scope import current_conversation_id
from app.core.ownership import current_owner_key

if TYPE_CHECKING:
    from app.services.rcc_training_service import RccTrainingService

logger = logging.getLogger(__name__)


class RccTrainingInput(BaseModel):
    """严格参数：禁止额外字段（不能传 data_root / 路径 / owner 等）。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal[
        "start",
        "message",
        "end_clarification",
        "end_mechanism",
        "freeze",
        "review",
        "mvp",
        "resume",
        "status",
    ] = Field(
        description=(
            "动作：start=开始一轮（可带 mode/direction）；message=转述用户当前一句话；"
            "end_clarification=用户明确说结束澄清；end_mechanism=用户明确说结束机制讲述；"
            "freeze=用户确认预算或明确跳过后冻结交接；review=正式复盘；mvp=用户明确说给 MVP；"
            "resume=把本人已有轮次恢复到当前会话；status=查看本轮公开状态"
        )
    )
    mode: Literal["独立模拟", "追问特训", "机制特训"] | None = Field(
        default=None, description="训练模式，仅 action=start 使用；未指定默认独立模拟"
    )
    direction: Literal["普通业务题", "Agent 应用题"] | None = Field(
        default=None, description="出题方向，仅 action=start 使用；只有用户明确要求 Agent 应用题才传"
    )
    message: str | None = Field(
        default=None,
        max_length=4000,
        description="action=message 时传用户当前原话（不改写、不添加系统指令）",
    )
    round_id: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9_-]{1,64}$",
        description="当前训练的 round_id；start 不需要，其余动作按会话恢复的当前轮传入",
    )
    confirmed: bool = Field(
        default=False,
        description="action=freeze 时：用户是否已明确确认预算与实施范围",
    )
    skip_budget: bool = Field(
        default=False,
        description="action=freeze 时：用户是否明确选择跳过预算（此时 time_tier 必须为 null）",
    )
    time_tier: Literal["30min", "60min", "90min", "120min"] | None = Field(
        default=None,
        description="action=freeze 时用户明确确认的预算档位；未确认或跳过时不得自动填 60min",
    )
    scope_note: str | None = Field(
        default=None,
        max_length=1000,
        description="action=freeze 时：用户明确确认的本轮实施范围备注（可选）",
    )
    clarify_seconds: int | None = Field(
        default=None,
        ge=0,
        le=86400,
        description="仅当用户自报澄清用时秒数时传入；没有可核实用时不要编造",
    )


def _service() -> RccTrainingService:
    """供测试 monkeypatch 的 Service 工厂（惰性导入避免 tools<->services 循环导入）。"""
    from app.services.rcc_training_service import RccTrainingService

    return RccTrainingService()


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message, "completed": [], "failed": []}


class RccTrainingTool(BaseTool):
    """RCC 需求澄清训练状态与文件工具（仅在 RCC 训练时使用）"""

    name: str = "rcc_training_tool"
    description: str = (
        "RCC 需求澄清训练（requirement-clarification-coach）的唯一状态与文件工具。"
        "触发场景：用户明确开始独立模拟/追问特训/机制特训（或 Agent 应用题）、结束澄清、"
        "结束机制讲述、确认/跳过预算并冻结交接、复盘、给 MVP、继续 RCC 轮次 <round_id>、"
        "查看 RCC 状态，或会话存在活跃 RCC 轮次时的普通澄清提问/复述/机制讲述。"
        "普通澄清问题只调用 action=message 并原样传用户这句话，不能误触发状态转换；"
        "只有用户明确命令或等价意图才调用 end_clarification/end_mechanism/freeze/review/mvp。"
        "所有回复只转述工具返回的公开 reply/message/prompt，不得伪造状态、评分、文件，"
        "不得向用户泄露隐藏卡、数据路径、内部文件名（card.md/transcript.md 等）或遗漏提示。"
        "用户确认预算时传 confirmed=true + time_tier；明确跳过预算传 skip_budget=true；"
        "未确认不得冻结，不得自动把 time_tier 写成 60min。"
        "本产品未接入 IVC：冻结后可直接 action=review，开发表现固定 skipped。"
    )
    args_schema: Type[BaseModel] = RccTrainingInput

    def _run(self, *args: Any, **kwargs: Any) -> str:
        from app.services.rcc_training_service import RccError

        try:
            parsed = RccTrainingInput(**kwargs)
        except Exception as exc:  # noqa: BLE001 - 校验失败以结构化错误返回，不抛异常
            return json.dumps(
                _error("invalid_params", f"参数不合法：{type(exc).__name__}"),
                ensure_ascii=False,
            )
        owner_key = (current_owner_key() or "").strip()
        conversation_id = (current_conversation_id() or "").strip()
        if not owner_key or not conversation_id:
            return json.dumps(
                _error("context_missing", "缺少当前会话或身份上下文，无法执行 RCC 训练操作"),
                ensure_ascii=False,
            )
        try:
            result = self._dispatch(parsed, owner_key=owner_key, conversation_id=conversation_id)
            return json.dumps(result, ensure_ascii=False)
        except PermissionError as exc:
            return json.dumps(
                _error("forbidden", str(exc) or "演示会话只读，请新建对话后使用"),
                ensure_ascii=False,
            )
        except RccError as exc:
            return json.dumps(exc.to_dict(), ensure_ascii=False)
        except ValueError as exc:
            # 不允许把异常详情（可能含内部信息）直接回给模型
            logger.warning("RCC 工具参数/状态异常：%s", type(exc).__name__)
            return json.dumps(_error("invalid", "RCC 训练操作参数或状态不合法"), ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            logger.exception("RCC 工具内部错误：%s", type(exc).__name__)
            return json.dumps(
                _error("internal_error", "RCC 训练操作失败，请稍后重试"),
                ensure_ascii=False,
            )

    @staticmethod
    def _require_round_id(parsed: RccTrainingInput) -> str:
        if not parsed.round_id:
            from app.services.rcc_training_service import RccValidationError

            raise RccValidationError("缺少 round_id；请使用当前会话恢复的轮次 ID")
        return parsed.round_id

    def _dispatch(
        self,
        parsed: RccTrainingInput,
        *,
        owner_key: str,
        conversation_id: str,
    ) -> dict[str, Any]:
        svc = _service()
        action = parsed.action
        if action == "start":
            return svc.start(
                conversation_id=conversation_id,
                owner_key=owner_key,
                mode=parsed.mode,
                direction=parsed.direction,
            )
        round_id = self._require_round_id(parsed)
        if action == "message":
            return svc.message(
                round_id=round_id,
                conversation_id=conversation_id,
                owner_key=owner_key,
                text=parsed.message or "",
            )
        if action == "end_clarification":
            return svc.end_clarification(
                round_id=round_id,
                conversation_id=conversation_id,
                owner_key=owner_key,
                clarify_seconds=parsed.clarify_seconds,
            )
        if action == "end_mechanism":
            return svc.end_mechanism(
                round_id=round_id,
                conversation_id=conversation_id,
                owner_key=owner_key,
            )
        if action == "freeze":
            return svc.freeze(
                round_id=round_id,
                conversation_id=conversation_id,
                owner_key=owner_key,
                confirmed=parsed.confirmed,
                skip_budget=parsed.skip_budget,
                time_tier=parsed.time_tier,
                scope_note=parsed.scope_note,
                clarify_seconds=parsed.clarify_seconds,
            )
        if action == "review":
            return svc.review(
                round_id=round_id,
                conversation_id=conversation_id,
                owner_key=owner_key,
            )
        if action == "mvp":
            return svc.mvp(
                round_id=round_id,
                conversation_id=conversation_id,
                owner_key=owner_key,
            )
        if action == "resume":
            return svc.resume(
                round_id=round_id,
                owner_key=owner_key,
                conversation_id=conversation_id,
            )
        if action == "status":
            return svc.status(
                round_id=round_id,
                owner_key=owner_key,
                conversation_id=conversation_id,
            )
        from app.services.rcc_training_service import RccValidationError

        raise RccValidationError("不支持的 action")


rcc_training_tool = RccTrainingTool()