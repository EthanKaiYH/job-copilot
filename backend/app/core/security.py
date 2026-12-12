"""认证原语：密码哈希（bcrypt）与三套 JWT（PyJWT）。

依赖环境已内置的 bcrypt 3.2.0 与 PyJWT 2.8.0，不新增第三方包。

站内有三种身份，共用一把密钥、靠 `aud` 声明隔离：

| 身份 | 载体 | 判别依据 | 归属键 |
| --- | --- | --- | --- |
| 管理员 | `X-Admin-Token` 请求头 | 无 `aud` + `role=admin` | `*`（查询哨兵） |
| 注册用户 | `jc_user` HttpOnly Cookie | `aud=job-copilot-user`，`sub=u_<id>` | `u_<id>` |
| 匿名访客 | `jc_visitor` Cookie | `aud=job-copilot-visitor`，`sub=v_<24hex>` | `v_<24hex>` |

互不串通是 PyJWT 的语义保证而非调用方自觉：带 `aud` 的 token 在不传
`audience=` 时解码会抛 `InvalidAudienceError`，而不带 `aud` 的 token 在传了
`audience=` 时抛 `MissingRequiredClaimError`。两种都落进 `PyJWTError` 分支。

角色判定契约：请求不带 X-Admin-Token、token 无效/过期/伪造，
一律视为普通用户（role="user"）——不抛 401，普通功能本就无需登录。
"""

from __future__ import annotations

import logging
import secrets
import time
from http.cookies import SimpleCookie

import bcrypt
import jwt
from fastapi import Depends, Header, HTTPException

from app.core.config import settings

logger = logging.getLogger(__name__)

# AUTH_SECRET 缺失时的进程内兜底密钥：同一进程内签发/校验自洽，
# 重启后旧 token 全部失效（有启动告警，属预期行为而非静默失败）。
_fallback_secret: str | None = None


def _get_secret() -> str:
    global _fallback_secret
    if settings.auth_secret:
        return settings.auth_secret
    if _fallback_secret is None:
        _fallback_secret = secrets.token_hex(32)
        logger.warning("未配置 AUTH_SECRET，使用进程内随机密钥：重启后所有登录态将失效")
    return _fallback_secret


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), (password_hash or "").encode("utf-8"))
    except ValueError:
        # 库里存的不是合法 bcrypt 串（如手工改坏），按校验失败处理而非 500
        return False


def create_token(username: str, expire_hours: int | None = None) -> str:
    hours = expire_hours if expire_hours is not None else settings.auth_token_expire_hours
    now = int(time.time())
    payload = {
        "sub": username,
        "role": "admin",
        "iat": now,
        "exp": now + hours * 3600,
    }
    return jwt.encode(payload, _get_secret(), algorithm="HS256")


def decode_token(token: str) -> dict | None:
    """无效/过期返回 None，不抛异常——调用方只关心"是不是管理员"。"""
    if not token:
        return None
    try:
        return jwt.decode(token.strip(), _get_secret(), algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        logger.info("管理员 token 校验失败: %s", exc)
        return None


_VISITOR_AUDIENCE = "job-copilot-visitor"


def create_visitor_token(visitor_id: str) -> str:
    """签发给匿名访客的长期令牌。

    与管理员 token 共用密钥，但用 `aud` 区分用途：管理员 token 没有这个
    audience，所以拿它当 cookie 用会被 decode_visitor 拒掉；反过来，
    访客 token 缺 `role=admin`，也过不了 get_current_role。两套身份不互通。
    """
    return jwt.encode(
        {
            "sub": visitor_id,
            "aud": _VISITOR_AUDIENCE,
            "iat": int(time.time()),
        },
        _get_secret(),
        algorithm="HS256",
    )


def decode_visitor(token: str | None) -> str | None:
    """校验访客令牌，无效/过期/伪造一律返回 None。

    这里不抛异常也不发日志告警：访客 cookie 失效是常态（清缓存、换浏览器、
    密钥轮换），每次访问都记一条日志只会淹没真正的问题。
    """
    if not token:
        return None
    try:
        payload = jwt.decode(
            token.strip(),
            _get_secret(),
            algorithms=["HS256"],
            audience=_VISITOR_AUDIENCE,
        )
    except jwt.PyJWTError:
        return None
    visitor_id = str(payload.get("sub") or "")
    # 形态校验：签发侧固定 v_ + 24 hex，这里挡住手写 cookie 塞任意字符串
    if not visitor_id.startswith("v_") or len(visitor_id) > 64:
        return None
    return visitor_id


# 注册用户标识的前缀。与访客的 `v_` 前缀刻意不同：单看 owner_key
# 就能分辨"登录账号"与"匿名浏览器"，排查归属时不必再查一次表。
USER_PREFIX = "u_"

_USER_AUDIENCE = "job-copilot-user"


def create_user_token(user_id: int, expire_hours: int | None = None) -> str:
    """签发给注册用户的登录态令牌。

    有效期与管理员 token 共用同一个配置（默认 7 天）。与访客 token 的关键
    差别是 `sub` 里带的是**数据库自增 id**：访客换个浏览器就是新身份，用户
    换设备要能拿回同一份数据，所以它必须是稳定且服务端可解析的。
    """
    hours = expire_hours if expire_hours is not None else settings.auth_token_expire_hours
    now = int(time.time())
    return jwt.encode(
        {
            "sub": f"{USER_PREFIX}{int(user_id)}",
            "aud": _USER_AUDIENCE,
            "jti": secrets.token_hex(16),
            "iat": now,
            "exp": now + hours * 3600,
        },
        _get_secret(),
        algorithm="HS256",
    )


def decode_user(token: str | None) -> str | None:
    """校验用户令牌，返回归属键 `u_<id>`；无效/过期/伪造一律 None。

    与 decode_visitor 一样不记日志：cookie 过期是常态，每次访问记一条只会
    淹没真正的问题。
    """
    if not token:
        return None
    try:
        payload = jwt.decode(
            token.strip(),
            _get_secret(),
            algorithms=["HS256"],
            audience=_USER_AUDIENCE,
            options={"require": ["sub", "iat", "exp", "jti"]},
        )
    except jwt.PyJWTError:
        return None
    sub = str(payload.get("sub") or "")
    # 形态校验：签发侧固定 u_ + 十进制 id，挡住手工改 cookie 塞别的形态
    if user_id_from_key(sub) is None:
        return None
    return sub


def user_id_from_key(user_key: str) -> int | None:
    """`u_12` → 12；形态不对返回 None。"""
    if not user_key or not user_key.startswith(USER_PREFIX):
        return None
    tail = user_key[len(USER_PREFIX) :]
    return int(tail) if tail.isascii() and tail.isdigit() and 1 <= len(tail) <= 10 and not tail.startswith("0") else None


def get_current_role(x_admin_token: str = Header(default="", alias="X-Admin-Token")) -> str:
    """FastAPI 依赖：无 token / token 无效一律返回普通用户角色。"""
    payload = decode_token(x_admin_token)
    if payload and payload.get("role") == "admin":
        return "admin"
    return "user"


def require_admin(role: str = Depends(get_current_role)) -> str:
    """FastAPI 依赖：仅管理员可访问的管理接口用。"""
    if role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return role


def read_cookie(cookie_header: str, name: str) -> str | None:
    """从 Cookie 头里取指定名字的令牌。

    不用 `Headers.get("cookie")` 直接切分：SimpleCookie 能正确处理引号与
    同名 cookie 的多种形态，出错时返回空而不是抛。
    """
    if not cookie_header:
        return None
    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:  # 畸形 Cookie 头不该让整个请求 500
        return None
    morsel = jar.get(name)
    return morsel.value if morsel else None
