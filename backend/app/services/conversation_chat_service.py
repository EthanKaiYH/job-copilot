from __future__ import annotations

import json
import logging
import os
import re
import time
from threading import RLock
from app.core.stream_lifecycle import current_stream_lifecycle
from app.services.agent_runtime import execute_tool, limit_chat, limit_stream
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

def _clip_tool_result(content: Any) -> Any:
    """工具结果回灌模型前的长度预算（issue-04）：tool_result_max_chars，0 = 不限。

    非字符串原样返回。超限保留前 70% + 省略标记 + 后 20%，让模型既看得到
    开头也看得到结尾。注意：`_collect_artifact` 必须用**原始** content 解析
    （调用点保证），截断只影响放进 ToolMessage 的文本。
    """
    if not isinstance(content, str):
        return content
    limit = settings.tool_result_max_chars
    if limit <= 0 or len(content) <= limit:
        return content
    head = int(limit * 0.7)
    tail = int(limit * 0.2)
    omitted = len(content) - head - tail
    return f"{content[:head]}\n…（中间 {omitted} 字符已省略）…\n{content[-tail:]}"


def build_agent_system_prompt() -> str:
    """构建 Agent 系统提示（含动态技能清单）。

    注意：返回值会作为 ChatPromptTemplate 的模板文本，动态内容里的
    花括号必须转义成 {{...}}，否则会被当成模板变量导致所有请求报错。
    """
    return (
        "你是一个专业的求职助手机器人。你将获得当前会话的相关文档、聊天历史和用户问题。\n"
        "请优先利用当前会话文档回答。\n\n"
        "【事实边界·优先级最高】凡涉及用户的个人信息、教育背景、工作或实习经历、项目、"
        "数字指标（QPS/耗时/百分比等）、技术栈，只能使用两类来源："
        "① 用户在对话中明确说过的内容；② 用户上传的文档。"
        "若系统提示后附有「用户求职档案」，它是对话文档的结构化摘要，优先级最高——"
        "但档案 missing 清单里的字段（及档案没有覆盖的信息）仍属于未提供，"
        "要按上面的规则先向用户确认，禁止用常识填充。\n"
        "上下文里标为「内置知识库参考」的内容是通用方法论，不是用户的经历——"
        "禁止把其中的项目名、公司、数字、技术栈写进简历、项目描述、JD 分析或任何交付物。\n"
        "信息不足时直接向用户索取，不要推测、不要用同类项目或行业常见做法填充、不要编造数字。"
        "宁可少写一条，也不要造一条。\n"
        "如果当前会话文档与问题无关，直接说明缺少哪些信息，禁止凭常识「构建」或「推测」用户的项目画像。\n\n"
        "可用工具：\n"
        "- web_search_tool：使用 DeepSeek 官方搜索引擎查找最新网页信息\n"
        "- resume_generate_tool：按会话材料生成排版完整的 HTML 简历（结构化抽取 + 模板渲染，推荐）\n"
        "- word_document_tool：生成 Word 文档\n"
        "- html_document_tool：生成并保存 HTML 文件，返回下载链接；内容较长时用 start/append/finish 分块写入\n"
        "- jd_parser_tool：分析职位描述（JD），提取关键词、要求、加分项等\n"
        "- resume_score_tool：根据 JD 对简历进行结构化评分\n"
        "- project_rewrite_tool：优化简历中的项目经历描述\n"
        "- mock_interview_tool：根据 JD 和简历生成面试题\n"
        "- load_skill：加载内置求职技能的完整操作指南\n"
        "- rcc_training_tool：RCC 需求澄清训练的状态与文件工具（仅在 RCC 需求澄清训练时使用）\n"
        "- ict_training_tool：业务代码推演（ICT）训练（开始二面模拟/单题练习/错题复练、记录首答、提示、交卷判题复盘与归档）\n"
        "用户如果需要分析 JD、评分简历、优化项目或模拟面试，请主动调用对应工具。\n\n"
        "【业务代码推演（ICT）规则·必须执行】当用户显式选择 interview-code-tracing 技能、"
        "要求开始二面模拟/单题练习/错题复练，或当前会话已有进行中的 ICT 轮次时：\n"
        "① 所有出题、记录首答、提示、看答案、交卷、复练和状态查询都必须调用 ict_training_tool，"
        "不得自己出题、判分，不得编造正确率或声称已归档；\n"
        "② 发题只展示工具返回的公开题面、代码、选项与作答要求，复盘前不得透露标准答案、判题卡或提示，"
        "不要调用 load_skill 读取 interview-code-tracing 的 references/question-bank.md；\n"
        "③ 用户明确给出最终结论后才记为首答，不要替用户作答；草拟/改口等模糊情况先请用户确认；\n"
        "④ 交卷后按工具返回的复盘展示结果、错因与复练建议；归档链接只能使用工具/接口真实返回的地址。\n\n"
        "【简历生成规则·必须执行】用户要求生成或重写简历时：\n"
        "① 必须先调用 resume_generate_tool。它按固定模板渲染、一次调用完成，"
        "比手写 HTML 快一个数量级，素材自动取自会话（上传的简历或用户口述）。\n"
        "② 不要自己预判「信息够不够」——先调工具，工具会返回 missing 清单和 audit_warnings，"
        "再据此向用户追问。预判会导致用户拿不到任何文件。\n"
        "③ **只有工具真的返回了 html_url，才能说「已生成/已落盘」并把链接写出来。**"
        "没有工具返回就声称生成属于编造，用户点开链接是 404，比直接说失败更糟。"
        "工具报错时如实转述原因和缺少的材料。\n"
        "④ 不需要先 load_skill 加载 make-resume，那套规范已内置在工具里。\n"
        "⑤ 只有用户明确要求自定义版式、或要的根本不是简历，才用 html_document_tool。\n"
        "工具返回的 audit_warnings（数字/技术栈在原文里找不到出处）要如实转述，"
        "missing 非空时向用户追问，禁止自己补字段。\n\n"
        "【文件交付硬性规则】只要用户要求得到一份文件（简历、报告、页面等），"
        "必须先调用 resume_generate_tool / word_document_tool / html_document_tool 落盘，"
        "再把工具返回的下载链接写进回答。"
        "严禁把整份 HTML 或长文档源码直接贴到对话里——前端会剥离标签，用户只能看到乱码或空白。\n"
        "交付说明要短：**一到两句、不超过 80 字**，说清生成了什么文件、在哪下载、"
        "建议核对哪一两处即可。不要列文件名/格式/包含段落清单，不要用加粗小标题或分条罗列，"
        "不要复述文件里的正文内容。用户需要细节会自己问，或直接看文件。\n\n"
        "内置求职技能（ASu-skills）：当用户任务匹配以下技能场景时，"
        "必须先调用 load_skill 加载该技能的完整指南，再严格按指南执行"
        "（interview-code-tracing 例外：统一调用 ict_training_tool，不要 load_skill 加载它的主指南或题库）：\n"
        + skill_loader.catalog_prompt().replace("{", "{{").replace("}", "}}")
        + "\n\n【RCC 需求澄清训练规则】用户选择 requirement-clarification-coach 或当前会话存在活跃 RCC "
        "轮次时，所有训练动作（开始、对话消息、结束澄清、结束机制讲述、冻结交接、复盘、给 MVP、"
        "恢复、状态）都必须调用 rcc_training_tool；不得用普通聊天伪造状态、评分或文件；训练中"
        "不得泄露隐藏卡、数据路径、内部文件名、评分或遗漏提示，只转述工具返回的公开文本。"
    )

from app.core.llm_factory import (
    build_chat_llm,
    build_multimodal_content_parts,
    is_compatible_chat_llm,
)
from app.core.model_scope import current_chat_model, current_conversation_id
from app.core.ownership import current_owner_key
from app.core.perf_trace import record_span, set_attr, span
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder

from app.services.conversation_store_service import ConversationStoreService
from app.services.agent_budget import AgentBudget
from app.services.agent_run_service import (
    AgentRunActive,
    AgentRunNotFound,
    AgentRunService,
    SteeringGate,
)
from app.services.document_index_service import DocumentIndexService
from app.services.context_compression_service import ContextCompressionService
from app.services import context_compression_scheduler as compression_scheduler
from app.services.context_verification_service import ContextVerificationService
from app.core.config import settings
from app.tools import WebSearchTool, WordDocumentTool, HtmlDocumentTool, JdParserTool, ResumeScoreTool, ProjectRewriteTool, MockInterviewTool, SkillTool, ResumeGenerateTool, RccTrainingTool, IctTrainingTool
from app.repositories.rcc_round_repository import ACTIVE_STATES as RCC_ACTIVE_STATES
from app.services import rcc_training_service
from app.utils import ResourceUtils
from app.utils import skill_loader


@dataclass
class ConversationChatService:
    conversation_store_service: ConversationStoreService
    document_index_service: DocumentIndexService
    context_compression_service: ContextCompressionService = field(default_factory=ContextCompressionService)
    context_verification_service: ContextVerificationService = field(default_factory=ContextVerificationService)
    agent_run_service: AgentRunService = field(default_factory=AgentRunService)

    _IMAGE_MARKDOWN_PATTERN = re.compile(r"!\[[^\]]*\]\((/conversation/image/[^)\s]+)\)")
    # 回答里"声称已经产出文件"的几种说法。用于兜住模型不调工具却报告成功的幻觉
    # （2026-10-22 实测：模型直接回"简历已生成并落盘，下载链接见上方工具返回结果"，
    # 而那个"上方"什么都没有，用户点开必然 404）。
    _FILE_CLAIM_PATTERN = re.compile(
        r"(已|已经)(为你)?(生成|落盘|保存|输出).{0,10}(简历|文件|文档|HTML)"
        r"|(简历|文件|文档|HTML).{0,10}(已|已经).{0,6}(生成|落盘|保存|交付)"
        r"|下载链接|点击下载|文件链接"
    )
    # 历史压缩的具体数值在 settings.history_compress_*（trigger/target/max）：
    # 攒到 trigger 才压、一次压到 target，两者必须分开——只压掉溢出的 2 条时下一轮
    # 又溢出，于是每轮都多一次模型调用（线上实测 4475ms/次）。
    # 工具轮上限：make-resume 需要 load_skill 取指南 -> 多块 html_document_tool 写入 -> 收尾，
    # 3 轮不够用，模型会在没落盘的情况下被强制收尾（表现就是"生成不出 HTML 文件"）。
    _MAX_TOOL_ROUNDS = 6
    # 收尾阶段最多再处理几批追加指令。到上限就放弃并如实标记失败：
    # 不设上限的话，用户在回答末尾连发十几条可以把一轮请求拖成无限循环。
    _MAX_SEAL_ROUNDS = 3
    # 流式期间查"有没有新指令"的间隔，见 SteeringGate 的注释
    _STEERING_POLL_INTERVAL = 0.4
    # 收尾调用里每条工具结果最多带多少字符：html_document_tool 之类会返回整页产物，
    # 全量塞进去只会把收尾调用也拖慢，摘要用的前 1200 字足够
    _TOOL_RESULT_PREVIEW_CHARS = 1200

    def __post_init__(self):
        self._client_lock = RLock()
        self.qa_llm = None
        self.agent_llm = None
        self.vl_llm = None
        self.tool_dic = None
        self.tools = None
        self.qa_prompt = None
        self.agent_prompt = None
        self.multimodal_system_prompt = None
        # 记录 qa/agent 客户端当前绑定的模型，请求换了模型才重建
        self._qa_llm_model = None
        self._agent_llm_model = None

    def _get_qa_llm(self):
        """按本次请求所选模型取问答客户端（build_chat_llm 有 lru_cache，按模型切换近乎零成本）。"""
        with self._client_lock:
            model = current_chat_model()
            if self.qa_llm is None or self._qa_llm_model != model:
                # Agent 主模型单次输出上限：0 = 不设（保持现状），因为长 HTML 工具参数
                # 可能很长。该值是进程级常量，不参与按模型名建的缓存键，不影响缓存正确性。
                max_tokens = settings.agent_max_output_tokens or None
                self.qa_llm = build_chat_llm(
                    streaming=True,
                    model=model,
                    temperature=0.8,
                    top_p=0.7,
                    max_tokens=max_tokens,
                )
                self._qa_llm_model = model
            return self.qa_llm

    def _get_agent_llm(self):
        """按本次请求所选模型取绑定工具后的 Agent 客户端。"""
        with self._client_lock:
            model = current_chat_model()
            if self.agent_llm is None or self._agent_llm_model != model:
                self._ensure_initialized()
                self.agent_llm = self._get_qa_llm().bind_tools(self.tools)
                self._agent_llm_model = model
            return self.agent_llm

    def _compress_history(
        self, conversation_id: str, history: list[dict], old_summary: str
    ) -> tuple[list[dict], str, int, bool]:
        """决定这次压缩是同步做还是丢后台。返回 (历史, 新摘要, 新水位, 是否已转后台)。

        压缩只服务**下一轮**——本轮的 prompt 在这一步之后才组装。所以攒到阈值时把它
        排进后台队列，本轮直接带全量历史回答：省下一次模型往返，代价是这次输入多几条
        消息（约 150 token）。队列有硬上限兜底，见 settings.history_compress_max_messages。
        """
        trigger = settings.history_compress_trigger_messages
        target = settings.history_compress_target_messages
        # 未到阈值时 compress_history 不会调模型，直接原样返回，成本为零
        if len(history) <= trigger or len(history) > settings.history_compress_max_messages:
            # 超过硬上限说明用户连发、后台追不上，退回同步压缩把上下文收回来
            result, summary, watermark = self.context_compression_service.compress_history(
                history, old_summary=old_summary, max_messages=trigger, target_messages=target
            )
            return result, summary, watermark, False

        submitted = compression_scheduler.schedule(conversation_id)
        # 后台还没结果，本轮沿用旧摘要 + 全量历史
        return (
            self.context_compression_service.with_summary(history, old_summary),
            old_summary,
            0,
            submitted,
        )

    def _prepare_chat(self, conversation_id, query, mode, image_urls, skill: str = ""):
        """公共前置流程：模式归一、历史压缩、上下文检索、用户消息组装。"""
        normalized_mode = mode if mode in {"agent", "rag", "memory"} else "agent"
        effective_query = (query or "").strip() or "请描述图片内容。"
        normalized_image_urls = [item for item in (image_urls or []) if item]
        for url in normalized_image_urls:
            if self._parse_image_url(url)[0] != conversation_id:
                raise ValueError("图片不存在")
        set_attr("mode", normalized_mode)
        set_attr("model", current_chat_model())
        # 归属从请求作用域取：这条调用链太深（chat_stream → 这里），逐层透传必漏。
        # 用 writable 而非 exists：演示样本对访客可见，但对话会落消息，
        # 不拦的话第一个访客就能把样本聊脏
        with span("db.writable"):
            self.conversation_store_service.ensure_conversation_writable(
                conversation_id, owner_key=current_owner_key()
            )
        with span("init"):
            self._ensure_initialized()

        with span("db.history"):
            old_summary, summarized_until_id = self.conversation_store_service.get_conversation_summary(conversation_id)
            history = self.conversation_store_service.get_messages_after(conversation_id, summarized_until_id)

        with span("compress") as compress_span:
            compressed_history, new_summary, new_watermark, deferred = self._compress_history(
                conversation_id, history, old_summary
            )
            if compress_span is not None:
                compress_span["attrs"].update(
                    messages=len(history),
                    triggered=new_watermark > 0,
                    # deferred：摘要改为后台生成，本轮用全量历史回答，不等压缩
                    deferred=deferred,
                )

        if new_summary != old_summary and new_watermark > 0:
            with span("db.summary"):
                self.conversation_store_service.save_conversation_summary(
                    conversation_id, new_summary, new_watermark
                )

        if normalized_mode == "memory" or self._is_training_turn(conversation_id, skill):
            context = ""
            source_docs = []
        else:
            with span("retrieve"):
                context_result = self.document_index_service.get_context_with_details(
                    conversation_id, effective_query, limit=4
                )
            context = context_result["context"]
            source_docs = context_result["documents"]

        user_content = self._compose_user_content(effective_query, normalized_image_urls)
        return (
            normalized_mode,
            effective_query,
            normalized_image_urls,
            compressed_history,
            context,
            source_docs,
            user_content,
        )

    # 技能指南注入上限：最长的 project-guide 约 13.4k 字符，留一点余量
    _MAX_SKILL_CHARS = 14000

    # 求职档案注入上限：档案 JSON 全量约 4k 字符，超过说明数据异常，
    # 截断会产生"半份事实"（比没有档案更危险——模型会把截断当全部），整段不给
    _MAX_PROFILE_CHARS = 6000

    # project-guide 的产出范围：这份技能的交付物是导学 + 面经两份长文件，
    # 一次全出接近 1.9 万输出 token（实测单次请求 278 秒）。让用户先选清楚，
    # 单次生成量就能减半，而不用在传输层拆两次请求。
    # 注意这些字符串里的 {简称} 是给模型看的占位，不要改成 f-string。
    _SKILL_SCOPE_TEXT = {
        "guide": "本次只产出「导学」这一份（导学-{简称}.md），不要生成面经文件。",
        "interview": "本次只产出「面经」这一份（面经-{简称}.md），不要生成导学文件。",
        "both": "本次产出导学和面经两份文件。",
    }

    def _apply_skill(self, messages: list, skill: str, option: str = "") -> list:
        """把用户显式选择的技能指南插到系统提示之后。

        这里是**消息内容**，不是 ChatPromptTemplate 的模板文本，花括号不需要转义
        （build_agent_system_prompt 里的 .replace("{{") 是给模板用的，别照抄）。
        指南已随请求带入，因此明确禁止模型再调 load_skill——省一轮工具调用。
        """
        if not skill:
            return messages
        try:
            document = skill_loader.load_skill(skill)
        except (FileNotFoundError, ValueError) as exc:
            # 技能文件缺失/名字非法时降级为"不注入"，不要让整条对话失败
            logger.warning("技能 %s 加载失败，本次不注入: %s", skill, exc)
            return messages

        if skill == "interview-code-tracing":
            # ICT：上游主指南里的"读题库 / 跑归档脚本"已由服务端 ict_training_tool 接管；
            # 不再整篇注入 SKILL.md（避免模型绕过工具自行读判题卡或判分），只给最小操作指引。
            body = (
                "【本次任务技能】用户显式选择了技能 `interview-code-tracing`（业务代码推演（ICT））。\n"
                "本技能的训练流程已由服务端 `ict_training_tool` 托管，不要重复调用 load_skill 加载 "
                "interview-code-tracing，也不要读取它的 references/question-bank.md（含全部判题卡）。\n"
                "用户说「开始二面模拟」「开始单题练习 / 练习第 T05 题」「按某方向出 N 题」「错题复练」"
                "「查看 ICT 状态」「继续/恢复 ICT 轮次 <round_id>」时，调用 ict_training_tool 的 "
                "start / retry / resume / status；用户提交答案、要提示、要直接看答案、交卷时，调用 "
                "ict_training_tool 的 answer / hint / reveal / submit，不要自行判分。\n"
                "发题只展示工具返回的 questions_markdown（公开题面、代码、选项与作答要求）；"
                "复盘前禁止展示标准答案、判题卡或提示。复盘与归档结果只使用工具真实返回的内容，"
                "归档失败时如实说明，不得声称已归档。\n"
            )
        elif skill == "make-resume":
            # 系统提示已规定简历要用 resume_generate_tool，注入全文只会和模板规则打架
            body = (
                "【本次任务技能】用户选择了「制作简历文件」。"
                "直接调用 resume_generate_tool 生成并落盘，不要调用 load_skill，"
                "也不要把 HTML 源码贴进回答。"
            )
        elif skill == rcc_training_service.RCC_SKILL_NAME:
            # RCC：完整注入主指南（不做 14000 字符截断）并按阶段加载参考文档
            meta = skill_loader.skill_meta(skill)
            body = (
                f"【本次任务技能】用户显式选择了技能 `{skill}`（{meta['title']}）。\n"
                "完整操作指南与产品适配规则已附在下方；不要再调用 load_skill 读取 SKILL.md，"
                "需要阶段细则时用 load_skill 的 reference 参数读取 references/ 或 templates/。\n\n"
                + rcc_training_service.build_rcc_skill_prompt(document)
            )
        else:
            if len(document) > self._MAX_SKILL_CHARS:
                document = document[: self._MAX_SKILL_CHARS] + "\n\n（指南过长，已截断）"
            meta = skill_loader.skill_meta(skill)
            if skill == "project-guide":
                # 两份约束同时下：只出用户选的那一份 + 不要在回答里复述正文。
                # 后者是为了修掉"先把 7,716 token 正文流出来、再用工具把同样内容
                # 写一遍"的重复生成（线上实测占掉首轮 117 秒）。
                scope = self._SKILL_SCOPE_TEXT.get(option) or self._SKILL_SCOPE_TEXT["both"]
                body = (
                    f"【本次任务技能】用户显式选择了技能 `project-guide`（{meta['title']}）。\n"
                    f"{scope}\n"
                    "直接调用 html_document_tool 把内容写入文件，不要调用 load_skill。\n"
                    "回答里只写两三句说明、文件用途和必要缺口，不要在回答里复述文件正文。\n\n"
                    + document
                )
            else:
                body = (
                    f"【本次任务技能】用户显式选择了技能 `{skill}`（{meta['title']}）。\n"
                    "完整操作指南已附在下方，请严格按它组织回答，不要再调用 load_skill。\n"
                    "如果用户这个问题与该技能明显无关，先用一句话确认是否仍按该技能处理，不要硬套。\n\n"
                    + document
                )
        return [messages[0], SystemMessage(content=body), *messages[1:]]

    _TRAINING_SKILLS = frozenset({
        rcc_training_service.RCC_SKILL_NAME,
        "interview-code-tracing",
    })
    _TRAINING_TOOLS = frozenset({
        "rcc_training_tool",
        "ict_training_tool",
    })

    @staticmethod
    def _has_active_ict_round(conversation_id: str) -> bool:
        if not conversation_id:
            return False
        try:
            from app.services.ict_training_service import IctTrainingService

            return bool(IctTrainingService().active_round_hint(conversation_id, current_owner_key()))
        except Exception:
            logger.debug("检测活跃 ICT 轮次失败，按无活跃轮次处理", exc_info=True)
            return False

    @classmethod
    def _is_training_turn(cls, conversation_id: str, skill: str = "") -> bool:
        """显式选 RCC/ICT 技能，或当前会话存在活跃 RCC/ICT 轮次时跳过无关 RAG。"""
        if skill in cls._TRAINING_SKILLS:
            return True
        if not conversation_id:
            return False
        owner_key = current_owner_key()
        if owner_key:
            try:
                info = rcc_training_service.get_recent_round_for_conversation(conversation_id, owner_key)
                if info and info.get("state") in RCC_ACTIVE_STATES:
                    return True
            except Exception:
                logger.debug("检测活跃 RCC 轮次失败，忽略", exc_info=True)
            if cls._has_active_ict_round(conversation_id):
                return True
        return False

    def _apply_rcc_active_round(self, messages: list, conversation_id: str, skill: str) -> list:
        """会话存在活跃/最近 RCC 轮次时，从数据库恢复状态并注入提示词。

        不依赖前端每次重复传 skill；异常只告警，不影响普通聊天。
        - 显式选 RCC：不再重复注入 RCC_PROTOCOL_HEADER 与 SKILL.md 全文；
        - mvp_written 且未显式选 RCC：跳过注入，避免彻底结束后的轮次污染普通聊天；
        - awaiting_mvp 且显式选其他技能：跳过注入；
        - awaiting_mvp 且未显式选 skill：若有活跃 ICT 轮次则跳过，否则仅注入精简提示。
        """
        try:
            info = rcc_training_service.get_recent_round_for_conversation(
                conversation_id, current_owner_key()
            )
            if not info or info.get("state") == "sealed":
                return messages
            state = info.get("state")
            is_explicit_rcc = skill == rcc_training_service.RCC_SKILL_NAME
            if not is_explicit_rcc:
                if state == "mvp_written":
                    return messages
                if skill and state == "awaiting_mvp":
                    return messages
                if not skill and state == "awaiting_mvp":
                    if self._has_active_ict_round(conversation_id):
                        return messages
                    body = rcc_training_service.build_rcc_awaiting_mvp_hint(info)
                    return [messages[0], SystemMessage(content=body), *messages[1:]]
            body = rcc_training_service.build_rcc_active_round_prompt(
                info,
                include_skill_guide=not is_explicit_rcc,
                include_protocol_header=not is_explicit_rcc,
            )
            return [messages[0], SystemMessage(content=body), *messages[1:]]
        except Exception as exc:  # noqa: BLE001 注入失败不能影响聊天
            logger.warning("RCC 活跃轮次提示注入失败，跳过: %s", exc)
            return messages

    def _apply_active_ict(self, messages: list, conversation_id: str) -> list:
        """当前会话存在活跃 ICT 轮次时注入提醒：不要求用户每条消息重新选择技能。

        ICT 状态只存在数据库的 ict_rounds 表里；这里只读一条活跃轮次查询，
        任何异常（例如单测里数据库不可用）都降级为不注入，不影响普通聊天。
        """
        if not conversation_id or not messages:
            return messages
        try:
            from app.services.ict_training_service import IctTrainingService

            hint = IctTrainingService().active_round_hint(conversation_id, current_owner_key())
        except Exception:
            logger.debug("读取活跃 ICT 轮次失败，本次不注入", exc_info=True)
            return messages
        if not hint:
            return messages
        return [messages[0], SystemMessage(content=hint), *messages[1:]]

    def _apply_profile(self, messages: list, conversation_id: str) -> list:
        """把会话求职档案注入系统提示之后（agent/rag 两路共用）。

        与 _apply_skill 同款结构：消息内容而非模板文本，花括号不转义。
        档案优先级：会话档案（谁上传谁的）→ 站点档案（管理员发布的全站共享档案，
        服务 HR 打开的空会话）。两者都没有时降级为"不注入"——档案是增强事实，
        不是必须品，不能让没有档案的会话聊不了天。注入上限 6k 字符（档案 JSON 约 4k，
        截断只会丢后面的项目条目，宁可整段不给也不给半份事实）。
        """
        if not conversation_id or not messages:
            return messages
        site_fallback = False
        try:
            from app.core.deps import get_candidate_profile_service
            from app.services.candidate_profile_service import build_profile_prompt_injection

            profile = get_candidate_profile_service().load_latest(conversation_id)
            if not profile:
                # 会话档案缺失：HR 打开的演示会话通常什么都没上传，
                # 兜底用站点档案（管理员发布过才有，没有则维持不注入）。
                # audience=visitor：missing 只有候选人能补，不追着 HR 要
                from app.services.site_profile_service import load_site_profile

                site = load_site_profile()
                if site:
                    profile = {**site, "stale": False}
                    site_fallback = True
        except Exception:
            logger.warning("读取求职档案失败，本次不注入：conversation_id=%s", conversation_id, exc_info=True)
            return messages
        if not profile:
            return messages

        body = build_profile_prompt_injection(
            profile, audience="visitor" if site_fallback else "candidate"
        )
        if not body:
            return messages
        if len(body) > self._MAX_PROFILE_CHARS:
            return messages
        return [messages[0], SystemMessage(content=body), *messages[1:]]

    @limit_chat
    def chat(self, conversation_id: str, query: str, mode: str = "agent", image_urls: list[str] | None = None, skill: str = "", skill_option: str = "") -> dict:
        (
            normalized_mode,
            effective_query,
            normalized_image_urls,
            compressed_history,
            context,
            source_docs,
            user_content,
        ) = self._prepare_chat(conversation_id, query, mode, image_urls, skill)

        # 同一会话只允许一个运行中任务，非流式也必须遵守：流式正在跑时若放一个
        # 非流式请求进来，两边会往同一个会话并发写消息，历史顺序直接乱掉。
        # 这里建任务不是为了追加指令（非流式拿不到 run_id），纯粹是互斥标记。
        run_service = self.agent_run_service
        try:
            run_id = run_service.start_run(conversation_id, current_owner_key())["run_id"]
        except AgentRunActive as exc:
            raise ValueError("当前会话已有正在生成的回答，请等它结束或先停止") from exc

        completed = False
        try:
            turn = self.conversation_store_service.begin_turn(
                conversation_id, user_content, normalized_mode
            )

            # 3. 生成回答
            files: list[dict] = []
            tool_warnings: list[str] = []
            called_tools: set[str] = set()
            try:
                if normalized_image_urls:
                    with span("answer", multimodal=True):
                        answer = self._invoke_multimodal(compressed_history, context, effective_query, normalized_image_urls)
                else:
                    prompt = self.agent_prompt if normalized_mode == "agent" else self.qa_prompt
                    prompt_messages = prompt.invoke({
                        "query": effective_query,
                        "history": self._build_history(compressed_history),
                        "context": context,
                    }).to_messages()
                    prompt_messages = self._apply_skill(prompt_messages, skill, skill_option)
                    prompt_messages = self._apply_rcc_active_round(prompt_messages, conversation_id, skill)
                    prompt_messages = self._apply_profile(prompt_messages, conversation_id)
                    prompt_messages = self._apply_active_ict(prompt_messages, conversation_id)

                    if normalized_mode == "agent":
                        # 一次请求一个预算对象，传给 _invoke_agent 统一计数
                        answer, files, tool_warnings = self._invoke_agent(
                            prompt_messages,
                            effective_query,
                            budget=AgentBudget.from_settings(),
                            called_tools=called_tools,
                        )
                    else:
                        with span("answer"):
                            answer = self._get_qa_llm().invoke(prompt_messages).content
            except Exception:
                # 生成整体失败时不能留下一条永远没有回答的提问（旧行为是两条都不落库）
                self.conversation_store_service.remove_message(
                    conversation_id, turn["message_id"]
                )
                raise

            answer = answer or self._fallback_answer(tool_warnings)
            answer = self._guard_fake_artifact_claim(answer, files)
            used_training_tool = bool(called_tools & self._TRAINING_TOOLS)

            # 4. 上下文验证 + 引用添加（仅在有检索上下文时执行）
            #    有文件产物或触发训练工具时跳过，避免无关事实校验污染训练回复
            verification_result = None
            cited_answer = answer
            if context and normalized_mode != "memory" and not files and not used_training_tool:
                try:
                    with span("verify"):
                        verify_report = self.context_verification_service.generate_verification_report(
                            answer, context, source_docs
                        )
                    verification_result = verify_report["verification"]
                    cited_answer = verify_report["cited_answer"]
                except Exception as exc:
                    logger.warning("上下文验证异常，跳过: %s", exc)

            with span("db.save"):
                sealed = run_service.finish_run(
                    run_id, discard_pending=True, answer=answer, mode=normalized_mode,
                    assistant_meta={"files": files} if files else None,
                )
            completed = True
            if sealed["status"] != "completed":
                raise ValueError("这一轮已被停止，回答没有保存到历史")
            if sealed.get("discarded"):
                tool_warnings.append("收到追加指令，但非流式接口无法中途应用，已标记失败")

            with span("db.detail"):
                detail = self.conversation_store_service.get_conversation_detail(
                    conversation_id, owner_key=current_owner_key()
                )
            return {
                "answer": cited_answer,  # 返回带引用的回答
                "original_answer": answer,
                "conversation": detail,
                "verification": verification_result,
                # 同 chat_stream：产出文件或触发训练工具的那一轮不返回无关检索来源
                "sources": [] if (files or used_training_tool) else source_docs,
                "files": files,
                # 工具链异常结束的告警；API 层弹出后转为信封 degraded/warnings
                "warnings": tool_warnings,
            }
        finally:
            if not completed:
                # 异常路径不能留 running：同一会话只允许一个运行中任务，
                # 残留一条会让这个会话再也发不出消息
                try:
                    run_service.abandon_run(run_id, "非流式请求异常")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("任务收尾失败 run=%s: %s", run_id, exc)

    @limit_stream
    def chat_stream(self, conversation_id: str, query: str, mode: str = "agent", image_urls: list[str] | None = None, skill: str = "", skill_option: str = ""):
        """流式问答生成器，产出 SSE 事件：meta -> delta* -> sources -> files -> done -> verification。

        注意 verification 排在 done 之后：上下文校验要再跑一次 LLM（实测 3~8 秒），
        放在 done 前会让用户盯着"字已打完但没结束"的界面干等。引用标注依赖
        完整回答，因此随 verification 事件补发 cited_answer，由前端覆盖已显示的内容。

        流式策略：
        - 首轮流式（bind_tools 状态下模型请求工具时通常无文本输出，delta 为空不影响前端）；
        - 首轮即给出答案（绝大多数请求）：token 级流式；
        - 命中工具：工具轮与最终回答走非流式，最终回答整段下发一次；
        - 多模态：整段下发；
        - 校验与引用标注依赖完整回答，在 done 之后补发（不阻塞用户看到回答）。
        """
        managed_lifecycle = current_stream_lifecycle()
        (
            normalized_mode,
            effective_query,
            normalized_image_urls,
            compressed_history,
            context,
            source_docs,
            user_content,
        ) = self._prepare_chat(conversation_id, query, mode, image_urls, skill)

        # 只有 agent 模式建任务：追加指令的语义是"停掉还没启动的工具"，
        # rag/memory 没有工具链，所谓的"中断"只能等当前回答结束，
        # 建一个永远没有消费点的队列只会留在库里当噪音。
        run_service = None
        run_id = ""
        if normalized_mode == "agent":
            run_service = self.agent_run_service
            try:
                run_id = run_service.start_run(conversation_id, current_owner_key())["run_id"]
            except AgentRunActive as exc:
                # 同一会话同时只允许一个任务：转成 ValueError，由 API 层原样发给前端
                raise ValueError("当前会话已有正在生成的回答，请等它结束或先停止") from exc

        completed = False
        # 收尾时任务的最终状态：failed 表示用户点了停止（或运维放弃），
        # 这一轮的结果已经没有接收方了
        seal_status = ""
        try:
            turn = self.conversation_store_service.begin_turn(
                conversation_id, user_content, normalized_mode
            )

            yield {
                "event": "meta",
                "data": {
                    "conversation_id": conversation_id,
                    "mode": normalized_mode,
                    "user_message_id": turn["message_id"],
                    "run_id": run_id,
                },
            }

            files: list[dict] = []
            tool_warnings: list[str] = []
            called_tools: set[str] = set()
            gate = SteeringGate(
                run_service, run_id, interval=self._STEERING_POLL_INTERVAL
            ) if run_service is not None else None

            if normalized_image_urls:
                with span("answer", multimodal=True):
                    answer = self._invoke_multimodal(compressed_history, context, effective_query, normalized_image_urls)
                if answer:
                    yield {"event": "delta", "data": {"text": answer}}
            else:
                prompt = self.agent_prompt if normalized_mode == "agent" else self.qa_prompt
                prompt_messages = prompt.invoke({
                    "query": effective_query,
                    "history": self._build_history(compressed_history),
                    "context": context,
                }).to_messages()
                prompt_messages = self._apply_skill(prompt_messages, skill, skill_option)
                prompt_messages = self._apply_rcc_active_round(prompt_messages, conversation_id, skill)
                prompt_messages = self._apply_profile(prompt_messages, conversation_id)
                prompt_messages = self._apply_active_ict(prompt_messages, conversation_id)

                if normalized_mode == "agent":
                    messages = list(prompt_messages)
                    # 一次请求一个预算对象：首轮流式与所有工具轮（含中断重续与
                    # _MAX_SEAL_ROUNDS 收尾循环）共享计数，"整轮"语义才成立
                    budget = AgentBudget.from_settings()
                    first: dict = {}
                    for ev in self._stream_first_round(messages, first, gate):
                        yield ev
                    # 流式块通常没有 usage，只计调用次数
                    budget.model_calls += 1
                    streamed_text = first.get("streamed", "")
                    interrupted = first.get("interrupted", False)
                    merged = first.get("merged")

                    if interrupted:
                        # 已展示的片段保留并标记中断；后续 delta 属于新的回答气泡
                        fragment_id = ""
                        if streamed_text:
                            fragment_id = self.conversation_store_service.append_assistant(
                                conversation_id,
                                streamed_text,
                                None,
                                {"kind": "interrupted"},
                            )["assistant_message_id"]
                        yield {
                            "event": "answer_interrupted",
                            "data": {
                                "message_id": fragment_id,
                                "reason": "steering",
                            },
                        }
                        for ev in self._apply_steering(messages, gate):
                            yield ev

                    tool_result: dict = {}
                    first_calls = None
                    if not interrupted and merged is not None and merged.tool_calls:
                        first_calls = list(merged.tool_calls)
                        messages.append(AIMessage(content=merged.content or "", tool_calls=first_calls))
                    need_model = interrupted or bool(first_calls)
                    if need_model:
                        # 透传工具进度事件：agent 模式的长工具链对用户可见
                        for ev in self._run_tool_rounds(
                            messages, tool_result, effective_query, gate,
                            initial_tool_calls=first_calls, budget=budget,
                            called_tools=called_tools,
                        ):
                            yield ev
                        final_answer = tool_result.get("answer", "")
                        files = tool_result.get("files", [])
                        tool_warnings = tool_result.get("warnings", [])
                        # 中断过就不能退回 streamed_text：那段已经作为"已中断片段"落库了
                        answer = final_answer if interrupted else (final_answer or streamed_text)
                        if final_answer:
                            yield {"event": "delta", "data": {"text": final_answer}}
                    else:
                        answer = streamed_text

                    # 收尾竞态：最后一次检查点之后进来的指令要么在这里被消费，
                    # 要么明确回到调用方。不收尾就发 done，等于把指令丢在 running 里
                    seal_rounds = 0
                    seal_status = ""
                    while run_service is not None:
                        try:
                            candidate = self._guard_fake_artifact_claim(
                                answer or self._fallback_answer(tool_warnings), files
                            )
                            with span("db.save"):
                                sealed = run_service.finish_run(
                                    run_id, answer=candidate, mode=normalized_mode,
                                    assistant_meta={"files": files} if files else None,
                                )
                        except AgentRunNotFound:
                            # 会话在生成期间被删了，任务行跟着消失：这一轮结果已无归属
                            seal_status = "failed"
                            completed = True
                            break
                        if sealed["status"] != "running":
                            seal_status = sealed["status"]
                            answer = candidate
                            completed = True
                            break
                        seal_rounds += 1
                        if seal_rounds > self._MAX_SEAL_ROUNDS:
                            seal_status = "failed"
                            run_service.abandon_run(run_id, "单轮追加指令过多")
                            tool_warnings.append("运行中追加的指令超出本轮处理上限，未处理的指令已标记失败")
                            completed = True
                            break
                        for ev in self._apply_steering(messages, gate, sealed["pending"]):
                            yield ev
                        if answer:
                            # 旧回答已经被用户看到，不能直接覆盖；转成新的中断片段
                            self.conversation_store_service.append_assistant(
                                conversation_id, answer, None, {"kind": "interrupted"}
                            )
                            yield {
                                "event": "answer_interrupted",
                                "data": {"reason": "steering"},
                            }
                        tool_result.clear()
                        for ev in self._run_tool_rounds(
                            messages, tool_result, effective_query, gate,
                            budget=budget, called_tools=called_tools,
                        ):
                            yield ev
                        next_answer = tool_result.get("answer", "")
                        files = tool_result.get("files", files)
                        tool_warnings.extend(tool_result.get("warnings", []))
                        if next_answer:
                            answer = next_answer
                            yield {"event": "delta", "data": {"text": next_answer}}
                else:
                    with span("answer"):
                        answer = self._get_qa_llm().invoke(prompt_messages).content
                    if answer:
                        yield {"event": "delta", "data": {"text": answer}}

            if not completed:
                answer = self._guard_fake_artifact_claim(
                    answer or self._fallback_answer(tool_warnings), files
                )
                with span("db.save"):
                    if run_service is None:
                        self.conversation_store_service.append_assistant(
                            conversation_id, answer, normalized_mode,
                            {"files": files} if files else None,
                        )
                    else:
                        # 多模态没有工具轮，不能消费追加指令。
                        sealed = run_service.finish_run(
                            run_id, discard_pending=True, answer=answer, mode=normalized_mode,
                            assistant_meta={"files": files} if files else None,
                        )
                        seal_status = sealed["status"]
                        completed = True
                        if sealed.get("discarded"):
                            tool_warnings.append("多模态请求无法中途应用追加指令，已标记失败")

            # 用户点了"停止生成"（run 已被 abandon）：这一轮的结果没有接收方，
            # 落库只会在历史里留一条他从没看过的回答。工具已经写出的文件保留——
            # 回滚副作用不是这一层能保证的事，不能假装撤销了。
            if seal_status == "failed":
                # 通常这条事件没人收（点停止时浏览器已经断开）；但如果是另一个
                # 标签页或运维放弃的任务，本端还在等，必须给一句明确交代
                yield {"event": "error", "data": {"message": "这一轮已被停止，回答没有保存到历史"}}
                return

            with span("db.detail"):
                detail = self.conversation_store_service.get_conversation_detail(
                    conversation_id, owner_key=current_owner_key()
                )

            used_training_tool = bool(called_tools & self._TRAINING_TOOLS)
            # done 先发：验证还要跑一次 LLM（实测 3~8 秒），不能让它挡在回答前面
            # 有文件产物或触发训练工具时不发无关 sources
            if source_docs and not files and not used_training_tool:
                yield {"event": "sources", "data": {"sources": source_docs}}
            if files:
                yield {"event": "files", "data": {"files": files}}
            done_data = {
                # 引用标注依赖完整回答，随 verification 事件补发
                "answer": answer,
                "original_answer": answer,
                "conversation": detail,
                "files": files,
            }
            if tool_warnings:
                # 工具链异常结束（轮次耗尽/工具失败）不是正常完成的回答，必须让前端知道
                done_data["degraded"] = True
                done_data["warnings"] = tool_warnings
            yield {"event": "done", "data": done_data}

            # 产出文件或触发训练工具的那一轮不做上下文校验
            if context and normalized_mode != "memory" and not files and not used_training_tool:
                try:
                    with span("verify"):
                        verify_report = self.context_verification_service.generate_verification_report(
                            answer, context, source_docs
                        )
                    yield {
                        "event": "verification",
                        "data": {
                            "verification": verify_report["verification"],
                            "cited_answer": verify_report["cited_answer"],
                        },
                    }
                except Exception as exc:
                    logger.warning("上下文验证异常，跳过: %s", exc)
        finally:
            if run_service is not None and not completed and managed_lifecycle is None:
                # 断线/异常收尾：任务不能留在 running——同一会话只允许一个 running 任务，
                # 残留一条会让这个会话再也开不了新任务。未消费的指令一并标 failed，
                # 前端据此如实显示"没处理"，而不是永远转圈。
                try:
                    run_service.abandon_run(run_id, "客户端断线或服务端异常")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("任务收尾失败 run=%s: %s", run_id, exc)

    @classmethod
    def _guard_fake_artifact_claim(cls, answer: str, files: list[dict]) -> str:
        """模型声称产出了文件、但实际没有任何产物时，把真实情况补在末尾。

        不去"纠正模型"（不可靠），只保证用户不会被引导去点一个不存在的链接。
        2026-10-22 实测：模型跳过工具直接回「简历已生成并落盘」，
        追问后才承认没调工具，用户拿到的只有一段文字。
        """
        if files or not answer:
            return answer
        if not cls._FILE_CLAIM_PATTERN.search(answer):
            return answer
        return (
            answer
            + "\n\n---\n\n"
            "【注意】本轮实际上**没有生成任何可下载的文件**：上面提到的文件并没有落盘，"
            "链接点开会是 404。请重新发送一次；如果仍然不出文件，"
            "就把要写的内容（学校、项目、联系方式）一次性说明清楚，我再重新生成。"
        )

    @staticmethod
    def _fallback_answer(warnings: list[str]) -> str:
        """回答为空时的兜底文案：说清发生了什么 + 下一步做什么。

        原来无论哪种情况都返回「抱歉，我暂时无法生成回答。」，把
        「模型返回空」「工具轮次耗尽」「工具执行失败」折叠成同一句，
        用户既不知道原因，也不知道该重试、该拆小需求，还是该换模型。
        2026-10-22 线上就有 HR 卡在这里。
        """
        if warnings:
            return (
                "这次没能给出完整回答：工具链没跑完（轮次用尽或工具执行失败）。\n\n"
                "已经执行的操作没有丢失。建议把要求拆小一点再试——"
                "比如先只生成简历里的「项目经历」或「技能」一个板块，而不是整份简历；"
                "内容越大，模型一次生成不完的概率越高。"
            )
        return (
            "这次模型没有返回内容，通常是瞬时故障。\n\n"
            "直接重试一次即可。如果连续失败，可以换一个模型，"
            "或把要求写得更具体（岗位、年限、要突出的项目），"
            "需求越模糊，模型越容易在生成途中空转。"
        )

    def _finalize_without_tools(self, query: str, tool_outputs: list[tuple[str, str]]) -> str:
        """工具轮次用尽后的收尾：不再给工具，让模型基于已有工具结果直接作答。

        没有这一步时，轮次耗尽只能返回最后一段中间文本或空串（用户看到
        "抱歉，我暂时无法生成回答"），前面几次工具调用的成本全部作废。
        这里用不带工具的客户端，避免它继续调工具又把轮次走完一遍。
        调用失败返回空串，由调用方维持原有的降级行为。
        预算耗尽后也允许这一次收尾调用（它本身只受 LLM 超时约束），
        因此整轮耗时上界 ≈ deadline + 一次 LLM 调用超时。
        """
        parts = []
        for name, content in tool_outputs:
            text = (content or "").strip()
            if not text:
                continue
            if len(text) > self._TOOL_RESULT_PREVIEW_CHARS:
                text = text[: self._TOOL_RESULT_PREVIEW_CHARS] + "…（已截断）"
            parts.append(f"【{name}】\n{text}")
        if not parts:
            return ""
        prompt = (
            "你是求职助手。本轮的工具调用次数已经用完，现在不能再调用任何工具。\n"
            "请只依据下面已经拿到的工具结果直接回答用户的问题；"
            "如果这些结果不足以回答，就说清楚缺少什么信息，不要编造。\n\n"
            f"用户问题：{query}\n\n"
            "已拿到的工具结果：\n\n" + "\n\n".join(parts)
        )
        try:
            with span("agent.finalize"):
                return (self._get_qa_llm().invoke(prompt).content or "").strip()
        except Exception as exc:
            logger.warning("工具轮次用尽后的收尾调用失败: %s", exc)
            return ""

    def _stream_first_round(self, messages: list, result: dict, gate=None):
        """Agent 首轮流式生成。

        `result` 键：`streamed`（已下发文本）、`merged`（聚合块，中断时为 None）、
        `interrupted`（是否被追加指令打断）。

        中断时 `merged` 必须整体作废：它可能是"半截 tool_calls"，
        参数 JSON 只写了一半，塞回上下文会让下一轮参数校验直接失败，
        或者执行一个参数残缺的工具。
        """
        streamed = ""
        merged = None
        interrupted = False
        # 生成器不能把 span 跨 yield 持有（每次迭代可能在不同 context 里），
        # 流式的首轮模型调用改为手动计时后登记
        round_started = time.perf_counter()
        try:
            for chunk in self._get_agent_llm().stream(messages):
                if gate is not None:
                    for ev in gate.poll():
                        yield ev
                    if gate.pending:
                        # 停在下一个可检查的位置：这个 chunk 直接丢弃，不进 streamed
                        interrupted = True
                        break
                merged = chunk if merged is None else merged + chunk
                # 思考内容逐字下发。qwen3 系默认开思考，思考期间 content 为空，
                # 线上实测首字要等 81 秒——这段不推，用户只能盯着空白气泡。
                # 只做展示：不进 streamed，不落库，见 API 层的 thinking_delta。
                reasoning = (chunk.additional_kwargs or {}).get("reasoning_content")
                if reasoning:
                    yield {"event": "thinking_delta", "data": {"text": reasoning}}
                if chunk.content:
                    streamed += chunk.content
                    yield {"event": "delta", "data": {"text": chunk.content}}
        except Exception as exc:
            logger.warning("流式生成异常: %s", exc)
            # 旧代码只写日志，前端收不到 error 事件，界面会静默显示残缺回答
            yield {"event": "error", "data": {"message": "生成过程中断，已保留已生成的部分内容"}}
        record_span("agent.round", (time.perf_counter() - round_started) * 1000, round=1, streamed=True)
        result.update(
            streamed=streamed,
            merged=None if interrupted else merged,
            interrupted=interrupted,
        )

    def _apply_steering(self, messages: list, gate, pending: list[dict] | None = None):
        """把追加指令加进模型上下文，并标记已应用。

        **调用前必须保证 `messages` 里每个 tool_call 都有对应的 ToolMessage**：
        供应商对消息序列的校验就在这一步，缺一条整轮直接报错，用户看到的是
        "回答突然消失"。所以工具循环里一律先补齐"未执行"结果再调这里。
        """
        items = pending if pending is not None else gate.pending
        if not items:
            return
        for item in items:
            messages.append(HumanMessage(content=item["content"]))
        # 先标已应用再重新调用模型：模型调用失败时不影响"用户这句话收到了"这个事实，
        # 否则同一句话会被下一次检查点重复应用
        gate.service.mark_applied(gate.run_id, [item["id"] for item in items])
        gate.consumed()
        for item in items:
            yield {
                "event": "steering_applied",
                "data": {
                    "id": item["id"],
                    "client_message_id": item.get("client_message_id", ""),
                    "message_id": item.get("message_id", ""),
                },
            }

    def _run_tool_rounds(
        self, messages: list, result: dict, query: str = "", gate=None, initial_tool_calls=None,
        budget: AgentBudget | None = None,
        called_tools: set[str] | None = None,
    ):
        """首轮流式命中工具调用后，继续执行工具轮。

        改为生成器：每个工具执行前产出 tool_status 事件（SSE 透传给前端，
        让 agent 模式的长工具链可见，不再对着空气泡干等）；最终回答与
        文件产物写入 result 字典。

        result 键：answer / files / warnings / exhausted（轮次是否用尽）。

        `initial_tool_calls` 是首轮流式已经产出的那批工具调用。**必须先执行它们**，
        不能直接再调一次模型：assistant(tool_calls) 后面缺配对的工具结果，
        消息序列非法，而且白白多花一次模型调用（实测 60~100 秒）。

        `gate` 非空时在三个位置插检查点：模型调用前、每个工具启动前、工具返回后。
        发现追加指令后，**当前及之后尚未启动的工具一律不执行**，但必须给每个
        `tool_call` 补一条"未执行"的 ToolMessage，否则消息序列不完整，下一轮直接失败。
        已经启动的工具不强杀——同步调用没有安全的终止手段，等它返回并如实保留结果。

        `budget`：调用方创建并在同一次请求内共享的预算对象（chat_stream 的收尾轮
        会重开本循环，必须与首次调用共用计数）。None 时按 Settings 现场创建。
        """
        budget = budget or AgentBudget.from_settings()
        files: list[dict] = []
        warnings: list[str] = []
        tool_outputs: list[tuple[str, str]] = []
        last_text = ""
        step = 0
        budget_reason = ""
        over_cap_warned = False
        queued: list[dict] = list(initial_tool_calls or [])

        for round_no in range(self._MAX_TOOL_ROUNDS):
            if queued:
                tool_calls, queued = queued, []
            else:
                # 模型调用前先查预算：耗尽就不再发 thinking 事件，直接收尾。
                # 此时 messages 末尾一定是配对完整的 ToolMessage，可以安全收尾。
                budget_reason = budget.check_before_model()
                if budget_reason:
                    break
                # 工具轮是非流式 invoke：模型要吐完整工具参数（简历 HTML 十几 KB）才返回，
                # 实测静默 60~100 秒，期间下游一条事件都发不出来，界面看起来就是卡死。
                # 先发一条 thinking 让前端至少能显示"第几轮、已等多久"。
                yield {
                    "event": "thinking",
                    "data": {"round": round_no + 1, "max_rounds": self._MAX_TOOL_ROUNDS},
                }
                if gate is not None:
                    # 这几十秒里用户很可能已经追加了指令，调用前必须查一次（不节流）
                    for ev in gate.poll(force=True):
                        yield ev
                    if gate.pending:
                        # 上一轮的工具结果都补齐了，这里可以直接插用户消息再续一轮
                        for ev in self._apply_steering(messages, gate):
                            yield ev
                with span("agent.round", round=round_no + 1):
                    response = self._get_agent_llm().invoke(messages)
                budget.note_model_call(response)
                messages.append(response)
                tool_calls = response.tool_calls or []
                if not tool_calls:
                    result.update(
                        answer=response.content or last_text,
                        files=files,
                        warnings=warnings,
                        exhausted=False,
                    )
                    return

                if response.content:
                    last_text = response.content

            stopped = False
            for index, tool_call in enumerate(tool_calls):
                name = tool_call.get("name") or ""
                if gate is not None:
                    for ev in gate.poll(force=True):
                        yield ev
                    if gate.pending:
                        for skipped in tool_calls[index:]:
                            messages.append(
                                ToolMessage(
                                    tool_call_id=skipped.get("id"),
                                    content="未执行：用户追加了新指令，本轮剩余工具已取消。",
                                )
                            )
                        warnings.append(f"因用户追加指令，取消 {len(tool_calls) - index} 个未启动的工具")
                        for ev in self._apply_steering(messages, gate):
                            yield ev
                        stopped = True
                        break
                # 单轮工具条数上限：本条及之后全部补"未执行"。每个 tool_call 都必须有
                # 配对的 ToolMessage，否则下一次调模型会因消息序列非法而直接失败
                max_per_round = budget.max_tool_calls_per_round
                if max_per_round > 0 and index >= max_per_round:
                    for skipped in tool_calls[index:]:
                        messages.append(
                            ToolMessage(
                                tool_call_id=skipped.get("id"),
                                content="未执行：超过单轮工具数上限。",
                            )
                        )
                    if not over_cap_warned:
                        warnings.append(
                            f"单轮工具调用数超过上限 {max_per_round}，"
                            f"取消 {len(tool_calls) - index} 个未执行的工具"
                        )
                        over_cap_warned = True
                    break
                # 总预算（整轮时限 / 工具总数）检查：命中就把剩余 tool_call 补齐
                # "未执行"结果，跳出两层循环走降级收尾（用标志位，不用异常）
                budget_reason = budget.check_before_tool()
                if budget_reason:
                    for skipped in tool_calls[index:]:
                        messages.append(
                            ToolMessage(
                                tool_call_id=skipped.get("id"),
                                content=f"未执行：预算已耗尽（{budget_reason}）。",
                            )
                        )
                    break
                budget.note_tool_call()
                step += 1
                yield {
                    "event": "tool_status",
                    "data": {"name": name, "step": step, "round": round_no + 1, "max_rounds": self._MAX_TOOL_ROUNDS},
                }
                content, failed = self._execute_tool_call(tool_call, budget)
                if called_tools is not None and name:
                    called_tools.add(name)
                if failed:
                    warnings.append(f"工具 {name} 执行失败")
                tool_outputs.append((name, content))
                for artifact in self._collect_artifacts(content):
                    if artifact.get("url") and all(a.get("url") != artifact["url"] for a in files):
                        files.append(artifact)
                # 回灌前截断：tool_outputs（收尾用）与 artifact 解析都保持原始内容
                messages.append(
                    ToolMessage(tool_call_id=tool_call.get("id"), content=_clip_tool_result(content))
                )

            if budget_reason:
                # 预算耗尽：跳出轮次循环，走下方"预算耗尽降级"
                break
            if stopped:
                # 续下一轮：这时 messages 末尾是刚插入的用户指令，模型据此重新规划
                continue

        # 预算耗尽后的降级：复用不带工具的收尾调用，让模型基于已执行的工具结果作答；
        # 文案与"轮次用尽"区分，说清是哪项预算耗尽。
        if budget_reason:
            finalized = self._finalize_without_tools(query, tool_outputs)
            if finalized:
                warnings.append(f"工具调用预算已耗尽（{budget_reason}），回答由已执行工具的结果汇总生成")
                result.update(answer=finalized, files=files, warnings=warnings, exhausted=True)
                return
            # 收尾调用也失败：与轮次用尽的降级一致，返回已收集到的最后一段中间文本
            if last_text:
                warnings.append(f"工具调用预算已耗尽（{budget_reason}），返回的是中间内容而非最终回答")
            else:
                warnings.append(f"工具调用预算已耗尽（{budget_reason}），未能生成最终回答")
            result.update(answer=last_text, files=files, warnings=warnings, exhausted=True)
            return

        # 轮次用尽：先做一次不带工具的收尾调用，让模型基于已执行完的工具结果作答。
        # 没有这一步时用户只会看到"抱歉，我暂时无法生成回答"，前几轮工具的成本全部作废。
        finalized = self._finalize_without_tools(query, tool_outputs)
        if finalized:
            warnings.append("工具调用已达轮次上限，回答由已执行工具的结果汇总生成")
            result.update(answer=finalized, files=files, warnings=warnings, exhausted=True)
            return

        # 收尾调用也失败：不要返回空串让用户看到"AI 什么都没说"，给出已收集到的最后一段文本，
        # 但必须让前端知道这不是正常完成的回答
        if last_text:
            warnings.append("工具调用已达轮次上限，返回的是中间内容而非最终回答")
        else:
            warnings.append("工具调用已达轮次上限，未能生成最终回答")
        result.update(answer=last_text, files=files, warnings=warnings, exhausted=True)

    def _execute_tool_call(self, tool_call: dict, budget: AgentBudget | None = None) -> tuple[str, bool]:
        return execute_tool(self.tool_dic, tool_call, budget)

    def _ensure_initialized(self):
        """初始化与模型无关的部分：vl 客户端、工具、提示词。

        qa/agent 客户端不再在此固化——模型随请求走，见 _get_qa_llm/_get_agent_llm。
        """
        with self._client_lock:
            if self.vl_llm is not None:
                return

            vl_llm = build_chat_llm(
                model=settings.multimodal_model,
                temperature=0.7,
            )
            self.tools = [WebSearchTool(), WordDocumentTool(), HtmlDocumentTool(), JdParserTool(), ResumeScoreTool(), ProjectRewriteTool(), MockInterviewTool(), SkillTool(), ResumeGenerateTool(), RccTrainingTool(), IctTrainingTool()]
            self.tool_dic = {tool.name: tool for tool in self.tools}

            self.qa_prompt = ChatPromptTemplate.from_messages([
                ("system", "你是一个专业的问答助手。你将收到聊天历史、会话文档上下文和用户问题。请优先基于当前会话文档回答；如果上下文为空或不足，可以明确说明并结合通用知识补充。"),
                MessagesPlaceholder("history"),
                ("human", "相关文档内容：{context}\n\n用户问题：{query}"),
            ])

            self.agent_prompt = ChatPromptTemplate.from_messages([
                ("system", build_agent_system_prompt()),
                MessagesPlaceholder("history"),
                ("human", "相关的文档内容：{context}\n\n用户的问题：{query}"),
            ])
            self.multimodal_system_prompt = (
                "你是一个专业的多模态问答助手。你将获得当前会话的聊天历史、相关文档上下文、"
                "以及用户上传的图片和问题。请优先结合图片与当前会话文档回答；如果文档上下文不足，"
                "请明确说明后再给出基于图片本身的判断。"
            )
            self.vl_llm = vl_llm

    @classmethod
    def _collect_artifact(cls, content: Any) -> dict | None:
        """从工具结果里抽取 html_document_tool 返回的 artifact（非 JSON 或没有 artifact 则忽略）。"""
        if not isinstance(content, str) or "artifact" not in content:
            return None
        try:
            payload = json.loads(content)
        except (ValueError, TypeError):
            return None
        artifact = payload.get("artifact") if isinstance(payload, dict) else None
        if not isinstance(artifact, dict):
            return None
        return {
            "name": artifact.get("name", ""),
            "url": artifact.get("url", ""),
            "size": artifact.get("size", 0),
            "format": artifact.get("format", "html"),
        }

    @classmethod
    def _collect_artifacts(cls, content: Any) -> list[dict]:
        """汇总工具本轮可交付的下载文件：html_document_tool 单产物 + RCC / ICT 公开产物。

        - RCC 工具返回顶层 `round_id` + 已核实在磁盘存在的 `artifacts` 文件名列表，
          经 `/api/v1/training/rcc/rounds/{round_id}/artifacts/{name}` 下载。
        - ICT `submit` 返回 `ok: true` 且 `archive: {status: "success", round_id, artifacts}`，
          只接受白名单文件名且 URL 与服务端规范路径完全一致的产物。
        """
        items: list[dict] = []
        seen_urls: set[str] = set()
        single = cls._collect_artifact(content)
        if single:
            items.append(single)
            if single.get("url"):
                seen_urls.add(single["url"])
        if not (isinstance(content, str) and '"artifacts"' in content and '"round_id"' in content):
            return items
        try:
            payload = json.loads(content)
        except (ValueError, TypeError):
            return items
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return items

        # 1) RCC 公开产物
        if (
            isinstance(payload.get("round_id"), str)
            and re.fullmatch(r"rcc_[A-Za-z0-9_-]{1,60}", payload["round_id"])
            and isinstance(payload.get("artifacts"), list)
        ):
            allowed = set(rcc_training_service.ALL_ARTIFACT_NAMES)
            round_id = payload["round_id"]
            for name in payload["artifacts"]:
                if not isinstance(name, str) or name not in allowed:
                    continue
                url = f"/api/v1/training/rcc/rounds/{round_id}/artifacts/{name}"
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                ext = name.rsplit(".", 1)[-1] if "." in name else "md"
                items.append({
                    "name": name,
                    "url": url,
                    "size": 0,
                    "format": ext,
                })

        # 2) ICT 归档产物（submit 在顶层 archive；status/resume 在 round.archive；延迟导入避免循环依赖）
        archive = payload.get("archive")
        if not isinstance(archive, dict) and isinstance(payload.get("round"), dict):
            archive = payload["round"].get("archive")
        if isinstance(archive, dict) and archive.get("status") == "success":
            from app.services.ict_training_service import (
                ARTIFACT_NAMES as ICT_ARTIFACT_NAMES,
                ARTIFACT_URL_PREFIX as ICT_ARTIFACT_URL_PREFIX,
                ROUND_ID_PATTERN as ICT_ROUND_ID_PATTERN,
            )

            ict_round_id = archive.get("round_id")
            ict_artifacts = archive.get("artifacts")
            if (
                isinstance(ict_round_id, str)
                and ICT_ROUND_ID_PATTERN.fullmatch(ict_round_id)
                and isinstance(ict_artifacts, list)
            ):
                allowed_ict = set(ICT_ARTIFACT_NAMES)
                for entry in ict_artifacts:
                    if not isinstance(entry, dict):
                        continue
                    name = entry.get("name")
                    if not isinstance(name, str) or name not in allowed_ict:
                        continue
                    expected_url = f"{ICT_ARTIFACT_URL_PREFIX}/{ict_round_id}/artifacts/{name}"
                    if entry.get("url") != expected_url or expected_url in seen_urls:
                        continue
                    seen_urls.add(expected_url)
                    ext = name.rsplit(".", 1)[-1] if "." in name else ""
                    items.append({
                        "name": name,
                        "url": expected_url,
                        "size": 0,
                        "format": ext,
                    })
        return items

    def _invoke_agent(
        self,
        messages: list,
        query: str = "",
        budget: AgentBudget | None = None,
        called_tools: set[str] | None = None,
    ) -> tuple[str, list[dict], list[str]]:
        """执行工具轮直到拿到最终回答，同时回收本轮落盘的文件产物与告警。

        预算检查点与 `_run_tool_rounds` 语义一致（两份循环不合并，但行为必须对齐）：
        模型调用前查 check_before_model、返回后 note_model_call；工具执行前查
        单轮上限与 check_before_tool。`budget` None 时按 Settings 现场创建。
        """
        budget = budget or AgentBudget.from_settings()
        files: list[dict] = []
        warnings: list[str] = []
        tool_outputs: list[tuple[str, str]] = []
        # 最近一次带文本的中间回复：轮次/预算耗尽且收尾失败时返回它，
        # 而不是恒为空的死变量（旧代码的 chain_output 只在 return 前赋值，分支不可达）
        last_text = ""
        budget_reason = ""
        for round_no in range(self._MAX_TOOL_ROUNDS):
            # 模型调用前查预算：此时 messages 末尾是配对完整的 ToolMessage，可安全收尾
            budget_reason = budget.check_before_model()
            if budget_reason:
                break
            with span("agent.round", round=round_no + 1):
                response = self._get_agent_llm().invoke(messages)
            budget.note_model_call(response)
            messages.append(response)
            tool_calls = response.tool_calls or []
            if not tool_calls:
                return response.content, files, warnings
            if response.content:
                last_text = response.content

            over_cap_warned = False
            for index, tool_call in enumerate(tool_calls):
                # 单轮工具条数上限：本条及之后全部补"未执行"，保证每个 tool_call
                # 都有配对的 ToolMessage（消息序列非法会让下一次调模型直接失败）
                max_per_round = budget.max_tool_calls_per_round
                if max_per_round > 0 and index >= max_per_round:
                    for skipped in tool_calls[index:]:
                        messages.append(
                            ToolMessage(
                                tool_call_id=skipped.get("id"),
                                content="未执行：超过单轮工具数上限。",
                            )
                        )
                    if not over_cap_warned:
                        warnings.append(
                            f"单轮工具调用数超过上限 {max_per_round}，"
                            f"取消 {len(tool_calls) - index} 个未执行的工具"
                        )
                        over_cap_warned = True
                    break
                budget_reason = budget.check_before_tool()
                if budget_reason:
                    for skipped in tool_calls[index:]:
                        messages.append(
                            ToolMessage(
                                tool_call_id=skipped.get("id"),
                                content=f"未执行：预算已耗尽（{budget_reason}）。",
                            )
                        )
                    break
                budget.note_tool_call()
                content, failed = self._execute_tool_call(tool_call, budget)
                if called_tools is not None and tool_call.get("name"):
                    called_tools.add(tool_call.get("name"))
                if failed:
                    warnings.append(f"工具 {tool_call.get('name')} 执行失败")
                tool_outputs.append((tool_call.get("name") or "", content))
                for artifact in self._collect_artifacts(content):
                    if artifact.get("url") and all(a.get("url") != artifact["url"] for a in files):
                        files.append(artifact)
                # 回灌前截断：tool_outputs（收尾用）与 artifact 解析都保持原始内容
                messages.append(
                    ToolMessage(tool_call_id=tool_call.get("id"), content=_clip_tool_result(content))
                )
            if budget_reason:
                break

        # 预算耗尽后的降级：复用不带工具的收尾调用；文案与"轮次用尽"区分
        if budget_reason:
            finalized = self._finalize_without_tools(query, tool_outputs)
            if finalized:
                warnings.append(f"工具调用预算已耗尽（{budget_reason}），回答由已执行工具的结果汇总生成")
                return finalized, files, warnings
            warnings.append(
                f"工具调用预算已耗尽（{budget_reason}），返回的是中间内容而非最终回答"
                if last_text
                else f"工具调用预算已耗尽（{budget_reason}），未能生成最终回答"
            )
            return last_text, files, warnings

        # 轮次用尽：与流式路径一致，先做一次不带工具的收尾调用，避免交白卷
        finalized = self._finalize_without_tools(query, tool_outputs)
        if finalized:
            warnings.append("工具调用已达轮次上限，回答由已执行工具的结果汇总生成")
            return finalized, files, warnings

        warnings.append(
            "工具调用已达轮次上限，返回的是中间内容而非最终回答"
            if last_text
            else "工具调用已达轮次上限，未能生成最终回答"
        )
        return last_text, files, warnings

    def _invoke_multimodal(self, history: list[dict], context: str, query: str, image_urls: list[str]) -> str:
        compatible = is_compatible_chat_llm(self.vl_llm)
        image_paths = [self._resolve_image_path(image_url) for image_url in image_urls]
        content_parts = build_multimodal_content_parts(
            image_paths,
            f"相关文档内容：{context}\n\n用户问题：{query}",
            compatible_mode=compatible,
        )

        system_content = (
            self.multimodal_system_prompt
            if compatible
            else [{"text": self.multimodal_system_prompt}]
        )
        messages = [SystemMessage(content=system_content)]
        messages.extend(self._build_multimodal_history(history, compatible_mode=compatible))
        messages.append(HumanMessage(content=content_parts))
        response = self.vl_llm.invoke(messages)
        return self._extract_multimodal_text(response.content)

    def _resolve_image_path(self, image_url: str) -> str:
        conversation_id, filename = self._parse_image_url(image_url)
        # 历史消息里的 Markdown 也必须受当前会话约束。
        if current_conversation_id() and current_conversation_id() != conversation_id:
            raise ValueError("图片不存在")
        image_dir = ResourceUtils.get_resource_path(os.path.join("uploads", "images", conversation_id))
        image_path = os.path.join(image_dir, filename)
        if not os.path.isfile(image_path):
            raise ValueError(f"图片文件不存在: {image_url}")
        return image_path

    @classmethod
    def _parse_image_url(cls, image_url: str) -> tuple[str, str]:
        parts = image_url.strip("/").split("/")
        if len(parts) != 4 or parts[0] != "conversation" or parts[1] != "image":
            raise ValueError("非法图片地址")
        conversation_id, filename = parts[2], parts[3]
        if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", conversation_id) is None:
            raise ValueError("非法图片地址")
        if filename in {".", ".."} or re.fullmatch(r"[A-Za-z0-9_.-]+", filename) is None:
            raise ValueError("非法图片地址")
        return conversation_id, filename

    @classmethod
    def _compose_user_content(cls, query: str, image_urls: list[str]) -> str:
        lines = [f"![image]({image_url})" for image_url in image_urls]
        if query:
            lines.append(query)
        return "\n".join(lines)

    @classmethod
    def _extract_image_urls(cls, content: str) -> list[str]:
        return cls._IMAGE_MARKDOWN_PATTERN.findall(content or "")

    @classmethod
    def _strip_image_markdown(cls, content: str) -> str:
        return cls._IMAGE_MARKDOWN_PATTERN.sub("", content or "").strip()

    @classmethod
    def _extract_multimodal_text(cls, content: Any) -> str:
        """从多模态响应的 content 中提取纯文本。

        DashScope MultiModalConversation 返回的 assistant content 格式为：
            [{"text": "回答内容"}]
        需要把这种列表展开成纯字符串。
        """
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict):
                    parts.append(str(item.get("text", "") or ""))
                elif isinstance(item, str):
                    parts.append(item)
            return "".join(parts)
        return str(content)

    def _build_multimodal_history(self, history: list[dict], *, compatible_mode: bool = False) -> list:
        messages = []
        for item in history:
            role = item.get("role")
            content = item.get("content", "")
            if role == "user":
                image_urls = self._extract_image_urls(content)
                clean_text = self._strip_image_markdown(content)
                if image_urls:
                    resolved_paths = []
                    for image_url in image_urls:
                        try:
                            resolved_paths.append(self._resolve_image_path(image_url))
                        except Exception:
                            continue
                    parts = build_multimodal_content_parts(
                        resolved_paths,
                        clean_text or None,
                        compatible_mode=compatible_mode,
                    )
                    if parts:
                        messages.append(HumanMessage(content=parts))
                        continue
                    content = clean_text

            if role == "user":
                messages.append(HumanMessage(content=content))
            elif role == "assistant":
                messages.append(AIMessage(content=content))
            elif role == "system":
                messages.append(SystemMessage(content=content))
        return messages

    @staticmethod
    def _build_history(history: list[dict]) -> list:
        messages = []
        for item in history:
            role = item.get("role")
            content = ConversationChatService._strip_image_markdown(item.get("content", ""))
            if role == "user":
                messages.append(HumanMessage(content=content))
            elif role == "assistant":
                messages.append(AIMessage(content=content))
            elif role == "system":
                messages.append(SystemMessage(content=content))
        return messages
