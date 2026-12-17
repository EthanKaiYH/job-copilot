"""普通账号使用 HttpOnly Cookie，与管理员请求头分开处理。"""
from fastapi import APIRouter, Request, Response

from app.core.config import settings
from app.core.exceptions import ApiError
from app.core.ownership import USER_COOKIE_NAME, get_current_visitor_id
from app.core.response import ok
from app.schemas.user import RegisterRequest, UserLoginRequest
from app.services.user_account_service import get_user_account_service

router = APIRouter(prefix="/api/v1/user", tags=["user"])


def _authenticate(payload, request: Request, response: Response, *, register: bool):
    secure = request.url.scheme == "https"
    if not settings.is_dev and not secure:
        raise ApiError("请使用 HTTPS 访问登录注册页面", code=403)
    data, token = get_user_account_service().authenticate(
        payload.username, payload.password, get_current_visitor_id(request),
        register=register, nickname=getattr(payload, "nickname", ""),
        previous_token=request.cookies.get(USER_COOKIE_NAME, ""),
    )
    response.set_cookie(
        key=USER_COOKIE_NAME, value=token, max_age=settings.auth_token_expire_hours * 3600,
        path="/", httponly=True, samesite="lax", secure=secure,
    )
    return ok(data, message="注册成功" if register else "登录成功")


@router.post("/register")
def register(payload: RegisterRequest, request: Request, response: Response) -> dict:
    return _authenticate(payload, request, response, register=True)


@router.post("/login")
def login(payload: UserLoginRequest, request: Request, response: Response) -> dict:
    return _authenticate(payload, request, response, register=False)


@router.post("/logout")
def logout(request: Request, response: Response) -> dict:
    get_user_account_service().logout(request.cookies.get(USER_COOKIE_NAME, ""))
    response.delete_cookie(key=USER_COOKIE_NAME, path="/")
    return ok({"role": "guest"}, message="已退出登录")


@router.get("/me")
def me(request: Request, response: Response) -> dict:
    account = request.state.account
    if account:
        return ok({**account, "role": "user"})
    warnings = []
    if USER_COOKIE_NAME in request.cookies:
        response.delete_cookie(key=USER_COOKIE_NAME, path="/")
        warnings.append("登录状态已失效，请重新登录")
    return ok({"role": "guest", "username": "", "nickname": "", "display_name": ""}, warnings=warnings)
