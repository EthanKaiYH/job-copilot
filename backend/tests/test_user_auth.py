"""注册用户账号体系测试。

覆盖：
- 注册（成功 / 重名 / 非法用户名 / 短密码）
- 登录（成功 / 密码错 / 用户不存在同话术 / 空凭据）
- /user/me 的 guest↔user 判定，含"账号已被删但 token 未过期"
- 三套令牌互不串通（管理员 / 访客 / 用户）
- 登录时匿名数据迁移：归属改写、跨访客不越权、退出后不回流
- 用户之间的会话隔离

运行：cd backend && python -m pytest tests/test_user_auth.py -q
"""

# secret-scan: allow —— 本文件出现的口令（password123 等）全是测试夹具，
# 不指向任何真实账号或服务；夹具用真口令反而更容易被误当成线上凭据。

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import scoped_session, sessionmaker

from app.core import security
from app.core.config import settings
from app.core.ownership import USER_COOKIE_NAME, VISITOR_COOKIE_NAME
from app.core.security import (
    create_token,
    create_user_token,
    create_visitor_token,
    decode_token,
    decode_user,
    decode_visitor,
)
from app.repositories import Base, Conversation, DatabaseManager, UserRepository

_TEST_DB_URL = "sqlite:///file:user_auth_test?mode=memory&cache=shared&uri=true"


@pytest.fixture(scope="module")
def sqlite_engine():
    # 先导入 app.main 让全部仓储模型注册进 Base.metadata，再建表
    import app.main  # noqa: F401
    engine = create_engine(_TEST_DB_URL, future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def _patch_db(sqlite_engine):
    factory = scoped_session(
        sessionmaker(bind=sqlite_engine, autoflush=False, autocommit=False, expire_on_commit=False)
    )

    @classmethod
    def _test_get_session(cls):
        return factory()

    @classmethod
    def _test_ensure_tables(cls):
        pass

    @classmethod
    def _test_remove_session(cls):
        factory.remove()

    original = tuple(DatabaseManager.__dict__[key] for key in ("get_session", "ensure_tables", "remove_session"))
    DatabaseManager.get_session = _test_get_session
    DatabaseManager.ensure_tables = _test_ensure_tables
    DatabaseManager.remove_session = _test_remove_session
    yield
    factory.remove()
    (
        DatabaseManager.get_session,
        DatabaseManager.ensure_tables,
        DatabaseManager.remove_session,
    ) = original


@pytest.fixture(autouse=True)
def _clear_db(sqlite_engine, _patch_db):
    with sqlite_engine.connect() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
        conn.commit()
    yield


@pytest.fixture(autouse=True)
def _fixed_secret(monkeypatch):
    """统一测试密钥，避免 fallback 随机密钥导致用例间 token 不互通。"""
    monkeypatch.setattr(security, "_fallback_secret", "test-secret")
    monkeypatch.setattr(settings, "auth_secret", "")
    yield


@pytest.fixture()
def make_client(_patch_db):
    """独立 cookie jar 的客户端：用来模拟"另一台浏览器"。"""
    from app.main import app

    created: list[TestClient] = []

    def _make() -> TestClient:
        client = TestClient(app, raise_server_exceptions=False)
        created.append(client)
        return client

    yield _make
    for client in created:
        client.close()


@pytest.fixture()
def client(make_client):
    return make_client()


CREDS = {"username": "alice", "password": "password123"}


def _register(client: TestClient, **overrides) -> dict:
    payload = {**CREDS, **overrides}
    return client.post("/api/v1/user/register", json=payload).json()


def _login(client: TestClient, **overrides) -> dict:
    payload = {**CREDS, **overrides}
    return client.post("/api/v1/user/login", json=payload).json()


def _visitor_id_of(client: TestClient) -> str:
    return decode_visitor(client.cookies.get(VISITOR_COOKIE_NAME)) or ""


def _conversations_of(owner_key: str) -> list[Conversation]:
    session = DatabaseManager.get_session()
    try:
        stmt = select(Conversation).where(Conversation.owner_key == owner_key)
        return list(session.execute(stmt).scalars())
    finally:
        DatabaseManager.remove_session()


# ---------------------------------------------------------------------------
# 1. 注册
# ---------------------------------------------------------------------------

def test_register_creates_user_and_sets_cookie(client):
    body = _register(client)
    assert body["code"] == "success"
    assert body["data"]["username"] == "alice"
    assert body["data"]["owner_key"].startswith("u_")
    assert USER_COOKIE_NAME in client.cookies

    session = DatabaseManager.get_session()
    try:
        assert UserRepository().get_by_username(session, "alice") is not None
    finally:
        DatabaseManager.remove_session()


def test_register_cookie_is_httponly(client):
    resp = client.post("/api/v1/user/register", json=CREDS)
    cookies = " | ".join(resp.headers.get_list("set-cookie")).lower()
    assert USER_COOKIE_NAME in cookies
    assert "httponly" in cookies
    assert "samesite=lax" in cookies


def test_register_rejects_duplicate_username(client):
    assert _register(client)["code"] == "success"
    dup = _register(client)
    assert dup["code"] == 409
    assert "已被注册" in dup["message"]


def test_register_duplicate_is_case_insensitive(client):
    """MySQL 默认排序规则不区分大小写、SQLite 区分，代码里必须显式 lower。"""
    assert _register(client)["code"] == "success"
    assert _register(client, username="ALICE")["code"] == 409


@pytest.mark.parametrize(
    "username,password",
    [
        ("ab", "password123"),           # 太短
        ("a" * 33, "password123"),       # 太长
        ("al ice", "password123"),       # 含空格
        ("alice@example.com", "password123"),  # 这一版不支持邮箱形态
        ("alice", "short"),              # 密码太短
        ("alice", "x" * 65),             # 密码太长
    ],
)
def test_register_validates_input(client, username, password):
    body = _register(client, username=username, password=password)
    assert body["code"] == 400


def test_register_stores_nickname(client):
    body = _register(client, nickname="阿丽")
    assert body["code"] == "success"
    assert body["data"]["nickname"] == "阿丽"
    assert body["data"]["display_name"] == "阿丽"


# ---------------------------------------------------------------------------
# 2. 登录
# ---------------------------------------------------------------------------

def test_login_success(client):
    _register(client)
    client.post("/api/v1/user/logout")
    body = _login(client)
    assert body["code"] == "success"
    assert body["data"]["username"] == "alice"


def test_login_wrong_password_and_unknown_user_share_message(client):
    _register(client)
    client.post("/api/v1/user/logout")
    wrong = _login(client, password="wrongpassword")
    ghost = _login(client, username="nobody", password="password123")
    assert wrong["code"] == 401 and ghost["code"] == 401
    # 同话术：否则登录接口就是一份可用的用户名清单
    assert wrong["message"] == ghost["message"]


def test_login_requires_credentials(client):
    assert _login(client, username="", password="")["code"] == 400


def test_logout_clears_user_cookie_and_keeps_visitor(client):
    _register(client)
    visitor_before = _visitor_id_of(client)
    assert client.post("/api/v1/user/logout").json()["code"] == "success"
    assert USER_COOKIE_NAME not in client.cookies
    assert client.get("/api/v1/user/me").json()["data"]["role"] == "guest"
    # 访客身份不能被退出动作换掉
    assert _visitor_id_of(client) == visitor_before


# ---------------------------------------------------------------------------
# 3. /user/me
# ---------------------------------------------------------------------------

def test_me_guest_without_login(client):
    body = client.get("/api/v1/user/me").json()
    assert body["data"]["role"] == "guest"


def test_me_user_after_login(client):
    _register(client)
    body = client.get("/api/v1/user/me").json()
    assert body["data"]["role"] == "user"
    assert body["data"]["username"] == "alice"


def test_me_invalidates_token_when_account_deleted(client):
    _register(client)
    session = DatabaseManager.get_session()
    try:
        session.delete(UserRepository().get_by_username(session, "alice"))
        session.commit()
    finally:
        DatabaseManager.remove_session()

    body = client.get("/api/v1/user/me").json()
    assert body["data"]["role"] == "guest"
    assert body.get("warnings")
    assert USER_COOKIE_NAME not in client.cookies


# ---------------------------------------------------------------------------
# 4. 三套令牌互不串通
# ---------------------------------------------------------------------------

def test_user_token_is_not_valid_as_admin_token():
    assert decode_token(create_user_token(1)) is None


def test_admin_and_visitor_tokens_are_not_valid_as_user_tokens():
    assert decode_user(create_token("admin")) is None
    assert decode_user(create_visitor_token("v_" + "a" * 24)) is None


def test_user_token_is_not_valid_as_visitor_token():
    assert decode_visitor(create_user_token(1)) is None


def test_forged_user_token_rejected():
    import jwt as pyjwt

    forged = pyjwt.encode(
        {"sub": "u_1", "aud": "job-copilot-user", "exp": int(time.time()) + 9999},
        "evil",
        algorithm="HS256",
    )
    assert decode_user(forged) is None


def test_expired_user_token_rejected():
    assert decode_user(create_user_token(1, expire_hours=-1)) is None


def test_admin_token_in_user_cookie_grants_nothing(client):
    """把管理员 token 塞进 jc_user：既不该登录成用户，也不该变成管理员。"""
    client.cookies.set(USER_COOKIE_NAME, create_token("admin"))
    assert client.get("/api/v1/user/me").json()["data"]["role"] == "guest"


def test_visitor_token_in_user_cookie_grants_nothing(client):
    client.cookies.set(USER_COOKIE_NAME, create_visitor_token("v_" + "b" * 24))
    assert client.get("/api/v1/user/me").json()["data"]["role"] == "guest"


# ---------------------------------------------------------------------------
# 5. 登录时匿名数据迁移
# ---------------------------------------------------------------------------

def test_login_migrates_visitor_conversations(client):
    # 先以匿名访客身份建一个会话
    client.post("/api/v1/conversation/create", json={"title": "匿名会话"})
    visitor_id = _visitor_id_of(client)
    assert visitor_id
    assert len(_conversations_of(visitor_id)) == 1

    body = _register(client)
    user_key = body["data"]["owner_key"]

    # 归属已改判给账号，访客键下不再有数据
    assert len(_conversations_of(visitor_id)) == 0
    migrated = _conversations_of(user_key)
    assert len(migrated) == 1
    assert migrated[0].title == "匿名会话"


def test_migration_does_not_touch_other_visitors(client, make_client):
    other = make_client()
    other.post("/api/v1/conversation/create", json={"title": "别人的会话"})
    other_visitor = _visitor_id_of(other)
    assert other_visitor and other_visitor != _visitor_id_of(client)

    client.post("/api/v1/conversation/create", json={"title": "我的会话"})
    _register(client)

    # 另一台浏览器的数据一行都不能动
    assert len(_conversations_of(other_visitor)) == 1
    assert _conversations_of(other_visitor)[0].title == "别人的会话"


def test_login_migrates_agent_runs_and_usage(client):
    """agent_runs / llm_usage 的 owner_key 也要跟着搬。

    只搬 conversations 的后果分别是"会话打得开、进行中的那轮追加指令 404"
    和"注册个新号就能重置当天配额"。
    """
    from app.repositories import AgentRun, LlmUsage

    # 先发一次请求：访客 cookie 是中间件在响应阶段签发的，不先走一次拿不到
    client.get("/api/v1/user/me")
    visitor_id = _visitor_id_of(client)
    assert visitor_id
    session = DatabaseManager.get_session()
    try:
        from datetime import datetime

        now = datetime.now()
        session.add(
            AgentRun(
                run_id="run_1",
                conversation_id="conv_1",
                owner_key=visitor_id,
                status="running",
                created_at=now,
                updated_at=now,
            )
        )
        session.add(LlmUsage(owner_key=visitor_id, created_at=now, model="qwen3.8-flash"))
        session.commit()
    finally:
        DatabaseManager.remove_session()

    user_key = _register(client)["data"]["owner_key"]

    session = DatabaseManager.get_session()
    try:
        for model in (AgentRun, LlmUsage):
            stmt = select(model).where(model.owner_key == user_key)
            assert len(list(session.execute(stmt).scalars())) == 1
            assert not list(
                session.execute(select(model).where(model.owner_key == visitor_id)).scalars()
            )
    finally:
        DatabaseManager.remove_session()


def test_migrated_conversation_survives_logout(client):
    """退出登录不会把已迁移的数据交回匿名身份。"""
    client.post("/api/v1/conversation/create", json={"title": "登录前的会话"})
    user_key = _register(client)["data"]["owner_key"]
    assert len(_conversations_of(user_key)) == 1

    client.post("/api/v1/user/logout")
    assert client.get("/api/v1/conversation/list").json()["data"]["conversations"] == []
    assert len(_conversations_of(user_key)) == 1


# ---------------------------------------------------------------------------
# 6. 用户之间的隔离
# ---------------------------------------------------------------------------

def test_users_cannot_see_each_others_conversations(client, make_client):
    _register(client, username="alice")
    client.post("/api/v1/conversation/create", json={"title": "alice 的会话"})

    bob = make_client()
    _register(bob, username="bob")

    alice_items = client.get("/api/v1/conversation/list").json()["data"]["conversations"]
    bob_items = bob.get("/api/v1/conversation/list").json()["data"]["conversations"]
    assert [item["title"] for item in alice_items] == ["alice 的会话"]
    assert bob_items == []


def test_user_can_read_own_conversation_detail(client):
    _register(client)
    created = client.post("/api/v1/conversation/create", json={"title": "我的"}).json()
    conversation_id = created["data"]["conversation_id"]

    detail = client.get(
        "/api/v1/conversation/detail", params={"conversation_id": conversation_id}
    ).json()
    assert detail["code"] == "success"


def test_other_user_gets_same_error_as_nonexistent(client, make_client):
    """越权与不存在必须同文案同 code，否则错误信息本身就是存在性探测。"""
    _register(client)
    created = client.post("/api/v1/conversation/create", json={"title": "我的"}).json()
    conversation_id = created["data"]["conversation_id"]

    other = make_client()
    _register(other, username="mallory")

    forbidden = other.get(
        "/api/v1/conversation/detail", params={"conversation_id": conversation_id}
    ).json()
    missing = other.get(
        "/api/v1/conversation/detail", params={"conversation_id": "conv_does_not_exist"}
    ).json()
    assert forbidden["code"] == missing["code"]
    assert forbidden["message"] == missing["message"]


# ---------------------------------------------------------------------------
# 7. 与管理员体系互不影响
# ---------------------------------------------------------------------------

def test_admin_login_still_works_alongside_user_login(client, make_client):
    from app.repositories import AdminUserRepository
    from app.core.security import hash_password

    session = DatabaseManager.get_session()
    try:
        AdminUserRepository().create(session, "admin", hash_password("adminpass123"))
        session.commit()
    finally:
        DatabaseManager.remove_session()

    # 同一客户端：注册用户 + 管理员登录并存，两个身份互不干扰
    _register(client)
    admin = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "adminpass123"}
    ).json()
    assert admin["code"] == "success"

    assert client.get("/api/v1/auth/me").json()["data"]["role"] == "user"  # 头里没带 token
    assert (
        client.get("/api/v1/auth/me", headers={"X-Admin-Token": admin["data"]["token"]})
        .json()["data"]["role"]
        == "admin"
    )
    assert client.get("/api/v1/user/me").json()["data"]["role"] == "user"


def _create(client):
    return client.post("/api/v1/conversation/create", json={}).json()["data"]["conversation_id"]


def test_revocation_is_per_device_and_checks_business_routes(client, make_client):
    _register(client)
    cid = _create(client)
    other = make_client()
    assert _login(other)["code"] == "success"
    assert other.cookies[USER_COOKIE_NAME] != client.cookies[USER_COOKIE_NAME]
    old = client.cookies[USER_COOKIE_NAME]
    client.post("/api/v1/user/logout")
    replay = make_client()
    replay.cookies.set(USER_COOKIE_NAME, old)
    assert replay.get("/api/v1/conversation/list").status_code == 401
    assert other.get("/api/v1/conversation/detail", params={"conversation_id": cid}).json()["code"] == "success"
    with DatabaseManager.get_owned_session() as session, session.begin():
        session.delete(UserRepository().get_by_username(session, "alice"))
    assert other.get("/api/v1/conversation/list").status_code == 401


def test_auth_origin_transport_and_utf8_limit(client, monkeypatch):
    assert _register(client, password="密" * 25)["code"] == 400
    bad = client.post("/api/v1/user/register", json=CREDS, headers={"Origin": "https://untrusted.invalid"})
    assert bad.status_code == 403
    monkeypatch.setattr(settings, "env", "prod")
    assert _register(client)["code"] == 403
    response = client.post("https://testserver/api/v1/user/register", json=CREDS)
    assert response.json()["code"] == "success"
    assert all("secure" in value.lower() for value in response.headers.get_list("set-cookie"))


def test_login_ip_bucket_survives_cookie_changes(client, make_client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_login_per_10min", 1)
    client.get("/api/v1/user/me")
    assert _login(client)["code"] == 401
    other = make_client()
    other.get("/api/v1/user/me")
    assert other.post("/api/v1/user/register", json=CREDS).status_code == 429


def test_migration_rolls_back_together(client, monkeypatch):
    from app.services.user_account_service import get_user_account_service
    from app.repositories import EmbeddingUsage

    cid = _create(client)
    visitor = _visitor_id_of(client)
    service = get_user_account_service()
    original = service._reassign

    def fail_last(session, model, old, new):
        if model is EmbeddingUsage:
            raise RuntimeError("simulated transaction failure")
        return original(session, model, old, new)

    monkeypatch.setattr(service, "_reassign", fail_last)
    response = client.post("/api/v1/user/register", json=CREDS)
    assert response.status_code == 500 or response.json()["code"] == 500
    assert USER_COOKIE_NAME not in client.cookies
    assert [c.conversation_id for c in _conversations_of(visitor)] == [cid]
    with DatabaseManager.get_owned_session() as session:
        assert UserRepository().count(session) == 0


def test_migration_keeps_rag_cache_private_and_moves_metering(client, make_client, monkeypatch):
    from datetime import datetime
    from app.core.deps import get_document_index_service
    from app.core.ownership import request_owner_scope
    from app.repositories import CandidateProfile, EmbeddingUsage

    cid = _create(client)
    visitor = _visitor_id_of(client)
    now = datetime.now()
    with DatabaseManager.get_owned_session() as session, session.begin():
        session.add(EmbeddingUsage(owner_key=visitor, model="stub", created_at=now))
        session.add(CandidateProfile(profile_id="p1", owner_key=visitor, conversation_id=cid,
                                     created_at=now, updated_at=now, data_json="{}"))
    index = get_document_index_service()
    marker = {"texts": ["private"]}
    index._bm25_indexes.put(cid, marker)
    monkeypatch.setattr(index, "_load_conversation_db", lambda key: object())
    monkeypatch.setattr(index, "_supplement_with_builtin_knowledge", lambda docs, query: docs)
    accesses = []

    def retrieve(db, key, query, limit):
        accesses.append(index._get_or_build_bm25_index(key))
        return []

    monkeypatch.setattr(index, "_hybrid_retrieve", retrieve)
    monkeypatch.setattr(index, "_load_public_retriever", lambda: None)
    alice = _register(client)["data"]["owner_key"]
    bob = _register(make_client(), username="bob")["data"]["owner_key"]
    try:
        with request_owner_scope(alice):
            index.get_context(cid, "sample")
        for owner in (bob, visitor, ""):
            with request_owner_scope(owner), pytest.raises(ValueError, match="会话不存在"):
                index.get_context_with_details(cid, "sample")
        assert accesses == [marker]
    finally:
        index._bm25_indexes.invalidate(cid)
    with DatabaseManager.get_owned_session() as session:
        for model in (CandidateProfile, EmbeddingUsage):
            assert session.scalar(select(model.owner_key)) == alice


def test_run_after_login_and_cross_owner_controls(client, make_client):
    from app.core.deps import get_agent_run_service

    cid = _create(client)
    service = get_agent_run_service()
    rid = service.start_run(cid, _visitor_id_of(client))["run_id"]
    alice = _register(client)["data"]["owner_key"]
    other = make_client()
    bob = _register(other, username="bob")["data"]["owner_key"]
    path = f"/api/v1/conversation/runs/{rid}"
    body = {"client_message_id": "m1", "content": "继续"}
    for suffix in ("/messages", "/abandon"):
        denied = other.post(path + suffix, json=body).json()
        missing = other.post(path.replace(rid, "absent") + suffix, json=body).json()
        assert denied == missing and denied["code"] == 404
    assert service.get_run(rid, alice)["status"] == "running"
    assert client.post(path + "/messages", json=body).json()["data"]["status"] == "accepted"
    with DatabaseManager.get_owned_session() as session, session.begin():
        session.scalar(select(Conversation).where(Conversation.conversation_id == cid)).owner_key = bob
    for suffix in ("/messages", "/abandon"):
        assert client.post(path + suffix, json=body).json()["code"] == 404
    assert service.active_run(cid)["status"] == "running"


def test_html_staging_artifacts_and_images_are_conversation_scoped(client, make_client):
    import json
    from app.core.model_scope import request_conversation_scope
    from app.tools.html_document import HtmlDocumentTool
    from app.core.deps import get_conversation_chat_service

    _register(client)
    other = make_client()
    _register(other, username="bob")
    a, b = _create(client), _create(other)
    tool = HtmlDocumentTool()
    with request_conversation_scope(a):
        tool.invoke({"file_name": "cv", "mode": "start", "html": "alice-private"})
    with request_conversation_scope(b):
        assert "找不到" in tool.invoke({"file_name": "cv", "mode": "finish"})
        b_file = json.loads(tool.invoke({"file_name": "cv", "html": "bob-private", "overwrite": True}))["artifact"]
        with pytest.raises(ValueError, match="图片不存在"):
            get_conversation_chat_service()._resolve_image_path(f"/conversation/image/{a}/a.png")
    with request_conversation_scope(a):
        a_file = json.loads(tool.invoke({"file_name": "cv", "mode": "finish", "overwrite": True}))["artifact"]
    assert a_file["url"] != b_file["url"]
    assert other.get(a_file["url"]).json()["code"] == 404
    assert client.get(b_file["url"]).json()["code"] == 404
    assert "alice-private" in client.get(a_file["url"]).text
    assert "bob-private" in other.get(b_file["url"]).text


def test_ai_slots_follow_account_across_devices(client, make_client):
    from app.core.ownership import request_owner_scope
    from app.services.agent_runtime import ai_slot

    owner = _register(client)["data"]["owner_key"]
    second = make_client()
    assert _login(second)["code"] == "success"
    other = make_client()
    _register(other, username="bob")
    with request_owner_scope(owner), ai_slot(False):
        assert second.post("/api/v1/profile/extract", json={}).status_code == 429
        assert other.post("/api/v1/profile/extract", json={}).status_code == 200
        assert second.get("/api/v1/conversation/list").status_code == 200
    assert second.post("/api/v1/profile/extract", json={}).status_code == 200

def test_visitor_transfer_waits_for_inflight_write_and_releases_afterwards(client, make_client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from app.core.deps import get_conversation_store_service

    client.get("/api/v1/user/me")
    same_browser = make_client()
    same_browser.cookies.update(client.cookies)
    store = get_conversation_store_service()
    original = store.create_conversation
    started, release = Event(), Event()

    def blocked(*args, **kwargs):
        started.set()
        assert release.wait(8)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "create_conversation", blocked)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(_create, client)
        try:
            assert started.wait(3)
            assert _register(same_browser)["code"] == 409
            assert USER_COOKIE_NAME not in same_browser.cookies
        finally:
            release.set()
        cid = pending.result(timeout=5)
    key = _register(same_browser)["data"]["owner_key"]
    assert [row.conversation_id for row in _conversations_of(key)] == [cid]
    assert not client.get("/api/v1/conversation/list").json()["data"]["conversations"]


def test_tool_pool_reserves_capacity_and_context_for_second_account():
    from threading import Event
    from types import SimpleNamespace
    from app.core.ownership import current_owner_key, request_owner_scope
    from app.services.agent_runtime import ToolPool

    pool = ToolPool(3)
    release = Event()

    def hold(args):
        assert release.wait(6)
        return current_owner_key()

    slow = SimpleNamespace(invoke=hold)
    fast = SimpleNamespace(invoke=lambda args: current_owner_key())
    try:
        with request_owner_scope("u_1"):
            first = [pool.submit(slow, {}) for _ in range(2)]
            assert pool.submit(fast, {}) is None
        with request_owner_scope("u_2"):
            assert pool.submit(fast, {}).result(timeout=3) == "u_2"
        release.set()
        assert [future.result(timeout=3) for future in first] == ["u_1", "u_1"]
    finally:
        release.set()
        pool.executor.shutdown(wait=True)
    assert not pool.owners.active
