"""RCC 归属隔离、恢复、索引历史与并发测试。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from rcc_test_utils import RccTestEnv, default_card, get_round_dir, make_service
from app.repositories.rcc_round_repository import (
    RccRoundRepository,
    rcc_owner_hash,
)
from app.services.rcc_training_service import (
    RCC_NOT_FOUND_MESSAGE,
    RccConflictError,
    RccError,
    RccNotFoundError,
    RccStorageError,
    RccTrainingService,
)


@pytest.fixture()
def env(tmp_path):
    e = RccTestEnv(tmp_path)
    e.install()
    try:
        yield e
    finally:
        e.close()


def _draft_round(svc, env, *, owner="v_alice", mode="独立模拟", cid=None, questions=2):
    cid = cid or env.create_conversation(owner)
    rid = svc.start(conversation_id=cid, owner_key=owner, mode=mode)["round_id"]
    for i in range(questions):
        svc.message(round_id=rid, conversation_id=cid, owner_key=owner, text=f"问题{i + 1}")
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key=owner)
    svc.message(round_id=rid, conversation_id=cid, owner_key=owner, text="复述")
    return cid, rid


def test_owner_hash_is_irreversible_and_paths_have_no_raw_owner(env):
    svc, _ = make_service(env)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    row = env.round_row(rid)
    assert row.owner_key == "v_alice"
    assert len(row.owner_hash) == 32
    assert all(ch in "0123456789abcdef" for ch in row.owner_hash)
    for raw in ("v_alice", "admin", "*"):
        assert raw not in row.owner_hash
    owner_dir = env.data_root / row.owner_hash
    assert owner_dir.is_dir()
    assert "v_alice" not in str(row.round_relpath)
    assert row.round_relpath == f"{row.owner_hash}/rounds/{rid}"
    assert row.data_root == str(env.data_root.resolve())
    assert rcc_owner_hash("*") == rcc_owner_hash("admin")
    assert rcc_owner_hash("v_alice") != rcc_owner_hash("u_alice")


def test_demo_conversation_rejects_guest_write_but_admin_owns_admin(env):
    svc, llm = make_service(env)
    demo_cid = env.create_conversation("demo")
    with pytest.raises(PermissionError):
        svc.start(conversation_id=demo_cid, owner_key="v_guest")
    # 演示会话不创建任何轮次
    session = env.factory()
    try:
        assert RccRoundRepository().list_by_owner(session, "demo") == []
        assert RccRoundRepository().list_by_owner(session, "v_guest") == []
    finally:
        session.close()

    # 管理员对 demo 会话可写，但落库必须是 admin，不能是 *
    started = svc.start(conversation_id=demo_cid, owner_key="*")
    row = env.round_row(started["round_id"])
    assert row.owner_key == "admin"
    assert row.owner_key != "*"
    assert "*" not in row.owner_hash
    assert "*" not in row.round_relpath
    assert env.data_root / row.owner_hash in [p for p in env.data_root.iterdir()]

    # 管理员对自己建立的轮次可 status / transcript
    st = svc.status(round_id=started["round_id"], owner_key="*")
    assert st["round_id"] == started["round_id"]
    transcript_path, _ = svc.resolve_artifact(started["round_id"], "*", "transcript.md")
    assert transcript_path.endswith("transcript.md")

    # 管理员自建会话（owner_key=admin）也正常
    admin_cid = env.create_conversation("admin")
    rid2 = svc.start(conversation_id=admin_cid, owner_key="*")["round_id"]
    assert env.round_row(rid2).owner_key == "admin"
    assert env.round_row(rid2).owner_hash == row.owner_hash


def test_cross_owner_access_is_same_not_found(env):
    svc, _ = make_service(env)
    cid, rid = _draft_round(svc, env, owner="v_alice")
    # 另一访客 / 注册用户 / 不存在 round：同一种 404 文案
    errors: list[str] = []
    for viewer in ("v_bob", "u_bob"):
        with pytest.raises(RccNotFoundError) as exc:
            svc.status(round_id=rid, owner_key=viewer)
        errors.append(str(exc.value))
        with pytest.raises(RccNotFoundError) as exc2:
            svc.resume(round_id=rid, owner_key=viewer, conversation_id=env.create_conversation(viewer))
        errors.append(str(exc2.value))
        with pytest.raises(RccNotFoundError):
            svc.get_public_status(rid, viewer)
        with pytest.raises(RccNotFoundError):
            svc.resolve_artifact(rid, viewer, "handoff.md")
        with pytest.raises(RccNotFoundError):
            svc.message(round_id=rid, conversation_id=cid, owner_key=viewer, text="越权")
    with pytest.raises(RccNotFoundError) as exc3:
        svc.get_public_status("rcc_not_exist", "v_bob")
    errors.append(str(exc3.value))
    assert set(errors) == {RCC_NOT_FOUND_MESSAGE}

    # 管理员可读公开状态与公开产物，但不是本人 -> transcript 仍 404
    admin_status = svc.get_public_status(rid, "*")
    assert admin_status["round_id"] == rid
    assert "card.md" not in admin_status["artifacts"]
    handoff_path, _ = svc.resolve_artifact(rid, "*", "handoff.md")
    assert handoff_path.endswith("handoff.md")
    with pytest.raises(RccNotFoundError):
        svc.resolve_artifact(rid, "*", "transcript.md")
    # 本人可读 transcript
    t_path, _ = svc.resolve_artifact(rid, "v_alice", "transcript.md")
    assert Path(t_path).is_file()


def test_resume_into_new_conversation_and_conflicts(env):
    svc, llm = make_service(env)
    cid1 = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid1, owner_key="v_alice")["round_id"]
    svc.message(round_id=rid, conversation_id=cid1, owner_key="v_alice", text="澄清问题")
    cid2 = env.create_conversation("v_alice")
    # 新会话恢复
    resumed = svc.resume(round_id=rid, owner_key="v_alice", conversation_id=cid2)
    assert resumed["state"] == "clarifying"
    assert resumed["idempotent"] is False
    assert env.round_row(rid).conversation_id == cid2
    # 同会话再次 resume 幂等
    resumed2 = svc.resume(round_id=rid, owner_key="v_alice", conversation_id=cid2)
    assert resumed2["idempotent"] is True
    # 原会话已经不再绑定该轮：旧会话发 message 被拒绝
    with pytest.raises(RccConflictError):
        svc.message(round_id=rid, conversation_id=cid1, owner_key="v_alice", text="旧会话")
    # 新会话可继续
    msg = svc.message(round_id=rid, conversation_id=cid2, owner_key="v_alice", text="继续提问")
    assert msg["questions"] == 2

    # 目标会话已有另一个活跃轮次 -> 冲突
    cid3 = env.create_conversation("v_alice")
    rid_other = svc.start(conversation_id=cid3, owner_key="v_alice")["round_id"]
    cid4 = env.create_conversation("v_alice")
    svc.resume(round_id=rid, owner_key="v_alice", conversation_id=cid4)
    with pytest.raises(RccConflictError):
        svc.resume(round_id=rid_other, owner_key="v_alice", conversation_id=cid4)

    # 恢复只对本人有效；别人用 round_id 恢复同文案 404
    with pytest.raises(RccNotFoundError):
        svc.resume(round_id=rid, owner_key="v_mallory", conversation_id=env.create_conversation("v_mallory"))
    # demo 会话只读，不能借 resume 写入
    demo_cid = env.create_conversation("demo")
    with pytest.raises(PermissionError):
        svc.resume(round_id=rid, owner_key="v_guest", conversation_id=demo_cid)


def test_same_conversation_duplicate_start_and_history_preserved(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    rid1 = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    # 活跃中重复 start 被阻止
    with pytest.raises(RccConflictError):
        svc.start(conversation_id=cid, owner_key="v_alice")
    # 完成第一轮至 awaiting_mvp（终态不占活跃位）
    svc.end_clarification(round_id=rid1, conversation_id=cid, owner_key="v_alice")
    svc.message(round_id=rid1, conversation_id=cid, owner_key="v_alice", text="复述")
    svc.freeze(round_id=rid1, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min")
    svc.review(round_id=rid1, conversation_id=cid, owner_key="v_alice")
    index_path = env.data_root / env.round_row(rid1).owner_hash / "index.csv"
    row1_line = index_path.read_text(encoding="utf-8").splitlines()[1]
    handoff1 = (get_round_dir(env, rid1) / "handoff.json").read_bytes()

    # 同会话可以开新一轮
    rid2 = svc.start(conversation_id=cid, owner_key="v_alice", mode="追问特训")["round_id"]
    assert rid2 != rid1
    svc.message(round_id=rid2, conversation_id=cid, owner_key="v_alice", text="新轮提问")
    lines = index_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert lines[1] == row1_line, "历史行必须字节级保持原样"
    assert lines[2].split(",")[0] == rid2 and lines[2].split(",")[5] == "1"
    # 第一轮目录数据不被覆盖
    assert (get_round_dir(env, rid1) / "handoff.json").read_bytes() == handoff1
    # 旧轮仍可按本人查询
    assert svc.status(round_id=rid1, owner_key="v_alice")["state"] == "awaiting_mvp"


def test_sealed_start_recovery_and_invalid_sealed_cleanup(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    owner_hash = rcc_owner_hash("v_alice")
    rid = "rcc_sealed_recover"
    rdir = env.data_root / owner_hash / "rounds" / rid
    rdir.mkdir(parents=True)
    card = default_card()
    (rdir / "card.md").write_text(svc._build_card_md(rid, card, status="sealed"), encoding="utf-8")
    session = env.factory()
    try:
        from datetime import datetime

        RccRoundRepository().create_round(
            session,
            round_id=rid,
            conversation_id=cid,
            owner_key="v_alice",
            owner_hash=owner_hash,
            mode="独立模拟",
            direction="普通业务题",
            domain=card["domain"],
            data_root=str(env.data_root.resolve()),
            round_relpath=f"{owner_hash}/rounds/{rid}",
            now=datetime.now(),
        )
        row = RccRoundRepository().get_by_round_id(session, rid)
        row.card_json = json.dumps(card, ensure_ascii=False)
        session.commit()
    finally:
        session.close()

    # 再次 start 命中 sealed 残行且 card.md 合法 -> 恢复同一轮，不新建
    started = svc.start(conversation_id=cid, owner_key="v_alice")
    assert started["round_id"] == rid
    assert started["state"] == "clarifying"
    assert env.round_row(rid).state == "clarifying"
    with session_scope(env) as s:
        rows = RccRoundRepository().list_by_owner(s, "v_alice")
        assert [r.round_id for r in rows] == [rid]
    assert (rdir / "transcript.md").is_file()

    # 另一会话：sealed 残行但 card.md 不合法/缺失 -> 清理残行并允许新开
    cid2 = env.create_conversation("v_alice")
    rid_bad = "rcc_sealed_bad"
    rdir_bad = env.data_root / owner_hash / "rounds" / rid_bad
    rdir_bad.mkdir(parents=True)
    session = env.factory()
    try:
        from datetime import datetime

        RccRoundRepository().create_round(
            session,
            round_id=rid_bad,
            conversation_id=cid2,
            owner_key="v_alice",
            owner_hash=owner_hash,
            mode="独立模拟",
            direction="普通业务题",
            domain="",
            data_root=str(env.data_root.resolve()),
            round_relpath=f"{owner_hash}/rounds/{rid_bad}",
            now=datetime.now(),
        )
        session.commit()
    finally:
        session.close()
    started2 = svc.start(conversation_id=cid2, owner_key="v_alice")
    assert started2["round_id"] != rid_bad
    assert env.round_row(rid_bad) is None


class session_scope:
    def __init__(self, env: RccTestEnv):
        self.env = env
        self.session = None

    def __enter__(self):
        self.session = self.env.factory()
        return self.session

    def __exit__(self, *args):
        self.session.close()
        return False


def test_index_failure_is_partial_error_not_success(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]

    def fail_update(data_root, owner_hash, round_id, values):
        raise RccStorageError("index 写入失败")

    svc._update_index_row = fail_update
    with pytest.raises(RccError) as excinfo:
        svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="提问")
    assert excinfo.value.failed == ["index_csv"]
    assert "database" in excinfo.value.completed and "transcript" in excinfo.value.completed
    # DB/transcript 已真实写入，但工具层没有伪报成功
    assert env.round_row(rid).questions == 1
    transcript = (get_round_dir(env, rid) / "transcript.md").read_text(encoding="utf-8")
    assert "提问" in transcript


def test_artifact_whitelist_and_traversal_rejected(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    bad_names = [
        "../card.md",
        "..\\card.md",
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        "scripts/validate_handoff.py",
        "references/interview-simulator.md",
        "handoff.md/../card.md",
        "card.md",  # 未 reveal
        "foo.txt",
        "",
        "transcript.md.bak",
    ]
    for name in bad_names:
        with pytest.raises(RccNotFoundError) as exc:
            svc.resolve_artifact(rid, "v_alice", name)
        assert str(exc.value) == RCC_NOT_FOUND_MESSAGE
    with pytest.raises(RccNotFoundError):
        svc.get_public_status("../" + rid, "v_alice")
    with pytest.raises(RccNotFoundError):
        svc.get_public_status("rcc_" + "x" * 100, "v_alice")


def test_new_service_instance_recovers_from_database(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    # 模拟进程重启/刷新：全新 Service 实例（同 data_root / fake llm）
    svc2 = RccTrainingService(data_root=str(env.data_root), llm_caller=llm)
    info = svc2.get_context_round(cid, "v_alice")
    assert info is not None and info["round_id"] == rid and info["state"] == "clarifying"
    res = svc2.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="刷新后继续")
    assert res["questions"] == 1
    assert svc2.get_context_round(cid, "v_alice")["questions"] == 1


def test_concurrent_start_creates_single_round(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    barrier = threading.Barrier(2)
    outcomes: list[dict] = []

    def worker():
        local_svc = RccTrainingService(data_root=str(env.data_root), llm_caller=llm)
        barrier.wait()
        try:
            outcomes.append(local_svc.start(conversation_id=cid, owner_key="v_alice"))
        except Exception as exc:  # noqa: BLE001
            outcomes.append({"error": type(exc).__name__, "message": str(exc)})

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert not any(t.is_alive() for t in threads)
    successes = [o for o in outcomes if "round_id" in o]
    errors = [o for o in outcomes if "error" in o]
    assert len(successes) == 1 and len(errors) == 1
    assert errors[0]["error"] == "RccConflictError"
    with session_scope(env) as s:
        rows = RccRoundRepository().list_by_owner(s, "v_alice")
        assert len(rows) == 1
        assert rows[0].round_id == successes[0]["round_id"]
    assert len(list((env.data_root).rglob("card.md"))) == 1


def test_concurrent_freeze_and_review_are_idempotent(env):
    svc, llm = make_service(env)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="提问")
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="复述")
    rdir = get_round_dir(env, rid)

    def run_parallel(func):
        barrier = threading.Barrier(2)
        out: list[dict] = []

        def worker():
            local_svc = RccTrainingService(data_root=str(env.data_root), llm_caller=llm)
            barrier.wait()
            try:
                out.append(func(local_svc))
            except Exception as exc:  # noqa: BLE001
                out.append({"error": type(exc).__name__, "message": str(exc)})

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not any(t.is_alive() for t in threads)
        return out

    freeze_out = run_parallel(
        lambda s: s.freeze(
            round_id=rid,
            conversation_id=cid,
            owner_key="v_alice",
            confirmed=True,
            time_tier="60min",
        )
    )
    assert all("round_id" in o for o in freeze_out), freeze_out
    assert sum(1 for o in freeze_out if o.get("idempotent")) == 1
    assert env.round_row(rid).state == "handoff_frozen"
    md = (rdir / "handoff.md").read_bytes()
    js = (rdir / "handoff.json").read_bytes()

    review_out = run_parallel(
        lambda s: s.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    )
    assert all("round_id" in o for o in review_out), review_out
    assert {o["state"] for o in review_out} == {"awaiting_mvp"}
    assert env.round_row(rid).state == "awaiting_mvp"
    assert (rdir / "handoff.md").read_bytes() == md
    assert (rdir / "handoff.json").read_bytes() == js
    score_md = (rdir / "score.md").read_text(encoding="utf-8")
    assert score_md.count("# RCC 正式复盘评分") == 1
    delivery = (rdir / "delivery-review.md").read_text(encoding="utf-8")
    assert delivery.count("## 开发后反馈") == 1
    index_text = (env.data_root / env.round_row(rid).owner_hash / "index.csv").read_text(encoding="utf-8")
    assert index_text.count(rid) == 1
    assert index_text.splitlines()[-1].split(",")[7] == str(env.round_row(rid).score)


def test_admin_cannot_start_or_resume_on_foreign_private_conversation(env):
    svc, _ = make_service(env)
    visitor_cid = env.create_conversation("v_alice")
    user_cid = env.create_conversation("u_bob")
    legacy_cid = env.create_conversation("")
    admin_cid = env.create_conversation("admin")

    # 管理员禁止在他人私有会话（v_xxx / u_<id>）新建轮次
    for foreign_cid in (visitor_cid, user_cid):
        with pytest.raises(RccNotFoundError, match="会话不存在"):
            svc.start(conversation_id=foreign_cid, owner_key="*")
    session = env.factory()
    try:
        assert RccRoundRepository().list_by_owner(session, "admin") == []
    finally:
        session.close()

    # 管理员在自己会话、历史无主会话可新建，且落库为 admin
    admin_rid = svc.start(conversation_id=admin_cid, owner_key="*")["round_id"]
    legacy_rid = svc.start(conversation_id=legacy_cid, owner_key="*")["round_id"]
    assert env.round_row(admin_rid).owner_key == "admin"
    assert env.round_row(legacy_rid).owner_key == "admin"

    # 管理员禁止把自己的轮次 resume/重绑到他人私有会话
    for foreign_cid in (visitor_cid, user_cid):
        with pytest.raises(RccNotFoundError, match="会话不存在"):
            svc.resume(round_id=admin_rid, owner_key="*", conversation_id=foreign_cid)
    assert env.round_row(admin_rid).conversation_id == admin_cid

    # 访客在自己的会话正常训练；管理员只读查看仍保持不变
    alice_rid = svc.start(conversation_id=visitor_cid, owner_key="v_alice")["round_id"]
    assert svc.get_public_status(alice_rid, "*")["round_id"] == alice_rid
    assert svc.list_artifacts(alice_rid, "*") == []