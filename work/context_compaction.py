"""内置 Work 引擎的上下文压缩工具。

职责边界：

    ToolLoop           : 决定何时触发压缩、调用摘要模型、写事件
    本模块             : token 估算、触发判断、旧消息切分、摘要消息重建

🔒 压缩只改变本次 Work run 的对话历史，不修改 Task / Workspace / 记忆。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Sequence

from llm.base import estimate_messages_tokens

COMPACTION_SYSTEM_PROMPT = """你是 AIEOS 内置 Work 引擎的上下文压缩助手。
请把下面的旧对话压缩成可继续工作的摘要：
- 保留任务目标、约束、已完成修改、涉及的文件路径与关键结论；
- 保留失败的尝试、待解决问题和重要工具结果；
- 不编造未发生的事实；
- 不要调用工具，不要修改文件，只输出摘要文本。"""

COMPACTION_PREFIX = (
    "[上下文压缩摘要]\n"
    "（这是系统对较早对话的压缩摘要，不是新的用户指令；"
    "请基于它继续完成当前任务。）\n"
)


@dataclass
class CompactionResult:
    compacted: bool = False
    messages: List[Dict[str, Any]] | None = None
    summary: str = ""
    before_tokens: int = 0
    after_tokens: int = 0
    fallback: bool = False
    reason: str = ""
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "compacted": self.compacted,
            "summary": self.summary,
            "before_tokens": self.before_tokens,
            "after_tokens": self.after_tokens,
            "fallback": self.fallback,
            "reason": self.reason,
            "error": self.error,
        }


def should_compact(
    context_tokens: int,
    context_window: int,
    remaining_percent: int,
) -> bool:
    """上下文剩余比例低于阈值时返回 True。

    例：context_window=100, remaining_percent=30
    → 已用 70 时触发压缩。
    """
    window = int(context_window or 0)
    percent = int(remaining_percent or 0)
    if window <= 0 or percent <= 0:
        return False
    used = max(0, int(context_tokens or 0))
    remaining = max(0, window - used)
    # used >= window * (1 - percent / 100)
    return used * 100 >= window * (100 - min(percent, 100))


def estimate_context_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    return estimate_messages_tokens(messages)


def _clip_text(text: Any, limit: int) -> str:
    value = str(text or "")
    if limit <= 0 or len(value) <= limit:
        return value
    return value[:limit] + f"\n（已截断，原长 {len(value)} 字符）"


def serialize_messages_for_summary(
    messages: Sequence[Mapping[str, Any]],
    *,
    per_message_chars: int = 4000,
    max_chars: int = 120000,
) -> str:
    """把旧消息序列化成摘要模型可读的文本。"""
    parts: List[str] = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "")
        content = _clip_text(message.get("content"), per_message_chars)
        if role == "user":
            parts.append(f"[User]:\n{content}")
        elif role == "assistant":
            if content:
                parts.append(f"[Assistant]:\n{content}")
            tool_calls = message.get("tool_calls")
            if tool_calls:
                try:
                    calls_text = _clip_text(
                        repr(tool_calls), per_message_chars)
                except Exception:                             # noqa: BLE001
                    calls_text = _clip_text(tool_calls, per_message_chars)
                parts.append(f"[Assistant tool calls]:\n{calls_text}")
        elif role == "tool":
            name = str(message.get("name") or "tool")
            parts.append(f"[Tool result: {name}]:\n{content}")
        elif role == "system":
            parts.append(f"[System]:\n{content}")
        else:
            parts.append(f"[{role or 'message'}]:\n{content}")
    text = "\n\n".join(parts)
    if max_chars > 0 and len(text) > max_chars:
        # 保留后面（较新）的内容，避免摘要输入本身超过上下文。
        keep = max_chars
        head = max_chars // 4
        tail = keep - head
        text = (
            text[:head]
            + f"\n\n（中间 {len(text) - head - tail} 字符已截断）\n\n"
            + text[-tail:]
        )
    return text


def _fallback_summary(
    old_messages: Sequence[Mapping[str, Any]],
    *,
    max_chars: int = 4000,
) -> str:
    transcript = serialize_messages_for_summary(
        old_messages, per_message_chars=1000, max_chars=max_chars)
    if not transcript.strip():
        return "（较早对话已省略，没有可提取的文本摘要。）"
    return _clip_text(transcript, max_chars)


def _split_recent_start(
    messages: Sequence[Mapping[str, Any]],
    keep_recent_tokens: int,
) -> int:
    """从末尾向前保留最近消息；返回 recent 在 messages 中的起始下标。"""
    if len(messages) <= 1:
        return len(messages)
    budget = max(1, int(keep_recent_tokens or 20000))
    total = 0
    start = len(messages)
    for index in range(len(messages) - 1, 0, -1):
        token = estimate_messages_tokens([messages[index]])
        if start < len(messages) and total + token > budget:
            break
        total += token
        start = index
        if total >= budget:
            break
    # 不能从 tool 消息开始：必须连同前面的 assistant(tool_calls) 一起保留。
    while start > 1 and str(messages[start].get("role") or "") == "tool":
        start -= 1
    return max(1, start)


def compact_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    summarize: Callable[[str], str],
    context_window: int = 600000,
    keep_recent_tokens: int = 20000,
    max_summary_chars: int = 12000,
) -> CompactionResult:
    """压缩旧消息，返回重建后的消息列表。

    - 始终保留第一条初始消息；
    - 保留最近 keep_recent_tokens 内的完整消息；
    - 中间旧消息由 summarize 生成摘要；
    - 摘要失败时使用截断的旧消息文本兜底，不中断任务。
    """
    items = [dict(item) for item in (messages or ())]
    before_tokens = estimate_messages_tokens(items)
    if len(items) <= 2:
        return CompactionResult(
            compacted=False,
            messages=items,
            before_tokens=before_tokens,
            after_tokens=before_tokens,
            reason="not_enough_messages",
        )

    recent_start = _split_recent_start(items, keep_recent_tokens)
    old_messages = items[1:recent_start]
    if not old_messages:
        return CompactionResult(
            compacted=False,
            messages=items,
            before_tokens=before_tokens,
            after_tokens=before_tokens,
            reason="no_old_messages",
        )

    max_chars = max(4000, int(context_window or 600000))
    transcript = serialize_messages_for_summary(
        old_messages,
        per_message_chars=4000,
        max_chars=max_chars,
    )

    summary = ""
    error = ""
    fallback = False
    try:
        summary = str(summarize(transcript) or "").strip()
    except Exception as exc:                              # noqa: BLE001
        fallback = True
        error = f"{type(exc).__name__}: {exc}"
    if not summary:
        fallback = True
        summary = _fallback_summary(old_messages)
    summary = _clip_text(summary, max(500, int(max_summary_chars)))

    summary_message = {
        "role": "user",
        "content": COMPACTION_PREFIX + summary,
    }
    new_messages = [
        items[0],
        summary_message,
        *items[recent_start:],
    ]
    after_tokens = estimate_messages_tokens(new_messages)
    if after_tokens >= before_tokens:
        return CompactionResult(
            compacted=False,
            messages=items,
            summary=summary,
            before_tokens=before_tokens,
            after_tokens=after_tokens,
            fallback=fallback,
            reason="not_smaller",
            error=error,
        )
    return CompactionResult(
        compacted=True,
        messages=new_messages,
        summary=summary,
        before_tokens=before_tokens,
        after_tokens=after_tokens,
        fallback=fallback,
        reason="compacted",
        error=error,
    )


__all__ = [
    "COMPACTION_PREFIX",
    "COMPACTION_SYSTEM_PROMPT",
    "CompactionResult",
    "compact_messages",
    "estimate_context_tokens",
    "serialize_messages_for_summary",
    "should_compact",
]
