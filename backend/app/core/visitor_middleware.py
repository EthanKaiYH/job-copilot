"""纯 ASGI 身份边界，覆盖同步接口、流式生成器和请求内后台任务。"""
from __future__ import annotations

import secrets
import threading
from collections import Counter

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings
from app.core.ownership import (
    ADMIN_OWNER, USER_COOKIE_NAME, VISITOR_COOKIE_MAX_AGE, VISITOR_COOKIE_NAME,
    VISITOR_PREFIX, request_owner_scope,
)
from app.core.response import fail
from app.core.rate_limit import match_rule
from app.core.security import create_visitor_token, decode_user, decode_visitor, get_current_role, read_cookie
from app.services.user_account_service import get_user_account_service
from app.services.agent_runtime import CapacityExceeded, ai_slot


class VisitorMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        # 单 worker。访客写入和归属迁移不能交错，互斥只覆盖同一访客。
        self._lock = threading.Lock()
        self._writers = Counter()
        self._moving = set()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] == "OPTIONS":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        writing = scope["method"] not in ("GET", "HEAD")
        path = scope["path"].rstrip("/")
        origin = headers.get("origin")
        if writing and origin:
            allowed = {f"{scope['scheme']}://{headers.get('host', '')}", *settings.cors_allow_origins}
            if settings.is_dev:
                allowed.update(("http://localhost:5174", "http://127.0.0.1:5174"))
            if origin not in allowed:
                await JSONResponse(fail("请求来源不受信任", code=403), 403)(scope, receive, send)
                return

        raw = headers.get("cookie", "")
        visitor = decode_visitor(read_cookie(raw, VISITOR_COOKIE_NAME))
        visitor_id = visitor or f"{VISITOR_PREFIX}{secrets.token_hex(12)}"
        token = read_cookie(raw, USER_COOKIE_NAME)
        key = decode_user(token)
        account = None
        if key:
            account = await run_in_threadpool(get_user_account_service().resolve, token, key)
        user_key = account["owner_key"] if account else ""
        owner = user_key or visitor_id
        state = scope.setdefault("state", {})
        state.update(visitor_id=visitor_id, user_key=user_key, owner_key=owner, account=account)
        admin = get_current_role(headers.get("x-admin-token", "")) == "admin"
        if token and not account and not admin and not path.startswith("/api/v1/user/") and path.startswith("/api/"):
            # 不把失效的账号请求静默变为访客写入。
            response = JSONResponse(fail("登录状态已失效，请刷新页面", code=401), 401)
            response.delete_cookie(USER_COOKIE_NAME, path="/")
            await response(scope, receive, send)
            return

        async def send_response(message: Message) -> None:
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                if path.startswith(("/api/", "/conversation/image/")):
                    out["Cache-Control"] = "private, no-store"
                if not visitor:
                    secure = "; Secure" if scope["scheme"] == "https" else ""
                    out.append("set-cookie", (
                        f"{VISITOR_COOKIE_NAME}={create_visitor_token(visitor_id)}; "
                        f"Path=/; Max-Age={VISITOR_COOKIE_MAX_AGE}; HttpOnly; SameSite=Lax{secure}"
                    ))
            await send(message)

        moving = path in ("/api/v1/user/register", "/api/v1/user/login") and writing
        track = moving or (writing and not user_key and not admin)
        if track:
            with self._lock:
                busy = visitor_id in self._moving or (moving and self._writers[visitor_id] > 0)
                if not busy:
                    self._writers[visitor_id] += 1
                    if moving:
                        self._moving.add(visitor_id)
            if busy:
                await JSONResponse(fail("当前浏览器有任务进行中，请完成后重试", code=409))(scope, receive, send)
                return
        try:
            with request_owner_scope(ADMIN_OWNER if admin else owner):
                # 非聊天 AI 接口复用同一轻量容量池，聊天在服务层已占位。
                rule = match_rule(scope)
                if rule and rule[0] == "ai" and not path.startswith("/api/v1/conversation/chat"):
                    try:
                        with ai_slot(False):
                            await self.app(scope, receive, send_response)
                    except CapacityExceeded as exc:
                        await JSONResponse(fail(str(exc), code=429), 429)(scope, receive, send_response)
                else:
                    await self.app(scope, receive, send_response)
        finally:
            if track:
                with self._lock:
                    self._writers[visitor_id] -= 1
                    if not self._writers[visitor_id]:
                        del self._writers[visitor_id]
                    if moving:
                        self._moving.discard(visitor_id)
