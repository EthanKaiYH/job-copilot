"""文档上传与删除接口。

编排逻辑与旧版 DocumentHandler 一致：保存解析 → 绑定（parsed）→ 重建会话索引
→ 置为 indexed（失败置 failed 并重新抛出）→ 创建简历版本记录。
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, UploadFile

from app.services.document_index_service import index_write_lock
from app.core.config import settings
from app.core.deps import (
    get_conversation_store_service,
    get_document_index_service,
    get_document_parser_service,
)
from app.core.ownership import get_owner_key
from app.core.response import fail, ok
from app.repositories import DatabaseManager, ResumeVersionRepository
from app.schemas.document import DeleteDocumentRequest

router = APIRouter(prefix="/api/v1")


@router.post("/document/upload")
def upload_document(
    background_tasks: BackgroundTasks,
    conversation_id: str = Form(...),
    file: UploadFile = File(...),
    owner_key: str = Depends(get_owner_key),
) -> dict:
    conversation_id = conversation_id.strip()
    if not conversation_id:
        return fail("conversation_id 参数不能为空", code=400)
    if not (file.filename or "").strip():
        return fail("缺少上传文件", code=400)
    if file.size and file.size > settings.upload_max_content_length:
        return fail("文件大小超过上传限制", code=400)

    store_service = get_conversation_store_service()
    # writable：上传会往会话里塞文档并重建向量索引，只读的演示样本必须挡在写盘之前
    store_service.ensure_conversation_writable(conversation_id, owner_key=owner_key)

    parsed_document = get_document_parser_service().save_and_parse(conversation_id, file)
    # 取文档快照与发布索引共用写锁，避免并发上传/删除用过期列表覆盖新索引。
    with index_write_lock:
        document = store_service.bind_document(conversation_id, parsed_document, status="parsed")
        try:
            documents = store_service.get_conversation_documents(conversation_id)
            # A12：增量追加新文档，不再对全部文档重复 embedding；
            # 无索引/追加失败时服务内部自动退回全量重建
            get_document_index_service().add_document_to_index(conversation_id, document, documents)
            document = store_service.update_document_status(document["document_id"], "indexed")
        except Exception:
            store_service.update_document_status(document["document_id"], "failed")
            raise

    _create_resume_version(conversation_id, document, parsed_document)
    _schedule_profile_extraction(background_tasks, conversation_id, parsed_document)
    return ok({"document": document}, message="上传成功")


@router.post("/document/delete")
def delete_document(payload: DeleteDocumentRequest, owner_key: str = Depends(get_owner_key)) -> dict:
    document_id = payload.document_id.strip()
    if not document_id:
        return fail("document_id 参数不能为空", code=400)

    store_service = get_conversation_store_service()
    # 第三层授权：入参是 document_id，服务内部回查父会话判归属
    with index_write_lock:
        document = store_service.remove_document(document_id, owner_key=owner_key)
        _safe_delete(document.get("stored_path"))
        _safe_delete(document.get("parsed_text_path"))
        cid = document["conversation_id"]
        index = get_document_index_service()
        remaining = store_service.get_conversation_documents(cid)
        if remaining:
            try:
                index.rebuild_conversation_index(cid, remaining)
            except Exception:
                # 删除已提交，旧索引必须失效。下次上传因无索引自动全量重建。
                logging.getLogger(__name__).exception("删除文档后重建索引失败，清理旧索引")
                index.delete_conversation_index(cid)
                return ok(
                    {"document_id": document_id}, message="删除成功",
                    warnings=["文档已删除，索引重建失败，剩余文档暂不可检索，下次上传将重建索引"],
                )
        else:
            index.delete_conversation_index(cid)

    return ok({"document_id": document_id}, message="删除成功")


def _safe_delete(path: str | None) -> None:
    if path and os.path.exists(path):
        os.remove(path)


def _schedule_profile_extraction(
    background_tasks: BackgroundTasks, conversation_id: str, parsed_document: dict
) -> None:
    """上传成功后排一个后台档案提取。

    模式对齐 interviews._prefetch_question_bank：失败只留日志、不影响上传响应。
    char_count 闸门挡掉名片式短文档——拿它提取只会产出空档案。
    """
    if not settings.profile_auto_extract:
        return
    if (parsed_document.get("char_count") or 0) < settings.profile_extract_min_chars:
        return

    def _run() -> None:
        # 延迟导入：服务层会拉起会话/简历生成一串依赖，避免上传热路径的 import 成本
        from app.core.deps import get_candidate_profile_service

        try:
            get_candidate_profile_service().extract_profile(conversation_id)
        except Exception:
            import logging

            logging.getLogger(__name__).warning(
                "上传后自动提取档案失败（不影响上传）：conversation_id=%s",
                conversation_id,
                exc_info=True,
            )

    background_tasks.add_task(_run)


def _create_resume_version(conversation_id: str, document: dict, parsed_document: dict) -> None:
    """创建简历版本记录。

    读取 max_version_number 与写入必须在同一个事务里：SQLAlchemy 2.0 下
    先 execute()（自动开启事务）再显式 begin() 会抛
    InvalidRequestError("A transaction is already begun on this Session")，
    旧版 handler 正是这个写法，导致上传接口在索引成功后仍返回 500。
    """
    session = DatabaseManager.get_session()
    try:
        with session.begin():
            max_ver = ResumeVersionRepository.get_max_version_number(session, conversation_id)
            ResumeVersionRepository.create(
                session,
                version_id=f"rv_{uuid.uuid4().hex[:12]}",
                conversation_id=conversation_id,
                document_id=document["document_id"],
                version_number=max_ver + 1,
                original_name=document.get("original_name", ""),
                char_count=parsed_document.get("char_count", 0),
                created_at=datetime.now(),
            )
    finally:
        DatabaseManager.remove_session()
