"""Phase 7：AI-COLLAB 会话、任务、贡献说明（计划 §15 Phase 7）。

纪律：
- 依赖真实案例/代码/测试证据，Prompt 熟练度不能单独得高等级；
- LLM 失败保留输入、标记 pending，人工重试；
- 只有人工核对过的任务进最终贡献说明。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from app.core.config import settings
from app.repositories import (
    DatabaseManager,
    TcaProjectRepository,
)
from app.services import tca_collab_service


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
    """项目 + AI-COLLAB 会话；LLM 关闭 → 任务确定性 pending。"""
    monkeypatch.setattr(tca_collab_service.settings, "tca_collab_enabled", False)

    session = DatabaseManager.get_session()
    now = datetime.now(timezone.utc)
    project_id = f"collab-{uuid.uuid4().hex[:12]}"
    project = TcaProjectRepository.create(
        session,
        project_id=project_id,
        owner_key="admin",
        name="Collab Project",
        slug=f"collab-{uuid.uuid4().hex[:8]}",
        source_type="zip",
        created_at=now,
        updated_at=now,
    )
    collab = tca_collab_service.create_collab(
        session, project.project_id, "admin", "需求拆解与方案比较"
    )
    session.commit()
    return {"session": session, "project": project, "collab": collab}


# —— prompt 解析（不依赖 DB）——


def test_parse_collab_output_handles_fence_and_bare_json():
    from app.prompts.tca_collab import parse_collab_output

    fenced = (
        "```json\n"
        + '{"output_markdown": "# 拆解结论\\n\\n证据：src/core.py 第 10 行", '
        + '"evidence_refs": ["src/core.py:10-12"]}\n'
        + "```"
    )
    parsed = parse_collab_output(fenced)
    assert parsed is not None
    assert "# 拆解结论" in parsed["output_markdown"]
    assert parsed["evidence_refs"] == ["src/core.py:10-12"]

    bare = parse_collab_output('{"output_markdown": "ok", "evidence_refs": []}')
    assert bare is not None and bare["output_markdown"] == "ok"

    assert parse_collab_output("") is None
    assert parse_collab_output("not json at all") is None
    assert parse_collab_output('{"evidence_refs": []}') is None  # 无正文无效


# —— 会话与任务 ——


def test_create_collab_requires_existing_project(env):
    """会话必须挂真实项目；项目不存在拒绝。"""
    with pytest.raises(LookupError):
        tca_collab_service.create_collab(env["session"], "proj-missing", "admin", "topic")


def test_add_task_rejects_invalid_type(env):
    with pytest.raises(ValueError):
        tca_collab_service.add_task(
            env["session"], env["collab"]["collab_id"], "admin", "ghost_type", "输入"
        )


def test_add_task_rejects_empty_input(env):
    with pytest.raises(ValueError):
        tca_collab_service.add_task(
            env["session"], env["collab"]["collab_id"], "admin", "code_review", "   "
        )


def test_add_task_llm_disabled_keeps_pending(env):
    """LLM 关闭：仅保存输入，任务 pending 并记录原因，不伪造输出。"""
    task = tca_collab_service.add_task(
        env["session"],
        env["collab"]["collab_id"],
        "admin",
        "code_review",
        "## 输入\n请审查 src/core.py 的初始化分支。",
    )
    assert task["status"] == "pending"
    assert task["output_markdown"] == ""
    assert "tca_collab_enabled=false" in task["error"]
    assert "请审查 src/core.py" in task["input_markdown"]  # 输入保留


def test_confirm_requires_generated(env):
    """pending 任务不能直接核对（必须先重试生成成功）。"""
    task = tca_collab_service.add_task(
        env["session"], env["collab"]["collab_id"], "admin", "test_design", "输入"
    )
    with pytest.raises(ValueError):
        tca_collab_service.confirm_task(env["session"], task["task_id"], "admin")


def test_generated_then_confirmed_then_contribution(env, monkeypatch):
    """生成 → 核对 → 贡献说明：只有核对过的任务进最终说明。"""
    monkeypatch.setattr(tca_collab_service.settings, "tca_collab_enabled", True)
    monkeypatch.setattr(
        tca_collab_service,
        "_generate",
        lambda session, project_id, owner_key, task_type, text: (
            f"# {task_type} 输出\n\n结论：初始化分支需补边界测试（证据：src/core.py:10-12）",
            ["src/core.py:10-12"],
            None,
        ),
    )

    task = tca_collab_service.add_task(
        env["session"], env["collab"]["collab_id"], "admin", "code_review", "输入A"
    )
    assert task["status"] == "generated"
    assert task["evidence_refs"] == ["src/core.py:10-12"]

    confirmed = tca_collab_service.confirm_task(env["session"], task["task_id"], "admin")
    assert confirmed["status"] == "confirmed"

    # 未核对的第二道任务不得进贡献说明
    pending_task = tca_collab_service.add_task(
        env["session"], env["collab"]["collab_id"], "admin", "test_design", "输入B"
    )
    assert pending_task["status"] == "generated"

    collab = tca_collab_service.finalize_contribution(
        env["session"], env["collab"]["collab_id"], "admin"
    )
    statement = collab["contribution_statement"]
    assert "code_review" in statement  # 核对过的任务在说明里
    assert "test_design" not in statement  # 未核对的不进
    assert "src/core.py:10-12" in statement  # 证据引用保留
    assert collab["status"] == "done"


def test_finalize_requires_confirmed_tasks(env):
    """没有任何核对过的任务时不能生成贡献说明。"""
    with pytest.raises(ValueError):
        tca_collab_service.finalize_contribution(
            env["session"], env["collab"]["collab_id"], "admin"
        )


def test_owner_isolation(env):
    """owner 隔离：其他用户看不到会话与任务。"""
    with pytest.raises(LookupError):
        tca_collab_service.add_task(
            env["session"], env["collab"]["collab_id"], "other-user", "code_review", "x"
        )
    with pytest.raises(LookupError):
        tca_collab_service.list_tasks(env["session"], env["collab"]["collab_id"], "other-user")

    visible = tca_collab_service.list_collabs(env["session"], "admin")
    assert any(c["collab_id"] == env["collab"]["collab_id"] for c in visible)
