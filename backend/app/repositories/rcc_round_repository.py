"""RCC 需求澄清训练轮次的持久化与归属映射。

一个 `rcc_rounds` 行就是一轮训练：
- `round_id` 是对外唯一标识；
- `conversation_id` + `owner_key` + `skill_name` 绑定父会话与归属；
- `owner_hash` 是服务端从真实归属键派生的不可逆目录标识（路径里不出现原始 ID / 访客标识 / 管理员哨兵）；
- `data_root` + `round_relpath` 记录该轮实际受控的相对路径，恢复时按同一路径访问；
- `state` 是 RCC 状态机当前阶段，`version` 是乐观锁版本。

加锁约定与 `agent_run_repository` 一致：`with_for_update()` 在 MySQL 是行锁，
在 SQLite 单测被方言忽略（整库串行写），所以不需要按方言分支。
"""

from __future__ import annotations

import hashlib
from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, asc, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.ownership import ADMIN_OWNER, storage_owner_key
from app.repositories.mysql_base import Base

# 上游四种模式里只有这三种是新轮次合法模式；复盘不是新轮。
MODE_INDEPENDENT = "独立模拟"
MODE_FOLLOW_UP = "追问特训"
MODE_MECHANISM = "机制特训"
VALID_MODES = (MODE_INDEPENDENT, MODE_FOLLOW_UP, MODE_MECHANISM)

# 出题方向（与训练模式独立）。
DIRECTION_BUSINESS = "普通业务题"
DIRECTION_AGENT = "Agent 应用题"
VALID_DIRECTIONS = (DIRECTION_BUSINESS, DIRECTION_AGENT)

# 状态机（产品内无 IVC：不存在 awaiting_ivc）。
STATE_SEALED = "sealed"
STATE_CLARIFYING = "clarifying"
STATE_RECAPPING = "recapping"
STATE_EXPLAINING = "explaining"
STATE_AWAITING_END = "awaiting_end"
STATE_HANDOFF_DRAFT = "handoff_draft"
STATE_HANDOFF_FROZEN = "handoff_frozen"
STATE_REVIEW = "review"
STATE_AWAITING_MVP = "awaiting_mvp"
STATE_MVP_WRITTEN = "mvp_written"

ALL_STATES = (
    STATE_SEALED,
    STATE_CLARIFYING,
    STATE_RECAPPING,
    STATE_EXPLAINING,
    STATE_AWAITING_END,
    STATE_HANDOFF_DRAFT,
    STATE_HANDOFF_FROZEN,
    STATE_REVIEW,
    STATE_AWAITING_MVP,
    STATE_MVP_WRITTEN,
)
# 训练完成（正式复盘已产出评分）后的可选终态；用户不要 MVP 也算完成。
TERMINAL_STATES = (STATE_AWAITING_MVP, STATE_MVP_WRITTEN)
# 仍占用会话的活跃阶段：同会话同一时间只允许一个活跃轮次。
ACTIVE_STATES = tuple(state for state in ALL_STATES if state not in TERMINAL_STATES)

# 开发表现：产品内无 IVC，冻结后复盘固定记为 skipped；绝不写入 handoff JSON。
DEVELOPMENT_PENDING = "pending"
DEVELOPMENT_SKIPPED = "skipped"

TIME_TIERS = ("30min", "60min", "90min", "120min")
TIME_SOURCE_UNVERIFIED = "unverified"
TIME_SOURCE_SELF_REPORTED = "self_reported"

# index.csv 固定表头（与上游 persistence.md 完全一致）。
INDEX_HEADER = (
    "round_id",
    "started_at",
    "domain",
    "mode",
    "time_tier",
    "questions",
    "hints",
    "score",
    "time_source",
)
# 当前轮可更新的列；历史行其它列与整行字节都不动。
INDEX_UPDATABLE_COLUMNS = ("time_tier", "questions", "hints", "score", "time_source")


def normalize_owner(owner_key: str) -> str:
    """把请求视角归属键转成落库归属值：管理员 `*` → `admin`，其余原样。"""
    return storage_owner_key((owner_key or "").strip())


def rcc_owner_hash(owner_key: str) -> str:
    """由真实归属键派生稳定的不可逆目录标识。

    - 先经 `storage_owner_key` 归一化：管理员哨兵 `*` 与管理员落库值 `admin` 映射到同一目录；
    - SHA-256 截 32 位十六进制：不暴露原始用户 ID / 访客标识 / 管理员标记，路径里也无法反推；
    - 固定域分隔前缀，避免与其它功能的哈希混用。
    """
    owner = normalize_owner(owner_key)
    if not owner or owner == ADMIN_OWNER:
        raise ValueError("owner_key 不能为空")
    digest = hashlib.sha256(f"job-copilot:rcc-owner:v1:{owner}".encode("utf-8")).hexdigest()
    return digest[:32]


class RccRound(Base):
    """一轮 RCC 训练的持久化状态（隐藏卡只在服务端内部读取，不经公开 API 返回）。"""

    __tablename__ = "rcc_rounds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    round_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    conversation_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # 落库归属：v_xxx / u_<id> / admin（永远不是 `*` 或 demo）
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False, default="", index=True)
    owner_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    skill_name: Mapped[str] = mapped_column(
        String(64), nullable=False, default="requirement-clarification-coach"
    )
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default=MODE_INDEPENDENT)
    direction: Mapped[str] = mapped_column(String(32), nullable=False, default=DIRECTION_BUSINESS)
    domain: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    state: Mapped[str] = mapped_column(String(24), nullable=False, default=STATE_SEALED)
    time_tier: Mapped[str | None] = mapped_column(String(16), nullable=True, default=None)
    clarify_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    questions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    hints: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    score: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    time_source: Mapped[str] = mapped_column(
        String(24), nullable=False, default=TIME_SOURCE_UNVERIFIED
    )
    development_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default=DEVELOPMENT_PENDING
    )
    data_root: Mapped[str] = mapped_column(String(512), nullable=False)
    round_relpath: Mapped[str] = mapped_column(String(512), nullable=False)
    # 服务端内部资料：隐藏业务卡与机制特训模块记录（JSON 文本），绝不直接返回给用户/模型可见输出
    card_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    mechanism_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    delivery_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    handoff_md_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    handoff_json_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    card_revealed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    score_written_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    index_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class RccRoundRepository:
    """RCC 轮次的纯 SQL 层。"""

    def create_round(
        self,
        session: Session,
        *,
        round_id: str,
        conversation_id: str,
        owner_key: str,
        owner_hash: str,
        mode: str,
        direction: str,
        domain: str,
        data_root: str,
        round_relpath: str,
        now: datetime,
    ) -> RccRound:
        entity = RccRound(
            round_id=round_id,
            conversation_id=conversation_id,
            owner_key=owner_key,
            owner_hash=owner_hash,
            mode=mode,
            direction=direction,
            domain=domain,
            state=STATE_SEALED,
            time_tier=None,
            clarify_seconds=None,
            questions=0,
            hints=0,
            score=None,
            time_source=TIME_SOURCE_UNVERIFIED,
            development_status=DEVELOPMENT_PENDING,
            data_root=data_root,
            round_relpath=round_relpath,
            created_at=now,
            updated_at=now,
            version=1,
        )
        session.add(entity)
        session.flush()
        return entity

    def get_by_round_id(
        self, session: Session, round_id: str, *, lock: bool = False
    ) -> RccRound | None:
        stmt = select(RccRound).where(RccRound.round_id == round_id)
        if lock:
            stmt = stmt.with_for_update()
        return session.execute(stmt).scalar_one_or_none()

    def get_accessible(
        self, session: Session, round_id: str, viewer: str, *, lock: bool = False
    ) -> RccRound | None:
        """按 round_id + 可访问归属查询：非管理员必须 owner_key 精确等于本人。"""
        stmt = select(RccRound).where(RccRound.round_id == round_id)
        if viewer != ADMIN_OWNER:
            owner = normalize_owner(viewer)
            if not owner:
                return None
            stmt = stmt.where(RccRound.owner_key == owner)
        if lock:
            stmt = stmt.with_for_update()
        return session.execute(stmt).scalar_one_or_none()

    def get_owned(
        self, session: Session, round_id: str, owner_key: str, *, lock: bool = False
    ) -> RccRound | None:
        """严格按本人归属取轮次（管理员只访问自己落库为 admin 的轮次）。"""
        owner = normalize_owner(owner_key)
        if not owner:
            return None
        stmt = select(RccRound).where(
            RccRound.round_id == round_id,
            RccRound.owner_key == owner,
        )
        if lock:
            stmt = stmt.with_for_update()
        return session.execute(stmt).scalar_one_or_none()

    def get_active_by_conversation(
        self,
        session: Session,
        conversation_id: str,
        *,
        lock: bool = False,
        exclude_round_id: str | None = None,
    ) -> RccRound | None:
        stmt = (
            select(RccRound)
            .where(
                RccRound.conversation_id == conversation_id,
                RccRound.state.in_(ACTIVE_STATES),
            )
            .order_by(asc(RccRound.id))
            .limit(1)
        )
        if exclude_round_id:
            stmt = stmt.where(RccRound.round_id != exclude_round_id)
        if lock:
            stmt = stmt.with_for_update()
        return session.execute(stmt).scalar_one_or_none()

    def get_latest_by_conversation(
        self, session: Session, conversation_id: str, *, lock: bool = False
    ) -> RccRound | None:
        stmt = (
            select(RccRound)
            .where(RccRound.conversation_id == conversation_id)
            .order_by(RccRound.id.desc())
            .limit(1)
        )
        if lock:
            stmt = stmt.with_for_update()
        return session.execute(stmt).scalar_one_or_none()

    def list_by_owner(self, session: Session, owner_key: str) -> list[RccRound]:
        owner = normalize_owner(owner_key)
        stmt = (
            select(RccRound)
            .where(RccRound.owner_key == owner)
            .order_by(asc(RccRound.id))
        )
        return list(session.execute(stmt).scalars())

    def save(
        self, session: Session, round_entity: RccRound, *, expected_version: int | None = None
    ) -> None:
        """乐观锁保存：版本不匹配说明被并发修改，抛 ValueError 由服务层转成冲突。"""
        if expected_version is not None and round_entity.version != expected_version:
            raise ValueError("RCC 轮次已被并发修改，请重试")
        round_entity.version = (round_entity.version or 0) + 1
        session.add(round_entity)
        session.flush()