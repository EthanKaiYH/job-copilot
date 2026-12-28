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
from uuid import uuid4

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


# —— TCA-BUG-05：删除表覆盖全部 16 张 TCA 表 ——


def test_delete_tables_cover_all_tca_tables():
    # 8 张直接 project_id + 8 张子查询 + tca_projects 本身
    direct = set(tca_project_service._DIRECT_PROJECT_TABLES)
    subquery_tables = {sub for sub, _, _, _ in tca_project_service._SUBQUERY_TABLES}
    assert len(direct) == 8
    assert len(subquery_tables) == 8
    assert direct | subquery_tables | {"tca_projects"} == {
        "tca_collab_sessions",
        "tca_interview_reports",
        "tca_training_plans",
        "tca_questions",
        "tca_assessment_sessions",
        "tca_knowledge_points",
        "tca_evidence",
        "tca_scan_snapshots",
        "tca_collab_tasks",
        "tca_answer_archives",
        "tca_teaching_events",
        "tca_level_history",
        "tca_competency_records",
        "tca_dimension_evidence",
        "tca_help_events",
        "tca_question_attempts",
        "tca_projects",
    }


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
        # run_project_scan 需要实体（含 owner_key）；测试里 project 可能是实体或 id
        if not isinstance(project, str):
            entity = project
        else:
            from app.services import tca_project_service

            entity = tca_project_service.get_tca_project_entity(session, project, owner_key)
        scan = tca_scan_service.run_project_scan(session, entity, zip_bytes, owner_key)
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
        first = _scan_zip(tmp_path, monkeypatch, zip_bytes, project.project_id)
        second = _scan_zip(tmp_path, monkeypatch, zip_bytes, project.project_id)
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
        entity = tca_project_service.get_tca_project_entity(
            session, project.project_id, "tca-fix-test"
        )
        _scan_zip(tmp_path, monkeypatch, zip_bytes, entity)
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
    assert body["code"] == "success"
    assert "data" in body

    resp2 = client.get("/api/v1/tca/sessions/sess-missing", headers=headers)
    assert resp2.status_code == 404


# —— 第二轮验收报告（2026-12-21）——


def _make_env(monkeypatch, personal_level="L2"):
    """项目 + 已确认 KP（personal_level 可指定），返回 (session, project, kp)。"""
    from datetime import datetime, timezone
    from uuid import uuid4

    from app.repositories import (
        DatabaseManager,
        TcaKnowledgePointRepository,
        TcaProjectRepository,
    )

    session = DatabaseManager.get_session()
    project_id = f"acc2-{uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)
    project = TcaProjectRepository.create(
        session,
        project_id=project_id,
        owner_key="admin",
        name="Acc2",
        slug=f"acc2-{uuid4().hex[:8]}",
        source_type="zip",
        created_at=now,
        updated_at=now,
    )
    kp = TcaKnowledgePointRepository.create(
        session,
        knowledge_id=f"{project_id}.core.basic",
        project_id=project.project_id,
        owner_key="admin",
        scan_id="scan_manual",
        domain="core",
        topic_slug="basic",
        title="基础原理",
        review_status="confirmed",
        personal_level=personal_level,
    )
    session.commit()
    return session, project, kp


@pytestmark_integration
def test_pending_rubric_confirm_keeps_level(tmp_path, monkeypatch):
    """TCA-BUG-02：rubric pending（总分 None）+ confirm_ledger 不降级、无假历史。"""
    from app.repositories import TcaKnowledgePointRepository, TcaLevelHistoryRepository
    from app.services import tca_assess_service

    session, project, kp = _make_env(monkeypatch, personal_level="L2")

    def fake_generate_question(session_, sess, k, order, followup_text):
        return {
            "question_id": f"q-{k.knowledge_id}-1",
            "question_type": "open",
            "coverage": "principle",
            "stem": f"请解释 {k.title} 的核心原理",
            "rubric": {
                "acceptable_points": [],
                "project_evidence": [],
                "key_mechanisms": [],
                "common_misconceptions": [],
                "verification_status": "pending",
                "verification_scope": "static",
            },
        }

    def fake_evaluate(session_, sess, question, attempt):
        # 全部维度 pending → 总分 None → decision.level None
        return {
            "claims": [],
            "correct_points": [],
            "gaps": [],
            "dimension_scores": {
                "principle": None,
                "implementation": None,
                "reasoning": None,
                "verification": None,
                "transfer": None,
            },
            "dimension_reasons": {},
            "needs_followup": False,
            "next_question": None,
            "confidence": 0.5,
        }

    monkeypatch.setattr(tca_assess_service, "_generate_question", fake_generate_question)
    monkeypatch.setattr(tca_assess_service, "_evaluate_answer", fake_evaluate)
    monkeypatch.setattr(tca_assess_service.settings, "tca_assess_enabled", True)

    try:
        sess = tca_assess_service.create_session(
            session, project, [kp.knowledge_id], "admin"
        )
        session.commit()
        tca_assess_service._current_question(session, sess)  # 确认已备好首题
        tca_assess_service.submit_answer(
            session, sess.session_id, "admin",
            raw_answer="我的回答", idempotency_key=f"idem-acc-{uuid4().hex[:8]}",
        )
        session.commit()
        report = tca_assess_service.finish(session, sess.session_id, "admin")
        assert report["decision"]["total"] is None
        assert report["ledger_proposal"]["level_after"] == "L2"

        result = tca_assess_service.confirm_ledger(session, sess.session_id, "admin")
        assert result["history_appended"] is False
        assert result["level_to"] == "L2"

        refreshed = TcaKnowledgePointRepository.get_by_knowledge_id(
            session, kp.knowledge_id
        )
        assert refreshed.personal_level == "L2", "pending 报告把 L2 误降为 L0"

        rows = TcaLevelHistoryRepository.list_by_owner_and_kp(
            session, "admin", kp.knowledge_id
        )
        assert all(
            not (r.level_from == "L2" and r.level_to == "L0")
            for r in rows
        ), "出现 L2→L0 的误降历史"
    finally:
        session.close()


@pytestmark_integration
def test_interview_last_answer_clears_current_question(tmp_path, monkeypatch):
    """TCA-BUG-03：最后一题答完后 current_question_id 清空。"""
    from app.services import tca_interview_service

    session, project, kp = _make_env(monkeypatch)

    def fake_generate_question(session_, sess, k, order):
        return {
            "question_id": f"iq-{k.knowledge_id}-1",
            "question_type": "open",
            "coverage": "principle",
            "stem": f"深挖 {k.title}",
            "rubric": {"acceptable_points": ["要点"], "verification_status": "ready"},
        }

    monkeypatch.setattr(tca_interview_service, "_generate_question", fake_generate_question)

    def fake_chat(llm, system_prompt, user_prompt):
        # finish_interview 的四维报告：全 pending 维度
        return (
            '{"dimension_scores": {"technical_correctness": null, "project_relevance": null,'
            ' "expression_clarity": null, "evidence_credibility": null},'
            ' "notes": "回答未覆盖原理", "todos": []}'
        )

    monkeypatch.setattr(tca_interview_service, "_chat", fake_chat)

    try:
        sess = tca_interview_service.start_interview(
            session, project, [kp.knowledge_id], "admin"
        )
        session.commit()
        question = tca_interview_service._current_question(session, sess)
        assert question is not None
        tca_interview_service.submit_answer(
            session, sess, "admin",
            raw_answer="回答", idempotency_key=f"idem-iq-{uuid4().hex[:8]}",
        )
        session.commit()
        assert sess.current_question_id in (None, ""), "最后一题答完未清空 current_question_id"
        state = tca_interview_service.get_interview_state(session, sess.session_id, "admin")
        assert state["current_question"] is None
        report = tca_interview_service.finish_interview(session, sess.session_id, "admin")
        assert "dimension_scores" in report
    finally:
        session.close()


@pytestmark_integration
def test_collab_create_then_list_tasks(client):
    """TCA-BUG-04：创建 COLLAB 后 commit，GET tasks 200、DB 有行。"""
    from app.core.security import create_token

    headers = {"X-Admin-Token": create_token("admin")}
    slug = f"collab-{os.getpid()}-{int(__import__('time').time())}"
    create = client.post(
        "/api/v1/tca/projects",
        json={"name": "Collab", "slug": slug, "source_type": "zip"},
        headers=headers,
    )
    project_id = create.json()["data"]["project_id"]

    created = client.post(
        "/api/v1/tca/collab",
        json={"project_id": project_id, "topic": "异步任务拆分"},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    collab_id = created.json()["data"]["collab_id"]

    tasks = client.get(f"/api/v1/tca/collab/{collab_id}/tasks", headers=headers)
    assert tasks.status_code == 200, tasks.text
    assert tasks.json()["code"] == "success"


@pytestmark_integration
def test_project_ledger_evidence_uses_baseline_scan(tmp_path, monkeypatch):
    """TCA-BUG-11：同一 ZIP 扫两次，账本证据只计基线（最新）扫描。"""
    from app.services import tca_ledger_service

    session, project, _kp = _make_env(monkeypatch)
    zip_bytes = _make_zip(
        {
            "src/a.py": b"class A:\n    def m(self): pass\n",
            "src/b.py": b"class B:\n    def n(self): pass\n",
        }
    )
    try:
        first = _scan_zip(tmp_path, monkeypatch, zip_bytes, project.project_id, "admin")
        second = _scan_zip(tmp_path, monkeypatch, zip_bytes, project.project_id, "admin")
        assert first.evidence_count == second.evidence_count > 0
        ledger = tca_ledger_service.project_ledger(session, project, "admin")
        assert ledger["scan_baseline"] == second.scan_id
        assert len(ledger["evidence"]) == second.evidence_count, f"账本证据重复：{len(ledger['evidence'])}"
    finally:
        session.close()


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app, raise_server_exceptions=False)
