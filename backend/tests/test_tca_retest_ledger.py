"""Phase 4：RETEST 变式纪律 + 账本只追加 + Markdown 导出（计划 §9.3 / §10.5 / §11.3）。

RETEST 纪律：
- 已暴露题必须变式（changed_aspect 声明 + 题面不得重复原题）；
- 新题记录 variant_of；旧题 / 旧 attempt / 旧报告不动（历史只追加）。

账本纪律：
- 等级变化写入 TcaLevelHistory，只追加；
- Project/Personal Ledger 从数据库读取；导出只是临时视图。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from app.core.config import settings
from app.repositories import (
    DatabaseManager,
    TcaAssessmentSessionRepository,
    TcaCompetencyRecordRepository,
    TcaEvidenceRepository,
    TcaKnowledgePointRepository,
    TcaLevelHistoryRepository,
    TcaProjectRepository,
    TcaQuestionAttemptRepository,
    TcaQuestionRepository,
    TcaScanSnapshotRepository,
)
from app.services import (
    tca_assess_service,
    tca_export_service,
    tca_ledger_service,
    tca_retest_service,
)


def _db_available() -> bool:
    """先做 TCP 预检：MySQL 不可达时秒级跳过，避免连接池长超时挂起。

    目标库默认是 deploy/docker-compose.dev.yml 起的 127.0.0.1:3307
    （TEST_MYSQL_PORT 可覆盖）；conftest 把 MYSQL_PORT 强制为 1，
    这里像 test_mysql_integration.py 一样把 settings/DatabaseManager
    指向测试库，指纹变化后下一次 get_session 走新引擎。
    """
    import os
    import socket

    host = os.environ.get("TEST_MYSQL_HOST", "127.0.0.1")
    port = int(os.environ.get("TEST_MYSQL_PORT", "3307"))
    try:
        with socket.create_connection((host, port), timeout=2):
            pass
    except OSError:
        return False
    try:
        monkeypatch = pytest.MonkeyPatch()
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
    except Exception:  # noqa: BLE001 TCP 可达但建表失败也跳过
        return False


pytestmark = pytest.mark.skipif(not _db_available(), reason="本机 MySQL 不可用")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """项目 + 已确认 KP + 已作答原题（answer_exposure=yes → 必须变式）。"""

    monkeypatch.setattr(tca_assess_service.settings, "tca_assess_enabled", True)

    def fake_generate_question(session, sess, kp, order, followup_text):
        return {
            "question_id": f"q-{kp.knowledge_id}-1",
            "question_type": "open",
            "coverage": "principle",
            "stem": f"请解释 {kp.title} 的核心原理",
            "rubric": {
                "acceptable_points": ["核心原理 A"],
                "project_evidence": [],
                "key_mechanisms": [],
                "common_misconceptions": [],
                "verification_status": "ready",
                "verification_scope": "static",
            },
        }

    def fake_evaluate(session, sess, question, attempt):
        return {
            "claims": [{"claim": "回答了核心原理", "support": "inferred", "evidence": ""}],
            "correct_points": ["核心原理 A"],
            "gaps": [],
            "dimension_scores": {
                "principle": 4,
                "implementation": 3,
                "reasoning": 3,
                "verification": 3,
                "transfer": 3,
            },
            "dimension_reasons": {},
            "needs_followup": False,
            "next_question": None,
            "confidence": 0.9,
        }

    monkeypatch.setattr(tca_assess_service, "_generate_question", fake_generate_question)
    monkeypatch.setattr(tca_assess_service, "_evaluate_answer", fake_evaluate)

    session = DatabaseManager.get_session()
    now = datetime.now(timezone.utc)
    # 每次运行用唯一项目 ID：固定 ID + commit 会让失败运行的残留数据阻塞下一次
    project_id = f"retest-{uuid.uuid4().hex[:12]}"
    scan_id = f"scan-{uuid.uuid4().hex[:12]}"
    project = TcaProjectRepository.create(
        session,
        project_id=project_id,
        owner_key="admin",
        name="Retest Project",
        slug=f"retest-{uuid.uuid4().hex[:8]}",
        source_type="zip",
        created_at=now,
        updated_at=now,
    )
    kp = TcaKnowledgePointRepository.create(
        session,
        knowledge_id=f"{project_id}.core.basic",
        project_id=project.project_id,
        owner_key="admin",
        scan_id=scan_id,
        domain="core",
        topic_slug="basic",
        title="基础原理",
        review_status="confirmed",
        personal_level="L0",
        created_at=now,
        updated_at=now,
    )
    TcaEvidenceRepository.create(
        session,
        evidence_id=f"ev-{uuid.uuid4().hex[:8]}",
        project_id=project.project_id,
        owner_key="admin",
        scan_id=scan_id,
        file_path="src/core.py",
        symbol="CoreClass",
        line_start=1,
        line_end=10,
        evidence_type="implementation",
        category="core",
        fact_status="verified",
        created_at=datetime.now(timezone.utc),
    )
    TcaScanSnapshotRepository.create(
        session,
        scan_id=scan_id,
        project_id=project.project_id,
        owner_key="admin",
        status="done",
        started_at=now,
        completed_at=now,
        file_count=1,
        symbol_count=1,
        evidence_count=1,
        kp_count=1,
    )
    session.commit()
    return {"session": session, "project": project, "kp": kp, "scan_id": scan_id}


def _make_assess_session(env):
    """创建 ASSESS 会话并作答原题（暴露答案 → 必须变式）。"""
    sess = tca_assess_service.create_session(
        env["session"],
        env["project"],
        [env["kp"].knowledge_id],
        "admin",
        conditions="closed",
    )
    result = tca_assess_service.submit_answer(
        env["session"],
        sess.session_id,
        "admin",
        raw_answer="核心原理是 A",
        idempotency_key=f"retest-idem-{uuid.uuid4().hex[:8]}",
        exposure_declaration="yes",
    )
    assert result["attempt"]["answer_exposure"] == "yes"
    return sess


def _fake_variant(monkeypatch, must_vary_seen: dict):
    """记录 must_vary 并返回一个真正不同的变式题面。"""

    def fake(session, sess, project, kp, *, prior_stem, original_question_id,
            prior_gaps, must_vary):
        must_vary_seen["must_vary"] = must_vary
        must_vary_seen["prior_stem"] = prior_stem
        return {
            "question_id": f"q-{kp.knowledge_id}-variant",
            "question_type": "analysis",
            "coverage": "principle",
            "stem": "如果核心原理 A 在并发场景下失效，请分析失效条件与恢复策略",
            "changed_aspect": "改变了故障场景与推导对象（并发失效条件）",
            "rubric": {
                "acceptable_points": ["并发失效分析"],
                "project_evidence": [],
                "key_mechanisms": [],
                "common_misconceptions": [],
                "verification_status": "ready",
                "verification_scope": "static",
            },
        }

    monkeypatch.setattr(tca_retest_service, "_generate_variant", fake)


# —— RETEST 变式纪律（§9.3）——


def test_retest_exposed_question_must_vary(env, monkeypatch):
    """已暴露原题 → RETEST 必须变式：changed_aspect 非空、题面不同、variant_of 链接。"""
    seen: dict = {}
    _fake_variant(monkeypatch, seen)
    prior = _make_assess_session(env)

    sess = tca_retest_service.create_retest(env["session"], prior, "admin")
    assert seen["must_vary"] is True

    detail = tca_retest_service.retest_detail(env["session"], sess.session_id, "admin")
    assert detail["mode"] == "RETEST"
    assert detail["current_question"]["stem"] != seen["prior_stem"]
    assert detail["variant_of"]  # 链接到原题
    assert detail["prior_exposure"]["must_vary"] is True
    assert detail["prior_exposure"]["exposed_question_ids"]


def test_retest_preserves_original_history(env, monkeypatch):
    """历史只追加：RETEST 不修改旧题 / 旧 attempt / 旧报告。"""
    seen: dict = {}
    _fake_variant(monkeypatch, seen)
    prior = _make_assess_session(env)
    original_questions = TcaQuestionRepository.list_by_knowledge(
        env["session"], env["kp"].knowledge_id
    )
    original_ids = {q.question_id for q in original_questions}
    original_attempts = [
        a
        for q in original_questions
        for a in TcaQuestionAttemptRepository.list_by_question(
            env["session"], q.question_id
        )
    ]
    original_evaluations = [a.evaluation for a in original_attempts]

    tca_retest_service.create_retest(env["session"], prior, "admin")

    after_questions = TcaQuestionRepository.list_by_knowledge(
        env["session"], env["kp"].knowledge_id
    )
    after_ids = {q.question_id for q in after_questions}
    assert original_ids <= after_ids  # 旧题保留
    assert len(after_ids) == len(original_ids) + 1  # 新增变式题
    variant = next(q for q in after_questions if q.question_id not in original_ids)
    assert variant.variant_of in original_ids

    after_attempts = [
        a
        for q in after_questions
        for a in TcaQuestionAttemptRepository.list_by_question(
            env["session"], q.question_id
        )
    ]
    assert [a.evaluation for a in after_attempts[: len(original_attempts)]] == (
        original_evaluations
    )  # 旧 attempt 未变


def test_retest_requires_confirmed_kp(env, monkeypatch):
    """未确认 KP 不能复测。"""
    from app.repositories import TcaKnowledgePointRepository

    kp = TcaKnowledgePointRepository.create(
        env["session"],
        knowledge_id=f"{env['project'].project_id}.core.draft",
        project_id=env["project"].project_id,
        owner_key="admin",
        scan_id="scan_manual",
        domain="core",
        topic_slug="draft",
        title="草稿知识点",
        review_status="draft",
        personal_level="L0",
    )
    env["session"].commit()
    prior = _make_assess_session(env)
    with pytest.raises(ValueError):
        tca_retest_service.create_retest(
            env["session"], prior, "admin", knowledge_id=kp.knowledge_id
        )


def test_retest_rejects_non_assess_prior(env, monkeypatch):
    """RETEST 只能基于 ASSESS 会话。"""
    seen: dict = {}
    _fake_variant(monkeypatch, seen)
    prior = _make_assess_session(env)
    prior.mode = "RETEST"
    env["session"].flush()
    with pytest.raises(ValueError):
        tca_retest_service.create_retest(env["session"], prior, "admin")


def test_retest_variant_generation_failure_is_explicit(env, monkeypatch):
    """变式生成失败时明确报错，不伪造题目、不重复原题。"""
    prior = _make_assess_session(env)

    def boom(*args, **kwargs):
        return None

    monkeypatch.setattr(tca_retest_service, "_generate_variant", boom)
    with pytest.raises(ValueError) as excinfo:
        tca_retest_service.create_retest(env["session"], prior, "admin")
    assert "变式题生成失败" in str(excinfo.value)


# —— 账本只追加（§10.5）——


def test_level_history_is_append_only(env):
    """等级变化只追加：两次变化产生两条历史，旧记录不动。"""

    repo = TcaCompetencyRecordRepository
    repo.upsert(
        env["session"], "admin", env["kp"].knowledge_id, current_level="L0", confidence=0.5
    )
    env["session"].commit()
    TcaLevelHistoryRepository.create(
        env["session"],
        history_id=f"hist_retest_1-{uuid.uuid4().hex[:8]}",
        owner_key="admin",
        knowledge_id=env["kp"].knowledge_id,
        level_from="L0",
        level_to="L2",
        reason="评估通过",
        attempt_refs="[]",
        changed_at=datetime.now(timezone.utc),
    )
    env["session"].commit()
    TcaLevelHistoryRepository.create(
        env["session"],
        history_id=f"hist_retest_2-{uuid.uuid4().hex[:8]}",
        owner_key="admin",
        knowledge_id=env["kp"].knowledge_id,
        level_from="L2",
        level_to="L3",
        reason="复测通过",
        attempt_refs="[]",
        changed_at=datetime.now(timezone.utc),
    )
    env["session"].commit()

    history = tca_ledger_service.knowledge_history(
        env["session"], "admin", env["kp"].knowledge_id
    )
    assert [h["level_from"] for h in history] == ["L0", "L2"]
    assert [h["level_to"] for h in history] == ["L2", "L3"]
    assert len(TcaLevelHistoryRepository.list_by_owner_and_kp(
        env["session"], "admin", env["kp"].knowledge_id
    )) == 2


def test_project_and_personal_ledger(env):
    """Project / Personal Ledger 从数据库读取，内容与写入一致。"""
    ledger = tca_ledger_service.project_ledger(
        env["session"], env["project"], "admin"
    )
    assert ledger["project_id"] == env["project"].project_id
    assert any(k["title"] == "基础原理" for k in ledger["knowledge_points"])
    assert any(e["file_path"] == "src/core.py" for e in ledger["evidence"])
    assert ledger["scan_baseline"] == env["scan_id"]

    personal = tca_ledger_service.personal_ledger(env["session"], "admin")
    assert personal["owner_key"] == "admin"
    assert personal["summary"]["total"] >= 1


def test_ledger_owner_isolation(env):
    """owner_key 隔离：其他用户看不到本项目账本。"""
    other = tca_ledger_service.project_ledger(
        env["session"], env["project"], "someone-else"
    )
    assert other["knowledge_points"] == []
    assert other["evidence"] == []


def test_ledger_history_hides_foreign_kp(env):
    """不存在的 KP / 他人的 KP 返回 None（不泄露存在性）。"""
    assert (
        tca_ledger_service.knowledge_history(env["session"], "admin", "kp_not_exist")
        is None
    )
    assert (
        tca_ledger_service.knowledge_history(
            env["session"], "someone-else", env["kp"].knowledge_id
        )
        is None
    )


# —— Markdown 导出（§10.5）——


def test_export_markdown(env, monkeypatch):
    seen: dict = {}
    _fake_variant(monkeypatch, seen)

    project_md = tca_export_service.export_project_ledger(
        env["session"], env["project"].project_id, "admin"
    )
    assert "项目知识账本" in project_md["markdown"]
    assert "基础原理" in project_md["markdown"]

    personal_md = tca_export_service.export_personal_ledger(env["session"], "admin")
    assert "个人能力账本" in personal_md["markdown"]

    prior = _make_assess_session(env)
    report = tca_assess_service.finish(env["session"], prior.session_id, "admin")
    assert "report_markdown" in report and report["report_markdown"]
    report_md = tca_export_service.export_report(
        env["session"], prior.session_id, "admin"
    )
    assert "TCA 能力评估报告" in report_md["markdown"]


def test_export_report_requires_finished_session(env):
    prior = _make_assess_session(env)
    result = tca_export_service.export_report(
        env["session"], prior.session_id, "admin"
    )
    assert "error" in result


def test_export_owner_isolation(env):
    result = tca_export_service.export_project_ledger(
        env["session"], env["project"].project_id, "someone-else"
    )
    assert "error" in result


def test_retest_session_listed_for_owner(env, monkeypatch):
    """RETEST 会话出现在该 owner 的会话列表；他人不可见。"""
    seen: dict = {}
    _fake_variant(monkeypatch, seen)
    prior = _make_assess_session(env)
    sess = tca_retest_service.create_retest(env["session"], prior, "admin")
    env["session"].commit()

    rows = TcaAssessmentSessionRepository.list_by_owner(env["session"], "admin")
    assert any(r.session_id == sess.session_id and r.mode == "RETEST" for r in rows)
    foreign = TcaAssessmentSessionRepository.list_by_owner(
        env["session"], "someone-else"
    )
    assert not any(r.session_id == sess.session_id for r in foreign)
