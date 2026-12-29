"""Work 结果与 Agent 显示名解析。

旧 Team 角色（Lead / Member / QA）与 WorkContext 已随 Team 模式移除；
这里只保留当前 Work Runtime 共用的结果对象与显示名解析。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


def resolve_agent_name(runtime: Any, agent_id: str) -> str:
    """解析显示名：canonical config 优先，其次 Economy 身份，最后为空。

    🔒 `agents.<id>.name` 是唯一权威来源。`ResolvedAgent.name` 直接来自它；
       `Economy` 的身份名在启动时也会同步到同一个配置值。
       这里保留 fallback，只是为了让测试 / 未声明 Agent 仍能工作。
    """
    key = str(agent_id or "").strip()
    if not key:
        return ""

    resolved = getattr(runtime, "resolved_config", None)
    if resolved is not None:
        try:
            name = str(getattr(resolved.agent(key), "name", "") or "").strip()
            if name:
                return name
        except Exception:                                     # noqa: BLE001
            pass

    economy = getattr(runtime, "economy", None)
    if economy is not None:
        try:
            name = str(getattr(economy.agent(key), "name", "") or "").strip()
            if name:
                return name
        except Exception:                                     # noqa: BLE001
            pass
    return ""


@dataclass
class WorkResult:
    """一次 Work run 的结果（不是 Task 状态）。"""

    task_id: str
    status: str
    iteration: int = 1
    turns: int = 0
    tokens: int = 0
    actions: int = 0
    summary: str = ""
    error: str = ""
    artifacts: List[str] = field(default_factory=list)
    events: List[Dict[str, Any]] = field(default_factory=list)
    #: Work 层等待人类确认，不改变 Task 生命周期状态。
    waiting_human: bool = False
    question: Optional[Dict[str, Any]] = None
    #: 讨论模式：Owner 已发帖并等待讨论回复，不完成 Task。
    waiting_discussion: bool = False
    discussion_thread_id: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and self.status == "COMPLETED"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "iteration": self.iteration,
            "turns": self.turns,
            "tokens": self.tokens,
            "actions": self.actions,
            "summary": self.summary,
            "error": self.error,
            "artifacts": list(self.artifacts),
            "events": list(self.events),
            "waiting_human": bool(self.waiting_human),
            "question": dict(self.question) if self.question else None,
            "waiting_discussion": bool(self.waiting_discussion),
            "discussion_thread_id": str(self.discussion_thread_id or ""),
        }
