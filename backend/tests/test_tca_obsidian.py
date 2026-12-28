"""Phase 7：Obsidian 同步（可选集成）测试。

纪律：未配置不写文件、不虚报；只写 vault/TCA/；同内容去重；不同内容不覆盖手写笔记。
"""

from __future__ import annotations

import pytest

from app.services import tca_obsidian_service


@pytest.fixture()
def configured(tmp_path, monkeypatch):
    monkeypatch.setattr(tca_obsidian_service.settings, "tca_obsidian_enabled", True)
    monkeypatch.setattr(
        tca_obsidian_service.settings, "tca_obsidian_vault", str(tmp_path / "vault")
    )
    return tmp_path / "vault"


def test_not_configured_writes_nothing(tmp_path, monkeypatch):
    """未配置/未开启：不写文件、不虚报同步。"""
    monkeypatch.setattr(tca_obsidian_service.settings, "tca_obsidian_enabled", False)
    monkeypatch.setattr(
        tca_obsidian_service.settings, "tca_obsidian_vault", str(tmp_path / "vault")
    )
    result = tca_obsidian_service.sync_note("# 笔记", "note.md")
    assert result["status"] == "not_configured"
    assert result["path"] == ""
    assert not (tmp_path / "vault").exists()


def test_sync_writes_inside_vault_tca_subdir(configured):
    """配置后只写 vault/TCA/ 子目录。"""
    result = tca_obsidian_service.sync_note("# 能力账本", "ledger.md")
    assert result["status"] == "synced"
    target = configured / "TCA" / "ledger.md"
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == "# 能力账本"


def test_same_content_deduplicated(configured):
    """同内容重复同步：去重，不重复写文件。"""
    md = "# 同一篇内容"
    first = tca_obsidian_service.sync_note(md, "dup.md")
    assert first["status"] == "synced"
    second = tca_obsidian_service.sync_note(md, "dup.md")
    assert second["status"] == "synced"
    assert second.get("deduplicated") is True
    files = list((configured / "TCA").glob("dup*.md"))
    assert len(files) == 1


def test_existing_different_content_writes_variant(configured):
    """目标文件已存在且内容不同：不覆盖手写笔记，写 -sha8 变体。"""
    target_dir = configured / "TCA"
    target_dir.mkdir(parents=True)
    handwritten = target_dir / "mine.md"
    handwritten.write_text("# 我的手写笔记", encoding="utf-8")

    result = tca_obsidian_service.sync_note("# 同步内容", "mine.md")
    assert result["status"] == "synced"
    assert handwritten.read_text(encoding="utf-8") == "# 我的手写笔记"
    variants = [p for p in target_dir.glob("mine-*.md")]
    assert len(variants) == 1
    assert variants[0].read_text(encoding="utf-8") == "# 同步内容"


def test_read_only_check(configured, monkeypatch):
    """只读检查：未配置 → writable False；配置且目录存在 → writable True。"""
    monkeypatch.setattr(tca_obsidian_service.settings, "tca_obsidian_vault", "")
    assert tca_obsidian_service.read_only_check()["writable"] is False

    configured.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        tca_obsidian_service.settings, "tca_obsidian_vault", str(configured)
    )
    check = tca_obsidian_service.read_only_check()
    assert check["writable"] is True
    assert check["vault"] == str(configured.resolve())
