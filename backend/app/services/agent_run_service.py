"""Agent 任务生命周期与运行中追加指令的调度。

这一层的职责只有三件事：

1. 同一会话同时只允许一个 `running` 任务；
2. 追加指令的入队必须幂等，并且要么被当前任务接受、要么明确拒绝；
3. 收尾和入队不能同时发生（否则会出现"任务已结束但指令还在 pending"的黑洞）。

第 3 点靠**同一行锁**实现：入队和收尾都先 `SELECT ... FOR UPDATE` 锁住
`agent_runs` 里同一行再判断。只靠先读后写的话，两个请求可以同时读到
`status=running` 和 `无 pending`，然后一个提交 completed、另一个插入 pending——
那条指令永远不会有人消费，用户看到的是"已发送"但回答里没有它。

不用进程内锁：现在单 worker，加 worker 之后进程内锁直接失效。
`question_bank.bank_lock` 已经踩过这个坑。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import datetime

from app.core.ownership import can_access, is_readonly, storage_owner_key
from app.repositories import (
    AgentRunRepository,
    DatabaseManager,
    MSG_APPLIED,
    MSG_FAILED,
    RUN_COMPLETED,
    RUN_FAILED,
    RUN_RUNNING,
    ConversationRepository,
)
from app.services.conversation_store_service import ConversationStoreService


class AgentRunNotFound(ValueError):
    """任务不存在或当前身份不可见——两种情况共用同一个错误，避免存在性探测。"""


class AgentRunActive(RuntimeError):
    """同一会话已有运行中的任务。"""


# 单个任务允许追加的指令条数上限。
#
# 每条追加都会让模型重跑一轮（轮数受 `_MAX_TOOL_ROUNDS` 兜底，所以成本不是无限的），
# 但正常用法就是 1~3 条。下限太低会挡掉"先补一句再补一句"的正常协作，
# 上限太高等于把一次请求的模型调用次数放开给用户控制。
MAX_STEERING_MESSAGES = 5


@dataclass
class AgentRunService:
    max_steering_messages: int = MAX_STEERING_MESSAGES

    def __post_init__(self):
        self.database_manager = DatabaseManager()
        self.run_repository = AgentRunRepository()
        self.conversation_repository = ConversationRepository()
        self.store_service = ConversationStoreService()

    # ------------------------------------------------------------------
    # 任务
    # ------------------------------------------------------------------

    def start_run(self, conversation_id: str, owner_key: str) -> dict:
        """开一个新任务；会话已有 running 任务时拒绝。

        不自动把"看起来太久"的 running 判成超时：同步工具没有可观测的停止信号，
        按时间猜会把一个还在写文件的工具判死，然后放第二个任务进来并发写同一份产物。
        残留任务只能显式 `abandon_run`，或者人工改库。
        """
        session = self.database_manager.get_session()
        now = datetime.now()
        try:
            with session.begin():
                # 锁会话行而不是任务行：这里要挡的是"并发创建"，目标行还不存在
                conversation = self.conversation_repository.get_by_conversation_id_for_update(
                    session, conversation_id
                )
                if conversation is None or not can_access(conversation.owner_key, owner_key):
                    raise AgentRunNotFound("会话不存在")
                if is_readonly(conversation.owner_key, owner_key):
                    raise PermissionError("演示会话只读，请新建对话后使用")
                active = self.run_repository.get_active_by_conversation(session, conversation_id)
                if active is not None:
                    raise AgentRunActive("当前会话已有正在运行的任务")
                entity = self.run_repository.create_run(
                    session,
                    run_id=f"run_{uuid.uuid4().hex[:16]}",
                    conversation_id=conversation_id,
                    owner_key=storage_owner_key(owner_key),
                    now=now,
                )
                return self._run_to_dict(entity)
        finally:
            session.close()

    def _check_run_owner(self, session, run, owner_key):
        # 任务和父会话必须同时可见，迁移中或历史记录不一致时拒绝访问。
        if run is None or not can_access(run.owner_key, owner_key):
            raise AgentRunNotFound("任务不存在")
        parent = self.conversation_repository.get_by_conversation_id(session, run.conversation_id)
        if parent is None or not can_access(parent.owner_key, owner_key) or is_readonly(parent.owner_key, owner_key):
            raise AgentRunNotFound("任务不存在")

    def get_run(self, run_id: str, owner_key: str) -> dict:
        session = self.database_manager.get_session()
        try:
            run = self.run_repository.get_by_run_id(session, run_id)
            self._check_run_owner(session, run, owner_key)
            return self._run_to_dict(run)
        finally:
            session.close()

    def active_run(self, conversation_id: str) -> dict | None:
        session = self.database_manager.get_session()
        try:
            run = self.run_repository.get_active_by_conversation(session, conversation_id)
            return self._run_to_dict(run) if run is not None else None
        finally:
            session.close()

    def finish_run(
        self, run_id: str, status: str = RUN_COMPLETED, *, discard_pending: bool = False,
        answer: str | None = None, mode: str | None = None,
        assistant_meta: dict | None = None,
    ) -> dict:
        """收尾。仍有 pending 指令时不收尾——交给调用方继续处理。

        返回 `{"status": "running", "pending": [...]}` 表示"还不能结束，
        有新指令要消费"；调用方处理完 pending 后再调一次。

        `discard_pending=True` 用于无法中途应用指令的入口（非流式）：把 pending
        如实标 failed 后收尾，返回值里带 `discarded` 数量。留成 pending 等于让
        用户看到"已发送"却永远没人处理。
        """
        if status not in {RUN_COMPLETED, RUN_FAILED}:
            raise ValueError("非法的任务结束状态")
        # 正常结束与生成器 finalization 共用此入口；事务所有权不能取决于
        # 调用当下线程是否已有另一个请求的 scoped Session。
        session = self.database_manager.get_owned_session()
        now = datetime.now()
        try:
            with session.begin():
                run = self.run_repository.get_by_run_id(session, run_id, lock=True)
                if run is None:
                    raise AgentRunNotFound("任务不存在")
                if run.status != RUN_RUNNING:
                    # 已经被 abandon（用户点了停止、或运维清理）：不能把它改回 completed，
                    # 否则"这一轮没跑完"这个事实就被覆盖掉了
                    return {"status": run.status, "pending": [], "discarded": 0}
                pending = self.run_repository.list_pending(session, run_id)
                discarded = 0
                if pending and discard_pending:
                    discarded = self.run_repository.mark_status(session, pending, MSG_FAILED)
                    pending = []
                if pending:
                    return {
                        "status": RUN_RUNNING,
                        "pending": [self._message_to_dict(item) for item in pending],
                        "discarded": 0,
                    }
                # 仅首次成功收尾写回答。仍有追加、已停止、重复提交均不写。
                if answer is not None and status == RUN_COMPLETED:
                    self.store_service.append_assistant_in_transaction(
                        session, run.conversation_id, answer, mode, assistant_meta
                    )
                self.run_repository.finish(session, run, status, now)
                return {"status": status, "pending": [], "discarded": discarded}
        finally:
            session.close()

    def abandon_run(self, run_id: str, reason: str = "", *, owner_key: str | None = None) -> dict:
        """显式放弃一个残留任务：把任务标 failed，未消费的指令一并标 failed。

        用于进程重启后清理，或运维手工收尾。**不能**用在正常路径上——
        调用它等于对外声明"这些指令我们处理不了了"，前端会如实显示失败。
        """
        # 显式停止、直接 Service close 与晚到 GC 都可能进入这里。独立短事务
        # 既保证原 run 能收尾，也绝不提交、回滚或关闭受害线程的 scoped Session。
        session = self.database_manager.get_owned_session()
        now = datetime.now()
        try:
            with session.begin():
                run = self.run_repository.get_by_run_id(session, run_id, lock=True)
                if run is None:
                    raise AgentRunNotFound("任务不存在")
                # HTTP 调用在持有任务行锁时复核归属。无身份仅用于内部断流/失败清理。
                if owner_key is not None:
                    self._check_run_owner(session, run, owner_key)
                if run.status != RUN_RUNNING:
                    # 已经收尾的任务不能被"放弃"改写：用户点停止和后端恰好跑完可以
                    # 同时发生，把 completed 改成 failed 会让排查时看到假的失败。
                    return {"status": run.status, "abandoned": 0, "reason": reason}
                pending = self.run_repository.list_pending(session, run_id)
                self.run_repository.mark_status(session, pending, MSG_FAILED)
                self.run_repository.finish(session, run, RUN_FAILED, now)
                return {"status": RUN_FAILED, "abandoned": len(pending), "reason": reason}
        finally:
            session.close()

    def fail_orphaned_runs(self, reason: str = "服务重启") -> int:
        """启动时把所有 `running` 任务判成失败。

        没有这一步，进程被杀/重启时正在跑的那一轮会永远停在 running：
        同一会话只允许一个运行中任务，那个会话从此再也发不出消息，
        用户只能新建对话。重启之后内存里已经没有任何生成器，所以这里的判断
        不是"猜它死没死"，而是"确定它不可能还活着"。

        **只在单 worker 部署下安全**。以后上多 worker 时，每个 worker 启动都会
        看到别人正在跑的任务，必须先改成带心跳/租约的判定，否则会把同伴的任务判死。
        """
        session = self.database_manager.get_session()
        now = datetime.now()
        try:
            with session.begin():
                runs = self.run_repository.list_running(session)
                total = 0
                for run in runs:
                    pending = self.run_repository.list_pending(session, run.run_id)
                    self.run_repository.mark_status(session, pending, MSG_FAILED)
                    self.run_repository.finish(session, run, RUN_FAILED, now)
                    total += 1
                return total
        finally:
            session.close()

    # ------------------------------------------------------------------
    # 运行中追加
    # ------------------------------------------------------------------

    def append_message(
        self,
        run_id: str,
        owner_key: str,
        client_message_id: str,
        content: str,
    ) -> dict:
        """追加一条指令。

        返回值的 `status` 是四种明确语义：
        - `accepted`：已入队，等当前任务在检查点消费；
        - `duplicate`：同一个 client_message_id 重发，返回已有状态，不重复写；
        - `run_not_active`：任务已结束，**不入队**，由前端保留草稿让用户决定；
        - `too_many`：本任务追加条数已达上限，**不入队**，同样保留草稿。
        """
        text = (content or "").strip()
        if not text:
            raise ValueError("指令内容不能为空")
        if len(text) > 2000:
            raise ValueError("指令内容不能超过 2000 字")
        client_id = (client_message_id or "").strip()
        if not client_id:
            raise ValueError("client_message_id 不能为空")

        session = self.database_manager.get_session()
        now = datetime.now()
        try:
            with session.begin():
                # 行锁是这里唯一的并发屏障：收尾事务拿不到锁之前不能提交 completed
                run = self.run_repository.get_by_run_id(session, run_id, lock=True)
                self._check_run_owner(session, run, owner_key)

                existing = self.run_repository.get_message_by_client_id(session, run_id, client_id)
                if existing is not None:
                    return {
                        "status": "duplicate",
                        "message": self._message_to_dict(existing),
                    }
                if run.status != RUN_RUNNING:
                    return {"status": "run_not_active", "run_status": run.status}

                # 条数上限在行锁内统计：并发追加时读-改-写被锁串行化，不会超额
                used = self.run_repository.count_by_run(session, run_id)
                if used >= self.max_steering_messages:
                    return {
                        "status": "too_many",
                        "limit": self.max_steering_messages,
                        "current": used,
                    }

                # 入队和写展示消息必须同一事务：只入队不写历史，刷新后用户看不到自己刚发的指令
                written = self.store_service.add_user_message(
                    session, run.conversation_id, text, now=now
                )
                entry = self.run_repository.append_message(
                    session,
                    run_id=run_id,
                    client_message_id=client_id,
                    message_id=written["message_id"],
                    content=text,
                    now=now,
                )
                return {
                    "status": "accepted",
                    "message": self._message_to_dict(entry),
                }
        finally:
            session.close()

    def pending_messages(self, run_id: str) -> list[dict]:
        """检查点调用：当前待消费的指令，按入队顺序。"""
        session = self.database_manager.get_session()
        try:
            entries = self.run_repository.list_pending(session, run_id)
            return [self._message_to_dict(item) for item in entries]
        finally:
            session.close()

    def mark_applied(self, run_id: str, entry_ids: list[int]) -> int:
        session = self.database_manager.get_session()
        try:
            with session.begin():
                entries = [
                    item
                    for item in self.run_repository.list_pending(session, run_id)
                    if item.id in set(entry_ids)
                ]
                return self.run_repository.mark_status(session, entries, MSG_APPLIED)
        finally:
            session.close()

    # ------------------------------------------------------------------
    @staticmethod
    def _run_to_dict(entity) -> dict:
        return {
            "run_id": entity.run_id,
            "conversation_id": entity.conversation_id,
            "status": entity.status,
            "created_at": entity.created_at.isoformat(),
            "updated_at": entity.updated_at.isoformat(),
        }

    @staticmethod
    def _message_to_dict(entity) -> dict:
        return {
            "id": entity.id,
            "run_id": entity.run_id,
            "client_message_id": entity.client_message_id,
            "message_id": entity.message_id,
            "content": entity.content,
            "status": entity.status,
            "created_at": entity.created_at.isoformat(),
        }


@dataclass
class SteeringGate:
    """Agent 检查点：把"有没有新指令"包成一次**节流过**的查询。

    为什么必须节流：首轮流式按 token 出块，一轮回答几百个 chunk，
    每个 chunk 查一次库等于把一次 DB 往返塞进打字机循环。线上 MySQL 在另一台
    机器上，往返是毫秒级，几百次就是秒级延迟，还会把 70 RPS 的容量吃掉一截。

    工具调用前后用 `force=True` 跳过这个间隔——工具本身就以秒计，
    再省这 0.4 秒没有意义。
    """

    service: AgentRunService
    run_id: str
    interval: float = 0.4

    def __post_init__(self):
        self._last_poll = 0.0
        self.pending: list[dict] = []
        self._announced: set[int] = set()

    def poll(self, *, force: bool = False) -> list[dict]:
        """返回需要下发的 SSE 事件；`self.pending` 是本次查到的待消费指令。"""
        now = time.monotonic()
        if not force and (now - self._last_poll) < self.interval:
            return []
        self._last_poll = now
        self.pending = self.service.pending_messages(self.run_id)
        events = []
        for item in self.pending:
            if item["id"] in self._announced:
                continue
            # 同一台机器上 HTTP 已经回过 accepted 了；这条事件是给"另一个标签页"
            # 或者客户端自己没等到响应时看的，也顺带确认入队真的落到了库里
            self._announced.add(item["id"])
            events.append({
                "event": "steering_received",
                "data": {
                    "id": item["id"],
                    "client_message_id": item["client_message_id"],
                    "message_id": item["message_id"],
                    # 带上正文：另一个标签页只收到 SSE，没有本地回显，
                    # 不带正文就只能凭空插一个空气泡
                    "content": item["content"],
                },
            })
        return events

    def consumed(self) -> None:
        """调用方把 pending 消费完之后清空，避免下一轮检查点重复处理。"""
        self.pending = []
