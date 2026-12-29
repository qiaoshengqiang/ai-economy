"""统一 Agent Inbox —— 内置引擎与 Pi 引擎共用同一套待处理消息。

🔒 Source of truth：

    communication_messages（processed_once = 0 的 pending 行）

    · 内置 Life / Work 与 Pi Life / Work 都读这里；
    · 不再由 PiInboxBridge 把消息搬进独立文件并提前标成 processed；
    · `processed_once` 只在 Agent Runtime 真正取走消息（Life 唤醒 /
      Work 检查点 / Pi phase 开始）时置 1；
    · 引擎切换不再改变消息的存放位置，也不会漏消息。

🔒 被动消息：

    payload.wake == False 表示“只进信箱，不触发 Life 唤醒”。
    典型场景：讨论区 @ 通知（discussion_mention）。
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

#: Agent 可读的对话类消息（Task 生命周期 / 协商 / ERROR 不在其中）。
CONVERSATIONAL_MESSAGE_TYPES = frozenset({
    "TEXT", "INFO", "NOTE", "QUESTION", "REQUEST",
})


def parse_payload(raw: Any) -> Dict[str, Any]:
    """把 payload 列 / 字典统一成 dict。"""
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def is_passive_row(row: Mapping[str, Any]) -> bool:
    """这条消息是否只入信箱、不触发 Life 消息唤醒。"""
    return parse_payload(row.get("payload")).get("wake") is False


def message_text(row: Mapping[str, Any]) -> str:
    """消息的可读文本：优先 payload.text，其次 payload 摘要。"""
    payload = parse_payload(row.get("payload"))
    text = str(
        payload.get("text")
        or payload.get("message")
        or payload.get("summary")
        or ""
    ).strip()
    if text:
        return text
    if payload:
        return json.dumps(payload, ensure_ascii=False, default=str)[:500]
    return ""


def pending_rows(
    communication: Any,
    agent_id: str,
    *,
    limit: int = 50,
    message_types: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """读某个 Agent 的统一 pending 信箱。"""
    recorder = getattr(communication, "recorder", None)
    if recorder is None:
        return []
    key = str(agent_id or "").strip()
    if not key:
        return []
    try:
        rows = list(recorder.list_pending(
            key, limit=max(1, int(limit or 50))) or [])
    except Exception:                                         # noqa: BLE001
        return []
    allowed = (
        frozenset(str(x).upper() for x in message_types)
        if message_types is not None else None)
    out: List[Dict[str, Any]] = []
    for row in rows:
        if allowed is not None:
            mtype = str(row.get("message_type") or "TEXT").upper()
            if mtype not in allowed:
                continue
        out.append(dict(row))
    return out


def mark_rows_processed(
    communication: Any,
    agent_id: str,
    rows: Iterable[Mapping[str, Any]],
) -> int:
    """把已经交给 Agent 的消息标记为 processed。"""
    recorder = getattr(communication, "recorder", None)
    if recorder is None:
        return 0
    key = str(agent_id or "").strip()
    count = 0
    for row in rows:
        message_id = str(row.get("message_id") or "").strip()
        if not message_id:
            continue
        try:
            if recorder.mark_processed_id(message_id, key):
                count += 1
        except Exception:                                     # noqa: BLE001
            continue
    return count


def sender_label(
    runtime: Any,
    agent_id: str,
    *,
    resolver: Optional[Callable[[Any, str], str]] = None,
) -> str:
    """消息头显示名：优先 runtime 显示名，其次原始 agent_id。"""
    from core.identity import format_agent_label

    key = str(agent_id or "").strip()
    name = ""
    if resolver is not None:
        try:
            name = str(resolver(runtime, key) or "").strip()
        except Exception:                                     # noqa: BLE001
            name = ""
    return format_agent_label(name, key) if name else (key or "?")


def render_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    label_for: Optional[Callable[[str], str]] = None,
) -> List[str]:
    lines: List[str] = []
    for row in rows:
        from_agent = str(row.get("from_agent") or "")
        label = label_for(from_agent) if label_for is not None else from_agent
        lines.append(
            f"- 来自 {label or '?'} "
            f"· {row.get('message_type') or '?'}: {message_text(row)}")
    return lines


def drain_inbox(
    communication: Any,
    agent_id: str,
    *,
    limit: int = 20,
    message_types: Optional[Iterable[str]] = CONVERSATIONAL_MESSAGE_TYPES,
    label_for: Optional[Callable[[str], str]] = None,
) -> str:
    """取走一个 Agent 的 pending 消息，渲染成 prompt 文本并标 processed。

    内置 Work 与 Pi Work 共用这一入口，保证两边看到的顺序、类型过滤、
    消费语义完全一致。
    """
    rows = pending_rows(
        communication, agent_id, limit=limit, message_types=message_types)
    if not rows:
        return ""
    lines = render_rows(rows, label_for=label_for)
    mark_rows_processed(communication, agent_id, rows)
    return "========== Agent 收件箱 ==========\n" + "\n".join(lines)


__all__ = [
    "CONVERSATIONAL_MESSAGE_TYPES",
    "drain_inbox",
    "is_passive_row",
    "mark_rows_processed",
    "message_text",
    "parse_payload",
    "pending_rows",
    "render_rows",
    "sender_label",
]
