r"""DashScope API Key 检测工具。

提供两种模式：
1. 模块级：直接 import 后调用 `check_all`，适合在启动脚本里用
2. 命令行：`python -m app.utils.api_key_checker`，可直接在终端运行
"""

from __future__ import annotations

import logging
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class CheckResult:
    name: str
    """检测项名称，例如 'Embedding API'"""

    passed: bool = False
    """是否通过"""

    message: str = ""
    """一行结果说明"""

    detail: str = ""
    """额外诊断信息（异常栈、原始错误码等）"""


@dataclass
class CheckReport:
    results: list[CheckResult] = field(default_factory=list)

    @property
    def all_passed(self) -> bool:
        return all(r.passed for r in self.results)

    def add(self, name: str, passed: bool, message: str, detail: str = ""):
        self.results.append(
            CheckResult(name=name, passed=passed, message=message, detail=detail),
        )

    def format_text(self) -> str:
        lines = []
        lines.append("=" * 60)
        lines.append("  DashScope API Key 检测报告")
        lines.append("=" * 60)
        for r in self.results:
            status = "✅ PASS" if r.passed else "❌ FAIL"
            lines.append(f"  {status}  {r.name}")
            lines.append(f"         {r.message}")
            if r.detail:
                for d in r.detail.strip().splitlines():
                    lines.append(f"         {d}")
        lines.append("-" * 60)
        if self.all_passed:
            lines.append("  结论：所有检测通过，API Key 可用。")
        else:
            lines.append("  结论：存在检测失败项，请检查配置。")
            lines.append("  提示：在终端执行以下命令设置有效的 Key 后重启服务 →")
            lines.append('        $env:DASHSCOPE_API_KEY="你的有效key"')
        lines.append("=" * 60)
        return "\n".join(lines)


def _get_api_key() -> tuple[str | None, str, list[str]]:
    """经 Settings 统一获取 API Key 及其来源（ISSUE-02）。

    旧实现自己 find_dotenv（查找路径与 Settings 的 env_file 元组不同，换个
    工作目录结论就变），还兜底 import 不存在的 config.config_dev（Flask 原型
    遗留）。Settings 的优先级本来就是 进程环境变量 > .env > 默认值，这里据此
    报告来源；来源描述不再暴露具体文件路径。
    """
    from app.core.config import settings

    sources: list[str] = []
    final_key: str | None = None

    env_val = os.environ.get("DASHSCOPE_API_KEY")
    if env_val:
        sources.append("环境变量 DASHSCOPE_API_KEY")
        final_key = env_val
    elif settings.dashscope_api_key:
        sources.append(".env（由 Settings 加载）")
        final_key = settings.dashscope_api_key

    masked = _mask_key(final_key) if final_key else "--未配置--"
    return final_key, masked, sources


# 删除旧的单返回值版本（已内联到上面）
# _mask_key 移到 check_all 之后复用


def check_embedding_api(key: str) -> CheckResult:
    """复用计量封装，以一次 query 请求验证 Key；显式 Key 只用于本次请求。"""
    try:
        import dashscope
    except ImportError:
        return CheckResult(
            name="Embedding API",
            passed=False,
            message="dashscope 未安装，请执行 pip install dashscope",
        )

    from app.core.metered_embeddings import (
        EmbeddingCallError,
        MeteredDashScopeEmbeddings,
    )

    try:
        from app.core.config import settings

        emb_model = settings.embedding_model
    except Exception:  # noqa: BLE001
        emb_model = "qwen3.7-text-embedding-flash"

    embeddings = MeteredDashScopeEmbeddings(
        model=emb_model,
        caller=dashscope.TextEmbedding.call,
        api_key=key,
        max_retries=0,
        retry_base_seconds=0,
    )
    try:
        embeddings.embed_query("ping")
    except EmbeddingCallError as exc:
        network_error = exc.__cause__ is not None
        return CheckResult(
            name="Embedding API",
            passed=False,
            message=(
                "请求发送失败（网络/证书/超时）。"
                if network_error
                else _redact(exc, key)
            ),
            detail=_redact(exc.__cause__ or exc, key),
        )
    except Exception as exc:  # noqa: BLE001
        return CheckResult(
            name="Embedding API",
            passed=False,
            message="响应解析失败。",
            detail=_redact(exc, key),
        )

    return CheckResult(
        name="Embedding API",
        passed=True,
        message="DashScope Key 有效，文本 Embedding 可正常调用。",
    )


def check_multimodal_api(key: str) -> CheckResult:
    """沿用原模型与 SDK 的最小请求，并为这一次物理调用记录 usage。"""
    try:
        import dashscope
    except ImportError:
        return CheckResult(
            name="多模态 API",
            passed=False,
            message="dashscope 未安装。",
        )

    try:
        from app.core.config import settings

        model = settings.multimodal_model
    except Exception:  # noqa: BLE001  # 检测器可独立于应用配置使用
        model = "qwen4-35b-a3b"

    started = time.perf_counter()
    resp: Any = None
    error: str | None = None
    try:
        resp = dashscope.MultiModalConversation.call(
            model=model,
            max_tokens=64,
            messages=[
                {
                    "role": "user",
                    "content": [{"text": "ping"}],
                },
            ],
            api_key=key,
        )
        code = _safe_status_code(resp)
        if code == 200:
            return CheckResult(
                name="多模态 API",
                passed=True,
                message=f"{model} 多模态模型可正常调用，支持图片识别。",
            )
        error = f"HTTP {code}"
        return CheckResult(
            name="多模态 API",
            passed=False,
            message=_describe_response(resp, key),
        )
    except Exception as exc:  # noqa: BLE001
        error = type(exc).__name__
        return CheckResult(
            name="多模态 API",
            passed=False,
            message="请求发送失败。",
            detail=_redact(exc, key),
        )
    finally:
        in_tokens, out_tokens = _response_tokens(resp)
        _safe_record_multimodal(
            model=model,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            in_tokens=in_tokens,
            out_tokens=out_tokens,
            fallback=False,
            error=error,
        )


def check_all(key: str | None = None) -> CheckReport:
    """执行全部检测并返回格式化报告。"""
    if key:
        final_key = key
        sources: list[str] = ["手动指定"]
    else:
        final_key, _, sources = _get_api_key()

    report = CheckReport()

    if not final_key:
        report.add(
            name="Key 配置",
            passed=False,
            message="未找到 DASHSCOPE_API_KEY。请在环境变量或 .env（由 Settings 加载）中配置。",
        )
        return report

    masked = _mask_key(final_key)
    source_info = "、".join(sources) if sources else "未知来源"
    report.add(name="Key 配置", passed=True, message=f"Key: {masked}  |  来源: {source_info}")

    report.results.append(check_embedding_api(final_key))
    report.results.append(check_multimodal_api(final_key))
    return report


def _mask_key(key: str) -> str:
    """只回显固定前缀与长度。

    旧实现是 key[:4] + "****" + key[-4:]：尾部 4 位足以让拿到脱敏串的人
    校验自己猜的 Key 是否正确（离线爆破的验证位），因此不再回显尾部。
    """
    if not key or len(key) <= 8:
        return "***"
    return f"{key[:4]}****（共 {len(key)} 位）"


def _redact(value: Any, key: str) -> str:
    """SDK 异常也可能带请求参数；报告里绝不回显完整 Key。"""
    text = str(value)
    return text.replace(key, _mask_key(key)) if key else text


def _response_tokens(resp: Any) -> tuple[int | None, int | None]:
    """兼容 DashScope 的 dict/object usage；reasoning 不重复累加。"""
    if resp is None:
        return None, None
    usage = resp.get("usage") if isinstance(resp, dict) else getattr(resp, "usage", None)

    def first_int(*names: str) -> int | None:
        for name in names:
            value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        return None

    return first_int("input_tokens", "prompt_tokens"), first_int(
        "output_tokens", "completion_tokens"
    )


def _safe_record_multimodal(**kwargs) -> None:
    """诊断计量失败不改变 Key 检测结论，也不输出异常里的敏感参数。"""
    try:
        from app.core.llm_usage import record_usage

        record_usage(**kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.warning("多模态诊断计量失败（不影响检测）：%s", type(exc).__name__)


def _safe_status_code(resp: Any) -> int:
    """兼容 dashscope 不同版本返回对象的 status_code 取法。"""
    for attr in ("status_code", "code"):
        val = getattr(resp, attr, None)
        if isinstance(val, int):
            return val
    if isinstance(resp, dict):
        return int(resp.get("status_code") or resp.get("code") or 0)
    return 0


def _describe_response(resp: Any, key: str | None = None) -> str:
    code = _safe_status_code(resp)
    msg = getattr(resp, "message", "") or ""
    if not msg and isinstance(resp, dict):
        msg = resp.get("message", "")
    text = f"HTTP {code}  {msg}".strip()
    return _redact(text, key) if key else text


# ---------------------------------------------------------------
# 命令行入口：python -m app.utils.api_key_checker
# ---------------------------------------------------------------
if __name__ == "__main__":
    report = check_all()
    print(report.format_text())
    sys.exit(0 if report.all_passed else 1)
