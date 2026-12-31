"""会话与图片接口。

行为对齐旧版 ConversationHandler，保持契约不变：
- 错误信封的 code 为 HTTP 语义整数（400/500），HTTP 状态保持 200；
- 图片 URL 固定为 /conversation/image/<conversation_id>/<filename>——
  该格式被 ConversationChatService._parse_image_url 硬校验，且已持久化
  在历史消息的 markdown 占位符中，不能加 /api/v1 前缀或改变结构。
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import shutil
import uuid

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.deps import (
    get_agent_run_service,
    get_conversation_chat_service,
    get_conversation_store_service,
    get_document_index_service,
)
from app.core.llm_usage import check_chat_quota
from app.core.stream_lifecycle import stream_lifecycle_scope
from app.core.model_policy import resolve_model
from app.services.agent_runtime import CapacityExceeded
from app.core.model_scope import request_conversation_scope, request_model_scope
from app.core.ownership import (
    ADMIN_OWNER,
    assert_conversation_owner,
    get_owner_key,
    request_owner_scope,
    storage_owner_key,
)
from app.core.perf_trace import trace_scope
from app.core.response import fail, ok
from app.core.security import get_current_role
from app.repositories.mysql_base import DatabaseManager
from app.services.generated_file_service import (
    delete_generated_files,
    lookup_generated_file,
    unlink_generated_files,
)
from app.schemas.conversation import (
    AppendRunMessageRequest,
    ChatRequest,
    CreateConversationRequest,
    DeleteConversationRequest,
    PinConversationRequest,
)
from app.services.agent_run_service import AgentRunNotFound
from app.utils import ResourceUtils, skill_loader

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1")
image_router = APIRouter()

_SAFE_SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")


def _skill_error(skill: str) -> str | None:
    """校验请求里带的技能名。

    用全量清单而不是面板清单：interview / make-resume 只是不在面板里露面，
    真被显式传进来仍要按各自策略处理（见 _apply_skill），不能在这里拒掉。
    白名单的真正目的是挡住任意字符串进系统提示。
    """
    if not skill:
        return None
    valid = {item["name"] for item in skill_loader.list_skills(visible_only=False)}
    if skill not in valid:
        return f"未知技能：{skill}"
    return None


def _is_safe_segment(value: str) -> bool:
    return bool(value) and value not in {".", ".."} and bool(_SAFE_SEGMENT_PATTERN.fullmatch(value))


def _normalize_public_mode(mode: str) -> tuple[str, bool]:
    """对外 mode 归一化（ISSUE-13，D5=映射 rag）：`memory` 下线并映射为 `rag`。

    只在 API 层做，Service 内部的 memory 分支保留——直接测 Service 的用例
    （test_perf_trace.py 等）与历史 `mode='memory'` 消息的只读展示不受影响。
    其他值原样返回：Service 的"未知回落 agent"规则维持原状，老客户端不会被
    静默升级成带工具、更贵的 agent 请求。返回 (归一化后的 mode, 是否已弃用)。
    """
    if mode == "memory":
        logger.warning("mode=memory 已下线，本次请求按 rag 处理")
        return "rag", True
    return mode, False


def _next_or_none(iterator):
    """在线程池里取下一项，并清理该执行线程自己创建的 Session。

    AnyIO 可能把不同次 next 调度到不同 worker；只 close 业务 Session 不会清掉
    scoped_session 的线程本地注册。入口已有活跃事务则属于调用方，不能代为清理。
    """
    borrowed = DatabaseManager.session_in_transaction()
    try:
        return next(iterator)
    except StopIteration:
        return None
    finally:
        if not borrowed:
            DatabaseManager.remove_session()


@router.post("/conversation/create")
def create_conversation(
    payload: CreateConversationRequest,
    response: Response,
    owner_key: str = Depends(get_owner_key),
) -> dict:
    normalized_mode, deprecated = _normalize_public_mode(payload.mode)
    if deprecated:
        response.headers["X-Deprecated-Mode"] = "memory -> rag"
    conversation = get_conversation_store_service().create_conversation(
        title=payload.title, mode=normalized_mode, owner_key=storage_owner_key(owner_key)
    )
    return ok(conversation, message="创建成功")


@router.get("/conversation/list")
def list_conversations(limit: int = Query(default=50, ge=1, le=500), owner_key: str = Depends(get_owner_key)) -> dict:
    conversations = get_conversation_store_service().list_conversations(
        limit=limit, owner_key=owner_key
    )
    return ok({"conversations": conversations}, message="查询成功")


@router.get("/conversation/detail")
def conversation_detail(conversation_id: str = Query(default=""), owner_key: str = Depends(get_owner_key)) -> dict:
    conversation_id = conversation_id.strip()
    if not conversation_id:
        return fail("conversation_id 参数不能为空", code=400)
    detail = get_conversation_store_service().get_conversation_detail(
        conversation_id, owner_key=owner_key
    )
    return ok(detail, message="查询成功")


@router.post("/conversation/chat")
def conversation_chat(
    payload: ChatRequest,
    request: Request,
    response: Response,
    role: str = Depends(get_current_role),
    owner_key: str = Depends(get_owner_key),
) -> dict:
    conversation_id = payload.conversation_id.strip()
    query = payload.query.strip()
    image_urls = [item.strip() for item in payload.image_urls if item and item.strip()]
    skill = (payload.skill or "").strip()
    skill_option = (payload.skill_option or "").strip()

    if not conversation_id:
        return fail("conversation_id 参数不能为空", code=400)
    if not query and not image_urls:
        return fail("query 参数不能为空", code=400)
    if settings.chat_query_max_chars > 0 and len(query) > settings.chat_query_max_chars:
        # 长度校验必须在配额检查与任何昂贵操作之前（issue-04）
        return fail(f"query 超过长度上限（{settings.chat_query_max_chars} 字符）", code=400)
    skill_error = _skill_error(skill)
    if skill_error:
        return fail(skill_error, code=400)

    # 对外 mode 归一化（ISSUE-13）：memory 映射 rag，响应头标记弃用；
    # 计时与落库都用归一化后的值，trace 里的 mode 就是真实生效的模式
    normalized_mode, deprecated_mode = _normalize_public_mode(payload.mode)
    if deprecated_mode:
        response.headers["X-Deprecated-Mode"] = "memory -> rag"

    # 每日配额熔断（访客），管理员豁免：放在一切昂贵操作之前
    quota_error = check_chat_quota(role=role, owner_key=owner_key)
    if quota_error:
        return fail(quota_error[1], code=quota_error[0])

    try:
        with trace_scope("chat", conversation_id=conversation_id, mode=normalized_mode) as trace, request_model_scope(
            payload.model, role
        ), request_conversation_scope(conversation_id), request_owner_scope(owner_key):
            result = get_conversation_chat_service().chat(
                conversation_id, query, normalized_mode, image_urls, skill, skill_option
            )
    except CapacityExceeded as exc:
        return fail(str(exc), code=429)
    except ValueError as exc:
        return fail(str(exc), code=400)
    # Server-Timing 会暴露内部阶段耗时：服务端开关和请求头都要打开才返回
    if settings.perf_trace_header and request.headers.get("x-perf-trace") == "1":
        response.headers["Server-Timing"] = trace.to_server_timing()
    # 工具链异常结束的告警从 data 提升到信封，让前端拦截器统一提示
    warnings = result.pop("warnings", None) or []
    # 旧契约：信封 message 携带回答文本，data 携带完整结果
    return ok(result, message=result["answer"], degraded=bool(warnings), warnings=warnings)


@router.post("/conversation/chat/stream")
def conversation_chat_stream(
    payload: ChatRequest,
    role: str = Depends(get_current_role),
    owner_key: str = Depends(get_owner_key),
):
    """SSE 流式问答：meta -> delta* -> sources -> verification -> done。"""
    conversation_id = payload.conversation_id.strip()
    query = payload.query.strip()
    image_urls = [item.strip() for item in payload.image_urls if item and item.strip()]
    skill = (payload.skill or "").strip()
    skill_option = (payload.skill_option or "").strip()

    if not conversation_id:
        return fail("conversation_id 参数不能为空", code=400)
    if not query and not image_urls:
        return fail("query 参数不能为空", code=400)
    if settings.chat_query_max_chars > 0 and len(query) > settings.chat_query_max_chars:
        # 与非流式一致：流一旦开始就没有"整体失败"的语义，必须在生成器启动前拒绝
        return fail(f"query 超过长度上限（{settings.chat_query_max_chars} 字符）", code=400)
    skill_error = _skill_error(skill)
    if skill_error:
        return fail(skill_error, code=400)

    # 每日配额熔断（访客）：必须在生成器启动前拒绝——流一旦开始，
    # 中途就没有"整体失败"的语义了。这里走统一信封 JSON（HTTP 200 + code 429），
    # 前端 sendStream 发现响应不是 text/event-stream 时按信封报错。
    quota_error = check_chat_quota(role=role, owner_key=owner_key)
    if quota_error:
        return fail(quota_error[1], code=quota_error[0])

    # 对外 mode 归一化（ISSUE-13）：memory 映射 rag。弃用标记写在
    # StreamingResponse 的 headers 上（见函数末尾）
    normalized_mode, deprecated_mode = _normalize_public_mode(payload.mode)

    # 模型白名单先在端点内校验（快速失败），作用域必须在生成器内部开启——
    # 生成器在响应阶段才被消费，端点里 with 一下就退出时生成器还没跑
    try:
        selected_model = resolve_model(role, payload.model)
    except ValueError as exc:
        return fail(str(exc), code=400)

    def sse(event: str, data) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    async def generate():
        # 为什么不用同步生成器：starlette 的 iterate_in_threadpool 每次 __next__ 都
        # 在新 context 拷贝里执行，第一次迭代 set 的 ContextVar token 到后续迭代 reset
        # 时会抛 ValueError（Token was created in a different Context），
        # 恰好炸在 done 之后的验证阶段——用户看到的是"字打完了又冒出一段报错"。
        # 这里把整个生成器固定在同一个 context 里驱动，模型作用域在整条流上保持一致。
        iterator = get_conversation_chat_service().chat_stream(
            conversation_id, query, normalized_mode, image_urls, skill, skill_option
        )
        # 计时作用域必须和模型作用域一样在生成器内部开启：端点里 with 一下就退出时，
        # 生成器还没被消费，整条流的耗时不会被记到任何 trace 上。
        with trace_scope(
            "chat_stream", conversation_id=conversation_id, mode=normalized_mode
        ) as trace, request_model_scope(selected_model, role), request_conversation_scope(
            conversation_id
        ), request_owner_scope(owner_key), stream_lifecycle_scope() as lifecycle:
            ctx = contextvars.copy_context()  # 必须在 scope 内取，才带上本次模型与会话
            # 断线收尾用：meta 里的 run_id 与"是否已经正常结束"
            state = {"run_id": "", "finished": False}
            consumed = False
            try:
                while True:
                    event = await run_in_threadpool(ctx.run, _next_or_none, iterator)
                    if event is None:
                        consumed = True
                        break
                    # ttft/done 记在 trace 对象上而不是靠 ContextVar：async 生成器的
                    # 每次 __anext__ 未必在同一份 context 里，对象本身是共享的
                    if event["event"] == "delta" and "ttft_ms" not in trace.attrs:
                        trace.attrs["ttft_ms"] = round(trace.elapsed_ms(), 1)
                    elif event["event"] == "done":
                        trace.attrs["done_ms"] = round(trace.elapsed_ms(), 1)
                        state["finished"] = True
                    elif event["event"] == "meta":
                        state["run_id"] = (event["data"] or {}).get("run_id") or ""
                    yield sse(event["event"], event["data"])
            except PermissionError as exc:
                # 演示样本只读。单独分支：落到下面的 Exception 会变成"服务器内部错误"，
                # 前端就分不清"我点了只读样本"和"后端挂了"
                yield sse("error", {"message": str(exc), "code": 403})
            except CapacityExceeded as exc:
                yield sse("error", {"message": str(exc), "code": 429})
            except ValueError as exc:
                yield sse("error", {"message": str(exc)})
            except Exception as exc:
                logger.exception("流式问答异常: %s", exc)
                yield sse("error", {"message": f"服务器内部错误: {exc}"})
            finally:
                lifecycle.finish("GeneratorExit" if consumed else "ClientDisconnected")
                # 客户端断开（关标签页、断网、切走）时 starlette 取消这个 async 生成器，
                # 但同步生成器还在线程里跑，它自己的 finally 要等被回收才执行——实测
                # 结果是任务一直停在 running（同一会话只允许一个运行中任务，那个会话
                # 就再也发不出消息）。这里显式标记放弃，让仍在跑的生成器在下一个
                # 检查点/收尾时看到 failed 并丢弃结果。
                #
                # 用同步调用而不是 await：取消路径上再 await 会被立刻再次取消，
                # finally 里的收尾就成了看运气。一次主键更新，阻塞代价可以接受。
                # abandon 在当前事件循环线程执行，因此也要清理该线程的 scoped Session。
                borrowed = DatabaseManager.session_in_transaction()
                try:
                    if state["run_id"] and not state["finished"]:
                        try:
                            get_agent_run_service().abandon_run(state["run_id"], "客户端断开")
                            logger.info("客户端断开，已放弃任务 %s", state["run_id"])
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("断线收尾失败 run=%s: %s", state["run_id"], exc)
                finally:
                    if not borrowed:
                        DatabaseManager.remove_session()

    stream_headers = {
        "Cache-Control": "no-cache",
        # Nginx 反代时禁用缓冲，保证打字机效果
        "X-Accel-Buffering": "no",
    }
    if deprecated_mode:
        # 弃用标记走响应头而不是信封 warnings：ok() 只要带 warnings 就会把
        # degraded 置真，前端会对整条流弹"结果不可信"的提示
        stream_headers["X-Deprecated-Mode"] = "memory -> rag"
    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers=stream_headers,
    )


@router.post("/conversation/runs/{run_id}/messages")
def append_run_message(
    run_id: str, payload: AppendRunMessageRequest, owner_key: str = Depends(get_owner_key)
) -> dict:
    """运行中追加指令。

    四种明确的业务结果，统一走 HTTP 200 + `data.status`，前端按 status 分支：

    - `accepted`：已入队，等当前 Agent 在检查点消费；
    - `duplicate`：同一个 client_message_id 重发，返回已有状态，不重复写；
    - `run_not_active`：任务已结束，**没有入队**。前端要保留草稿让用户决定
      是作为新消息发出去还是丢掉——静默丢弃是最糟的处理；
    - `too_many`：本任务追加条数已达上限，**没有入队**，同样保留草稿。

    不用 error 信封回这两种状态：它们不是错误，是需要前端继续交互的状态。
    """
    run_id = (run_id or "").strip()
    if not run_id:
        return fail("run_id 不能为空", code=400)
    try:
        result = get_agent_run_service().append_message(
            run_id, owner_key, payload.client_message_id, payload.content
        )
    except PermissionError as exc:
        return fail(str(exc), code=403)
    except AgentRunNotFound as exc:
        return fail(str(exc), code=404)
    except ValueError as exc:
        return fail(str(exc), code=400)
    return ok(result, message="已收到")


@router.post("/conversation/runs/{run_id}/abandon")
def abandon_run(run_id: str, owner_key: str = Depends(get_owner_key)) -> dict:
    """显式放弃一个运行中的任务。

    前端点"停止生成"时调用。不调的话任务会一直是 running：用户停止后再问下一个
    问题会被"同一会话只允许一个运行中任务"挡住，而那个任务可能还在后台跑几十秒。
    这也意味着放弃之后本轮的回答**不会**再被当成正常结果——与"点了停止"的预期一致。
    """
    run_id = (run_id or "").strip()
    if not run_id:
        return fail("run_id 不能为空", code=400)
    service = get_agent_run_service()
    try:
        # 越权与不存在共用同一句，不泄漏存在性
        result = service.abandon_run(run_id, "用户主动停止", owner_key=owner_key)
    except AgentRunNotFound as exc:
        return fail(str(exc), code=404)
    return ok(result, message="已停止")


@router.post("/conversation/pin")
def pin_conversation(payload: PinConversationRequest, owner_key: str = Depends(get_owner_key)) -> dict:
    """置顶 / 取消置顶（幂等）。排序由服务端负责，前端拿到后重拉列表即可。"""
    conversation_id = payload.conversation_id.strip()
    if not conversation_id:
        return fail("conversation_id 参数不能为空", code=400)
    try:
        result = get_conversation_store_service().set_conversation_pinned(
            conversation_id, payload.pinned, owner_key=owner_key
        )
    except ValueError as exc:
        return fail(str(exc), code=400)
    return ok(result, message="置顶成功" if payload.pinned else "已取消置顶")


@router.post("/conversation/delete")
def delete_conversation(payload: DeleteConversationRequest, owner_key: str = Depends(get_owner_key)) -> dict:
    """删除会话：单事务级联清理全部关联数据，事务成功后清理文件与向量索引。"""
    import shutil

    conversation_id = payload.conversation_id.strip()
    if not conversation_id:
        return fail("conversation_id 参数不能为空", code=400)

    # 越权时这里抛「会话不存在」，后面的文件清理根本不会执行——
    # 这个顺序很重要：先校验再删文件，否则别人传个别人的 ID 就能删掉一堆目录
    result = get_conversation_store_service().delete_conversation(
        conversation_id, owner_key=owner_key
    )
    cleanup = result.pop("_cleanup", None) or {}

    for rel in (
        os.path.join("uploads", conversation_id),
        os.path.join("parsed_docs", conversation_id),
        os.path.join("faiss_index_uploads", conversation_id),
        os.path.join("uploads", "images", conversation_id),
    ):
        shutil.rmtree(ResourceUtils.get_resource_path(rel), ignore_errors=True)
    # 交付文件是散落在 generated_docs 里的，得先按登记表查出名字再逐个删，
    # 否则这个目录只增不减（旧代码就是没有这一步）
    unlink_generated_files(
        delete_generated_files(conversation_id),
        ResourceUtils.get_resource_path(_FILE_DOWNLOAD_DIR),
    )
    get_document_index_service().delete_conversation_index(conversation_id)

    rcc_items = cleanup.get("rcc_rounds") or []
    if rcc_items:
        try:
            from app.services.rcc_training_service import RccTrainingService

            RccTrainingService().cleanup_deleted_rounds(rcc_items)
        except Exception as exc:  # noqa: BLE001 磁盘清理失败不破坏删除成功响应
            logger.warning("清理已删会话的 RCC 磁盘产物失败 conversation_id=%s: %s", conversation_id, exc)

    ict_items = cleanup.get("ict_rounds") or []
    if ict_items:
        try:
            from app.services.ict_training_service import IctTrainingService

            IctTrainingService().cleanup_deleted_rounds(ict_items)
        except Exception as exc:  # noqa: BLE001 磁盘清理失败不破坏删除成功响应
            logger.warning("清理已删会话的 ICT 磁盘产物失败 conversation_id=%s: %s", conversation_id, exc)

    return ok({"conversation_id": result["conversation_id"]}, message="删除成功")


@router.post("/conversation/image/upload")
def upload_image(
    conversation_id: str = Form(...),
    file: UploadFile = File(...),
    owner_key: str = Depends(get_owner_key),
) -> dict:
    conversation_id = conversation_id.strip()
    original_filename = file.filename or ""
    if not conversation_id:
        return fail("conversation_id 参数不能为空", code=400)
    if not _is_safe_segment(conversation_id):
        return fail("conversation_id 非法", code=400)
    if not original_filename.strip():
        return fail("文件名不能为空", code=400)

    extension = os.path.splitext(original_filename)[1].lower().lstrip(".")
    if extension not in settings.image_allowed_extensions:
        return fail("仅支持上传 png、jpg、jpeg、webp 格式的图片", code=400)
    if not (file.content_type or "").startswith("image/"):
        return fail("上传文件不是合法图片", code=400)
    if file.size and file.size > settings.upload_max_content_length:
        return fail("文件大小超过上传限制", code=400)

    get_conversation_store_service().ensure_conversation_writable(conversation_id, owner_key=owner_key)
    save_dir = ResourceUtils.ensure_resource_dir(os.path.join("uploads", "images", conversation_id))
    stored_name = f"img_{uuid.uuid4().hex[:12]}.{extension}"
    save_path = os.path.join(save_dir, stored_name)
    with open(save_path, "wb") as output_file:
        shutil.copyfileobj(file.file, output_file)

    image_url = f"/conversation/image/{conversation_id}/{stored_name}"
    return ok(
        {
            "image_url": image_url,
            "filename": stored_name,
            "mime_type": file.content_type or f"image/{extension}",
        },
        message="图片上传成功",
    )


_FILE_DOWNLOAD_DIR = "generated_docs"


@router.get("/conversation/file/{filename}")
def serve_generated_file(filename: str, owner_key: str = Depends(get_owner_key)):
    """下载会话过程中生成的交付文件（如 html_document_tool 产出的 HTML 简历）。

    一律以 attachment 方式下发，避免服务端托管的用户内容在本站域内被浏览器直接渲染成页面。

    归属靠生成时登记的 `generated_files` 表反查——文件名本身不含会话信息，
    没有这张表的话"知道文件名就能下载"是唯一的保护。
    """
    if not _is_safe_segment(filename):
        return fail("filename 非法", code=400)

    conversation_id = lookup_generated_file(filename)
    if conversation_id is None:
        # 未登记 = 本功能上线前的旧文件。只放行管理员，否则等于维持原来的弱保护
        if owner_key != ADMIN_OWNER:
            return fail("文件不存在", code=404)
    else:
        # 越权与不存在同样回 404，不泄漏文件名是否真实存在
        try:
            assert_conversation_owner(conversation_id, owner_key)
        except ValueError:
            return fail("文件不存在", code=404)

    file_dir = os.path.realpath(ResourceUtils.get_resource_path(_FILE_DOWNLOAD_DIR))
    file_path = os.path.realpath(os.path.join(file_dir, filename))
    if not file_path.startswith(file_dir + os.sep) or not os.path.isfile(file_path):
        return fail("文件不存在", code=404)

    return FileResponse(
        file_path,
        media_type="application/octet-stream",
        filename=filename,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@image_router.get("/conversation/image/{conversation_id}/{filename}")
def serve_image(conversation_id: str, filename: str, owner_key: str = Depends(get_owner_key)):
    if not _is_safe_segment(conversation_id):
        return fail("conversation_id 非法", code=400)
    if not _is_safe_segment(filename):
        return fail("filename 非法", code=400)

    # 图片是会话资源：path 里带 conversation_id，所以能直接判归属。
    # 这个端点被 <img src> 直接引用、不带自定义头，靠同源 cookie 拿到同一份身份。
    # 只读的演示样本要能看图，所以用 assert_conversation_owner 而不是 writable。
    assert_conversation_owner(conversation_id, owner_key)

    image_dir = os.path.realpath(
        ResourceUtils.get_resource_path(os.path.join("uploads", "images", conversation_id))
    )
    file_path = os.path.realpath(os.path.join(image_dir, filename))
    # 显式目录约束，替代旧版 secure_filename 等值校验的防穿越语义
    if not file_path.startswith(image_dir + os.sep) or not os.path.isfile(file_path):
        return fail("图片不存在", code=404)
    return FileResponse(file_path)
