"""Linux 离线容量回归。仅在独立进程运行，临时 SQLite、模拟外部服务。"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch


def snapshot():
    proc = Path("/proc/self/status").read_text().splitlines()
    values = {line.split(":")[0]: int(line.split()[1]) for line in proc
              if line.startswith(("VmRSS:", "VmHWM:", "Threads:"))}
    return {"rss_mib": round(values["VmRSS"] / 1024, 1),
            "peak_mib": round(values["VmHWM"] / 1024, 1), "threads": values["Threads"]}


def main(root, batches, accounts=False):
    os.environ.update(MYSQL_HOST="127.0.0.1", MYSQL_PORT="1", RESOURCES_ROOT=str(root),
                      DASHSCOPE_API_KEY="sk-disabled", DEEPSEEK_API_KEY="")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from langchain_core.embeddings import Embeddings
    from langchain_core.messages import AIMessage, AIMessageChunk
    from sqlalchemy import create_engine
    from sqlalchemy.orm import scoped_session, sessionmaker

    from app.main import app
    from app.core.config import settings
    from app.core.deps import get_conversation_chat_service
    from app.core.ownership import request_owner_scope
    from app.repositories.mysql_base import Base, DatabaseManager

    class Vectors(Embeddings):
        def embed_documents(self, texts):
            return [self.embed_query(t) for t in texts]

        def embed_query(self, text):
            return [1.0] + [0.0] * 1023

    class Model:
        def stream(self, messages):
            yield AIMessageChunk(content="", tool_calls=[{"name": "probe", "args": {}, "id": "t"}])

        def invoke(self, messages):
            return AIMessage(content="离线回答" * 100)

    settings.builtin_kb_enabled = settings.public_index_enabled = settings.rag_hyde_enabled = False
    settings.rerank_strategy = "rrf"
    settings.history_compress_trigger_messages = 12
    engine = create_engine(f"sqlite:///{root}/test.db", connect_args={"timeout": 15})
    Base.metadata.create_all(engine)
    DatabaseManager._session_factory = scoped_session(sessionmaker(bind=engine, expire_on_commit=False))
    # 使用无状态替身，避免 Mock 记录每次数据库访问导致基线随轮数增长。
    with patch.object(DatabaseManager, "ensure_tables", classmethod(lambda cls: None)):
        chat = get_conversation_chat_service()
        store = chat.conversation_store_service
        index = chat.document_index_service
        index._get_conversation_index_dir = lambda cid: str(root / cid)
        index.embeddings = Vectors()
        model = Model()
        with patch("app.services.conversation_chat_service.build_chat_llm", return_value=model):
            chat._ensure_initialized()
        chat._get_agent_llm = lambda: model
        chat._apply_profile = lambda messages, cid: messages
        chat.tool_dic = {"probe": SimpleNamespace(invoke=lambda args: "离线工具返回" * 100)}
        chat.context_verification_service.generate_verification_report = (
            lambda answer, *args: {"verification": {}, "cited_answer": answer}
        )
        print(json.dumps({"routes": len(app.routes), "initial": snapshot()}), flush=True)
        barrier = Barrier(2)

        identities = [("*", None)] * 2
        if accounts:
            from app.services.user_account_service import get_user_account_service
            from app.core.security import decode_user
            import secrets

            users = get_user_account_service()
            identities = []
            for number in range(2):
                data, token = users.authenticate(
                    f"bench_{number}", secrets.token_urlsafe(24), "", register=True,
                )
                identities.append((data["owner_key"], token))

        def turn(item):
            cid, owner, token = item
            try:
                if token:
                    assert users.resolve(token, decode_user(token))["owner_key"] == owner
                with request_owner_scope(owner):
                    barrier.wait(timeout=15)
                    events = list(chat.chat_stream(cid, "项目经历", "agent", []))
                    names = [event["event"] for event in events]
                    for required in ("tool_status", "sources", "done", "verification"):
                        assert required in names, names
                    sources = next(e["data"]["sources"] for e in events if e["event"] == "sources")
                    assert {doc["source_name"] for doc in sources} == {f"{cid}.txt"}
                    done = next(e["data"] for e in events if e["event"] == "done")
                    assert not done.get("degraded") and done["answer"] == "离线回答" * 100
            finally:
                DatabaseManager.remove_session()

        started = time.monotonic()
        with ThreadPoolExecutor(2) as pool:
            for batch in range(batches):
                ids = []
                for owner, token in identities:
                    cid = store.create_conversation(owner_key=owner)["conversation_id"]
                    ids.append((cid, owner, token))
                    path = root / (cid + ".txt")
                    text = "".join(f"项目经历 {i} Python 数据库检索和接口实现。" for i in range(800))
                    path.write_text(text, encoding="utf-8")
                    doc = store.bind_document(cid, {
                        "document_id": cid, "original_name": path.name, "stored_name": path.name,
                        "stored_path": str(path), "parsed_text_path": str(path),
                        "file_type": "txt", "char_count": len(text),
                    }, status="indexed")
                    index.rebuild_conversation_index(cid, [doc])
                for _ in range(5):
                    list(pool.map(turn, ids))
                for cid, owner, _ in ids:
                    assert store.get_conversation_detail(cid, owner_key=owner)["message_count"] == 10
                print(json.dumps({"turns": (batch + 1) * 10, **snapshot()}), flush=True)
        print(json.dumps({"elapsed_s": round(time.monotonic() - started, 2)}))
        DatabaseManager.remove_session()
    engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batches", type=int, default=10, help="每批 2 个会话，共 10 轮")
    parser.add_argument("--accounts", action="store_true", help="使用两个独立普通账号，逐轮验证登录态")
    args = parser.parse_args()
    if args.batches < 1:
        parser.error("--batches 必须为正数")
    with tempfile.TemporaryDirectory() as folder:
        main(Path(folder), args.batches, args.accounts)
