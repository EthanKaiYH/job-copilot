"""注册用户账号服务：注册、登录、以及登录时的匿名数据迁移。

只做账号侧的业务判断，不碰 HTTP（Cookie 由 `api/user.py` 写）。
密码用 `core/security.hash_password`（bcrypt）——与管理员同一套原语，
不引入新的哈希库。

**为什么登录要迁移匿名数据**：站点在登录体系上线前就靠 `jc_visitor`
Cookie 归属会话，一个用了三个月的浏览器已经攒了一堆简历与面试记录。
登录后归属键换成 `u_<id>`，如果什么都不做，用户的直观感受是"登录把
我的记录清空了"。所以登录成功时把当前浏览器名下的数据改判给账号——
只搬这一台浏览器的（登录请求带的是它自己的 cookie），别人的不会被顺走。
"""

from __future__ import annotations

import hashlib
import re
import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.core.config import settings
from app.core.exceptions import ApiError
from app.core.security import USER_PREFIX, create_user_token, hash_password, user_id_from_key, verify_password
from app.repositories import (
    AgentRun,
    Conversation,
    DatabaseManager,
    CandidateProfile,
    EmbeddingUsage,
    IctRound,
    LlmUsage,
    RccRound,
    User,
    UserRepository,
)
from app.repositories.user_repository import UserSession


# 登录名：字母数字下划线，3~32 位。刻意不含点、@、-：这一版没有邮箱/手机号
# 绑定，放宽字符集只会让"看起来像邮箱但不是"的输入混进来，而登录不靠它找回。
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,32}$")
_PASSWORD_MIN = 8
_PASSWORD_MAX = 64
_NICKNAME_MAX = 32


# bcrypt 是 CPU 密集操作。避免一批登录请求耗尽两个核心或占用数据库连接。
_password_slot = threading.BoundedSemaphore(1)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class UserAccountService:
    def authenticate(
        self, username: str, password: str, visitor_id: str, *,
        register: bool, nickname: str = "", previous_token: str = "",
    ) -> tuple[dict, str]:
        """签发会话、注册与访客迁移同事务。凭证失败或迁移异常不切换身份。"""
        username = username.strip()
        if register:
            self._validate(username, password)
        elif not username or not password:
            raise ApiError("用户名和密码不能为空", code=400)
        if len(password.encode("utf-8")) > 72:
            raise ApiError("密码的 UTF-8 长度不能超过 72 字节", code=400)
        if not _password_slot.acquire(blocking=False):
            raise ApiError("登录服务繁忙，请稍后重试", code=429)
        try:
            repo = UserRepository()
            if register:
                hashed = hash_password(password)
            else:
                with DatabaseManager.get_owned_session() as session:
                    account = repo.get_by_username(session, username)
                    credentials = (account.id, account.password_hash) if account else None
                if not credentials or not verify_password(password, credentials[1]):
                    raise ApiError("用户名或密码错误", code=401)
        except SQLAlchemyError as exc:
            raise ApiError("登录服务暂不可用，请稍后重试", code=503) from exc
        finally:
            _password_slot.release()

        try:
            with DatabaseManager.get_owned_session() as session, session.begin():
                if register:
                    if repo.get_by_username(session, username) is not None:
                        raise ApiError("该用户名已被注册", code=409)
                    user = repo.create(session, username, hashed, nickname.strip()[:_NICKNAME_MAX])
                else:
                    user = repo.get_by_id(session, credentials[0])
                    if not user or user.password_hash != credentials[1]:
                        raise ApiError("用户名或密码错误", code=401)
                data = self._to_dict(user)
                token = create_user_token(user.id)
                now = _utcnow()
                session.execute(delete(UserSession).where(UserSession.expires_at <= now))
                if previous_token:
                    session.execute(delete(UserSession).where(UserSession.digest == _digest(previous_token)))
                session.add(UserSession(
                    digest=_digest(token), user_id=user.id,
                    expires_at=now + timedelta(hours=settings.auth_token_expire_hours),
                ))
                self.migrate_visitor_data(session, visitor_id, data["owner_key"])
                return data, token
        except IntegrityError as exc:
            if register:
                with DatabaseManager.get_owned_session() as session:
                    if repo.get_by_username(session, username):
                        raise ApiError("该用户名已被注册", code=409) from None
            raise ApiError("账号数据保存失败，请重试", code=500) from exc
        except SQLAlchemyError as exc:
            raise ApiError("账号与会话保存失败，本次操作已回滚", code=503) from exc

    def resolve(self, token: str, user_key: str) -> dict | None:
        # 连接只用于短查询，不跨越 SSE 的生命周期。
        with DatabaseManager.get_owned_session() as session:
            user = session.scalar(
                select(User).join(UserSession, UserSession.user_id == User.id).where(
                    User.id == user_id_from_key(user_key),
                    UserSession.digest == _digest(token),
                    UserSession.expires_at > _utcnow(),
                )
            )
            return self._to_dict(user) if user else None

    def logout(self, token: str) -> None:
        if token:
            with DatabaseManager.get_owned_session() as session, session.begin():
                session.execute(delete(UserSession).where(UserSession.digest == _digest(token)))

    def migrate_visitor_data(self, session, visitor_id: str, user_key: str) -> None:
        # 保持 conversation_id 不变，其子资源和索引跟随父会话。只接受中间件签发的访客。
        if not visitor_id:
            return
        if not re.fullmatch(r"v_[a-f0-9]{24}", visitor_id) or user_id_from_key(user_key) is None:
            raise ApiError("身份已失效，请刷新后重试", code=401)
        for model in (
            Conversation,
            AgentRun,
            CandidateProfile,
            LlmUsage,
            EmbeddingUsage,
            RccRound,
            IctRound,
        ):
            self._reassign(session, model, visitor_id, user_key)

    @staticmethod
    def _reassign(session, model, old_key: str, new_key: str) -> int:
        result = session.execute(
            update(model).where(model.owner_key == old_key).values(owner_key=new_key)
        )
        return int(result.rowcount or 0)

    @staticmethod
    def _validate(username: str, password: str) -> None:
        if not _USERNAME_RE.match(username or ""):
            raise ApiError("用户名需为 3~32 位字母、数字或下划线", code=400)
        if not isinstance(password, str) or not (
            _PASSWORD_MIN <= len(password) <= _PASSWORD_MAX
        ):
            raise ApiError(f"密码长度需为 {_PASSWORD_MIN}~{_PASSWORD_MAX} 位", code=400)

    @staticmethod
    def _to_dict(entity: User) -> dict:
        return {
            "id": int(entity.id),
            "username": entity.username,
            "nickname": entity.nickname,
            "display_name": entity.display_name,
            "owner_key": f"{USER_PREFIX}{int(entity.id)}",
        }


_service: UserAccountService | None = None


def get_user_account_service() -> UserAccountService:
    global _service
    if _service is None:
        _service = UserAccountService()
    return _service
