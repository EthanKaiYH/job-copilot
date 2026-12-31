"""业务代码推演（ICT）训练只读接口：轮次状态与归档产物下载。

写操作（开局 / 作答 / 交卷 / 复练）只通过 Agent 的 `ict_training_tool` 入口，
本模块不提供任何创建或修改接口；所有查询都按 owner_key 做归属校验，
不存在与越权返回同一句 404（避免按 id 探测存在性）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse, Response

from app.core.ownership import get_owner_key
from app.core.response import fail, ok
from app.services.ict_training_service import (
    ARTIFACT_NOT_FOUND_MESSAGE,
    NOT_FOUND_MESSAGE,
    IctNotFound,
    IctTrainingService,
)

router = APIRouter(prefix="/api/v1/training/ict", tags=["ict-training"])


@router.get("/rounds/{round_id}")
def get_ict_round(round_id: str, owner_key: str = Depends(get_owner_key)) -> dict:
    """查询一轮 ICT 训练的公开状态（复盘前不含答案/判题卡，任何阶段不含数据根路径）。"""
    try:
        view = IctTrainingService().get_public_round((round_id or "").strip(), owner_key)
    except IctNotFound:
        return fail(NOT_FOUND_MESSAGE, code=404)
    return ok(view)


@router.get("/rounds/{round_id}/artifacts/{artifact_name:path}")
def download_ict_artifact(
    round_id: str,
    artifact_name: str,
    owner_key: str = Depends(get_owner_key),
):
    """下载归档产物：只白名单 score.md / index.csv，其余名称（含多段/编码斜杠路径）一律返回统一 404 信封。"""
    try:
        path, filename, filtered_bytes = IctTrainingService().get_artifact_download(
            (round_id or "").strip(), artifact_name, owner_key
        )
    except IctNotFound:
        return fail(ARTIFACT_NOT_FOUND_MESSAGE, code=404)
    if filtered_bytes is not None:
        return Response(
            content=filtered_bytes,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Content-Type-Options": "nosniff",
            },
        )
    return FileResponse(
        path,
        filename=filename,
        media_type="application/octet-stream",
        headers={"X-Content-Type-Options": "nosniff"},
    )