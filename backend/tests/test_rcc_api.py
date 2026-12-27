"""RCC 只读 GET API 测试：状态、下载、404 文案统一、越权与未 reveal 隔离。"""

from __future__ import annotations

import json

import pytest

from rcc_test_utils import RccTestEnv, make_service
from app.repositories.conversation_repository import ConversationRepository


@pytest.fixture()
def env(tmp_path):
    e = RccTestEnv(tmp_path)
    e.install()
    try:
        yield e
    finally:
        e.close()


NOT_FOUND = "训练记录不存在"


def _client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app, raise_server_exceptions=False)


def _create_conversation(client, title="RCC") -> str:
    body = client.post("/api/v1/conversation/create", json={"title": title, "mode": "agent"}).json()
    assert body["code"] == "success", body
    return body["data"]["conversation_id"]


def _owner_of(env: RccTestEnv, cid: str) -> str:
    session = env.factory()
    try:
        row = ConversationRepository().get_by_conversation_id(session, cid)
        return row.owner_key
    finally:
        session.close()


def _set_owner(env: RccTestEnv, cid: str, owner: str) -> None:
    session = env.factory()
    try:
        row = ConversationRepository().get_by_conversation_id(session, cid)
        row.owner_key = owner
        session.commit()
    finally:
        session.close()


def _admin_client():
    from app.core.security import create_token

    client = _client()
    client.headers.update({"X-Admin-Token": create_token("tester")})
    return client


def _status(client, rid: str) -> dict:
    return client.get(f"/api/v1/training/rcc/rounds/{rid}").json()


def _download(client, rid: str, artifact: str):
    return client.get(f"/api/v1/training/rcc/rounds/{rid}/artifacts/{artifact}")


def _complete_until_review(svc, env, rid, cid, owner):
    svc.message(round_id=rid, conversation_id=cid, owner_key=owner, text="取消规则是什么？")
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key=owner)
    svc.message(round_id=rid, conversation_id=cid, owner_key=owner, text="需求复述")
    svc.freeze(round_id=rid, conversation_id=cid, owner_key=owner, confirmed=True, time_tier="60min")
    svc.review(round_id=rid, conversation_id=cid, owner_key=owner)


def test_api_status_and_artifact_visibility(env):
    visitor_a = _client()
    visitor_b = _client()
    admin = _admin_client()
    cid = _create_conversation(visitor_a)
    owner = _owner_of(env, cid)
    assert owner.startswith("v_")
    svc, llm = make_service(env)
    started = svc.start(conversation_id=cid, owner_key=owner)
    rid = started["round_id"]

    # 本人 GET 状态：只返回公开字段，不含绝对路径/隐藏卡/domain/未产生产物
    body = _status(visitor_a, rid)
    assert body["code"] == "success", body
    data = body["data"]
    assert data["round_id"] == rid and data["state"] == "clarifying"
    assert data["card_revealed"] is False
    assert "domain" not in data
    assert data["score"] is None and data["score_display"] == ""
    assert "card.md" not in data["artifacts"] and "score.md" not in data["artifacts"]
    assert "transcript.md" not in data["artifacts"]
    raw = json.dumps(body, ensure_ascii=False)
    assert str(env.data_root) not in raw and "card.md" not in raw
    assert llm.card["domain"] not in raw
    assert llm.card["ambiguities"][0]["answer"] not in raw
    assert llm.card["acceptance"] not in raw

    # 另一访客 / 不存在：同 code 同文案
    other = _status(visitor_b, rid)
    missing = _status(visitor_b, "rcc_not_exist_123")
    assert other["code"] == 404 and other["message"] == NOT_FOUND
    assert missing["code"] == 404 and missing["message"] == NOT_FOUND
    assert other["code"] == missing["code"] and other["message"] == missing["message"]

    # card 未 reveal 前 404（本人也不行）；非法 artifact/穿越同 404
    for client in (visitor_a, visitor_b, admin):
        card_resp = _download(client, rid, "card.md")
        assert card_resp.json()["code"] == 404 and card_resp.json()["message"] == NOT_FOUND
    for bad in (
        "..%2Fcard.md",
        "..%2F..%2Findex.csv",
        "scripts%2Fvalidate_handoff.py",
        "references%2Finterview-simulator.md",
        "foo.txt",
    ):
        resp = _download(visitor_a, rid, bad)
        assert resp.json()["code"] == 404 and resp.json()["message"] == NOT_FOUND, bad
    # 非法 round_id
    bad_round = visitor_a.get("/api/v1/training/rcc/rounds/..%2Fbad").json()
    assert bad_round["code"] == 404 and bad_round["message"] == NOT_FOUND

    # transcript 仅本人可读；他人 / 管理员 404
    t_owner = _download(visitor_a, rid, "transcript.md")
    assert t_owner.status_code == 200
    assert t_owner.headers["content-type"].startswith("text/markdown")
    assert "attachment" in t_owner.headers["content-disposition"]
    assert t_owner.headers["x-content-type-options"] == "nosniff"
    assert llm.card["opening"] in t_owner.text
    for client in (visitor_b, admin):
        resp = _download(client, rid, "transcript.md")
        assert resp.json()["code"] == 404 and resp.json()["message"] == NOT_FOUND

    # 尚未生成 handoff 时下载 404
    assert _download(visitor_a, rid, "handoff.md").json()["code"] == 404

    # 推进到 handoff_draft + freeze（未复盘）：handoff 可读，card 仍 404，score 不暴露
    svc.message(round_id=rid, conversation_id=cid, owner_key=owner, text="取消规则是什么？")
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key=owner)
    svc.message(round_id=rid, conversation_id=cid, owner_key=owner, text="需求复述")
    svc.freeze(round_id=rid, conversation_id=cid, owner_key=owner, confirmed=True, time_tier="60min")
    pre = _status(visitor_a, rid)["data"]
    assert pre["state"] == "handoff_frozen"
    assert pre["card_revealed"] is False
    assert pre["score"] is None and pre["score_display"] == ""
    assert "handoff.md" in pre["artifacts"]
    assert "card.md" not in pre["artifacts"] and "score.md" not in pre["artifacts"]
    assert llm.card["domain"] not in json.dumps(_status(visitor_a, rid), ensure_ascii=False)
    handoff = _download(visitor_a, rid, "handoff.md")
    assert handoff.status_code == 200
    assert "attachment" in handoff.headers["content-disposition"]
    assert handoff.headers["x-content-type-options"] == "nosniff"
    assert "## 已确认事实" in handoff.text
    assert _download(visitor_a, rid, "card.md").json()["code"] == 404
    assert _download(visitor_a, rid, "score.md").json()["code"] == 404
    # 管理员可读公开 handoff，但仍不能读 transcript
    assert _download(admin, rid, "handoff.md").status_code == 200
    assert _download(admin, rid, "transcript.md").json()["code"] == 404
    # 他人无法下载 handoff
    assert _download(visitor_b, rid, "handoff.md").json()["code"] == 404

    # 正式复盘后：reveal card、score 可读，handoff 保持
    review = svc.review(round_id=rid, conversation_id=cid, owner_key=owner)
    post = _status(visitor_a, rid)["data"]
    assert post["state"] == "awaiting_mvp"
    assert post["card_revealed"] is True
    assert post["domain"] == llm.card["domain"]
    assert post["score"] == review["score"]
    assert post["score_display"] == review["score_display"]
    assert "card.md" in post["artifacts"] and "score.md" in post["artifacts"]
    card = _download(visitor_a, rid, "card.md")
    assert card.status_code == 200 and "attachment" in card.headers["content-disposition"]
    assert card.text.startswith("status: revealed\n")
    score = _download(visitor_a, rid, "score.md")
    assert score.status_code == 200 and "开发表现：skipped" in score.text
    # 其他访客仍全部 404（含 card / score）
    for name in ("card.md", "score.md", "handoff.md"):
        resp = _download(visitor_b, rid, name)
        assert resp.json()["code"] == 404 and resp.json()["message"] == NOT_FOUND
    # 管理员可读公开产物（含已 reveal 的 card），但 transcript 仍 404
    assert _download(admin, rid, "card.md").status_code == 200
    assert _download(admin, rid, "transcript.md").json()["code"] == 404
    # 状态响应从不泄露绝对路径或隐藏卡原文
    post_raw = json.dumps(_status(admin, rid), ensure_ascii=False)
    assert str(env.data_root) not in post_raw
    assert "transcript.md" not in post_raw


def test_api_demo_readonly_and_admin_owned_round(env):
    visitor = _client()
    admin = _admin_client()

    # demo 会话：访客无权写入；管理员写入后落库 owner=admin，访客 GET 404
    demo_cid = _create_conversation(visitor, "demo")
    _set_owner(env, demo_cid, "demo")
    svc, _ = make_service(env)
    with pytest.raises(PermissionError):
        svc.start(conversation_id=demo_cid, owner_key="v_guest")
    admin_started = svc.start(conversation_id=demo_cid, owner_key="*")
    rid_admin = admin_started["round_id"]
    assert env.round_row(rid_admin).owner_key == "admin"
    assert "*" not in env.round_row(rid_admin).owner_key
    assert _status(visitor, rid_admin)["code"] == 404
    assert _status(admin, rid_admin)["code"] == "success"
    # 管理员对本人（admin 落库）轮次可读 transcript
    assert _download(admin, rid_admin, "transcript.md").status_code == 200

    # 管理员自建会话：owner=admin，正常走 API
    own_cid = _create_conversation(admin, "admin-own")
    own_owner = _owner_of(env, own_cid)
    assert own_owner == "admin"
    started = svc.start(conversation_id=own_cid, owner_key="*")
    rid = started["round_id"]
    body = _status(admin, rid)
    assert body["code"] == "success" and body["data"]["round_id"] == rid
    assert _status(visitor, rid)["code"] == 404

    # 状态与下载接口均为只读：POST 不改变任何状态（404/405 都行）
    before = env.round_row(rid).state
    resp = visitor.post(f"/api/v1/training/rcc/rounds/{rid}", json={"state": "mvp_written"})
    assert resp.status_code in (404, 405)
    assert env.round_row(rid).state == before


def test_api_artifact_headers_and_media_types(env):
    visitor = _client()
    cid = _create_conversation(visitor)
    owner = _owner_of(env, cid)
    svc, _ = make_service(env)
    started = svc.start(conversation_id=cid, owner_key=owner)
    rid = started["round_id"]
    # 推进到冻结
    svc.message(round_id=rid, conversation_id=cid, owner_key=owner, text="问题")
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key=owner)
    svc.message(round_id=rid, conversation_id=cid, owner_key=owner, text="复述")
    svc.freeze(round_id=rid, conversation_id=cid, owner_key=owner, confirmed=True, time_tier="30min")
    rdir_handoff_json = _download(visitor, rid, "handoff.json")
    assert rdir_handoff_json.status_code == 200
    assert rdir_handoff_json.headers["content-type"].startswith("application/json")
    assert "application/json" in rdir_handoff_json.headers["content-type"]
    assert rdir_handoff_json.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in rdir_handoff_json.headers["content-disposition"]
    assert json.loads(rdir_handoff_json.text)["round_id"] == rid
    delivery = _download(visitor, rid, "delivery-review.md")
    assert delivery.status_code == 200 and "开发前确认决策" in delivery.text
    # transcripts 里不包含隐藏卡内部字段
    transcript = _download(visitor, rid, "transcript.md").text
    assert "acceptance" not in transcript and "answer_boundaries" not in transcript