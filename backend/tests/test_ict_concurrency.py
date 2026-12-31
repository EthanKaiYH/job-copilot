"""ICT 并发约束、归属隔离、只读演示会话与 active_round_hint。"""

from __future__ import annotations

import csv
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from _ict_fixtures import (  # noqa: F401 - ict_env 是 pytest fixture
    answer_of,
    load_round,
    make_conversation,
    owner_root_for,
    wrong_choice_for,
)
from _ict_fixtures import ict_env as _ict_env

from app.core.ownership import ADMIN_OWNER, storage_owner_key
from app.services.ict_training_service import (
    ARTIFACT_NOT_FOUND_MESSAGE,
    NOT_FOUND_MESSAGE,
    READONLY_MESSAGE,
    IctConflict,
    IctError,
    IctNotFound,
    IctTrainingService,
    owner_hash_for,
)

ict_env = _ict_env


def _worker(fn):
    """在线程里执行一次服务调用，并清掉该线程的 scoped session。"""
    from app.repositories import DatabaseManager

    try:
        try:
            return ("ok", fn())
        except Exception as exc:  # noqa: BLE001 - 测试需要捕获服务语义异常
            return (type(exc), str(exc))
    finally:
        DatabaseManager.remove_session()


def _outcome(call):
    try:
        call()
        return ("ok", "")
    except Exception as exc:  # noqa: BLE001
        return (type(exc), str(exc))


# ---------------------------------------------------------------------------
# 并发
# ---------------------------------------------------------------------------


def test_concurrent_start_in_same_conversation_allows_only_one_round(ict_env):
    make_conversation("conv_conc", "v_conc")
    svc = IctTrainingService()
    barrier = threading.Barrier(4)

    def start():
        barrier.wait(timeout=10)
        return svc.start("conv_conc", "v_conc")

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _worker(start), range(4)))

    ok = [payload for status, payload in results if status == "ok"]
    conflicts = [payload for status, payload in results if status is IctConflict]
    assert len(ok) == 1, results
    assert len(conflicts) == 3, results
    assert all("已有进行中的 ICT 训练轮次" in msg for msg in conflicts)
    round_id = ok[0]["round"]["round_id"]
    from app.repositories import DatabaseManager, IctRoundRepository

    session = DatabaseManager.get_session()
    try:
        rounds = IctRoundRepository().list_by_conversation(session, "conv_conc")
        assert [r.round_id for r in rounds] == [round_id]
    finally:
        session.close()
    # 另一个会话（同 owner）不受影响
    make_conversation("conv_conc2", "v_conc")
    other = svc.start("conv_conc2", "v_conc")
    assert other["round"]["round_id"] != round_id
    # 同会话再次 start 仍是冲突（活跃轮次占用中）
    with pytest.raises(IctConflict):
        svc.start("conv_conc", "v_conc")
    # 会话本身不存在 / 越权：按会话不存在处理
    with pytest.raises(IctNotFound, match="会话不存在"):
        svc.start("conv_missing", "v_conc")
    with pytest.raises(IctNotFound, match="会话不存在"):
        svc.start("conv_conc", "v_intruder")


def test_concurrent_first_answers_accept_only_one_first_answer(ict_env):
    make_conversation("conv_ac", "v_ac")
    svc = IctTrainingService()
    r = svc.start("conv_ac", "v_ac", directions=["登记与事件"], question_count=1)
    q = r["round"]["questions"][0]
    qid = q["question_id"]
    barrier = threading.Barrier(3)
    choices = ["A", "B", "C"]

    def answer(choice):
        barrier.wait(timeout=10)
        return svc.answer("conv_ac", "v_ac", [{"question_id": qid, "choice": choice, "reasoning": f"选 {choice}"}])

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda c: _worker(lambda: answer(c)), choices))

    assert all(status == "ok" for status, _ in results), results
    recorded = [payload for _, payload in results if payload["recorded"]]
    assert len(recorded) == 1, "并发首答只允许一个被记为首答"
    rid = r["round"]["round_id"]
    row = load_round(rid)
    import json

    rec = json.loads(row.answers_json)[qid]
    winner_choice = recorded[0]["received"][0]["display_no"] == 1 and rec["first_answer"]["choice"]
    assert rec["first_answer"]["reasoning"] == f"选 {winner_choice}"
    assert len(rec["followups"]) == 2, "其余并发提交只追加为 followup，不覆盖首答"
    assert row.state == "answering" and row.active_key == "conv_ac"


def test_concurrent_submit_archives_exactly_once(ict_env, monkeypatch):
    import app.services.ict_training_service as svc_module

    make_conversation("conv_sc", "v_sc")
    svc = IctTrainingService()
    r = svc.start("conv_sc", "v_sc", mode="simulation", directions=["登记与事件"], question_count=1)
    rid = r["round"]["round_id"]
    q = r["round"]["questions"][0]
    svc.answer("conv_sc", "v_sc", [{"question_id": q["question_id"], "choice": answer_of(q["question_id"])}])

    original_run = svc_module.subprocess.run
    counter = {"n": 0}
    lock = threading.Lock()

    def slow_run(*args, **kwargs):
        with lock:
            counter["n"] += 1
        time.sleep(0.3)
        return original_run(*args, **kwargs)

    monkeypatch.setattr(svc_module.subprocess, "run", slow_run)
    barrier = threading.Barrier(3)

    def submit():
        barrier.wait(timeout=10)
        return svc.submit("conv_sc", "v_sc")

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: _worker(submit), range(3)))

    assert all(status == "ok" for status, _ in results), results
    assert counter["n"] == 1, "并发 submit 只允许执行一次归档脚本"
    shas = {payload["archive"]["score_sha256"] for _, payload in results}
    assert len(shas) == 1 and next(iter(shas))
    assert all(payload["round"]["state"] == "completed" for _, payload in results)
    index_path = owner_root_for(ict_env, "v_sc") / "index.csv"
    lines = index_path.read_text(encoding="utf-8-sig").splitlines()
    assert len(lines) == 2, "index.csv 只应有一行数据"
    assert len(list(csv.DictReader(lines))) == 1
    assert load_round(rid).active_key is None
    # 归档完成后原活跃占用释放：同会话可开新一轮
    again = svc.start("conv_sc", "v_sc", mode="simulation", directions=["重试与恢复"], question_count=1)
    assert again["round"]["round_id"] != rid


# ---------------------------------------------------------------------------
# 归属、只读样本、管理员落库
# ---------------------------------------------------------------------------


def test_owner_isolation_treats_other_owner_as_not_found(ict_env):
    make_conversation("conv_a", "v_a")
    make_conversation("conv_b", "v_b")
    make_conversation("conv_empty", "v_b")
    svc = IctTrainingService()
    r = svc.start("conv_a", "v_a", mode="single", question_id="T01")
    rid = r["round"]["round_id"]

    # 带 round_id 的越权操作与查询不存在的 round_id 同句
    missing = "20990101-000000-deadbeef"
    cases = [
        ("status", lambda target: svc.status("conv_b", "v_b", target)),
        ("resume", lambda target: svc.resume("conv_b", "v_b", target)),
        ("public", lambda target: svc.get_public_round(target, "v_b")),
        ("answer", lambda target: svc.answer("conv_a" if target == rid else "conv_b", "v_b", [{"question_id": "T01", "choice": "A"}], round_id=target)),
        ("hint", lambda target: svc.hint("conv_a" if target == rid else "conv_b", "v_b", "T01", round_id=target)),
        ("reveal", lambda target: svc.reveal("conv_a" if target == rid else "conv_b", "v_b", "T01", round_id=target)),
        ("submit", lambda target: svc.submit("conv_a" if target == rid else "conv_b", "v_b", round_id=target)),
        ("void", lambda target: svc.void("conv_a" if target == rid else "conv_b", "v_b", "T01", "x", round_id=target)),
        ("retry", lambda target: svc.retry("conv_b", "v_b", parent_round_id=target)),
    ]
    for name, call in cases:
        other_outcome = _outcome(lambda: call(rid))
        missing_outcome = _outcome(lambda: call(missing))
        assert other_outcome == missing_outcome, f"{name}: 越权与不存在必须同句"
        assert other_outcome[0] is IctNotFound
        if name not in ("answer", "hint", "reveal", "submit", "void"):
            assert other_outcome[1] == NOT_FOUND_MESSAGE, name
    art_other = _outcome(lambda: svc.get_artifact(rid, "score.md", "v_b"))
    art_missing = _outcome(lambda: svc.get_artifact(missing, "score.md", "v_b"))
    assert art_other == art_missing == (IctNotFound, ARTIFACT_NOT_FOUND_MESSAGE)

    # 原轮次保持不动
    row = load_round(rid)
    assert row.owner_key == "v_a" and row.state == "answering" and row.active_key == "conv_a"
    assert svc.status("conv_a", "v_a", rid)["round"]["state"] == "answering"

    # 管理员（*）可只读所有人的轮次
    admin_view = svc.get_public_round(rid, ADMIN_OWNER)
    assert admin_view["round_id"] == rid


def test_owner_isolation_empty_conversation_control(ict_env):
    """不带 round_id 的操作在他人会话与空会话中的异常类型/文案必须一致。"""
    make_conversation("conv_a", "v_a")
    make_conversation("conv_b", "v_b")
    make_conversation("conv_c", "v_b")
    svc = IctTrainingService()
    svc.start("conv_a", "v_a")

    cases = [
        (lambda c: svc.status(c, "v_b"), IctNotFound),
        (lambda c: svc.answer(c, "v_b", [{"question_id": "T01", "choice": "A"}]), IctNotFound),
        (lambda c: svc.hint(c, "v_b", "T01"), IctNotFound),
        (lambda c: svc.reveal(c, "v_b", "T01"), IctNotFound),
        (lambda c: svc.void(c, "v_b", "T01", "x"), IctNotFound),
        (lambda c: svc.submit(c, "v_b"), IctNotFound),
        (lambda c: svc.retry(c, "v_b"), IctError),
    ]
    for call, expected in cases:
        other = _outcome(lambda: call("conv_b"))
        empty = _outcome(lambda: call("conv_c"))
        assert other == empty, f"他人会话与空会话应同句: {other} vs {empty}"
        assert other[0] is expected


def test_demo_conversation_is_readonly_for_visitors_but_admin_writes_as_admin(ict_env):
    make_conversation("conv_demo", "demo")
    svc = IctTrainingService()
    with pytest.raises(PermissionError, match=READONLY_MESSAGE):
        svc.start("conv_demo", "v_demo_visitor")

    # 管理员在演示会话里可以训练，但落库归属是 "admin"，绝不是哨兵 "*"
    r = svc.start("conv_demo", ADMIN_OWNER, mode="single", question_id="T02")
    rid = r["round"]["round_id"]
    assert r["round"]["mode"] == "single" and r["round"]["state"] == "answering"
    row = load_round(rid)
    assert row.owner_key == "admin" == storage_owner_key(ADMIN_OWNER)
    assert row.owner_key != "*"
    assert row.owner_hash == owner_hash_for("admin")
    assert row.conversation_id == "conv_demo" and row.active_key == "conv_demo"

    # 管理员继续作答并归档：数据落在 admin 的哈希目录，普通访客无法读写该轮
    ans = svc.answer("conv_demo", ADMIN_OWNER, [{"question_id": "T02", "choice": answer_of("T02")}])
    assert ans["feedback"]["status"] == "correct"
    assert ans["round"]["archive"] is None  # 单题练习默认不归档
    exported = svc.submit("conv_demo", ADMIN_OWNER, export=True)
    arc = exported["round"]["archive"]
    assert arc["status"] == "success"
    admin_root = owner_root_for(ict_env, ADMIN_OWNER)
    assert (admin_root / "rounds" / rid / "score.md").is_file()
    assert "admin" not in (ict_env.data_root).name and (ict_env.data_root / "admin").exists() is False

    # 访客拿不走管理员轮次的复盘/产物；管理员可读
    with pytest.raises(IctNotFound):
        svc.get_public_round(rid, "v_demo_visitor")
    with pytest.raises(IctNotFound):
        svc.get_artifact(rid, "score.md", "v_demo_visitor")
    assert svc.get_public_round(rid, ADMIN_OWNER)["state"] == "completed"
    path, name = svc.get_artifact(rid, "score.md", ADMIN_OWNER)
    assert name == "score.md" and path.endswith("score.md")


# ---------------------------------------------------------------------------
# 会话系统提示
# ---------------------------------------------------------------------------


def test_active_round_hint_reports_active_round_and_clears_after_completion(ict_env):
    make_conversation("conv_hint", "v_hint")
    make_conversation("conv_other", "v_hint")
    svc = IctTrainingService()
    assert svc.active_round_hint("conv_hint", "v_hint") == ""
    assert svc.active_round_hint("", "v_hint") == ""

    r = svc.start("conv_hint", "v_hint")
    rid = r["round"]["round_id"]
    hint = svc.active_round_hint("conv_hint", "v_hint")
    assert rid in hint and "ict_training_tool" in hint
    assert "simulation" in hint and "作答中" in hint
    assert "待答 5" in hint
    # 不泄露任何答案/解释/数据根
    assert "正解" not in hint and str(ict_env.data_root) not in hint and "v_hint" not in hint
    # 其他会话看不到
    assert svc.active_round_hint("conv_other", "v_hint") == ""
    # 其他 owner 看不到
    assert svc.active_round_hint("conv_hint", "v_other") == ""

    # 作答/提示后提示中的进度更新
    svc.answer("conv_hint", "v_hint", [{"question_id": r["round"]["questions"][0]["question_id"], "choice": "A"}])
    hint2 = svc.active_round_hint("conv_hint", "v_hint")
    assert rid in hint2 and "已答 1" in hint2 and "待答 4" in hint2

    # 交卷归档完成后提示清空
    svc.submit("conv_hint", "v_hint")
    assert svc.active_round_hint("conv_hint", "v_hint") == ""

    # 单题练习进行中同样提示；完成后清除
    single = svc.start("conv_hint", "v_hint", mode="single", question_id="T01")
    single_hint = svc.active_round_hint("conv_hint", "v_hint")
    assert single["round"]["round_id"] in single_hint and "single" in single_hint
    svc.answer("conv_hint", "v_hint", [{"question_id": "T01", "choice": wrong_choice_for(single["round"]["questions"][0])}])
    assert svc.active_round_hint("conv_hint", "v_hint") == ""


def test_ict_training_tool_reports_missing_context_without_raising(ict_env):
    """工具层：没有会话上下文时返回 {"ok": false} JSON，不向上抛。"""
    import json

    from app.tools import IctTrainingTool

    result = json.loads(IctTrainingTool()._run(action="start"))
    assert result["ok"] is False and "缺少会话上下文" in result["error"]
    result2 = json.loads(IctTrainingTool()._run(action="unknown"))
    assert result2["ok"] is False and "缺少会话上下文" in result2["error"]


def test_no_leftover_archive_payload_files_after_success(ict_env):
    make_conversation("conv_lp", "v_lp")
    svc = IctTrainingService()
    r = svc.start("conv_lp", "v_lp", mode="simulation", directions=["登记与事件"], question_count=1)
    rid = r["round"]["round_id"]
    svc.submit("conv_lp", "v_lp")
    round_dir = owner_root_for(ict_env, "v_lp") / "rounds" / rid
    leftovers = list(round_dir.glob("archive_payload_*.json"))
    assert leftovers == []
    files = sorted(p.name for p in round_dir.iterdir())
    assert files == ["score.md"], files


# ---------------------------------------------------------------------------
# ICT-ACC-05：管理员只读语义与自身 admin 归属轮次
# ---------------------------------------------------------------------------


def test_admin_star_read_only_for_foreign_rounds_and_trains_own_admin_round(ict_env):
    make_conversation("conv_alice", "v_alice")
    make_conversation("conv_admin", storage_owner_key(ADMIN_OWNER))
    svc = IctTrainingService()

    alice_start = svc.start(
        "conv_alice", "v_alice", mode="simulation", directions=["登记与事件"], question_count=1
    )
    alice_rid = alice_start["round"]["round_id"]
    alice_q = alice_start["round"]["questions"][0]
    alice_before = load_round(alice_rid)
    alice_answers_before = alice_before.answers_json

    # 只读查询：管理员 * 可查看访客轮次
    assert svc.get_public_round(alice_rid, ADMIN_OWNER)["round_id"] == alice_rid
    assert svc.status("conv_alice", ADMIN_OWNER, alice_rid)["round"]["round_id"] == alice_rid

    # 写 / 恢复 / 派生操作：管理员 * 对访客轮次一律 IctNotFound(NOT_FOUND_MESSAGE)
    admin_attempts = [
        ("resume_explicit_admin_conv", lambda: svc.resume("conv_admin", ADMIN_OWNER, alice_rid)),
        ("resume_explicit_alice_conv", lambda: svc.resume("conv_alice", ADMIN_OWNER, alice_rid)),
        ("resume_default_active", lambda: svc.resume("conv_alice", ADMIN_OWNER)),
        ("answer_explicit", lambda: svc.answer(
            "conv_admin", ADMIN_OWNER,
            [{"question_id": alice_q["question_id"], "choice": answer_of(alice_q["question_id"])}],
            round_id=alice_rid,
        )),
        ("answer_default", lambda: svc.answer(
            "conv_alice", ADMIN_OWNER,
            [{"question_id": alice_q["question_id"], "choice": answer_of(alice_q["question_id"])}],
        )),
        ("hint_explicit", lambda: svc.hint("conv_admin", ADMIN_OWNER, alice_q["question_id"], round_id=alice_rid)),
        ("hint_default", lambda: svc.hint("conv_alice", ADMIN_OWNER, alice_q["question_id"])),
        ("reveal_explicit", lambda: svc.reveal("conv_admin", ADMIN_OWNER, alice_q["question_id"], round_id=alice_rid)),
        ("reveal_default", lambda: svc.reveal("conv_alice", ADMIN_OWNER, alice_q["question_id"])),
        ("submit_explicit", lambda: svc.submit("conv_admin", ADMIN_OWNER, round_id=alice_rid)),
        ("submit_default", lambda: svc.submit("conv_alice", ADMIN_OWNER)),
        ("void_explicit", lambda: svc.void("conv_admin", ADMIN_OWNER, alice_q["question_id"], "越权作废", round_id=alice_rid)),
        ("void_default", lambda: svc.void("conv_alice", ADMIN_OWNER, alice_q["question_id"], "越权作废")),
    ]
    for label, call in admin_attempts:
        with pytest.raises(IctNotFound) as excinfo:
            call()
        assert str(excinfo.value) == NOT_FOUND_MESSAGE, label

    alice_after = load_round(alice_rid)
    assert alice_after.conversation_id == "conv_alice"
    assert alice_after.state == "answering" and alice_after.active_key == "conv_alice"
    assert alice_after.answers_json == alice_answers_before
    assert alice_after.review_json == ""
    assert not owner_root_for(ict_env, "v_alice").exists()

    # Alice 自己完成一轮有错题的模拟并归档
    svc.answer(
        "conv_alice", "v_alice",
        [{"question_id": alice_q["question_id"], "choice": wrong_choice_for(alice_q), "reasoning": "alice 错答"}],
    )
    alice_submit = svc.submit("conv_alice", "v_alice")
    assert alice_submit["archive"]["status"] == "success"
    alice_done = load_round(alice_rid)
    assert alice_done.state == "completed" and alice_done.active_key is None
    review_before = alice_done.review_json

    # 管理员 * 只读：可读公开状态与已归档产物
    assert svc.get_public_round(alice_rid, ADMIN_OWNER)["state"] == "completed"
    art_path, art_name = svc.get_artifact(alice_rid, "score.md", ADMIN_OWNER)
    assert art_name == "score.md" and art_path.endswith("score.md")

    # 管理员 * 仍不能 resume / retry 访客轮次，原轮次绑定与结果不变
    with pytest.raises(IctNotFound) as resume_done:
        svc.resume("conv_admin", ADMIN_OWNER, alice_rid)
    assert str(resume_done.value) == NOT_FOUND_MESSAGE
    for conversation_id, expected_msg in (
        ("conv_admin", NOT_FOUND_MESSAGE),
        ("conv_alice", "会话不存在"),
    ):
        with pytest.raises(IctNotFound) as retry_err:
            svc.retry(conversation_id, ADMIN_OWNER, parent_round_id=alice_rid)
        assert str(retry_err.value) == expected_msg
    alice_final = load_round(alice_rid)
    assert alice_final.conversation_id == "conv_alice" and alice_final.review_json == review_before

    # 管理员对自己落库为 "admin" 的轮次可完整训练（hint / answer / export / artifact / retry）
    own_start = svc.start("conv_admin", ADMIN_OWNER, mode="single", question_id="T01")
    own_rid = own_start["round"]["round_id"]
    own_row = load_round(own_rid)
    assert own_row.owner_key == "admin" == storage_owner_key(ADMIN_OWNER)
    own_q = own_start["round"]["questions"][0]
    hinted = svc.hint("conv_admin", ADMIN_OWNER, "1")
    assert hinted["hinted"] is True and hinted["round"]["state"] == "answering"
    own_ans = svc.answer(
        "conv_admin", ADMIN_OWNER,
        [{"question_id": "T01", "choice": wrong_choice_for(own_q), "reasoning": "管理员错答"}],
    )
    assert own_ans["feedback"]["status"] == "incorrect"
    assert own_ans["round"]["state"] == "completed"
    exported = svc.submit("conv_admin", ADMIN_OWNER, export=True)
    assert exported["archive"]["status"] == "success" and exported["round"]["state"] == "completed"
    own_path, own_name = svc.get_artifact(own_rid, "score.md", ADMIN_OWNER)
    assert own_name == "score.md" and own_path.endswith("score.md")
    derived = svc.retry("conv_admin", ADMIN_OWNER, parent_round_id=own_rid)
    assert derived["ok"] is True and derived["round"]["mode"] == "retry"
    assert load_round(derived["round"]["round_id"]).owner_key == "admin"


def test_resume_rebind_acquires_conversation_and_round_locks(ict_env):
    from app.services import ict_training_service as svc_module

    make_conversation("conv_rl_old", "v_rl")
    make_conversation("conv_rl_new", "v_rl")
    svc = IctTrainingService()
    r = svc.start("conv_rl_old", "v_rl", mode="single", question_id="T01")
    rid = r["round"]["round_id"]

    results: list = []

    def run_resume():
        results.append(_worker(lambda: svc.resume("conv_rl_new", "v_rl", rid)))

    # 占住轮次锁：resume 的重绑定分支必须等待轮次锁（锁序：先会话锁、后轮次锁）
    with svc_module._named_lock(svc_module._ROUND_LOCKS, rid):
        thread = threading.Thread(target=run_resume, daemon=True)
        thread.start()
        time.sleep(0.3)
        assert thread.is_alive(), "resume() 重绑定分支应同时持有 _ROUND_LOCKS[round_id]"
        assert results == []
        assert load_round(rid).conversation_id == "conv_rl_old"
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert len(results) == 1
    status, payload = results[0]
    assert status == "ok", payload
    assert payload["round"]["round_id"] == rid and payload["round"]["state"] == "answering"
    row = load_round(rid)
    assert row.conversation_id == "conv_rl_new" and row.active_key == "conv_rl_new"


def test_admin_cannot_start_retry_or_resume_on_foreign_private_conversation(ict_env):
    make_conversation("conv_v_priv", "v_alice")
    make_conversation("conv_u_priv", "u_bob")
    make_conversation("conv_legacy", "")
    make_conversation("conv_admin_own", "admin")
    svc = IctTrainingService()

    # 管理员禁止在他人私有会话（v_xxx / u_<id>）新建或重试训练轮次
    for foreign_cid in ("conv_v_priv", "conv_u_priv"):
        with pytest.raises(IctNotFound, match="会话不存在"):
            svc.start(foreign_cid, ADMIN_OWNER, mode="single", question_id="T01")
        with pytest.raises(IctNotFound, match="会话不存在"):
            svc.retry(foreign_cid, ADMIN_OWNER)

    # 管理员可在自己会话与历史无主会话新建
    own_r = svc.start("conv_admin_own", ADMIN_OWNER, mode="single", question_id="T01")
    own_rid = own_r["round"]["round_id"]
    assert load_round(own_rid).owner_key == "admin"
    legacy_r = svc.start("conv_legacy", ADMIN_OWNER, mode="single", question_id="T02")
    assert load_round(legacy_r["round"]["round_id"]).owner_key == "admin"

    # 管理员禁止将自己的活跃轮次重绑到他人私有会话
    for foreign_cid in ("conv_v_priv", "conv_u_priv"):
        with pytest.raises(IctNotFound, match="会话不存在"):
            svc.resume(foreign_cid, ADMIN_OWNER, own_rid)
    assert load_round(own_rid).conversation_id == "conv_admin_own"

    # 访客在自己的会话仍正常训练；管理员只读查询不受影响
    alice_r = svc.start("conv_v_priv", "v_alice", mode="simulation", directions=["登记与事件"], question_count=1)
    alice_rid = alice_r["round"]["round_id"]
    assert svc.get_public_round(alice_rid, ADMIN_OWNER)["round_id"] == alice_rid


def test_ict_named_lock_refcount_cleanup_and_mutex(ict_env):
    from app.services import ict_training_service as svc_module

    assert svc_module._ROUND_LOCKS == {}
    assert svc_module._CONVERSATION_LOCKS == {}
    active = 0
    max_active = 0
    guard = threading.Lock()

    def worker():
        nonlocal active, max_active
        for _ in range(10):
            with svc_module._named_lock(svc_module._ROUND_LOCKS, "ict:mutex"):
                with guard:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.002)
                with guard:
                    active -= 1

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert max_active == 1
    assert svc_module._ROUND_LOCKS == {}
    assert svc_module._CONVERSATION_LOCKS == {}