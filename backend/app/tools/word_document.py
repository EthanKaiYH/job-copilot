from __future__ import annotations

import json
import os
import re
import uuid
from typing import Any, Type

from docx import Document
from pydantic import BaseModel, Field
from langchain_core.tools import BaseTool

from app.utils import ResourceUtils


class WordDocumentInput(BaseModel):
    file_name: str = Field(description="生成的 Word 文件名，支持传入 .docx 或不带后缀的名称")
    title: str = Field(description="文档标题")
    content: str = Field(description="文档正文，支持使用换行分段")


class WordDocumentTool(BaseTool):
    """生成 Word 文档工具。"""

    name: str = "word_document_tool"
    description: str = "当需要把内容整理成 Word 文档并保存到本地时使用该工具"
    args_schema: Type[BaseModel] = WordDocumentInput

    def _run(self, *args: Any, **kwargs: Any) -> str:
        file_name = self._normalize_file_name(kwargs.get("file_name"))
        title = (kwargs.get("title") or "").strip()
        content = (kwargs.get("content") or "").strip()

        if not file_name:
            return "错误：缺少文件名 file_name。"
        if not title:
            return "错误：缺少文档标题 title。"
        if not content:
            return "错误：缺少文档正文 content。"

        output_dir = ResourceUtils.get_resource_path("generated_docs")
        os.makedirs(output_dir, exist_ok=True)
        output_path = os.path.join(output_dir, file_name)

        document = Document()
        document.add_heading(title, level=1)
        for paragraph in self._split_paragraphs(content):
            document.add_paragraph(paragraph)

        document.save(output_path)
        from app.core.model_scope import current_conversation_id
        from app.services.generated_file_service import register_generated_file

        register_generated_file(file_name, current_conversation_id())
        url = f"/api/v1/conversation/file/{file_name}"
        return json.dumps({
            "artifact": {
                "name": file_name, "path": output_path, "url": url,
                "size": os.path.getsize(output_path), "format": "docx",
            },
            "message": f"已生成 Word 文档：[下载 {file_name}]({url})",
        }, ensure_ascii=False)

    @staticmethod
    def _normalize_file_name(file_name: Any) -> str:
        normalized = os.path.basename((file_name or "").strip()).strip(" .")
        if not normalized:
            return ""
        stem = normalized[:-5] if normalized.lower().endswith(".docx") else normalized
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")[:60] or "document"
        # ASCII URL names preserve the download whitelist; unique names prevent
        # another conversation overwriting and claiming an existing artifact.
        return f"word_{stem}_{uuid.uuid4().hex[:12]}.docx"

    @staticmethod
    def _split_paragraphs(content: str) -> list[str]:
        paragraphs = [line.strip() for line in content.splitlines() if line.strip()]
        return paragraphs or [content.strip()]
