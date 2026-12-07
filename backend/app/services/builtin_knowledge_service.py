from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime

from langchain_community.vectorstores import FAISS

from app.core.config import settings
from app.repositories import DatabaseManager
from app.repositories.knowledge_entry_repository import KnowledgeEntryRepository
from app.services.document_index_service import (
    DocumentIndexService,
    content_hash,
    normalize_for_dedup,
)
from app.services.knowledge_review_service import KNOWLEDGE_CATEGORIES, KnowledgeReviewService
from app.services.index_integrity import save_trusted_index, trusted_index_exists
from app.utils import ResourceUtils

logger = logging.getLogger(__name__)


def seed_entry_id(title: str, content: str) -> str:
    """种子条目的确定性 ID：ke_seed_ + sha1(title+content) 前 12 位。

    唯一实现（ISSUE-03b）：种子脚本与 _all_corpus 的常量抑制都必须复用本函数，
    两处各算各的会在某天改了拼接规则后悄悄失去抑制能力。
    入参与种子脚本一致：调用方先对 title/content 做 strip。
    """
    digest = hashlib.sha1(f"{title}\n{content}".encode("utf-8")).hexdigest()[:12]
    return f"ke_seed_{digest}"

# ============================================================
# 内置知识库数据
# 结构：列表，每项包含 title、category、content
# ============================================================

BUILTIN_KNOWLEDGE = [
    # ---- Python 后端面试题 ----
    {
        "title": "Flask 请求生命周期",
        "category": "python_backend",
        "content": """Flask 请求生命周期：
1. 客户端发起 HTTP 请求到达 WSGI 服务器（如 Gunicorn）
2. WSGI 服务器调用 Flask 应用实例的 wsgi_app 方法
3. 请求上下文（Request Context）被压入栈：request、session
4. 请求经过所有已注册的 before_request 钩子
5. URL 匹配：根据请求方法和路径查找对应的视图函数（route）
6. 视图函数执行并生成响应
7. 响应经过 after_request 钩子
8. 返回 HTTP 响应给客户端
9. 请求上下文出栈并销毁""",
    },
    {
        "title": "Flask Blueprint 与模块化",
        "category": "python_backend",
        "content": """Flask Blueprint 模块化：
Blueprint 是 Flask 实现模块化组织的核心机制。通过 Blueprint，可以将不同功能的路由、错误处理和静态文件组织到独立模块中。
优点：解耦业务、支持路由前缀、支持独立模板目录和静态文件目录。
在大型应用中，通常会按业务域拆分 Blueprint（如 user_bp、admin_bp、api_bp），然后在工厂函数中统一注册。""",
    },
    {
        "title": "SQLAlchemy 会话管理",
        "category": "python_backend",
        "content": """SQLAlchemy 会话（Session）管理：
Session 是数据库操作的工作单元，管理对象的生命周期。
关键点：
- Session 是事务性的，所有变更在 commit 时一次性写入
- Session 是轻量级的，应每个请求创建新 Session
- 常见模式：session = SessionLocal() / try-finally session.close()
- 使用 scoped_session 实现线程安全的会话工厂
懒加载（Lazy Loading）：关联对象在首次访问时才从数据库加载
N+1 问题：循环访问关联对象导致多次查询，使用 joinedload/subqueryload 优化""",
    },
    {
        "title": "Python 装饰器与闭包",
        "category": "python_backend",
        "content": """Python 装饰器（Decorator）：
装饰器是一个接受函数作为参数并返回新函数的可调用对象（通常是函数或类）。
用途：日志记录、权限校验、性能计时、缓存、重试机制。
核心原理：
1. Python 函数是一等公民，可以作为参数传递
2. 闭包：内部函数可以访问外部函数的变量（即使外部函数已返回）
3. @decorator 语法糖等价于 func = decorator(func)
functools.wraps 用于保留原函数的元信息（__name__、__doc__等）
常见例子：@app.route()、@login_required、@cache""",
    },
    {
        "title": "Gunicorn 与 WSGI",
        "category": "python_backend",
        "content": """Gunicorn（Green Unicorn）WSGI 服务器：
Gunicorn 是 Unix 平台的 WSGI HTTP 服务器，使用 pre-fork 模型。
工作模式：
- 主进程（Master）管理 Worker 进程
- Worker 类型：sync（同步）、gevent（协程）、uvicorn（ASGI）
- 常见配置：workers = 2 * CPU核心数 + 1
关键参数：--workers、--worker-class、--bind、--timeout、--keep-alive
WSGI 规范：定义了 Web 服务器与 Python Web 应用之间的接口标准
应用中通过 gunicorn.conf.py 或命令行参数配置""",
    },
    {
        "title": "RESTful API 设计规范",
        "category": "python_backend",
        "content": """RESTful API 设计原则：
1. 资源导向：URL 表示资源，而非操作（/users 而非 /getUsers）
2. HTTP 方法语义：GET 查询、POST 创建、PUT 全量更新、PATCH 部分更新、DELETE 删除
3. 状态码：200 OK、201 Created、204 No Content、400 Bad Request、401 Unauthorized、403 Forbidden、404 Not Found、500 Internal Server Error
4. 统一响应格式：{code, message, data}
5. 分页：使用 limit/offset 或 cursor 参数
6. 版本控制：URL 前缀 /api/v1/ 或请求头
7. 错误消息应包含详细的错误说明""",
    },

    # ---- MySQL / Redis / Linux ----
    {
        "title": "MySQL 索引原理",
        "category": "database",
        "content": """MySQL 索引原理：
B+ Tree 索引：InnoDB 默认使用 B+ Tree 结构
- 非叶子节点只存储键值，不存储数据
- 叶子节点存储完整的数据行或主键
- 叶子节点之间有指针链接，支持范围查询
聚簇索引（Clustered Index）：数据行物理顺序与索引顺序一致，InnoDB 的主键索引是聚簇索引
二级索引（Secondary Index）/ 辅助索引：叶子节点存储主键值，需要通过回表（回主键索引）查询完整数据
联合索引最左前缀原则：查询条件必须从索引最左侧开始匹配
EXPLAIN 分析查询计划：type、key、rows、Extra 是核心关注字段""",
    },
    {
        "title": "MySQL 事务与隔离级别",
        "category": "database",
        "content": """MySQL InnoDB 事务与隔离级别：
ACID：原子性（Atomicity）、一致性（Consistency）、隔离性（Isolation）、持久性（Durability）
四种隔离级别（由低到高）：
1. READ UNCOMMITTED：脏读、不可重复读、幻读都可能
2. READ COMMITTED：不可重复读、幻读可能（多数数据库默认）
3. REPEATABLE READ：幻读可能（MySQL InnoDB 默认，通过 MVCC+间隙锁解决幻读）
4. SERIALIZABLE：全部解决，性能最差
MVCC（多版本并发控制）：通过 undo log 实现数据行的多版本，实现非阻塞读
间隙锁（Gap Lock）：锁定索引记录之间的间隙，防止幻读""",
    },
    {
        "title": "Redis 核心数据结构",
        "category": "database",
        "content": """Redis 核心数据结构：
1. String（字符串）：缓存、计数器、分布式锁、Session 共享
2. List（列表）：消息队列、最新消息列表
3. Set（集合）：标签、去重、共同关注（交集）
4. Hash（哈希）：存储对象字段
5. ZSet（有序集合）：排行榜、延时队列（score 为时间戳）
6. Bitmap（位图）：签到统计、布隆过滤器
7. HyperLogLog：基数统计
8. GEO：地理位置查询
过期策略：定期删除 + 惰性删除
淘汰策略：LRU、LFU、TTL、Random 等""",
    },
    {
        "title": "Redis 缓存常见问题",
        "category": "database",
        "content": """Redis 缓存常见问题：
1. 缓存穿透（Cache Penetration）：查询不存在的数据，缓存和数据库都查不到
   解决：布隆过滤器、缓存空值（短过期时间）
2. 缓存击穿（Cache Breakdown）：热点 Key 过期，大量请求同时打到数据库
   解决：互斥锁（SETNX）、逻辑过期、永不过期
3. 缓存雪崩（Cache Avalanche）：大量 Key 同时过期
   解决：过期时间加随机值、多级缓存、限流降级
4. 缓存一致性：
   先更新数据库再删除缓存（Cache Aside 模式）是常用方案
   延迟双删：更新 DB → 删缓存 → 等待 → 再次删缓存""",
    },
    {
        "title": "Linux 常用运维命令",
        "category": "linux",
        "content": """Linux 常用运维命令：
进程管理：ps aux、top、htop、kill、pkill
端口查看：netstat -tlnp、ss -tlnp、lsof -i:端口号
磁盘管理：df -h、du -sh *、fdisk -l、lsblk
日志查看：tail -f、less、grep、awk、sed
系统信息：uname -a、cat /proc/cpuinfo、free -h、uptime
权限管理：chmod、chown、useradd、usermod
网络工具：curl、wget、ping、traceroute、nc
Docker：docker ps、docker logs、docker exec -it、docker-compose""",
    },
    {
        "title": "Nginx 反向代理与负载均衡",
        "category": "linux",
        "content": """Nginx 配置要点：
反向代理配置：
location /api/ {
    proxy_pass http://backend_server:5000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
}
负载均衡策略：
1. 轮询（默认）：按顺序分发
2. weight：按权重分配
3. ip_hash：基于客户端 IP 的会话保持
4. least_conn：最少连接数优先
静态文件服务：alias /root; expires 7d;
HTTPS 配置：ssl_certificate + ssl_certificate_key""",
    },

    # ---- Flask 工程化 ----
    {
        "title": "Flask 工厂模式与应用上下文",
        "category": "flask_engineering",
        "content": """Flask 工厂模式（Application Factory）：
通过函数 create_app() 创建 Flask 应用实例，替代全局 app 对象。
优势：
1. 支持多环境配置（dev/test/prod）
2. 支持单元测试时创建隔离的 app 实例
3. 避免循环导入
应用上下文（Application Context）：
- app = current_app 代理对象，在任何有应用上下文的代码中都可访问
- 通过 app.app_context() 手动创建上下文
- 在请求处理中自动推送应用上下文
常用模式：在工厂函数中注册 Blueprint、初始化扩展、加载配置""",
    },
    {
        "title": "Flask 依赖注入",
        "category": "flask_engineering",
        "content": """Flask 依赖注入：
使用 injector 库或 flask-injector 实现依赖注入。
核心概念：
1. Binder：将接口绑定到具体实现
2. Injector：管理对象的创建和生命周期
3. @inject：标记需要自动注入的依赖
4. @dataclass + @inject：常见的服务定义模式
优点：降低耦合、易于测试、集中管理依赖
典型结构：
@inject
@dataclass
class Service:
    repository: Repository
在测试时可以轻松 Mock 依赖：Service(repo=mock_repo)""",
    },
    {
        "title": "Python Logging 最佳实践",
        "category": "flask_engineering",
        "content": """Python Logging 最佳实践：
1. 使用 logger = logging.getLogger(__name__) 按模块获取 logger
2. 日志级别：DEBUG < INFO < WARNING < ERROR < CRITICAL
3. 配置方式：basicConfig、dictConfig、YAML/JSON 配置文件
4. 结构化日志：包含时间戳、模块名、行号、请求 ID
5. Flask 集成：通过 app.logger 获取应用级 logger
6. 日志轮转：RotatingFileHandler、TimedRotatingFileHandler
7. 敏感信息脱敏：密码、Token 等不应出现在日志中
典型配置：控制台输出（开发） + 文件输出（生产）""",
    },
    {
        "title": "Flask 错误处理与异常捕获",
        "category": "flask_engineering",
        "content": """Flask 错误处理：
1. @app.errorhandler(code) 注册错误处理器
2. abort() 主动触发 HTTP 错误
3. 统一响应格式：所有错误都返回 {code, message, data}
推荐模式：
- 自定义 AppException 基类
- 业务异常继承 AppException，包含错误码和消息
- 在 errorhandler 中捕获并统一处理
- 500 错误应记录完整 traceback 到日志
- 400 错误应返回详细的参数校验信息""",
    },
    {
        "title": "Flask 项目结构模式",
        "category": "flask_engineering",
        "content": """推荐 Flask 项目结构：
project/
├── app/
│   ├── __init__.py        # 工厂函数 create_app()
│   ├── handler/           # 请求处理层（Controller）
│   ├── services/          # 业务逻辑层
│   ├── repository/        # 数据访问层（ORM）
│   ├── router/            # 路由注册
│   ├── response/          # 统一响应格式
│   ├── tools/             # LangChain 工具
│   ├── utils/             # 工具类
│   ├── templates/         # Jinja2 模板
│   └── static/            # 静态资源
├── config/                # 环境配置
├── resources/             # 运行时资源
├── run.py                 # 开发入口
└── wsgi.py                # 生产入口
这种分层结构清晰分离关注点，便于维护和测试。""",
    },

    # ---- Agent / RAG 原理 ----
    {
        "title": "RAG 工作原理",
        "category": "agent_rag",
        "content": """RAG（Retrieval-Augmented Generation）工作原理：
RAG 通过检索外部知识库来增强大语言模型的生成能力，解决 LLM 的知识截止问题和幻觉问题。
核心流程：
1. 文档切分（Chunking）：将文档切分成适当大小的片段
2. 向量化（Embedding）：使用 Embedding 模型将文本转为向量
3. 向量存储：将向量存入向量数据库（FAISS、Pinecone、Weaviate 等）
4. 检索（Retrieval）：用户提问时，将问题也转为向量，通过相似度匹配检索相关片段
5. 增强（Augmentation）：将检索到的片段作为上下文与问题拼接到一起
6. 生成（Generation）：LLM 根据增强后的提示生成回答
关键指标：检索准确率、生成相关性、端到端延迟""",
    },
    {
        "title": "Agent 工作模式与工具调用",
        "category": "agent_rag",
        "content": """Agent（智能体）工作模式：
Agent 是能够感知环境、自主决策并执行行动的 AI 系统。
核心能力：
1. 工具调用（Tool Calling / Function Calling）：LLM 输出结构化工具调用指令
2. 记忆（Memory）：短期记忆（上下文窗口）+ 长期记忆（外部存储）
3. 规划（Planning）：将复杂任务分解为子任务（ReAct、Plan-and-Execute）
4. 反思（Reflection）：评估自身输出并迭代优化
工具调用流程：
1. 用户提问 → LLM 分析意图
2. LLM 决定使用某个工具并生成调用参数（JSON）
3. 系统执行工具并返回结果
4. LLM 结合工具结果生成最终回答
循环直到：达到最大迭代次数、LLM 决定直接回答、或用户终止""",
    },
    {
        "title": "Prompt Engineering 技巧",
        "category": "agent_rag",
        "content": """Prompt Engineering 核心技巧：
1. 系统提示（System Prompt）：定义角色、规则和输出格式
2. 少样本学习（Few-Shot）：给出输入-输出示例，引导模型行为
3. 思维链（Chain-of-Thought）：让模型逐步推理，提高复杂问题准确率
4. 结构化输出：约束 JSON Schema 或使用工具调用格式
5. 指令层次：最重要的指令放在最前面
6. 负面提示：明确告诉模型不要做什么
7. 温度控制：低温度（0.1-0.3）用于确定性任务，高温度（0.7-0.9）用于创意任务
8. 分而治之：将复杂任务拆解为多个简单的子任务""",
    },
    {
        "title": "LangChain 核心组件",
        "category": "agent_rag",
        "content": """LangChain 核心组件：
1. Models（模型）：LLM（ChatTongyi、ChatOpenAI）、Embeddings（DashScopeEmbeddings）
2. Prompts（提示）：PromptTemplate、ChatPromptTemplate、FewShotPromptTemplate
3. Chains（链）：LLMChain、ConversationChain、SimpleSequentialChain
4. Memory（记忆）：ConversationBufferMemory、ConversationSummaryMemory
5. Retrieval（检索）：VectorStoreRetriever、ContextualCompressionRetriever
6. Tools（工具）：BaseTool 自定义工具、Tool 快捷工具
7. Agents（智能体）：AgentExecutor、initialize_agent、tool_calling 模式
8. Callbacks（回调）：处理流式输出、日志记录、Token 计数
9. Output Parsers（输出解析器）：PydanticOutputParser、StrOutputParser""",
    },
    {
        "title": "Embedding 模型与向量检索",
        "category": "agent_rag",
        "content": """Embedding 模型与向量检索：
Embedding 是将文本映射到高维向量的技术，语义相近的文本在向量空间中距离更近。
DashScope text-embedding-v3：
- 维度：1024 维
- 支持多语言（中英文混合效果良好）
相似度计算：
- 余弦相似度（Cosine Similarity）：最常用
- 点积（Dot Product）：适用于归一化向量
- 欧氏距离（Euclidean Distance）：适用于低维向量
FAISS（Facebook AI Similarity Search）：
- 高效的向量相似度搜索库
- 支持 CPU 和 GPU 加速
- IndexFlatIP（暴力搜索，最准确）
- IndexIVFFlat（聚类索引，加速搜索）""",
    },
    {
        "title": "FAISS 索引构建与检索",
        "category": "agent_rag",
        "content": """FAISS 索引构建与检索实践：
构建索引步骤：
1. 文档切分（Chunking）：按固定大小或语义边界切分
2. 向量化（Embedding）：将每个 Chunk 转为向量
3. 索引构建：FAISS.from_texts() 或从向量构建
4. 持久化存储：index.save_local()
5. 索引加载：FAISS.load_local()
检索策略：
1. 相似度阈值检索（similarity_score_threshold）：只返回高于阈值的文档
2. top-k 相似度检索（similarity）：返回最相似的 k 个文档
3. MMR（Maximum Marginal Relevance）：平衡相关性和多样性
生产中应考虑：索引更新策略、多租户隔离、增量索引、并发检索""",
    },
]


def _rrf_merge(lists: list[list], k: int) -> list:
    """Reciprocal Rank Fusion：按各路排名融合，返回按融合分降序的条目列表。

    知识库混合检索专用的小函数（ISSUE-10b）：不复用会话侧 DocumentIndexService._rrf_fuse，
    那个版本直接操作 Document 并改写 metadata["score"]，这里的条目要保留向量分。
    """
    scores: dict[str, float] = {}
    item_by_key: dict[str, object] = {}
    for items in lists:
        for rank, item in enumerate(items):
            key = getattr(item, "page_content", f"id:{id(item)}")
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank + 1)
            item_by_key.setdefault(key, item)
    ordered = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    return [item_by_key[key] for key, _ in ordered]


# 管理员批量导入的单条内容上限，与 add_entry 的 4000 字符口径一致
IMPORT_MAX_CONTENT_CHARS = 4000
# 管理员导入接口单次条目上限（脚本恢复路径不受此限，见 apply_import_entries）
IMPORT_MAX_BATCH = 200


def plan_import(entries: list, existing_corpus: list[dict], preserve_identity: bool = False) -> dict:
    """批量导入的逐条判定：new / duplicate / invalid（ISSUE-03b/16b 共用同一份实现）。

    判定只读、无副作用：接口与 kb_import.py 脚本都先拿这份计划再决定写不写库。
    duplicate = 与现有语料（规范化哈希）或批内靠前条目内容相同。

    preserve_identity=False（管理员导入接口）：新内容路径——忽略条目自带的
    身份字段，避免接口调用方伪造 source=seed 行破坏常量抑制。
    preserve_identity=True（kb_import.py 恢复路径）：条目自带 entry_id 时按 ID
    "取代"现有条目而不是判重复——清库恢复时未种入 DB 的常量还在语料里，
    同 ID 的种子行若被判重复就写不回去，常量抑制（seed_entry_id）也就建立不起来；
    同时原样保留 source/status/version/updated_at，恢复后 sha256 才能与导出一致。
    """
    details: list[dict] = []
    counts = {"new": 0, "duplicate": 0, "invalid": 0}
    seen: set[str] = set()
    existing_by_id: dict[str, dict] = {}
    for item in existing_corpus:
        if item.get("content"):
            seen.add(content_hash(normalize_for_dedup(item["content"])))
        if item.get("entry_id"):
            existing_by_id.setdefault(item["entry_id"], item)
    new_items: list[dict] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            counts["invalid"] += 1
            details.append({"index": index, "status": "invalid", "reason": "条目必须是对象"})
            continue
        title = (entry.get("title") or "").strip()
        category = (entry.get("category") or "").strip()
        content = (entry.get("content") or "").strip()
        entry_id = ""
        if preserve_identity:
            entry_id = str(entry.get("entry_id") or "").strip()
            if len(entry_id) > 64:
                counts["invalid"] += 1
                details.append({"index": index, "status": "invalid", "reason": "entry_id 超过 64 字符"})
                continue
        if not title or not category or not content:
            counts["invalid"] += 1
            details.append({"index": index, "status": "invalid", "reason": "缺少 title/category/content"})
            continue
        if category not in KNOWLEDGE_CATEGORIES:
            counts["invalid"] += 1
            details.append({
                "index": index,
                "status": "invalid",
                "reason": f"非法分类 {category}，可选：{'、'.join(KNOWLEDGE_CATEGORIES)}",
            })
            continue
        if len(content) > IMPORT_MAX_CONTENT_CHARS:
            counts["invalid"] += 1
            details.append({
                "index": index,
                "status": "invalid",
                "reason": f"内容超过 {IMPORT_MAX_CONTENT_CHARS} 字符",
            })
            continue
        if len(title) > 255:
            counts["invalid"] += 1
            details.append({"index": index, "status": "invalid", "reason": "标题超过 255 字符"})
            continue
        key = content_hash(normalize_for_dedup(content))
        is_replacement = bool(entry_id) and entry_id in existing_by_id
        if key in seen and not is_replacement:
            counts["duplicate"] += 1
            details.append({"index": index, "status": "duplicate", "reason": "与现有语料或批内条目重复"})
            continue
        seen.add(key)
        counts["new"] += 1
        details.append({"index": index, "status": "new", "reason": ""})
        item = {"entry_id": entry_id or None, "title": title, "category": category, "content": content}
        if preserve_identity:
            for field in ("source", "status", "version", "updated_at"):
                if entry.get(field) is not None:
                    item[field] = entry[field]
        new_items.append(item)
    return {
        "new": counts["new"],
        "duplicate": counts["duplicate"],
        "invalid": counts["invalid"],
        "details": details,
        "new_items": new_items,
    }


@dataclass
class BuiltinKnowledgeService:
    _db: FAISS | None = None
    # 知识库 BM25 索引缓存：{"bm25": BM25Okapi, "docs": [Document]}；
    # rebuild_index / _append_to_index 之后置 None 重建
    _kb_bm25: dict | None = None
    _embeddings = None

    def _all_corpus(self) -> list[dict]:
        """全量知识语料 = 未被 DB 行取代的常量 + 数据库中审核通过的自定义条目。

        两条去重规则（均无条件生效，与 rag_dedup_enabled 无关）：
        1. 种子抑制（ISSUE-03b）：常量的 seed_entry_id 在库里有行（任何状态）时跳过
           该常量——否则管理员编辑/软删种子后，常量会在下次调用时"复活"；
        2. 按规范化内容哈希去重：常量与 DB 行内容相同时只保留靠前者。
        复用会话检索的同一份规范化实现，避免两处口径漂移。
        """
        return [
            {"title": item["title"], "category": item["category"], "content": item["content"]}
            for item in self._effective_entries()
        ]

    def _effective_entries(self, rows: list | None = None) -> list[dict]:
        """有效条目视图（含条目身份字段）：常量与 approved DB 行去重后的合集。

        _all_corpus 与导出（export_entries）共用，保证导出与检索语料同一口径。
        rows 已由调用方查出时直接传入，避免重复开事务。
        """
        items: list[dict] = []
        # 种子抑制：先算出常量的确定性 ID，一次查询拿到库里已存在的（任何状态）
        seed_ids = []
        for item in BUILTIN_KNOWLEDGE:
            title = (item.get("title") or "").strip()
            content = (item.get("content") or "").strip()
            if content:
                seed_ids.append(seed_entry_id(title, content))
        session = DatabaseManager.get_session()
        try:
            if rows is None:
                rows = KnowledgeEntryRepository.list_all(session)
            suppressed = KnowledgeEntryRepository.existing_entry_ids(session, seed_ids)
        finally:
            DatabaseManager.remove_session()

        for item in BUILTIN_KNOWLEDGE:
            title = (item.get("title") or "").strip()
            content = (item.get("content") or "").strip()
            if not content:
                continue
            if seed_entry_id(title, content) in suppressed:
                continue
            items.append({
                "entry_id": seed_entry_id(title, content),
                "title": title,
                "category": item.get("category", ""),
                "content": content,
                "source": "builtin",
                "status": "approved",
                "version": 1,
                "updated_at": None,
            })
        for row in rows:
            if row.status != "approved":
                continue
            items.append({
                "entry_id": row.entry_id,
                "title": row.title,
                "category": row.category,
                "content": row.content,
                "source": row.source,
                "status": row.status,
                "version": row.version or 1,
                "updated_at": row.updated_at,
            })

        seen: set[str] = set()
        deduped = []
        for item in items:
            if not item["content"]:
                continue
            key = content_hash(normalize_for_dedup(item["content"]))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
        return deduped

    def rebuild_index(self) -> dict:
        """从全量语料（内置 + 审核通过的自定义条目）重建 FAISS 索引"""
        texts = []
        metadatas = []

        for item in self._all_corpus():
            title = item.get("title", "")
            category = item.get("category", "")
            content = item.get("content", "").strip()
            if not content:
                continue
            full_text = f"标题：{title}\n分类：{category}\n\n{content}"
            texts.append(full_text)
            metadatas.append({
                "title": title,
                "category": category,
                "source": "builtin_knowledge_base",
            })

        if not texts:
            return {"chunk_count": 0}

        embeddings = self._ensure_embeddings()
        db = FAISS.from_texts(texts, embeddings, metadatas=metadatas)
        index_dir = self._get_index_dir()
        import os
        os.makedirs(index_dir, exist_ok=True)
        save_trusted_index(db, index_dir)
        self._db = db
        self._kb_bm25 = None  # 语料已变，BM25 缓存失效

        logger.info("Built-in knowledge index rebuilt: %d chunks", len(texts))
        return {"chunk_count": len(texts)}

    def add_entry(self, content: str, source: str = "user") -> dict:
        """提交内容 → AI 审核 → 通过则入库并增量更新索引。

        fail-closed：AI 审核不可用或判定不相关/重复时，内容不入检索索引
        （拒绝结果仍落库留审计痕迹）。
        """
        content = (content or "").strip()
        if not content:
            raise ValueError("内容不能为空")
        if len(content) > 4000:
            raise ValueError("内容过长（上限 4000 字符），请拆分后提交")

        existing_titles = [item["title"] for item in self._all_corpus() if item["title"]]
        review = KnowledgeReviewService().review(content, existing_titles)

        approved = bool(review["related"]) and not bool(review["duplicate"])
        entry_id = f"ke_{uuid.uuid4().hex[:16]}"
        title = review["title"] or content[:20]
        self._persist_entry(
            entry_id=entry_id,
            title=title,
            category=review["category"],
            content=content,
            source=source,
            status="approved" if approved else "rejected",
            review_reason=review["reason"],
        )

        result = {"approved": approved, "review": review, "entry_id": entry_id}
        if approved:
            entry = {"title": title, "category": review["category"], "content": content}
            self._append_to_index(entry)
            result["entry"] = entry
        return result

    def self_expand(self, count: int = 3) -> dict:
        """AI 自主扩充：生成候选 → 每条候选仍经 AI 审核 → 通过才入库。

        生成者与审核者分离：generate 只产候选，入库必须走同一条 review 链。
        """
        count = max(1, min(5, int(count or 3)))
        existing_titles = [item["title"] for item in self._all_corpus() if item["title"]]
        candidates = KnowledgeReviewService().generate_candidates(existing_titles, count)

        added, rejected = [], []
        for candidate in candidates:
            try:
                result = self.add_entry(candidate["content"], source="ai")
            except ValueError as exc:
                rejected.append({"title": candidate["title"], "reason": str(exc)})
                continue
            item = {
                "title": result["review"]["title"] or candidate["title"],
                "category": result["review"]["category"],
                "reason": result["review"]["reason"],
            }
            if result["approved"]:
                added.append(item)
            else:
                rejected.append(item)
        return {"added": added, "rejected": rejected}

    def list_entries(self, status: str = "approved", limit: int = 100) -> list[dict]:
        if status not in ("approved", "rejected"):
            raise ValueError("status 仅支持 approved / rejected")
        session = DatabaseManager.get_session()
        try:
            rows = KnowledgeEntryRepository.list_by_status(session, status, limit=limit)
            return [
                {
                    "entry_id": row.entry_id,
                    "title": row.title,
                    "category": row.category,
                    "content": row.content,
                    "source": row.source,
                    "status": row.status,
                    "review_reason": row.review_reason,
                    "created_at": row.created_at.isoformat() if row.created_at else "",
                }
                for row in rows
            ]
        finally:
            DatabaseManager.remove_session()

    def remove_entry(self, entry_id: str) -> None:
        session = DatabaseManager.get_session()
        try:
            # begin 必须先于任何查询：session 执行查询会自动开启事务，
            # 之后再 begin 会报 "A transaction is already begun"
            with session.begin():
                entity = KnowledgeEntryRepository.get_by_entry_id(session, entry_id)
                if entity is None:
                    raise ValueError("条目不存在")
                if entity.source == "seed":
                    # 种子条目软删：物理删除后常量会在下次语料组装时按 seed_entry_id
                    # 判定"库里没有"而复活；留一行 rejected 才能让抑制一直生效
                    entity.status = "rejected"
                    entity.review_reason = "管理员删除种子条目"
                    entity.version = (entity.version or 1) + 1
                else:
                    KnowledgeEntryRepository.delete(session, entity)
        finally:
            DatabaseManager.remove_session()
        self.rebuild_index()

    def update_entry(
        self,
        entry_id: str,
        title: str | None = None,
        category: str | None = None,
        content: str | None = None,
        updated_by: str = "admin",
    ) -> dict:
        """管理员编辑条目（含种子条目）：只更新传入的字段，version+1 并记录操作者。

        管理员即审核者：不走 AI 审核。语料只有几十条，改完全量重建索引最简单可靠。
        """
        session = DatabaseManager.get_session()
        try:
            # begin 先于查询（同 remove_entry），校验失败由事务回滚兜底
            with session.begin():
                entity = KnowledgeEntryRepository.get_by_entry_id(session, entry_id)
                if entity is None:
                    raise ValueError("条目不存在")
                if title is not None:
                    title = title.strip()
                    if not title:
                        raise ValueError("标题不能为空")
                    if len(title) > 255:
                        raise ValueError("标题过长（上限 255 字符）")
                if content is not None:
                    content = content.strip()
                    if not content:
                        raise ValueError("内容不能为空")
                    if len(content) > IMPORT_MAX_CONTENT_CHARS:
                        raise ValueError("内容过长（上限 4000 字符），请拆分后提交")
                if category is not None:
                    category = category.strip()
                    if category not in KNOWLEDGE_CATEGORIES:
                        raise ValueError(
                            f"非法分类 {category}，可选：{'、'.join(KNOWLEDGE_CATEGORIES)}"
                        )
                if title is not None:
                    entity.title = title
                if category is not None:
                    entity.category = category
                if content is not None:
                    entity.content = content
                entity.version = (entity.version or 1) + 1
                entity.updated_at = datetime.now()
                entity.updated_by = updated_by or "admin"
                result = {
                    "entry_id": entity.entry_id,
                    "title": entity.title,
                    "category": entity.category,
                    "content": entity.content,
                    "source": entity.source,
                    "status": entity.status,
                    "version": entity.version,
                    "updated_at": entity.updated_at.isoformat() if entity.updated_at else None,
                    "updated_by": entity.updated_by,
                }
        finally:
            DatabaseManager.remove_session()
        self.rebuild_index()
        return result

    def import_entries(self, entries: list, dry_run: bool = True) -> dict:
        """管理员批量导入：默认 dry-run 只出判定报告；确认后才写库并重建一次索引。"""
        if not isinstance(entries, list):
            raise ValueError("entries 必须是列表")
        if len(entries) > IMPORT_MAX_BATCH:
            raise ValueError(f"单次最多导入 {IMPORT_MAX_BATCH} 条，请分批提交")
        plan = plan_import(entries, self._all_corpus())
        if not dry_run:
            self._write_import_entries(plan["new_items"])
        return {
            "dry_run": dry_run,
            "new": plan["new"],
            "duplicate": plan["duplicate"],
            "invalid": plan["invalid"],
            "details": plan["details"],
        }

    def apply_import_entries(self, entries: list, rebuild: bool = True) -> dict:
        """按导入判定直接写入（kb_import.py 恢复/批量恢复路径）：不限单批 200 条。

        与接口共用 plan_import 判定；身份字段（entry_id/source/status/version）由
        条目自带时原样保留，保证恢复演练前后导出的 sha256 一致。
        rebuild=False：只写数据不重建索引——无 DashScope Key 的运维机恢复用，
        重建交给应用启动自检（KB_AUTO_REBUILD）或管理员 POST /knowledge/rebuild。
        """
        plan = self.plan_import_entries(entries)
        self._write_import_entries(plan["new_items"], rebuild=rebuild)
        return {"new": plan["new"], "duplicate": plan["duplicate"], "invalid": plan["invalid"]}

    def plan_import_entries(self, entries: list) -> dict:
        """导入判定报告（不写库）：kb_import.py 脚本的 dry-run 与恢复路径共用。

        走 preserve_identity=True：脚本处理的 JSONL 来自 kb_export 的快照，
        条目带身份字段，按 ID 取代现有条目（见 plan_import）。
        """
        return plan_import(entries, self._effective_entries(), preserve_identity=True)

    def _write_import_entries(self, items: list[dict], rebuild: bool = True) -> int:
        """写入导入条目；条目可带身份字段（恢复导入）或只有内容字段。

        自带 entry_id 的条目若库里已存在则跳过（不覆盖）——同一份快照重复导入
        是幂等重放，不是恢复；覆盖会让管理员编辑被旧快照悄悄回滚。
        rebuild=False 时跳过重建（无 Key 的运维机恢复场景）。
        """
        if not items:
            return 0
        session = DatabaseManager.get_session()
        try:
            with session.begin():
                existing = KnowledgeEntryRepository.existing_entry_ids(
                    session,
                    [item["entry_id"] for item in items if item.get("entry_id")],
                )
        finally:
            DatabaseManager.remove_session()
        to_write = [
            item for item in items
            if not item.get("entry_id") or item["entry_id"] not in existing
        ]
        if not to_write:
            return 0
        now = datetime.now()
        session = DatabaseManager.get_session()
        try:
            with session.begin():
                for item in to_write:
                    KnowledgeEntryRepository.create(
                        session,
                        entry_id=item.get("entry_id") or f"ke_{uuid.uuid4().hex[:16]}",
                        title=item["title"],
                        category=item["category"],
                        content=item["content"],
                        source=item.get("source") or "import",
                        status=item.get("status") or "approved",
                        review_reason=item.get("review_reason") or "管理员批量导入",
                        created_at=item.get("created_at") or now,
                        version=item.get("version") or 1,
                        updated_at=item.get("updated_at"),
                        updated_by=item.get("updated_by") or "",
                    )
        finally:
            DatabaseManager.remove_session()
        if rebuild:
            self.rebuild_index()
        return len(to_write)

    def export_entries(self, status: str = "approved") -> dict:
        """完整语料导出（管理员）：含尚未种入 DB 的常量（source=builtin）。

        条目口径与 _effective_entries 一致（种子抑制 + 内容哈希去重），保证
        导出→清库→导入→再导出 的 sha256 稳定，可作恢复演练的校验基准。
        """
        if status not in ("approved", "rejected", "all"):
            raise ValueError("status 仅支持 approved / rejected / all")
        session = DatabaseManager.get_session()
        try:
            rows = KnowledgeEntryRepository.list_all(session)
        finally:
            DatabaseManager.remove_session()

        entries: list[dict] = []
        seen: set[str] = set()

        def _emit(item: dict) -> None:
            key = content_hash(normalize_for_dedup(item["content"]))
            if key in seen:
                return
            seen.add(key)
            entries.append({
                "entry_id": item["entry_id"],
                "title": item["title"],
                "category": item["category"],
                "content": item["content"],
                "source": item["source"],
                "status": item["status"],
                "version": item["version"],
                "updated_at": item["updated_at"],
            })

        if status in ("approved", "all"):
            for item in self._effective_entries(rows=rows):
                _emit(item)
        if status in ("rejected", "all"):
            for row in rows:
                if row.status != "rejected":
                    continue
                _emit({
                    "entry_id": row.entry_id,
                    "title": row.title,
                    "category": row.category,
                    "content": row.content,
                    "source": row.source,
                    "status": row.status,
                    "version": row.version or 1,
                    "updated_at": row.updated_at,
                })

        canonical = json.dumps(entries, sort_keys=True, ensure_ascii=False)
        return {
            "schema_version": 1,
            "exported_at": datetime.now().isoformat(),
            "count": len(entries),
            "sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            "entries": entries,
        }

    def corpus_stats(self) -> dict:
        corpus = self._all_corpus()
        categories: dict = {}
        for item in corpus:
            cat = item.get("category") or "general"
            categories[cat] = categories.get(cat, 0) + 1
        return {"total": len(corpus), "categories": categories}

    def index_status(self) -> dict:
        """索引与语料的同步状态（/knowledge/status 与启动自检共用，ISSUE-10）。

        全新部署后索引不存在，retrieve 会静默返回空——这里把状态显式暴露出来，
        让"无声失效"变成可告警、可自愈（KB_AUTO_REBUILD）的事实。
        """
        index_dir = self._get_index_dir()
        exists = os.path.isdir(index_dir) and any(
            name.endswith(".faiss") for name in os.listdir(index_dir)
        )
        corpus_count = len(self._all_corpus())
        if not exists:
            return {
                "index_exists": False,
                "indexed_count": None,
                "corpus_count": corpus_count,
                "synced": False,
            }
        db = self._load_db()
        if db is None:
            return {
                "index_exists": False,
                "indexed_count": None,
                "corpus_count": corpus_count,
                "synced": False,
            }
        indexed_count = len(db.docstore._dict)
        return {
            "index_exists": True,
            "indexed_count": indexed_count,
            "corpus_count": corpus_count,
            "synced": indexed_count == corpus_count,
        }

    def _persist_entry(
        self,
        entry_id: str,
        title: str,
        category: str,
        content: str,
        source: str,
        status: str,
        review_reason: str,
    ) -> None:
        session = DatabaseManager.get_session()
        try:
            with session.begin():
                KnowledgeEntryRepository.create(
                    session,
                    entry_id=entry_id,
                    title=title,
                    category=category,
                    content=content,
                    source=source,
                    status=status,
                    review_reason=review_reason,
                    created_at=datetime.now(),
                )
        finally:
            DatabaseManager.remove_session()

    def _append_to_index(self, entry: dict) -> None:
        """增量追加：新条目向量化并入现有索引（避免整库重嵌入）。"""
        db = self._load_db()
        if db is None:
            self.rebuild_index()
            return
        text = f"标题：{entry['title']}\n分类：{entry['category']}\n\n{entry['content']}"
        db.add_texts(
            [text],
            metadatas=[{
                "title": entry["title"],
                "category": entry["category"],
                "source": "builtin_knowledge_base",
            }],
        )
        save_trusted_index(db, self._get_index_dir())
        self._db = db
        self._kb_bm25 = None  # 语料已变，BM25 缓存失效

    def retrieve(
        self,
        query: str,
        k: int = 3,
        category: str | None = None,
        score_threshold: float | None = None,
    ) -> list[dict]:
        """检索内置知识库。

        用 ``similarity_search_with_relevance_scores`` 直接拿真实分数：旧实现走
        ``similarity_score_threshold`` 的 retriever，langchain 过滤后返回的是纯 Document，
        ``getattr(doc, "score", 0)`` **恒为 0** —— 阈值看着有、实际无法二次过滤，
        前端展示的分数也全是 0（2026-10-22 实测：真实分 0.33~0.34 的弱相关条目照样注入）。

        Args:
            score_threshold: 相关性门槛；None 取 settings.builtin_kb_score_threshold。
                用户主动搜知识库（/knowledge/search）可传更宽松的值，对话注入用默认值。
        """
        if not settings.builtin_kb_enabled:
            return []

        db = self._load_db()
        if db is None:
            return []

        threshold = settings.builtin_kb_score_threshold if score_threshold is None else score_threshold
        try:
            pairs = db.similarity_search_with_relevance_scores(query, k=k * 2)
        except Exception as exc:  # 索引为空/维度不匹配时不让整条问答链路挂掉
            logger.warning("内置知识库检索失败: %s", exc)
            return []

        if not settings.kb_hybrid_enabled:
            return self._filter_pairs_to_results(pairs, k, category, threshold)
        return self._retrieve_hybrid(db, query, k=k, category=category, threshold=threshold)

    def _filter_pairs_to_results(
        self, pairs: list, k: int, category: str | None, threshold: float
    ) -> list[dict]:
        """向量结果 → 输出条目（门槛过滤 + 分类过滤 + k 截断）。开关关闭时的唯一路径。"""
        results = []
        for doc, score in pairs:
            if score is None or score < threshold:
                continue
            metadata = doc.metadata or {}
            if category and metadata.get("category") != category:
                continue
            results.append({
                "title": metadata.get("title", ""),
                "category": metadata.get("category", ""),
                "content": doc.page_content,
                # 真实相关性分数（0~1），供前端展示与调用方判断
                "score": round(float(score), 4),
            })
            if len(results) >= k:
                break
        return results

    def _retrieve_hybrid(
        self, db, query: str, k: int, category: str | None, threshold: float
    ) -> list[dict]:
        """知识库混合检索（kb_hybrid_enabled=true，ISSUE-10b）。

        入选保持"弱相关不注入"的安全约束：向量分 ≥ 主门槛，或（向量分 ≥
        kb_hybrid_vector_floor 且该条在 BM25 的 top-k 内）。入选条目按两路排名
        RRF 融合排序，score 仍返回向量分。BM25 不可用时退回纯向量（语义同开关关闭）。
        """
        try:
            vector_pairs = db.similarity_search_with_relevance_scores(query, k=k * 3)
        except Exception as exc:
            logger.warning("内置知识库检索失败: %s", exc)
            return []

        bm25_ranked = self._kb_bm25_rank(db, query, k=k * 3)
        if not bm25_ranked:
            return self._filter_pairs_to_results(vector_pairs, k, category, threshold)

        bm25_topk_contents = {doc.page_content for doc, _ in bm25_ranked[:k]}
        admitted: list = []  # 保持 vector_pairs 的顺序 = 向量排名
        vector_score_by_content: dict[str, float] = {}
        for doc, score in vector_pairs:
            vector_score = float(score) if score is not None else 0.0
            if vector_score >= threshold or (
                vector_score >= settings.kb_hybrid_vector_floor
                and doc.page_content in bm25_topk_contents
            ):
                admitted.append(doc)
                vector_score_by_content[doc.page_content] = vector_score
        if not admitted:
            return []

        admitted_contents = set(vector_score_by_content)
        bm25_admitted = [doc for doc, _ in bm25_ranked if doc.page_content in admitted_contents]
        ordered = _rrf_merge([admitted, bm25_admitted], k=settings.rerank_rrf_k)

        results = []
        for doc in ordered:
            metadata = doc.metadata or {}
            if category and metadata.get("category") != category:
                continue
            results.append({
                "title": metadata.get("title", ""),
                "category": metadata.get("category", ""),
                "content": doc.page_content,
                # score 仍放向量分（语义与开关关闭时一致）
                "score": round(vector_score_by_content[doc.page_content], 4),
            })
            if len(results) >= k:
                break
        return results

    def _kb_bm25_rank(self, db, query: str, k: int) -> list[tuple]:
        """对知识库语料（索引 docstore）做 BM25 排序，返回 [(Document, bm25_score)]。

        BM25Okapi 缓存在实例属性上（rebuild_index/_append_to_index 后失效）；
        分词用与会话检索同一份 DocumentIndexService._tokenize，保证口径一致。
        rank_bm25 缺失或语料不可用时返回 []，调用方退回纯向量。
        """
        from importlib.util import find_spec

        if find_spec("rank_bm25") is None:
            logger.warning("rank_bm25 未安装，知识库混合检索退回纯向量")
            return []
        if self._kb_bm25 is None:
            docs = [doc for doc in db.docstore._dict.values() if getattr(doc, "page_content", "")]
            texts = [doc.page_content for doc in docs]
            if not texts:
                return []
            try:
                from rank_bm25 import BM25Okapi
                bm25 = BM25Okapi([DocumentIndexService._tokenize(t) for t in texts])
            except Exception as exc:
                logger.warning("知识库 BM25 索引构建失败，退回纯向量: %s", exc)
                return []
            self._kb_bm25 = {"bm25": bm25, "docs": docs}

        tokenized_query = DocumentIndexService._tokenize(query)
        if not tokenized_query:
            return []
        scores = self._kb_bm25["bm25"].get_scores(tokenized_query)
        docs = self._kb_bm25["docs"]
        ranked = sorted(enumerate(scores), key=lambda item: item[1], reverse=True)
        return [(docs[idx], float(score)) for idx, score in ranked[:k] if score > 0]

    def get_context(self, query: str, k: int = 3) -> str:
        """获取知识库上下文文本（供 LLM 使用）"""
        docs = self.retrieve(query, k=k)
        if not docs:
            return ""
        return "\n\n---\n\n".join(
            f"【{d['title']}（{d['category']}）】\n{d['content']}"
            for d in docs
        )

    def list_categories(self) -> list[str]:
        """列出所有知识分类"""
        categories = set()
        for item in BUILTIN_KNOWLEDGE:
            cat = item.get("category", "")
            if cat:
                categories.add(cat)
        return sorted(categories)

    def _ensure_embeddings(self):
        if self._embeddings is None:
            # 用带计量的封装：langchain 的 DashScopeEmbeddings 会丢掉 resp.usage，
            # 建索引/检索的 embedding 消耗就永远算不出来（见 core/metered_embeddings.py）
            from app.core.metered_embeddings import MeteredDashScopeEmbeddings

            self._embeddings = MeteredDashScopeEmbeddings(model="text-embedding-v3")
        return self._embeddings

    def _load_db(self):
        if self._db is not None:
            return self._db

        index_dir = self._get_index_dir()
        import os
        if not os.path.isdir(index_dir):
            return None
        if not trusted_index_exists(index_dir):
            return None
        self._db = FAISS.load_local(
            index_dir,
            self._ensure_embeddings(),
            allow_dangerous_deserialization=True,
        )
        return self._db

    @staticmethod
    def _get_index_dir() -> str:
        return ResourceUtils.get_resource_path("faiss_index_knowledge")
