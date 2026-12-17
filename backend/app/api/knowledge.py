"""内置面试知识库接口。

动态更新链路：提交内容 / AI 自主扩充 → AI 审核（是否面试相关 + 查重）→
通过才入库并增量更新向量索引，拒绝结果留审计；全部 fail-closed。
"""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends, Query

from app.core.deps import get_builtin_knowledge_service
from app.core.response import fail, ok
from app.core.security import require_admin
from app.schemas.knowledge import (
    KnowledgeImportRequest,
    KnowledgeSubmitRequest,
    KnowledgeUpdateRequest,
    SelfExpandRequest,
)
from app.utils import ResourceUtils

router = APIRouter(prefix="/api/v1")


@router.post("/knowledge/rebuild")
def rebuild_knowledge(_role: str = Depends(require_admin)) -> dict:
    """重建全量向量索引。

    管理员专属：FAISS 重建要读全量语料并重算 embedding，单核机器上
    几百毫秒到数秒，公网可触发等于给了一个免费的 CPU 打满按钮。
    """
    result = get_builtin_knowledge_service().rebuild_index()
    return ok(result, message=f"知识库索引重建完成，共 {result['chunk_count']} 个文本块")


@router.post("/knowledge/entries")
def submit_knowledge(payload: KnowledgeSubmitRequest, _role: str = Depends(require_admin)) -> dict:
    """提交内容 → AI 审核 → 通过自动入库。

    管理员专属：匿名可调用时任何人都能无限触发主模型审核（烧 token 预算），
    通过的内容还会写进全站共享知识库、注入所有用户的对话上下文。
    """
    result = get_builtin_knowledge_service().add_entry(payload.content, source="user")
    message = (
        "审核通过，已加入知识库"
        if result["approved"]
        else f"未通过审核：{result['review']['reason'] or '仅收录面试相关内容'}"
    )
    return ok(result, message=message)


@router.get("/knowledge/entries")
def list_knowledge_entries(
    status: str = Query(default="approved"),
    limit: int = Query(default=50, ge=1, le=200),
    _role: str = Depends(require_admin),
) -> dict:
    """按状态列出条目。

    管理员专属：与提交接口同一权限口径——被拒条目与拒绝原因属内部审核
    信息，不对匿名访客开放。
    """
    try:
        entries = get_builtin_knowledge_service().list_entries(status, limit)
    except ValueError as exc:
        return fail(str(exc), code=400)
    return ok({"entries": entries, "total": len(entries)})


@router.delete("/knowledge/entries/{entry_id}")
def delete_knowledge_entry(entry_id: str, _role: str = Depends(require_admin)) -> dict:
    """删除条目。

    管理员专属：删除会连带重建索引，是破坏性且不可撤销的操作，
    之前挂在公网上等于任何人都能清空知识库。前端也没有暴露入口。
    种子条目（source=seed）为软删：标记 rejected 留审计，常量不会复活。
    """
    try:
        get_builtin_knowledge_service().remove_entry(entry_id)
    except ValueError as exc:
        return fail(str(exc), code=404 if "不存在" in str(exc) else 400)
    return ok({"entry_id": entry_id}, message="已删除并重建索引")


@router.put("/knowledge/entries/{entry_id}")
def update_knowledge_entry(
    entry_id: str, payload: KnowledgeUpdateRequest, _role: str = Depends(require_admin)
) -> dict:
    """管理员编辑条目（含种子条目），只更新传入的字段并重建索引。

    管理员专属：管理员即审核者，编辑不再走 AI 审核。
    """
    try:
        entry = get_builtin_knowledge_service().update_entry(
            entry_id,
            title=payload.title,
            category=payload.category,
            content=payload.content,
        )
    except ValueError as exc:
        return fail(str(exc), code=404 if "不存在" in str(exc) else 400)
    return ok(entry, message="已更新并重建索引")


@router.post("/knowledge/import")
def import_knowledge_entries(
    payload: KnowledgeImportRequest, _role: str = Depends(require_admin)
) -> dict:
    """管理员批量导入：dry_run（默认 true）只返回 new/duplicate/invalid 判定报告。

    管理员专属：确认导入（dry_run=false）时只写入 new 条目，整个批次
    只重建一次索引；dry-run 不落库。
    """
    try:
        result = get_builtin_knowledge_service().import_entries(
            payload.entries, dry_run=payload.dry_run
        )
    except ValueError as exc:
        return fail(str(exc), code=400)
    message = (
        f"试运行完成：新增 {result['new']}，重复 {result['duplicate']}，无效 {result['invalid']}"
        if result["dry_run"]
        else f"导入完成：新增 {result['new']} 条，重复 {result['duplicate']}，无效 {result['invalid']}"
    )
    return ok(result, message=message)


@router.get("/knowledge/export")
def export_knowledge_entries(
    status: str = Query(default="approved"),
    _role: str = Depends(require_admin),
) -> dict:
    """管理员导出完整语料（含未入库常量，source=builtin），带 sha256 校验。

    管理员专属：导出文件可能夹带用户提交内容，按敏感数据对待——
    见 docs/audit-remediation/kb/BACKUP_RESTORE.md 的隐私检查。
    """
    try:
        data = get_builtin_knowledge_service().export_entries(status)
    except ValueError as exc:
        return fail(str(exc), code=400)
    return ok(data, message=f"已导出 {data['count']} 条")


@router.post("/knowledge/self-expand")
def self_expand_knowledge(
    payload: SelfExpandRequest, _role: str = Depends(require_admin)
) -> dict:
    """AI 自主扩充：生成候选并自审，通过才入库。

    管理员专属：一次要连烧多条生成 + 审核的模型调用，访客可触发的话
    单站 token 预算会被这一个按钮吃掉大半。
    """
    result = get_builtin_knowledge_service().self_expand(payload.count)
    return ok(
        result,
        message=f"AI 扩充完成：新增 {len(result['added'])} 条，驳回 {len(result['rejected'])} 条",
    )


@router.get("/knowledge/query")
def query_knowledge(
    query: str = Query(default=""),
    k: int = Query(default=3, ge=1, le=20),
    category: str = Query(default=""),
) -> dict:
    query = query.strip()
    if not query:
        return fail("query 参数不能为空", code=400)

    results = get_builtin_knowledge_service().retrieve(
        query,
        k=k,
        category=category.strip() or None,
        # 用户主动搜知识库：放宽门槛（对话注入用 settings 里更严的默认值，
        # 否则弱相关条目会被当作"用户经历"混进简历）
        score_threshold=0.3,
    )
    return ok({"results": results, "total": len(results)})


@router.get("/knowledge/categories")
def knowledge_categories() -> dict:
    return ok({"categories": get_builtin_knowledge_service().list_categories()})


@router.get("/knowledge/status")
def knowledge_status() -> dict:
    index_dir = ResourceUtils.get_resource_path("faiss_index_knowledge")
    exists = os.path.isdir(index_dir)
    has_files = False
    if exists:
        has_files = any(name.endswith(".faiss") for name in os.listdir(index_dir))

    service = get_builtin_knowledge_service()
    stats = service.corpus_stats()
    status = service.index_status()
    return ok({
        "index_exists": exists and has_files,
        "total_documents": stats["total"],
        "categories": stats["categories"],
        # ISSUE-10：索引里实际条目数与是否和语料同步（索引缺失时 indexed_count 为 null）
        "indexed_count": status["indexed_count"],
        "index_synced": status["synced"],
    })
