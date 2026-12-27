"""RCC 真实 MySQL 集成测试（`-m mysql`）。

覆盖 SQLite 测不出来的：
1. 父会话行锁（conversations FOR UPDATE）阻塞同会话并发 start；
2. RCC 轮次行锁（rcc_rounds FOR UPDATE）阻塞并发状态转换；
3. 归属查询（owner_key 精确隔离 / 管理员只读可见 / admin 落库不含 *）；
4. utf8mb4 中文与 emoji 在 round/card/transcript 的往返。

MySQL 不可达时整模块跳过（与 test_mysql_integration.py 一致）。
"""

from __future__ import annotations

import os
import socket
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import inspect, text

from _db_guard import assert_local_db
from rcc_test_utils import FakeRccLLM
from app.core.config import settings
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.mysql_base import DatabaseManager
from app.repositories.rcc_round_repository import RccRound, RccRoundRepository, normalize_owner
from app.utils import ResourceUtils

pytestmark = pytest.mark.mysql

_TEST_HOST = os.environ.get("TEST_MYSQL_HOST", "127.0.0.1")
_TEST_PORT = int(os.environ.get("TEST_MYSQL_PORT", "3307"))
_TEST_USER = os.environ.get("TEST_MYSQL_USER", "jc_test")
_TEST_PASSWORD = os.environ.get("TEST_MYSQL_PASSWORD", "jc_test_only")
_TEST_DATABASE = os.environ.get("TEST_MYSQL_DATABASE", "job_copilot_test")
REAL_RESOURCES = str(Path(__file__).resolve().parents[1] / "resources")


@pytest.fixture(scope="module", autouse=True)
def _mysql_test_env():
    try:
        with socket.create_connection((_TEST_HOST, _TEST_PORT), timeout=1):
            pass
    except OSError:
        pytest.skip(
            f"测试 MySQL 不可达（{_TEST_HOST}:{_TEST_PORT}）——"
            "docker compose -p jc-dev-mysql -f deploy/docker-compose.dev.yml up -d --wait",
            allow_module_level=True,
        )
    assert_local_db(_TEST_HOST)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(settings, "mysql_host", _TEST_HOST)
    monkeypatch.setattr(settings, "mysql_port", _TEST_PORT)
    monkeypatch.setattr(settings, "mysql_user", _TEST_USER)
    monkeypatch.setattr(settings, "mysql_password", _TEST_PASSWORD)
    monkeypatch.setattr(settings, "mysql_database", _TEST_DATABASE)
    saved = {
        name: getattr(DatabaseManager, name)
        for name in ("_engine", "_session_factory", "_config_fingerprint", "_tables_ready")
    }
    for name in saved:
        setattr(DatabaseManager, name, None)
    DatabaseManager._tables_ready = False
    test_engine = None
    try:
        DatabaseManager._ensure_engine()
        test_engine = DatabaseManager._engine
        yield
    finally:
        if test_engine is not None:
            test_engine.dispose()
        for name, value in saved.items():
            setattr(DatabaseManager, name, value)
        monkeypatch.undo()


@pytest.fixture(autouse=True)
def _fresh_test_db():
    database = settings.mysql_database
    if not database.endswith("_test"):
        pytest.fail(f"拒绝清库：目标库 {database} 不是 *_test 测试库")
    engine = DatabaseManager._engine
    if engine is None:
        DatabaseManager._ensure_engine()
        engine = DatabaseManager._engine
    tables = inspect(engine).get_table_names()
    if tables:
        with engine.begin() as connection:
            for table in reversed(tables):
                connection.execute(text(f"DROP TABLE IF EXISTS `{table}`"))
    DatabaseManager._tables_ready = False
    yield


@pytest.fixture(autouse=True)
def _real_resources():
    old = ResourceUtils._RESOURCE_PATH
    ResourceUtils.init(REAL_RESOURCES)
    try:
        yield
    finally:
        ResourceUtils._RESOURCE_PATH = old


def _ok_runner(round_dir, script, args):
    return {
        "ok": True,
        "step": script,
        "message": "PASS",
        "timed_out": False,
        "returncode": 0,
    }


def _make_service(tmp_path: Path, llm: FakeRccLLM | None = None, validator_runner=None):
    from app.services.rcc_training_service import RccTrainingService

    return RccTrainingService(
        data_root=str(tmp_path / "rcc-data"),
        llm_caller=llm or FakeRccLLM(),
        validator_runner=validator_runner if validator_runner is not None else _ok_runner,
    )


def _create_conversation(owner_key: str, cid: str | None = None) -> str:
    cid = cid or f"conv_mysql_{uuid.uuid4().hex[:10]}"
    now = datetime.now()
    session = DatabaseManager.get_session()
    try:
        ConversationRepository().create(
            session,
            conversation_id=cid,
            title="RCC MySQL 测试",
            mode="agent",
            message_count=0,
            last_message_preview="",
            context_summary="",
            summarized_until_id=0,
            created_at=now,
            updated_at=now,
            owner_key=owner_key,
        )
        session.commit()
    finally:
        session.close()
    return cid


def test_mysql_rcc_round_persistence_and_ownership(tmp_path):
    from app.services.rcc_training_service import RccNotFoundError

    DatabaseManager.ensure_tables()
    assert "rcc_rounds" in inspect(DatabaseManager._engine).get_table_names()
    svc = _make_service(tmp_path)
    cid_a = _create_conversation("v_mysql_a")
    started = svc.start(conversation_id=cid_a, owner_key="v_mysql_a")
    rid = started["round_id"]
    assert started["state"] == "clarifying"
    # 中文 + emoji 往返（utf8mb4）
    msg = svc.message(
        round_id=rid,
        conversation_id=cid_a,
        owner_key="v_mysql_a",
        text="取消规则是什么？📚 超时呢？",
    )
    assert msg["questions"] == 1
    session = DatabaseManager.get_session()
    try:
        row = RccRoundRepository().get_by_round_id(session, rid)
        assert isinstance(row, RccRound)
        assert row.owner_key == "v_mysql_a"
        assert len(row.owner_hash) == 32 and "v_mysql_a" not in row.owner_hash
        assert "校园" in row.card_json or "教材" in row.card_json
    finally:
        session.close()
    transcript_file = Path(tmp_path / "rcc-data") / row.owner_hash / "rounds" / rid / "transcript.md"
    assert "📚" in transcript_file.read_text(encoding="utf-8")

    # 归属隔离：他人 404，管理员只读公开状态
    with pytest.raises(RccNotFoundError):
        svc.get_public_status(rid, "v_mysql_b")
    assert svc.get_public_status(rid, "*")["round_id"] == rid
    with pytest.raises(RccNotFoundError):
        svc.resolve_artifact(rid, "*", "transcript.md")
    with pytest.raises(RccNotFoundError):
        svc.resolve_artifact(rid, "v_mysql_b", "transcript.md")
    assert svc.resolve_artifact(rid, "v_mysql_a", "transcript.md")[0].endswith("transcript.md")

    # 管理员对 demo 会话可写，落库为 admin 且不含 *
    demo_cid = _create_conversation("demo")
    with pytest.raises(PermissionError):
        svc.start(conversation_id=demo_cid, owner_key="v_mysql_guest")
    admin_started = svc.start(conversation_id=demo_cid, owner_key="*")
    session = DatabaseManager.get_session()
    try:
        admin_row = RccRoundRepository().get_by_round_id(session, admin_started["round_id"])
        assert admin_row.owner_key == normalize_owner("*") == "admin"
        assert admin_row.owner_key != "*"
        owners = session.execute(text("SELECT owner_key FROM rcc_rounds")).scalars().all()
        assert all("*" not in owner for owner in owners)
        # 管理员只访问自己落库 admin 的轮次；本人可读 transcript
        assert RccRoundRepository().get_owned(session, rid, "*") is None
        assert RccRoundRepository().get_owned(session, admin_started["round_id"], "*") is not None
        assert (
            RccRoundRepository().get_owned(session, admin_started["round_id"], "v_mysql_a")
            is None
        )
    finally:
        session.close()


def test_mysql_conversation_lock_blocks_concurrent_start(tmp_path):
    DatabaseManager.ensure_tables()
    cid = _create_conversation("v_mysql_lock")
    lock_session = DatabaseManager.get_session()
    other_session = DatabaseManager.get_session()
    try:
        # 父会话行锁：模拟同一会话的并发任务/开局争抢
        lock_session.execute(
            text("SELECT id FROM conversations WHERE conversation_id = :cid FOR UPDATE"),
            {"cid": cid},
        )
        result: dict = {}

        def worker():
            import uuid as _uuid

            svc = _make_service(tmp_path / _uuid.uuid4().hex[:6])
            try:
                result["value"] = svc.start(conversation_id=cid, owner_key="v_mysql_lock")
            except Exception as exc:  # noqa: BLE001
                result["error"] = f"{type(exc).__name__}: {exc}"

        thread = threading.Thread(target=worker)
        thread.start()
        time.sleep(0.6)
        assert thread.is_alive(), "会话行锁应阻塞并发 start"
        assert (
            other_session.execute(
                text("SELECT COUNT(*) FROM rcc_rounds WHERE conversation_id = :cid"),
                {"cid": cid},
            ).scalar()
            == 0
        )
        lock_session.rollback()  # 释放父会话行锁
        thread.join(timeout=15)
        assert not thread.is_alive()
        assert "error" not in result, result
        assert result["value"]["state"] == "clarifying"
        other_session.rollback()  # 刷新 REPEATABLE READ 快照
        assert (
            other_session.execute(
                text("SELECT COUNT(*) FROM rcc_rounds WHERE conversation_id = :cid"),
                {"cid": cid},
            ).scalar()
            == 1
        )
    finally:
        lock_session.rollback()
        lock_session.close()
        other_session.close()


def test_mysql_round_row_lock_blocks_concurrent_transition(tmp_path):
    DatabaseManager.ensure_tables()
    cid = _create_conversation("v_mysql_rowlock")
    svc = _make_service(tmp_path)
    rid = svc.start(conversation_id=cid, owner_key="v_mysql_rowlock")["round_id"]
    lock_session = DatabaseManager.get_session()
    check_session = DatabaseManager.get_session()
    try:
        locked = RccRoundRepository().get_by_round_id(lock_session, rid, lock=True)
        assert locked is not None
        result: dict = {}

        def worker():
            local_svc = _make_service(tmp_path)
            try:
                result["value"] = local_svc.end_clarification(
                    round_id=rid,
                    conversation_id=cid,
                    owner_key="v_mysql_rowlock",
                )
            except Exception as exc:  # noqa: BLE001
                result["error"] = f"{type(exc).__name__}: {exc}"

        thread = threading.Thread(target=worker)
        thread.start()
        time.sleep(0.6)
        assert thread.is_alive(), "rcc_rounds 行锁应阻塞并发状态转换"
        assert (
            check_session.execute(
                text("SELECT state FROM rcc_rounds WHERE round_id = :rid"), {"rid": rid}
            ).scalar()
            == "clarifying"
        )
        lock_session.rollback()  # 释放 round 行锁
        thread.join(timeout=15)
        assert not thread.is_alive()
        assert "error" not in result, result
        assert result["value"]["state"] == "recapping"
        check_session.rollback()  # 刷新 REPEATABLE READ 快照
        assert (
            check_session.execute(
                text("SELECT state FROM rcc_rounds WHERE round_id = :rid"), {"rid": rid}
            ).scalar()
            == "recapping"
        )
    finally:
        lock_session.rollback()
        lock_session.close()
        check_session.close()


def test_mysql_freeze_validators_do_not_hold_row_lock_for_update_nowait(tmp_path):
    """RCC-ACC-05：freeze 校验子进程阻塞期间，另一 MySQL 连接 FOR UPDATE NOWAIT 立即成功（不触发 3572）。"""
    assert _TEST_HOST == "127.0.0.1" and _TEST_PORT == 3307
    assert _TEST_DATABASE == "job_copilot_test" and _TEST_USER == "jc_test"
    DatabaseManager.ensure_tables()
    owner = "v_mysql_freeze_nowait"
    cid = _create_conversation(owner)

    entered_validator = threading.Event()
    release_validator = threading.Event()
    timed_out = threading.Event()
    scripts_seen: list[str] = []

    def blocking_validator(round_dir, script, args):
        # 校验器执行时校验暂存目录路径，随后阻塞等待主线程完成行锁探测
        assert Path(round_dir).name.startswith(".freeze-staging-")
        scripts_seen.append(script)
        entered_validator.set()
        if not release_validator.wait(timeout=20):
            timed_out.set()
        return _ok_runner(round_dir, script, args)

    svc_setup = _make_service(tmp_path, validator_runner=_ok_runner)
    rid = svc_setup.start(conversation_id=cid, owner_key=owner)["round_id"]
    svc_setup.end_clarification(round_id=rid, conversation_id=cid, owner_key=owner)
    svc_setup.message(round_id=rid, conversation_id=cid, owner_key=owner, text="复述需求")
    assert svc_setup.status(round_id=rid, owner_key=owner)["state"] == "handoff_draft"

    result: dict = {}

    def worker():
        local_svc = _make_service(tmp_path, validator_runner=blocking_validator)
        try:
            result["value"] = local_svc.freeze(
                round_id=rid,
                conversation_id=cid,
                owner_key=owner,
                confirmed=True,
                time_tier="60min",
            )
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {exc}"

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert entered_validator.wait(timeout=15), "freeze 未在超时内进入校验子进程"
        assert thread.is_alive(), "校验子进程阻塞期间工作线程应保持运行"
        # 阻塞一小段时间确认对方稳定停留在事务外校验阶段
        time.sleep(0.3)
        assert thread.is_alive()

        engine = DatabaseManager._engine
        assert engine is not None
        # 独立物理连接执行 FOR UPDATE NOWAIT：若 freeze 持行锁会立即报 OperationalError 3572
        with engine.connect() as conn:
            start_ts = time.perf_counter()
            row_id = conn.execute(
                text("SELECT id FROM rcc_rounds WHERE round_id = :rid FOR UPDATE NOWAIT"),
                {"rid": rid},
            ).scalar_one()
            elapsed = time.perf_counter() - start_ts
            assert row_id is not None
            assert elapsed < 3.0, f"FOR UPDATE NOWAIT 耗时异常：{elapsed:.3f}s"
            # 校验阶段 DB 尚未提交冻结状态
            state_now = conn.execute(
                text("SELECT state FROM rcc_rounds WHERE round_id = :rid"), {"rid": rid}
            ).scalar_one()
            assert state_now == "handoff_draft"
            conn.rollback()  # 立即释放 NOWAIT 行锁
        assert thread.is_alive(), "FOR UPDATE NOWAIT 探测期间校验器仍处于阻塞态（未被持锁干扰）"
    finally:
        release_validator.set()

    thread.join(timeout=20)
    assert not thread.is_alive(), "释放校验器后 freeze 未在超时内完成"
    assert not timed_out.is_set(), "校验器意外超时退出"
    assert "error" not in result, result.get("error")
    assert result["value"]["state"] == "handoff_frozen"
    assert scripts_seen == ["validate_handoff.py", "validate_round.py"]

    check_session = DatabaseManager.get_session()
    try:
        final_state = check_session.execute(
            text("SELECT state FROM rcc_rounds WHERE round_id = :rid"), {"rid": rid}
        ).scalar_one()
        assert final_state == "handoff_frozen"
        check_session.rollback()
    finally:
        check_session.close()