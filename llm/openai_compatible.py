"""
OpenAI 兼容 Provider 基类
============================================================

【为什么需要这个文件】

    在加豆包的时候发现一件事：

        DeepSeek        POST /chat/completions   Bearer
        豆包（火山方舟）  POST /chat/completions   Bearer
        Grok (xAI)      POST /chat/completions   Bearer

    三家的「形状」完全一样 —— 这是业界事实标准（OpenAI 兼容格式）。
    请求体都是 model/messages/temperature/max_tokens，
    响应体都是 choices[0].message.content + usage.{prompt,completion,total}_tokens。

    如果每家都复制一份，就会有 3 份几乎相同的 HTTP、解析、错误翻译代码。
    改一个 bug 要改三处，而且迟早会改漏其中一处。

    所以把「形状」抽到这里，「身份」留给子类。

【子类只需要回答这几个问题】

    · 我叫什么名字？                    name / PROVIDER_LABEL
    · 我的 base_url 默认是什么？         DEFAULT_BASE_URL
    · 我的默认模型是什么？               DEFAULT_MODEL
    · 我读哪个环境变量拿 Key？           DEFAULT_API_KEY_ENV
    · 我的错误码有没有特殊含义？          _extra_status_hint()

    就这些。DeepSeek 和豆包各自只需要 100 行左右。

【这里的名字里为什么带 openai】

    这是【协议名】，不是【厂商名】。
    就像「HTTP」不等于某一家公司 ——
    OpenAI 兼容格式已经是行业通用协议，用它的厂商远不止 OpenAI。

    所以这个类的存在不代表我们接了 OpenAI。
    Agent 层依然不认识任何厂商，包括 OpenAI。
"""

from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Union

from llm.base import (
    TOKEN_SOURCE_API,
    TOKEN_SOURCE_UNKNOWN,
    AuthenticationError,
    InvalidResponseError,
    LLMHTTPError,
    LLMProvider,
    LLMRequestError,
    LLMResponse,
    LLMTimeoutError,
    Message,
    RateLimitError,
    messages_have_images,
    normalize_messages,
)

from core.dsml import (
    DEFAULT_TOOL_CALL_FORMAT as _DEFAULT_TOOL_CALL_FORMAT,
    TOOL_CALL_FORMATS,
)
from core.logging_setup import get_logger  # noqa: E402

logger = get_logger(__name__)


# ============================================================
# 输出契约辅助（§四 / §五）
# ============================================================
#: 各家网关给「推理内容」用的字段名。
#:
#: DeepSeek 用 `reasoning_content`；另一些 OpenAI-compatible 网关
#: 用 `reasoning`。这里**只**做只读识别 —— 认识了也不代表能用它当 content。
REASONING_FIELDS = ("reasoning_content", "reasoning")


def _read_reasoning(message: Mapping[str, Any]) -> Optional[str]:
    """
    从返回体的 `message` 里读推理内容。

    🔒 **它只用于诊断，永远不会变成 content。**
       §五 明令禁止 `if not content: content = reasoning_content` ——
       推理与最终答复语义不同，前者是过程，后者是交付物。
       把过程写进 Workspace 会让下游 Agent 以为模型决定了什么。

    返回 None 表示「这次响应里没有推理内容」，与「推理内容为空串」区分开。
    """
    for field_name in REASONING_FIELDS:
        value = message.get(field_name)
        if isinstance(value, str):
            return value
    return None


# ============================================================
# HTTP 层
# ============================================================
@dataclass
class HTTPResult:
    """
    一次 HTTP 调用的结果。

    注意：4xx / 5xx 也走这个结构，不算「异常」。
    因为「服务器返回了 401」和「网络断了」是两件不同的事：
        前者我们拿到了明确的答案，应该按状态码分门别类地翻译；
        后者我们什么都没拿到。
    """

    status: int
    body: str = ""
    headers: Dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self) -> Any:
        """把 body 解析成 JSON。解析不了就抛 InvalidResponseError。"""
        try:
            return json.loads(self.body)
        except (json.JSONDecodeError, TypeError) as exc:
            preview = (self.body or "")[:200].replace("\n", " ")
            raise InvalidResponseError(
                f"返回体不是合法 JSON：{exc}\n"
                f"HTTP 状态：{self.status}\n"
                f"返回体开头：{preview!r}"
            ) from exc


# HTTP 调用的函数签名。
# 换成别的实现（比如以后换成 httpx）只要满足这个签名即可。
HTTPPost = Callable[
    [str, Mapping[str, Any], Mapping[str, str], float],
    HTTPResult,
]

#: 流式 HTTP 调用的签名。
#: on_line 接收 SSE 的每一行文本；实现方遵守与 HTTPPost 相同的异常约定。
HTTPStreamPost = Callable[
    [str, Mapping[str, Any], Mapping[str, str], float,
     Callable[[str], None]],
    HTTPResult,
]


def default_http_post(
    url: str,
    payload: Mapping[str, Any],
    headers: Mapping[str, str],
    timeout: float,
) -> HTTPResult:
    """
    用标准库发一个 JSON POST。

    约定（很重要，因为测试会照着这个约定来伪造）：
        · 拿到了 HTTP 响应（含 4xx/5xx）  → 返回 HTTPResult
        · 根本没拿到响应（超时/断网）      → 抛 LLMTimeoutError / LLMRequestError

    为什么用标准库而不是 requests / httpx？
        这个项目的原则是「能用标准库就不引第三方库」。
        一次 HTTPS POST 加 JSON 解析，urllib 完全够用。
        代价是代码稍微啰嗦，换来的是运行时第三方依赖为 0。
    """
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers=dict(headers),
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            return HTTPResult(
                status=int(response.status),
                body=body,
                headers={k: v for k, v in response.headers.items()},
            )

    except urllib.error.HTTPError as exc:
        # 服务端返回了错误状态码。把 body 读出来，方便翻译成有用的话。
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 读不出来就算了，不掩盖原始错误
            body = ""
        return HTTPResult(
            status=int(exc.code),
            body=body,
            headers={k: v for k, v in (exc.headers or {}).items()},
        )

    except urllib.error.URLError as exc:
        # URLError 常常把真正的超时包在 reason 里
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise LLMTimeoutError(f"请求超时（{timeout} 秒）") from exc
        raise LLMRequestError(f"网络错误：{exc.reason}") from exc

    except (socket.timeout, TimeoutError) as exc:
        raise LLMTimeoutError(f"请求超时（{timeout} 秒）") from exc

    except OSError as exc:
        raise LLMRequestError(f"网络错误：{exc}") from exc


def _set_response_read_timeout(response: Any, timeout: float) -> None:
    """把已建立连接的响应读取超时调整为流空闲超时（失败则保留原超时）。"""
    try:
        sock = response.fp.raw._sock
        sock.settimeout(float(timeout))
    except Exception:                                         # noqa: BLE001
        return


def default_http_post_stream(
    url: str,
    payload: Mapping[str, Any],
    headers: Mapping[str, str],
    timeout: float,
    on_line: Callable[[str], None],
    *,
    idle_timeout: Optional[float] = None,
) -> HTTPResult:
    """流式 POST：逐行把 SSE 文本交给 on_line。

    约定与 default_http_post 一致：
        · 2xx 读完流后返回 HTTPResult(status=2xx, body="")
        · 4xx / 5xx 读出错误体，返回 HTTPResult（不调用 on_line）
        · 没拿到响应（超时/断网）抛 LLMTimeoutError / LLMRequestError
    """
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers=dict(headers),
        method="POST",
    )

    stream_started = False
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            stream_started = True
            if idle_timeout is not None and float(idle_timeout) > 0:
                _set_response_read_timeout(response, float(idle_timeout))
            status = int(response.status)
            response_headers = {k: v for k, v in response.headers.items()}
            for raw_line in response:
                line = raw_line.decode("utf-8", errors="replace")
                on_line(line.rstrip("\r\n"))
            return HTTPResult(
                status=status,
                body="",
                headers=response_headers,
            )

    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 读不出来就算了，不掩盖原始错误
            body = ""
        return HTTPResult(
            status=int(exc.code),
            body=body,
            headers={k: v for k, v in (exc.headers or {}).items()},
        )

    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            if stream_started:
                idle = (
                    float(idle_timeout)
                    if idle_timeout is not None and float(idle_timeout) > 0
                    else timeout)
                raise LLMTimeoutError(
                    f"流式输出空闲超时（{idle:g} 秒未收到新数据）"
                ) from exc
            raise LLMTimeoutError(f"请求超时（{timeout} 秒）") from exc
        raise LLMRequestError(f"网络错误：{exc.reason}") from exc

    except (socket.timeout, TimeoutError) as exc:
        if stream_started:
            idle = (
                float(idle_timeout)
                if idle_timeout is not None and float(idle_timeout) > 0
                else timeout)
            raise LLMTimeoutError(
                f"流式输出空闲超时（{idle:g} 秒未收到新数据）"
            ) from exc
        raise LLMTimeoutError(f"请求超时（{timeout} 秒）") from exc

    except OSError as exc:
        raise LLMRequestError(f"网络错误：{exc}") from exc


class _StreamAccumulator:
    """把 OpenAI-compatible SSE chunks 聚合成一份完整响应 JSON。

    流式只改变「收到内容的时间」，不改变最终契约：
    上层仍然拿到同一个 LLMResponse（content / reasoning / tool_calls /
    usage / finish_reason）。
    """

    def __init__(self, on_delta: Callable[[Dict[str, Any]], None]):
        self._on_delta = on_delta
        self._content: list[str] = []
        self._reasoning: list[str] = []
        self._tool_calls: Dict[int, Dict[str, Any]] = {}
        self._usage: Optional[Mapping[str, Any]] = None
        self._model = ""
        self._finish_reason: Optional[str] = None
        self._done = False
        self.emitted_delta = False

    def _emit(self, delta: Dict[str, Any]) -> None:
        self.emitted_delta = True
        self._on_delta(delta)

    def feed_line(self, line: str) -> None:
        if self._done:
            return
        text = str(line or "").strip()
        if not text or text.startswith(":"):
            return
        if not text.startswith("data:"):
            return
        payload = text[5:].strip()
        if not payload:
            return
        if payload == "[DONE]":
            self._done = True
            return
        try:
            chunk = json.loads(payload)
        except (json.JSONDecodeError, TypeError) as exc:
            raise LLMRequestError(
                f"流式返回的 chunk 不是合法 JSON：{exc}；开头："
                f"{payload[:120]!r}"
            ) from exc
        if not isinstance(chunk, Mapping):
            raise LLMRequestError("流式返回的 chunk 顶层必须是对象")
        if "error" in chunk and not chunk.get("choices"):
            raise LLMRequestError(
                "流式返回错误：" + json.dumps(
                    chunk.get("error"), ensure_ascii=False))

        if chunk.get("model"):
            self._model = str(chunk["model"])
        usage = chunk.get("usage")
        if isinstance(usage, Mapping):
            self._usage = usage

        choices = chunk.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, Mapping):
                    continue
                delta = choice.get("delta")
                if isinstance(delta, Mapping):
                    self._consume_delta(delta)
                finish = choice.get("finish_reason")
                if finish is not None:
                    self._finish_reason = str(finish)

    def _consume_delta(self, delta: Mapping[str, Any]) -> None:
        content = delta.get("content")
        if isinstance(content, str) and content:
            self._content.append(content)
            self._emit({"type": "content_delta", "text": content})
        reasoning = _read_reasoning(delta)
        if reasoning:
            self._reasoning.append(reasoning)
            self._emit({"type": "reasoning_delta", "text": reasoning})
        raw_calls = delta.get("tool_calls")
        if isinstance(raw_calls, list):
            for raw_call in raw_calls:
                if not isinstance(raw_call, Mapping):
                    continue
                index = raw_call.get("index")
                try:
                    idx = int(index) if index is not None else 0
                except (TypeError, ValueError):
                    idx = 0
                entry = self._tool_calls.setdefault(idx, {
                    "id": "",
                    "type": "function",
                    "name": "",
                    "arguments": "",
                })
                if raw_call.get("id"):
                    entry["id"] = str(raw_call["id"])
                if raw_call.get("type"):
                    entry["type"] = str(raw_call["type"])
                function = raw_call.get("function")
                name_piece = ""
                arguments_piece = ""
                if isinstance(function, Mapping):
                    raw_name = function.get("name")
                    if isinstance(raw_name, str) and raw_name:
                        name_piece = raw_name
                        if not entry["name"]:
                            entry["name"] = raw_name
                    raw_args = function.get("arguments")
                    if raw_args is not None:
                        arguments_piece = str(raw_args)
                        entry["arguments"] += arguments_piece
                self._emit({
                    "type": "tool_call_delta",
                    "index": idx,
                    "id": str(raw_call.get("id") or ""),
                    "name": name_piece,
                    "arguments": arguments_piece,
                })

    def build(self, resolved_model: str) -> Dict[str, Any]:
        calls: list[Dict[str, Any]] = []
        for idx in sorted(self._tool_calls):
            entry = self._tool_calls[idx]
            if not entry["name"]:
                continue
            call: Dict[str, Any] = {
                "type": entry["type"] or "function",
                "function": {
                    "name": entry["name"],
                    "arguments": entry["arguments"],
                },
            }
            if entry["id"]:
                call["id"] = entry["id"]
            calls.append(call)
        message: Dict[str, Any] = {
            "role": "assistant",
            "content": "".join(self._content),
        }
        reasoning = "".join(self._reasoning)
        if reasoning:
            message["reasoning_content"] = reasoning
        if calls:
            message["tool_calls"] = calls
        return {
            "model": self._model or resolved_model,
            "choices": [{
                "index": 0,
                "message": message,
                "finish_reason": self._finish_reason,
            }],
            "usage": (
                dict(self._usage)
                if isinstance(self._usage, Mapping) else {}
            ),
        }


# ============================================================
# 基类
# ============================================================
class OpenAICompatibleProvider(LLMProvider):
    """
    OpenAI 兼容格式的 Provider 基类。

    子类必须覆盖：
        name                 配置里用的名字，比如 "deepseek"
        DEFAULT_BASE_URL     比如 "https://api.deepseek.com"
        DEFAULT_API_KEY_ENV  比如 "DEEPSEEK_API_KEY"

    子类通常还要覆盖：
        DEFAULT_MODEL
        PROVIDER_LABEL       错误信息里给人看的名字
    """

    name = "openai_compatible"
    requires_api_key = True

    # 给人看的名字，只用在错误提示里
    PROVIDER_LABEL = "这个模型服务"

    # 各家不同的默认值（子类覆盖）
    DEFAULT_BASE_URL = ""
    DEFAULT_MODEL = ""
    DEFAULT_API_KEY_ENV = "OPENAI_API_KEY"
    DEFAULT_BASE_URL_ENV = "OPENAI_BASE_URL"
    DEFAULT_MODEL_ENV = "OPENAI_MODEL"
    DEFAULT_CHAT_PATH = "/chat/completions"
    DEFAULT_TIMEOUT = 60.0
    #: 流式响应两行之间允许的最长空闲时间（秒）。超过即判定上游卡流。
    DEFAULT_STREAM_IDLE_TIMEOUT = 90.0

    # 模型名是不是必须由用户显式指定（没有合理的默认值）
    requires_explicit_model = False

    #: 🔴 Configuration System Refactor：这个 adapter **需不需要 base_url**。
    #:
    #: 与 `requires_api_key` 同一种手法 —— 由 **Provider 自己声明**，
    #: 让 `ConfigValidator` 不必在 `core/` 里硬编码 adapter 名字。
    #: OpenAI 兼容协议**必须**有端点，所以是 True；Mock 声明 False。
    requires_base_url = True

    #: 是否支持 OpenAI-compatible 流式响应（SSE）。
    supports_streaming = True

    def __init__(
        self,
        provider_config: Optional[Mapping[str, Any]] = None,
        default_model: str = "",
        http_post: Optional[HTTPPost] = None,
        api_key_override: Optional[str] = None,
        http_post_stream: Optional[HTTPStreamPost] = None,
    ):
        """
        参数：
            provider_config: config.yaml 里该 provider 那一段
            default_model:   兜底模型名
            http_post:       注入自定义 HTTP 实现（测试用）
            api_key_override: **已经解析好的** key

        【为什么是「已解析好的」而不是「credential 配置」】

            Provider **不应该**去理解 credential 配置的优先级规则 ——
            那是 `CredentialResolver` 的职责。
            Provider 只接受最终结果，于是「key 从哪来」这件事
            全项目只有**一个**地方定义（resolver）。

        🔒 注意它**仍然不读配置文件里的 key** ——
           传进来的是 resolver 的结果，不是让它自己去翻 config。
        """
        super().__init__(provider_config=provider_config, default_model=default_model)

        cfg = self.config

        # --- Key：只从环境变量读，绝不从配置文件读 ---
        # 存的是「环境变量的名字」，不是 key 本身。
        self.api_key_env = str(cfg.get("api_key_env") or self.DEFAULT_API_KEY_ENV)
        # 🔒 优先级：注入的（已由 CredentialResolver 解析）> 环境变量
        self._api_key = (
            api_key_override or os.environ.get(self.api_key_env, "")
        ).strip()

        # --- base_url：环境变量 > 配置 > 类默认值 ---
        self.base_url_env = str(cfg.get("base_url_env") or self.DEFAULT_BASE_URL_ENV)
        self.base_url = (
            os.environ.get(self.base_url_env, "").strip()
            or str(cfg.get("base_url") or self.DEFAULT_BASE_URL)
        ).rstrip("/")

        # --- model：环境变量 > 配置 > 构造参数 > 类默认值 ---
        self.model_env = str(cfg.get("model_env") or self.DEFAULT_MODEL_ENV)
        env_model = os.environ.get(self.model_env, "").strip()
        if env_model:
            self.default_model = env_model
        elif not self.default_model:
            self.default_model = self.DEFAULT_MODEL

        # --- 其它 ---
        # chat_path 做成可配置：万一某家的路径不一样，
        # 改配置就行，不用改代码。
        self.chat_path = str(cfg.get("chat_path") or self.DEFAULT_CHAT_PATH)
        self.timeout = float(cfg.get("timeout_seconds") or self.DEFAULT_TIMEOUT)
        idle_timeout = cfg.get("stream_idle_timeout_seconds")
        if idle_timeout is None:
            self.stream_idle_timeout = min(
                self.timeout, self.DEFAULT_STREAM_IDLE_TIMEOUT)
        else:
            try:
                self.stream_idle_timeout = max(0.0, float(idle_timeout))
            except (TypeError, ValueError):
                self.stream_idle_timeout = min(
                    self.timeout, self.DEFAULT_STREAM_IDLE_TIMEOUT)
        #: 超时重试次数（默认 1 次）。超时是少数**可重试**的错误；
        #: 第二次仍超时则交给上层标记 INTERRUPTED。
        self.timeout_retries = max(
            0, int(cfg.get("timeout_retries", 1) if cfg.get("timeout_retries") is not None else 1))
        #: 最近一次调用的认知预算状态（供 parse_response 回填到 LLMResponse）
        self._last_requested_budget: Optional[int] = None
        self._last_max_tokens: Optional[int] = None
        self._last_budget_clipped: Optional[str] = None

        # 请求体里 max_tokens 这个字段的名字。
        # 为什么要做成可配置？
        #     因为 OpenAI 新接口推出了 max_completion_tokens，
        #     有些模型只认新名字。这属于「会变的东西」，不该硬编码。
        self.max_tokens_field = str(
            cfg.get("max_tokens_field") or "max_tokens"
        )

        # 额外塞进请求体的字段（各家的小差异兜底用）
        extra_body = cfg.get("extra_body")
        self.extra_body: Dict[str, Any] = (
            dict(extra_body) if isinstance(extra_body, Mapping) else {}
        )

        # 额外请求头（例如 OpenCode Go 必须带 x-opencode-session）。
        # 🔒 这里只放路由 / 会话类 header；Authorization 永远只来自
        #    Credential，不允许被配置覆盖。
        extra_headers = cfg.get("extra_headers")
        self.extra_headers: Dict[str, str] = (
            {str(k): str(v) for k, v in extra_headers.items()}
            if isinstance(extra_headers, Mapping) else {}
        )
        #: 每请求会话 header 的名字（例如 Go 的 x-opencode-session）。
        #: 值由 `generate(..., llm_session_id=...)` 传入；静态 extra_headers
        #: 只能作为兜底，不能替代 per-conversation 会话。
        self.session_header = str(cfg.get("session_header") or "").strip()

        # 可替换的 HTTP 层
        self._http_post: HTTPPost = http_post or default_http_post
        self._http_post_stream: HTTPStreamPost = (
            http_post_stream or default_http_post_stream)
        #: 流式请求是否带 `stream_options.include_usage`。
        #: 缺少 usage 时 token 用量会是 unknown（不估算、不伪造）。
        self.stream_include_usage = bool(
            cfg.get("stream_include_usage", True))

        self.call_count = 0
        self.error_count = 0

    #: 这个 provider 在模型**没有声明** `tool_call_format` 时的默认值。
    #:
    #: 🔒 `deepseek` 子类把它设为 `dsml`（保持历史行为）；
    #:    通用 OpenAI 兼容层保持 `standard` —— 不能因为走代理
    #:    就把所有 DeepSeek / Qwen / Kimi / GLM 都当成 DSML。
    DEFAULT_TOOL_CALL_FORMAT = _DEFAULT_TOOL_CALL_FORMAT

    @classmethod
    def normalize_tool_call_format(cls, value: Any) -> str:
        """把配置值归一化；未知值退回该 provider 的安全默认值。"""
        fmt = str(value or "").strip().lower()
        if fmt in TOOL_CALL_FORMATS:
            return fmt
        return cls.DEFAULT_TOOL_CALL_FORMAT

    def _augment_response(
        self,
        response: "LLMResponse",
        message: Mapping[str, Any],
        tool_call_format: Optional[str] = None,
    ) -> "LLMResponse":
        """把厂商返回里的结构化工具调用转成中性形状。

        顺序是固定的：

            1. 标准 OpenAI `tool_calls` **永远优先**；
            2. 只有模型显式声明 `tool_call_format: dsml`、且没有标准调用时，
               才从 content 里恢复 DSML。

        🔒 DSML 是 **DeepSeek V4 系列**的标记，不是通用协议。
           同一个 OpenAI-compatible 代理可能同时承载 Qwen / Kimi / GLM，
           所以这里按**模型**判断，不按 provider 一刀切。
        """
        fmt = self.normalize_tool_call_format(tool_call_format)
        raw_calls = (
            message.get("tool_calls")
            if isinstance(message, Mapping) else None)
        calls = []
        if isinstance(raw_calls, list):
            for item in raw_calls:
                if not isinstance(item, Mapping):
                    continue
                fn = item.get("function")
                if not isinstance(fn, Mapping):
                    continue
                name = str(fn.get("name") or "").strip()
                args = fn.get("arguments")
                if not name or not isinstance(args, str):
                    continue
                call = {
                    "type": "function",
                    "function": {"name": name, "arguments": args},
                }
                if item.get("id"):
                    call["id"] = str(item["id"])
                calls.append(call)
        if calls:
            response.tool_calls = calls
            response.tool_calls_source = "api"
            return response

        if fmt != "dsml":
            return response

        # 只在真的需要时才加载 vendored DeepSeek parser。
        from llm.dsml import dsml_mode, parse_dsml_tool_calls

        result = parse_dsml_tool_calls(response.content)
        if not result.found:
            return response

        mode = dsml_mode()
        response.metadata["dsml"] = {
            "found": True,
            "parsed": bool(result.tool_calls),
            "count": len(result.tool_calls),
            "error": result.error,
            "mode": mode,
        }
        if result.tool_calls:
            response.tool_calls = result.tool_calls
            response.tool_calls_source = "dsml"
            if mode == "execute":
                # 解析成功后不再把内部标记投喂给下一轮/总结。
                response.content = result.content
        return response

    # ------------------------------------------------------------
    # 可用性
    # ------------------------------------------------------------
    @property
    def endpoint(self) -> str:
        """完整的请求地址。"""
        if not self.base_url:
            return ""
        return f"{self.base_url}{self.chat_path}"

    def is_available(self) -> bool:
        """
        这个端点**能不能发起调用**？

        🔒 判据 = 凭据 + 端点 + （若该 provider 声明了）端点级模型兜底。

        【`requires_explicit_model` 是什么】
            有些厂商（豆包 / 百炼）**没有普适的默认模型名** ——
            填接入点 ID 还是模型名取决于用户自己的账号。
            猜一个只会让人困惑，所以这些 provider 声明
            `requires_explicit_model = True`：**必须**在端点层
            给出一个兜底模型，否则宁可早报错。

            ⚠️ 这条策略是 provider 的**声明**，不是写死的全局规则 ——
               `deepseek` 声明 False（它有公认的默认模型）。

        🔒 真正「这次调用没有模型名」的情况在**调用时**另有一道检查
           （`generate()` 里的 `resolve_model()`），
           因为只有真的要用的时候才知道缺不缺。
        """
        if not (self._api_key and self.endpoint):
            return False
        if self.requires_explicit_model and not self.default_model:
            return False
        return True

    def unavailable_reason(self) -> Optional[str]:
        """
        说明为什么不能用。

        【安全提醒】绝对不要把 key 的值打出来。
        只说「哪个环境变量没设置」就足够了。
        """
        if not self._api_key:
            return self._missing_key_message()

        if self.requires_explicit_model and not self.default_model:
            return self._missing_model_message()

        if not self.endpoint:
            return "base_url 为空"

        return None

    def _missing_key_message(self) -> str:
        return (
            f"环境变量 {self.api_key_env} 未设置或为空。\n"
            f"请复制 .env.example 为 .env，然后填入你的 Key：\n"
            f"    cp .env.example .env\n"
            f"    # 编辑 .env，填入 {self.api_key_env}=<你的Key>\n"
            f"\n"
            f"（提示里故意不写 Key 的示例前缀 —— "
            f"否则密钥扫描工具会把提示文案误报成泄露。）"
        )

    def _missing_model_message(self) -> str:
        """
        ⚠️ 这条文案以前指的是 `llm.providers.<name>.model` 与
           `BAILIAN_MODEL` 之类的环境变量 —— **Configuration V1 之后
           这些路径都不存在了**，照着它去改配置只会白费功夫。
           现在指向真正生效的两个位置。
        """
        return (
            f"{self.PROVIDER_LABEL} 这次调用没有拿到模型名。\n"
            f"  正常路径：Agent 的 `agents.<id>.brain.model` 指向一个 "
            f"model profile，Runtime 会把它解析成真实 model id 传进来。\n"
            f"  端点级兜底（可选）：在 config/config.yaml 的 "
            f"`providers.{self.name}.default_model` 里填一个 profile 名。\n"
            f"  查看当前解析结果：./dev.sh config"
        )

    # ------------------------------------------------------------
    # 请求构造
    # ------------------------------------------------------------
    def build_payload(
        self,
        messages: Sequence[Mapping[str, Any]],
        model: str,
        temperature: float,
        max_tokens: int,
        supports_image_input: Optional[bool] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """
        把统一格式的 messages 变成厂商要的 JSON。

        单独抽成方法，是为了能被测试直接调用 ——
        不用真的发请求就能验证序列化对不对。

        🔒 图片能力由 provider 或当前 model profile 声明；
           两者都不支持时**明确拒绝**，不把 image part 静默丢掉。
        """
        allows_images = bool(
            getattr(self, "supports_image_input", False))
        if supports_image_input:
            allows_images = True
        if messages_have_images(messages) and not allows_images:
            raise LLMRequestError(
                f"provider {self.name!r} 不支持图片输入")
        payload: Dict[str, Any] = {
            "model": model,
            "messages": [dict(m) for m in messages],
            "temperature": temperature,
            self.max_tokens_field: max_tokens,
            # 明确不开流式：流式会让 usage 出现在最后一个 chunk 里，
            # 解析复杂得多，而本项目目前不需要。
            "stream": False,
        }

        # 配置里的额外字段（各家小差异的兜底）
        payload.update(self.extra_body)
        # 调用时传进来的额外字段优先级最高
        payload.update(extra)

        return payload

    def build_headers(
        self, *, session_id: str = "", stream: bool = False,
    ) -> Dict[str, str]:
        """构造请求头。Key 只在这里出现，不会进日志。"""
        headers = {
            "Content-Type": "application/json",
            "Accept": (
                "text/event-stream" if stream else "application/json"),
            # urllib 默认的 `Python-urllib/3.x` 会被部分网关的
            # Cloudflare 规则拦成 403 / error code 1010（OpenCode Zen
            # 实测如此）。显式 UA 既能让网关正常路由，也方便对方识别。
            "User-Agent": "AIEOS/0.2",
            "Authorization": f"Bearer {self._api_key}",
        }
        for name, value in self.extra_headers.items():
            if name.strip().lower() in {"authorization", "x-api-key",
                                        "api-key"}:
                # 认证头只能来自 Credential，不能写进普通配置。
                continue
            headers[name] = value
        # 动态会话头优先级高于静态 extra_headers：同一个 provider 实例
        # 会被多个 Agent / Task 共享，静态值不能代表“当前对话”。
        if self.session_header and session_id:
            headers[self.session_header] = str(session_id)
        return headers

    # ------------------------------------------------------------
    # 响应解析
    # ------------------------------------------------------------
    @staticmethod
    def _read_usage(
        raw_usage: Any,
    ) -> tuple[Optional[int], Optional[int], Optional[int], Dict[str, Any]]:
        """
        从 usage 字段里读 token 数。

        返回值：(输入, 输出, 总计, 备注)

        【核心规则】API 没给的字段就返回 None，绝不瞎猜。
            因为 token 在这个项目里要换钱，
            把猜测当事实会让账永远对不上。

        唯一允许的「推导」：如果 API 给了输入和输出但没给总计，
        那总计 = 输入 + 输出。这是精确算术，不是估算。
        """
        notes: Dict[str, Any] = {}

        if not isinstance(raw_usage, Mapping):
            notes["usage_missing"] = True
            return None, None, None, notes

        def _as_int(value: Any) -> Optional[int]:
            if value is None or isinstance(value, bool):
                return None
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        input_tokens = _as_int(raw_usage.get("prompt_tokens"))
        output_tokens = _as_int(raw_usage.get("completion_tokens"))
        total_tokens = _as_int(raw_usage.get("total_tokens"))

        if (
            total_tokens is None
            and input_tokens is not None
            and output_tokens is not None
        ):
            total_tokens = input_tokens + output_tokens
            notes["total_derived"] = "total_tokens 由 输入+输出 精确相加得出"

        if input_tokens is None and output_tokens is None and total_tokens is None:
            notes["usage_missing"] = True

        return input_tokens, output_tokens, total_tokens, notes

    @staticmethod
    def _read_cache_usage(raw_usage: Any) -> Dict[str, Any]:
        """读取缓存 / 计费字段；缺失一律 None，不猜。

        OpenCode 的权威字段：
            usage.opencode.tokens.cache_read
            usage.opencode.tokens.cache_write_5m / cache_write_1h
            usage.opencode.allowance
            usage.opencode.billing_source
            usage.cost
        兼容 OpenAI / Anthropic 的常见字段作为 fallback。
        """
        result: Dict[str, Any] = {
            "cache_read_tokens": None,
            "cache_write_tokens": None,
            "provider_cost_usd": None,
            "allowance_usd": None,
            "billing_source": "",
        }
        if not isinstance(raw_usage, Mapping):
            return result

        def _int(value: Any) -> Optional[int]:
            if value is None or isinstance(value, bool):
                return None
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        def _float(value: Any) -> Optional[float]:
            if value is None or isinstance(value, bool):
                return None
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        opencode = raw_usage.get("opencode")
        if isinstance(opencode, Mapping):
            tokens = opencode.get("tokens")
            if isinstance(tokens, Mapping):
                result["cache_read_tokens"] = _int(tokens.get("cache_read"))
                writes = [
                    _int(tokens.get("cache_write_5m")),
                    _int(tokens.get("cache_write_1h")),
                ]
                known_writes = [value for value in writes if value is not None]
                if known_writes:
                    result["cache_write_tokens"] = sum(known_writes)
            result["allowance_usd"] = _float(opencode.get("allowance"))
            result["billing_source"] = str(
                opencode.get("billing_source") or "")
            result["provider_cost_usd"] = _float(raw_usage.get("cost"))

        details = raw_usage.get("prompt_tokens_details")
        if (
            result["cache_read_tokens"] is None
            and isinstance(details, Mapping)
        ):
            result["cache_read_tokens"] = _int(details.get("cached_tokens"))
        if result["cache_read_tokens"] is None:
            result["cache_read_tokens"] = _int(
                raw_usage.get("cache_read_input_tokens"))
        if result["cache_write_tokens"] is None:
            result["cache_write_tokens"] = _int(
                raw_usage.get("cache_creation_input_tokens"))
        if result["provider_cost_usd"] is None:
            result["provider_cost_usd"] = _float(raw_usage.get("cost"))
        return result

    #: 🔒 Cognitive Budget 的结构边界。
    #:    Agent **不能**要求低于 MIN（那几乎必然截断）或高于 MAX
    #:    （那会绕过部署侧的成本与超时控制）。Runtime 裁剪，不协商。
    MIN_COGNITIVE_BUDGET = 256
    MAX_COGNITIVE_BUDGET = 65536

    @staticmethod
    def _as_budget_int(value: Any) -> Optional[int]:
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def clip_cognitive_budget(
        cls, requested: Any, fallback: Optional[int],
    ) -> tuple:
        """
        把 Agent 请求的认知预算裁剪成一个合法的 `max_tokens`。

        返回 `(effective_max_tokens, clipped_reason_or_None)`。

        🔒 裁剪理由是**结构**的，不是「你该省着点用」：
            · 低于 MIN → 会几乎必然截断 → 抬到 MIN
            · 高于 MAX / hard limit → 绕过部署侧控制 → 压到 MAX
        """
        want = cls._as_budget_int(requested)
        base = cls._as_budget_int(fallback)

        if want is None:
            # 🔒 没有 Agent 请求 → 原样使用调用方的 `max_tokens`。
            #    这里**不**套 MIN：直接调用 Provider 的小请求（例如
            #    `max_tokens=16` 的连通性测试）必须保持 16。
            return base, None
        if want < cls.MIN_COGNITIVE_BUDGET:
            return cls.MIN_COGNITIVE_BUDGET, "below_min"

        # 🔴 顺序很重要：先把请求压到 Provider 的结构上限，
        #    再和调用方的硬上限比较。否则 requested=99999 + cap=16384
        #    会返回 32768 —— **越过调用方上限**。
        clipped = None
        if want > cls.MAX_COGNITIVE_BUDGET:
            want = cls.MAX_COGNITIVE_BUDGET
            clipped = "above_max"
        if base is not None:
            # 调用方上限本身也不能越过 Provider 的 MAX。
            base = min(base, cls.MAX_COGNITIVE_BUDGET)
            if want > base:
                return base, "above_caller_limit"
        return want, clipped

    def parse_response(
        self,
        result: HTTPResult,
        model: str,
        latency_ms: float,
        *,
        tool_call_format: Optional[str] = None,
    ) -> LLMResponse:
        """
        把厂商的返回 JSON 转成统一的 LLMResponse。

        这是「厂商适配」第二处，也是最重要的一处。
        上游（Brain / Agent）永远不会看到厂商的 JSON 结构。
        """
        data = result.json()

        if not isinstance(data, Mapping):
            raise InvalidResponseError(
                f"返回体顶层必须是对象，实际是 {type(data).__name__}"
            )

        # --- 有些网关会把错误塞在 HTTP 200 里 ---
        if "error" in data and not data.get("choices"):
            raise LLMRequestError(self._describe_api_error(data.get("error")))

        # --- choices ---
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise InvalidResponseError(
                "返回体里没有 choices，或 choices 是空的。\n"
                f"实际返回的顶层字段：{sorted(data.keys())}"
            )

        first_choice = choices[0]
        if not isinstance(first_choice, Mapping):
            raise InvalidResponseError("choices[0] 不是对象")

        message = first_choice.get("message")
        if not isinstance(message, Mapping):
            raise InvalidResponseError("choices[0].message 缺失或不是对象")

        content = message.get("content")
        raw_tool_calls = message.get("tool_calls")
        has_tool_calls = (
            isinstance(raw_tool_calls, list) and bool(raw_tool_calls))
        if content is None:
            # 🔒 字段**缺失 / 为 null** 与「空字符串」是两件不同的事：
            #
            #      content=""    → 结构合法，但**没有产出** → EMPTY_CONTENT
            #      content 缺失  → 结构不对 → 明确失败（不猜、不补）
            #
            #    §六 Case C / Case D 允许这里是一个「等价的明确失败状态」。
            #    这样处理是刻意的：如果把它降级成一个普通的空产出，
            #    一个坏掉的网关就会伪装成「模型今天没说话」。
            #
            #    ⚠️ 特别注意：这里**不看** `reasoning_content`。
            #       有推理字段**不能**让一个缺失的 content 变成合法。
            #
            #    ✅ 原生 Tool Calling 例外：assistant 带 tool_calls 时，
            #       content 为 null 是合法协议形状（正文为空，调用工具）。
            if not has_tool_calls:
                raise InvalidResponseError(
                    "choices[0].message.content 缺失（或为 null）。\n"
                    f"message 里实际有的字段：{sorted(message.keys())}\n"
                    "注意：`reasoning_content` **不能**代替 content —— "
                    "推理与最终答复语义不同。"
                )
            content = ""

        # --- 推理内容（诊断用，**永远不是** content）---
        #
        # 🔒 §五：允许用于 Provider 诊断 / telemetry / 实验记录，
        #    禁止 `if not content: content = reasoning_content` 这类修法。
        #    所以它走**独立字段**，绝不与 content 拼接或回填。
        reasoning = _read_reasoning(message)

        # --- usage ---
        input_tokens, output_tokens, total_tokens, notes = self._read_usage(
            data.get("usage")
        )
        cache_usage = self._read_cache_usage(data.get("usage"))
        token_source = (
            TOKEN_SOURCE_API if total_tokens is not None else TOKEN_SOURCE_UNKNOWN
        )

        if notes.get("usage_missing"):
            notes["warning"] = (
                "API 没有返回 usage，因此 token 用量标记为 unknown。"
                "这里【没有】用估算值顶替 —— 请以 None 为准。"
            )

        response = LLMResponse(
            content=str(content),
            provider=self.name,
            # 响应模型 = API 回显的那个（事实）
            model=str(data.get("model") or model),
            # 🔴 请求模型 = 我们实际发出去的那个。二者分开记，绝不互相覆盖。
            requested_model=str(model),
            requested_cognitive_budget=getattr(
                self, "_last_requested_budget", None),
            actual_max_tokens=self._last_max_tokens,
            budget_clipped=self._last_budget_clipped,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            cache_read_tokens=cache_usage["cache_read_tokens"],
            cache_write_tokens=cache_usage["cache_write_tokens"],
            provider_cost_usd=cache_usage["provider_cost_usd"],
            allowance_usd=cache_usage["allowance_usd"],
            billing_source=cache_usage["billing_source"],
            token_source=token_source,
            latency_ms=latency_ms,
            raw_response=dict(data),
            finish_reason=(
                str(first_choice.get("finish_reason"))
                if first_choice.get("finish_reason") is not None
                else None
            ),
            reasoning=reasoning,
            simulated=False,
            metadata={
                "endpoint": self.endpoint,
                "usage_notes": notes,
            },
        )

        # 厂商特有的后处理（例如按模型声明的 DSML 恢复）。
        # 🔒 默认只读标准 `tool_calls`；子类只能在这里**补充中性事实**，
        #    不能改业务语义。
        response = self._augment_response(
            response, message, tool_call_format=tool_call_format)

        # ============================================================
        # 🔒 §七：「空 content」不许悄悄成功
        # ============================================================
        #
        #   实测（commit 6322092）：`novel_world_builder` 连续 4 轮
        #   content 为空、每轮仍烧掉约 4300 output token，
        #   而日志里它看起来只是「这个 Agent 没动手」。
        #
        #   EMPTY_CONTENT **不是**异常 —— 调用确实成功了、钱确实花了。
        #   所以这里不抛错，但必须发出**可见的告警**，
        #   否则同一个 Bug 会第三次悄悄溜过去。
        #
        #   ⚠️ 注意：**不动成本记账**。token 已经在上面的 usage 里，
        #      记账是 recorder / economy 的事，Provider 无权冲销。
        if not response.has_valid_content:
            logger.warning(
                "LLM 空产出（EMPTY_CONTENT）：provider=%s model=%s "
                "finish_reason=%s output_tokens=%s reasoning_chars=%d。"
                "这次调用**消耗了真实 token，但没有可用的生产内容** ——"
                "不要把它记成「Agent 没有生产」或「Agent 消极怠工」。",
                self.name, response.model, response.finish_reason,
                response.output_tokens, len(reasoning or ""),
            )
            response.metadata["empty_content"] = {
                "reasoning_chars": len(reasoning or ""),
                "finish_reason": response.finish_reason,
                "output_tokens": response.output_tokens,
                "hint": (
                    "推理模型把输出预算用在 reasoning_content 上时，"
                    "content 会是空字符串。"
                ),
            }

        return response

    # ------------------------------------------------------------
    # 错误翻译
    # ------------------------------------------------------------
    @staticmethod
    def _describe_api_error(error: Any) -> str:
        """把返回体里的 error 字段拼成一句人话。"""
        if isinstance(error, Mapping):
            message = error.get("message") or error.get("msg") or str(dict(error))
            code = error.get("code") or error.get("type")
            return f"API 返回错误：{message}" + (f"（code={code}）" if code else "")
        return f"API 返回错误：{error}"

    def _extra_status_hint(self, status: int) -> str:
        """
        子类可以覆盖这个方法，给某个状态码补充「人话解释」。

        为什么需要这个钩子？
            同一个状态码在不同厂商那里含义不完全一样，
            而且对用户来说「下一步该做什么」也不一样。

            比如 404：
                DeepSeek  → 请求路径不对（多半是我们自己的问题）
                豆包      → 推理接入点不存在（多半是用户 model 填错了）

            后者要给出「去哪儿找正确的接入点 ID」，前者不用。
        """
        return ""

    def _scrub(self, text: str) -> str:
        """
        把文本里的 API Key 抹掉。

        【为什么必须有这个】

            错误信息会被写进日志、写进数据库、甚至显示给用户。
            如果某一天某个环节不小心把请求头或 key 拼进了消息里，
            没有这一层，key 就会永久留在日志和 llm_calls 表里。

            这是防御性的 —— 正常情况下 key 根本不会出现在错误文本里。
            但泄露一次就够麻烦了，宁可多这一道。
        """
        if not text:
            return text

        scrubbed = text

        if self._api_key:
            scrubbed = scrubbed.replace(self._api_key, "***REDACTED***")
            scrubbed = scrubbed.replace(
                f"Bearer {self._api_key}", "Bearer ***REDACTED***"
            )

        return scrubbed

    def _raise_for_status(self, result: HTTPResult) -> None:
        """把 HTTP 错误码翻译成项目统一的异常体系。"""
        status = result.status
        snippet = self._scrub((result.body or "")[:300].replace("\n", " "))
        extra = self._extra_status_hint(status)
        label = self.PROVIDER_LABEL
        tail = f"\n{extra}" if extra else ""

        if status in (401, 403):
            raise AuthenticationError(
                f"{label} 鉴权失败（HTTP {status}）。\n"
                f"通常是这几种原因：\n"
                f"  · {self.api_key_env} 的值不对或已失效\n"
                f"  · Key 前后有空格或换行\n"
                f"  · Key 被撤销了\n"
                f"重试没有意义，请检查环境变量。{tail}\n"
                f"返回体：{snippet}"
            )

        if status == 429:
            raise RateLimitError(
                f"{label} 限流或配额用尽（HTTP 429）。\n"
                f"稍等一会儿再试通常有效。{tail}\n"
                f"返回体：{snippet}"
            )

        if status == 402:
            raise LLMHTTPError(
                f"{label} 账户余额不足（HTTP 402）。\n"
                f"请去对应平台充值。{tail}\n"
                f"返回体：{snippet}",
                status_code=status,
            )

        if status == 400:
            raise LLMHTTPError(
                f"请求被 {label} 拒绝（HTTP 400）。\n"
                f"常见原因：上下文超长、参数非法、模型名不对。{tail}\n"
                f"返回体：{snippet}",
                status_code=status,
            )

        if status == 404:
            raise LLMHTTPError(
                f"{label} 说找不到资源（HTTP 404）。\n"
                f"常见原因：模型名/接入点 ID 写错、base_url 不对。{tail}\n"
                f"返回体：{snippet}",
                status_code=status,
            )

        if 500 <= status < 600:
            raise LLMHTTPError(
                f"{label} 服务端错误（HTTP {status}）。\n"
                f"这是对方的问题，稍后重试通常有效。{tail}\n"
                f"返回体：{snippet}",
                status_code=status,
            )

        raise LLMHTTPError(
            f"{label} 返回了意外的状态码（HTTP {status}）。{tail}\n"
            f"返回体：{snippet}",
            status_code=status,
        )

    # ------------------------------------------------------------
    # 生成
    # ------------------------------------------------------------
    def generate(
        self,
        messages: Union[str, Sequence[Message], None] = None,
        system: Optional[str] = None,
        model: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        **kwargs: Any,
    ) -> LLMResponse:
        """
        调一次 API，返回统一的 LLMResponse。

        签名和 LLMProvider 基类完全一致 ——
        所以 Brain 和 Agent 完全不知道这次调用是哪一家。
        """
        if not self._api_key:
            raise AuthenticationError(self.unavailable_reason() or "缺少 API Key")

        resolved_model = self.resolve_model(model)
        if not resolved_model:
            raise LLMRequestError(self._missing_model_message())

        normalized = normalize_messages(messages, system=system)

        # ============================================================
        # 🔴 Cognitive Budget V1：Agent 请求的认知预算 → max_tokens
        # ============================================================
        #
        #   Agent 可以在一次认知运行里提出 `requested_cognitive_budget`。
        #   **Runtime 负责裁剪**（最小值 / 最大值 / Provider hard limit）——
        #   这是**结构规则**，不是 Agent 策略。
        #
        #   🔒 明令禁止：AIC balance → max_tokens 的自动换算。
        #      `max_tokens` 是**上限**，不是 Agent 必须消耗的 token 数。
        requested_budget = kwargs.pop("requested_cognitive_budget", None)
        # 会话 ID 只用于请求头，绝不进入 payload。
        llm_session_id = str(kwargs.pop("llm_session_id", "") or "").strip()
        # 当前 model profile 的图片能力；只参与本地校验，不进入 payload。
        model_supports_images = bool(
            kwargs.pop("supports_image_input", False))
        # 当前 model profile 的工具调用格式；只参与响应后处理，不进入 payload。
        tool_call_format = kwargs.pop("tool_call_format", None)
        # 流式增量回调：只用于实时展示，不改变最终 LLMResponse 契约。
        on_stream_delta = kwargs.pop("on_stream_delta", None)
        streaming = (
            callable(on_stream_delta)
            and bool(getattr(self, "supports_streaming", False))
        )
        effective_tokens, clipped = self.clip_cognitive_budget(
            requested_budget, max_tokens)
        self._last_requested_budget = self._as_budget_int(requested_budget)
        self._last_max_tokens = effective_tokens
        self._last_budget_clipped = clipped
        if clipped:
            # 🔒 这是**结构事实**，不是错误：Agent 下一轮会看到
            #    requested / actual / clipped_reason，自行决定是否调整。
            logger.info(
                "认知预算被裁剪：provider=%s requested=%s actual=%s "
                "reason=%s",
                self.name, self._last_requested_budget,
                self._last_max_tokens, clipped)

        # 🔒 思考模式是 **Provider 能力**，不是 Agent 层的厂商判断。
        #    不支持的 provider 在这里安静地丢掉这些字段，而不是
        #    把未知字段发给厂商换一个 400。
        if not getattr(self, "supports_thinking", False):
            kwargs.pop("thinking", None)
        if not getattr(self, "supports_reasoning_effort", False):
            kwargs.pop("reasoning_effort", None)

        payload = self.build_payload(
            messages=normalized,
            model=resolved_model,
            temperature=temperature,
            max_tokens=effective_tokens,
            supports_image_input=model_supports_images,
            **kwargs,
        )
        if streaming:
            payload["stream"] = True
            if self.stream_include_usage:
                options = payload.get("stream_options")
                options = (
                    dict(options) if isinstance(options, Mapping) else {})
                options["include_usage"] = True
                payload["stream_options"] = options
        headers = self.build_headers(
            session_id=llm_session_id, stream=streaming)

        emitted_delta = False

        def _emit_delta(delta: Dict[str, Any]) -> None:
            nonlocal emitted_delta
            emitted_delta = True
            try:
                on_stream_delta(delta)
            except Exception as exc:                          # noqa: BLE001
                # 展示回调失败不能让模型调用失败。
                logger.warning(
                    "on_stream_delta 回调失败：%s: %s",
                    type(exc).__name__, exc)

        def _attempt_http() -> HTTPResult:
            if not streaming:
                return self._http_post(
                    self.endpoint, payload, headers, self.timeout)
            accumulator = _StreamAccumulator(_emit_delta)
            if self._http_post_stream is default_http_post_stream:
                stream_result = self._http_post_stream(
                    self.endpoint, payload, headers, self.timeout,
                    accumulator.feed_line,
                    idle_timeout=self.stream_idle_timeout)
            else:
                stream_result = self._http_post_stream(
                    self.endpoint, payload, headers, self.timeout,
                    accumulator.feed_line)
            if not stream_result.ok:
                return stream_result
            data = accumulator.build(resolved_model)
            return HTTPResult(
                status=stream_result.status,
                body=json.dumps(data, ensure_ascii=False),
                headers=stream_result.headers,
            )

        started = time.perf_counter()
        try:
            try:
                result = _attempt_http()
            except LLMTimeoutError:
                if self.timeout_retries < 1 or (
                        streaming and emitted_delta):
                    raise
                logger.warning(
                    "LLM 请求超时，重试一次：provider=%s timeout=%ss",
                    self.name, self.timeout)
                result = _attempt_http()
        except LLMRequestError as exc:
            # ⚠️ **实测抓到的泄露点**：
            #    以前这里直接 `raise` —— 如果 HTTP 层把 key 拼进了消息
            #    （连接失败的 URL / 头部回显等），这个 key 会**原样**
            #    进日志、进 llm_calls 表、进 CLI。
            #    任务书 §12.4 明确要求「错误信息里不能出现 key」。
            self.error_count += 1
            scrubbed = self._scrub(str(exc))
            if scrubbed != str(exc):
                raise LLMRequestError(scrubbed) from exc
            raise
        except Exception as exc:  # noqa: BLE001
            # 任何没预料到的异常也统一进异常体系，
            # 免得 Agent 层看到 urllib / socket 这种东西。
            self.error_count += 1
            raise LLMRequestError(
                f"调用 {self.PROVIDER_LABEL} 时发生未预期的错误："
                f"{type(exc).__name__}: {self._scrub(str(exc))}"
            ) from exc

        latency_ms = (time.perf_counter() - started) * 1000.0

        if not result.ok:
            self.error_count += 1
            self._raise_for_status(result)

        try:
            response = self.parse_response(
                result, resolved_model, latency_ms,
                tool_call_format=tool_call_format)
        except LLMRequestError:
            self.error_count += 1
            raise
        except Exception as exc:  # noqa: BLE001
            self.error_count += 1
            raise InvalidResponseError(
                f"解析 {self.PROVIDER_LABEL} 返回时出错：{type(exc).__name__}: "
                f"{self._scrub(str(exc))}"
            ) from exc

        response.llm_session_id = llm_session_id
        self.call_count += 1
        return response

    # ------------------------------------------------------------
    def describe(self) -> Dict[str, Any]:
        """
        自述。

        【安全】这里【只报告 key 是否存在】，绝不报告 key 的内容。
        """
        info = super().describe()
        info.update(
            {
                "base_url": self.base_url,
                "endpoint": self.endpoint,
                "api_key_env": self.api_key_env,
                "api_key_configured": bool(self._api_key),
                "timeout_seconds": self.timeout,
                "max_tokens_field": self.max_tokens_field,
                "calls": self.call_count,
                "errors": self.error_count,
                "real_http": self._http_post is default_http_post,
            }
        )
        return info
