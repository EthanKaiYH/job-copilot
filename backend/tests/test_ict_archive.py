"""ICT 归档子进程：固定参数契约、越界拒绝、超时/失败保持 reviewing 与重试幂等。"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from _ict_fixtures import (  # noqa: F401 - ict_env 是 pytest fixture
    BANK_PATH,
    answer_of,
    load_round,
    make_conversation,
    owner_root_for,
    sha256_file,
    update_round_row,
    wrong_choice_for,
)
from _ict_fixtures import ict_env as _ict_env

from app.services.ict_training_service import IctTrainingService

ict_env = _ict_env
UPSTREAM = BANK_PATH.parents[1]


def _start_one(conv: str, owner: str, *, direction: str = "登记与事件", svc: IctTrainingService | None = None):
    svc = svc or IctTrainingService()
    return svc.start(conv, owner, mode="simulation", directions=[direction], question_count=1)


def _index_rows(path: Path) -> list[dict[str, str]]:
    return list(csv.DictReader(path.read_text(encoding="utf-8-sig").splitlines()))


def test_archive_command_payload_contract_and_cleanup(ict_env, monkeypatch):
    import app.services.ict_training_service as svc_module

    make_conversation("conv_p", "v_p")
    svc = IctTrainingService()
    r = _start_one("conv_p", "v_p")
    rid = r["round"]["round_id"]
    q = r["round"]["questions"][0]
    svc.answer(
        "conv_p", "v_p",
        [{"question_id": q["question_id"], "choice": wrong_choice_for(q), "reasoning": "先看缓存命中"}],
    )

    original_run = svc_module.subprocess.run
    captured: dict = {}

    def wrapper(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = dict(kwargs)
        payload_path = Path(cmd[4])
        captured["payload_path"] = payload_path
        captured["payload_exists_during_run"] = payload_path.is_file()
        captured["payload"] = json.loads(payload_path.read_text(encoding="utf-8"))
        return original_run(cmd, **kwargs)

    monkeypatch.setattr(svc_module.subprocess, "run", wrapper)
    res = svc.submit("conv_p", "v_p")
    assert res["archive"]["status"] == "success"
    assert res["archive_error"] == ""

    cmd = captured["cmd"]
    kwargs = captured["kwargs"]
    owner_root = owner_root_for(ict_env, "v_p").resolve()
    round_dir = owner_root / "rounds" / rid
    expected_script = os.path.realpath(UPSTREAM / "scripts" / "archive_round.py")
    # 固定参数、list 传参、shell=False、超时上限、cwd=本轮目录
    assert isinstance(cmd, list) and all(isinstance(part, str) for part in cmd)
    assert cmd[0] == sys.executable and cmd[1:3] == ["-X", "utf8"]
    assert cmd[3] == expected_script
    assert os.path.realpath(cmd[3]).startswith(os.path.realpath(UPSTREAM / "scripts") + os.sep)
    assert cmd[5:7] == ["--root", str(owner_root)]
    assert kwargs["shell"] is False
    assert kwargs["cwd"] == str(round_dir)
    assert kwargs["timeout"] == 30
    assert kwargs["check"] is False
    assert kwargs.get("capture_output") is True
    assert not kwargs.get("env")  # 不注入额外环境变量
    # 临时 payload 位于 round 目录内，运行期间存在，仅含上游契约的 4 个字段
    payload_path: Path = captured["payload_path"]
    assert captured["payload_exists_during_run"] is True
    assert payload_path.parent == round_dir
    payload = captured["payload"]
    assert set(payload.keys()) == {"round_id", "directions", "questions", "review_markdown"}
    assert payload["round_id"] == rid
    assert payload["directions"] == ["登记与事件"]
    assert payload["questions"] == [{"status": "incorrect", "hinted": False}]
    assert "## 逐题复盘" in payload["review_markdown"]
    assert "先看缓存命中" in payload["review_markdown"]
    # 运行后清理：不残留 payload，产物只有 score.md / index.csv
    assert not payload_path.exists()
    assert sorted(p.name for p in round_dir.iterdir()) == ["score.md"]
    assert sorted(p.name for p in owner_root.iterdir()) == [".code-tracing.lock", "index.csv", "rounds"]
    assert res["archive"]["score_sha256"] == sha256_file(round_dir / "score.md")
    assert res["archive"]["artifacts"][0]["url"] == f"/api/v1/training/ict/rounds/{rid}/artifacts/score.md"
    assert res["archive"]["artifacts"][1]["url"] == f"/api/v1/training/ict/rounds/{rid}/artifacts/index.csv"
    rows = _index_rows(owner_root / "index.csv")
    assert len(rows) == 1 and rows[0]["round_id"] == rid
    row = load_round(rid)
    assert row.state == "completed" and row.active_key is None
    assert row.score_sha256 == res["archive"]["score_sha256"]


def test_archive_script_outside_scripts_dir_is_refused(ict_env, monkeypatch):
    import app.services.ict_training_service as svc_module

    make_conversation("conv_o", "v_o")
    svc = IctTrainingService()
    r = _start_one("conv_o", "v_o")
    rid = r["round"]["round_id"]
    original_constant = svc_module.ICT_ARCHIVE_SCRIPT_RELATIVE_PATH
    real_run = svc_module.subprocess.run
    # 指向 scripts 目录之外但确实存在的文件
    monkeypatch.setattr(svc_module, "ICT_ARCHIVE_SCRIPT_RELATIVE_PATH", "skills/../../app/main.py")
    called = {"n": 0}

    def must_not_run(*args, **kwargs):
        called["n"] += 1
        raise AssertionError("越界脚本不应被调用")

    monkeypatch.setattr(svc_module.subprocess, "run", must_not_run)
    res = svc.submit("conv_o", "v_o")
    assert called["n"] == 0
    assert res["archive"] is None
    assert "越界" in res["archive_error"]
    view = res["round"]
    assert view["state"] == "reviewing" and view["archive"] is None
    assert "越界" in view["archive_error"]
    assert view["reviewed"] is True and view["review"]["summary"]["skipped"] == 1
    assert "判题复盘已生成，但归档失败" in res["message"] and "不要声称已归档" in res["message"]
    row = load_round(rid)
    assert row.state == "reviewing" and row.active_key == "conv_o"
    assert json.loads(row.archive_json)["status"] == "failed"
    assert "越界" in json.loads(row.archive_json)["error"]
    owner_root = owner_root_for(ict_env, "v_o")
    assert not (owner_root / "index.csv").exists()
    assert not (owner_root / "rounds" / rid / "score.md").exists()
    # reviewing 仍算活跃轮次：默认 status 能查到
    st = svc.status("conv_o", "v_o")
    assert st["round"]["round_id"] == rid and st["round"]["state"] == "reviewing"

    # 恢复正确脚本路径后，再次 submit 沿用原轮次并成功完成
    monkeypatch.setattr(svc_module, "ICT_ARCHIVE_SCRIPT_RELATIVE_PATH", original_constant)
    monkeypatch.setattr(svc_module.subprocess, "run", real_run)
    retry_res = svc.submit("conv_o", "v_o")
    assert retry_res["archive"]["status"] == "success" and retry_res["archive_error"] == ""
    assert retry_res["round"]["round_id"] == rid and retry_res["round"]["state"] == "completed"
    assert (owner_root / "rounds" / rid / "score.md").is_file()
    assert len(_index_rows(owner_root / "index.csv")) == 1


def test_archive_owner_root_escape_is_refused(ict_env):
    make_conversation("conv_root", "v_root")
    svc = IctTrainingService()
    r = _start_one("conv_root", "v_root")
    rid = r["round"]["round_id"]
    evil_root = ict_env.tmp_path / "evil_root"
    update_round_row(rid, data_root=str(evil_root))
    res = svc.submit("conv_root", "v_root")
    assert res["archive"] is None
    assert "数据根越界" in res["archive_error"]
    assert res["round"]["state"] == "reviewing"
    assert not evil_root.exists()
    assert not owner_root_for(ict_env, "v_root").exists()
    row = load_round(rid)
    assert row.state == "reviewing" and row.active_key == "conv_root"


def test_archive_timeout_keeps_reviewing_then_retry_completes(ict_env, monkeypatch):
    import app.services.ict_training_service as svc_module

    make_conversation("conv_tm", "v_tm")
    svc = IctTrainingService()
    r = _start_one("conv_tm", "v_tm")
    rid = r["round"]["round_id"]
    q = r["round"]["questions"][0]
    svc.answer("conv_tm", "v_tm", [{"question_id": q["question_id"], "choice": answer_of(q["question_id"])}])

    real_run = svc_module.subprocess.run
    calls = {"n": 0}
    payload_seen: list[Path] = []

    def timeout_first(cmd, **kwargs):
        calls["n"] += 1
        payload_seen.append(Path(cmd[4]))
        if calls["n"] == 1:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 30))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(svc_module.subprocess, "run", timeout_first)
    first = svc.submit("conv_tm", "v_tm")
    assert calls["n"] == 1
    assert first["archive"] is None
    assert "超时" in first["archive_error"]
    view = first["round"]
    assert view["state"] == "reviewing" and view["archive_error"]
    assert view["reviewed"] is True
    assert view["review"]["summary"]["correct"] == 1
    summary_before = view["review"]["summary"]
    md_before = view["review"]["review_markdown"]
    row = load_round(rid)
    assert row.state == "reviewing" and row.active_key == "conv_tm"
    assert json.loads(row.archive_json)["status"] == "failed"
    owner_root = owner_root_for(ict_env, "v_tm")
    assert not (owner_root / "index.csv").exists()
    assert not (owner_root / "rounds" / rid / "score.md").exists()
    assert not payload_seen[0].exists(), "超时后也要清理临时 payload"
    # reviewing 轮次仍是活跃轮次，同会话不能再开新轮
    from app.services.ict_training_service import IctConflict

    with pytest.raises(IctConflict):
        svc.start("conv_tm", "v_tm", mode="single", question_id="T01")

    second = svc.submit("conv_tm", "v_tm")
    assert calls["n"] == 2
    assert second["archive_error"] == "" and second["archive"]["status"] == "success"
    assert second["round"]["round_id"] == rid and second["round"]["state"] == "completed"
    assert second["review"]["summary"] == summary_before
    assert second["review"]["review_markdown"] == md_before
    assert second["archive"]["score_sha256"] == sha256_file(owner_root / "rounds" / rid / "score.md")
    rows = _index_rows(owner_root / "index.csv")
    assert len(rows) == 1 and rows[0]["round_id"] == rid
    row = load_round(rid)
    assert row.state == "completed" and row.active_key is None and row.completed_at is not None
    assert row.score_sha256 == second["archive"]["score_sha256"]
    assert row.answers_json  # 首答与判分保持不变
    # 第三次 submit 幂等：不再执行脚本
    third = svc.submit("conv_tm", "v_tm")
    assert calls["n"] == 2
    assert third["archive"]["score_sha256"] == second["archive"]["score_sha256"]
    assert len(_index_rows(owner_root / "index.csv")) == 1


def test_archive_nonzero_exit_is_reported_and_keeps_reviewing(ict_env, monkeypatch):
    import app.services.ict_training_service as svc_module

    make_conversation("conv_nz", "v_nz")
    svc = IctTrainingService()
    r = _start_one("conv_nz", "v_nz")
    rid = r["round"]["round_id"]
    original_run = svc_module.subprocess.run

    def failing(cmd, **kwargs):
        return subprocess.CompletedProcess(args=cmd, returncode=2, stdout="", stderr="boom: disk full\nline2")

    monkeypatch.setattr(svc_module.subprocess, "run", failing)
    res = svc.submit("conv_nz", "v_nz")
    assert res["archive"] is None
    assert "exit=2" in res["archive_error"] and "boom: disk full" in res["archive_error"]
    assert "\n" not in res["archive_error"]
    assert res["round"]["state"] == "reviewing"
    assert res["round"]["reviewed"] is True
    owner_root = owner_root_for(ict_env, "v_nz")
    assert not (owner_root / "index.csv").exists()
    assert not (owner_root / "rounds" / rid / "score.md").exists()
    assert list((owner_root / "rounds" / rid).glob("archive_payload_*.json")) == []
    row = load_round(rid)
    assert json.loads(row.archive_json)["status"] == "failed" and "exit=2" in row.archive_json

    # 恢复后重试成功
    monkeypatch.setattr(svc_module.subprocess, "run", original_run)
    ok = svc.submit("conv_nz", "v_nz")
    assert ok["archive"]["status"] == "success" and ok["round"]["state"] == "completed"
    assert len(_index_rows(owner_root / "index.csv")) == 1


def test_archive_returned_path_escape_is_refused(ict_env, monkeypatch):
    import app.services.ict_training_service as svc_module

    make_conversation("conv_rp", "v_rp")
    svc = IctTrainingService()
    r = _start_one("conv_rp", "v_rp")
    rid = r["round"]["round_id"]
    owner_root = owner_root_for(ict_env, "v_rp")
    outside = ict_env.tmp_path / "outside-score.md"

    def fake_success(cmd, **kwargs):
        stdout = json.dumps(
            {
                "round_id": rid,
                "report_path": str(outside),
                "index_path": str(owner_root / "index.csv"),
            }
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(svc_module.subprocess, "run", fake_success)
    res = svc.submit("conv_rp", "v_rp")
    assert res["archive"] is None
    assert "路径越界" in res["archive_error"]
    assert res["round"]["state"] == "reviewing"
    assert not outside.exists() and not (owner_root / "index.csv").exists()
    assert not (owner_root / "rounds" / rid / "score.md").exists()
    assert json.loads(load_round(rid).archive_json)["status"] == "failed"

    # 脚本返回的 round_id 不一致也算失败
    def wrong_round(cmd, **kwargs):
        stdout = json.dumps(
            {
                "round_id": "20990101-000000-deadbeef",
                "report_path": str(owner_root / "rounds" / rid / "score.md"),
                "index_path": str(owner_root / "index.csv"),
            }
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(svc_module.subprocess, "run", wrong_round)
    res2 = svc.submit("conv_rp", "v_rp")
    assert res2["archive"] is None and res2["round"]["state"] == "reviewing"
    assert "路径越界" in res2["archive_error"] or "不一致" in res2["archive_error"]


def test_archive_stdout_garbage_is_refused(ict_env, monkeypatch):
    import app.services.ict_training_service as svc_module

    make_conversation("conv_gb", "v_gb")
    svc = IctTrainingService()
    _start_one("conv_gb", "v_gb")
    original_run = svc_module.subprocess.run

    def garbage(cmd, **kwargs):
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="not-json\n", stderr="")

    monkeypatch.setattr(svc_module.subprocess, "run", garbage)
    res = svc.submit("conv_gb", "v_gb")
    assert res["archive"] is None and "无法解析" in res["archive_error"]
    assert res["round"]["state"] == "reviewing" and res["round"]["reviewed"] is True
    monkeypatch.setattr(svc_module.subprocess, "run", original_run)
    ok = svc.submit("conv_gb", "v_gb")
    assert ok["archive"]["status"] == "success"


def test_two_single_rounds_export_appends_index_and_preserves_first_score(ict_env):
    make_conversation("conv_two", "v_two")
    svc = IctTrainingService()
    r1 = svc.start("conv_two", "v_two", mode="single", question_id="T01")
    rid1 = r1["round"]["round_id"]
    svc.answer("conv_two", "v_two", [{"question_id": "T01", "choice": wrong_choice_for(r1["round"]["questions"][0])}])
    r2 = svc.start("conv_two", "v_two", mode="single", question_id="T03")
    rid2 = r2["round"]["round_id"]
    svc.answer("conv_two", "v_two", [{"question_id": "T03", "choice": answer_of("T03")}])
    owner_root = owner_root_for(ict_env, "v_two")
    assert not owner_root.exists(), "单题练习默认都不落盘"

    # 先导出最近一轮（无 round_id → 回落到最近一轮）
    exp2 = svc.submit("conv_two", "v_two", export=True)
    assert exp2["round"]["round_id"] == rid2 and exp2["archive"]["status"] == "success"
    # 再按 round_id 导出更早一轮
    exp1 = svc.submit("conv_two", "v_two", round_id=rid1, export=True)
    assert exp1["round"]["round_id"] == rid1 and exp1["archive"]["status"] == "success"
    score1 = owner_root / "rounds" / rid1 / "score.md"
    sha1 = sha256_file(score1)
    assert exp1["archive"]["score_sha256"] == sha1
    rows = _index_rows(owner_root / "index.csv")
    # index.csv 按 (finished_at, round_id) 排序；同秒归档时按随机 round_id 兜底排序，不假设先后
    assert [row["round_id"] for row in rows] and {row["round_id"] for row in rows} == {rid1, rid2}
    assert len(rows) == 2
    accuracy_by_round = {row["round_id"]: row["accuracy"] for row in rows}
    assert accuracy_by_round == {rid1: "0.0%", rid2: "100.0%"}

    # 再次导出第一轮：内容一致、sha 不变、index 不重复追加
    again = svc.submit("conv_two", "v_two", round_id=rid1, export=True)
    assert again["archive"]["score_sha256"] == sha1
    assert sha256_file(score1) == sha1
    assert len(_index_rows(owner_root / "index.csv")) == 2
    assert load_round(rid1).score_sha256 == sha1
    assert load_round(rid1).active_key is None and load_round(rid2).active_key is None


def test_archive_failure_does_not_create_index_or_score(ict_env, monkeypatch):
    """归档失败时 owner 目录不得出现 index.csv / score.md。"""
    import app.services.ict_training_service as svc_module

    make_conversation("conv_nf", "v_nf")
    svc = IctTrainingService()
    r = _start_one("conv_nf", "v_nf")
    rid = r["round"]["round_id"]

    def crash(cmd, **kwargs):
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="traceback...")

    monkeypatch.setattr(svc_module.subprocess, "run", crash)
    res = svc.submit("conv_nf", "v_nf")
    assert res["archive"] is None and res["round"]["state"] == "reviewing"
    owner_root = owner_root_for(ict_env, "v_nf")
    assert not (owner_root / "index.csv").exists()
    assert not (owner_root / "rounds" / rid / "score.md").exists()
    # 预检失败（数据根越界）同样不产生产物目录
    make_conversation("conv_nf2", "v_nf2")
    r2 = _start_one("conv_nf2", "v_nf2")
    update_round_row(r2["round"]["round_id"], data_root=str(ict_env.tmp_path / "evil2"))
    monkeypatch.undo()
    res2 = svc.submit("conv_nf2", "v_nf2")
    assert res2["round"]["state"] == "reviewing" and "数据根越界" in res2["archive_error"]
    assert not owner_root_for(ict_env, "v_nf2").exists()