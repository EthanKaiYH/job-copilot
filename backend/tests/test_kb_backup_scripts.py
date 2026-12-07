"""ISSUE-16b：kb_export / kb_import 脚本的护栏与校验逻辑。

覆盖：manifest 校验失败拒绝导入；--apply 对非回环地址拒绝；dry-run 不落库；
--from-api-json 离线转换。真实 MySQL 上的恢复演练在 tests/test_mysql_integration.py。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

import app.repositories  # noqa: F401
from app.core.config import settings
from app.repositories.knowledge_entry_repository import KnowledgeEntry
from app.repositories.mysql_base import Base, DatabaseManager
from scripts.kb_export import build_manifest, main as export_main, write_export
from scripts.kb_import import load_jsonl_with_manifest, main as import_main


@pytest.fixture(scope="module")
def _patch_db():
    engine = create_engine(
        "sqlite:///file:kb_backup_test?mode=memory&cache=shared&uri=true",
        future=True,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = scoped_session(
        sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    )
    original = {
        name: DatabaseManager.__dict__.get(name)
        for name in ("get_session", "ensure_tables", "remove_session")
    }

    @classmethod
    def _get(cls):
        return factory()

    @classmethod
    def _ensure(cls):
        pass

    @classmethod
    def _remove(cls):
        factory.remove()

    DatabaseManager.get_session = _get
    DatabaseManager.ensure_tables = _ensure
    DatabaseManager.remove_session = _remove
    yield
    factory.remove()
    for name, impl in original.items():
        setattr(DatabaseManager, name, impl)


@pytest.fixture(autouse=True)
def _clean_entries(_patch_db):
    yield
    session = DatabaseManager.get_session()
    try:
        with session.begin():
            for row in session.query(KnowledgeEntry).all():
                session.delete(row)
    finally:
        DatabaseManager.remove_session()


def _sample_entries() -> list[dict]:
    return [
        {
            "entry_id": "ke_seed_aaaabbbbcccc",
            "title": "示例条目一",
            "category": "general",
            "content": "示例条目一的正文，用于导出导入往返验证",
            "source": "seed",
            "status": "approved",
            "version": 1,
            "updated_at": None,
        },
        {
            "entry_id": "ke_user111122223333",
            "title": "示例条目二",
            "category": "database",
            "content": "示例条目二的正文，来自用户提交",
            "source": "user",
            "status": "approved",
            "version": 2,
            "updated_at": "2026-11-14T10:00:00",
        },
    ]


def _write_backup(tmp_path: Path, entries: list[dict] | None = None, manifest_override: dict | None = None) -> Path:
    entries = _sample_entries() if entries is None else entries
    jsonl_path = tmp_path / "backup.jsonl"
    manifest = write_export(entries, jsonl_path)
    if manifest_override is not None:
        manifest = {**manifest, **manifest_override}
        jsonl_path.with_suffix(jsonl_path.suffix + ".manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )
    return jsonl_path


# ---------------------------------------------------------------------------
# manifest 校验
# ---------------------------------------------------------------------------
def test_manifest_count_mismatch_rejects_import(tmp_path):
    jsonl_path = _write_backup(tmp_path, manifest_override={"count": 99})
    with pytest.raises(SystemExit, match="条目数"):
        load_jsonl_with_manifest(jsonl_path)


def test_manifest_sha256_mismatch_rejects_import(tmp_path):
    # 改内容不改 manifest：文件被篡改/截断的模拟
    entries = _sample_entries()
    entries[0]["content"] = "被篡改后的正文"
    jsonl_path = _write_backup(tmp_path, entries, manifest_override={"sha256": "0" * 64})
    with pytest.raises(SystemExit, match="sha256"):
        load_jsonl_with_manifest(jsonl_path)


def test_missing_manifest_rejects_import(tmp_path):
    jsonl_path = tmp_path / "backup.jsonl"
    jsonl_path.write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit, match="manifest"):
        load_jsonl_with_manifest(jsonl_path)


def test_bad_schema_version_rejects_import(tmp_path):
    jsonl_path = _write_backup(tmp_path, manifest_override={"schema_version": 2})
    with pytest.raises(SystemExit, match="schema_version"):
        load_jsonl_with_manifest(jsonl_path)


def test_valid_manifest_loads_entries(tmp_path):
    jsonl_path = _write_backup(tmp_path)
    entries = load_jsonl_with_manifest(jsonl_path)
    assert len(entries) == 2
    assert entries[1]["entry_id"] == "ke_user111122223333"


# ---------------------------------------------------------------------------
# main 入口护栏
# ---------------------------------------------------------------------------
def test_apply_rejects_non_loopback(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mysql_host", "10.0.0.5")
    jsonl_path = _write_backup(tmp_path)
    assert import_main([str(jsonl_path), "--apply"]) == 2  # 非回环地址，拒绝写库


def test_dry_run_writes_nothing(tmp_path):
    jsonl_path = _write_backup(tmp_path)
    assert import_main([str(jsonl_path)]) == 0
    session = DatabaseManager.get_session()
    try:
        assert session.query(KnowledgeEntry).count() == 0  # dry-run 不落库
    finally:
        DatabaseManager.remove_session()


def test_export_script_rejects_non_loopback(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mysql_host", "10.0.0.5")
    assert export_main(["--out", str(tmp_path / "x.jsonl")]) == 2


def test_export_from_api_json_offline(tmp_path):
    """管理员保存的 /knowledge/export 响应 → JSONL + manifest，全程不连库。"""
    response = {
        "code": "success",
        "data": {
            "schema_version": 1,
            "exported_at": "2026-11-14T10:00:00",
            "count": 2,
            "sha256": "whatever",
            "entries": _sample_entries(),
        },
    }
    api_file = tmp_path / "export_response.json"
    api_file.write_text(json.dumps(response, ensure_ascii=False), encoding="utf-8")

    out = tmp_path / "converted.jsonl"
    assert export_main(["--from-api-json", str(api_file), "--out", str(out)]) == 0

    manifest = json.loads(out.with_suffix(out.suffix + ".manifest.json").read_text(encoding="utf-8"))
    assert manifest["count"] == 2
    assert manifest["sha256"] == build_manifest(_sample_entries())["sha256"]
    # 转出的 JSONL 能被 kb_import 正常校验
    assert len(load_jsonl_with_manifest(out)) == 2


def test_export_from_api_json_rejects_non_response_file(tmp_path):
    api_file = tmp_path / "not_a_response.json"
    api_file.write_text(json.dumps({"foo": "bar"}), encoding="utf-8")
    with pytest.raises(SystemExit, match="data.entries"):
        export_main(["--from-api-json", str(api_file), "--out", str(tmp_path / "x.jsonl")])


# ---------------------------------------------------------------------------
# build_manifest：sha256 与服务层 export_entries 同一算法
# ---------------------------------------------------------------------------
def test_build_manifest_sha256_algorithm():
    entries = _sample_entries()
    import hashlib

    canonical = json.dumps(entries, sort_keys=True, ensure_ascii=False)
    manifest = build_manifest(entries)
    assert manifest["count"] == 2
    assert manifest["sha256"] == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert manifest["status_counts"] == {"approved": 2}
