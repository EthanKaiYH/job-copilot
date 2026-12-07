"""求职档案相关请求模型。"""


from __future__ import annotations

from pydantic import BaseModel


class ProfileExtractRequest(BaseModel):
    """手动触发档案提取（重新提取 = 新版本）。

    direction 可选：提供时同一次 LLM 抽取顺带产出该方向变体（排序/详略元数据）。
    """

    conversation_id: str = ""
    # 预留：档案提取固定走小模型，此字段当前仅作兼容占位，服务端忽略
    model: str = ""
    # python_backend / ai_agent / ai_fullstack / 空串（不出变体）
    direction: str = ""


class ProfileVariantRequest(BaseModel):
    """为已有档案生成（或重生成）一个方向变体。

    变体只存排序与详略决策，不改事实层；0 事实变更，小模型一次调用。
    """

    conversation_id: str = ""
    direction: str = ""


class ProfileConfirmMissingRequest(BaseModel):
    """补齐档案 missing 字段（basis=user 语义，0 次 LLM）。

    键为中文标签（与简历生成 extra_fields 同一套映射），值为文本。
    """

    conversation_id: str = ""
    fields: dict[str, str] = {}
