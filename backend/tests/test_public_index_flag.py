"""ISSUE-17B：公共索引兜底默认关闭。

公共索引 resources/faiss_index/ 是历史原型遗留的电商演示数据：
默认（public_index_enabled=False）即使目录存在也不参与检索；
显式开启但目录缺失时同样返回 None，不能抛异常。
"""

from __future__ import annotations

from app.core.config import settings
from app.services.document_index_service import DocumentIndexService


def _patch_public_path(monkeypatch, path: str) -> None:
    monkeypatch.setattr(
        "app.services.document_index_service.ResourceUtils.get_resource_path",
        lambda filename: path,
    )


def test_disabled_returns_none_even_when_dir_exists(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "public_index_enabled", False)
    _patch_public_path(monkeypatch, str(tmp_path))  # 目录存在（tmp_path 真实存在）
    service = DocumentIndexService()

    assert service._load_public_retriever() is None


def test_enabled_returns_none_when_dir_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "public_index_enabled", True)
    _patch_public_path(monkeypatch, str(tmp_path / "no_such_index_dir"))
    service = DocumentIndexService()

    assert service._load_public_retriever() is None


def test_no_session_index_and_disabled_public_gives_empty_source(monkeypatch):
    """会话无索引且公共索引关闭：source 必须是空串，不再出现 'public'。"""
    monkeypatch.setattr(settings, "public_index_enabled", False)
    service = DocumentIndexService()
    service._load_conversation_db = lambda conversation_id: None
    service._load_public_retriever = lambda: None
    service.builtin_knowledge_service = None  # 不注入知识库，避免碰数据库

    result = service.get_context_with_details("conv_none", "有哪些电商产品在售")

    assert result["source"] == ""
    assert result["documents"] == []
    assert result["context"] == ""
