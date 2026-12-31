"""RCC 事务一致性与长事务持锁修复验收测试（RCC-ACC-01 / 02 / 03 / 04 / 06 及防御回归）。

全部使用临时 SQLite + FakeRccLLM + 本地 mock 校验器/本地子进程，不访问网络或真实云 Key。
"""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path

import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.services.rcc_training_service as rts
from app.core.model_scope import request_conversation_scope
from app.core.ownership import request_owner_scope
from app.repositories.mysql_base import DatabaseManager
from app.repositories.rcc_round_repository import RccRound
from app.services.conversation_chat_service import ConversationChatService
from app.services.rcc_training_service import (
    RccConflictError,
    RccError,
    RccStorageError,
    RccValidatorError,
    RccTrainingService,
)
from rcc_test_utils import FakeRccLLM, RccTestEnv, get_round_dir, make_service


@pytest.fixture()
def env(tmp_path):
    e = RccTestEnv(tmp_path)
    e.install()
    try:
        yield e
    finally:
        e.close()


def _ok_runner(round_dir: str, script: str, args: list[str]) -> dict:
    return {"ok": True, "step": script, "timed_out": False, "returncode": 0, "message": "ok"}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _index_path(env: RccTestEnv, rid: str) -> Path:
    row = env.round_row(rid)
    return Path(row.data_root) / row.owner_hash / "index.csv"


def _index_bytes(env: RccTestEnv, rid: str) -> bytes:
    p = _index_path(env, rid)
    return p.read_bytes() if p.is_file() else b""


def _index_fields_for(env: RccTestEnv, rid: str) -> dict[str, str]:
    lines = _index_bytes(env, rid).decode("utf-8").splitlines()
    header = lines[0].split(",")
    for line in lines[1:]:
        parts = line.split(",")
        if parts and parts[0] == rid:
            return dict(zip(header, parts))
    raise AssertionError(f"index.csv 缺少轮次 {rid}")


def _staging_dirs(rdir: Path) -> list[Path]:
    if not rdir.is_dir():
        return []
    return sorted(p for p in rdir.iterdir() if p.name.startswith(".freeze-staging-") and p.is_dir())


def _to_draft(svc, env, *, mode="独立模拟", owner="v_alice", questions=2):
    cid = env.create_conversation(owner)
    rid = svc.start(conversation_id=cid, owner_key=owner, mode=mode)["round_id"]
    for i in range(questions):
        svc.message(round_id=rid, conversation_id=cid, owner_key=owner, text=f"问题{i + 1}：规则是什么？")
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key=owner)
    res = svc.message(round_id=rid, conversation_id=cid, owner_key=owner, text="我的需求复述")
    assert res["state"] == "handoff_draft"
    return cid, rid


def _to_awaiting_mvp(svc, env, *, tier="60min"):
    cid, rid = _to_draft(svc, env)
    svc.freeze(round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier=tier)
    svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert env.round_row(rid).state == "awaiting_mvp"
    return cid, rid


# ----------------------------------------------------------------------
# RCC-ACC-01：freeze 退出 with self._tx() 时 session.commit() 失败 → DB 与磁盘零泄漏
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("first_seconds", "retry_seconds"),
    [(None, None), (420, None), (None, 120)],
)
def test_rcc_acc_01_freeze_commit_failure_zero_leak_and_retry_consistent(
    env, monkeypatch, first_seconds, retry_seconds
):
    state = {"armed": False, "commit_calls": 0, "validator_dirs": []}
    rdir_ref: dict[str, Path] = {}
    before: dict[str, bytes] = {}

    def tracking_runner(round_dir: str, script: str, args: list[str]) -> dict:
        rdir = rdir_ref["rdir"]
        state["validator_dirs"].append(Path(round_dir))
        # 校验器运行期间正式文件与 index.csv 必须保持原字节未动
        assert (rdir / "handoff.md").read_bytes() == before["handoff.md"]
        assert (rdir / "handoff.json").read_bytes() == before["handoff.json"]
        assert (rdir / "delivery-review.md").read_bytes() == before["delivery-review.md"]
        assert _index_bytes(env, rdir.name) == before["index.csv"]
        res = _ok_runner(round_dir, script, args)
        if script == "validate_round.py" and state.get("fail_enabled", True):
            # 两个校验器都通过后、进入阶段 3 提交前布防
            state["armed"] = True
        return res

    svc, _ = make_service(env, validator_runner=tracking_runner)
    cid, rid = _to_draft(svc, env)
    rdir = get_round_dir(env, rid)
    rdir_ref["rdir"] = rdir
    before = {
        "handoff.md": (rdir / "handoff.md").read_bytes(),
        "handoff.json": (rdir / "handoff.json").read_bytes(),
        "delivery-review.md": (rdir / "delivery-review.md").read_bytes(),
        "index.csv": _index_bytes(env, rid),
    }
    row_before = env.round_row(rid)
    assert row_before.state == "handoff_draft" and row_before.time_tier is None
    assert row_before.clarify_seconds is None

    orig_commit = Session.commit

    def flaky_commit(self: Session):
        if state["armed"]:
            state["commit_calls"] += 1
            raise RuntimeError("simulated commit failure after validators")
        return orig_commit(self)

    monkeypatch.setattr(Session, "commit", flaky_commit)

    with pytest.raises(RccError):
        svc.freeze(
            round_id=rid,
            conversation_id=cid,
            owner_key="v_alice",
            confirmed=True,
            time_tier="60min",
            clarify_seconds=first_seconds,
        )

    assert state["commit_calls"] == 1, "必须确实在阶段 3 commit 时失败"
    assert state["validator_dirs"], "必须已执行过暂存目录校验"
    assert all(p.name.startswith(".freeze-staging-") for p in state["validator_dirs"])
    assert all(p.parent == rdir for p in state["validator_dirs"])

    # DB 回滚 + 磁盘四个目标一字节未动 + 无残留暂存目录
    row = env.round_row(rid)
    assert row.state == "handoff_draft"
    assert row.time_tier is None
    assert row.clarify_seconds is None
    assert (rdir / "handoff.md").read_bytes() == before["handoff.md"]
    assert (rdir / "handoff.json").read_bytes() == before["handoff.json"]
    assert (rdir / "delivery-review.md").read_bytes() == before["delivery-review.md"]
    assert _index_bytes(env, rid) == before["index.csv"]
    assert _staging_dirs(rdir) == []

    # 改用 skip_budget=True 幂等重试（或补 clarify_seconds）：DB 与 handoff.json 完全一致
    state["fail_enabled"] = False
    state["armed"] = False
    kwargs = {"skip_budget": True} if retry_seconds is None else {
        "skip_budget": True, "clarify_seconds": retry_seconds,
    }
    res = svc.freeze(round_id=rid, conversation_id=cid, owner_key="v_alice", **kwargs)
    assert res["ok"] is True and res["state"] == "handoff_frozen"

    row_after = env.round_row(rid)
    obj_after = json.loads((rdir / "handoff.json").read_text(encoding="utf-8"))
    assert row_after.state == "handoff_frozen"
    assert row_after.time_tier is None and obj_after["time_tier"] is None
    assert row_after.clarify_seconds == obj_after["clarify_seconds"]
    assert row_after.clarify_seconds == retry_seconds
    assert _sha256_bytes((rdir / "handoff.md").read_bytes()) == row_after.handoff_md_sha256
    assert _sha256_bytes((rdir / "handoff.json").read_bytes()) == row_after.handoff_json_sha256
    assert _staging_dirs(rdir) == []


# ----------------------------------------------------------------------
# RCC-ACC-02：repo.save（flush）失败 → index.csv 与正式文件均不泄漏冻结值
# ----------------------------------------------------------------------


def test_rcc_acc_02_freeze_flush_failure_no_index_or_file_leak(env):
    svc, _ = make_service(env, validator_runner=_ok_runner)
    cid, rid = _to_draft(svc, env)
    rdir = get_round_dir(env, rid)
    before_md = (rdir / "handoff.md").read_bytes()
    before_json = (rdir / "handoff.json").read_bytes()
    before_delivery = (rdir / "delivery-review.md").read_bytes()
    before_index = _index_bytes(env, rid)
    index_before_fields = _index_fields_for(env, rid)

    orig_save = svc._repo.save
    state = {"save_calls": 0}

    def failing_save(session, row, *args, **kwargs):
        if row.state == "handoff_frozen":
            state["save_calls"] += 1
            raise RuntimeError("simulated repo.save flush failure")
        return orig_save(session, row, *args, **kwargs)

    svc._repo.save = failing_save
    with pytest.raises(RccError):
        svc.freeze(
            round_id=rid,
            conversation_id=cid,
            owner_key="v_alice",
            confirmed=True,
            time_tier="90min",
            clarify_seconds=300,
        )

    assert state["save_calls"] == 1
    row = env.round_row(rid)
    assert row.state == "handoff_draft"
    assert row.time_tier is None and row.clarify_seconds is None
    assert (rdir / "handoff.md").read_bytes() == before_md
    assert (rdir / "handoff.json").read_bytes() == before_json
    assert (rdir / "delivery-review.md").read_bytes() == before_delivery
    assert _index_bytes(env, rid) == before_index
    idx_fields = _index_fields_for(env, rid)
    assert idx_fields["time_tier"] == index_before_fields["time_tier"] == ""
    assert idx_fields["time_source"] == index_before_fields["time_source"]
    assert idx_fields["time_source"] != "self_reported"
    assert _staging_dirs(rdir) == []

    # 恢复后正常冻结可成功
    svc._repo.save = orig_save
    res = svc.freeze(
        round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="90min"
    )
    assert res["ok"] is True and _index_fields_for(env, rid)["time_tier"] == "90min"


# ----------------------------------------------------------------------
# RCC-ACC-03：DB commit 成功后阶段 4 文件切换或 index.csv 失败 → 幂等重试全部恢复一致
# ----------------------------------------------------------------------


def test_rcc_acc_03_switch_partial_failure_then_idempotent_repair(env, monkeypatch):
    svc, _ = make_service(env, validator_runner=_ok_runner)
    cid, rid = _to_draft(svc, env)
    rdir = get_round_dir(env, rid)
    before_json = (rdir / "handoff.json").read_bytes()

    orig_switch = svc._switch_staged_freeze_files

    def partial_switch(round_dir: str, staging_dir: str, md_hash: str, json_hash: str) -> None:
        # 只替换第一个文件就崩溃：模拟部分切换中断
        os.replace(
            os.path.join(staging_dir, "handoff.md"),
            os.path.join(round_dir, "handoff.md"),
        )
        raise OSError("simulated crash after replacing first file")

    monkeypatch.setattr(svc, "_switch_staged_freeze_files", partial_switch)
    with pytest.raises(RccError) as excinfo:
        svc.freeze(
            round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min"
        )
    assert "database" in excinfo.value.completed
    assert excinfo.value.failed

    # DB 已权威冻结，但正式 handoff.json 仍是旧草稿、暂存目录被保留
    row = env.round_row(rid)
    assert row.state == "handoff_frozen" and row.time_tier == "60min"
    assert (rdir / "handoff.json").read_bytes() == before_json
    assert _sha256_bytes((rdir / "handoff.md").read_bytes()) == row.handoff_md_sha256
    leftover = _staging_dirs(rdir)
    assert len(leftover) == 1 and (leftover[0] / "handoff.json").is_file()

    # 幂等重试（即使传不同 time_tier）也不改原冻结参数，用匹配的暂存文件补齐切换并修复索引
    monkeypatch.setattr(svc, "_switch_staged_freeze_files", orig_switch)
    repaired = svc.freeze(
        round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="120min"
    )
    assert repaired["ok"] is True and repaired.get("idempotent") is True
    assert repaired["time_tier"] == "60min"

    row2 = env.round_row(rid)
    assert row2.state == "handoff_frozen" and row2.time_tier == "60min"
    assert _sha256_bytes((rdir / "handoff.md").read_bytes()) == row2.handoff_md_sha256
    assert _sha256_bytes((rdir / "handoff.json").read_bytes()) == row2.handoff_json_sha256
    assert json.loads((rdir / "handoff.json").read_text(encoding="utf-8"))["time_tier"] == "60min"
    assert "用户确认预算：60min" in (rdir / "delivery-review.md").read_text(encoding="utf-8")
    assert _index_fields_for(env, rid)["time_tier"] == "60min"
    assert _staging_dirs(rdir) == []


def test_rcc_acc_03_index_failure_after_switch_then_idempotent_repair(env, monkeypatch):
    svc, _ = make_service(env, validator_runner=_ok_runner)
    cid, rid = _to_draft(svc, env)
    rdir = get_round_dir(env, rid)
    before_index = _index_bytes(env, rid)
    orig_sync_index = svc._sync_index

    def fail_index(round_row):
        raise RccStorageError("simulated index.csv write failure")

    monkeypatch.setattr(svc, "_sync_index", fail_index)
    with pytest.raises(RccError) as excinfo:
        svc.freeze(
            round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min"
        )
    assert excinfo.value.failed == ["index_csv"]
    assert "database" in excinfo.value.completed

    row = env.round_row(rid)
    assert row.state == "handoff_frozen" and row.time_tier == "60min"
    assert _sha256_bytes((rdir / "handoff.md").read_bytes()) == row.handoff_md_sha256
    assert _sha256_bytes((rdir / "handoff.json").read_bytes()) == row.handoff_json_sha256
    assert _index_bytes(env, rid) == before_index

    monkeypatch.setattr(svc, "_sync_index", orig_sync_index)
    repaired = svc.freeze(
        round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="30min"
    )
    assert repaired["ok"] is True and repaired.get("idempotent") is True
    assert repaired["time_tier"] == "60min"
    assert _index_fields_for(env, rid)["time_tier"] == "60min"
    assert _sha256_bytes((rdir / "handoff.json").read_bytes()) == env.round_row(rid).handoff_json_sha256


# ----------------------------------------------------------------------
# RCC-ACC-04：所有 LLM 与 validator 子进程执行时均不在活跃 DB 事务内
# ----------------------------------------------------------------------


def test_rcc_acc_04_llm_and_validators_never_run_inside_db_transaction(env, monkeypatch):
    base_llm = FakeRccLLM()
    seen_sessions = []
    tx_depth = {"depth": 0}
    llm_kinds: list[str] = []
    validator_scripts: list[str] = []
    subprocess_cmds: list[list[str]] = []

    # hook DatabaseManager.get_session：收集所有经服务获取的 session 句柄。
    # 注意：env 夹具用 RccTestEnv.install()/close() 手工保存恢复类属性，且 monkeypatch
    # 被 autouse 夹具提前实例化导致 undo 晚于 env.close()；因此这里直接赋值描述符并在
    # finally 中先恢复原描述符，避免 monkeypatch undo 把本 env 的 lambda 重新写回全局。
    orig_get_session = DatabaseManager.get_session
    orig_get_session_attr = DatabaseManager.__dict__["get_session"]

    def hooked_get_session(cls):
        s = orig_get_session()
        if all(s is not existing for existing in seen_sessions):
            seen_sessions.append(s)
        return s

    DatabaseManager.get_session = classmethod(hooked_get_session)

    try:

        def assert_outside_db_tx(label: str) -> None:
            assert tx_depth["depth"] == 0, f"{label} 在活跃 _tx 上下文内执行"
            current = orig_get_session()
            if all(current is not existing for existing in seen_sessions):
                seen_sessions.append(current)
            for s in seen_sessions:
                assert s.in_transaction() is False, f"{label} 执行时 session.in_transaction() 为 True"

        def guarded_llm(kind: str, system_prompt: str, user_prompt: str) -> str:
            assert_outside_db_tx(f"LLM:{kind}")
            llm_kinds.append(kind)
            return base_llm(kind, system_prompt, user_prompt)

        def guarded_validator(round_dir: str, script: str, args: list[str]) -> dict:
            assert_outside_db_tx(f"validator:{script}")
            validator_scripts.append(script)
            return _ok_runner(round_dir, script, args)

        svc = RccTrainingService(
            data_root=str(env.data_root),
            llm_caller=guarded_llm,
            validator_runner=guarded_validator,
        )
        orig_tx = svc._tx

        @contextmanager
        def tracked_tx():
            tx_depth["depth"] += 1
            try:
                with orig_tx() as s:
                    if all(s is not existing for existing in seen_sessions):
                        seen_sessions.append(s)
                    yield s
            finally:
                tx_depth["depth"] -= 1

        monkeypatch.setattr(svc, "_tx", tracked_tx)

        # 1) message 澄清 LLM（独立模拟）+ 复述生成草稿 LLM
        cid_ind, rid_ind = _to_draft(svc, env, mode="独立模拟")

        # 2) message 机制追问 LLM + end_mechanism 交接草稿 LLM（机制特训）
        cid_mech = env.create_conversation("v_alice")
        rid_mech = svc.start(conversation_id=cid_mech, owner_key="v_alice", mode="机制特训")["round_id"]
        svc.message(round_id=rid_mech, conversation_id=cid_mech, owner_key="v_alice", text="机制问题")
        svc.end_clarification(round_id=rid_mech, conversation_id=cid_mech, owner_key="v_alice")
        svc.message(round_id=rid_mech, conversation_id=cid_mech, owner_key="v_alice", text="机制复述")
        assert env.round_row(rid_mech).state == "explaining"
        svc.message(round_id=rid_mech, conversation_id=cid_mech, owner_key="v_alice", text="我来讲模块一")
        assert env.round_row(rid_mech).state == "awaiting_end"
        svc.message(round_id=rid_mech, conversation_id=cid_mech, owner_key="v_alice", text="首答：状态机加唯一约束")
        end_res = svc.end_mechanism(round_id=rid_mech, conversation_id=cid_mech, owner_key="v_alice")
        assert end_res["state"] == "handoff_draft"

        # 3) freeze 校验器（mock validator_runner 钩子 + 真实子进程 subprocess.run 钩子）
        svc.freeze(
            round_id=rid_ind, conversation_id=cid_ind, owner_key="v_alice", confirmed=True, time_tier="60min"
        )
        svc_real_val = RccTrainingService(
            data_root=str(env.data_root), llm_caller=guarded_llm, validator_runner=None
        )
        real_tx = svc_real_val._tx

        @contextmanager
        def tracked_real_tx():
            tx_depth["depth"] += 1
            try:
                with real_tx() as s:
                    if all(s is not existing for existing in seen_sessions):
                        seen_sessions.append(s)
                    yield s
            finally:
                tx_depth["depth"] -= 1

        monkeypatch.setattr(svc_real_val, "_tx", tracked_real_tx)
        orig_subprocess_run = rts.subprocess.run

        def guarded_subprocess_run(cmd, *args, **kwargs):
            assert_outside_db_tx(f"subprocess:{cmd}")
            subprocess_cmds.append(list(cmd))
            return orig_subprocess_run(cmd, *args, **kwargs)

        monkeypatch.setattr(rts.subprocess, "run", guarded_subprocess_run)
        try:
            real_freeze = svc_real_val.freeze(
                round_id=rid_mech, conversation_id=cid_mech, owner_key="v_alice",
                confirmed=True, time_tier="60min",
            )
            assert real_freeze["ok"] is True
        finally:
            rts.subprocess.run = orig_subprocess_run

        # 4) mvp LLM（独立轮走 review → mvp）
        svc.review(round_id=rid_ind, conversation_id=cid_ind, owner_key="v_alice")
        mvp_res = svc.mvp(round_id=rid_ind, conversation_id=cid_ind, owner_key="v_alice")
        assert mvp_res["state"] == "mvp_written"

        assert {"clarify_reply", "handoff_draft", "mechanism_followup", "mvp"}.issubset(set(llm_kinds))
        assert {"validate_handoff.py", "validate_round.py"}.issubset(set(validator_scripts))
        assert len(subprocess_cmds) >= 2, "真实 validate_handoff.py / validate_round.py 子进程都应执行过"
    finally:
        rts.subprocess.run = orig_subprocess_run
        DatabaseManager.get_session = orig_get_session_attr


# ----------------------------------------------------------------------
# 补充防御回归：LLM/校验器期间版本冲突、阶段 4 提交失败不落脏文件、校验器失败清暂存、路径防线
# ----------------------------------------------------------------------


def test_version_change_during_llm_raises_conflict_without_dirty_files(env):
    base_llm = FakeRccLLM()
    bump = {"enabled": False}

    def mutating_llm(kind: str, system_prompt: str, user_prompt: str) -> str:
        out = base_llm(kind, system_prompt, user_prompt)
        if bump["enabled"] and kind == "clarify_reply":
            with Session(env.engine) as s:
                row = s.execute(
                    select(RccRound).where(RccRound.round_id == rid_holder["rid"])
                ).scalar_one()
                row.questions = int(row.questions or 0) + 5
                row.version = int(row.version) + 1
                s.commit()
            bump["enabled"] = False
        return out

    svc = RccTrainingService(
        data_root=str(env.data_root), llm_caller=mutating_llm, validator_runner=_ok_runner
    )
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    rdir = get_round_dir(env, rid)
    rid_holder = {"rid": rid}
    transcript_before = (rdir / "transcript.md").read_bytes()

    bump["enabled"] = True
    with pytest.raises(RccConflictError):
        svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="并发冲突测试")

    assert (rdir / "transcript.md").read_bytes() == transcript_before
    row = env.round_row(rid)
    assert row.questions == 5 and row.state == "clarifying"


def test_draft_and_mvp_commit_failure_leave_no_orphan_files(env, monkeypatch):
    base_llm = FakeRccLLM()
    state = {"fail_kind": None}

    def gated_llm(kind: str, system_prompt: str, user_prompt: str) -> str:
        out = base_llm(kind, system_prompt, user_prompt)
        # LLM 结束后立即进入阶段 3 commit：由后续 commit hook 按 kind 触发一次失败
        if state["fail_kind"] == kind:
            state["armed_commit"] = True
        return out

    svc = RccTrainingService(
        data_root=str(env.data_root), llm_caller=gated_llm, validator_runner=_ok_runner
    )
    orig_commit = Session.commit

    def maybe_fail_commit(self: Session):
        if state.get("armed_commit"):
            state["armed_commit"] = False
            raise RuntimeError("simulated stage-3 commit failure")
        return orig_commit(self)

    monkeypatch.setattr(Session, "commit", maybe_fail_commit)

    # message 生成交接草稿 commit 失败：正式草稿文件/transcript 均不出现脏内容
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice")["round_id"]
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    rdir = get_round_dir(env, rid)
    transcript_before = (rdir / "transcript.md").read_bytes()

    state["fail_kind"] = "handoff_draft"
    with pytest.raises(RccError):
        svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="候选人复述")
    state["fail_kind"] = None

    assert env.round_row(rid).state == "recapping"
    assert not (rdir / "handoff.md").exists()
    assert not (rdir / "handoff.json").exists()
    assert not (rdir / "delivery-review.md").exists()
    assert (rdir / "transcript.md").read_bytes() == transcript_before

    # 重试成功
    retry = svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="候选人复述")
    assert retry["state"] == "handoff_draft" and (rdir / "handoff.md").is_file()

    # mvp LLM 后 commit 失败：DB 仍为 awaiting_mvp，mvp-reference.md 未落盘
    svc.freeze(round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min")
    svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert not (rdir / "mvp-reference.md").exists()
    state["fail_kind"] = "mvp"
    with pytest.raises(RccError):
        svc.mvp(round_id=rid, conversation_id=cid, owner_key="v_alice")
    state["fail_kind"] = None
    assert env.round_row(rid).state == "awaiting_mvp"
    assert not (rdir / "mvp-reference.md").exists()

    mvp_retry = svc.mvp(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert mvp_retry["state"] == "mvp_written" and (rdir / "mvp-reference.md").is_file()


def test_freeze_validator_failure_cleans_staging_and_preserves_formal_files(env):
    svc, _ = make_service(env, validator_runner=_ok_runner)
    cid, rid = _to_draft(svc, env)
    rdir = get_round_dir(env, rid)
    before = {
        name: (rdir / name).read_bytes()
        for name in ("handoff.md", "handoff.json", "delivery-review.md")
    }
    before_index = _index_bytes(env, rid)

    def bad_validator(round_dir: str, script: str, args: list[str]) -> dict:
        if script == "validate_handoff.py":
            return {"ok": False, "step": script, "timed_out": False, "returncode": 1, "message": "bad"}
        return _ok_runner(round_dir, script, args)

    svc._validator_runner = bad_validator
    with pytest.raises(RccValidatorError) as excinfo:
        svc.freeze(round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min")
    assert "validate_handoff" in excinfo.value.failed
    row = env.round_row(rid)
    assert row.state == "handoff_draft" and row.time_tier is None
    for name, content in before.items():
        assert (rdir / name).read_bytes() == content
    assert _index_bytes(env, rid) == before_index
    assert _staging_dirs(rdir) == []


def test_freeze_with_real_upstream_validators_in_staging_dir(env):
    # validator_runner=None 触发真实 validate_handoff.py / validate_round.py 子进程校验暂存目录
    svc, _ = make_service(env, validator_runner=None)
    cid, rid = _to_draft(svc, env)
    rdir = get_round_dir(env, rid)
    res = svc.freeze(
        round_id=rid,
        conversation_id=cid,
        owner_key="v_alice",
        confirmed=True,
        time_tier="90min",
        scope_note="优先完成核心借阅流程",
    )
    assert res["ok"] is True and res["time_tier"] == "90min"
    row = env.round_row(rid)
    assert row.state == "handoff_frozen" and row.time_tier == "90min"
    assert _sha256_bytes((rdir / "handoff.md").read_bytes()) == row.handoff_md_sha256
    assert _sha256_bytes((rdir / "handoff.json").read_bytes()) == row.handoff_json_sha256
    assert _staging_dirs(rdir) == []


def test_validator_path_commonpath_defense(env):
    svc, _ = make_service(env)
    for good in ("validate_handoff.py", "validate_round.py"):
        p = svc._validator_path(good)
        assert os.path.isfile(p)
        assert os.path.dirname(os.path.realpath(p)).endswith(os.path.join("scripts"))
    for bad in (
        "",
        ".",
        "../SKILL.md",
        "..\\SKILL.md",
        "../../app/main.py",
        "sub/validate_handoff.py",
        "scripts/../../SKILL.md",
    ):
        with pytest.raises(RccStorageError):
            svc._validator_path(bad)


# ----------------------------------------------------------------------
# RCC-ACC-06：显式选择非 RCC 技能且仅有已完成的 RCC 终态轮次时不注入 RCC 指南
# ----------------------------------------------------------------------


@pytest.mark.parametrize("terminal_state", ["awaiting_mvp", "mvp_written"])
def test_rcc_acc_06_terminal_round_explicit_other_skill_skips_rcc_prompt(env, terminal_state):
    svc, _ = make_service(env, validator_runner=_ok_runner)
    cid, rid = _to_awaiting_mvp(svc, env)
    if terminal_state == "mvp_written":
        svc.mvp(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert env.round_row(rid).state == terminal_state

    chat = ConversationChatService(conversation_store_service=None, document_index_service=None)
    messages = [SystemMessage(content="系统提示"), HumanMessage(content="用户输入")]

    with request_owner_scope("v_alice"), request_conversation_scope(cid):
        # 显式选择非 RCC 技能：终态 RCC 轮次不再注入 RCC 提示词
        for other_skill in ("project-guide", "interview-review"):
            out = chat._apply_rcc_active_round(messages, cid, other_skill)
            assert out is messages
            assert all("【当前 RCC 轮次" not in getattr(m, "content", "") for m in out)

        # 空 skill：awaiting_mvp 仅注入精简提示；mvp_written 彻底跳过不再污染普通聊天
        empty_skill_out = chat._apply_rcc_active_round(messages, cid, "")
        if terminal_state == "awaiting_mvp":
            assert len(empty_skill_out) == 3
            assert "【当前 RCC 轮次" in empty_skill_out[1].content
            assert f"- round_id: {rid}" in empty_skill_out[1].content
            assert "主指南 SKILL.md" not in empty_skill_out[1].content
            assert "references/mvp-isolation.md" not in empty_skill_out[1].content
            assert rts.RCC_PROTOCOL_HEADER not in empty_skill_out[1].content
        else:
            assert empty_skill_out is messages

        # 显式 RCC：仍注入当前轮次信息，但不重复拼接 RCC_PROTOCOL_HEADER
        rcc_skill_out = chat._apply_rcc_active_round(messages, cid, rts.RCC_SKILL_NAME)
        assert len(rcc_skill_out) == 3 and f"- round_id: {rid}" in rcc_skill_out[1].content
        assert rts.RCC_PROTOCOL_HEADER not in rcc_skill_out[1].content

    # 非终态轮次即使显式选择其他技能也保持原有注入（不受影响）
    cid2 = env.create_conversation("v_alice")
    svc.start(conversation_id=cid2, owner_key="v_alice")
    with request_owner_scope("v_alice"), request_conversation_scope(cid2):
        active_out = chat._apply_rcc_active_round(messages, cid2, "project-guide")
        assert len(active_out) == 3 and "【当前 RCC 轮次" in active_out[1].content


# ----------------------------------------------------------------------
# P1-3：_message_recap / end_mechanism 草稿暂存自愈 + review 修复 freeze 暂存
# ----------------------------------------------------------------------


def _draft_staging_dirs(rdir: Path) -> list[Path]:
    if not rdir.is_dir():
        return []
    return sorted(p for p in rdir.iterdir() if p.name.startswith(".draft-staging-") and p.is_dir())


def test_p1_3_recap_commit_failure_cleans_staging_and_switch_failure_heals_on_freeze(env, monkeypatch):
    svc, _ = make_service(env, validator_runner=_ok_runner)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice", mode="独立模拟")["round_id"]
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="角色是谁？")
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    rdir = get_round_dir(env, rid)

    # 1) 阶段 3 commit 失败：清理 .draft-staging-*，正式文件零泄漏
    orig_commit = Session.commit
    state = {"fail_once": True}

    def fail_once_commit(self: Session):
        if state["fail_once"] and list(rdir.glob(".draft-staging-*")):
            state["fail_once"] = False
            raise RuntimeError("simulated draft stage-3 commit failure")
        return orig_commit(self)

    monkeypatch.setattr(Session, "commit", fail_once_commit)
    with pytest.raises(RccError):
        svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="我的复述")
    assert env.round_row(rid).state == "recapping"
    assert _draft_staging_dirs(rdir) == []
    assert not (rdir / "handoff.md").exists()
    assert not (rdir / "handoff.json").exists()
    assert not (rdir / "delivery-review.md").exists()

    # 2) 阶段 4 切换中途崩溃：保留 .draft-staging-*；随后直接调用 freeze 自动自愈并冻结成功
    orig_switch = svc._switch_staged_draft_files

    def partial_draft_switch(round_dir: str, staging_dir: str) -> None:
        os.replace(
            os.path.join(staging_dir, "handoff.md"),
            os.path.join(round_dir, "handoff.md"),
        )
        raise OSError("simulated crash after moving handoff.md")

    monkeypatch.setattr(svc, "_switch_staged_draft_files", partial_draft_switch)
    with pytest.raises(RccError) as excinfo:
        svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="我的复述")
    assert "database" in excinfo.value.completed
    assert env.round_row(rid).state == "handoff_draft"
    assert (rdir / "handoff.md").is_file()
    assert not (rdir / "handoff.json").exists()
    assert not (rdir / "delivery-review.md").exists()
    assert len(_draft_staging_dirs(rdir)) == 1

    monkeypatch.setattr(svc, "_switch_staged_draft_files", orig_switch)
    frozen = svc.freeze(
        round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min"
    )
    assert frozen["ok"] is True and frozen["state"] == "handoff_frozen"
    assert (rdir / "handoff.md").is_file()
    assert (rdir / "handoff.json").is_file()
    assert (rdir / "delivery-review.md").is_file()
    assert _draft_staging_dirs(rdir) == []


def test_p1_3_end_mechanism_switch_failure_heals_on_idempotent_retry(env, monkeypatch):
    svc, _ = make_service(env, validator_runner=_ok_runner)
    cid = env.create_conversation("v_alice")
    rid = svc.start(conversation_id=cid, owner_key="v_alice", mode="机制特训")["round_id"]
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="边界是什么？")
    svc.end_clarification(round_id=rid, conversation_id=cid, owner_key="v_alice")
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="机制复述")
    svc.message(round_id=rid, conversation_id=cid, owner_key="v_alice", text="我来讲状态机")
    rdir = get_round_dir(env, rid)

    orig_switch = svc._switch_staged_draft_files

    def fail_switch(round_dir: str, staging_dir: str) -> None:
        raise OSError("simulated crash before replacing draft files")

    monkeypatch.setattr(svc, "_switch_staged_draft_files", fail_switch)
    with pytest.raises(RccError) as excinfo:
        svc.end_mechanism(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert "database" in excinfo.value.completed
    assert env.round_row(rid).state == "handoff_draft"
    assert len(_draft_staging_dirs(rdir)) == 1
    assert not (rdir / "handoff.md").exists()

    # 幂等重试 end_mechanism 自动补齐切换并清理暂存目录
    monkeypatch.setattr(svc, "_switch_staged_draft_files", orig_switch)
    retried = svc.end_mechanism(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert retried["ok"] is True and retried.get("idempotent") is True
    assert (rdir / "handoff.md").is_file()
    assert (rdir / "handoff.json").is_file()
    assert (rdir / "delivery-review.md").is_file()
    assert _draft_staging_dirs(rdir) == []


def test_p1_3_review_repairs_matching_freeze_staging_and_still_rejects_tampering(env, monkeypatch):
    # 1) freeze 阶段 4 中断后直接调用 review → 自动修复并成功复盘
    svc, _ = make_service(env, validator_runner=_ok_runner)
    cid, rid = _to_draft(svc, env)
    rdir = get_round_dir(env, rid)
    orig_switch = svc._switch_staged_freeze_files

    def partial_freeze_switch(round_dir: str, staging_dir: str, md_hash: str, json_hash: str) -> None:
        os.replace(
            os.path.join(staging_dir, "handoff.md"),
            os.path.join(round_dir, "handoff.md"),
        )
        raise OSError("simulated freeze switch crash")

    monkeypatch.setattr(svc, "_switch_staged_freeze_files", partial_freeze_switch)
    with pytest.raises(RccError):
        svc.freeze(
            round_id=rid, conversation_id=cid, owner_key="v_alice", confirmed=True, time_tier="60min"
        )
    assert env.round_row(rid).state == "handoff_frozen"
    assert len(_staging_dirs(rdir)) == 1

    monkeypatch.setattr(svc, "_switch_staged_freeze_files", orig_switch)
    rev = svc.review(round_id=rid, conversation_id=cid, owner_key="v_alice")
    assert rev["ok"] is True and rev["state"] == "awaiting_mvp"
    row = env.round_row(rid)
    assert _sha256_bytes((rdir / "handoff.md").read_bytes()) == row.handoff_md_sha256
    assert _sha256_bytes((rdir / "handoff.json").read_bytes()) == row.handoff_json_sha256
    assert _staging_dirs(rdir) == []

    # 2) 真篡改 handoff 且无匹配暂存目录 → review 依然拒绝
    cid2, rid2 = _to_draft(svc, env)
    rdir2 = get_round_dir(env, rid2)
    svc.freeze(
        round_id=rid2, conversation_id=cid2, owner_key="v_alice", confirmed=True, time_tier="60min"
    )
    (rdir2 / "handoff.md").write_text("tampered content\n", encoding="utf-8")
    with pytest.raises(RccConflictError, match="已被修改"):
        svc.review(round_id=rid2, conversation_id=cid2, owner_key="v_alice")
    assert env.round_row(rid2).state == "handoff_frozen"
