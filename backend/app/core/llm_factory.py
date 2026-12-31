"""统一 LLM 客户端工厂。

存在的理由（见 docs/2026-10-11-慢与静默失败-体验审计清单.md 的 A6）：
改造前全仓 13 处 `ChatTongyi(...)` 分散构造，无一处设置超时，
而 ChatTongyi 的 max_retries 默认为 10、DashScope 默认超时 300 秒，
单次调用最坏耗时可达 10 × 300 秒。同时各自 new 客户端也导致
HTTP 连接无法复用。

超时注入方式：ChatTongyi 自身没有 timeout 字段，但 model_kwargs 会
原样进入 `_default_params` 并透传给 `dashscope.Generation.call(**kwargs)`，
由 `api_request_factory` 取 `request_timeout` 用作 HTTP 超时（已实测验证）。

本工厂用 lru_cache 复用同参数客户端，兼顾连接复用与进程内单例。

模型降级链（FallbackChatModel）：
百炼免费额度按模型独立发放且耗尽后服务端不会自动切换（官方 FAQ 明确
要求手动改 model 参数）。本工厂在客户端补齐：调用命中额度耗尽/欠费/
模型不可用类错误时，按 settings.llm_fallback_models 依次切换模型重试。
切换通过改写 model_name 实现，在进程内粘性生效——额度耗尽不会自愈，
粘住降级模型是预期行为。

双客户端（2026-10-12 实测后新增）：
百炼把这一代新模型（qwen3.x/3.8、deepseek-*、kimi-*）挂在原生
multimodal-generation 端点，而 langchain_community 的 ChatTongyi 用一份内置
白名单决定端点（只认含 "vl" 的模型名），把它们发到 text-generation 端点会
报 `400 InvalidParameter: url error`。因此凡是命中
settings.llm_compatible_mode_models 的模型（或降级链上出现这类模型）都改走
百炼 OpenAI 兼容模式（ChatOpenAI + /compatible-mode/v1）——该端点对老模型
同样可用，所以同一条降级链可以在一个客户端内自由跨模型切换。
老模型继续走 ChatTongyi 原生链路，不动现网已验证的问答/流式路径。

思考模式开关（2026-10-18 新增，见 docs/2026-10-18-模拟面试提速方案.md）：
qwen3.8 这代模型在兼容模式端点上默认开思考，而"给定材料做结构化判断"类
调用（面试评价、出题、评分）并不需要推理链——实测同一段 prompt，开思考
15.8–19.7s / 888 tokens，关思考 3.67s / 159 tokens，输出长度与评分不变。
因此 build_chat_llm 增加 enable_thinking 参数，按调用方显式关闭；不传则
沿用服务端默认（老模型本来就没有这个能力，保持原行为）。

双 provider（2026-11-18 新增腾讯云 TokenHub）：
阿里云百炼之外，再挂一条独立的 OpenAI 兼容通道（tokenhub.tencentmaas.com），
只对管理员开放（见 model_policy.allowed_models）。两条通道的 base_url 与
api_key 不同，因此客户端类型不能再只按「是否兼容模式」二分，改为按 provider
三路：百炼原生 / 百炼兼容 / 腾讯 TokenHub。

腾讯通道的实测差异（2026-11-18，六个模型逐个验证过）：
- 全部模型默认开思考，思考内容同样走 `delta.reasoning_content`；
- 百炼那套 `enable_thinking` 参数在这里被忽略，关思考只能传
  `extra_body={"thinking": {"type": "disabled"}}`，且不是每个模型都认
  （白名单见 config.TENCENT_THINKING_DISABLED_MODELS，minimax 带了就 400）；
- 因此腾讯通道的降级链为空：管理员选项按「不降级」交付，失败直接报错，
  不会静默换到另一家 provider 的模型上（跨 provider 切换需要同时换
  base_url/api_key，QuotaFallbackMixin 只改 model_name，做不到）。

三 provider（2026-11-29 新增 AutoClaw 本地 ollama 车道）：
第三条是开发机上的 OpenAI 兼容桥（autoclaw-bridge，默认 127.0.0.1:18880），
桥背后是 AutoClaw 的 ollama 车道账号。它与腾讯通道同构：换 base_url、不降级、
只对管理员开放。差别在于「关思考」——桥背后的 GLM-5.x 一直开思考，且
enable_thinking / thinking / reasoning.effort 三种关思考写法都被上游静默忽略，
所以这条通道不传任何思考参数，思考内容靠 ReasoningChunkMixin 透出到前端。

五 provider（2026-11-30 新增中国电信天翼 TeleAI）：
`xing4.1-preview`（1M 上下文 / 128k 输出）走 api-maas.teleai.com.cn 的
OpenAI 兼容端点。与腾讯/ AutoClaw 同构：换 base_url 与 api_key、不降级。
两处差异：一是**这条通道对普通用户开放**（model_policy 里显式列入），
二是不需要腾讯那套 max_tokens 抬高兜底——它的 `thinking={"type":"disabled"}`
实测生效，关掉思考后正文正常。

线程安全说明：降级切换发生在 lru_cache 返回的共享实例上，并发场景
下两个请求可能同时触发切换，最坏结果是都切到同一个降级模型（策略
漂移而非输出错误），可接受；降级本身是低频路径。
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
import time
from contextvars import ContextVar, copy_context
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Any, Iterator, List, Optional

from langchain_community.chat_models import ChatTongyi
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_openai import ChatOpenAI

from app.core import perf_trace
from app.core import llm_usage
from app.core.config import AUTOCLAW_LLAMACPP_PREFIX, settings
from app.core.stream_lifecycle import current_stream_lifecycle

logger = logging.getLogger(__name__)

# 判定为"换模型才有意义"的错误标记。额度/权限类错误重试同一模型只会
# 原样再失败一次，而限流（Throttling）类错误已有 max_retries 兜底，
# 不在降级之列，避免瞬时抖动导致粘性降级。
_QUOTA_ERROR_MARKERS = (
    "AllocationQuota",  # 免费额度用完即停（AllocationQuota.FreeTierOnly）
    "FreeTierOnly",
    "Free quota exhausted",  # 百炼 OpenAI 兼容模式 403 免费额度耗尽文案
    "insufficient_quota",  # OpenAI 兼容模式 403/429 额度耗尽错误码
    "Arrearage",  # 欠费
    "QuotaExhausted",
    "InvalidApiKey",  # Key 失效/未开通该模型
    "AccessDenied",  # 未开通模型访问权限
    "Model.NotFound",
    "Model.NotExist",
)


def _is_quota_error(exc: BaseException) -> bool:
    """DashScope 的 400/401 错误经 check_response 转成 ValueError、
    其余转成 HTTPError，code 都在异常文本里，按标记做子串匹配即可。"""
    text = str(exc)
    return any(marker in text for marker in _QUOTA_ERROR_MARKERS)


# provider 只有六个取值：百炼原生 / 百炼兼容 / 腾讯 TokenHub /
# AutoClaw 本地桥 ollama 车道 / AutoClaw 本地桥 llamacpp 车道 / 中国电信天翼 TeleAI。
# 判断依据是「模型在哪个清单里」，不看模型名前缀——腾讯的 glm-5.3-flash、
# AutoClaw 的 zai_glm-5.3-flash 与百炼没有任何命名规律可循。
# 两台 AutoClaw 桥暴露的模型 id 一模一样，所以 llamacpp 车道的模型在 job-copilot
# 侧带 `llamacpp/` 前缀（config.AUTOCLAW_LLAMACPP_PREFIX），请求上游时剥掉。
PROVIDER_DASHSCOPE_NATIVE = "dashscope-native"
PROVIDER_DASHSCOPE_COMPAT = "dashscope-compat"
PROVIDER_TENCENT = "tencent"
PROVIDER_AUTOCLAW = "autoclaw-ollama"
PROVIDER_AUTOCLAW_LLAMACPP = "autoclaw-llamacpp"
PROVIDER_TELEAI = "teleai"


def _is_tencent_model(model: str) -> bool:
    return bool(model) and model in set(settings.tencent_tokenhub_models)


def _is_teleai_model(model: str) -> bool:
    return bool(model) and model in set(settings.teleai_models)


def _is_autoclaw_model(model: str) -> bool:
    return bool(model) and model in set(settings.autoclaw_ollama_models)


def _is_autoclaw_llamacpp_model(model: str) -> bool:
    return bool(model) and model in set(settings.autoclaw_llamacpp_models)


def _is_any_autoclaw_model(model: str) -> bool:
    """两条 AutoClaw 车道任一的模型（降级链剔除、思考参数判断共用）。"""
    return _is_autoclaw_model(model) or _is_autoclaw_llamacpp_model(model)


def _autoclaw_upstream_model(model: str) -> str:
    """job-copilot 侧的模型 id → 桥上的真实模型 id（llamacpp 车道要剥前缀）。"""
    if _is_autoclaw_llamacpp_model(model) and model.startswith(AUTOCLAW_LLAMACPP_PREFIX):
        return model[len(AUTOCLAW_LLAMACPP_PREFIX):]
    return model


def resolve_model_provider(model: str) -> str:
    """该模型由哪条通道提供（决定 base_url、api_key 与思考参数写法）。"""
    if _is_autoclaw_llamacpp_model(model):
        return PROVIDER_AUTOCLAW_LLAMACPP
    if _is_autoclaw_model(model):
        return PROVIDER_AUTOCLAW
    if _is_tencent_model(model):
        return PROVIDER_TENCENT
    if _is_teleai_model(model):
        return PROVIDER_TELEAI
    if _needs_compatible_mode(model):
        return PROVIDER_DASHSCOPE_COMPAT
    return PROVIDER_DASHSCOPE_NATIVE


def _thinking_supported(model: str) -> bool:
    """该模型是否接受「关思考」参数。

    - 百炼兼容端点：qwen3 / qwen4 系列与 deepseek-v4.1-flash-1214（2026-12-31 实测）
      认 enable_thinking；降级链上其他第三方/老模型传未知参数有 400 风险。
    - 腾讯通道：只有白名单里的模型认 thinking={"type":"disabled"}，
      其余（glm-5.3-flash / minimax-m3.1-flash）传了会被忽略或直接 400。
    - 天翼 TeleAI：现行模型 xing4.1-preview 认 thinking={"type":"disabled"}
      （2026-11-30 实测，兔鸡同笼题 186 → 0 reasoning tokens），按「全部支持」处理；
      若以后加进关不掉思考的模型，改成白名单（参考 tencent_thinking_disabled_models）。
    - AutoClaw 两条本地车道：上游把三种关思考写法都当没看见（实测 2026-11-29），
      既然关不掉就一个参数都不传，省得让网关去猜。
    """
    if _is_any_autoclaw_model(model):
        return False
    if _is_tencent_model(model):
        return model in set(settings.tencent_thinking_disabled_models)
    if _is_teleai_model(model):
        return True
    return model.startswith(("qwen3", "qwen4")) or model == "deepseek-v4.1-flash-1214"


def is_compatible_chat_llm(llm: Any) -> bool:
    """该客户端是否走 OpenAI 兼容协议（ChatOpenAI），用于区分多模态消息格式。"""
    return isinstance(llm, ChatOpenAI)


def _encode_image_data_url(image_path: str) -> str:
    """把本地图片路径编码为 OpenAI 兼容接口接受的 data URI；已是 URL 则原样返回。"""
    if image_path.startswith(("http://", "https://", "data:")):
        return image_path
    mime, _ = mimetypes.guess_type(image_path)
    if not mime or not mime.startswith("image/"):
        mime = "image/png"
    raw = Path(image_path).read_bytes()
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def build_multimodal_content_parts(
    image_paths: list[str],
    text: str | None = None,
    *,
    compatible_mode: bool = False,
) -> list[dict[str, Any]]:
    """按客户端协议拼装多模态消息块。

    - OpenAI 兼容模式（如 qwen4-35b-a3b 走 /compatible-mode/v1）：
      图片走 `{"type": "image_url", "image_url": {"url": "data:<mime>;base64,..."}}`，
      文本走 `{"type": "text", "text": "..."}`；
    - 原生 ChatTongyi（老 qwen-vl 系列）：沿用 DashScope SDK 的 `{"image": path}` / `{"text": "..."}`。
    """
    parts: list[dict[str, Any]] = []
    for path in image_paths:
        if compatible_mode:
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": _encode_image_data_url(path)},
                }
            )
        else:
            parts.append({"image": path})
    if text:
        if compatible_mode:
            parts.append({"type": "text", "text": text})
        else:
            parts.append({"text": text})
    return parts


def _thinking_extra_body(model: str, thinking: Optional[bool]) -> Optional[dict]:
    """按 provider 生成「思考开关」请求体；None 表示不下传（沿用服务端默认）。

    两条通道的参数名完全不同，混用会 400：
    - 百炼认 `enable_thinking`；
    - 腾讯只认 `thinking: {"type": "disabled"}`，且没有「显式开启」的写法
      （默认就是开），thinking=True 时不下传任何东西；
    - 天翼 TeleAI 两种写法都认（2026-11-30 实测），统一用腾讯那种 `thinking`，
      少一套写法就少一处出错的可能；
    - AutoClaw 本地桥认不认都一样（上游忽略），_thinking_supported 恒 False，
      走到这里之前就已返回 None。
    """
    if thinking is None or not _thinking_supported(model):
        return None
    if _is_tencent_model(model) or _is_teleai_model(model):
        return {"thinking": {"type": "disabled"}} if thinking is False else None
    return {"enable_thinking": thinking}


def _apply_sampling_fixes(llm: Any, model: str) -> None:
    """按模型改写采样参数（第三方模型的参数限制，见 settings 里的说明）。

    在构造时和降级切换时都要调用：降级链上不同模型的参数约束可能不同，
    只改 model_name 会把主模型的 temperature 带过去，直接 400。

    只对 ChatOpenAI 生效：ChatTongyi 根本没有 temperature 字段（pydantic
    默认忽略未知入参，所以调用方传的 temperature 在原生链路上是空转），
    而受这些限制的第三方模型只会走兼容模式。

    enable_thinking 同样按模型重算：调用方要关思考时写进 extra_body，
    切到不支持该参数的模型时撤掉，避免降级后直接 400。
    """
    if not isinstance(llm, ChatOpenAI):
        return
    fixed_temperature = settings.llm_fixed_temperature_models.get(model)
    if fixed_temperature is not None:
        llm.temperature = fixed_temperature
    elif getattr(llm, "base_temperature", None) is not None:
        # 切回普通模型时还原构造时的温度，避免被上一个模型的约束污染
        llm.temperature = llm.base_temperature
    if model in set(settings.llm_models_without_top_p):
        # ChatOpenAI 的 _default_params 会把 None 值整项剔除，所以置 None 即不下传。
        llm.top_p = None
    thinking = getattr(llm, "base_enable_thinking", None)
    if thinking is not None:
        # 调用方没显式要求（None）时不动 extra_body，保持原行为。
        llm.extra_body = _thinking_extra_body(model, thinking)


def _first_int(source: Any, *keys: str) -> Optional[int]:
    if not isinstance(source, dict):
        return None
    for key in keys:
        value = source.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _result_tokens(result: Any) -> tuple[Optional[int], Optional[int]]:
    """从一次非流式结果里取 (输入 token, 输出 token)，取不到为 None（不同供应商字段名不同）。"""
    usage = (getattr(result, "llm_output", None) or {}).get("token_usage")
    if not usage:
        try:
            usage = result.generations[0].message.usage_metadata
        except (AttributeError, IndexError, TypeError):
            usage = None
    return _first_int(usage, "input_tokens", "prompt_tokens"), _first_int(usage, "output_tokens", "completion_tokens")


def _chunk_tokens(chunk: Any) -> tuple[Optional[int], Optional[int]]:
    usage = getattr(getattr(chunk, "message", None), "usage_metadata", None)
    return _first_int(usage, "input_tokens"), _first_int(usage, "output_tokens")


def _record_llm(
    model: str, started: float, *, fallback: bool, tokens=(None, None),
    error: Optional[str] = None, usage_id: int | None = None,
) -> None:
    """记录一次 LLM 调用：请求级计时（perf_trace）+ 持久计量（llm_usage）。

    后者是配额熔断与管理员监控页的数据源；两者都不允许把业务调用挂掉，
    各自内部吞异常。没有 trace 时 perf_trace 是空操作，llm_usage 照记
    （purpose 落 background）——压缩等后台调用的消耗也要进全站预算。
    """
    dur_ms = (time.perf_counter() - started) * 1000.0
    perf_trace.record_llm_call(
        model,
        dur_ms,
        in_tokens=tokens[0],
        out_tokens=tokens[1],
        fallback=fallback,
        error=error,
    )
    update_args = {"usage_id": usage_id} if usage_id is not None else {}
    llm_usage.record_usage(
        model=model,
        duration_ms=dur_ms,
        in_tokens=tokens[0],
        out_tokens=tokens[1],
        fallback=fallback,
        error=error,
        **update_args,
    )


def _new_attempt() -> dict[str, Any]:
    """在物理调用发送前固定原始请求上下文与一次性记录状态。"""
    return {"context": copy_context(), "recorded": False, "usage_id": None,
            "lifecycle": current_stream_lifecycle(), "lock": Lock(), "tokens": (None, None)}


def _start_stream_attempt(attempt: dict[str, Any], model: str, fallback: bool, started: float) -> None:
    try:
        attempt["usage_id"] = attempt["context"].copy().run(
            llm_usage.start_usage, model=model, fallback=fallback,
        )
    except Exception as exc:
        logger.error("LLM stream attempt registration failed: %s", type(exc).__name__)
    if attempt["lifecycle"] is not None:
        attempt["lifecycle"].register(
            lambda reason: _record_attempt(
                attempt, model, started, fallback=fallback,
                tokens=attempt["tokens"], error=reason, explicit=True,
            )
        )


def _note_stream_chunk(attempt, chunk, model, started, fallback):
    supplied = _chunk_tokens(chunk)
    previous = attempt["tokens"]
    tokens = tuple(new if new is not None else old for new, old in zip(supplied, previous))
    attempt["tokens"] = tokens
    if tokens != previous and attempt["recorded"] and attempt["usage_id"] is not None:
        # A worker may receive the final usage after its HTTP consumer disconnected.
        # This is an explicit running frame, not a destructor/GC callback.
        attempt["context"].copy().run(
            llm_usage.record_usage, model=model, duration_ms=(time.perf_counter() - started) * 1000,
            in_tokens=tokens[0], out_tokens=tokens[1], fallback=fallback,
            error=attempt.get("error"), usage_id=attempt["usage_id"],
        )


def _record_attempt(
    attempt: dict[str, Any],
    model: str,
    started: float,
    *,
    fallback: bool,
    tokens=(None, None),
    error: Optional[str] = None,
    explicit: bool = False,
) -> None:
    """按物理 attempt 幂等计量，并在原 owner/trace/span context 中执行。

    close、异常和 late GC 可能走不同收尾路径；先标记再记录，避免同一路径
    重入造成重复计数。记录失败只告警，不能让计量反过来挂掉模型业务。
    """
    if attempt["recorded"]:
        return
    if error == "GeneratorExit" and attempt["lifecycle"] is not None and not explicit:
        # The SSE owner will explicitly complete this attempt. Never acquire a DB
        # connection from a GC finalizer: GC may interrupt a connection-pool lock.
        return
    with attempt["lock"]:
        if attempt["recorded"]:
            return
        attempt["recorded"] = True
        attempt["error"] = error
    tokens = tuple(new if new is not None else old for new, old in zip(tokens, attempt["tokens"]))
    try:
        update_args = {"usage_id": attempt["usage_id"]} if attempt.get("usage_id") is not None else {}
        # Cleanup and a still-running worker may overlap. Re-entering one Context
        # across threads raises; copies preserve attribution without sharing entry.
        attempt["context"].copy().run(
            _record_llm,
            model,
            started,
            fallback=fallback,
            tokens=tokens,
            error=error,
            **update_args,
        )
    except Exception as exc:
        logger.warning("LLM 原始请求上下文计量失败（不影响业务）：%s", exc)


# streaming=True 的客户端在 invoke() 时，ChatOpenAI._generate 内部会走 self._stream，
# 两层都记就会把一次调用算成两次（token 数还一模一样）。用 contextvar 标记"当前已经在
# _generate 的计时范围内"，内层只负责产出，不再登记。
_INSIDE_GENERATE: ContextVar[bool] = ContextVar("llm_inside_generate", default=False)


class QuotaFallbackMixin:
    """额度错误自动降级链，与具体客户端解耦（ChatTongyi / ChatOpenAI 通用）。

    只放方法、不放字段：pydantic 字段由各具体子类自己声明，避免混入类
    干扰 pydantic 的字段收集。
    """

    @property
    def _model_chain(self) -> List[str]:
        """主模型 + 去重后的降级模型序列。"""
        chain = [self.model_name]
        for model in self.fallback_models:
            if model and model not in chain:
                chain.append(model)
        return chain

    def _switch_to(self, model: str) -> None:
        # ChatTongyi 与 ChatOpenAI 的 _default_params/_invocation_params 都读
        # model_name（字段别名都是 "model"），改写它即可让后续调用（含
        # bind_tools 的绑定调用）走新模型。
        self.model_name = model
        _apply_sampling_fixes(self, model)
        logger.warning("LLM 降级切换：当前使用模型 %s", model)

    def _generate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        chain = self._model_chain
        token = _INSIDE_GENERATE.set(True)
        try:
            for idx, model in enumerate(chain):
                if self.model_name != model:
                    self._switch_to(model)
                started = time.perf_counter()
                attempt = _new_attempt()
                try:
                    result = super()._generate(
                        messages, stop=stop, run_manager=run_manager, **kwargs
                    )
                except Exception as exc:
                    _record_attempt(
                        attempt, model, started, fallback=idx > 0, error=type(exc).__name__
                    )
                    if idx < len(chain) - 1 and _is_quota_error(exc):
                        logger.warning(
                            "模型 %s 调用失败（疑似额度/权限问题），尝试降级：%s",
                            model,
                            exc,
                        )
                        continue
                    raise
                _record_attempt(
                    attempt,
                    model,
                    started,
                    fallback=idx > 0,
                    tokens=_result_tokens(result),
                )
                return result
        finally:
            _INSIDE_GENERATE.reset(token)

    def _stream(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        # 被 _generate 内部调用时（streaming=True 的连通器路径），外层已经计过一次
        record = not _INSIDE_GENERATE.get()
        chain = self._model_chain
        for idx, model in enumerate(chain):
            if self.model_name != model:
                self._switch_to(model)
            started = time.perf_counter()
            attempt = _new_attempt()
            if record:
                _start_stream_attempt(attempt, model, idx > 0, started)
            try:
                iterator = super()._stream(
                    messages, stop=stop, run_manager=run_manager, **kwargs
                )
                # DashScope 的错误响应在流的首个分片前抛出，缓冲首个分片
                # 即可在"零输出"阶段安全降级；一旦已产出内容则不再切换。
                first_chunk = next(iterator)
            except StopIteration:
                if record:
                    _record_attempt(attempt, model, started, fallback=idx > 0)
                return
            except Exception as exc:
                if record:
                    _record_attempt(
                        attempt, model, started, fallback=idx > 0, error=type(exc).__name__
                    )
                if idx < len(chain) - 1 and _is_quota_error(exc):
                    logger.warning(
                        "模型 %s 流式调用失败（疑似额度/权限问题），尝试降级：%s",
                        model,
                        exc,
                    )
                    continue
                raise
            last_chunk = first_chunk
            _note_stream_chunk(attempt, first_chunk, model, started, idx > 0)
            error: Optional[str] = None
            try:
                yield first_chunk
                for chunk in iterator:
                    last_chunk = chunk
                    _note_stream_chunk(attempt, chunk, model, started, idx > 0)
                    yield chunk
            except GeneratorExit:
                # 业务上仍按消费者主动结束处理；计量侧保留可识别的取消状态。
                error = "GeneratorExit"
                raise
            except BaseException as exc:
                error = type(exc).__name__
                raise
            finally:
                try:
                    close = getattr(iterator, "close", None)
                    if close is not None:
                        close()
                except BaseException as exc:
                    if error not in (None, "GeneratorExit"):
                        logger.warning("上游 iterator.close 异常（原异常=%s）：%s", error, exc)
                    error = type(exc).__name__
                    raise
                finally:
                    # 即使上游 close 抛错，也不能跳过本次已发送 attempt 的计量。
                    if record:
                        _record_attempt(
                            attempt,
                            model,
                            started,
                            fallback=idx > 0,
                            tokens=_chunk_tokens(last_chunk),
                            error=error,
                        )
            return


class ReasoningChunkMixin:
    """把 OpenAI 兼容端点返回的 `delta.reasoning_content` 补回 additional_kwargs。

    langchain-openai 0.3.x 的 `_convert_delta_to_message_chunk` 只认
    content / tool_calls / audio，遇到 reasoning_content 直接丢弃。而这一代模型
    （百炼 qwen3 系、腾讯 TokenHub 全部模型）默认开思考，思考期间 content 为空——
    不补这一步，上层完全看不到那几十秒在干什么（线上实测首字要等 81 秒），
    前端只能显示空白气泡。

    只补流式：非流式就整段拿，没有展示价值，也不参与落库。

    百炼兼容通道与腾讯通道的响应结构一致（都是 OpenAI 的 delta 结构），
    所以两个客户端共用这一份实现。
    """

    def _convert_chunk_to_generation_chunk(
        self, chunk: dict, default_chunk_class: Any, base_generation_info: Optional[dict]
    ) -> Any:
        generation_chunk = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if generation_chunk is None:
            return None
        try:
            choices = chunk.get("choices") or chunk.get("chunk", {}).get("choices") or []
            if not choices:
                return generation_chunk
            delta = (choices[0] or {}).get("delta") or {}
        except (AttributeError, IndexError, TypeError):
            return generation_chunk
        reasoning = delta.get("reasoning_content")
        if reasoning:
            generation_chunk.message.additional_kwargs["reasoning_content"] = reasoning
        return generation_chunk


class FallbackChatModel(QuotaFallbackMixin, ChatTongyi):
    """老一代模型用：带额度错误自动降级链的 ChatTongyi。

    正常路径零额外开销：只在捕获到额度类异常时才走切换逻辑。
    """

    fallback_models: List[str] = []


class CompatibleFallbackChatModel(ReasoningChunkMixin, QuotaFallbackMixin, ChatOpenAI):
    """本代新模型用：同一套降级链，但走百炼 OpenAI 兼容模式端点。

    这些模型在原生 text-generation 端点会报 `url error`（见模块 docstring）。
    兼容模式对老模型同样可用，因此降级链里混排新老模型也不会切换失败。
    """

    fallback_models: List[str] = []

    # 构造时的采样温度：切到 kimi-k3 这类只接受 temperature=1 的模型时会临时改写，
    # 再切回普通模型时需要还原，否则温度被上一个模型的约束污染。
    base_temperature: Optional[float] = None

    # 调用方要求的思考开关（None = 不下传，沿用服务端默认）。切换模型时
    # 由 _apply_sampling_fixes 按目标模型是否支持重新写进 extra_body。
    base_enable_thinking: Optional[bool] = None


class TencentChatModel(ReasoningChunkMixin, QuotaFallbackMixin, ChatOpenAI):
    """腾讯云 TokenHub 通道：同一套 OpenAI 兼容客户端，换 base_url 与 api_key。

    降级链恒为空——管理员选项按「不降级」交付（2026-11-18 确认）。跨 provider
    降级需要同时换 base_url/api_key，而 QuotaFallbackMixin 只改 model_name，
    硬接会把百炼的模型名发到腾讯网关上，或者反之。

    仍然继承 QuotaFallbackMixin：一级链不会触发切换，但拿到了统一的
    perf_trace / llm_usage 计量（含流式中断的收尾记账），不用另写一套。
    """

    fallback_models: List[str] = []

    base_temperature: Optional[float] = None
    base_enable_thinking: Optional[bool] = None


class AutoclawChatModel(ReasoningChunkMixin, QuotaFallbackMixin, ChatOpenAI):
    """AutoClaw 本地桥（ollama 车道）通道：OpenAI 兼容，base_url 指向本机 18880。

    与 TencentChatModel 同构：不降级（跨 provider 要同时换 base_url/api_key），
    但继承 QuotaFallbackMixin 拿到统一的 perf_trace / llm_usage 计量。

    差异：上游不认任何「关思考」写法，所以 extra_body 恒为 None；思考内容仍然
    会以 delta.reasoning_content 下发，由 ReasoningChunkMixin 补进 additional_kwargs，
    前端照常看到"思考中"的气泡。
    """

    fallback_models: List[str] = []

    base_temperature: Optional[float] = None
    base_enable_thinking: Optional[bool] = None


class TeleaiChatModel(ReasoningChunkMixin, QuotaFallbackMixin, ChatOpenAI):
    """中国电信天翼（TeleAI）通道：OpenAI 兼容，base_url 指向 api-maas.teleai.com.cn。

    与 TencentChatModel 同构：不降级（跨 provider 要同时换 base_url/api_key），
    但继承 QuotaFallbackMixin 拿到统一的 perf_trace / llm_usage 计量。

    差异在「关思考」：腾讯只有白名单模型认 thinking 参数，天翼现行模型认，
    所以 enable_thinking=False 会真的发出去（见 _thinking_extra_body）。

    这条通道对普通用户开放（第一条非百炼的公开通道），所以 key 耗尽/失效时报错
    会直接打到用户脸上，不会静默回落到百炼——「不降级」是刻意的一致口径。
    """

    fallback_models: List[str] = []

    base_temperature: Optional[float] = None
    base_enable_thinking: Optional[bool] = None


def _resolve_timeout(streaming: bool, timeout: int | None) -> int:
    if timeout is not None:
        return timeout
    # 流式场景下长回答本身就要时间，单独放宽
    return settings.llm_stream_timeout if streaming else settings.llm_request_timeout


def _needs_compatible_mode(model: str) -> bool:
    """该模型是否必须走百炼 OpenAI 兼容模式端点。"""
    return bool(model) and model in set(settings.llm_compatible_mode_models)


def _resolve_api_key() -> str:
    key = settings.dashscope_api_key or os.environ.get("DASHSCOPE_API_KEY") or ""
    if not key:
        raise ValueError(
            "兼容模式模型需要 DashScope API Key：请在 .env 或环境变量里配置 DASHSCOPE_API_KEY"
        )
    return key


def _resolve_tencent_api_key() -> str:
    key = settings.tencent_tokenhub_api_key or os.environ.get("TENCENT_TOKENHUB_API_KEY") or ""
    if not key:
        raise ValueError(
            "腾讯云 TokenHub 模型需要 API Key：请在 .env 或环境变量里配置 TENCENT_TOKENHUB_API_KEY"
        )
    return key


def _resolve_autoclaw_api_key(lane: str = "ollama") -> str:
    """AutoClaw 本地桥的 key（两条车道各自一份配置）。

    桥把 PROXY_KEY 置空（见 autoclaw-bridge/openai.js），不校验 Authorization；
    而 ChatOpenAI 要求 api_key 非空，所以没配时填一个占位值，不当成错误——
    这条通道的可用性只取决于本机桥是否在跑。
    """
    if lane == "llamacpp":
        key = settings.autoclaw_llamacpp_api_key or os.environ.get("AUTOCLAW_LLAMACPP_API_KEY") or ""
    else:
        key = settings.autoclaw_ollama_api_key or os.environ.get("AUTOCLAW_OLLAMA_API_KEY") or ""
    return key or "autoclaw-local"


def _resolve_teleai_api_key() -> str:
    key = settings.teleai_api_key or os.environ.get("TELEAI_API_KEY") or ""
    if not key:
        raise ValueError(
            "中国电信天翼（TeleAI）模型需要 API Key：请在 .env 或环境变量里配置 TELEAI_API_KEY"
        )
    return key


@lru_cache(maxsize=64)
def build_chat_llm(
    model: str,
    temperature: float = 0.7,
    top_p: float | None = None,
    streaming: bool = False,
    timeout: int | None = None,
    max_retries: int | None = None,
    enable_thinking: bool | None = None,
    max_tokens: int | None = None,
) -> ChatTongyi:
    """构造（或复用）一个带降级链的 LLM 客户端。

    客户端类型按 provider 自动选择：
    - settings.autoclaw_ollama_models → `AutoclawChatModel`（本机 18880 桥，不降级）；
    - settings.autoclaw_llamacpp_models → `AutoclawChatModel`（本机 18879 桥，不降级，
      模型 id 上的 `llamacpp/` 前缀在发请求前剥掉）；
    - settings.tencent_tokenhub_models → `TencentChatModel`（腾讯 TokenHub，不降级）；
    - settings.teleai_models → `TeleaiChatModel`（中国电信天翼，不降级，**对普通用户开放**）；
    - 命中 settings.llm_compatible_mode_models（或降级链上出现这类模型）
      → `CompatibleFallbackChatModel`（ChatOpenAI + 百炼兼容模式端点）；
    - 其余 → `FallbackChatModel`（ChatTongyi 原生端点，保持现网行为）。

    Args:
        model: 主模型名
        temperature: 采样温度
        top_p: 核采样参数；传 None 表示不设置，沿用服务端默认
        streaming: 是否主要用于流式调用，决定默认超时档位
        timeout: 单次请求超时秒数；None 时按 streaming 取配置值
        max_retries: 失败重试次数；None 时取 settings.llm_max_retries
        enable_thinking: 是否让模型先输出思考过程；None 沿用服务端默认。
            结构化判断类调用（面试评价/出题、评分、校验）建议传 False：
            实测同一 prompt 从 15.8–19.7s 降到 3.67s，且方差大幅收敛。
            百炼只对 qwen3 系生效；腾讯通道见 TENCENT_THINKING_DISABLED_MODELS，
            白名单外的模型关不掉（会自动抬高 max_tokens 下限兜底）；
            AutoClaw 本地桥的模型一律关不掉，传了也只是记一行日志。
        max_tokens: 输出 token 上限；None 不限制。用于兜住偶发的长篇输出，
            设值时要留足余量，截断会导致 JSON 解析失败。
    """
    provider = resolve_model_provider(model)
    fallbacks = [m for m in settings.llm_fallback_models if m != model]
    resolved_timeout = _resolve_timeout(streaming, timeout)
    resolved_retries = (
        max_retries if max_retries is not None else settings.llm_max_retries
    )

    if provider in (
        PROVIDER_TENCENT,
        PROVIDER_AUTOCLAW,
        PROVIDER_AUTOCLAW_LLAMACPP,
        PROVIDER_TELEAI,
    ):
        # 不降级（腾讯 2026-11-18 / AutoClaw 2026-11-29 / 天翼 2026-11-30 同一口径）。
        # 跨 provider 切换要同时换 base_url 与 api_key，而 QuotaFallbackMixin 只改写
        # model_name——硬接会把百炼的模型名发到腾讯网关，或者反过来。
        fallbacks = []
    elif provider == PROVIDER_DASHSCOPE_NATIVE:
        # 原生 ChatTongyi 只能调老模型：把这一代新模型从降级链里剔掉。
        # 放进链上也只会在切换时 400（url error 不在额度错误标记里，不会继续降级）。
        fallbacks = [
            m for m in fallbacks
            if not _needs_compatible_mode(m)
            and not _is_any_autoclaw_model(m)
            and not _is_teleai_model(m)
        ]
    else:
        # 百炼兼容通道：链上不能出现腾讯 / AutoClaw / 天翼模型（会被发到百炼网关）。
        fallbacks = [
            m for m in fallbacks
            if not _is_tencent_model(m)
            and not _is_any_autoclaw_model(m)
            and not _is_teleai_model(m)
        ]

    if enable_thinking is not None and provider == PROVIDER_DASHSCOPE_NATIVE:
        # 原生链路不认这个参数，静默忽略即可——老模型本来也不产生思考内容。
        logger.info("模型 %s 走原生链路，忽略 enable_thinking=%s", model, enable_thinking)

    if enable_thinking is not None and provider in (PROVIDER_AUTOCLAW, PROVIDER_AUTOCLAW_LLAMACPP):
        # 上游对三种关思考写法一律静默忽略（实测 2026-11-29），不传字段也不应有
        # 任何期待——这里只留一行日志，免得以后有人以为"传了没生效"是 bug。
        logger.info("模型 %s 走 AutoClaw 本地桥，思考关不掉，忽略 enable_thinking=%s", model, enable_thinking)

    effective_max_tokens = max_tokens
    if (
        provider == PROVIDER_TENCENT
        and enable_thinking is False
        and not _thinking_supported(model)
        and max_tokens is not None
        and max_tokens < settings.tencent_reasoning_min_max_tokens
    ):
        # 该模型关不掉思考，原 max_tokens 会被思考吃掉、正文为空
        # （实测 hy4 max_tokens=200 → finish=stop / out=190 / content=""）。
        # 未显式限长（None）时不动，否则会把简历 HTML 这类长输出截断。
        effective_max_tokens = settings.tencent_reasoning_min_max_tokens
        logger.info(
            "模型 %s 关闭思考无效，max_tokens 由 %s 抬高到 %s 以兜住正文",
            model,
            max_tokens,
            effective_max_tokens,
        )

    kwargs: dict = {
        "model": model,
        "temperature": temperature,
        "streaming": streaming,
        "max_retries": resolved_retries,
        "fallback_models": fallbacks,
    }
    if top_p is not None:
        kwargs["top_p"] = top_p
    if effective_max_tokens is not None:
        # 各条链路都认 max_tokens：ChatOpenAI 是显式字段，
        # ChatTongyi 则经 model_kwargs 透传给 dashscope.Generation.call
        kwargs["max_tokens"] = effective_max_tokens

    if provider == PROVIDER_AUTOCLAW:
        lane, base_url = "ollama", settings.autoclaw_ollama_base_url
    elif provider == PROVIDER_AUTOCLAW_LLAMACPP:
        lane, base_url = "llamacpp", settings.autoclaw_llamacpp_base_url
        # 前缀只在 job-copilot 侧用来区分车道，桥上不认识它
        kwargs["model"] = _autoclaw_upstream_model(model)
    else:
        lane, base_url = None, None

    if lane is not None:
        llm: Any = AutoclawChatModel(
            api_key=_resolve_autoclaw_api_key(lane),
            base_url=base_url,
            timeout=resolved_timeout,
            base_temperature=temperature,
            base_enable_thinking=enable_thinking,
            # 桥会把 stream_options.include_usage 透传给上游，实测最后一个分片带
            # usage（2026-11-29）；不开的话 langchain 只对 OpenAI 自家模型发这个
            # 字段，流式计量会全空。
            stream_usage=True if streaming else None,
            **kwargs,
        )
    elif provider == PROVIDER_TENCENT:
        llm = TencentChatModel(
            api_key=_resolve_tencent_api_key(),
            base_url=settings.tencent_tokenhub_base_url,
            timeout=resolved_timeout,
            base_temperature=temperature,
            base_enable_thinking=enable_thinking,
            # 腾讯网关支持 stream_options.include_usage（实测 hy4/hy3/hy4-flash/
            # minimax-m3.1-flash 会返回 usage；glm/deepseek-flash 直接忽略）。
            # 不显式打开的话 langchain 只对 OpenAI 自家模型发这个字段，流式计量会全空。
            stream_usage=True if streaming else None,
            **kwargs,
        )
    elif provider == PROVIDER_TELEAI:
        llm = TeleaiChatModel(
            api_key=_resolve_teleai_api_key(),
            base_url=settings.teleai_base_url,
            timeout=resolved_timeout,
            base_temperature=temperature,
            base_enable_thinking=enable_thinking,
            # 天翼网关支持 stream_options.include_usage：实测最后一帧（choices=[]）
            # 带完整 usage。不显式打开的话 langchain 只对 OpenAI 自家模型发这个字段，
            # 流式计量会全空。
            stream_usage=True if streaming else None,
            **kwargs,
        )
    elif provider == PROVIDER_DASHSCOPE_COMPAT:
        # 兼容模式对老模型同样可用，所以链上混排新老模型都不会切换失败。
        llm = CompatibleFallbackChatModel(
            api_key=_resolve_api_key(),
            base_url=settings.llm_compatible_base_url,
            timeout=resolved_timeout,
            base_temperature=temperature,
            base_enable_thinking=enable_thinking,
            **kwargs,
        )
    else:
        native_kwargs = {"request_timeout": resolved_timeout}
        kwargs.pop("max_tokens", None)  # 原生链路统一放 model_kwargs
        if effective_max_tokens is not None:
            native_kwargs["max_tokens"] = effective_max_tokens
        llm = FallbackChatModel(
            model_kwargs=native_kwargs,
            **kwargs,
        )
    # 采样参数按模型修正（例如 kimi-k3 只接受 temperature=1 且不支持 top_p）
    _apply_sampling_fixes(llm, model)
    return llm
