"""应用配置：pydantic-settings 统一管理。

优先级：进程环境变量 > backend/.env > 代码默认值。
加载 .env 后会把 DashScope / Metaso 密钥回灌到进程环境变量，
因为 langchain-community 与工具实现直接从 os.environ 读取它们。
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_REPO_ROOT = Path(__file__).resolve().parents[3]

# —— 可更换的模型清单 ——
# 换主模型：把 LLM_MODEL 设成清单里的任意一个即可（也可用 LLM_SELECTABLE_MODELS 整体覆盖）。
# 统一用根目录 .env 里的同一个 DASHSCOPE_API_KEY 调用（deepseek / moonshot 是百炼托管的
# 第三方模型，不需要额外 Key）；均已核对支持 function-calling。
# 价格单位「元/百万 tokens（输入/输出）」，取自百炼 GET /api/v1/models，仅作选型参考。
#
# 端点差异（2026-10-12 实测）：百炼把这一代新模型（3.x/3.8 与第三方模型）挂在原生
# multimodal-generation 端点，而 langchain_community 的 ChatTongyi 用一份内置白名单
# 决定端点（只认含 "vl" 的模型），把它们发到 text-generation 端点就会报
# `InvalidParameter: url error`。因此下面 COMPATIBLE_MODE_MODELS 里的模型改走百炼
# OpenAI 兼容模式（对老模型同样可用），由 llm_factory 按模型自动选择客户端。
SELECTABLE_LLM_MODELS: list[str] = [
    # 走 OpenAI 兼容模式的这一代新模型
    "qwen3.8-max",  # 12 / 36     旗舰：深度思考 + 视觉理解
    "qwen3.8-flash",  # 0.8 / 2.7   最便宜，适合压缩/校验/重排等高频任务
    "qwen3.8-omni-flash",  # 价格未在 /api/v1/models 返回；全模态，2026-10-22 实测兼容模式可用
    "qwen3.8-2.4t-a95b",  # 12 / 36     超大参数（2.4T 总参 / A95B 激活），纯文本
    "qwen3.7-flash",  # 2026-10-22 加入：对普通用户开放
    "deepseek-v4.1-flash",  # 1 / 4       第三方（DeepSeek），1M 上下文，性价比高
    "kimi-k3",  # 20 / 100    第三方（Moonshot），深度思考 + 视觉理解
    # 走 ChatTongyi 原生端点的老模型
    "qwen-plus",  # 4.8 / 48    老一代主模型
    # qwen-flash（1.2 / 12）已于 2026-10-22 免费额度耗尽，从清单移除；
    # 换成 qwen3.8-flash + qwen3.8-omni-flash 两个模型（各自有独立免费额度）。
]

# —— 腾讯云 TokenHub（第二条 provider 通道，2026-11-18 接入）——
# 独立的 OpenAI 兼容端点，与百炼并存：百炼那条链路完全不动，腾讯只是管理员
# 可选的额外清单（见 model_policy.allowed_models，普通用户看不到）。
# 为什么另起一份清单而不是塞进 SELECTABLE_LLM_MODELS：两条通道的 base_url 与
# api_key 不同，混在一个列表里就只能靠模型名去猜 provider；分开写让 provider
# 判断变成显式的事实来源，也避免 LLM_MODEL 这类全局默认被误设到另一家。
TENCENT_TOKENHUB_MODELS: list[str] = [
    "hy4",  # 混元旗舰，默认开思考
    "hy3",
    "hy4-flash",  # 用户口语里的 "hy4flash"，真实 ID 带连字符
    "glm-5.3-flash",  # 智谱
    "deepseek/deepseek-flash",  # 注意 ID 内含斜杠
    "minimax-m3.1-flash",  # MiniMax
]

# 能否关思考，实测（2026-11-18）分三档，别按模型名猜：
#   - thinking={"type":"disabled"} 生效：hy4 / hy3 / hy4-flash / deepseek-flash
#   - 忽略但带 tools 时不报错：glm-5.3-flash（关不掉，思考照跑）
#   - 只要带 thinking 字段就 400：minimax-m3.1-flash
# 因此「关思考」必须按白名单传参，不能统一加。enable_thinking 参数在本通道
# 完全无效（被网关忽略），别再指望它。
TENCENT_THINKING_DISABLED_MODELS: list[str] = [
    "hy4",
    "hy3",
    "hy4-flash",
    "deepseek/deepseek-flash",
]

# —— AutoClaw 本地桥（第三、四条 provider 通道，2026-11-29 接入）——
# Local OpenAI-compatible bridge
# 代码、只是账号与端口不同：
#   18880（AutoClaw 账号 B / ollama 车道，余额约 1.7w）= 默认接入
#   18879（AutoClaw 账号 A / llamacpp 车道，余额约 7.4k）= 2026-11-29 追加
# 两台桥的 GET /v1/models 返回**完全相同的 6 个模型 id**，所以不能只按模型 id
# 区分通道：ollama 车道沿用原始 id（zai_*），llamacpp 车道的模型在 job-copilot
# 侧统一加 `llamacpp/` 前缀，请求上游时再把前缀剥掉（见 llm_factory）。
#
# 与腾讯通道一样**只对管理员开放**（见 model_policy.allowed_models），因为它是
# 本地开发机的通道：部署到公网的实例上没有这台桥，普通用户选了必然连不上。
#
# 实测（2026-11-29，两台桥同源代码）：
#   - function-calling 正常返回 tool_calls（GLM-5.3-Flash 实测）；
#   - 流式加 stream_options.include_usage 会在最后一个分片带 usage；
#   - 思考内容走 delta.reasoning_content（GLM-5.x 默认一直思考）；
#   - enable_thinking / thinking={"type":"disabled"} / reasoning.effort 三种
#     「关思考」写法**上游一律忽略且不报错**，所以这两条通道都没有可用的
#     关思考参数，不要照抄腾讯那套（会白白多传一个字段）。
#
# 桥的内核是"每账号单并发生成"（InFlightQueue 串行化）：一个长请求在跑时，
# 同车道的后续请求只能排队。ollama 车道常被 RepoReviewer 实验占满，需要
# 低延迟时优先选 llamacpp 车道的模型。
AUTOCLAW_BRIDGE_MODEL_IDS: list[str] = [
    "zai_glm-5.3-flash",  # 实测工具调用/流式相关最稳，日常首选
    "zai_glm-x-preview",  # GLM-5.4 预览，旗舰
    "zai_glm-5.3-flashx-legal",  # 法律向 FlashX
    "zaicoding_glm-5.3",  # 代码向
    "zai_auto",  # 车道内自动路由
    "zai_auto-fast",  # 车道内自动路由（偏快）
]

# 车道 B（18880）：沿用桥上的原始 id。
AUTOCLAW_OLLAMA_MODELS: list[str] = list(AUTOCLAW_BRIDGE_MODEL_IDS)

# 车道 A（18879）：加前缀区分同名的 ollama 车道模型；请求上游时剥掉前缀。
AUTOCLAW_LLAMACPP_PREFIX = "llamacpp/"
AUTOCLAW_LLAMACPP_MODELS: list[str] = [
    f"{AUTOCLAW_LLAMACPP_PREFIX}{model_id}" for model_id in AUTOCLAW_BRIDGE_MODEL_IDS
]

# —— 中国电信天翼（TeleAI）星系列（第五条 provider 通道，2026-11-30 接入）——
# 独立 OpenAI 兼容端点（api-maas.teleai.com.cn），与百炼/腾讯/AutoClaw 并存。
# **与前三条额外通道不同：这条通道对普通用户开放**（见 model_policy.USER_SELECTABLE_MODELS），
# 因为它公网可达、不依赖本机桥，也不需要百炼额度。
#
# 模型 ID 用上游 `GET /v1/models` 返回的小写规范名；传 `Xing4.1-Preview`（首字母大写）
# 也能通，但响应里的 model 字段一律回小写，计量/日志按规范名对齐才不会分裂成两行。
#
# 实测（2026-11-30，key 来自 .env 的 TELEAI_API_KEY）：
#   - 上下文 1M、单次最大输出 128k；响应带 reasoning_content（默认思考）；
#   - `thinking={"type":"disabled"}` 与 `enable_thinking=false` **都能关掉思考**
#     （兔鸡同笼题：开思考 186 reasoning tokens / 198 输出；关思考 8 tokens 直出正文），
#     本仓库统一用前者，与腾讯通道同一写法；
#   - function-calling 正常返回 tool_calls；流式加 stream_options.include_usage
#     会在最后一帧（choices=[]）带 usage，所以客户端要开 stream_usage；
#   - 关思考有效，因此**不需要**腾讯那套 max_tokens 抬高兜底。
TELEAI_MODELS: list[str] = [
    "xing4.1-preview",
]

# 需要走百炼 OpenAI 兼容模式的模型：原生 text-generation 端点不提供它们。
# 与 SELECTABLE_LLM_MODELS 的交集即「新模型」；老模型留在 ChatTongyi 原生链路，
# 避免无谓改动现网已验证的问答/流式路径。
COMPATIBLE_MODE_MODELS: list[str] = [
    "qwen3.8-max",
    "qwen3.8-flash",
    # 2026-10-22 实测：这个 ID 走原生端点会报 400 url error（ChatTongyi 白名单只认含 vl 的名字），
    # 走兼容模式端点正常返回。它也不在 GET /api/v1/models 的返回里，所以不能只凭清单判断可用性。
    "qwen3.8-omni-flash",
    "qwen3.8-2.4t-a95b",
    "qwen3.7-flash",
    "deepseek-v4.1-flash",
    "kimi-k3",
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # 同时支持仓库根与 backend/ 下的 .env，避免依赖启动时的工作目录
        env_file=(_REPO_ROOT / ".env", _BACKEND_ROOT / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    env: str = Field(default="dev", validation_alias="APP_ENV")
    port: int = 8000
    log_level: str = "INFO"

    dashscope_api_key: str = ""
    deepseek_api_key: str = ""

    llm_model: str = "qwen3.8-max"
    multimodal_model: str = "qwen-vl-plus"

    # 可更换的模型清单：换主模型/小模型时从这里挑，改 LLM_MODEL 即可，无需动代码。
    # 用 LLM_SELECTABLE_MODELS 可整体覆盖（JSON 数组），便于按免费额度余量临时收敛候选集。
    llm_selectable_models: list[str] = list(SELECTABLE_LLM_MODELS)

    # 其中需要走 OpenAI 兼容模式的模型（原生 text-generation 端点不提供这一代新模型）。
    # 链上只要有一个模型命中，整条链都用兼容模式客户端——兼容模式对老模型同样可用。
    llm_compatible_mode_models: list[str] = list(COMPATIBLE_MODE_MODELS)
    llm_compatible_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"

    # —— 腾讯云 TokenHub：第二条 provider 通道，仅管理员可选 ——
    # api_key 留空时选到腾讯模型会直接报错（清晰提示去配 .env），不会静默回落百炼。
    tencent_tokenhub_api_key: str = ""
    tencent_tokenhub_base_url: str = "https://tokenhub.tencentmaas.com/v1"
    tencent_tokenhub_models: list[str] = list(TENCENT_TOKENHUB_MODELS)
    tencent_thinking_disabled_models: list[str] = list(TENCENT_THINKING_DISABLED_MODELS)
    # 关闭思考失败的兜底：这些模型思考停不下来，小 max_tokens 会被思考吃光导致
    # 正文为空（实测 hy4 在 max_tokens=200 时 finish=stop、out=190、content=""）。
    # 调用方显式给了 max_tokens 时抬到这个下限；未给（None=不限制）则保持不限制，
    # 否则会把长输出（简历 HTML、长回答）截断。
    tencent_reasoning_min_max_tokens: int = 1500

    # —— AutoClaw 本地桥：第三（ollama，18880）/ 第四（llamacpp，18879）条通道 ——
    # 仅管理员可选。桥不校验 Authorization（桥里的 PROXY_KEY 被置空），api_key
    # 留空即可；保留这一项是为了将来把 base_url 指到别家密钥网关时不必改代码。
    # base_url 默认指向本机对应端口：桥没起来时选到这些模型会直接连接失败，
    # 不会静默回落到百炼（与腾讯通道同样的「不降级」交付口径）。
    autoclaw_ollama_api_key: str = ""
    autoclaw_ollama_base_url: str = "http://127.0.0.1:18880/v1"
    autoclaw_ollama_models: list[str] = list(AUTOCLAW_OLLAMA_MODELS)
    # llamacpp 车道（端口 18879）：模型 id 带 `llamacpp/` 前缀，请求上游时剥掉。
    autoclaw_llamacpp_api_key: str = ""
    autoclaw_llamacpp_base_url: str = "http://127.0.0.1:18879/v1"
    autoclaw_llamacpp_models: list[str] = list(AUTOCLAW_LLAMACPP_MODELS)

    # —— 中国电信天翼（TeleAI）通道：第五个 provider，**对普通用户开放** ——
    # api_key 留空时选到该模型会直接报错（清晰提示去配 .env），不会静默回落百炼。
    teleai_api_key: str = ""
    teleai_base_url: str = "https://api-maas.teleai.com.cn/v1"
    teleai_models: list[str] = list(TELEAI_MODELS)

    # 第三方模型的采样参数限制（2026-10-12 实测：Moonshot 的 kimi-k3 只接受
    # temperature=1，且完全不支持 top_p，否则 400 InvalidParameter）。
    # 工厂据此改写 temperature、丢弃 top_p，避免调用方固定传 0.7/0.8 时直接失败。
    llm_fixed_temperature_models: dict[str, float] = {"kimi-k3": 1.0}
    llm_models_without_top_p: list[str] = ["kimi-k3"]

    # 简单/结构化任务（上下文压缩、事实校验、检索重排）使用的小模型。
    # 百炼免费额度按模型独立发放（每模型约 100 万 token / 90 天），
    # 把低价值高频调用分流到独立模型上，等价于免费额度扩容。
    # 2026-10-26 从 qwen3.8-flash 换成 qwen3.7-flash：按百炼官方价目（≤32K 档）
    # 输入 0.2 / 输出 0.8 元每百万 token，比 3.8-flash 的 0.8 / 2.7 便宜 3~4 倍；
    # 同一段 14 条历史做摘要实测 P50 1589ms → 1075ms（8 轮交替，1.48x），
    # JSON 排序与校验判断的输出格式未变。线上压缩是该模型最大的调用方。
    llm_small_model: str = "qwen3.7-flash"

    # 模型降级链：主模型报额度耗尽/欠费/模型不可用等错误时按序切换。
    # 服务端不会自动切换（见百炼官方 FAQ），该能力在客户端补齐；
    # 切换在同一进程内粘性生效（额度耗尽不会自愈，回退无意义）。
    # 顺序为便宜 → 贵，新老两代混排（每个模型各有独立免费额度，链越长可白嫖的容量越大）：
    # 主模型若走原生端点，链上这一代新模型会被工厂自动剔除（原生端点调不通它们）。
    llm_fallback_models: list[str] = [
        "qwen3.8-flash",  # 0.8 / 2.7
        "qwen3.8-omni-flash",  # 全模态，价未公示；2026-10-22 实测可用
        "deepseek-v4.1-flash",  # 1 / 4
        "qwen-plus",  # 4.8 / 48
        "qwen3.8-2.4t-a95b",  # 12 / 36
        "kimi-k3",  # 20 / 100
    ]

    # DashScope 默认超时 300 秒、ChatTongyi 默认 max_retries=10，
    # 两者相乘让单次调用最坏可达 50 分钟。所有 LLM 调用统一走
    # core/llm_factory.build_chat_llm，由这里集中控制。
    llm_request_timeout: int = 60
    llm_stream_timeout: int = 180
    llm_max_retries: int = 2

    # —— Agent 工具循环预算（ISSUE-05）——
    # 现有限制只有"轮数 ≤6"与单次 LLM 超时，一次请求的最坏耗时是分钟级到数十分钟级。
    # 这里在"一轮请求"层补上时间/次数/Token 预算；所有上限 0 = 不限（该项回到旧行为）。
    # 注意：以下默认值是**占位**（偏宽松，避免误杀现有长任务），上线前应按线上
    # llm_usage / perf_trace 的 P95 收紧，不要当作经过验证的合理值。
    # agent_budget_enabled：总开关，关掉则完全回到旧循环路径（回滚用）。
    agent_budget_enabled: bool = True
    # 单 worker 进程级容量。重启生效，独立于每轮 Agent 预算。
    chat_max_concurrency: int = Field(default=2, ge=1)
    tool_pool_size: int = Field(default=3, ge=1)
    # 一次请求内工具循环总时限（秒）；预算耗尽后还允许一次不带工具的收尾调用，
    # 因此整轮耗时上界 ≈ deadline + 一次 LLM 调用超时。
    agent_deadline_seconds: int = 900
    # 单个工具调用的时限（秒）。Python 线程无法强杀：超时后该工具线程仍会在
    # 后台跑完（结果被丢弃），执行层用"放弃中线程"计数防止堆积。
    agent_tool_timeout_seconds: int = 300
    # 一次请求内模型调用总数上限（含首轮流式、各轮工具决策与收尾前的检查）。
    agent_max_model_calls: int = 24
    # 一次请求内工具调用总数上限。
    agent_max_tool_calls: int = 24
    # 模型一次返回的 tool_calls 最多执行几个；多余的不执行并补"未执行"结果。
    agent_max_tool_calls_per_round: int = 8
    # 一次请求内累计 token（输入+输出）上限；取不到真实用量时按字符数粗估。
    agent_max_total_tokens: int = 200_000
    # Agent 主模型单次输出上限；0 = 不设（保持现状）——长 HTML 工具参数可能很长，
    # 默认不限制，设值时留足余量，截断会导致工具参数 JSON 解析失败。
    agent_max_output_tokens: int = 0

    # —— 上下文与输入长度预算（ISSUE-04）——
    # 三层各管一个无界点，0 = 不限（回到旧行为，回滚用）。
    # rag_context_max_chars：检索上下文（用户文档 + 内置知识库）的总字符上限。
    #   旧实现纯拼接无上限，调大分片/条目就会静默膨胀；用户文档优先占用预算。
    rag_context_max_chars: int = 8000
    # chat_query_max_chars：单次 chat 的 query 字符上限。历史按条数压缩、单条
    # 消息无长度上限，超长 query 是"一条消息撑爆上下文"的直接入口。
    chat_query_max_chars: int = 20000
    # tool_result_max_chars：单个工具结果回灌模型前的字符上限。工具结果原样
    # 回灌时，一个长网页/长文档能把后续每一轮请求都拖长。
    tool_result_max_chars: int = 20000

    # —— 管理员认证 ——
    # AUTH_SECRET：JWT 签名密钥；生产环境缺失时启动即失败（fail fast）——
    # 进程内随机密钥的兜底只适用于开发：重启即全体登录态失效，多进程/多机
    # 场景还会互相验签失败。生成：python -c "import secrets; print(secrets.token_hex(32))"
    # ADMIN_USERNAME / ADMIN_INIT_PASSWORD：启动时 admin_users 表为空则自动建初始
    # 管理员；表非空则忽略。两者都未配置时不会创建任何管理员（登录将不可用）。
    auth_secret: str = ""
    auth_token_expire_hours: int = 24 * 7
    admin_username: str = ""
    admin_init_password: str = ""

    # CORS 白名单：生产同源部署不需要跨域，留空即最小暴露面；开发期自动放行
    # 本地前端端口。用 CORS_ALLOW_ORIGINS='["https://a.example.com"]'（JSON 数组）显式加域。
    cors_allow_origins: list[str] = []

    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3306
    mysql_user: str = "root"
    mysql_password: str = ""
    mysql_database: str = "job_copilot"
    mysql_charset: str = "utf8mb4"
    mysql_pool_size: int = 5
    mysql_pool_recycle: int = 3600

    upload_allowed_extensions: list[str] = ["txt", "pdf", "docx", "doc"]
    image_allowed_extensions: list[str] = ["png", "jpg", "jpeg", "webp"]
    upload_max_content_length: int = 20 * 1024 * 1024

    conversation_index_chunk_size: int = 700
    conversation_index_chunk_overlap: int = 120

    # 公共索引兜底（ISSUE-17B）：resources/faiss_index/ 是历史原型遗留的电商演示数据
    # （metadata 里还是旧机器路径），当前没有任何代码写它，只在会话检索无命中时被
    # _load_public_retriever 当兜底。默认关闭（退役）；设为 true 可恢复旧的兜底行为。
    # 目录暂保留在仓库里，下一版本再删除。
    public_index_enabled: bool = False

    # 入库与检索去重（ISSUE-08）：同一批入库/现有索引里规范化内容相同的分片只保留
    # 第一份；检索合并与内置知识库追加也按规范化哈希去重。
    # 默认 True 的依据：W3-B 评测对照（docs/audit-remediation/baseline/EXPERIMENT_DEDUP.md）
    # 显示在评测语料上零影响（确定性策略逐查询逐位一致，MRR 差值 CI 下界 0 ≥ 容差 −0.02），
    # 满足 DECISIONS.md 的"不退化容差"。设为 false 可恢复旧行为。
    rag_dedup_enabled: bool = True

    # 会话 FAISS 对象 LRU 缓存容量（ISSUE-11）：0 = 关闭（默认，行为与改动前一致——
    # 每轮检索 FAISS.load_local 重读磁盘）。开启前需实测内存占用与收益；
    # 命中条件是 index.faiss 的 mtime 未变，重建/追加/删除后立即失效。
    conversation_index_cache_size: int = 0
    bm25_cache_entries: int = Field(default=4, ge=0)
    bm25_cache_ttl_seconds: int = Field(default=600, ge=0)
    bm25_cache_max_chars: int = Field(default=200_000, ge=0)

    # BM25 中文分词策略（ISSUE-09）：char（按字，历史默认）| char_bigram（中文相邻二元组）|
    # jieba（搜索引擎模式，需 jieba==0.42.1，缺失时自动回退 char）。
    # 默认保持 char：是否切默认由 W3-B 的评测对照（配对 bootstrap）决定。
    # BM25 索引只缓存在内存且建库/查询共用本配置；运行中改配置需重启或清 _bm25_indexes。
    bm25_tokenizer: str = "char"

    # HyDE 查询扩展（ISSUE-07）：开启后先让小模型对问题写一段假想答案，
    # 再把「问题 + 假想答案」送去**向量**检索；BM25 与重排仍用原始 query。
    # 默认关闭：每次检索多 1 次小模型调用，且对事实型查询（简历里的具体数字）
    # 可能因假想答案编造细节而偏移——是否启用只由离线评测对照决定
    # （backend/eval_results/exp-hyde，对照 W2 基线 baseline-main），未评测前保持 False。
    rag_hyde_enabled: bool = False
    # 假想答案的输出 token 上限：2–3 句话约 100~130 token，留余量防截断。
    rag_hyde_max_tokens: int = 150

    # 内置知识库索引自愈（ISSUE-10）：启动自检发现索引缺失/与语料不一致时默认只告警；
    # 设为 true 才在启动后台线程里重建（失败只警告，不阻塞启动）。
    kb_auto_rebuild: bool = False

    # 知识库混合检索（ISSUE-10b）：默认关闭=纯向量（行为与改动前一致）。
    # 开启后向量 + BM25（与会话检索同一分词器）双路，RRF 融合；
    # 入选保持"弱相关不注入"：向量分 ≥ 主门槛，或（向量分 ≥ 下限且在 BM25 top-k 内）。
    # 是否改默认由 W3-B 的知识库评测对照决定。
    kb_hybrid_enabled: bool = False
    # BM25 命中条目允许其向量分低于主门槛，但不得低于此下限（仍要拦住完全无关条目）
    kb_hybrid_vector_floor: float = 0.40

    # 检索重排策略：listwise | per_doc | rrf | off
    # 实测（scripts/bench_rerank_v3.py，简历+电商混合文档、5 个 query）：
    #   逐篇 per_doc 21.4s / 批量打分 9.7s / listwise 3.7s（5.8x，Top-4 重合 0.71）
    # rrf 虽零耗时但 Top-4 重合仅 0.14~0.33——BM25 按字切分导致召回质量差，
    # 而 RRF 不看 query-doc 语义，故只作 LLM 失败时的降级路径。
    rerank_strategy: str = "listwise"
    llm_rerank_max_docs: int = 10
    llm_rerank_char_limit: int = 300
    rerank_rrf_k: int = 60

    # 内置知识库（通用求职知识）的注入门槛。
    # 它和用户上传的文档性质不同：前者是"方法参考"，后者才是"候选人的真实经历"，
    # 混在一起会让模型把通用知识当成用户经历写进简历（2026-10-22 实测：生成的简历里
    # 出现了用户从未提供过的「企业级 AI 智能问答平台」）。
    # 实测「介绍本 Job Copilot 项目」这类完全无关的 query 也能命中 0.33~0.34 分，
    # 所以 0.3 的旧阈值形同虚设；0.55 能把这类弱相关条目挡掉。
    builtin_kb_enabled: bool = True
    builtin_kb_score_threshold: float = 0.55
    builtin_kb_top_k: int = 2
    # 命中该词的任务视为"写简历/改简历"，此时不再注入任何内置知识库条目
    builtin_kb_resume_block_keywords: str = "简历,履历,resume"

    # 历史压缩的两个水位（条数按 DB 消息计，一轮问答 = 2 条）。
    # 2026-10-26 线上实测：旧逻辑只有一个阈值兼作目标（12），每次只压掉溢出的 2 条，
    # 于是第 8 次请求之后每轮都触发，压缩那次模型调用均值 4475ms、输出 142~383 token，
    # 比回答调用（2243ms / 56~162 token）又慢又长。这里把"触发"和"压到多少"分开：
    # 攒到 trigger 才压，一次压到 target，压缩频率降到每 3 轮一次。
    history_compress_trigger_messages: int = 12
    history_compress_target_messages: int = 8
    # 后台队列追不上的硬上限：超过它就不再异步，退回同步压缩。
    # 用户连发时每轮只加 2 条，40 条 ≈ 20 轮，留足了后台排队的时间。
    history_compress_max_messages: int = 40
    # 摘要正文的 token 兜底。中文摘要 120 字约 150~180 token，留一倍余量防截断。
    history_summary_max_tokens: int = 240
    # 事实校验的输出上限。校验结果是一段短 JSON（实测关思考后 113 token），
    # 400 留了 3.5 倍余量；这个值同时是"思考被误开"的止损阀。
    context_verify_max_tokens: int = 400

    # —— 求职档案（candidate_profiles，见 docs/2026-11-08-求职档案模块开发计划.md）——
    # profile_auto_extract：上传简历后自动提取结构化档案（后台任务，走小模型）。
    #   关掉后上传行为回到实施前：只解析 + 建索引，档案只能手动触发提取。
    profile_auto_extract: bool = True
    # 触发自动提取的最小简历正文字数：低于它大概率不是简历正文（名片式短文档），
    # 提取只会产出空档案。
    profile_extract_min_chars: int = 200
    # 口述材料比档案提取基线增长多少字，档案读取时标记 stale（过期提示）。
    # 300 字约等于"用户又讲了一段完整的项目经历"，几句话的澄清不至于触发。
    profile_stale_growth_chars: int = 300
    # 档案/简历抽取素材的简历正文字数上限（一份双页简历约 6–10k 字，12k 留余量）
    profile_extract_max_chars: int = 12_000

    # 请求级分段计时（见 app/core/perf_trace.py）。
    # 日志：每个 chat 请求输出一行 PERF {json}，开销可忽略，默认开启。
    # 响应头：Server-Timing 会暴露内部阶段耗时，默认关闭；压测时设 PERF_TRACE_HEADER=1，
    # 且请求还要带 X-Perf-Trace: 1 才会返回。
    perf_trace_log: bool = True
    perf_trace_header: bool = False

    # —— LLM 计量与配额（展示站防滥用，见 core/llm_usage.py）——
    # llm_usage_log：每次 LLM 调用落一行到 llm_usage 表，是配额熔断与
    #   管理员监控页的数据源。关掉它配额就只剩空壳，两个开关要一起动。
    # visitor_daily_chat_limit：单访客每天 chat 请求上限（按 trace_id 去重）；
    #   管理员豁免；0 = 不限。30 次足够一个面试官完整体验全部功能，
    #   又能把一个循环脚本的日消耗压到免费额度可承受的范围。
    # global_daily_token_limit：全站每天 token 预算（输入+输出合计，含失败调用）；
    #   0 = 不限。访客身份只是一个 cookie，换一个就是新访客，所以单访客限额
    #   挡不住脚本——这条全站预算才是真正的底线。800k 约等于免费额度体系
    #   （每模型 100 万/90 天、8 个模型）能长期承受的日均消耗。
    llm_usage_log: bool = True
    quota_enabled: bool = True
    visitor_daily_chat_limit: int = 30
    global_daily_token_limit: int = 800_000

    # —— embedding 计量（见 core/embedding_usage.py）——
    # embedding 单独建表 embedding_usage，不混进 llm_usage：按模型/按用途的
    # 生成统计不能被几十上百次索引重建调用淹没。它也不进 check_chat_quota 的
    # 全站熔断——要看 embedding 花了多少，读那张表或 admin 摘要。
    # embedding_usage_sink：非空时改成写这个 JSONL 文件、**不写数据库**，
    #   给评测用（评测不该往生产 llm_usage/embedding_usage 里留行）。
    #   例：EVALUATION 时设 EMBEDDING_USAGE_SINK=eval_results/emb_usage.jsonl
    embedding_usage_sink: str = ""

    # —— 接口限流（公网防滥用，见 core/rate_limit.py；0 = 关闭该窗口）——
    # 与配额熔断互补：熔断管"今天总共烧多少"，限流管"烧多快"。
    rate_limit_enabled: bool = True
    rate_limit_ai_per_minute: int = 10
    rate_limit_ai_per_hour: int = 40
    rate_limit_upload_per_hour: int = 10
    rate_limit_login_per_10min: int = 5

    # —— TCA 技术能力检测（见 docs/2026-12-17-TCA集成总计划_v1.1.0.md）——
    # 项目 ZIP 上传与解压安全阈值（§7.2）：全部可在 .env 覆盖，0 = 该项不限。
    tca_zip_max_bytes: int = 50 * 1024 * 1024        # 压缩包体积上限
    tca_zip_max_entries: int = 10_000                # entry 数上限
    tca_zip_max_single_file_bytes: int = 10 * 1024 * 1024  # 单文件解压上限
    tca_zip_max_total_uncompressed_bytes: int = 200 * 1024 * 1024  # 总解压上限
    tca_zip_max_ratio: int = 100                     # 解压/压缩比上限（zip 炸弹判据）
    # 清点阶段单文件内容上限：更大的文件只登记不解析（防超大文件拖死 AST 解析）
    tca_scan_max_file_bytes: int = 512 * 1024
    tca_scan_max_files: int = 5_000                  # 单次清点纳入的文件数上限
    # LLM 知识点候选提取（§7.4）：关掉后扫描只做确定性清点，知识点留空待人工/后续阶段补
    tca_llm_kp_enabled: bool = True
    # ASSESS 检测闭环（§8）：关掉后不生成题目/评估，会话仍可创建但出题失败记录错误
    tca_assess_enabled: bool = True
    # 单个 KP 一次检测的最多主问题数（§8.3 动态覆盖，防止无限追问）
    tca_assess_max_questions: int = 8
    # AI-COLLAB（§15 Phase 7）：关掉后任务只存输入不调用 LLM，标记 pending 待人工重试
    tca_collab_enabled: bool = True
    # Obsidian 同步（可选）：只有本机部署且用户显式配置 vault 路径并开启时才写文件；
    # 未配置即视为无授权，绝不写文件、绝不虚报同步（§15 Phase 7 纪律）
    tca_obsidian_enabled: bool = False
    tca_obsidian_vault: str = ""

    resources_root: str = str(_BACKEND_ROOT / "resources")

    def model_post_init(self, __context) -> None:
        # AUTH_SECRET 在生产环境是硬性前置条件：缺了就在启动期明确报错，
        # 而不是带着"重启即全体登出、跨进程验签失败"的隐雷上线
        if self.env not in {"dev", "test"} and not self.auth_secret:
            raise RuntimeError(
                "生产环境必须配置 AUTH_SECRET（JWT 签名密钥）。"
                "生成：python -c \"import secrets; print(secrets.token_hex(32))\"，"
                "写入 .env 后重启。"
            )
        if self.dashscope_api_key:
            os.environ.setdefault("DASHSCOPE_API_KEY", self.dashscope_api_key)
        if self.deepseek_api_key:
            os.environ.setdefault("DEEPSEEK_API_KEY", self.deepseek_api_key)
        # Windows 开发环境下 torch 相关运行库与 faiss-cpu 的 OpenMP 可能冲突；
        # 仅开发/测试环境放行，生产环境以最小依赖隔离（见 deploy 文档）
        if os.name == "nt" and self.env in {"dev", "test"}:
            os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

    @property
    def is_dev(self) -> bool:
        return self.env in {"dev", "test"}


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
