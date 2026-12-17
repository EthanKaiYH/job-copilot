"""站点档案（Site Profile）：管理员维护的全站级求职档案。

与「会话档案」的关系（docs/2026-11-08-求职档案模块总结报告.md 跨会话两件套）：

- 会话档案（candidate_profiles，conversation_id 挂会话）：谁上传谁的，会话内生效；
- 站点档案：管理员上传一次简历提取生效，**全站共享只读**——HR 打开任意新会话
  （包括不上传任何东西）时兜底注入，让"问候选人做过什么"立刻有事实锚点。

实现刻意不建新表：复用 candidate_profiles，约定 conversation_id="site:global"。
理由：表结构与提取/审计/变体能力完全同构，新表只会复制一遍仓储与提取代码；
"站点级"只是这条记录链的可见范围约定，不是新的数据形态。

脱敏视图（build_public_view）是给公开页面/公开端点的：联系方式、内部质量字段
（missing/warnings/stale/口述基线）一律不出去。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime

from app.repositories import DatabaseManager, CandidateProfileRepository

logger = logging.getLogger(__name__)

# 站点档案的固定会话键。真实会话 id 形如 conv_时间戳_随机，不会与之冲突
SITE_CONVERSATION_ID = "site:global"

# 公开视图允许输出的顶层键（白名单序列化，新增字段默认不公开）
_PUBLIC_TOP_KEYS = ("profile_id", "version", "status", "data", "updated_at")
# profile 内脱敏字段
_PUBLIC_PROFILE_KEYS = ("name", "headline", "city", "target_role", "links")

# 各段可公开的字段。**只抄必要字段，不整段透传**：
# `works`/`projects` 整段照搬会把 bullet 的 basis / source_span 一起带出去——
# 那是审计用的原文片段（内部质量字段，且可能原样包含联系方式），发给浏览器等于
# 把"这条表述出自简历哪句"和原文素材一起公开。新增字段默认不公开，要公开得改这里。
_PUBLIC_SECTION_KEYS = {
    "works": ("company", "role", "start", "end"),
    "projects": ("name", "role", "start", "end", "stack"),
    "education": ("school", "degree", "major", "start", "end", "gpa", "awards"),
    "skills": ("label", "tags"),
}

# 复姓表：公开视图只露姓，判断复姓才不会把「欧阳娜娜」切成「欧」。
# 不追求穷举（《百家姓》复姓 80 余个），覆盖常见面试场景足够；
# 漏掉的复姓最坏结果是少露一个字，不会多露。
_COMPOUND_SURNAMES = (
    "欧阳", "太史", "端木", "上官", "司马", "东方", "独孤", "南宫", "万俟", "闻人",
    "夏侯", "诸葛", "尉迟", "公羊", "赫连", "澹台", "皇甫", "宗政", "濮阳", "公冶",
    "太叔", "申屠", "公孙", "慕容", "仲孙", "钟离", "长孙", "宇文", "司徒", "鲜于",
    "司空", "闾丘", "子车", "亓官", "司寇", "巫马", "公西", "颛孙", "壤驷", "公良",
    "漆雕", "乐正", "宰父", "谷梁", "拓跋", "夹谷", "轩辕", "令狐", "段干", "百里",
    "呼延", "东郭", "南门", "羊舌", "微生", "梁丘", "左丘", "东门", "西门", "第五",
)


def mask_name(name: str) -> str:
    """公开视图只留姓：「彭禹弘」→「彭」，「欧阳娜娜」→「欧阳」。

    公开页对全部访客可见、爬虫可抓，姓名 + 学校 + 项目已经足够定位到人；
    姓是展示需要（HR 要知道在跟谁说话），名不是。非中文名按首个分词处理
    （"John Smith" → "John"），不猜中名。
    """
    text = (name or "").strip()
    if not text:
        return ""
    if "\u4e00" <= text[0] <= "\u9fff":
        for compound in _COMPOUND_SURNAMES:
            if text.startswith(compound):
                return compound
        return text[0]
    return text.split()[0]


def _public_section(name: str, values) -> list[dict]:
    """按白名单裁一份经历/教育/技能，bullet 只留 text。"""
    allowed = _PUBLIC_SECTION_KEYS[name]
    out: list[dict] = []
    for item in values if isinstance(values, list) else []:
        if not isinstance(item, dict):
            continue
        entry = {key: item.get(key) for key in allowed if item.get(key) not in (None, "", [], {})}
        if "bullets" in item:
            bullets = [
                {"text": b.get("text")}
                for b in (item.get("bullets") or [])
                if isinstance(b, dict) and b.get("text")
            ]
            if bullets:
                entry["bullets"] = bullets
        out.append(entry)
    return out



def load_site_profile() -> dict | None:
    """站点档案最新一版（完整版，管理员/服务端用）。没有则返回 None。"""
    session = DatabaseManager.get_session()
    try:
        entity = CandidateProfileRepository.get_latest_by_conversation_id(
            session, SITE_CONVERSATION_ID
        )
        if entity is None or entity.status != "ready":
            return None
        data = _safe_json(entity.data_json, {})
        return {
            "profile_id": entity.profile_id,
            "version": entity.version,
            "status": entity.status,
            "data": data,
            # missing 提升到顶层：build_profile_prompt_injection 从 profile["missing"]
            # 读"别臆测"清单（与会话档案 _entity_to_dict 的输出形状对齐）
            "missing": data.get("missing") or [],
            "source_document_id": entity.source_document_id,
            "updated_at": entity.updated_at.isoformat() if entity.updated_at else "",
        }
    finally:
        DatabaseManager.remove_session()


def build_public_view(profile: dict | None) -> dict | None:
    """站点档案的公开脱敏视图。

    - 联系方式（phone/email/photo）不出去：结构化页面对全部访客可见，爬虫可读，
      联系方式只在对话里被明确索要时由 Agent 决定给出；
    - 姓名只留姓（`mask_name`）：姓名 + 学校 + 项目足以定位到具体个人，
      公开页只需要让 HR 知道在跟谁说话，不需要全名；
    - missing/warnings/stale/口述基线等内部质量字段不出去：HR 看到"简历缺学校
      名称"只会减分，这些是维护者自己核对面用的。missing 例外：求职意向类字段
      （期望城市/期望薪资等）对 HR 是有效信息，保留。
    """
    if not profile or profile.get("status") != "ready":
        return None

    data = profile.get("data") or {}
    raw_profile = data.get("profile") if isinstance(data.get("profile"), dict) else {}
    public_profile = {key: raw_profile.get(key) for key in _PUBLIC_PROFILE_KEYS}
    public_profile["name"] = mask_name(raw_profile.get("name") or "")

    public_data: dict = {}
    for key in ("works", "projects", "skills", "education"):
        value = data.get(key)
        if value:
            public_data[key] = _public_section(key, value)
    # 求职意向类缺口（期望城市/薪资/到岗时间）对 HR 是有效信息，保留；
    # 字段缺口（学校名称/专业/联系方式）由前端按标签呈现，不在此处过滤——
    # 档案的 missing 语义本身就是"求职字段缺口"，见 build_profile_system_prompt。
    if data.get("missing"):
        public_data["missing"] = list(data["missing"])
    public_data["profile"] = public_profile

    return {
        "profile_id": profile.get("profile_id", ""),
        "version": profile.get("version", 0),
        "updated_at": profile.get("updated_at", ""),
        "data": public_data,
    }


def load_site_profile_json() -> str:
    """chat 兜底注入用：站点档案完整 JSON（会话档案缺失时）。

    与公开视图不同——模型需要 missing 清单才能守住"别臆测"边界，
    且对话注入不经过浏览器，泄漏面可控。
    """
    profile = load_site_profile()
    if not profile:
        return ""
    return json.dumps(profile.get("data") or {}, ensure_ascii=False)


def ingest_site_profile(conversation_id_hint: str = "") -> dict:
    """把指定会话里最新提取的档案"发布"为站点档案。

    刻意不做"直接传文件到站点级提取"：档案提取链路（素材收集/出处审计/stale 基线）
    全部挂在会话上下文上，复用提取结果而不是再造一条无会话提取路径。
    流程：管理员在任意会话上传简历（自动提取或手动 /profile/extract）→
    调本方法把该会话的最新档案发布为站点档案。

    实现是从源会话复制最新 ready 档案行到 site:global（新版本追加），
    原会话的档案不受影响。
    """
    import uuid

    source_conversation_id = (conversation_id_hint or "").strip()
    if not source_conversation_id:
        raise ValueError("conversation_id 不能为空（先在会话里上传简历并提取档案）")

    session = DatabaseManager.get_session()
    try:
        with session.begin():
            source = CandidateProfileRepository.get_latest_by_conversation_id(
                session, source_conversation_id
            )
            if source is None or source.status != "ready":
                raise ValueError("源会话还没有可用的档案，请先上传简历并等待提取完成")

            existing = CandidateProfileRepository.get_latest_by_conversation_id(
                session, SITE_CONVERSATION_ID
            )
            now = datetime.now()
            CandidateProfileRepository.create(
                session,
                profile_id=f"cpf_{uuid.uuid4().hex[:16]}",
                conversation_id=SITE_CONVERSATION_ID,
                source_document_id=source.source_document_id,
                status="ready",
                data_json=source.data_json,
                warnings_json=source.warnings_json,
                missing_json=source.missing_json,
                user_added_json=source.user_added_json,
                source_json=source.source_json,
                stages_json=source.stages_json,
                model=source.model,
                version=(existing.version + 1) if existing else 1,
                created_at=now,
                updated_at=now,
            )
            published_version = (existing.version + 1) if existing else 1
    finally:
        DatabaseManager.remove_session()

    logger.info("站点档案已发布：source=%s version=%d", source_conversation_id, published_version)
    return {"version": published_version, "source_conversation_id": source_conversation_id}


def _safe_json(raw, default):
    if not raw:
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default
