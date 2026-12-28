"""Job Copilot 后端入口。

启动方式（在 backend/ 目录下）：
    uvicorn app.main:app --reload --port 8000
"""

import asyncio
import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import admin, auth, conversations, documents, exports, ict_training, interviews, jobs, knowledge, models, profiles, rcc_training, resume_generation, resumes, skills, system, tca, user
from app.core.config import settings
from app.core.exceptions import register_exception_handlers
from app.core.perf_trace import configure_perf_logging
from app.core.rate_limit import RateLimitMiddleware
from app.core.response import ok
from app.core.visitor_middleware import VisitorMiddleware
from app.utils import ResourceUtils
from app.utils.api_key_checker import check_all


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(application: FastAPI):
    ResourceUtils.init(settings.resources_root)
    # 请求级分段计时（PERF {json}）要靠这个处理器才能进 journal。
    # 不接线的话 perf_trace 只在内存里记，线上永远看不到任何一行。
    configure_perf_logging()
    # B16/A22：启动时检测一次 API Key，结果缓存在 app.state 供 /health 查询。
    # "服务健康但 Key 无效"不再无感——部署后看日志或 /health 的 keys_ok 即可。
    try:
        report = await asyncio.to_thread(check_all)
        application.state.keys_ok = report.all_passed
        if not report.all_passed:
            failed = [r.name for r in report.results if not r.passed]
            logger.warning("API Key 启动检测未通过：%s；聊天/评分等功能将不可用", ", ".join(failed))
    except Exception as exc:  # 检测本身异常不能阻断启动
        application.state.keys_ok = None
        logger.warning("API Key 启动检测执行失败：%s", exc)
    # BM25 分词器预热（ISSUE-09）：配置为 jieba 时提前加载词典（约 0.5s），
    # 不让首个检索请求承担；其他策略是纯正则，此调用立即返回。
    try:
        from app.services.document_index_service import warm_tokenizer
        await asyncio.to_thread(warm_tokenizer)
    except Exception as exc:  # 预热失败不能阻断/中断启动
        logger.warning("BM25 分词器预热失败：%s", exc)
    # 管理员引导：admin_users 表为空且配置了 ADMIN_* 时自动建初始管理员
    from app.api.auth import ensure_initial_admin
    try:
        ensure_initial_admin()
    except Exception as exc:
        logger.warning("管理员引导执行失败（不影响启动）：%s", exc)
    # 残留 Agent 任务收尾：进程被杀时正在跑的那一轮会永远停在 running，
    # 同一会话只允许一个运行中任务→那个会话再也发不出消息。重启后内存里
    # 已经没有任何生成器，这不是"猜它死了"，是确定它不可能还活着。
    try:
        from app.services.agent_run_service import AgentRunService
        cleaned = await asyncio.to_thread(AgentRunService().fail_orphaned_runs)
        if cleaned:
            logger.warning("启动清理：%s 个残留 Agent 任务已标记失败", cleaned)
    except Exception as exc:  # 清理失败不能阻断启动
        logger.warning("残留 Agent 任务清理失败：%s", exc)
    # 重建中断遗留的 .tmp 临时索引目录（ISSUE-11）：启动时清一次，异常只警告
    try:
        from app.services.document_index_service import cleanup_stale_tmp_indexes
        cleaned_tmp = await asyncio.to_thread(cleanup_stale_tmp_indexes)
        if cleaned_tmp:
            logger.warning("启动清理：%s 个遗留 .tmp 临时索引目录已删除", cleaned_tmp)
    except Exception as exc:  # 清理失败不能阻断启动
        logger.warning("临时索引目录清理失败：%s", exc)
    # 内置知识库索引自检（ISSUE-10）：全新部署后索引不存在，retrieve 会静默返回空。
    # 默认只告警把事实暴露出来；KB_AUTO_REBUILD=true 才在后台线程重建（不阻塞启动）。
    try:
        from app.core.deps import get_builtin_knowledge_service
        kb_status = await asyncio.to_thread(get_builtin_knowledge_service().index_status)
        if not kb_status["synced"]:
            logger.warning(
                "内置知识库索引缺失或与语料不一致（indexed=%s corpus=%s）；"
                "请 POST /knowledge/rebuild 或设置 KB_AUTO_REBUILD=true",
                kb_status["indexed_count"], kb_status["corpus_count"],
            )
            if settings.kb_auto_rebuild:
                def _rebuild_kb_index():
                    try:
                        rebuilt = get_builtin_knowledge_service().rebuild_index()
                        logger.info("内置知识库索引已自动重建：%s 个条目", rebuilt.get("chunk_count", 0))
                    except Exception as rebuild_exc:  # 重建失败不影响启动
                        logger.warning("内置知识库索引自动重建失败：%s", rebuild_exc)

                threading.Thread(target=_rebuild_kb_index, daemon=True, name="kb-auto-rebuild").start()
    except Exception as exc:  # 自检异常不能阻断启动
        logger.warning("内置知识库索引自检失败：%s", exc)
    yield


app = FastAPI(
    title="Job Copilot API",
    description="求职助手 Agent 平台：JD 解析、简历评分、项目优化、模拟面试与会话级 RAG 问答。",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS 白名单：生产是同源部署（Nginx 托管前端 + 反代 /api），浏览器同源请求
# 根本不经过 CORS，白名单留空即最小暴露面；开发期放行本地前端端口。
# 之前 allow_origins=["*"] 的写法等于"任何网页都能让浏览器跨站调你的 API"。
if settings.cors_allow_origins:
    cors_origins = settings.cors_allow_origins
elif settings.is_dev:
    cors_origins = ["http://localhost:5174", "http://127.0.0.1:5174"]
else:
    cors_origins = []
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# 访客身份：懒签发签名 Cookie，写 request.state.owner_key。
# OPTIONS 预检由外层限流与身份中间件直接透传给 CORS。
app.add_middleware(VisitorMiddleware)
# 限流放在最外层：配额/身份校验都还没跑就该把突发流量挡掉。
# 自己解 cookie 取身份，不依赖 VisitorMiddleware 的执行顺序。
app.add_middleware(RateLimitMiddleware)

register_exception_handlers(app)
app.include_router(system.router)
app.include_router(auth.router)
app.include_router(user.router)
app.include_router(admin.router)
app.include_router(models.router)
app.include_router(skills.router)
app.include_router(conversations.router)
app.include_router(conversations.image_router)
app.include_router(documents.router)
app.include_router(jobs.router)
app.include_router(interviews.router)
app.include_router(resumes.router)
app.include_router(resume_generation.router)
app.include_router(exports.router)
app.include_router(ict_training.router)
app.include_router(knowledge.router)
app.include_router(profiles.router)
app.include_router(rcc_training.router)
app.include_router(tca.router)


@app.get("/", tags=["system"])
def index() -> dict:
    return ok({"name": "Job Copilot API", "docs": "/docs"})
