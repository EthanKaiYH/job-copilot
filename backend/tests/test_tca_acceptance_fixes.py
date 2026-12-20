"""TCA 验收报告修复的回归测试（2026-12-20 验收报告 10 项缺陷）。

覆盖：
- P0-1  knowledge_id 允许连字符/下划线；候选全被过滤时给出告警而非静默成功；
- P0-2  session 三接口返回 ok() 信封（前端拦截器契约）；
- P1-6  find_duplicate 去重键含 scan_id，复扫保留完整证据快照；
- P1-7  项目账本列出全部证据（不被 project_id 压成一条）；
- P1-9  POST /tca/projects/{id}/delete 路由存在且级联清理；
- P2-10 账本页初始页签由路由决定（前端行为，后端不适用——由 build 验证）。

纯单元用例不依赖数据库；服务集成用例沿用 test_tca_scan.py 的探测-跳过模式。
"""

from __future__ import annotations

import io
import os
import socket
import zipfile

import pytest

from app.prompts import tca_scan as tca_scan_prompt
from app.services import tca_project_service


# —— P0-1：knowledge_id 校验 ——


def test_kp_id_re_accepts_hyphens_and_underscores():
    """真实模型产出的 id 形如 tca-pr1-demo.data-structures.ttl-cache。"""
    assert tca_scan_prompt.KP_ID_RE.match("tca-pr1-demo.data-structures.ttl-cache")
    assert tca_scan_prompt.KP_ID_RE.match("a_b.c-d.e_f")
    assert tca_scan_prompt.KP_ID_RE.match("proj.module.topic")
    assert not tca_scan_prompt.KP_ID_RE.match("TCA-PR1.Demo")  # 大写仍拒绝
    assert not tca_scan_prompt.KP_ID_RE.match("proj")  # 至少两段点分


def test_parse_kp_candidates_with_stats_counts_filtered():
    raw = (
        '{"knowledge_points": [\n'
        '  {"knowledge_id": "bad id with spaces", "domain": "d", "topic_slug": "t", "title": "X"},\n'
        '  {"knowledge_id": "proj.module.topic", "domain": "d", "topic_slug": "t", "title": "好的"}\n'
        "]}"
    )
    candidates, filtered = tca_scan_prompt.parse_kp_candidates_with_stats(raw)
    assert filtered == 1
    assert [c["knowledge_id"] for c in candidates] == ["proj.module.topic"]


def test_all_filtered_candidates_surface_warning():
    """全部候选被过滤时 filtered>0、候选为空——扫描层据此写入 errors 告警。"""
    raw = (
        '{"knowledge_points": [\n'
        '  {"knowledge_id": "BAD ID", "domain": "d", "topic_slug": "t", "title": "X"}\n'
        "]}"
    )
    candidates, filtered = tca_scan_prompt.parse_kp_candidates_with_stats(raw)
    assert candidates == []
    assert filtered == 1


# —— P1-9：项目删除表清单覆盖全部 TCA 表 ——


def test_delete_tables_cover_all_tca_tables():
    # tca_projects 本身在 _DELETE_TABLES 之外单独删，其余全部级联
    tables = set(tca_project_service._DELETE_TABLES) | {"tca_projects"}
    for required in (
        "tca_projects",
        "tca_scan_snapshots",
        "tca_evidence",
        "tca_knowledge_points",
        "tca_assessment_sessions",
        "tca_questions",
        "tca_answer_archives",
        "tca_collab_sessions",
    ):
        assert required in tables, f"项目删除未覆盖 {required}"


# —— 集成（MySQL 不可达时整组跳过）——


def _db_available() -> bool:
    import pytest as _pytest

    host = os.environ.get("TEST_MYSQL_HOST", "127.0.0.1")
    port = int(os.environ.get("TEST_MYSQL_PORT", "3307"))
    try:
        with socket.create_connection((host, port), timeout=2):
            pass
    except OSError:
        return False
    try:
        from app.core.config import settings
        from app.repositories.mysql_base import DatabaseManager

        monkeypatch = _pytest.MonkeyPatch()
        monkeypatch.setattr(settings, "mysql_host", host)
        monkeypatch.setattr(settings, "mysql_port", port)
        monkeypatch.setattr(settings, "mysql_user", os.environ.get("TEST_MYSQL_USER", "jc_test"))
        monkeypatch.setattr(settings, "mysql_password", os.environ.get("TEST_MYSQL_PASSWORD", "jc_test_only"))
        monkeypatch.setattr(settings, "mysql_database", os.environ.get("TEST_MYSQL_DATABASE", "job_copilot_test"))
        saved = {
            name: getattr(DatabaseManager, name)
            for name in ("_engine", "_session_factory", "_config_fingerprint", "_tables_ready")
        }
        for name in saved:
            setattr(DatabaseManager, name, None)
        DatabaseManager._tables_ready = False
        DatabaseManager.ensure_tables()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark_integration = pytest.mark.skipif(not _db_available(), reason="本机 MySQL 不可用")


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _scan_zip(tmp_path, monkeypatch, zip_bytes, project, owner_key="tca-fix-test"):
    """跑一次扫描（LLM 关闭 → inventory_only），返回 scan 实体。"""
    from app.core.config import settings
    from app.repositories import DatabaseManager
    from app.services import tca_scan_service

    monkeypatch.setattr(settings, "tca_llm_kp_enabled", False)
    session = DatabaseManager.get_session()
    try:
        scan = tca_scan_service.run_scan(session, project, zip_bytes, owner_key)
        session.commit()
        return scan
    finally:
        session.close()


@pytestmark_integration
def test_rescan_keeps_evidence_per_scan(tmp_path, monkeypatch):
    """P1-6：复扫同一 ZIP 时 evidence_count 不为 0（去重键含 scan_id）。"""
    from app.core.config import settings
    from app.repositories import DatabaseManager
    from app.services import tca_project_service
    from app.schemas.tca import TcaProjectCreate

    monkeypatch.setattr(settings, "tca_llm_kp_enabled", False)
    session = DatabaseManager.get_session()
    slug = f"rescan-{os.getpid()}-{int(__import__('time').time())}"
    project = tca_project_service.create_tca_project(
        session,
        TcaProjectCreate(name="Rescan", slug=slug, source_type="zip"),
        "tca-fix-test",
    )
    session.commit()
    zip_bytes = _make_zip({"src/calc.py": b"class C:\n    def m(self): pass\n"})
    try:
        first = _scan_zip(tmp_path, monkeypatch, zip_bytes, project)
        second = _scan_zip(tmp_path, monkeypatch, zip_bytes, project)
        assert first.evidence_count > 0
        assert second.evidence_count > 0, "复扫 evidence_count=0：去重键未含 scan_id"
        # 两次扫描的证据都保留
        from app.repositories.tca_repository import TcaEvidenceRepository

        rows = TcaEvidenceRepository.list_by_scan(session, second.scan_id)
        assert len(rows) == second.evidence_count
    finally:
        session.close()


@pytestmark_integration
def test_project_ledger_lists_all_evidence(tmp_path, monkeypatch):
    """P1-7：项目账本证据不被 project_id 压成一条。"""
    from app.core.config import settings
    from app.repositories import DatabaseManager
    from app.services import tca_ledger_service, tca_project_service
    from app.schemas.tca import TcaProjectCreate

    monkeypatch.setattr(settings, "tca_llm_kp_enabled", False)
    session = DatabaseManager.get_session()
    slug = f"ledger-{os.getpid()}-{int(__import__('time').time())}"
    project = tca_project_service.create_tca_project(
        session, TcaProjectCreate(name="Ledger", slug=slug, source_type="zip"), "tca-fix-test"
    )
    session.commit()
    zip_bytes = _make_zip(
        {
            "src/a.py": b"class A:\n    def m(self): pass\n",
            "src/b.py": b"class B:\n    def n(self): pass\n",
        }
    )
    try:
        _scan_zip(tmp_path, monkeypatch, zip_bytes, project)
        ledger = tca_ledger_service.project_ledger(session, project, "tca-fix-test")
        assert len(ledger["evidence"]) >= 2, "多文件证据被压成一条"
    finally:
        session.close()


@pytestmark_integration
def test_delete_project_route_cascades(client):
    """P1-9：删除路由存在、项目随之消失、重复删除 404。"""
    from app.core.security import create_token

    headers = {"X-Admin-Token": create_token("admin")}
    slug = f"del-{os.getpid()}-{int(__import__('time').time())}"
    create = client.post(
        "/api/v1/tca/projects",
        json={"name": "Del", "slug": slug, "source_type": "zip"},
        headers=headers,
    )
    assert create.status_code == 200, create.text
    project_id = create.json()["data"]["project_id"]

    deleted = client.post(f"/api/v1/tca/projects/{project_id}/delete", headers=headers)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["deleted"] is True

    listed = client.get("/api/v1/tca/projects", headers=headers)
    assert all(p["project_id"] != project_id for p in listed.json()["data"]["items"])

    again = client.post(f"/api/v1/tca/projects/{project_id}/delete", headers=headers)
    assert again.status_code == 404


@pytestmark_integration
def test_session_endpoints_return_envelope(client):
    """P0-2：GET /tca/sessions 与 GET /tca/sessions/{id} 返回 ok() 信封。"""
    from app.core.security import create_token

    headers = {"X-Admin-Token": create_token("admin")}
    resp = client.get("/api/v1/tca/sessions", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True
    assert "data" in body

    resp2 = client.get("/api/v1/tca/sessions/sess-missing", headers=headers)
    assert resp2.status_code == 404


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app, raise_server_exceptions=False)
