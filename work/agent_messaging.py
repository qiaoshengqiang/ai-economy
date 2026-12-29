"""Agent 间工作期消息：Pi outbox 与内置 `message_send` 共用同一套发送语义。

🔒 边界：

    · 只发普通文本消息（MessageType.TEXT），payload.kind = "agent_message"；
    · from_agent 由运行时注入，不来自 Agent 工具参数；
    · 不接受任意 message_type / payload，不能伪造 Task 生命周期消息；
    · 消息只进入统一 Inbox（communication_messages pending），
      不直接修改 Task / Workspace / 预算。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Mapping, Optional

from communication import MessageType
from services.messaging import send_message_as
from work.comm_bridge import run_coro

AGENT_MESSAGE_KIND = "agent_message"
MAX_AGENT_MESSAGE_CHARS = 4000


def default_conversation_id(
    task_id: str, from_agent: str, to_agent: str,
) -> str:
    tid = str(task_id or "").strip()
    sender = str(from_agent or "").strip()
    recipient = str(to_agent or "").strip()
    return f"conv_{tid}_{sender}_{recipient}"


def build_agent_message_payload(task_id: str, text: str) -> Dict[str, Any]:
    return {
        "kind": AGENT_MESSAGE_KIND,
        "task_id": str(task_id or "").strip(),
        "text": str(text or ""),
    }


def _failure(code: str, message: str, *, to: str = "") -> Dict[str, Any]:
    return {
        "ok": False,
        "code": str(code),
        "message": str(message),
        "to": str(to),
    }


def send_agent_message(
    communication: Any,
    *,
    from_agent: str,
    to_agent: str,
    text: str,
    task_id: str,
    conversation_id: str = "",
    unavailable_reason_fn: Optional[Callable[[str], str]] = None,
) -> Dict[str, Any]:
    """发送一条工作期 Agent 消息，返回结构化结果（不向工具层抛异常）。

    成功返回：
        {"ok": True, "message_id": ..., "to": ..., "message_type": "TEXT",
         "conversation_id": ...}
    """
    sender = str(from_agent or "").strip()
    recipient = str(to_agent or "").strip()
    body = str(text or "").strip()
    if not sender:
        return _failure("missing_sender", "缺少发送方 Agent")
    if not recipient:
        return _failure("missing_recipient", "必须给出收件 Agent id")
    if recipient == sender:
        return _failure("self_recipient", "不能发给自己", to=recipient)
    if not body:
        return _failure("empty_message", "消息内容不能为空", to=recipient)
    if len(body) > MAX_AGENT_MESSAGE_CHARS:
        return _failure(
            "message_too_long",
            f"消息超过 {MAX_AGENT_MESSAGE_CHARS} 字符上限",
            to=recipient,
        )
    if unavailable_reason_fn is not None:
        try:
            reason = str(unavailable_reason_fn(recipient) or "").strip()
        except Exception as exc:                              # noqa: BLE001
            reason = f"收件人校验失败：{type(exc).__name__}: {exc}"
        if reason:
            return _failure("agent_unavailable", reason, to=recipient)
    if communication is None:
        return _failure(
            "communication_unavailable", "当前 Runtime 没有通信层",
            to=recipient,
        )

    tid = str(task_id or "").strip()
    conv = str(conversation_id or "").strip() or default_conversation_id(
        tid, sender, recipient)
    payload = build_agent_message_payload(tid, body)
    try:
        raw = run_coro(send_message_as(
            communication,
            from_agent=sender,
            to_agent=recipient,
            message_type=MessageType.TEXT,
            text=body,
            payload=payload,
            trace_id=tid or None,
            conversation_id=conv,
        ))
    except Exception as exc:                                  # noqa: BLE001
        return _failure(
            "send_failed", f"{type(exc).__name__}: {exc}", to=recipient)
    if not isinstance(raw, Mapping) or not raw.get("ok"):
        message = (
            str(raw.get("message") or raw.get("error") or "发送失败")
            if isinstance(raw, Mapping) else "发送失败")
        code = (
            str(raw.get("code") or "send_failed")
            if isinstance(raw, Mapping) else "send_failed")
        return _failure(code, message, to=recipient)
    return {
        "ok": True,
        "message_id": str(raw.get("message_id") or ""),
        "to": recipient,
        "message_type": MessageType.TEXT,
        "conversation_id": conv,
    }


__all__ = [
    "AGENT_MESSAGE_KIND",
    "MAX_AGENT_MESSAGE_CHARS",
    "build_agent_message_payload",
    "default_conversation_id",
    "send_agent_message",
]
