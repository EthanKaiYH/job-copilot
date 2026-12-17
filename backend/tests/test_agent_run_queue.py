"""提问提前落库 + 运行中追加队列的行为测试。

两件事放在一个文件里，因为它们共享同一个前提：**一轮问答不再只有一问一答**。
先证明"提问在生成前就写下去了、顺序仍然对"，再证明"追加指令能幂等地进队列、
并且不会掉进'任务已结束但指令还在 pending'的黑洞"。

DB 用 SQLite 内存库替换（同 test_ownership_isolation）：这两层都是纯 SQL 行为，
起真 MySQL 不会多测出什么，反而让单测依赖网络。
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

from app.repositories.mysql_base import Base, DatabaseManager

_TEST_DB_URL = "sqlite:///file:agent_run_test?mode=memory&cache=shared&uri=true"


@pytest.fixture(scope="module")
def engine():
    engine = create_engine(_TEST_DB_URL, future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture(scope="module", autouse=True)
def _patch_db(engine):
    factory = scoped_session(
        sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    )
    original_get = DatabaseManager.__dict__["get_session"]
    original_ensure = DatabaseManager.__dict__["ensure_tables"]
    original_remove = DatabaseManager.__dict__["remove_session"]

    DatabaseManager.get_session = classmethod(lambda cls: factory())
    DatabaseManager.ensure_tables = classmethod(lambda cls: None)
    DatabaseManager.remove_session = classmethod(lambda cls: factory.remove())
    try:
        yield
    finally:
        DatabaseManager.get_session = original_get
        DatabaseManager.ensure_tables = original_ensure
        DatabaseManager.remove_session = original_remove
        factory.remove()


@pytest.fixture(autouse=True)
def _clear_db(engine):
    from sqlalchemy import inspect

    # 只删这个 engine 上真建出来的表：`Base.metadata` 是全进程共享的，
    # 其他测试模块后导入的模型（如 knowledge_entries）会晚于这里建表，
    # 直接遍历 metadata 会撞 "no such table"
    existing = set(inspect(engine).get_table_names())
    with engine.connect() as connection:
        for table in reversed(Base.metadata.sorted_tables):
            if table.name in existing:
                connection.execute(table.delete())
        connection.commit()
    yield


@pytest.fixture()
def store():
    from app.services.conversation_store_service import ConversationStoreService

    return ConversationStoreService()


@pytest.fixture()
def run_service():
    from app.services.agent_run_service import AgentRunService

    return AgentRunService()


@pytest.fixture()
def conversation_id(store):
    return store.create_conversation(owner_key="*")["conversation_id"]


def _messages(store, conversation_id):
    return store.get_conversation_detail(conversation_id, owner_key="*")["messages"]


# ---------------------------------------------------------------------------
# 提问提前落库
# ---------------------------------------------------------------------------


class TestTurnSplit:
    def test_user_message_written_before_answer(self, store, conversation_id):
        """生成前就能在历史里查到提问，回答写完后顺序仍是「提问 → 回答」。"""
        turn = store.begin_turn(conversation_id, "帮我看看这个 JD", "agent")

        pending = _messages(store, conversation_id)
        assert [item["role"] for item in pending] == ["user"]
        assert pending[0]["message_id"] == turn["message_id"]

        store.append_assistant(conversation_id, "好的，先说结论", "agent")

        final = _messages(store, conversation_id)
        assert [item["role"] for item in final] == ["user", "assistant"]
        # 顺序靠自增 id，前置写入是唯一能保证它排在后面的办法
        assert final[0]["id"] < final[1]["id"]

    def test_message_count_and_title_follow_the_question(self, store, conversation_id):
        store.begin_turn(conversation_id, "帮我把项目经历改写成量化版本", "agent")
        detail = store.get_conversation_detail(conversation_id, owner_key="*")
        assert detail["message_count"] == 1
        # 标题取提问前 20 字，而不是等回答写完（回答可能是空的/报错的）
        assert detail["title"] == "帮我把项目经历改写成量化版本"[:20]

        store.append_assistant(conversation_id, "已经改好了")
        detail = store.get_conversation_detail(conversation_id, owner_key="*")
        assert detail["message_count"] == 2
        assert detail["last_message_preview"] == "已经改好了"

    def test_pair_write_keeps_old_behaviour(self, store, conversation_id):
        """老接口 `append_pair_with_meta` 的语义不能变（简历卡片仍走它）。"""
        ids = store.append_pair_with_meta(
            conversation_id,
            "生成简历",
            "已生成",
            mode="agent",
            assistant_meta={"kind": "resume", "resume_id": "r1"},
        )
        messages = _messages(store, conversation_id)
        assert [item["role"] for item in messages] == ["user", "assistant"]
        assert messages[1]["message_id"] == ids["assistant_message_id"]
        # 载荷挂在助手消息上，不是用户消息
        assert "meta" not in messages[0]
        assert messages[1]["meta"]["kind"] == "resume"
        assert store.get_conversation_detail(conversation_id, owner_key="*")["message_count"] == 2

    def test_remove_first_message_restores_empty_title(self, store, conversation_id):
        """生成整体失败时撤回提问：不能留下一条永远没有回答的问题。"""
        turn = store.begin_turn(conversation_id, "这条会失败", "agent")
        assert store.remove_message(conversation_id, turn["message_id"]) is True

        detail = store.get_conversation_detail(conversation_id, owner_key="*")
        assert detail["messages"] == []
        assert detail["message_count"] == 0
        assert detail["title"] == "新对话"
        assert detail["last_message_preview"] == ""

    def test_remove_unknown_message_is_noop(self, store, conversation_id):
        store.begin_turn(conversation_id, "保留我", "agent")
        assert store.remove_message(conversation_id, "msg_不存在") is False
        assert len(_messages(store, conversation_id)) == 1


# ---------------------------------------------------------------------------
# 运行中追加
# ---------------------------------------------------------------------------


class TestAgentRunQueue:
    def test_only_one_running_task_per_conversation(self, run_service, conversation_id):
        from app.services.agent_run_service import AgentRunActive

        run = run_service.start_run(conversation_id, owner_key="*")
        assert run["status"] == "running"

        with pytest.raises(AgentRunActive):
            run_service.start_run(conversation_id, owner_key="*")

    def test_conversations_are_independent(self, run_service, store):
        first = store.create_conversation(owner_key="*")["conversation_id"]
        second = store.create_conversation(owner_key="*")["conversation_id"]
        run_service.start_run(first, owner_key="*")
        # 不同会话互不影响，否则一个长任务会把整个演示站堵死
        assert run_service.start_run(second, owner_key="*")["status"] == "running"

    def test_append_writes_queue_and_history_together(self, run_service, store, conversation_id):
        run = run_service.start_run(conversation_id, owner_key="*")
        result = run_service.append_message(
            run["run_id"], owner_key="*", client_message_id="c1", content="重点突出 Python 后端"
        )

        assert result["status"] == "accepted"
        assert result["message"]["status"] == "pending"
        # 入队和写展示消息是同一事务：刷新后用户立刻能看到自己发过这条
        messages = _messages(store, conversation_id)
        assert [item["content"] for item in messages] == ["重点突出 Python 后端"]
        assert messages[0]["message_id"] == result["message"]["message_id"]

    def test_duplicate_client_id_is_idempotent(self, run_service, store, conversation_id):
        run = run_service.start_run(conversation_id, owner_key="*")
        first = run_service.append_message(
            run["run_id"], owner_key="*", client_message_id="c1", content="第一条"
        )
        second = run_service.append_message(
            run["run_id"], owner_key="*", client_message_id="c1", content="第一条"
        )

        assert first["status"] == "accepted"
        # 网络重试不能变成两句一样的话被模型看两遍
        assert second["status"] == "duplicate"
        assert second["message"]["id"] == first["message"]["id"]
        assert len(_messages(store, conversation_id)) == 1
        assert len(run_service.pending_messages(run["run_id"])) == 1

    def test_pending_order_follows_arrival(self, run_service, conversation_id):
        run = run_service.start_run(conversation_id, owner_key="*")
        for index in range(3):
            run_service.append_message(
                run["run_id"],
                owner_key="*",
                client_message_id=f"c{index}",
                content=f"第 {index} 条",
            )
        pending = run_service.pending_messages(run["run_id"])
        assert [item["content"] for item in pending] == ["第 0 条", "第 1 条", "第 2 条"]

    def test_finish_waits_for_pending(self, run_service, conversation_id):
        run = run_service.start_run(conversation_id, owner_key="*")
        run_service.append_message(
            run["run_id"], owner_key="*", client_message_id="c1", content="还没处理我"
        )

        # 有 pending 就收尾，这条指令会永远没人消费——所以必须拒绝收尾
        result = run_service.finish_run(run["run_id"])
        assert result["status"] == "running"
        assert len(result["pending"]) == 1

        run_service.mark_applied(run["run_id"], [result["pending"][0]["id"]])
        assert run_service.finish_run(run["run_id"])["status"] == "completed"

    def test_append_after_finish_is_rejected(self, run_service, conversation_id):
        run = run_service.start_run(conversation_id, owner_key="*")
        run_service.finish_run(run["run_id"])

        result = run_service.append_message(
            run["run_id"], owner_key="*", client_message_id="c1", content="迟到的话"
        )
        # 明确拒绝，不能静默入队后永远不处理；前端要留草稿让用户重发
        assert result["status"] == "run_not_active"
        assert result["run_status"] == "completed"

    def test_finish_discards_pending_for_non_stream(self, run_service, conversation_id):
        """非流式入口没法中途应用指令：收尾时把 pending 标失败，不能卡在 running。"""
        run = run_service.start_run(conversation_id, owner_key="*")
        run_service.append_message(
            run["run_id"], owner_key="*", client_message_id="c1", content="中途追加"
        )

        sealed = run_service.finish_run(run["run_id"], discard_pending=True)
        assert sealed["status"] == "completed"
        assert sealed["discarded"] == 1
        assert run_service.pending_messages(run["run_id"]) == []

    def test_other_owner_cannot_append(self, run_service, store):
        conversation_id = store.create_conversation(owner_key="v_alice")["conversation_id"]
        run = run_service.start_run(conversation_id, owner_key="v_alice")

        from app.services.agent_run_service import AgentRunNotFound

        with pytest.raises(AgentRunNotFound):
            run_service.append_message(
                run["run_id"], owner_key="v_bob", client_message_id="c1", content="越权"
            )

    def test_abandon_completed_run_is_noop(self, run_service, conversation_id):
        """用户点停止和后端恰好跑完可以同时发生：不能把 completed 改成 failed。"""
        run = run_service.start_run(conversation_id, owner_key="*")
        run_service.finish_run(run["run_id"])

        result = run_service.abandon_run(run["run_id"], "迟到的停止")
        assert result["status"] == "completed"
        assert result["abandoned"] == 0
        assert run_service.get_run(run["run_id"], "*")["status"] == "completed"

    def test_abandon_marks_pending_failed(self, run_service, conversation_id):
        run = run_service.start_run(conversation_id, owner_key="*")
        run_service.append_message(
            run["run_id"], owner_key="*", client_message_id="c1", content="处理不了了"
        )

        result = run_service.abandon_run(run["run_id"], reason="进程重启")
        assert result["status"] == "failed"
        assert result["abandoned"] == 1
        assert run_service.pending_messages(run["run_id"]) == []
        # 放弃之后同一会话可以重新开任务，不会因为残留 running 永久阻塞
        assert run_service.start_run(conversation_id, owner_key="*")["status"] == "running"

    def test_steering_count_limit(self, run_service, store, conversation_id):
        """每条追加都会让模型多跑一轮，所以条数必须有上限。"""
        run = run_service.start_run(conversation_id, owner_key="*")
        for index in range(run_service.max_steering_messages):
            assert (
                run_service.append_message(
                    run["run_id"], owner_key="*", client_message_id=f"c{index}", content=f"第 {index} 条"
                )["status"]
                == "accepted"
            )

        blocked = run_service.append_message(
            run["run_id"], owner_key="*", client_message_id="c_over", content="超了"
        )
        assert blocked["status"] == "too_many"
        assert blocked["limit"] == run_service.max_steering_messages
        # 被拒绝的不能入队，也不能写进聊天历史
        assert len(run_service.pending_messages(run["run_id"])) == run_service.max_steering_messages
        assert len(_messages(store, conversation_id)) == run_service.max_steering_messages

    def test_duplicate_does_not_consume_quota(self, run_service, conversation_id):
        """网络重发不能吃掉额度，否则用户什么都没多说要被拒。"""
        run_service.max_steering_messages = 2
        run = run_service.start_run(conversation_id, owner_key="*")
        assert run_service.append_message(run["run_id"], "*", "c1", "第一条")["status"] == "accepted"
        assert run_service.append_message(run["run_id"], "*", "c1", "第一条")["status"] == "duplicate"
        assert run_service.append_message(run["run_id"], "*", "c2", "第二条")["status"] == "accepted"
        assert run_service.append_message(run["run_id"], "*", "c3", "第三条")["status"] == "too_many"

    def test_applied_messages_still_count(self, run_service, conversation_id):
        """处理完不归还额度：已经花过的模型调用不会因为 applied 就退回来。"""
        run_service.max_steering_messages = 1
        run = run_service.start_run(conversation_id, owner_key="*")
        first = run_service.append_message(run["run_id"], "*", "c1", "唯一一条")["message"]
        run_service.mark_applied(run["run_id"], [first["id"]])

        assert run_service.pending_messages(run["run_id"]) == []
        assert (
            run_service.append_message(run["run_id"], "*", "c2", "还想再说一句")["status"]
            == "too_many"
        )

    def test_delete_conversation_cascades_runs(self, store, run_service, conversation_id):
        """删会话要把任务行和队列行一起删，否则每删一个会话就留几行孤儿。"""
        from sqlalchemy import select

        from app.repositories import AgentRun, AgentRunMessage, DatabaseManager

        run = run_service.start_run(conversation_id, owner_key="*")
        run_service.append_message(
            run["run_id"], owner_key="*", client_message_id="c1", content="跟着一起删"
        )

        store.delete_conversation(conversation_id, owner_key="*")

        session = DatabaseManager.get_session()
        try:
            runs = session.execute(
                select(AgentRun).where(AgentRun.conversation_id == conversation_id)
            ).scalars().all()
            entries = session.execute(
                select(AgentRunMessage).where(AgentRunMessage.run_id == run["run_id"])
            ).scalars().all()
        finally:
            session.close()
        assert runs == []
        assert entries == []

    def test_empty_content_rejected(self, run_service, conversation_id):
        run = run_service.start_run(conversation_id, owner_key="*")
        with pytest.raises(ValueError):
            run_service.append_message(
                run["run_id"], owner_key="*", client_message_id="c1", content="   "
            )

    def test_startup_cleanup_unblocks_conversation(self, run_service, conversation_id):
        """进程被杀留下的 running 任务必须能被启动清理收掉，否则会话永久卡死。"""
        run = run_service.start_run(conversation_id, owner_key="*")
        run_service.append_message(
            run["run_id"], owner_key="*", client_message_id="c1", content="没跑完的指令"
        )

        assert run_service.fail_orphaned_runs() == 1
        assert run_service.active_run(conversation_id) is None
        assert run_service.pending_messages(run["run_id"]) == []
        # 清理之后同一个会话能重新开任务
        assert run_service.start_run(conversation_id, owner_key="*")["status"] == "running"
        # 已收尾的任务不会被重复清理
        assert run_service.fail_orphaned_runs() == 1


def test_finish_rolls_back_answer_and_summary_on_failure(store, conversation_id, run_service, monkeypatch):
    run_id = run_service.start_run(conversation_id, "*")["run_id"]
    store.begin_turn(conversation_id, "问题", "agent")

    def fail(session, *args):
        session.flush()
        raise RuntimeError("injected commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(run_service.run_repository, "finish", fail)
        with pytest.raises(RuntimeError, match="injected"):
            run_service.finish_run(run_id, answer="不可见", mode="agent")
    assert run_service.active_run(conversation_id)["run_id"] == run_id
    detail = store.get_conversation_detail(conversation_id, owner_key="*")
    assert detail["message_count"] == len(detail["messages"]) == 1
    run_service.finish_run(run_id, answer="已保存", mode="agent")
    run_service.finish_run(run_id, answer="重复", mode="agent")
    assert [m["content"] for m in _messages(store, conversation_id)] == ["问题", "已保存"]


def test_pending_and_abandoned_runs_never_commit_candidate(store, conversation_id, run_service):
    run_id = run_service.start_run(conversation_id, "*")["run_id"]
    run_service.append_message(run_id, "*", "s1", "追加")
    assert run_service.finish_run(run_id, answer="过期")["status"] == "running"
    run_service.abandon_run(run_id)
    assert run_service.finish_run(run_id, answer="取消")["status"] == "failed"
    assert [m["content"] for m in _messages(store, conversation_id)] == ["追加"]


def test_index_filter_uses_only_committed_indexed_documents(store, conversation_id):
    for state in ("parsed", "failed", "indexed"):
        store.bind_document(conversation_id, {
            "document_id": state, "original_name": "a.txt", "stored_name": "a.txt",
            "stored_path": "a.txt", "parsed_text_path": "a.txt", "file_type": "txt",
            "char_count": 4,
        }, status=state)
    assert store.indexed_document_ids(conversation_id) == {"indexed"}
    store.remove_document("indexed", owner_key="*")
    assert store.indexed_document_ids(conversation_id) == set()
