from pathlib import Path

import pytest

from app.services.builtin_knowledge_service import BuiltinKnowledgeService
from app.services.document_index_service import DocumentIndexService
from app.utils import ResourceUtils


@pytest.mark.parametrize("value", ["../outside", "/tmp/index", r"C:\outside", r"..\outside"])
def test_conversation_index_rejects_user_paths(value):
    with pytest.raises(ValueError, match="Invalid conversation ID"):
        DocumentIndexService._get_conversation_index_dir(value)


def test_unsigned_files_rejected_before_loading(monkeypatch, tmp_path):
    monkeypatch.setattr(ResourceUtils, "_RESOURCE_PATH", str(tmp_path))
    service = BuiltinKnowledgeService()
    directory = Path(service._get_index_dir())
    directory.mkdir()
    (directory / "index.faiss").write_bytes(b"unknown")
    (directory / "index.pkl").write_bytes(b"unknown")
    monkeypatch.setattr(service, "_ensure_embeddings", lambda: pytest.fail("unsigned index accepted"))
    assert service._load_db() is None
