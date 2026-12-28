"""LLM 会话 ID —— 给 provider 的缓存 / 路由提示。

OpenCode Go 要求每次请求带一个稳定的 `x-opencode-session`。
AIEOS 统一为 **每个 Agent 一个独立且永久的 session**：
同一 Agent 的所有 Agent 级 LLM 调用（Front / Life / Discussion / Work /
Pi Proxy）都使用 `agent_session_id(agent_id)`，不随 provider、model、task、
conversation、wake 或 alarm 变化；不同 Agent 永不共用。

🔒 这里只做**纯函数派生**：
   · 不用随机数，进程重启后仍然稳定；
   · 不在 ID 里暴露原始字符串，统一 hash；
   · 旧 scope 构造函数保留兼容，但 Agent 调用不再使用它们。
"""

from __future__ import annotations

import hashlib

#: 与 OpenCode 的 `ses_...` 风格保持一致。
SESSION_PREFIX = "ses_aieos_"
SESSION_HASH_CHARS = 24


def build_session_id(scope: str, *, provider: str = "", model: str = "") -> str:
    """把逻辑 scope + provider/model 变成一个稳定的 session ID。

    保留给非 Agent / 历史兼容路径；**Agent 的 LLM session 统一使用
    ``agent_session_id(agent_id)``**（只由 agent_id 派生，换模型不变）。
    """
    text = str(scope or "").strip()
    if not text:
        return ""
    fingerprint = "|".join([
        text,
        f"provider={str(provider or '').strip().lower()}",
        f"model={str(model or '').strip()}",
    ])
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()
    return SESSION_PREFIX + digest[:SESSION_HASH_CHARS]



def agent_scope(agent_id: str) -> str:
    """每个 Agent 的逻辑会话 scope：只由 agent_id 决定。"""
    agent = str(agent_id or "").strip()
    if not agent:
        return ""
    return f"agent|{agent}"


def agent_session_id(agent_id: str) -> str:
    """每个 Agent 永远只有一个稳定 session ID（不随 provider/model/task/wake 变化）。"""
    agent = str(agent_id or "").strip()
    if not agent:
        return ""
    digest = hashlib.sha256(f"agent|{agent}".encode("utf-8")).hexdigest()
    return SESSION_PREFIX + digest[:SESSION_HASH_CHARS]


def front_scope(conversation_id: str, *, agent_id: str = "") -> str:
    conversation = str(conversation_id or "local").strip() or "local"
    agent = str(agent_id or "").strip()
    suffix = f"|agent={agent}" if agent else ""
    return f"front|conv={conversation}{suffix}"


def task_scope(task_id: str, *, agent_id: str = "") -> str:
    task = str(task_id or "").strip()
    if not task:
        return ""
    agent = str(agent_id or "").strip()
    suffix = f"|agent={agent}" if agent else ""
    return f"task|{task}{suffix}"


def alarm_scope(alarm_id: str, *, agent_id: str = "") -> str:
    alarm = str(alarm_id or "").strip()
    if not alarm:
        return ""
    agent = str(agent_id or "").strip()
    suffix = f"|agent={agent}" if agent else ""
    return f"alarm|{alarm}{suffix}"


def life_scope(wake_id: str, *, agent_id: str = "") -> str:
    """Life Turn 的会话 scope。

    闹钟唤醒复用 `alarm|...`，消息 / 混合唤醒用 `life|wake=...`。
    """
    wake = str(wake_id or "").strip()
    if not wake:
        return ""
    agent = str(agent_id or "").strip()
    suffix = f"|agent={agent}" if agent else ""
    return f"life|wake={wake}{suffix}"


__all__ = [
    "SESSION_PREFIX", "SESSION_HASH_CHARS",
    "build_session_id", "agent_scope", "agent_session_id",
    "front_scope", "task_scope", "alarm_scope", "life_scope",
]
