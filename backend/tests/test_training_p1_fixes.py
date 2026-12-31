"""RCC/ICT P1 回归测试：同会话互斥与跳过无关 RAG/校验（P1-2）、删会话级联清理（P1-5）。"""

from __future__ import annotations

import csv
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from sqlalchemy import create_engine, select
from sqlalchemy.orm import scoped_session, sessionmaker

from _ict_fixtures import answer_of, wrong_choice_for
from rcc_test_utils import FakeRccLLM, default_card

from app.core import security
from app.core.config import settings
from app.core.model_scope import request_conversation_scope
from app.core.ownership import request_owner_scope
from app.repositories import (
    Base,
    Conversation,
    DatabaseManager,
    IctRound,
    RccRound,
)
from app.services import conversation_chat_service as ccs
from app.services import rcc_training_service as rts
from app.services.conversation_chat_service import ConversationChatService
from app.services.ict_training_service import (
    IctConflict,
    IctTrainingService,
    owner_hash_for,
)
from app.services.rcc_training_service import RccConflictError, RccTrainingService
from app.utils import ResourceUtils

RESOURCES_ROOT = Path(__file__).resolve().parents[1] / "resources"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    import app.main  # noqa: F401 - 确保所有表注册进 Base.metadata
    from app.main import app

    db_path = tmp_path / "p1_fixes.db"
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
        }
    finally:
        for c in clients:
            c.close()
        factory.remove()
        for name, value in saved_dm.items():
            setattr(DatabaseManager, name, value)
        ResourceUtils._RESOURCE_PATH = saved_resources
        engine.dispose()


def _create_conv(client: TestClient) -> str:
    resp = client.post("/api/v1/conversation/create", json={"title": "P1 回归"}).json()
    assert resp["code"] == "success"
    return resp["data"]["conversation_id"]


def _register(client: TestClient, username: str) -> dict:
    resp = client.post(
        "/api/v1/user/register", json={"username": username, "password": "password123"}
    ).json()
    assert resp["code"] == "success", resp
    return resp["data"]


def _parse_csv(raw_bytes: bytes) -> list[dict[str, str]]:
    text = raw_bytes.decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text, newline="")))


def _ok_validators(self, round_dir):
    return [{"ok": True}, {"ok": True}]


# ----------------------------------------------------------------------
# P1-2：同会话 RCC/ICT 互斥 + 终态去污染 + 训练期跳过 RAG 与事实校验
# ----------------------------------------------------------------------


def test_p1_2_same_session_mutual_exclusion_and_terminal_allowed(env, monkeypatch):
    client = env["make_client"]()
    user = _register(client, "mutex_user")
    owner = user["owner_key"]
    c_ict = _create_conv(client)
    c_rcc = _create_conv(client)

    llm = FakeRccLLM()
    monkeypatch.setattr(RccTrainingService, "_run_validators", _ok_validators)
    rcc_svc = RccTrainingService(data_root=str(env["rcc_root"]), llm_caller=llm)
    ict_svc = IctTrainingService()

    # 1) c_ict 有活跃 ICT：RCC start/resume 被拦截
    ict_r1 = ict_svc.start(c_ict, owner, mode="single", question_id="T01")
    ict_rid1 = ict_r1["round"]["round_id"]
    with pytest.raises(RccConflictError, match="进行中的 ICT 训练"):
        rcc_svc.start(conversation_id=c_ict, owner_key=owner)

    # c_rcc 有活跃 RCC：RCC resume 到 c_ict 被拦截；ICT start/retry/resume 到 c_rcc 被拦截
    rcc_r1 = rcc_svc.start(conversation_id=c_rcc, owner_key=owner)
    rcc_rid1 = rcc_r1["round_id"]
    with pytest.raises(RccConflictError, match="进行中的 ICT 训练"):
        rcc_svc.resume(round_id=rcc_rid1, owner_key=owner, conversation_id=c_ict)
    with pytest.raises(IctConflict, match="进行中的 RCC 训练"):
        ict_svc.start(c_rcc, owner, mode="single", question_id="T01")
    with pytest.raises(IctConflict, match="进行中的 RCC 训练"):
        ict_svc.resume(c_rcc, owner, ict_rid1)

    # 2) 完成 c_ict（含错题），验证在仍有活跃 RCC 的 c_rcc 上 retry 也被拦截，而在 c_ict 上完成态允许开 RCC
    q = ict_r1["round"]["questions"][0]
    ict_svc.answer(c_ict, owner, [{"question_id": q["question_id"], "choice": wrong_choice_for(q)}])
    with pytest.raises(IctConflict, match="进行中的 RCC 训练"):
        ict_svc.retry(c_rcc, owner, parent_round_id=ict_rid1)

    # c_ict 已 completed → 允许在同一会话开 RCC，再推进到 awaiting_mvp 后又允许开新 ICT
    rcc_r2 = rcc_svc.start(conversation_id=c_ict, owner_key=owner)
    rcc_rid2 = rcc_r2["round_id"]
    rcc_svc.end_clarification(round_id=rcc_rid2, conversation_id=c_ict, owner_key=owner)
    rcc_svc.message(round_id=rcc_rid2, conversation_id=c_ict, owner_key=owner, text="复述")
    rcc_svc.freeze(round_id=rcc_rid2, conversation_id=c_ict, owner_key=owner, confirmed=True, time_tier="60min")
    rev = rcc_svc.review(round_id=rcc_rid2, conversation_id=c_ict, owner_key=owner)
    assert rev["state"] == "awaiting_mvp"

    # RCC 终态 awaiting_mvp 不阻断同会话新开 ICT；同时验证 awaiting_mvp 在活跃 ICT 下不再注入提示
    ict_r2 = ict_svc.start(c_ict, owner, mode="single", question_id="T03")
    assert ict_r2["round"]["state"] == "answering"
    chat = ConversationChatService(conversation_store_service=None, document_index_service=None)
    msgs = [SystemMessage(content="sys"), HumanMessage(content="hi")]
    with request_owner_scope(owner), request_conversation_scope(c_ict):
        assert chat._apply_rcc_active_round(msgs, c_ict, "") is msgs

    # 完成新 ICT 后，验证 RCC 显式技能不会重复拼 RCC_PROTOCOL_HEADER
    ict_svc.answer(c_ict, owner, [{"question_id": "T03", "choice": answer_of("T03")}])
    with request_owner_scope(owner), request_conversation_scope(c_ict):
        explicit_skill = chat._apply_skill(msgs, rts.RCC_SKILL_NAME)
        active_rcc = chat._apply_rcc_active_round(msgs, c_ict, rts.RCC_SKILL_NAME)
        assert rts.RCC_PROTOCOL_HEADER in explicit_skill[1].content
        assert rts.RCC_PROTOCOL_HEADER not in active_rcc[1].content
        # 未选 skill 时 awaiting_mvp 只给精简提示
        concise = chat._apply_rcc_active_round(msgs, c_ict, "")
        assert len(concise) == 3 and f"- round_id: {rcc_rid2}" in concise[1].content
        assert "主指南 SKILL.md" not in concise[1].content
        assert "references/mvp-isolation.md" not in concise[1].content
        # mvp_written 后未选 skill 彻底跳过
        rcc_svc.mvp(round_id=rcc_rid2, conversation_id=c_ict, owner_key=owner)
        assert chat._apply_rcc_active_round(msgs, c_ict, "") is msgs


def test_p1_2_training_skips_rag_and_verification(env, monkeypatch):
    client = env["make_client"]()
    user = _register(client, "rag_skip_user")
    owner = user["owner_key"]
    cid = _create_conv(client)
    llm = FakeRccLLM()
    rcc_svc = RccTrainingService(data_root=str(env["rcc_root"]), llm_caller=llm)

    class FakeStore:
        def ensure_conversation_writable(self, cid, owner_key):
            return None

        def get_conversation_summary(self, cid):
            return ("", 0)

        def get_messages_after(self, cid, after_id):
            return []

        def begin_turn(self, cid, content, mode):
            return {"message_id": "m1"}

        def append_assistant(self, *args, **kwargs):
            return {"assistant_message_id": "a1"}

        def get_conversation_detail(self, cid, owner_key):
            return {"conversation_id": cid, "messages": []}

    class FakeDocIndex:
        def __init__(self):
            self.calls = 0

        def get_context_with_details(self, cid, query, limit=4):
            self.calls += 1
            return {
                "context": "无关文档片段",
                "documents": [{"name": "resume.pdf", "snippet": "old"}],
            }

    class FakeVerify:
        def __init__(self):
            self.calls = 0

        def generate_verification_report(self, answer, context, source_docs):
            self.calls += 1
            return {"verification": {"ok": True}, "cited_answer": answer + " [1]"}

    class FakeRunService:
        def start_run(self, cid, owner_key):
            return {"run_id": "run_1"}

        def finish_run(self, *args, **kwargs):
            return {"status": "completed", "discarded": 0, "pending": []}

        def abandon_run(self, *args, **kwargs):
            return None

        def poll_pending(self, *args, **kwargs):
            return []

        def pending_messages(self, *args, **kwargs):
            return []

        def mark_applied(self, *args, **kwargs):
            return None

    monkeypatch.setattr(ccs, "build_chat_llm", lambda **kwargs: MagicMock())
    store = FakeStore()
    doc_index = FakeDocIndex()
    verifier = FakeVerify()
    chat = ConversationChatService(
        conversation_store_service=store,
        document_index_service=doc_index,
        context_verification_service=verifier,
        agent_run_service=FakeRunService(),
    )

    with request_owner_scope(owner), request_conversation_scope(cid):
        # 1) 显式选择 RCC/ICT 技能：跳过 RAG 检索
        _, _, _, _, ctx_rcc, docs_rcc, _ = chat._prepare_chat(
            cid, "开始独立模拟", "agent", [], rts.RCC_SKILL_NAME
        )
        assert ctx_rcc == "" and docs_rcc == [] and doc_index.calls == 0

        _, _, _, _, ctx_ict, docs_ict, _ = chat._prepare_chat(
            cid, "开始二面模拟", "agent", [], "interview-code-tracing"
        )
        assert ctx_ict == "" and docs_ict == [] and doc_index.calls == 0

        # 2) 普通非训练会话：正常检索 RAG
        _, _, _, _, ctx_normal, docs_normal, _ = chat._prepare_chat(cid, "我项目指标是什么", "agent", [], "")
        assert ctx_normal == "无关文档片段" and len(docs_normal) == 1 and doc_index.calls == 1

        # 3) 不选 skill，但本轮触发了 rcc_training_tool / ict_training_tool：chat() 跳过校验与 sources
        def fake_invoke_agent(messages, query="", budget=None, called_tools=None):
            if called_tools is not None:
                called_tools.add("ict_training_tool")
            return "已开局", [], []

        monkeypatch.setattr(chat, "_invoke_agent", fake_invoke_agent)
        res = chat.chat(cid, "来一轮代码推演", mode="agent", skill="")
        assert res["sources"] == [] and res["verification"] is None and verifier.calls == 0

        # 4) 不选 skill，chat_stream() 命中 rcc_training_tool：不发 sources 与 verification
        responses = iter([
            SimpleNamespace(content="", tool_calls=[{"id": "tc1", "name": "rcc_training_tool", "args": {"action": "start"}}], usage_metadata=None),
            SimpleNamespace(content="已开始训练", tool_calls=[], usage_metadata=None),
        ])
        monkeypatch.setattr(
            chat,
            "_stream_first_round",
            lambda messages, first, gate=None: first.update(
                streamed="",
                merged=AIMessage(content="", tool_calls=[{"id": "tc1", "name": "rcc_training_tool", "args": {"action": "start"}}]),
                interrupted=False,
            ) or iter([]),
        )
        monkeypatch.setattr(chat, "_execute_tool_call", lambda tc, budget=None: ('{"ok": true}', False))
        monkeypatch.setattr(
            chat,
            "_get_agent_llm",
            lambda: SimpleNamespace(invoke=lambda msgs: next(responses)),
        )
        # 第二次调 invoke 返回最终文本
        next(responses)
        monkeypatch.setattr(
            chat,
            "_get_agent_llm",
            lambda: SimpleNamespace(invoke=lambda msgs: AIMessage(content="已开始训练")),
        )
        events = list(chat.chat_stream(cid, "开始需求澄清", mode="agent", skill=""))
        event_names = [e["event"] for e in events]
        assert "sources" not in event_names
        assert "verification" not in event_names
        assert verifier.calls == 0

        # 5) 会话存在活跃 RCC 轮次时，不传 skill 也跳过 RAG 检索
        rcc_svc.start(conversation_id=cid, owner_key=owner)
        calls_before = doc_index.calls
        _, _, _, _, ctx_active, docs_active, _ = chat._prepare_chat(cid, "取消规则呢？", "agent", [], "")
        assert ctx_active == "" and docs_active == [] and doc_index.calls == calls_before


# ----------------------------------------------------------------------
# P1-5：删除会话级联清理 rcc_rounds / ict_rounds 与磁盘产物（含 ICT index.csv 锁）
# ----------------------------------------------------------------------


def test_p1_5_delete_conversation_cascades_rcc_ict_and_keeps_ict_archive_healthy(env, monkeypatch):
    client = env["make_client"]()
    user = _register(client, "del_user")
    owner = user["owner_key"]
    cid_del = _create_conv(client)
    cid_keep = _create_conv(client)

    llm = FakeRccLLM()
    monkeypatch.setattr(RccTrainingService, "_run_validators", _ok_validators)
    rcc_svc = RccTrainingService(data_root=str(env["rcc_root"]), llm_caller=llm)
    ict_svc = IctTrainingService()

    # cid_del：先完成并归档一轮 ICT（终态不阻断），再开一轮 RCC（同会话含两种训练记录）
    ict_del_r = ict_svc.start(cid_del, owner, mode="simulation", directions=["登记与事件"], question_count=1)
    ict_del = ict_del_r["round"]["round_id"]
    assert ict_svc.submit(cid_del, owner)["archive"]["status"] == "success"
    rcc_del = rcc_svc.start(conversation_id=cid_del, owner_key=owner)["round_id"]

    # cid_keep：一轮 RCC（同 owner 共享 index.csv，验证删除 cid_del 后保留 cid_keep 行）
    card2 = default_card()
    card2["domain"] = "科研设备预约"
    llm.card = card2
    rcc_keep = rcc_svc.start(conversation_id=cid_keep, owner_key=owner)["round_id"]

    with DatabaseManager.get_owned_session() as session:
        rcc_del_row = session.scalar(select(RccRound).where(RccRound.round_id == rcc_del))
        ict_del_row = session.scalar(select(IctRound).where(IctRound.round_id == ict_del))
        rcc_del_dir = Path(rcc_del_row.data_root) / rcc_del_row.round_relpath
        rcc_index = Path(rcc_del_row.data_root) / rcc_del_row.owner_hash / "index.csv"
        ict_owner_root = Path(ict_del_row.data_root)
        ict_del_dir = ict_owner_root / "rounds" / ict_del
        ict_index = ict_owner_root / "index.csv"
        assert rcc_del_dir.is_dir() and ict_del_dir.is_dir()
        assert ict_owner_root == (env["ict_root"] / owner_hash_for(owner)).resolve()

    # 调用 HTTP 删除接口：响应体不得泄漏任何内部字段或路径
    resp = client.post("/api/v1/conversation/delete", json={"conversation_id": cid_del}).json()
    assert resp["code"] == "success"
    assert resp["data"] == {"conversation_id": cid_del}
    raw_resp = str(resp)
    assert str(env["rcc_root"]) not in raw_resp
    assert str(env["ict_root"]) not in raw_resp
    assert "owner_hash" not in raw_resp and "data_root" not in raw_resp and "_cleanup" not in raw_resp

    # DB 行已全部清除；磁盘目录已删除；RCC index.csv 仅保留 rcc_keep；ICT index.csv 移除 ict_del 且保留 BOM
    with DatabaseManager.get_owned_session() as session:
        assert session.scalar(select(Conversation).where(Conversation.conversation_id == cid_del)) is None
        assert session.scalar(select(RccRound).where(RccRound.round_id == rcc_del)) is None
        assert session.scalar(select(IctRound).where(IctRound.round_id == ict_del)) is None
        assert session.scalar(select(RccRound).where(RccRound.round_id == rcc_keep)) is not None

    assert not rcc_del_dir.exists()
    assert not ict_del_dir.exists()
    rcc_idx_rows = _parse_csv(rcc_index.read_bytes())
    assert [r["round_id"] for r in rcc_idx_rows] == [rcc_keep]
    ict_idx_raw = ict_index.read_bytes()
    assert ict_idx_raw.startswith(b"\xef\xbb\xbf")
    assert _parse_csv(ict_idx_raw) == []

    # 关键验证：同一用户在新会话再跑一轮 ICT 并交卷归档，上游 archive_round.py 必须 100% 成功！
    cid_new = _create_conv(client)
    ict_new_r = ict_svc.start(cid_new, owner, mode="simulation", directions=["登记与事件"], question_count=1)
    ict_new = ict_new_r["round"]["round_id"]
    sub_new = ict_svc.submit(cid_new, owner)
    assert sub_new["archive"]["status"] == "success", sub_new
    assert sub_new["archive_error"] == ""
    final_rows = _parse_csv(ict_index.read_bytes())
    assert [r["round_id"] for r in final_rows] == [ict_new]

    # 越界清理元数据必须被安全忽略，不删除外部目录
    outside = env["tmp_path"] / "must-stay"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("ok", encoding="utf-8")
    rcc_svc.cleanup_deleted_rounds([
        {"round_id": "rcc_escape", "data_root": str(env["rcc_root"]), "owner_hash": owner_hash_for(owner), "round_relpath": "../../must-stay"}
    ])
    ict_svc.cleanup_deleted_rounds([
        {"round_id": "20261231-000000-deadbeef", "data_root": str(outside), "owner_hash": owner_hash_for(owner)}
    ])
    assert sentinel.is_file()
