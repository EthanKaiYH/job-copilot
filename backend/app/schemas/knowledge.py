"""知识库相关请求模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class KnowledgeSubmitRequest(BaseModel):
    content: str = ""


class SelfExpandRequest(BaseModel):
    count: int = 3


class KnowledgeUpdateRequest(BaseModel):
    """管理员编辑条目：三个字段均可选，只更新传入的字段。"""

    title: str | None = None
    category: str | None = None
    content: str | None = None


class KnowledgeImportRequest(BaseModel):
    """管理员批量导入：dry_run 默认 true，只出判定报告不落库。

    条目用宽松 dict 承接：缺字段/非法分类等判定统一走服务层 plan_import，
    保证与 kb_import.py 脚本同一套口径，而不是请求模型与服务层各判一遍。
    """

    entries: list[dict] = Field(default_factory=list)
    dry_run: bool = True
