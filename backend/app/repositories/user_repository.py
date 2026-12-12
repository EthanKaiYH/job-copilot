"""注册用户表与仓储。

与 `admin_users` 分开是有意的：管理员是站点运营身份（公网门禁、模型全量
白名单、可看全站数据），注册用户是站点使用者（只看自己的会话，模型走受限
清单）。合成一张表加 `role` 字段，每次鉴权都要多判一次 role，而两边的密码
策略、封禁语义、生命周期完全不同——分开之后「用户侧的任何改动都不可能影响
管理员入口」是结构上成立的，不靠一个 if 保证。

`nickname` 允许空串，展示时回落到 username（见 `display_name`）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.repositories.mysql_base import Base


class User(Base):
    __tablename__ = "users"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # 登录名，唯一。原样保存用户输入的大小写（`PengYuHong` 就是它的展示形态），
    # 重名判定与登录查找统一走 `func.lower()`：MySQL 的默认排序规则本身不区分
    # 大小写、SQLite 区分，不显式 lower 的话"能不能重名"会随部署环境变化。
    username: Mapped[str] = mapped_column(String(64).with_variant(String(64, collation="NOCASE"), "sqlite"), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    nickname: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    @property
    def display_name(self) -> str:
        return self.nickname or self.username


class UserRepository:
    def get_by_username(self, session: Session, username: str) -> User | None:
        stmt = select(User).where(func.lower(User.username) == username.strip().lower())
        return session.execute(stmt).scalar_one_or_none()

    def get_by_id(self, session: Session, user_id: int) -> User | None:
        return session.get(User, int(user_id))

    def count(self, session: Session) -> int:
        return int(session.execute(select(func.count()).select_from(User)).scalar_one())

    def create(
        self, session: Session, username: str, password_hash: str, nickname: str = ""
    ) -> User:
        entity = User(username=username, password_hash=password_hash, nickname=nickname)
        session.add(entity)
        session.flush()
        return entity


class UserSession(Base):
    """每台设备独立撤销，数据库只存令牌摘要。"""

    __tablename__ = "user_sessions"

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
