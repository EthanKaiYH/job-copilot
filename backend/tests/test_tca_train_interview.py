"""Phase 5：TRAIN 训练 + INTERVIEW 压力面（计划 §8.3 / §8.4）。

TRAIN 纪律：
- 只接受已确认 KP；讲解 seen=False，查看后记 H4（teaching_viewed）；
- 练习作答原文留痕、诊断留痕，等级一律不动（TRAIN 不自动升级）；
- 学习结束必须变式复测。

INTERVIEW 纪律：
- 题面无提示/讲解/参考答案；「不知道」如实记缺口并推进；
- 四维报告独立存储，不直接改个人五维等级。
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone

import pytest

from app.core.config import settings
from app.repositories import (
    DatabaseManager,
    TcaCompetencyRecordRepository,
    TcaEvidenceRepository,
    TcaHelpEventRepository,
    TcaInterviewReportRepository,
    TcaKnowledgePointRepository,
    TcaLevelHistoryRepository,
    TcaQuestionRepository,
    TcaProjectRepository,
    TcaScanSnapshotRepository,
    TcaTeachingEventRepository,
    TcaTrainingPlanRepository,
)
from app.services import (
    tca_assess_service,
    tca_interview_service,
    tca_retest_service,
    tca_training_service,
)


def _db_available() -> bool:
    """先做 TCP 预检：MySQL 不可达时秒级跳过，避免连接池长超时挂起。"""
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
    """项目 + 已确认 KP + 证据 + 扫描快照。"""
    monkeypatch.setattr(tca_assess_service.settings, "tca_assess_enabled", True)

    session = DatabaseManager.get_session()
    now = datetime.now(timezone.utc)
    project_id = f"train-{uuid.uuid4().hex[:12]}"
    scan_id = f"scan-{uuid.uuid4().hex[:12]}"
    project = TcaProjectRepository.create(
        session,
        project_id=project_id,
        owner_key="admin",
        name="Train Project",
        slug=f"train-{uuid.uuid4().hex[:8]}",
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


def _fake_train_chat():
    """假 LLM：按 prompt 内容分发讲解 / 计划 JSON。"""

    def fake(llm, system_prompt, user_msg: str) -> str:
        if "生成讲解 JSON" in user_msg:
            kid = re.search(r"knowledge_id：(\S+)", user_msg)
            kid = kid.group(1) if kid else "kp"
            return json.dumps(
                {
                    "principle": "核心原理是 A：先理解输入，再处理，最后验证。",
                    "code_reading": {"file": "src/core.py", "symbols": ["CoreClass"]},
                    "exercise": {
                        "title": "最小练习：手写核心流程",
                        "task": "不查资料写出核心流程并跑通边界用例",
                        "verify_hint": "能跑通边界用例即通过",
                    },
                    "source_refs": ["src/core.py:CoreClass:1"],
                },
                ensure_ascii=False,
            )
        if "生成学习计划 JSON" in user_msg:
            kid = re.search(r"knowledge_id[：:](\S+)", user_msg)
            kid = kid.group(1) if kid else "kp"
            steps = [
                {"step_id": "s1", "kind": "teach", "knowledge_id": kid, "title": "讲解"},
                {"step_id": "s2", "kind": "read", "knowledge_id": kid, "title": "代码阅读"},
                {"step_id": "s3", "kind": "practice", "knowledge_id": kid, "title": "最小练习"},
                {"step_id": "s4", "kind": "retest", "knowledge_id": kid, "title": "变式复测"},
            ]
            return json.dumps({"plan_title": "学习计划", "steps": steps}, ensure_ascii=False)
        raise AssertionError(f"未预期的 chat 调用：{user_msg[:80]}")

    return fake


def _fake_interview_chat():
    """假 LLM：四维报告 JSON。"""

    def fake(llm, system_prompt, user_msg: str) -> str:
        return json.dumps(
            {
                "dimension_scores": {
                    "technical_correctness": 3,
                    "project_relevance": 2,
                    "expression_clarity": 4,
                    "evidence_credibility": None,
                },
                "notes": "技术正确性尚可，证据可信度未观察到作答依据。",
                "todos": [
                    {
                        "title": "补证据引用训练",
                        "knowledge_id": "kp",
                        "attempt_refs": ["att-1"],
                    }
                ],
            },
            ensure_ascii=False,
        )

    return fake


def _fake_question(monkeypatch, seen: dict):
    """假出题：记录题面，返回无提示的深挖题。"""

    def fake(session, sess, kp, order):
        seen["stem"] = f"请结合本项目源码分析 {kp.title} 的实现要点"
        return {
            "question_id": f"q-{kp.knowledge_id}-int-{order}",
            "question_type": "open",
            "coverage": "principle",
            "stem": seen["stem"],
        }

    monkeypatch.setattr(tca_interview_service, "_generate_question", fake)


def _fake_variant(monkeypatch, seen: dict):
    def fake(session, sess, project, kp, *, prior_stem, original_question_id,
            prior_gaps, must_vary):
        seen["must_vary"] = must_vary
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


# —— TRAIN（§8.3）——


def test_train_requires_confirmed_kp(env, monkeypatch):
    """未确认 KP 不能进 TRAIN。"""
    from app.repositories import TcaKnowledgePointRepository

    draft = TcaKnowledgePointRepository.create(
        env["session"],
        knowledge_id=f"draft-{uuid.uuid4().hex[:8]}",
        project_id=env["project"].project_id,
        owner_key="admin",
        scan_id=env["scan_id"],
        domain="core",
        topic_slug="draft",
        title="未确认 KP",
        review_status="draft",
        personal_level="L0",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    env["session"].commit()

    with pytest.raises(ValueError, match="未确认"):
        tca_training_service.start_training(
            env["session"], env["project"], [draft.knowledge_id], "admin"
        )


def test_train_teach_records_unseen_then_h4_on_seen(env, monkeypatch):
    """讲解落库 seen=False；查看后记 H4（teaching_viewed）。"""
    monkeypatch.setattr(tca_training_service, "_chat", _fake_train_chat())
    sess = tca_training_service.start_training(
        env["session"], env["project"], [env["kp"].knowledge_id], "admin"
    )
    teaching = tca_training_service.teach(
        env["session"], sess, env["kp"].knowledge_id, "admin"
    )
    assert teaching["seen"] is False

    events = TcaTeachingEventRepository.list_by_session(
        env["session"], sess.session_id
    )
    assert len(events) == 1
    assert events[0].seen is False

    tca_training_service.mark_teaching_seen(
        env["session"], teaching["event_id"], "admin"
    )
    updated = TcaTeachingEventRepository.list_by_session(
        env["session"], sess.session_id
    )[0]
    assert updated.seen is True

    helps = TcaHelpEventRepository.list_by_session(env["session"], sess.session_id)
    assert any(
        h.kind == "teaching_viewed" and h.help_level == "H4" for h in helps
    )


def test_train_exercise_question_hides_verify_hint(env, monkeypatch):
    """练习题题面不含 verify_hint；rubric 留 pending。"""
    monkeypatch.setattr(tca_training_service, "_chat", _fake_train_chat())
    sess = tca_training_service.start_training(
        env["session"], env["project"], [env["kp"].knowledge_id], "admin"
    )
    tca_training_service.teach(env["session"], sess, env["kp"].knowledge_id, "admin")
    exercise = tca_training_service.exercise(env["session"], sess, "admin")

    assert exercise["question_id"]
    assert "能跑通边界用例即通过" not in exercise["stem"]

    stored = TcaQuestionRepository.get_by_question_id(
        env["session"], exercise["question_id"]
    )
    assert stored.question_type == "exercise"
    rubric = json.loads(stored.rubric)
    assert rubric["verification_status"] == "pending"


def test_train_answer_no_level_change(env, monkeypatch):
    """练习作答只留诊断：TcaCompetencyRecord 不新增、等级不动。"""
    monkeypatch.setattr(tca_training_service, "_chat", _fake_train_chat())
    sess = tca_training_service.start_training(
        env["session"], env["project"], [env["kp"].knowledge_id], "admin"
    )
    tca_training_service.teach(env["session"], sess, env["kp"].knowledge_id, "admin")
    tca_training_service.exercise(env["session"], sess, "admin")

    result = tca_training_service.submit_training_answer(
        env["session"],
        sess,
        "admin",
        raw_answer="我先理解输入，再处理，最后验证。",
        idempotency_key=f"train-idem-{uuid.uuid4().hex[:8]}",
    )
    assert result["attempt_id"]
    assert result["evaluation"]  # 诊断留痕

    records = [
        r
        for r in TcaCompetencyRecordRepository.list_by_owner(
            env["session"], "admin"
        )
        if r.knowledge_id == env["kp"].knowledge_id
    ]
    assert not records  # TRAIN 不自动升级

    # 幂等：同 key 重放返回原 attempt
    again = tca_training_service.submit_training_answer(
        env["session"],
        sess,
        "admin",
        raw_answer="我先理解输入，再处理，最后验证。",
        idempotency_key=result["idempotency_key"],
    )
    assert again["attempt_id"] == result["attempt_id"]
    assert again["duplicate_of"] is True


def test_train_retest_variant_after_training(env, monkeypatch):
    """学习结束必须变式复测：variant_of 链接、changed_aspect 非空。"""
    seen: dict = {}
    _fake_variant(monkeypatch, seen)
    monkeypatch.setattr(tca_training_service, "_chat", _fake_train_chat())
    sess = tca_training_service.start_training(
        env["session"], env["project"], [env["kp"].knowledge_id], "admin"
    )
    tca_training_service.teach(env["session"], sess, env["kp"].knowledge_id, "admin")
    tca_training_service.exercise(env["session"], sess, "admin")
    tca_training_service.submit_training_answer(
        env["session"],
        sess,
        "admin",
        raw_answer="核心原理 A",
        idempotency_key=f"train-retest-idem-{uuid.uuid4().hex[:8]}",
    )

    retest = tca_training_service.retest(
        env["session"], env["project"], env["kp"].knowledge_id, "admin"
    )
    assert seen["must_vary"] is True
    assert retest["variant_of"]  # 链接到练习题
    assert retest["changed_aspect"]


def test_train_plan_whitelist_and_completion(env, monkeypatch):
    """学习计划步骤 kind 白名单生效；全部完成 → PLAN_DONE。"""
    monkeypatch.setattr(tca_training_service, "_chat", _fake_train_chat())
    plan = tca_training_service.generate_plan(
        env["session"],
        "admin",
        knowledge_ids=[env["kp"].knowledge_id],
        project_id=env["project"].project_id,
    )
    kinds = [s["kind"] for s in plan["steps"]]
    assert kinds == ["teach", "read", "practice", "retest"]

    for step in plan["steps"]:
        tca_training_service.mark_step_done(
            env["session"], plan["plan_id"], step["step_id"], "admin"
        )
    stored = TcaTrainingPlanRepository.get_by_plan_id(env["session"], plan["plan_id"])
    assert stored.status == "done"  # PLAN_DONE = "done"


# —— INTERVIEW（§8.4）——


def test_interview_question_has_no_hints(env, monkeypatch):
    """压力面题面无提示；rubric 留空。"""
    seen: dict = {}
    _fake_question(monkeypatch, seen)
    sess = tca_interview_service.start_interview(
        env["session"], env["project"], [env["kp"].knowledge_id], "admin"
    )
    state = tca_interview_service.get_interview_state(
        env["session"], sess.session_id, "admin"
    )
    assert state["current_question"]["stem"] == seen["stem"]
    assert "提示" not in state["current_question"]["stem"]

    stored = TcaQuestionRepository.get_by_question_id(
        env["session"], state["current_question"]["question_id"]
    )
    assert stored.rubric == "{}"


def test_interview_does_not_know_gap_and_advances(env, monkeypatch):
    """「不知道」→ is_gap=True 并推进；报告四维独立存储不改等级。"""
    seen: dict = {}
    _fake_question(monkeypatch, seen)
    monkeypatch.setattr(tca_interview_service, "_chat", _fake_interview_chat())
    sess = tca_interview_service.start_interview(
        env["session"], env["project"], [env["kp"].knowledge_id], "admin"
    )
    result = tca_interview_service.submit_answer(
        env["session"],
        sess,
        "admin",
        raw_answer="不知道",
        idempotency_key=f"int-idem-{uuid.uuid4().hex[:8]}",
    )
    assert result["evaluation"]["is_gap"] is True
    assert result["next"] is False  # 单知识点：答完即无下一题

    report = tca_interview_service.finish_interview(
        env["session"], sess.session_id, "admin"
    )
    assert report["dimension_scores"]["technical_correctness"] == 3
    assert report["dimension_scores"]["evidence_credibility"] is None  # 未测
    assert report["todos"]

    stored = TcaInterviewReportRepository.get_by_report_id(
        env["session"], report["report_id"]
    )
    assert stored is not None

    # 面试报告不改个人五维等级
    assert not [
        r
        for r in TcaCompetencyRecordRepository.list_by_owner(
            env["session"], "admin"
        )
        if r.knowledge_id == env["kp"].knowledge_id
    ]
    assert not TcaLevelHistoryRepository.list_by_owner_and_kp(
        env["session"], "admin", env["kp"].knowledge_id
    )
