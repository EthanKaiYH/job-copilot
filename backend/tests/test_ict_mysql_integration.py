"""ICT 在真实 MySQL 上的集成测试（`-m mysql`）。

SQLite 下测不出来的行为：
1. 父会话行锁（`SELECT ... FOR UPDATE`）把并发的"查活跃轮次 → 建轮次"串行化；
2. 轮次行锁阻塞并发 submit，保证归档脚本只执行一次；
3. owner 归属落库（admin 而不是 *、访客哈希目录）、active_key 唯一索引。

目标库连接信息同 `test_mysql_integration.py`（127.0.0.1:3307 测试库），
端口不可达时整模块跳过。
"""

from __future__ import annotations

import os
import socket
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from _db_guard import assert_local_db
from app.core.config import settings
from app.repositories.mysql_base import DatabaseManager

pytestmark = pytest.mark.mysql

_TEST_HOST = os.environ.get("TEST_MYSQL_HOST", "127.0.0.1")
_TEST_PORT = int(os.environ.get("TEST_MYSQL_PORT", "3307"))
_TEST_USER = os.environ.get("TEST_MYSQL_USER", "jc_test")
_TEST_PASSWORD = os.environ.get("TEST_MYSQL_PASSWORD", "jc_test_only")
_TEST_DATABASE = os.environ.get("TEST_MYSQL_DATABASE", "job_copilot_test")

BACKEND_ROOT = Path(__file__).resolve().parents[1]
RESOURCES_ROOT = BACKEND_ROOT / "resources"


@pytest.fixture(scope="module", autouse=True)
def _mysql_test_env():
    """探测测试库端口并把 settings/DatabaseManager 指向它；不可达则整模块跳过。"""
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

    from app.utils import ResourceUtils

    old_resources = ResourceUtils._RESOURCE_PATH
    ResourceUtils.init(str(RESOURCES_ROOT))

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
        ResourceUtils._RESOURCE_PATH = old_resources
        monkeypatch.undo()


@pytest.fixture(autouse=True)
def _fresh_test_db(tmp_path, monkeypatch):
    """每个用例前清空测试库（只动表，权限最小），并把 ICT 数据根指到临时目录。"""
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
    monkeypatch.setattr(settings, "ict_data_root", str(tmp_path / "ict-data"))
    DatabaseManager.remove_session()
    yield
    DatabaseManager.remove_session()


def _create_conversation(owner_key: str) -> str:
    from app.services.conversation_store_service import ConversationStoreService

    return ConversationStoreService().create_conversation(owner_key=owner_key)["conversation_id"]


def _in_thread(fn, results: list):
    try:
        results.append(("ok", fn()))
    except Exception as exc:  # noqa: BLE001
        results.append((exc, str(exc)))
    finally:
        DatabaseManager.remove_session()


# ---------------------------------------------------------------------------
# 1. 父会话行锁串行化并发 start
# ---------------------------------------------------------------------------


def test_conversation_row_lock_blocks_concurrent_start():
    from app.repositories import ConversationRepository
    from app.services.ict_training_service import IctConflict, IctTrainingService

    owner = "v_mysql_start"
    cid = _create_conversation(owner)
    holder = DatabaseManager.get_session()
    holder.begin()
    locked = ConversationRepository().get_by_conversation_id_for_update(holder, cid)
    assert locked is not None and locked.conversation_id == cid

    results: list = []
    thread = threading.Thread(
        target=_in_thread, args=(lambda: IctTrainingService().start(cid, owner), results), daemon=True
    )
    thread.start()
    try:
        time.sleep(0.8)
        assert thread.is_alive(), "父会话行锁应阻塞 start() 内的 FOR UPDATE 校验"
        assert results == []
        # 释放行锁后线程才能继续，并看到已提交的会话行
        holder.commit()
        thread.join(timeout=15)
        assert not thread.is_alive()
    finally:
        if holder.in_transaction():
            holder.rollback()
        holder.close()
        DatabaseManager.remove_session()
        thread.join(timeout=5)
    assert len(results) == 1, results
    status, payload = results[0]
    assert status == "ok", payload
    view = payload["round"]
    assert view["state"] == "answering" and view["actual_count"] == 5
    from app.repositories import IctRoundRepository

    session = DatabaseManager.get_session()
    try:
        row = IctRoundRepository().get_by_round_id(session, view["round_id"])
        assert row.owner_key == owner and row.active_key == cid
        assert row.owner_hash != owner and len(row.owner_hash) == 32
        assert owner not in row.data_root
        assert row.data_root == str(Path(settings.ict_data_root) / row.owner_hash)
    finally:
        DatabaseManager.remove_session()
    # 同会话再 start 被业务冲突拦住
    with pytest.raises(IctConflict):
        IctTrainingService().start(cid, owner)


# ---------------------------------------------------------------------------
# 2. 轮次行锁阻塞并发 submit（归档只执行一次）
# ---------------------------------------------------------------------------


def test_round_row_lock_blocks_concurrent_submit_until_release():
    from app.repositories import IctRoundRepository
    from app.services.ict_training_service import IctTrainingService

    owner = "v_mysql_submit"
    cid = _create_conversation(owner)
    svc = IctTrainingService()
    started = svc.start(cid, owner, mode="simulation", directions=["登记与事件"], question_count=1)
    rid = started["round"]["round_id"]
    q = started["round"]["questions"][0]
    svc.answer(cid, owner, [{"question_id": q["question_id"], "choice": "A"}])

    holder = DatabaseManager.get_session()
    holder.begin()
    row = IctRoundRepository().get_by_round_id(holder, rid, for_update=True)
    assert row is not None and row.state == "answering"

    results: list = []
    thread = threading.Thread(
        target=_in_thread, args=(lambda: svc.submit(cid, owner), results), daemon=True
    )
    thread.start()
    try:
        time.sleep(0.8)
        assert thread.is_alive(), "轮次行锁应阻塞 submit() 内的 FOR UPDATE"
        assert results == []
        holder.commit()
        thread.join(timeout=20)
        assert not thread.is_alive()
    finally:
        if holder.in_transaction():
            holder.rollback()
        holder.close()
        DatabaseManager.remove_session()
        thread.join(timeout=5)
    assert len(results) == 1, results
    status, payload = results[0]
    assert status == "ok", payload
    assert payload["round"]["round_id"] == rid and payload["round"]["state"] == "completed"
    assert payload["archive"]["status"] == "success" and payload["archive_error"] == ""

    session = DatabaseManager.get_session()
    try:
        row = IctRoundRepository().get_by_round_id(session, rid)
        assert row.state == "completed" and row.active_key is None and row.completed_at is not None
        assert row.score_sha256 == payload["archive"]["score_sha256"]
        assert row.answered_count == 1 and row.incorrect_count == 1
    finally:
        DatabaseManager.remove_session()
    owner_root = Path(settings.ict_data_root) / row.owner_hash
    round_dir = owner_root / "rounds" / rid
    assert sorted(p.name for p in round_dir.iterdir()) == ["score.md"]
    index_lines = (owner_root / "index.csv").read_text(encoding="utf-8-sig").splitlines()
    assert len(index_lines) == 2, "index.csv 只允许一行本轮记录"


# ---------------------------------------------------------------------------
# 3. 归属隔离、admin 落库、只读演示会话、active_key 唯一
# ---------------------------------------------------------------------------


def test_owner_isolation_admin_storage_and_active_key_unique_on_mysql():
    from app.repositories import IctRoundRepository
    from app.services.ict_training_service import (
        ARTIFACT_NOT_FOUND_MESSAGE,
        NOT_FOUND_MESSAGE,
        READONLY_MESSAGE,
        IctNotFound,
        IctTrainingService,
    )
    from app.core.ownership import storage_owner_key

    owner = "v_mysql_a"
    cid = _create_conversation(owner)
    svc = IctTrainingService()
    r = svc.start(cid, owner, mode="single", question_id="T01")
    rid = r["round"]["round_id"]

    # 其他 owner 的查询/产物访问与不存在同句
    for call, expected in (
        (lambda: svc.status(cid, "v_mysql_b", rid), NOT_FOUND_MESSAGE),
        (lambda: svc.get_public_round(rid, "v_mysql_b"), NOT_FOUND_MESSAGE),
        (lambda: svc.resume(cid, "v_mysql_b", rid), NOT_FOUND_MESSAGE),
        (lambda: svc.get_artifact(rid, "score.md", "v_mysql_b"), ARTIFACT_NOT_FOUND_MESSAGE),
    ):
        with pytest.raises(IctNotFound) as exc:
            call()
        assert str(exc.value) == expected
    # 管理员 "*" 可读
    assert svc.get_public_round(rid, "*")["round_id"] == rid

    # 演示会话：访客只读；管理员写入落库 "admin"
    demo_cid = _create_conversation("demo")
    with pytest.raises(PermissionError, match=READONLY_MESSAGE):
        svc.start(demo_cid, "v_mysql_visitor", mode="single", question_id="T02")
    admin_round = svc.start(demo_cid, "*", mode="single", question_id="T02")
    admin_rid = admin_round["round"]["round_id"]
    session = DatabaseManager.get_session()
    try:
        admin_row = IctRoundRepository().get_by_round_id(session, admin_rid)
        assert admin_row.owner_key == "admin" == storage_owner_key("*")
        assert admin_row.owner_key != "*"
        assert admin_row.active_key == demo_cid
    finally:
        DatabaseManager.remove_session()
    with pytest.raises(IctNotFound):
        svc.get_public_round(admin_rid, "v_mysql_visitor")

    # active_key 唯一索引：把另一会话的活跃轮次改指向已被占用的会话 → IntegrityError
    cid2 = _create_conversation(owner)
    r2 = svc.start(cid2, owner, mode="single", question_id="T05")
    rid2 = r2["round"]["round_id"]
    session = DatabaseManager.get_session()
    try:
        with pytest.raises(IntegrityError):
            with session.begin():
                entity = IctRoundRepository().get_by_round_id(session, rid2, for_update=True)
                entity.active_key = cid  # 已被 rid 占用
                session.flush()
        session.rollback()
        entity = IctRoundRepository().get_by_round_id(session, rid2)
        assert entity.active_key == cid2
    finally:
        DatabaseManager.remove_session()

    # 完成后释放 active_key，同会话可再开新一轮（多个 NULL 不冲突）
    done = svc.answer(cid2, owner, [{"question_id": "T05", "choice": "C"}])
    assert done["round"]["state"] == "completed"
    assert svc.submit(cid2, owner, export=True)["archive"]["status"] == "success"
    r3 = svc.start(cid2, owner, mode="single", question_id="T06")
    assert r3["round"]["round_id"] != rid2
    session = DatabaseManager.get_session()
    try:
        rows = IctRoundRepository().list_by_conversation(session, cid2)
        assert len(rows) == 2 and rows[0].active_key is None and rows[1].active_key == cid2
    finally:
        DatabaseManager.remove_session()


def test_mysql_round_timestamps_and_json_roundtrip():
    """MySQL DATETIME/TEXT 往返：round_id、复盘 Markdown 与首答中文不丢字节。"""
    import json

    from app.repositories import IctRoundRepository
    from app.services.ict_training_service import IctTrainingService

    owner = "v_mysql_utf8"
    cid = _create_conversation(owner)
    svc = IctTrainingService()
    r = svc.start(cid, owner, mode="simulation", directions=["快照变化"], question_count=1)
    rid = r["round"]["round_id"]
    svc.answer(cid, owner, [{"question_id": "T09", "choice": "B", "reasoning": "中文理由：快照变化后旧行仍保留 🚀"}])
    res = svc.submit(cid, owner)
    assert res["archive"]["status"] == "success"
    session = DatabaseManager.get_session()
    try:
        row = IctRoundRepository().get_by_round_id(session, rid)
        assert isinstance(row.created_at, datetime) and isinstance(row.completed_at, datetime)
        review = json.loads(row.review_json)
        assert "快照变化后旧行仍保留 🚀" in review["review_markdown"]
        assert review["round_id"] == rid
    finally:
        DatabaseManager.remove_session()


# ---------------------------------------------------------------------------
# 4. ICT-ACC-04：submit() 的归档子进程阻塞期间不持有轮次行锁
# ---------------------------------------------------------------------------


def test_submit_releases_round_row_lock_while_archive_subprocess_runs(monkeypatch):
    import app.services.ict_training_service as svc_module
    from app.repositories import IctRoundRepository
    from app.services.ict_training_service import IctTrainingService

    owner = "v_mysql_lock"
    cid = _create_conversation(owner)
    svc = IctTrainingService()
    started = svc.start(cid, owner, mode="simulation", directions=["登记与事件"], question_count=1)
    rid = started["round"]["round_id"]
    q = started["round"]["questions"][0]
    svc.answer(cid, owner, [{"question_id": q["question_id"], "choice": "A"}])

    original_run = svc_module.subprocess.run
    entered = threading.Event()
    release = threading.Event()

    def blocking_run(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=20), "归档子进程未被释放"
        return original_run(*args, **kwargs)

    monkeypatch.setattr(svc_module.subprocess, "run", blocking_run)

    results: list = []
    thread = threading.Thread(
        target=_in_thread, args=(lambda: svc.submit(cid, owner), results), daemon=True
    )
    thread.start()
    try:
        assert entered.wait(timeout=15), "submit() 未进入归档子进程"
        # 归档子进程阻塞期间，另一个 MySQL 连接对同一轮次行做 FOR UPDATE NOWAIT：
        # 必须立即成功（不出现 3572 行锁阻塞），且看到的是短事务 1 已提交的 reviewing。
        engine = DatabaseManager._engine
        with engine.connect() as conn:
            with conn.begin():
                row = conn.execute(
                    text("SELECT id, state FROM ict_rounds WHERE round_id = :rid FOR UPDATE NOWAIT"),
                    {"rid": rid},
                ).one()
        assert row is not None and row[1] == "reviewing"
        release.set()
        thread.join(timeout=25)
        assert not thread.is_alive()
    finally:
        release.set()
        if thread.is_alive():
            thread.join(timeout=5)
        DatabaseManager.remove_session()

    assert len(results) == 1, results
    status, payload = results[0]
    assert status == "ok", payload
    assert payload["archive"]["status"] == "success" and payload["archive_error"] == ""
    assert payload["round"]["state"] == "completed"

    session = DatabaseManager.get_session()
    try:
        row = IctRoundRepository().get_by_round_id(session, rid)
        assert row.state == "completed" and row.active_key is None
        assert row.score_sha256 == payload["archive"]["score_sha256"]
    finally:
        DatabaseManager.remove_session()