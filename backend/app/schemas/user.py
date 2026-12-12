"""注册用户相关请求模型。"""

from __future__ import annotations

from pydantic import BaseModel


class RegisterRequest(BaseModel):
    username: str = ""
    password: str = ""
    nickname: str = ""


class UserLoginRequest(BaseModel):
    username: str = ""
    password: str = ""
