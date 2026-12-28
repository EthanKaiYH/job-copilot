"""TCA Phase 3 测试：等级决策（§4.6 纯函数）、题目白名单（§12.3）、ASSESS 服务集成（§8/§10/§11）。

分层：
- 纯单元（决策 / prompt 解析）：不依赖数据库，任何环境可跑；
- 服务集成：走真实 MySQL（沿用 test_tca_scan 的探测-跳过模式，
  本机 3306 不可达时整组跳过，不算作失败）。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest

from app.core.config import settings
from app.prompts import tca_evaluation, tca_question
from app.repositories import DatabaseManager
from app.utils import tca_policy


# —— §4.6 等级决策（纯函数）——


def _scores(**overrides) -> dict[str, int | None]:
    base = {"principle": 4, "implementation": 4, "reasoning": 4, "verification": 4, "transfer": 4}
    base.update(overrides)
    return base


def _decide(scores, **overrides):
    kwargs = {"help_levels": [], "exposure": "no"}
    kwargs.update(overrides)
    return tca_policy.decide_level(scores, **kwargs)


def test_decide_level_l4_perfect_no_help():
    decision = _decide(_scores(), help_levels=["H0", "H0", "H0"], has_transfer_variant=True)
    assert decision["level"] == "L4"
    assert decision["total"] == 20
    assert decision["confidence"] == "high"


def test_decide_level_l2_threshold():
    # total=7 且 implementation=2 → L2（§4.6）
    decision = _decide(
        _scores(principle=2, implementation=2, reasoning=1, verification=1, transfer=1)
    )
    assert decision["level"] == "L2"
    assert decision["total"] == 7


def test_decide_level_l2_total_below_threshold_stays_l1():
    decision = _decide(
        _scores(principle=2, implementation=2, reasoning=1, verification=1, transfer=0)
    )
    assert decision["level"] == "L1"
    assert decision["conservative_level"] == "L1"


def test_decide_level_l3_requires_all_dimensions():
    # total>=13 但 verification=2 <3 → 卡在 L2（§4.6）
    decision = _decide(
        _scores(principle=4, implementation=4, reasoning=2, verification=2, transfer=3)
    )
    assert decision["level"] == "L2"
    assert decision["conservative_level"] == "L2"


def test_decide_level_l4_requires_transfer_variant():
    decision = _decide(_scores(), help_levels=["H0"], has_transfer_variant=False)
    assert decision["level"] == "L3"  # 无迁移变体封顶 L3


def test_decide_level_l4_requires_transfer_dimension_perfect():
    # transfer != 4（未做真实变式迁移）→ L4 门槛不满足，封顶 L3
    decision = _decide(
        _scores(principle=4, implementation=4, reasoning=4, verification=4, transfer=3),
        help_levels=["H0"],
        has_transfer_variant=True,
    )
    assert decision["level"] == "L3"


def test_decide_level_pending_dimension_blocks_total():
    scores = _scores()
    scores["transfer"] = None  # 迁移变体未验证
    decision = _decide(scores, help_levels=["H0"])
    assert decision["total"] is None
    assert decision["level"] is None
    assert "transfer" in decision["pending_dims"]
    # 保守等级按已知维度计算（transfer 缺失 → 封顶 L3）
    assert decision["conservative_level"] == "L3"


def test_decide_level_h2_blocks_l3_l4_but_not_l2():
    decision = _decide(_scores(), help_levels=["H2"])
    assert decision["level"] == "L2"
    assert decision["blocked_by"]  # H2 不能单独支撑 L3/L4


def test_decide_level_h1_keeps_l4_possible_with_medium_confidence():
    decision = _decide(_scores(), help_levels=["H1"], has_transfer_variant=True)
    assert decision["level"] == "L4"
    assert decision["confidence"] == "medium"


def test_decide_level_h2_lowers_confidence():
    decision = _decide(_scores(), help_levels=["H2"])
    assert decision["confidence"] == "low"


def test_decide_level_exposure_yes_blocks_l3_l4():
    decision = _decide(_scores(), exposure="yes", has_transfer_variant=True)
    assert decision["level"] == "L2"
    assert decision["blocked_by"]


def test_decide_level_exposure_unknown_blocks_l3_l4():
    # §4.6：未确认暴露按已暴露从严
    decision = _decide(_scores(), exposure="unknown", has_transfer_variant=True)
    assert decision["level"] == "L2"


def test_decide_level_zero_everything_is_held_for_review():
    # §4.8 边界：总分 0 不自创等级，维持原等级并标记人工复核
    decision = _decide(
        _scores(principle=0, implementation=0, reasoning=0, verification=0, transfer=0)
    )
    assert decision["level"] is None
    assert decision["blocked_by"]


# —— §12.3 题面白名单 ——


def test_question_out_excludes_rubric():
    payload = {
        "question_type": "open",
        "coverage": "principle",
        "stem": "解释 X 的原理",
        "rubric": {
            "acceptable_points": ["要点 A"],
            "project_evidence": ["src/a.py:10"],
            "common_misconceptions": ["误解 1"],
            "verification_status": "ready",
            "verification_scope": "static",
        },
    }
    parsed = tca_question.parse_question_output(json.dumps(payload))
    assert parsed["stem"] == "解释 X 的原理"
    # rubric 独立成块，不平铺到题面顶层（§12.3 白名单由服务层 _question_out 强制）
    assert set(parsed) == {"question_type", "coverage", "stem", "rubric"}
    assert "acceptable_points" not in parsed
    assert "project_evidence" not in parsed
    assert parsed["rubric"]["acceptable_points"] == ["要点 A"]
    assert parsed["rubric"]["verification_status"] == "ready"


def test_question_out_rubric_pending_kept_out_of_stem():
    payload = {
        "question_type": "open",
        "coverage": "transfer",
        "stem": "迁移题",
        "rubric": {"acceptable_points": []},
        "verification_status": "pending",
    }
    parsed = tca_question.parse_question_output(json.dumps(payload))
    assert parsed["rubric"]["verification_status"] == "pending"


def test_evaluation_parse_rejects_garbage():
    assert tca_evaluation.parse_evaluation_output("not json") is None
    # 非法维度分数归一为 pending，不抛异常
    parsed = tca_evaluation.parse_evaluation_output(json.dumps({"dimension_scores": "bad"}))
    assert parsed["dimension_scores"]["principle"] is None


def test_evaluation_parse_whitelists_keys():
    parsed = tca_evaluation.parse_evaluation_output(
        json.dumps(
            {
                "claims": [{"claim": "c1", "support": "verified", "evidence": "e1"}],
                "dimension_scores": {"principle": 3, "verification": None},
                "dimension_reasons": {"principle": "理由"},
                "correct_points": ["cp1"],
                "gaps": ["g1"],
                "needs_followup": True,
                "next_question": "q2",
                "confidence": 0.8,
                "secret_leak": "不该出现",
            }
        )
    )
    assert parsed["claims"][0]["claim"] == "c1"
    assert parsed["dimension_scores"]["principle"] == 3
    assert parsed["needs_followup"] is True
    assert "secret_leak" not in parsed


# —— §8 / §10 / §11 服务集成 ——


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
    except Exception:  # noqa: BLE001 本机 MySQL 不可达时跳过
        return False


pytestmark_skip_db = pytest.mark.skipif(not _db_available(), reason="本机 MySQL 不可用")


@pytest.fixture()
def assess_env(tmp_path, monkeypatch):
    """项目 + 已确认 KP + monkeypatch 掉 LLM 题面与评估。"""
    from app.repositories import (
        DatabaseManager,
        TcaKnowledgePointRepository,
        TcaProjectRepository,
    )
    from app.services import tca_assess_service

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
    # 每次运行用唯一项目 ID：固定 ID + commit 会让失败运行的残留数据阻塞下一次
    now = datetime.now(timezone.utc)
    project_id = f"assess-{uuid.uuid4().hex[:12]}"
    project = TcaProjectRepository.create(
        session,
        project_id=project_id,
        owner_key="admin",
        name="Assess Project",
        slug=f"assess-{uuid.uuid4().hex[:8]}",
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
        personal_level="L0",
        created_at=now,
        updated_at=now,
    )
    session.commit()
    yield {"session": session, "project": project, "kp": kp, "svc": tca_assess_service}
    DatabaseManager.remove_session()


@pytestmark_skip_db
def test_create_session_requires_confirmed_kp(assess_env):
    svc = assess_env["svc"]
    session = assess_env["session"]
    kp = assess_env["kp"]

    # draft 状态不可进入 ASSESS（§8.1）
    from app.repositories import TcaKnowledgePointRepository

    TcaKnowledgePointRepository.update_fields(kp, review_status="draft")
    session.commit()
    with pytest.raises(ValueError):
        svc.create_session(session, assess_env["project"], [kp.knowledge_id], "admin")

    TcaKnowledgePointRepository.update_fields(kp, review_status="confirmed")
    session.commit()
    sess = svc.create_session(session, assess_env["project"], [kp.knowledge_id], "admin")
    session.commit()
    assert sess.status == "question_presented"
    assert sess.current_question_id


@pytestmark_skip_db
def test_question_payload_excludes_rubric(assess_env):
    svc = assess_env["svc"]
    session = assess_env["session"]
    sess = svc.create_session(session, assess_env["project"], [assess_env["kp"].knowledge_id], "admin")
    session.commit()

    detail = svc.get_session_detail(session, sess.session_id, "admin")
    question = detail["current_question"]
    assert question["stem"]
    assert "rubric" not in question
    assert "acceptable_points" not in question


@pytestmark_skip_db
def test_submit_answer_idempotent_and_stores_raw(assess_env):
    svc = assess_env["svc"]
    session = assess_env["session"]
    sess = svc.create_session(session, assess_env["project"], [assess_env["kp"].knowledge_id], "admin")
    session.commit()

    idem = f"idem-{uuid.uuid4().hex[:8]}"
    first = svc.submit_answer(
        session,
        sess.session_id,
        "admin",
        raw_answer="核心原理是 A，因为 B",
        idempotency_key=idem,
    )
    session.commit()
    second = svc.submit_answer(
        session,
        sess.session_id,
        "admin",
        raw_answer="核心原理是 A，因为 B",
        idempotency_key=idem,
    )
    session.commit()

    assert first["attempt_id"] == second["attempt_id"]
    from app.repositories import TcaQuestionAttemptRepository

    attempts = TcaQuestionAttemptRepository.list_by_question(
        session, first["question_id"]
    )
    assert len(attempts) == 1
    assert attempts[0].raw_answer == "核心原理是 A，因为 B"


@pytestmark_skip_db
def test_submit_answer_rejects_empty(assess_env):
    svc = assess_env["svc"]
    session = assess_env["session"]
    sess = svc.create_session(session, assess_env["project"], [assess_env["kp"].knowledge_id], "admin")
    session.commit()
    with pytest.raises(ValueError):
        svc.submit_answer(
            session, sess.session_id, "admin", raw_answer="   ", idempotency_key=f"idem-{uuid.uuid4().hex[:8]}"
        )


@pytestmark_skip_db
def test_hint_records_h2(assess_env):
    svc = assess_env["svc"]
    session = assess_env["session"]
    sess = svc.create_session(session, assess_env["project"], [assess_env["kp"].knowledge_id], "admin")
    session.commit()

    result = svc.request_hint(session, sess.session_id, "admin", "H2")
    session.commit()
    assert result["help_level"] == "H2"
    assert result["content"]

    detail = svc.get_session_detail(session, sess.session_id, "admin")
    assert any(e["help_level"] == "H2" for e in detail["help_events"])


@pytestmark_skip_db
def test_reference_view_marks_exposure_and_blocks_l3(assess_env):
    svc = assess_env["svc"]
    session = assess_env["session"]
    sess = svc.create_session(session, assess_env["project"], [assess_env["kp"].knowledge_id], "admin")
    session.commit()
    svc.submit_answer(
        session, sess.session_id, "admin", raw_answer="原理 A", idempotency_key=f"idem-{uuid.uuid4().hex[:8]}"
    )
    session.commit()

    ref = svc.view_reference(session, sess.session_id, "admin")
    session.commit()
    assert ref["rubric"]["acceptable_points"]  # 参考要点只在查看时返回

    report = svc.finish(session, sess.session_id, "admin")
    session.commit()
    decision = report["decision"]
    assert report["answer_exposure"] == "yes"
    assert decision["level"] in {"L2", "L1", "L0"}  # H4/已暴露封顶 L2
    assert decision["level"] != "L3"


@pytestmark_skip_db
def test_finish_and_ledger_confirmation(assess_env):
    svc = assess_env["svc"]
    session = assess_env["session"]
    sess = svc.create_session(session, assess_env["project"], [assess_env["kp"].knowledge_id], "admin")
    session.commit()
    svc.submit_answer(
        session, sess.session_id, "admin", raw_answer="原理 A", idempotency_key=f"idem-{uuid.uuid4().hex[:8]}"
    )
    session.commit()

    report = svc.finish(session, sess.session_id, "admin")
    session.commit()
    assert report["status"] == "report_ready"
    assert report["ledger_proposal"]["requires_user_confirmation"] is True
    assert report["ledger_proposal"]["level_after"] in {"L2", "L3", "L4", "L1", "L0"}

    # 未确认前账本不动（§8.2）
    from app.repositories import TcaCompetencyRecordRepository, TcaLevelHistoryRepository

    assert TcaCompetencyRecordRepository.get(
        session, "admin", assess_env["kp"].knowledge_id
    ) is None
    assert TcaLevelHistoryRepository.list_by_knowledge(
        session, assess_env["kp"].knowledge_id
    ) == []

    result = svc.confirm_ledger(session, sess.session_id, "admin")
    session.commit()
    assert result["status"] == "ledger_updated"

    record = TcaCompetencyRecordRepository.get(
        session, "admin", assess_env["kp"].knowledge_id
    )
    assert record is not None
    assert record.current_level == report["ledger_proposal"]["level_after"]

    history = TcaLevelHistoryRepository.list_by_knowledge(
        session, assess_env["kp"].knowledge_id
    )
    assert len(history) == 1
    assert history[0].level_from == "L0"
    assert history[0].level_to == record.current_level


@pytestmark_skip_db
def test_session_owner_isolation(assess_env):
    svc = assess_env["svc"]
    session = assess_env["session"]
    sess = svc.create_session(session, assess_env["project"], [assess_env["kp"].knowledge_id], "admin")
    session.commit()

    assert svc.get_session_detail(session, sess.session_id, "admin") is not None
    # 他人不可见（§11.3）
    assert svc.get_session_detail(session, sess.session_id, "someone-else") is None
    with pytest.raises(LookupError):
        svc.submit_answer(
            session,
            sess.session_id,
            "someone-else",
            raw_answer="偷答案",
            idempotency_key=f"idem-{uuid.uuid4().hex[:8]}",
        )


@pytestmark_skip_db
def test_llm_failure_does_not_record_zero(assess_env, monkeypatch):
    from app.services import tca_assess_service

    svc = assess_env["svc"]
    session = assess_env["session"]
    sess = svc.create_session(session, assess_env["project"], [assess_env["kp"].knowledge_id], "admin")
    session.commit()

    def boom(*args, **kwargs):
        raise RuntimeError("LLM down")

    monkeypatch.setattr(tca_assess_service, "_evaluate_answer", boom)
    result = svc.submit_answer(
        session, sess.session_id, "admin", raw_answer="原理 A", idempotency_key=f"idem-{uuid.uuid4().hex[:8]}"
    )
    session.commit()
    # 评估失败：attempt 保留原文，不记 0 分，状态可重试
    assert result["status"] == "answer_saved"
    from app.repositories import TcaQuestionAttemptRepository

    attempt = TcaQuestionAttemptRepository.get_by_attempt_id(
        session, result["attempt_id"]
    )
    assert attempt.raw_answer == "原理 A"
    assert "EVALUATION_PENDING" in attempt.evaluation
    assert attempt.help_level == "H0"

    fixed = {
        "claims": [],
        "correct_points": [],
        "gaps": [],
        "dimension_scores": {
            "principle": 2,
            "implementation": 2,
            "project_evidence": 1,
            "reasoning": 1,
            "verification": 1,
        },
        "dimension_reasons": {},
        "needs_followup": False,
        "next_question": None,
        "confidence": 0.5,
    }
    monkeypatch.setattr(tca_assess_service, "_evaluate_answer", lambda *a, **k: fixed)
    retried = svc.retry_evaluation(session, sess.session_id, "admin", result["attempt_id"])
    session.commit()
    assert retried["status"] in {"answer_evaluated", "coverage_sufficient"}


@pytestmark_skip_db
def test_tca_assess_api_routes():
    from app.api import tca as tca_api

    paths = {route.path for route in tca_api.router.routes}
    assert "/api/v1/tca/sessions" in paths
    assert "/api/v1/tca/sessions/{session_id}" in paths
    assert "/api/v1/tca/sessions/{session_id}/answers" in paths
    assert "/api/v1/tca/sessions/{session_id}/answers/{attempt_id}/retry" in paths
    assert "/api/v1/tca/sessions/{session_id}/hints" in paths
    assert "/api/v1/tca/sessions/{session_id}/clarify" in paths
    assert "/api/v1/tca/sessions/{session_id}/reference" in paths
    assert "/api/v1/tca/sessions/{session_id}/finish" in paths
    assert "/api/v1/tca/sessions/{session_id}/ledger-confirm" in paths
