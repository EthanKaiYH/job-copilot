"""RCC 训练只读 GET API：公开状态 + 白名单产物下载。

- 不存在 / 越权 / 非法 artifact 名 / 未 reveal 的 card / 非本人的 transcript
  全部返回同一文案与同一 code（404），不泄漏存在性；
- 不返回数据根绝对路径、数据库整行或隐藏卡（revealed 前）；
- 下载使用 FileResponse attachment + nosniff。
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse

from app.core.ownership import get_owner_key
from app.core.response import fail, ok
from app.services.rcc_training_service import (
    RCC_NOT_FOUND_MESSAGE,
    RccNotFoundError,
    RccTrainingService,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/training/rcc", tags=["training-rcc"])


@router.get("/rounds/{round_id}")
def get_rcc_round_status(round_id: str, owner_key: str = Depends(get_owner_key)):
    try:
        payload = RccTrainingService().get_public_status(round_id, owner_key)
    except RccNotFoundError:
        return fail(RCC_NOT_FOUND_MESSAGE, code=404)
    except Exception:  # noqa: BLE001 - 不把内部路径/异常细节返回给客户端
        logger.warning("RCC 状态查询失败", exc_info=True)
        return fail("训练状态查询失败", code=500)
    return ok(payload)


@router.get("/rounds/{round_id}/artifacts/{artifact_name:path}")
def download_rcc_artifact(
    round_id: str,
    artifact_name: str,
    owner_key: str = Depends(get_owner_key),
):
    try:
        path, media_type = RccTrainingService().resolve_artifact(
            round_id, owner_key, artifact_name
        )
    except RccNotFoundError:
        return fail(RCC_NOT_FOUND_MESSAGE, code=404)
    except Exception:  # noqa: BLE001
        logger.warning("RCC 产物读取失败", exc_info=True)
        return fail("训练产物读取失败", code=500)
    return FileResponse(
        path,
        media_type=media_type,
        filename=artifact_name,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/{rest:path}", include_in_schema=False)
def rcc_training_not_found(rest: str):
    """前缀下任何非法/多余路径（含被编码的斜杠与 ..）统一返回同一 404 信封。"""
    return fail(RCC_NOT_FOUND_MESSAGE, code=404)