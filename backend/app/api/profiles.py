"""求职档案接口：上传简历后的结构化事实档案（JSON）。

档案是本会话所有求职功能的统一事实来源（对话 / 评分 / 面试 / 简历生成），
设计见 docs/2026-11-08-求职档案模块开发计划.md。
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Query

from app.core.deps import get_candidate_profile_service
from app.core.ownership import assert_conversation_owner, get_owner_key, require_writable
from app.core.response import fail, ok
from app.schemas.profile import (
    ProfileConfirmMissingRequest,
    ProfileExtractRequest,
    ProfileVariantRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1")


@router.post("/profile/extract")
def extract_profile(payload: ProfileExtractRequest, owner_key: str = Depends(get_owner_key)) -> dict:
    """手动提取（或重新提取）求职档案。

    提取是读素材 + 写一版新档案，属于写操作，要求会话可写。
    """
    conversation_id = (payload.conversation_id or "").strip()
    if not conversation_id:
        return fail("conversation_id 参数不能为空", code=400)

    require_writable(assert_conversation_owner(conversation_id, owner_key), owner_key)

    try:
        result = get_candidate_profile_service().extract_profile(
            conversation_id, direction=payload.direction
        )
    except ValueError as exc:
        return fail(str(exc), code=400)
    except Exception:
        logger.exception("档案提取失败：conversation_id=%s", conversation_id)
        return fail("档案提取失败，请稍后重试", code=500)
    return ok(result, message="档案已提取")


@router.get("/profile/latest")
def latest_profile(
    conversation_id: str = Query(default=""),
    owner_key: str = Depends(get_owner_key),
) -> dict:
    """会话内最新一版档案（含 missing 清单与 stale 标记）。

    没有档案时返回 data=None（不是 404）：前端把"还没有档案"当正常态渲染，
    引导用户上传简历，而不是弹错误。
    """
    conversation_id = (conversation_id or "").strip()
    if not conversation_id:
        return fail("conversation_id 参数不能为空", code=400)

    assert_conversation_owner(conversation_id, owner_key)
    try:
        result = get_candidate_profile_service().load_latest(conversation_id)
    except Exception:
        logger.exception("读取档案失败：conversation_id=%s", conversation_id)
        return fail("读取档案失败，请稍后重试", code=500)
    return ok({"profile": result}, message="查询成功")


@router.get("/profile/versions")
def list_profile_versions(
    conversation_id: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    owner_key: str = Depends(get_owner_key),
) -> dict:
    """会话内的档案版本列表（不含正文，供回看历史）。"""
    conversation_id = (conversation_id or "").strip()
    if not conversation_id:
        return ok({"profiles": []}, message="查询成功")
    assert_conversation_owner(conversation_id, owner_key)
    return ok(
        {"profiles": get_candidate_profile_service().list_profiles(conversation_id, limit)},
        message="查询成功",
    )


@router.post("/profile/variant")
def generate_profile_variant(
    payload: ProfileVariantRequest, owner_key: str = Depends(get_owner_key)
) -> dict:
    """为最新档案生成（或重生成）一个方向变体（排序/详略元数据，小模型一次调用）。

    变体不新建档案版本：事实层没有变化。已有同方向变体会被覆盖
    （用户重新决策了方向侧重）。
    """
    conversation_id = (payload.conversation_id or "").strip()
    if not conversation_id:
        return fail("conversation_id 参数不能为空", code=400)

    # 生成变体会更新档案行，属于写操作
    require_writable(assert_conversation_owner(conversation_id, owner_key), owner_key)

    try:
        result = get_candidate_profile_service().generate_direction_variant(
            conversation_id, payload.direction
        )
    except ValueError as exc:
        return fail(str(exc), code=400)
    except Exception:
        logger.exception(
            "方向变体生成失败：conversation_id=%s direction=%s",
            conversation_id, payload.direction,
        )
        return fail("方向变体生成失败，请稍后重试", code=500)
    return ok(result, message="方向变体已生成")


@router.get("/profile/view")
def get_profile_direction_view(
    conversation_id: str = Query(default=""),
    direction: str = Query(default=""),
    owner_key: str = Depends(get_owner_key),
) -> dict:
    """取指定方向的重排视图（按变体排序后的事实层数据，只读、不落库）。

    供简历生成/前端预览"这个方向下的档案长什么样"。
    """
    conversation_id = (conversation_id or "").strip()
    if not conversation_id:
        return fail("conversation_id 参数不能为空", code=400)

    assert_conversation_owner(conversation_id, owner_key)
    try:
        result = get_candidate_profile_service().get_direction_variant(conversation_id, direction)
    except ValueError as exc:
        return fail(str(exc), code=400)
    except Exception:
        logger.exception(
            "读取方向视图失败：conversation_id=%s direction=%s",
            conversation_id, direction,
        )
        return fail("读取方向视图失败，请稍后重试", code=500)
    return ok(result, message="查询成功")


@router.get("/profile/site")
def get_site_profile() -> dict:
    """站点档案的公开脱敏视图（无需登录，供「候选人档案」页展示）。

    联系方式与内部质量字段（missing/warnings/stale）不在视图里，
    见 site_profile_service.build_public_view。
    没有发布过站点档案时返回 profile=None（前端渲染"暂未发布"引导态）。
    """
    from app.services.site_profile_service import build_public_view, load_site_profile

    try:
        view = build_public_view(load_site_profile())
    except Exception:
        logger.exception("读取站点档案失败")
        return fail("读取站点档案失败，请稍后重试", code=500)
    return ok({"profile": view}, message="查询成功")


@router.post("/profile/confirm-missing")
def confirm_profile_missing(
    payload: ProfileConfirmMissingRequest, owner_key: str = Depends(get_owner_key)
) -> dict:
    """补齐档案 missing 字段（0 次 LLM，纯 JSON 操作）。

    认不出的键原样回在 ignored_fields 里，不会瞎猜落点。
    """
    conversation_id = (payload.conversation_id or "").strip()
    if not conversation_id:
        return fail("conversation_id 参数不能为空", code=400)

    fields = {
        str(k).strip(): str(v).strip()
        for k, v in (payload.fields or {}).items()
        if str(k).strip() and str(v).strip()
    }
    if not fields:
        return fail("fields 参数不能为空", code=400)

    # 写操作：档案行会被更新
    require_writable(assert_conversation_owner(conversation_id, owner_key), owner_key)

    try:
        result = get_candidate_profile_service().confirm_missing(conversation_id, fields)
    except ValueError as exc:
        return fail(str(exc), code=400)
    except Exception:
        logger.exception("档案补字段失败：conversation_id=%s", conversation_id)
        return fail("档案补字段失败，请稍后重试", code=500)
    return ok(result, message="已补齐字段" if result["applied_fields"] else "没有可识别的字段")
