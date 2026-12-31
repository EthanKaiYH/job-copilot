"""角色模型白名单。

产品约定（2026-10-18，2026-10-22 换模型，2026-11-30 接入中国电信天翼，
2026-12-22 精简可选清单，2026-12-31 升级主/视觉模型并替换下线与耗尽额度模型）：
- 普通用户（未登录/登录态无效一律视为普通用户）默认 qwen4-35b-a3b，
  可换 qwen3.7-flash / deepseek-v4.1-flash-1214 / xing4.1-preview；
- 管理员可选 settings.llm_selectable_models（百炼，含仅管理员可见的 kimi/kimi-k3.2-flash）+
  settings.teleai_models（天翼）的全部模型，
  默认取 settings.llm_model。

2026-12-31 起：移除 qwen3.8-flash / qwen3.8-omni-flash，主模型与视觉模型切换为
qwen4-35b-a3b，普通用户新增 deepseek-v4.1-flash-1214，管理员新增 kimi/kimi-k3.2-flash。

2026-12-22 起：偏贵的 qwen3.8-max / qwen3.8-2.4t-a95b / kimi-k3 / qwen-plus
已从可选清单删除；腾讯 TokenHub 与 AutoClaw 本地桥的模型清单已清空。
settings 里的对应清单仍保留（默认空），以后若要重新启用，只需显式填回清单。

天翼（xing4.1-preview）是**唯一对普通用户开放的非百炼模型**（2026-11-30 用户
明确要求）：它公网可达、不吃百炼额度，1M 上下文对长文档问答也更宽裕。它被
显式写进下面的常量——「开放给所有人」是产品决策，不该由环境变量顺手决定。

白名单在服务端强制校验（resolve_model），不信任前端传参；
降级链（llm_fallback_models）不受白名单限制——它只在额度类错误时兜底，
否则普通用户的额度耗尽后将直接报错。

**为什么把 qwen-flash 换掉**：它在 2026-10-22 免费额度耗尽（百炼免费额度按模型
独立发放、用完即停且不自动切换）。换成 qwen3.8-flash + qwen3.8-omni-flash：
两个模型各自有独立额度，单价还更低（0.8/2.7 vs 1.2/12）。
两者都走兼容模式端点，见 config 里的 COMPATIBLE_MODE_MODELS。
"""

from __future__ import annotations

from app.core.config import settings

ROLE_USER = "user"
ROLE_ADMIN = "admin"

# 普通用户可选清单与默认模型（刻意不放进 Settings：这是产品决策而非环境配置）
USER_SELECTABLE_MODELS: list[str] = [
    "qwen4-35b-a3b",
    "qwen3.7-flash",
    "deepseek-v4.1-flash-1214",
    # 2026-11-30：中国电信天翼，第一条对普通用户开放的非百炼通道
    # （名字与 config.TELEAI_MODELS 必须一致；改那边记得同步这里）。
    "xing4.1-preview",
]
USER_DEFAULT_MODEL = "qwen4-35b-a3b"


def allowed_models(role: str) -> list[str]:
    """当前角色可选的模型清单（返回副本，避免调用方改坏全局状态）。"""
    if role == ROLE_ADMIN:
        # 各 provider 清单合并展示：前端选择器不区分来源，模型名本身不重名。
        # 腾讯 / AutoClaw 的清单默认已为空，这里保留合并逻辑，显式填回即可重新开放。
        admin_models = list(settings.llm_selectable_models)
        admin_models += [
            m for m in settings.tencent_tokenhub_models if m not in admin_models
        ]
        admin_models += [
            m for m in settings.autoclaw_ollama_models if m not in admin_models
        ]
        admin_models += [
            m for m in settings.autoclaw_llamacpp_models if m not in admin_models
        ]
        # 天翼这条同时对普通用户开放，也要进管理员清单（选择器里只出现一次）
        admin_models += [
            m for m in settings.teleai_models if m not in admin_models
        ]
        return admin_models
    return list(USER_SELECTABLE_MODELS)


def default_model(role: str) -> str:
    """当前角色的默认模型。"""
    if role == ROLE_ADMIN:
        return settings.llm_model
    return USER_DEFAULT_MODEL


def resolve_model(role: str, requested: str | None) -> str:
    """把请求里的 model 字段解析为最终使用的模型。

    - 空/缺省 → 角色默认模型；
    - 不在角色白名单内 → ValueError（API 层转 400）。
    """
    model = (requested or "").strip()
    if not model:
        return default_model(role)
    if model not in allowed_models(role):
        raise ValueError(f"模型 {model} 不在当前角色的可选清单内")
    return model
