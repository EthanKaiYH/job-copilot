"""ICT 只读 API：公开轮次查询、产物白名单下载、归属隔离与管理员可读。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from _ict_fixtures import (  # noqa: F401 - ict_env 是 pytest fixture
    answer_of,
    load_round,
    make_conversation,
    owner_root_for,
    wrong_choice_for,
)
from _ict_fixtures import ict_env as _ict_env

from app.services.ict_training_service import (
    ARTIFACT_NOT_FOUND_MESSAGE,
    NOT_FOUND_MESSAGE,
    READONLY_MESSAGE,
    IctTrainingService,
)

ict_env = _ict_env


@pytest.fixture
def api(ict_env):
    from fastapi.testclient import TestClient

    from app.core.ownership import get_owner_key
    from app.main import app

    state = {"owner": "v_api"}

    def fake_owner() -> str:
        return state["owner"]

    app.dependency_overrides[get_owner_key] = fake_owner
    client = TestClient(app, raise_server_exceptions=False)
    try:
        yield SimpleNamespace(client=client, state=state, root=owner_root_for(ict_env, "v_api"))
    finally:
        app.dependency_overrides.pop(get_owner_key, None)


def _round_url(round_id: str) -> str:
    return f"/api/v1/training/ict/rounds/{round_id}"


def _artifact_url(round_id: str, name: str) -> str:
    return f"/api/v1/training/ict/rounds/{round_id}/artifacts/{name}"


def test_get_round_before_review_hides_answer_and_paths(api, ict_env):
    make_conversation("conv_api", "v_api")
    svc = IctTrainingService()
    r = svc.start("conv_api", "v_api", mode="simulation", directions=["登记与事件"], question_count=1)
    rid = r["round"]["round_id"]
    q = r["round"]["questions"][0]
    svc.answer("conv_api", "v_api", [{"question_id": "T01", "choice": wrong_choice_for(q), "reasoning": "我的错误推理"}])
    owner_root = owner_root_for(ict_env, "v_api")

    resp = api.client.get(_round_url(rid))
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == "success"
    data = body["data"]
    assert data["round_id"] == rid and data["state"] == "answering"
    assert data["review"] is None and data["reviewed"] is False
    assert data["archive"] is None and data["archive_error"] == ""
    assert data["questions"][0]["answer_state"] == "answered"
    raw = resp.text
    assert "正解" not in raw and "explanation" not in raw and "judge_card" not in raw
    assert "answer_text" not in raw and "我的错误推理" not in raw
    assert str(ict_env.data_root) not in raw and owner_root.name not in raw
    assert "v_api" not in raw and "conv_api" not in raw
    # 顶层只暴露公开字段
    assert set(data.keys()) == {
        "round_id", "skill_name", "mode", "state", "parent_round_id", "directions",
        "requested_count", "actual_count", "created_at", "updated_at", "completed_at",
        "questions", "progress", "reviewed", "review", "archive", "archive_error",
    }
    assert "questions_markdown" not in data


def test_get_round_after_review_exposes_review_without_private_fields(api, ict_env):
    make_conversation("conv_api2", "v_api")
    svc = IctTrainingService()
    r = svc.start("conv_api2", "v_api", mode="simulation", directions=["登记与事件"], question_count=1)
    rid = r["round"]["round_id"]
    q = r["round"]["questions"][0]
    svc.answer("conv_api2", "v_api", [{"question_id": "T01", "choice": wrong_choice_for(q), "reasoning": "后来想想是 C"}])
    svc.submit("conv_api2", "v_api")

    resp = api.client.get(_round_url(rid))
    body = resp.json()
    assert body["code"] == "success"
    data = body["data"]
    assert data["state"] == "completed" and data["reviewed"] is True
    assert data["completed_at"]
    review = data["review"]
    assert review["round_id"] == rid
    assert "正解：" in review["review_markdown"] and "后来想想是 C" in review["review_markdown"]
    item = review["questions"][0]
    assert item["status"] == "incorrect" and item["correct_option"] == answer_of("T01")
    assert review["summary"]["incorrect"] == 1
    assert data["archive"]["status"] == "success"
    assert data["archive"]["artifacts"][0]["url"] == _artifact_url(rid, "score.md")
    raw = resp.text
    for forbidden in (
        '"private"', '"question_set_json"', '"answers_json"', '"review_json"',
        '"archive_json"', '"data_root"', '"owner_key"', '"owner_hash"', '"active_key"',
        '"archive_payload"',
    ):
        assert forbidden not in raw, forbidden
    assert str(ict_env.data_root) not in raw
    assert owner_root_for(ict_env, "v_api").name not in raw
    assert "v_api" not in raw


def test_get_round_not_found_and_other_owner_share_same_404_message(api):
    make_conversation("conv_api3", "v_api")
    svc = IctTrainingService()
    rid = svc.start("conv_api3", "v_api", mode="single", question_id="T01")["round"]["round_id"]

    ok_resp = api.client.get(_round_url(rid)).json()
    assert ok_resp["code"] == "success"

    api.state["owner"] = "v_intruder"
    other = api.client.get(_round_url(rid)).json()
    missing = api.client.get(_round_url("20990101-000000-deadbeef")).json()
    malformed = api.client.get(_round_url("not-a-round")).json()
    assert other == missing == malformed
    assert other["code"] == 404 and other["message"] == NOT_FOUND_MESSAGE
    assert other["data"] == {}

    # 管理员（*）可读任意访客轮次
    api.state["owner"] = "*"
    admin = api.client.get(_round_url(rid)).json()
    assert admin["code"] == "success" and admin["data"]["round_id"] == rid


def test_artifact_download_whitelist_and_archive_guard(api, ict_env):
    make_conversation("conv_art", "v_api")
    svc = IctTrainingService()
    r = svc.start("conv_art", "v_api", mode="simulation", directions=["登记与事件"], question_count=1)
    rid = r["round"]["round_id"]

    # 未归档时下载产物：404 统一文案（HTTP 200，业务 code=404）
    before = api.client.get(_artifact_url(rid, "score.md"))
    assert before.status_code == 200
    body = before.json()
    assert body["code"] == 404 and body["message"] == ARTIFACT_NOT_FOUND_MESSAGE

    svc.submit("conv_art", "v_api")
    owner_root = owner_root_for(ict_env, "v_api")
    score_path = owner_root / "rounds" / rid / "score.md"
    index_path = owner_root / "index.csv"

    score = api.client.get(_artifact_url(rid, "score.md"))
    assert score.status_code == 200
    assert score.headers["content-type"].startswith("application/octet-stream")
    assert score.headers["x-content-type-options"] == "nosniff"
    disposition = score.headers["content-disposition"]
    assert "attachment" in disposition and "score.md" in disposition
    text = score.content.decode("utf-8")
    assert text == score_path.read_text(encoding="utf-8")
    assert "# 二面模拟复盘" in text and "## 逐题复盘" in text

    index = api.client.get(_artifact_url(rid, "index.csv"))
    assert index.status_code == 200
    assert "attachment" in index.headers["content-disposition"] and "index.csv" in index.headers["content-disposition"]
    assert index.content == index_path.read_bytes()
    assert rid.encode() in index.content

    # 白名单之外的文件名（含脚本临时 payload 命名、目录穿越样式、编码斜杠与大小写变体）
    # 一律返回统一业务 404 JSON 信封（不再在路由层漏出非业务 404）
    for name in (
        "archive_payload_deadbeef.json",
        "round.json",
        "SCORE.MD",
        "score.txt",
        "notes.md",
        "..%2F..%2Findex.csv",
        "rounds/nested/score.md",
        ".code-tracing.lock",
        "score.md.bak",
    ):
        resp = api.client.get(_artifact_url(rid, name))
        assert resp.status_code == 200, name
        payload = resp.json()
        assert payload["code"] == 404 and payload["message"] == ARTIFACT_NOT_FOUND_MESSAGE, name
    # 非法 round_id / 不存在的 round_id 同样统一 404
    for round_id in ("bad-id", "20990101-000000-deadbeef", "not-a-round"):
        resp = api.client.get(_artifact_url(round_id, "score.md"))
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["code"] == 404 and payload["message"] == ARTIFACT_NOT_FOUND_MESSAGE

    # 其他访客：不暴露存在性，与不存在同句
    api.state["owner"] = "v_intruder"
    for name in ("score.md", "index.csv"):
        denied = api.client.get(_artifact_url(rid, name)).json()
        missing = api.client.get(_artifact_url("20990101-000000-deadbeef", name)).json()
        assert denied == missing == {"code": 404, "message": ARTIFACT_NOT_FOUND_MESSAGE, "data": {}}
    # 管理员可下载
    api.state["owner"] = "*"
    admin_score = api.client.get(_artifact_url(rid, "score.md"))
    assert admin_score.status_code == 200 and admin_score.content == score_path.read_bytes()

    # 数据库记录的数据根被篡改成越界路径后，产物下载一律 404
    from _ict_fixtures import update_round_row

    update_round_row(rid, data_root=str(ict_env.tmp_path / "evil_root"))
    api.state["owner"] = "v_api"
    tampered = api.client.get(_artifact_url(rid, "score.md"))
    assert tampered.status_code == 200
    body = tampered.json()
    assert body["code"] == 404 and body["message"] == ARTIFACT_NOT_FOUND_MESSAGE


def test_demo_conversation_readonly_for_visitor_and_admin_round_stored_as_admin(api, ict_env):
    make_conversation("conv_demo_api", "demo")
    svc = IctTrainingService()
    # 访客在演示会话里写入被拒（只读）
    with pytest.raises(PermissionError, match=READONLY_MESSAGE):
        svc.start("conv_demo_api", "v_visitor")
    # 管理员可在演示会话里训练，落库归属为 admin
    r = svc.start("conv_demo_api", "*", mode="single", question_id="T01")
    rid = r["round"]["round_id"]
    row = load_round(rid)
    assert row.owner_key == "admin" and row.owner_key != "*"
    assert row.owner_hash != "admin"
    # 管理员读取成功
    api.state["owner"] = "*"
    body = api.client.get(_round_url(rid)).json()
    assert body["code"] == "success" and body["data"]["round_id"] == rid
    # 访客既读不到 admin 轮次，也下载不到产物
    api.state["owner"] = "v_visitor"
    denied = api.client.get(_round_url(rid)).json()
    assert denied["code"] == 404 and denied["message"] == NOT_FOUND_MESSAGE
    denied_art = api.client.get(_artifact_url(rid, "score.md")).json()
    assert denied_art["code"] == 404 and denied_art["message"] == ARTIFACT_NOT_FOUND_MESSAGE
    # 数据落在 admin 的哈希目录，而不是字面 admin 目录
    assert (ict_env.data_root / "admin").exists() is False


def test_public_round_view_is_json_serializable_and_has_no_owner_hash(api, ict_env):
    make_conversation("conv_json", "v_api")
    svc = IctTrainingService()
    rid = svc.start("conv_json", "v_api", mode="single", question_id="T05")["round"]["round_id"]
    resp = api.client.get(_round_url(rid))
    data = resp.json()["data"]
    json.dumps(data, ensure_ascii=False)
    assert "owner_hash" not in resp.text and "owner_key" not in resp.text
    assert "T05" in resp.text and "重试与恢复" in data["questions"][0]["direction"]