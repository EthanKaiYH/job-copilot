"""求职档案服务：会话内简历素材 → 结构化事实档案（JSON）。

设计见 docs/2026-11-08-求职档案模块开发计划.md。三个关键取舍：

1. **档案是事实来源，简历是派生物。** 简历生成模块（resume_generation_service）
   已验证「结构化抽取 + 数字回查审计」路线，本服务复用同一套抽取与审计，
   把结果存为独立实体，供对话 / 评分 / 面试 / 简历生成统一读取，
   消除"每个消费方各自让 LLM 重新理解一遍原文"的理解偏差。

2. **抽取走小模型、不占请求模型作用域。** 档案提取是后台任务（上传后自动触发），
   ContextVar 的 request_model_scope 在端点返回后即复位，后台线程里读不到；
   且这类"给材料做归档判断"的任务用 llm_small_model（qwen3.7-flash）足够，
   成本只有主模型的 1/3~1/4。

3. **stale 是读时计算的动态事实。** 用户在对话里口述补充新经历后档案不会自动更新，
   读取时对比 collect_user_speech 字符数与提取时的基线（source_json.speech_chars），
   增长超过阈值就标记 stale。简历生成拒用 stale 档案（宁多抽一次，不用过期事实），
   对话链路仍可注入但必须向模型声明"以下档案可能缺少最近补充的信息"。
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime

from langchain_core.messages import HumanMessage, SystemMessage

from app.core.config import settings
from app.core.json_utils import parse_llm_json
from app.core.llm_factory import build_chat_llm
from app.repositories import DatabaseManager, CandidateProfileRepository
from app.repositories.candidate_profile_repository import CandidateProfile
from app.services.resume_generation_service import (
    audit_resume_data,
    build_skill_spec,
    normalize_resume_data,
)
from app.services.profile_direction_variant import (
    apply_variant,
    generate_variant,
    normalize_direction,
    profile_directions,
)
from app.services.conversation_store_service import ConversationStoreService

logger = logging.getLogger(__name__)

# 档案抽取的输出上限。紧凑 JSON 实测约 1000 token（1.4k 字简历），
# 6000 是给长简历（12k 字上限）留的余量；它不是限速手段，只是防失控输出的保险。
_PROFILE_EXTRACT_MAX_TOKENS = 6000

# 与简历生成模块口径一致：低于这个字数的口述材料只是闲聊，不构成档案素材
_MIN_SPEECH_CHARS = 50


def build_profile_system_prompt() -> str:
    """档案抽取的 system prompt：复用简历抽取规范，但按档案语义放宽。

    与简历渲染的三点差异：不要求一页 A4 的详略密度（档案允许多存）；
    missing 放宽到全部个人求职字段（联系方式/链接/期望城市等）；导语改为"归档"
    而不是"制作简历"。硬约束（身份字段逐字、出处必填、数字不得改写）原样保留。

    输出格式段是**耗时优化**，不是洁癖：抽取是纯 AI 直出，耗时与输出 token
    数成正比（qwen3.7-flash 实测约 155 token/s）。同一份 1.4k 字简历，
    缩进换行的 pretty JSON + 整句 source_span 要 1979 token / 12.7s，
    紧凑单行 + 10–20 字出处片段是 1003 token / 7.7s，事实与条目数不变
    （2026-11-08 线上实测，bench 见 docs/2026-11-08-档案抽取耗时分析.md）。
    """
    base = _resume_extract_prompt()
    return base + """

## 输出格式（优先于上文格式示例；本 JSON 只落库，不给人看排版）

- 直接输出**紧凑单行 JSON**：不要缩进、不要换行、不要空格对齐。缩进与换行
  会白白占掉近一半输出 token，而耗时与输出 token 数成正比。
- `source_span` 填 10–20 字、能在原文里**原样找到**的片段，不要整句照抄；
  确实找不到可原样匹配的片段时留空串——宁可空着，也不要编一句原文没有的话。
- 每条 bullet 控制在一行 40 字以内，只做摘取式改写：不加原文没有的修饰语、
  背景铺垫和总结句。

## 档案补充要求（本字段属于求职档案，不直接渲染简历）

- `missing` 除简历必需字段外，还收录：期望城市、期望薪资、可实习时长、
  到岗时间、公开链接（GitHub/作品集）、求职状态。素材里没有就列进 missing。
- bullet 不受"一页 A4 密度"约束：原文的条目要全部保留（不合并、不删条），
  但每条按上面的 40 字上限摘取，不扩写。
"""


def _resume_extract_prompt() -> str:
    """取简历抽取 prompt 的公共部分（去掉"渲染成 A4 简历"的导语）。"""
    from app.services.resume_generation_service import _EXTRACT_SYSTEM_PROMPT

    return _EXTRACT_SYSTEM_PROMPT


class CandidateProfileService:
    """会话内求职档案的提取、读取、补字段与 stale 判定。"""

    def __init__(self, conversation_store_service: ConversationStoreService | None = None):
        self.conversation_store_service = conversation_store_service

    def _store(self) -> ConversationStoreService:
        if self.conversation_store_service is None:
            self.conversation_store_service = ConversationStoreService()
        return self.conversation_store_service

    # ── 提取 ─────────────────────────────────────────────────────

    def extract_profile(self, conversation_id: str, direction: str = "") -> dict:
        """提取（或重新提取）档案并落库，返回档案 dict。

        Args:
            direction: 可选方向（python_backend/ai_agent/ai_fullstack）。
                提供时同一次提取顺带产出该方向变体（排序元数据，独立的小模型调用，
                失败不阻断档案本身——变体可以之后单独再生成）。

        Raises:
            ValueError: 会话内没有可用素材（无文档且口述不足），或抽取结果无法解析。
        """
        conversation_id = (conversation_id or "").strip()
        if not conversation_id:
            raise ValueError("conversation_id 不能为空")

        materials = collect_resume_materials(
            conversation_id, store_service=self._store(),
            min_speech_chars=_MIN_SPEECH_CHARS,
        )

        data, llm_seconds = self._extract(materials)
        warnings = audit_resume_data(data, materials["resume_text"])

        stages = {"extract": round(llm_seconds, 2)}
        direction = normalize_direction(direction)
        if direction:
            variant, variant_seconds = self._variant_for_data(data, direction)
            if variant is not None:
                data = {**data, "direction_variants": {direction: variant}}
                stages["variant"] = round(variant_seconds, 2)

        return self.save_profile(
            conversation_id=conversation_id,
            data=data,
            warnings=warnings,
            materials=materials,
            stages=stages,
        )

    def _extract(self, materials: dict) -> tuple[dict, float]:
        """一次小模型调用把素材抽成档案 JSON，返回 (data, 耗时秒)。

        刻意不走 request_model_scope / current_chat_model()：本服务主要在
        BackgroundTasks 线程里运行，请求作用域已复位；小模型也更便宜。
        关思考与简历抽取同一实测结论（结构化归档任务 15.8–19.7s → 3.67s）。
        """
        spec = build_skill_spec()
        system_prompt = build_profile_system_prompt()
        if spec:
            system_prompt += "\n\n## 简历制作规范（来自内置 make-resume 技能）\n" + spec

        user_parts = ["## 简历原文\n" + materials["resume_text"]]
        if materials.get("jd_brief"):
            user_parts.append(
                "## 目标 JD（只用于确定求职方向与详略顺序，不得写成候选人的经历）\n"
                + materials["jd_brief"]
            )
        user_parts.append("请输出结构化 JSON。")

        llm = build_chat_llm(
            model=settings.llm_small_model,
            temperature=0.2,
            enable_thinking=False,
            max_tokens=_PROFILE_EXTRACT_MAX_TOKENS,
        )
        started = datetime.now()
        response = llm.invoke([
            SystemMessage(content=system_prompt),
            HumanMessage(content="\n\n".join(user_parts)),
        ])
        elapsed = (datetime.now() - started).total_seconds()

        raw = response.content or ""
        logger.info("档案抽取原始输出前 500 字：%s", raw[:500])
        data = normalize_resume_data(parse_llm_json(raw, "档案抽取返回格式异常，无法解析为结构化数据"))
        return data, elapsed

    # ── 持久化与读取 ─────────────────────────────────────────────

    def save_profile(
        self,
        *,
        conversation_id: str,
        data: dict,
        warnings: list[str],
        materials: dict,
        stages: dict | None = None,
    ) -> dict:
        """落库一版档案，返回档案 dict（含 profile_id / version）。"""
        profile_id = f"cpf_{uuid.uuid4().hex[:16]}"
        now = datetime.now()
        session = DatabaseManager.get_session()
        try:
            with session.begin():
                # 写事务内取版本号，避免并发两次提取拿到同一版本
                version = CandidateProfileRepository.next_version(session, conversation_id)
                entity = CandidateProfileRepository.create(
                    session,
                    profile_id=profile_id,
                    conversation_id=conversation_id,
                    status="ready",
                    source_document_id=materials.get("document_id", "") or "",
                    data_json=json.dumps(data, ensure_ascii=False),
                    warnings_json=json.dumps(list(warnings), ensure_ascii=False),
                    missing_json=json.dumps(data.get("missing") or [], ensure_ascii=False),
                    source_json=json.dumps(self._source_fingerprint(materials), ensure_ascii=False),
                    stages_json=json.dumps(stages or {}, ensure_ascii=False),
                    model=settings.llm_small_model,
                    version=version,
                    created_at=now,
                    updated_at=now,
                )
                result = self._entity_to_dict(entity)
        finally:
            DatabaseManager.remove_session()
        return result

    def load_latest(self, conversation_id: str) -> dict | None:
        """会话内最新一版档案（含 stale 标记）；没有档案返回 None。

        stale 是读时计算：口述材料比提取基线增长超过
        settings.profile_stale_growth_chars 时标记。数据本身不动，
        前端据此提示"重新提取"。
        """
        conversation_id = (conversation_id or "").strip()
        if not conversation_id:
            return None
        session = DatabaseManager.get_session()
        try:
            entity = CandidateProfileRepository.get_latest_by_conversation_id(session, conversation_id)
            if entity is None:
                return None
            result = self._entity_to_dict(entity)
        finally:
            DatabaseManager.remove_session()

        if entity.status == "ready" and self._is_stale(entity, conversation_id):
            result["stale"] = True
            result["stale_reason"] = "对话里有新补充的经历，档案可能过期，建议重新提取"
        return result

    def list_profiles(self, conversation_id: str, limit: int = 50) -> list[dict]:
        """会话内的档案版本列表（不含正文）。"""
        conversation_id = (conversation_id or "").strip()
        if not conversation_id:
            return []
        session = DatabaseManager.get_session()
        try:
            rows = CandidateProfileRepository.list_by_conversation_id(session, conversation_id, limit)
            return [
                {
                    "profile_id": row.profile_id,
                    "version": row.version,
                    "status": row.status,
                    "source_document_id": row.source_document_id,
                    "warnings_count": len(self._loads(row.warnings_json, [])),
                    "missing_count": len(self._loads(row.missing_json, [])),
                    "model": row.model,
                    "created_at": row.created_at.isoformat(),
                }
                for row in rows
            ]
        finally:
            DatabaseManager.remove_session()

    # ── 方向变体 ─────────────────────────────────────────────────

    def _variant_for_data(self, data: dict, direction: str) -> tuple[dict | None, float]:
        """为档案数据生成方向变体；失败返回 (None, 0)——变体是增强件，不阻断提取。"""
        try:
            return generate_variant(data, direction, model=settings.llm_small_model)
        except ValueError:
            logger.warning("方向变体生成失败（%s），档案本身不受影响", direction, exc_info=True)
            return None, 0.0

    def generate_direction_variant(self, conversation_id: str, direction: str) -> dict:
        """为最新 ready 档案生成（或重生成）一个方向变体并落库。

        变体写入 data_json.direction_variants[direction]，**不新建版本行**——
        事实层没有变化，新建版本会让"版本数"失去含义。返回更新后的档案 dict。
        """
        direction = normalize_direction(direction)
        if not direction:
            raise ValueError(f"未知方向，可选：{'/'.join(profile_directions())}")

        session = DatabaseManager.get_session()
        try:
            with session.begin():
                entity = CandidateProfileRepository.get_latest_by_conversation_id(
                    session, conversation_id
                )
                if entity is None:
                    raise ValueError("当前会话还没有求职档案，请先上传简历")
                if entity.status != "ready":
                    raise ValueError("当前档案不可用，请重新提取")
                data = self._loads(entity.data_json, {})
                if not data:
                    raise ValueError("档案数据损坏，请重新提取")

                variant, elapsed = generate_variant(data, direction, model=settings.llm_small_model)
                raw_variants = data.get("direction_variants")
                variants = dict(raw_variants) if isinstance(raw_variants, dict) else {}
                variants[direction] = variant

                data = {**data, "direction_variants": variants}
                entity.data_json = json.dumps(data, ensure_ascii=False)
                entity.updated_at = datetime.now()

                stages = self._loads(entity.stages_json, {})
                stages[f"variant_{direction}"] = round(elapsed, 2)
                entity.stages_json = json.dumps(stages, ensure_ascii=False)

                result = self._entity_to_dict(entity)
        finally:
            DatabaseManager.remove_session()
        return result

    def get_direction_variant(self, conversation_id: str, direction: str) -> dict:
        """取指定方向的重排视图：档案事实层按变体重排后的数据。

        变体不存在时抛 ValueError（调用方决定是 400 提示还是自动生成）。
        返回 {"direction", "variant", "data"}——data 是重排后的**视图**，
        不落库、不改动档案本体。
        """
        direction = normalize_direction(direction)
        if not direction:
            raise ValueError(f"未知方向，可选：{'/'.join(profile_directions())}")

        profile = self.load_latest(conversation_id)
        if not profile or profile.get("status") != "ready":
            raise ValueError("当前会话还没有可用的求职档案")

        data = profile.get("data") or {}
        variants = data.get("direction_variants") if isinstance(data, dict) else None
        variant = (variants or {}).get(direction) if isinstance(variants, dict) else None
        if not variant:
            raise ValueError(f"档案还没有 {direction} 方向的变体，请先生成")

        return {
            "direction": direction,
            "variant": variant,
            "data": apply_variant(data, variant),
        }

    def confirm_missing(self, conversation_id: str, fields: dict) -> dict:
        """把用户补充的字段写进最新档案（basis=user 语义），0 次 LLM。

        返回 (applied, ignored)：认不出的键不猜，原样回给前端提示。
        字段落点与简历生成的 extra_fields 同一套映射（apply_extra_fields），
        档案结构与简历 ResumeData 同构，可直接复用。
        """
        from app.services.resume_generation_service import apply_extra_fields

        conversation_id = (conversation_id or "").strip()
        if not conversation_id:
            raise ValueError("conversation_id 不能为空")

        session = DatabaseManager.get_session()
        try:
            with session.begin():
                entity = CandidateProfileRepository.get_latest_by_conversation_id(
                    session, conversation_id
                )
                if entity is None:
                    raise ValueError("当前会话还没有求职档案，请先上传简历")
                if entity.status != "ready":
                    raise ValueError("当前档案不可用，请重新提取")

                data = self._loads(entity.data_json, {})
                if not data:
                    raise ValueError("档案数据损坏，请重新提取")

                user_added = self._loads(entity.user_added_json, {})
                applied, ignored = apply_extra_fields(data, fields or {})
                if applied:
                    for key in applied:
                        user_added[key] = str((fields or {}).get(key, ""))

                entity.data_json = json.dumps(data, ensure_ascii=False)
                entity.user_added_json = json.dumps(user_added, ensure_ascii=False)
                entity.missing_json = json.dumps(data.get("missing") or [], ensure_ascii=False)
                entity.updated_at = datetime.now()
                result = {
                    "profile_id": entity.profile_id,
                    "applied_fields": applied,
                    "ignored_fields": ignored,
                    "missing": data.get("missing") or [],
                }
        finally:
            DatabaseManager.remove_session()
        return result

    # ── stale 判定 ───────────────────────────────────────────────

    def _current_speech_chars(self, conversation_id: str) -> int:
        """当前会话的口述材料字数。复用简历生成的 collect_user_speech（同一口径）。

        读取失败返回 -1：调用方（_is_stale）据此跳过本次判定，不能让详情接口 500。
        """
        try:
            from app.services.resume_generation_service import ResumeGenerationService

            return len(ResumeGenerationService().collect_user_speech(
                conversation_id, store_service=self._store()
            ))
        except Exception:
            logger.warning("读取口述材料失败：conversation_id=%s", conversation_id, exc_info=True)
            return -1

    def _is_stale(self, entity: CandidateProfile, conversation_id: str) -> bool:
        """口述材料比提取基线显著增长 → 档案过期。

        只对比字符数：精确 diff 需要存全文（TEXT 装不下还占带宽），
        字符数已足够识别"用户又说了很多新经历"这种场景。
        """
        source = self._loads(entity.source_json, {})
        baseline = int(source.get("speech_chars") or 0)
        current = self._current_speech_chars(conversation_id)
        if current < 0:
            return False
        growth = current - baseline
        threshold = settings.profile_stale_growth_chars
        if growth >= threshold:
            logger.info(
                "档案判定为 stale：conversation_id=%s baseline=%d current=%d threshold=%d",
                conversation_id, baseline, current, threshold,
            )
        return growth >= threshold

    @staticmethod
    def _source_fingerprint(materials: dict) -> dict:
        """记录这一版档案基于什么素材提取。speech_chars 是 stale 判定的基线。"""
        return {
            "document_id": materials.get("document_id", ""),
            "original_name": materials.get("original_name", ""),
            "resume_chars": len(materials.get("resume_text") or ""),
            "speech_chars": len(materials.get("speech_text") or ""),
            "from_conversation": bool(materials.get("from_conversation")),
            "has_jd": bool(materials.get("jd_brief")),
        }

    @staticmethod
    def _entity_to_dict(entity: CandidateProfile) -> dict:
        data = _entity_json(entity.data_json, {})
        return {
            "profile_id": entity.profile_id,
            "conversation_id": entity.conversation_id,
            "version": entity.version,
            "status": entity.status,
            "stale": False,
            "source_document_id": entity.source_document_id,
            "data": data,
            "warnings": _entity_json(entity.warnings_json, []),
            "missing": _entity_json(entity.missing_json, []),
            "user_added": _entity_json(entity.user_added_json, {}),
            "source": _entity_json(entity.source_json, {}),
            "stages": _entity_json(entity.stages_json, {}),
            "model": entity.model,
            "created_at": entity.created_at.isoformat(),
            "updated_at": entity.updated_at.isoformat(),
        }

    @staticmethod
    def _loads(raw, default):
        if not raw:
            return default
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return default
        return value if isinstance(value, type(default)) else default


def _entity_json(raw, default):
    """模块级 JSON 读取：脏数据返回 default，不让读取接口 500。"""
    if not raw:
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def build_profile_prompt_injection(profile: dict, audience: str = "candidate") -> str:
    """把档案压成注入对话 system prompt 的一段文本。

    只取事实部分（profile/education/works/projects/skills + missing），
    不带 warnings/source 等元数据。missing 清单是给模型的"别臆测"清单：
    这里的信息不在档案里，问相关内容要先向用户确认。

    Args:
        audience: candidate（默认）= 会话档案，缺的信息先向用户确认——
            用户本人能补；visitor = 站点档案兜底给 HR/面试官看的会话，
            missing 只有候选人本人能补，改成"如实说档案未提供"，
            否则 Agent 会反复追着 HR 要毕业时间这类只有候选人知道的信息
            （2026-11-08 实测：模型向 HR 访客追问预计毕业年份）。
    """
    data = profile.get("data") or {}
    parts: list[str] = []
    profile_info = data.get("profile") or {}
    if isinstance(profile_info, dict) and profile_info:
        parts.append("基本信息：" + json.dumps(profile_info, ensure_ascii=False))
    for section, title in (("education", "教育背景"), ("works", "工作/实习经历"),
                           ("projects", "项目经历"), ("skills", "技能")):
        items = data.get(section)
        if items:
            parts.append(f"{title}：" + json.dumps(items, ensure_ascii=False))
    if not parts:
        return ""
    text = "\n".join(parts)

    missing = [str(m) for m in (profile.get("missing") or []) if str(m).strip()]
    note = (
        "以上是本会话的结构化求职档案（由用户上传的简历/口述提取，含 basis 出处审计）。"
        "涉及用户经历、学校、项目、技能、数字指标时，以这份档案为准，"
        "不要从内置知识库或常识里给用户\"补\"经历。"
    )
    if missing:
        note += "档案 missing 清单里的信息尚未提供：" + "、".join(missing) + "。"
        if audience == "visitor":
            note += (
                "这些信息只有候选人本人能补——当前对话对象是访客（HR/面试官），"
                "**不要追问**他们，如实说明\"档案/简历未提供\"即可，"
                "并建议访客直接向候选人确认。"
            )
        else:
            note += "用户问到或任务需要这些字段时，先向用户确认，禁止臆测填充。"
    if profile.get("stale"):
        note += "注意：该档案可能缺少用户最近在对话里补充的信息，必要时与对话内容交叉确认。"
    return f"【用户求职档案（统一事实来源）】\n{text}\n\n{note}"


def collect_resume_materials(
    conversation_id: str,
    *,
    store_service: ConversationStoreService,
    min_speech_chars: int = 50,
) -> dict:
    """收集档案/简历共用的抽取素材（最新已解析简历 + JD brief + 口述字数基线）。

    从 ResumeGenerationService.collect_materials 提取共享：两个服务的差异只在
    prompt 与产物，素材逻辑必须一致，否则"档案说 A、简历说 B"。
    口述兜底逻辑与原实现相同（无文档时用对话里用户说过的话）。
    """
    import os

    from app.core.config import settings as _settings
    from app.repositories import DocumentRepository, JobAnalysisRepository
    from app.services.resume_generation_service import ResumeGenerationService

    session = DatabaseManager.get_session()
    try:
        documents = [
            d for d in DocumentRepository().list_by_conversation_id(session, conversation_id)
            if (d.status or "") in ("parsed", "indexed") and d.parsed_text_path
        ]
        jd = JobAnalysisRepository.get_latest_by_conversation_id(session, conversation_id)
        jd_brief = ResumeGenerationService._build_jd_brief(jd) if jd is not None else ""

        # 口述素材与简历生成同一实现（过滤助手消息/图片 markdown），保证基线口径一致
        speech_text = ResumeGenerationService().collect_user_speech(
            conversation_id, store_service=store_service
        )

        if not documents:
            if len(speech_text) < min_speech_chars:
                raise ValueError(
                    "当前会话还没有可用的简历材料：请先上传简历，"
                    "或直接在对话里说明你的经历（学校、公司/实习、项目、技能等）"
                )
            logger.info(
                "会话内无可解析文档，改用对话口述材料：conversation_id=%s chars=%d",
                conversation_id, len(speech_text),
            )
            return {
                "document_id": "",
                "original_name": "对话口述材料",
                "resume_text": speech_text[:_settings.profile_extract_max_chars],
                "jd_brief": jd_brief,
                "speech_text": speech_text,
                "from_conversation": True,
            }

        latest = documents[-1]
        if not latest.parsed_text_path or not os.path.exists(latest.parsed_text_path):
            raise ValueError("简历解析结果为空，请重新上传")
        resume_text = ResumeGenerationService._read_text(latest.parsed_text_path)
        if not resume_text:
            raise ValueError("简历解析结果为空，请重新上传")

        return {
            "document_id": latest.document_id,
            "original_name": latest.original_name,
            "resume_text": resume_text[:_settings.profile_extract_max_chars],
            "jd_brief": jd_brief,
            "speech_text": speech_text,
            "from_conversation": False,
        }
    finally:
        DatabaseManager.remove_session()
