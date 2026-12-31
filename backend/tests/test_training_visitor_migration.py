"""P0-3：访客登录/注册迁移 rcc_rounds 与 ict_rounds，含领域去重与 index.csv 跨账号隔离。"""

from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import scoped_session, sessionmaker

from rcc_test_utils import FakeRccLLM, default_card
from _ict_fixtures import answer_of, wrong_choice_for

from app.core import security
from app.core.config import settings
from app.core.ownership import VISITOR_COOKIE_NAME
from app.core.security import create_token, decode_visitor, hash_password
from app.repositories import (
    AdminUserRepository,
    Base,
    Conversation,
    DatabaseManager,
    IctRound,
    IctRoundRepository,
    RccRound,
    RccRoundRepository,
)
from app.services.ict_training_service import (
    ARTIFACT_NOT_FOUND_MESSAGE,
    NOT_FOUND_MESSAGE as ICT_NOT_FOUND_MESSAGE,
    IctConflict,
    IctNotFound,
    IctTrainingService,
    owner_hash_for,
)
from app.services.rcc_training_service import (
    RCC_NOT_FOUND_MESSAGE,
    RccConflictError,
    RccNotFoundError,
    RccTrainingService,
)
from app.utils import ResourceUtils

RESOURCES_ROOT = Path(__file__).resolve().parents[1] / "resources"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    import app.main  # noqa: F401 - 确保所有表注册进 Base.metadata
    from app.main import app

    db_path = tmp_path / "migration_test.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        future=True,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(bind=engine)
    factory = scoped_session(
        sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    )

    saved_dm = {
        name: DatabaseManager.__dict__[name]
        for name in ("get_session", "ensure_tables", "remove_session")
    }
    DatabaseManager.get_session = classmethod(lambda cls: factory())
    DatabaseManager.ensure_tables = classmethod(lambda cls: None)
    DatabaseManager.remove_session = classmethod(lambda cls: factory.remove())

    saved_resources = ResourceUtils._RESOURCE_PATH
    ResourceUtils.init(str(RESOURCES_ROOT))

    rcc_root = tmp_path / "rcc-data"
    ict_root = tmp_path / "ict-data"
    monkeypatch.setattr(settings, "rcc_data_root", str(rcc_root))
    monkeypatch.setattr(settings, "ict_data_root", str(ict_root))
    monkeypatch.setattr(security, "_fallback_secret", "test-secret")
    monkeypatch.setattr(settings, "auth_secret", "")

    # 预置管理员账号，供跨账号隔离测试验证管理员全量可见
    with DatabaseManager.get_owned_session() as session, session.begin():
        AdminUserRepository().create(session, "admin", hash_password("adminpass123"))

    clients: list[TestClient] = []

    def make_client() -> TestClient:
        c = TestClient(app, raise_server_exceptions=False)
        clients.append(c)
        return c

    try:
        yield {
            "tmp_path": tmp_path,
            "rcc_root": rcc_root,
            "ict_root": ict_root,
            "make_client": make_client,
            "factory": factory,
        }
    finally:
        for c in clients:
            c.close()
        factory.remove()
        for name, value in saved_dm.items():
            setattr(DatabaseManager, name, value)
        ResourceUtils._RESOURCE_PATH = saved_resources
        engine.dispose()


def _visitor_id(client: TestClient) -> str:
    return decode_visitor(client.cookies.get(VISITOR_COOKIE_NAME)) or ""


def _create_conv(client: TestClient) -> str:
    resp = client.post("/api/v1/conversation/create", json={"title": "训练迁移测试"}).json()
    assert resp["code"] == "success"
    return resp["data"]["conversation_id"]


def _register(client: TestClient, username: str, password: str = "password123") -> dict:
    resp = client.post("/api/v1/user/register", json={"username": username, "password": password}).json()
    assert resp["code"] == "success", resp
    return resp["data"]


def _login(client: TestClient, username: str, password: str = "password123") -> dict:
    resp = client.post("/api/v1/user/login", json={"username": username, "password": password}).json()
    assert resp["code"] == "success", resp
    return resp["data"]


def _parse_csv(raw_bytes: bytes) -> tuple[list[str], list[dict[str, str]]]:
    text = raw_bytes.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text, newline=""))
    rows = list(reader)
    return list(reader.fieldnames or []), rows


def test_rcc_visitor_migration_end_to_end_and_domain_dedup(env, monkeypatch):
    client = env["make_client"]()
    cid = _create_conv(client)
    visitor_id = _visitor_id(client)
    assert visitor_id

    llm = FakeRccLLM()
    monkeypatch.setattr(
        "app.services.rcc_training_service.RccTrainingService._invoke_llm",
        lambda self, kind, sys_p, usr_p: llm(kind, sys_p, usr_p),
    )
    monkeypatch.setattr(
        "app.services.rcc_training_service.RccTrainingService._run_validators",
        lambda self, round_dir: [{"ok": True}, {"ok": True}],
    )
    svc = RccTrainingService(data_root=str(env["rcc_root"]), llm_caller=llm)

    # 访客开局并提问
    started = svc.start(conversation_id=cid, owner_key=visitor_id)
    rid = started["round_id"]
    svc.message(round_id=rid, conversation_id=cid, owner_key=visitor_id, text="核心角色有哪些？")
    with DatabaseManager.get_owned_session() as session:
        before = RccRoundRepository().get_by_round_id(session, rid)
        old_hash = before.owner_hash
        old_relpath = before.round_relpath
        old_root = before.data_root
        assert before.owner_key == visitor_id
        assert before.domain == "校园闲置教材流转"

    # 注册登录后迁给 u_<id>
    user = _register(client, "rcc_alice")
    user_key = user["owner_key"]
    with DatabaseManager.get_owned_session() as session:
        after = RccRoundRepository().get_by_round_id(session, rid)
        assert after.owner_key == user_key
        assert after.owner_hash == old_hash
        assert after.round_relpath == old_relpath
        assert after.data_root == old_root

    # 原访客不能再访问或操作该轮（统一 404）
    guest = env["make_client"]()
    guest.cookies.set(VISITOR_COOKIE_NAME, client.cookies.get(VISITOR_COOKIE_NAME))
    assert guest.get(f"/api/v1/training/rcc/rounds/{rid}").json()["code"] == 404
    assert guest.get(f"/api/v1/training/rcc/rounds/{rid}/artifacts/transcript.md").json()["code"] == 404
    with pytest.raises(RccNotFoundError, match=RCC_NOT_FOUND_MESSAGE):
        svc.message(round_id=rid, conversation_id=cid, owner_key=visitor_id, text="越权继续")

    # 新账号可完整走完澄清 → 复述 → 冻结 → 复盘 → MVP → 下载全部产物
    with pytest.raises(RccConflictError):
        svc.start(conversation_id=cid, owner_key=user_key)
    msg = svc.message(round_id=rid, conversation_id=cid, owner_key=user_key, text="取消后怎么处理？")
    assert msg["questions"] == 2
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key=user_key)
    svc.message(round_id=rid, conversation_id=cid, owner_key=user_key, text="这是我的需求复述")
    svc.freeze(
        round_id=rid,
        conversation_id=cid,
        owner_key=user_key,
        confirmed=True,
        time_tier="60min",
    )
    rev = svc.review(round_id=rid, conversation_id=cid, owner_key=user_key)
    assert rev["state"] == "awaiting_mvp"
    mvp = svc.mvp(round_id=rid, conversation_id=cid, owner_key=user_key)
    assert mvp["state"] == "mvp_written"

    assert client.get(f"/api/v1/training/rcc/rounds/{rid}").json()["code"] == "success"
    for name in ("handoff.md", "handoff.json", "score.md", "mvp-reference.md", "transcript.md"):
        resp = client.get(f"/api/v1/training/rcc/rounds/{rid}/artifacts/{name}")
        assert resp.status_code == 200, name
        assert resp.headers["content-disposition"].startswith("attachment;"), name
        assert resp.headers["x-content-type-options"] == "nosniff"

    # 同会话无死锁，且新开轮次的出题避重合并了 DB 中访客期练过的 domain
    card2 = default_card()
    card2["domain"] = "实验室耗材申领"
    llm.card = card2
    started2 = svc.start(conversation_id=cid, owner_key=user_key)
    assert started2["round_id"] != rid
    card_prompts = [call["user"] for call in llm.calls_of("card")]
    assert "校园闲置教材流转" in card_prompts[-1]


def test_ict_visitor_migration_end_to_end_and_retry(env):
    client = env["make_client"]()
    cid = _create_conv(client)
    visitor_id = _visitor_id(client)
    svc = IctTrainingService()

    # 访客开局（活跃中）
    started = svc.start(cid, visitor_id, mode="simulation", directions=["登记与事件"], question_count=1)
    rid = started["round"]["round_id"]
    q = started["round"]["questions"][0]
    with DatabaseManager.get_owned_session() as session:
        before = IctRoundRepository().get_by_round_id(session, rid)
        old_hash = before.owner_hash
        old_root = before.data_root
        assert before.owner_key == visitor_id
        assert before.active_key == cid

    # 注册登录后迁给 u_<id>（owner_hash / data_root 不变）
    user = _register(client, "ict_alice")
    user_key = user["owner_key"]
    with DatabaseManager.get_owned_session() as session:
        after = IctRoundRepository().get_by_round_id(session, rid)
        assert after.owner_key == user_key
        assert after.owner_hash == old_hash
        assert after.data_root == old_root
        assert after.active_key == cid

    # 原访客不能再访问或作答（统一 404）
    guest = env["make_client"]()
    guest.cookies.set(VISITOR_COOKIE_NAME, client.cookies.get(VISITOR_COOKIE_NAME))
    assert guest.get(f"/api/v1/training/ict/rounds/{rid}").json() == {
        "code": 404, "message": ICT_NOT_FOUND_MESSAGE, "data": {}
    }
    assert guest.get(f"/api/v1/training/ict/rounds/{rid}/artifacts/score.md").json() == {
        "code": 404, "message": ARTIFACT_NOT_FOUND_MESSAGE, "data": {}
    }
    with pytest.raises(IctNotFound, match=ICT_NOT_FOUND_MESSAGE):
        svc.answer(cid, visitor_id, [{"question_id": q["question_id"], "choice": wrong_choice_for(q)}])

    # 新账号活跃中不可重复 start，但可继续 answer → submit 归档 → 下载产物 → retry 复练
    with pytest.raises(IctConflict):
        svc.start(cid, user_key)
    ans = svc.answer(cid, user_key, [{"question_id": q["question_id"], "choice": wrong_choice_for(q)}])
    assert ans["recorded"] is True
    sub = svc.submit(cid, user_key)
    assert sub["archive"]["status"] == "success"
    assert sub["round"]["state"] == "completed"

    score_resp = client.get(f"/api/v1/training/ict/rounds/{rid}/artifacts/score.md")
    assert score_resp.status_code == 200
    assert score_resp.headers["content-disposition"].startswith("attachment;")
    assert score_resp.headers["x-content-type-options"] == "nosniff"
    assert "正解：" in score_resp.content.decode("utf-8")

    idx_resp = client.get(f"/api/v1/training/ict/rounds/{rid}/artifacts/index.csv")
    assert idx_resp.status_code == 200
    assert idx_resp.headers["content-disposition"].startswith("attachment;")
    assert idx_resp.headers["x-content-type-options"] == "nosniff"
    assert idx_resp.content.startswith(b"\xef\xbb\xbf")
    _, rows = _parse_csv(idx_resp.content)
    assert [r["round_id"] for r in rows] == [rid]

    # 错题复练成功（无死锁，新轮次落在 u_<id> 的哈希目录）
    ret = svc.retry(cid, user_key, parent_round_id=rid)
    assert ret["ok"] is True
    retry_rid = ret["round"]["round_id"]
    with DatabaseManager.get_owned_session() as session:
        retry_row = IctRoundRepository().get_by_round_id(session, retry_rid)
        assert retry_row.owner_key == user_key
        assert retry_row.owner_hash == owner_hash_for(user_key)
        assert retry_row.owner_hash != old_hash
    rq = ret["round"]["questions"][0]
    done = svc.answer(cid, user_key, [{"question_id": rq["question_id"], "choice": answer_of(rq["question_id"])}])
    assert done["round"]["state"] == "completed"


def test_ict_index_csv_isolated_across_logout_and_second_account(env):
    browser = env["make_client"]()
    svc = IctTrainingService()

    # 1) 浏览器以 v_xxx 开 R1 → 注册 u_1(alice) → 交卷归档到 hash(v_xxx)/index.csv
    cid1 = _create_conv(browser)
    visitor_id = _visitor_id(browser)
    r1 = svc.start(cid1, visitor_id, mode="simulation", directions=["登记与事件"], question_count=1)
    rid1 = r1["round"]["round_id"]
    alice = _register(browser, "alice_idx")
    alice_key = alice["owner_key"]
    assert svc.submit(cid1, alice_key)["archive"]["status"] == "success"

    # 2) alice 退出登录（浏览器保留同一个 jc_visitor Cookie）
    assert browser.post("/api/v1/user/logout").json()["code"] == "success"
    assert _visitor_id(browser) == visitor_id

    # 3) 同一浏览器以 v_xxx 开 R2 并交卷归档（磁盘共享 index.csv 现同时含 R1 和 R2）
    cid2 = _create_conv(browser)
    r2 = svc.start(cid2, visitor_id, mode="simulation", directions=["登记与事件"], question_count=1)
    rid2 = r2["round"]["round_id"]
    assert svc.submit(cid2, visitor_id)["archive"]["status"] == "success"
    shared_index = env["ict_root"] / owner_hash_for(visitor_id) / "index.csv"
    raw_shared = shared_index.read_bytes()
    assert raw_shared.startswith(b"\xef\xbb\xbf")
    shared_fields, shared_rows = _parse_csv(raw_shared)
    assert {r["round_id"] for r in shared_rows} == {rid1, rid2}

    # 4) 访客下载 R2 的 index.csv：只能看到 R2，且保留 BOM / 表头 / LF 格式；访问 R1 必须 404
    v_idx = browser.get(f"/api/v1/training/ict/rounds/{rid2}/artifacts/index.csv")
    assert v_idx.status_code == 200
    assert v_idx.headers["content-disposition"] == 'attachment; filename="index.csv"'
    assert v_idx.headers["x-content-type-options"] == "nosniff"
    assert v_idx.content.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in v_idx.content and v_idx.content.endswith(b"\n")
    fields, v_rows = _parse_csv(v_idx.content)
    assert fields == shared_fields
    assert [r["round_id"] for r in v_rows] == [rid2]
    assert rid1.encode() not in v_idx.content
    assert browser.get(f"/api/v1/training/ict/rounds/{rid1}/artifacts/index.csv").json()["code"] == 404
    assert browser.get(f"/api/v1/training/ict/rounds/{rid1}/artifacts/score.md").json()["code"] == 404

    # 5) 同一浏览器再注册 bob(u_2)：R2 迁给 u_2，R1 仍属 u_1
    _register(browser, "bob_idx")
    bob_idx = browser.get(f"/api/v1/training/ict/rounds/{rid2}/artifacts/index.csv")
    assert bob_idx.status_code == 200
    assert bob_idx.content.startswith(b"\xef\xbb\xbf")
    _, bob_rows = _parse_csv(bob_idx.content)
    assert [r["round_id"] for r in bob_rows] == [rid2]
    assert rid1.encode() not in bob_idx.content
    assert browser.get(f"/api/v1/training/ict/rounds/{rid1}/artifacts/index.csv").json()["code"] == 404

    # 6) alice(u_1) 在另一客户端登录下载 R1 的 index.csv：只能看到 R1
    alice_client = env["make_client"]()
    _login(alice_client, "alice_idx")
    a_idx = alice_client.get(f"/api/v1/training/ict/rounds/{rid1}/artifacts/index.csv")
    assert a_idx.status_code == 200
    assert a_idx.headers["content-disposition"] == 'attachment; filename="index.csv"'
    assert a_idx.headers["x-content-type-options"] == "nosniff"
    assert a_idx.content.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in a_idx.content and a_idx.content.endswith(b"\n")
    fields_a, a_rows = _parse_csv(a_idx.content)
    assert fields_a == shared_fields
    assert [r["round_id"] for r in a_rows] == [rid1]
    assert rid2.encode() not in a_idx.content
    assert alice_client.get(f"/api/v1/training/ict/rounds/{rid2}/artifacts/index.csv").json()["code"] == 404

    # 7) 管理员可见全部行（原文件零拷贝返回）
    admin_client = env["make_client"]()
    admin_headers = {"X-Admin-Token": create_token("admin")}
    adm_idx = admin_client.get(
        f"/api/v1/training/ict/rounds/{rid1}/artifacts/index.csv", headers=admin_headers
    )
    assert adm_idx.status_code == 200
    assert adm_idx.content == raw_shared
    _, adm_rows = _parse_csv(adm_idx.content)
    assert {r["round_id"] for r in adm_rows} == {rid1, rid2}


def test_training_migration_isolates_other_visitors_and_rolls_back(env, monkeypatch):
    from app.services.user_account_service import get_user_account_service

    c1 = env["make_client"]()
    c2 = env["make_client"]()
    cid1_rcc = _create_conv(c1)
    cid1_ict = _create_conv(c1)
    cid2_rcc = _create_conv(c2)
    cid2_ict = _create_conv(c2)
    v1 = _visitor_id(c1)
    v2 = _visitor_id(c2)
    llm = FakeRccLLM()
    monkeypatch.setattr(
        "app.services.rcc_training_service.RccTrainingService._invoke_llm",
        lambda self, kind, sys_p, usr_p: llm(kind, sys_p, usr_p),
    )
    rcc_svc = RccTrainingService(data_root=str(env["rcc_root"]), llm_caller=llm)
    ict_svc = IctTrainingService()

    rcc1 = rcc_svc.start(conversation_id=cid1_rcc, owner_key=v1)["round_id"]
    rcc2 = rcc_svc.start(conversation_id=cid2_rcc, owner_key=v2)["round_id"]
    ict1 = ict_svc.start(cid1_ict, v1, mode="single", question_id="T01")["round"]["round_id"]
    ict2 = ict_svc.start(cid2_ict, v2, mode="single", question_id="T01")["round"]["round_id"]

    # 模拟最后一张表迁移失败，验证 RccRound 和 IctRound 一起回滚
    account_svc = get_user_account_service()
    orig_reassign = account_svc._reassign

    def fail_ict(session, model, old_key, new_key):
        if model is IctRound:
            raise RuntimeError("boom on ict_rounds")
        return orig_reassign(session, model, old_key, new_key)

    monkeypatch.setattr(account_svc, "_reassign", fail_ict)
    failed = c1.post("/api/v1/user/register", json={"username": "rb_user", "password": "password123"})
    assert failed.status_code == 500 or failed.json()["code"] == 500
    with DatabaseManager.get_owned_session() as session:
        assert session.scalar(select(RccRound.owner_key).where(RccRound.round_id == rcc1)) == v1
        assert session.scalar(select(IctRound.owner_key).where(IctRound.round_id == ict1)) == v1

    # 恢复正常后注册：仅迁移 v1，v2 原封不动
    monkeypatch.setattr(account_svc, "_reassign", orig_reassign)
    user_key = _register(c1, "ok_user")["owner_key"]
    with DatabaseManager.get_owned_session() as session:
        assert session.scalar(select(RccRound.owner_key).where(RccRound.round_id == rcc1)) == user_key
        assert session.scalar(select(IctRound.owner_key).where(IctRound.round_id == ict1)) == user_key
        assert session.scalar(select(RccRound.owner_key).where(RccRound.round_id == rcc2)) == v2
        assert session.scalar(select(IctRound.owner_key).where(IctRound.round_id == ict2)) == v2
        assert session.scalar(select(Conversation.owner_key).where(Conversation.conversation_id == cid2_rcc)) == v2
        assert session.scalar(select(Conversation.owner_key).where(Conversation.conversation_id == cid2_ict)) == v2
