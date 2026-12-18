"""Phase 6：待答题池、作答归档、讲解归档（计划 §15 Phase 6）。

纪律：
- 待答题池保持 pending_answer，完整 question_id 恢复不歧义；
- 题面与参考答案分开；
- 用户答案 / AI 答案 / 用户补问按来源角色归档，原始 Markdown 保留；
- 分批上传、去重追加、既有记录不覆盖；
- 讲解笔记 teaching-note-v2，与 attempt/exposure 关联；
- 讲解后的 exposure 不改写作答时的 H 等级。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from app.core.config import settings
from app.repositories import (
    DatabaseManager,
    TcaAssessmentSessionRepository,
    TcaEvidenceRepository,
    TcaHelpEventRepository,
    TcaKnowledgePointRepository,
    TcaQuestionRepository,
    TcaProjectRepository,
    TcaScanSnapshotRepository,
    TcaTeachingEventRepository,
)
from app.services import tca_archive_service, tca_training_service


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
    """项目 + 已确认 KP + 一道待答 TRAIN 题 + 一条讲解事件。"""
    monkeypatch.setattr(tca_training_service.settings, "tca_assess_enabled", True)

    session = DatabaseManager.get_session()
    now = datetime.now(timezone.utc)
    project_id = f"arch-{uuid.uuid4().hex[:12]}"
    scan_id = f"scan-{uuid.uuid4().hex[:12]}"
    project = TcaProjectRepository.create(
        session,
        project_id=project_id,
        owner_key="admin",
        name="Archive Project",
        slug=f"arch-{uuid.uuid4().hex[:8]}",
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
    # TRAIN 会话 + 待答练习题（answered=False → 待答题池）
    sess = TcaAssessmentSessionRepository.create(
        session,
        session_id=f"sess-{uuid.uuid4().hex[:12]}",
        project_id=project.project_id,
        owner_key="admin",
        mode="TRAIN",
        status="question_ready",
        conditions="closed",
        allowed_materials="[]",
        use_history=False,
        knowledge_ids=f'["{kp.knowledge_id}"]',
        scan_baseline="",
        started_at=now,
    )
    question = TcaQuestionRepository.create(
        session,
        question_id=f"q-{uuid.uuid4().hex[:12]}",
        session_id=sess.session_id,
        knowledge_id=kp.knowledge_id,
        project_id=project.project_id,
        order_no=1,
        question_type="exercise",
        stem="请说明 CoreClass 的初始化流程。",
        conditions="closed",
        coverage="core",
        rubric="{}",
        rubric_status="pending",
        answered=False,
        created_at=now,
    )
    event = TcaTeachingEventRepository.create(
        session,
        event_id=f"evt-{uuid.uuid4().hex[:12]}",
        session_id=sess.session_id,
        knowledge_id=kp.knowledge_id,
        owner_key="admin",
        content="# 讲解笔记正文\n\nCoreClass 初始化分三步。",
        seen=True,
        exposure_recorded=True,
        attempt_refs="[]",
        created_at=now,
        seen_at=now,
    )
    session.commit()
    return {
        "session": session,
        "project": project,
        "kp": kp,
        "sess": sess,
        "question": question,
        "event": event,
    }


# —— 待答题池与题面恢复 ——


def test_pending_pool_keeps_pending_answer(env):
    """未作答题保持 pending_answer；已答题不进池。"""
    pool = tca_archive_service.pending_pool(env["session"], "admin")
    ids = [item["question_id"] for item in pool]
    assert env["question"].question_id in ids
    assert all(item["status"] == "pending_answer" for item in pool)

    # 已答题移出待答题池
    TcaQuestionRepository.update_fields(
        env["question"], answered=True
    )
    env["session"].commit()
    pool_after = tca_archive_service.pending_pool(env["session"], "admin")
    assert env["question"].question_id not in [i["question_id"] for i in pool_after]


def test_restore_question_by_full_id_no_ambiguity(env):
    """完整 question_id 恢复题面；题面与参考答案分开。"""
    restored = tca_archive_service.restore_question(
        env["session"], env["question"].question_id, "admin"
    )
    assert restored["question_id"] == env["question"].question_id
    assert restored["stem"] == env["question"].stem
    assert "rubric" in restored  # 参考答案独立字段，不拼进题面
    assert restored["stem"] != restored["rubric"]

    with pytest.raises(LookupError):
        tca_archive_service.restore_question(
            env["session"], "q-does-not-exist", "admin"
        )


# —— 作答归档 ——


def test_archive_answers_batch_and_dedupe(env):
    """分批上传归档；同一附件重复提交不重复归档（只追加不覆盖）。"""
    result = tca_archive_service.archive_answers(
        env["session"],
        env["question"].question_id,
        "admin",
        [
            {
                "source": "user",
                "content": "用户作答：**先读配置**，再实例化。",
            },
            {
                "source": "ai",
                "content": "参考答案：三步初始化流程。",
            },
        ],
    )
    assert len(result["archived"]) == 2
    assert result["duplicates"] == []

    # 同一内容重复提交 → 跳过，不新增、不覆盖
    again = tca_archive_service.archive_answers(
        env["session"],
        env["question"].question_id,
        "admin",
        [
            {
                "source": "user",
                "content": "用户作答：**先读配置**，再实例化。",
            },
        ],
    )
    assert again["archived"] == []
    assert len(again["duplicates"]) == 1

    archives = tca_archive_service.list_archives(
        env["session"], env["question"].question_id, "admin"
    )
    assert len(archives) == 2  # 既有记录未被覆盖


def test_archive_answers_roles_and_raw_markdown(env):
    """用户/AI/补问按来源角色归档；原始 Markdown 逐字保留。"""
    raw_user = "我的思路：\n\n1. 读 `config`\n2. 校验字段\n\n> 注意边界：空配置"
    tca_archive_service.archive_answers(
        env["session"],
        env["question"].question_id,
        "admin",
        [
            {"source": "user", "content": raw_user},
            {"source": "user_followup", "content": "补问：空配置时走哪条分支？"},
        ],
    )
    archives = {
        a["source"]: a["content"]
        for a in tca_archive_service.list_archives(
            env["session"], env["question"].question_id, "admin"
        )
    }
    assert archives["user"] == raw_user  # 原文保留，含换行与引用
    assert "补问：空配置时走哪条分支？" in archives["user_followup"]


def test_archive_rejects_invalid_source(env):
    """来源角色非法时拒绝归档（不产生半批脏数据）。"""
    with pytest.raises(ValueError):
        tca_archive_service.archive_answers(
            env["session"],
            env["question"].question_id,
            "admin",
            [{"source": "ghost", "content": "x"}],
        )


def test_archive_does_not_touch_help_level(env):
    """讲解后的 exposure 不改写作答时的 H 等级：归档不写 help event。"""
    before = TcaHelpEventRepository.list_by_session(
        env["session"], env["sess"].session_id
    )
    tca_archive_service.archive_answers(
        env["session"],
        env["question"].question_id,
        "admin",
        [{"source": "user", "content": "归档作答"}],
    )
    after = TcaHelpEventRepository.list_by_session(
        env["session"], env["sess"].session_id
    )
    assert len(after) == len(before)  # 归档不新增 H 事件


# —— 讲解笔记 ——


def test_teaching_note_v2_structure(env):
    """teaching-note-v2：frontmatter + 分节；关联 attempt/exposure。"""
    note = tca_archive_service.teaching_note(
        env["session"], env["event"].event_id, "admin"
    )
    assert note.startswith("---")
    assert "note_format: teaching-note-v2" in note
    assert f"teaching_event_id: {env['event'].event_id}" in note
    assert "# 讲解笔记" in note
    assert "## 讲解正文（原始 Markdown）" in note
    assert "CoreClass 初始化分三步。" in note  # 原文保留
    assert "## 关联作答（attempt）" in note
    assert "## 暴露记录（exposure）" in note
    assert "seen: 是" in note

    with pytest.raises(LookupError):
        tca_archive_service.teaching_note(
            env["session"], "evt-missing", "admin"
        )
