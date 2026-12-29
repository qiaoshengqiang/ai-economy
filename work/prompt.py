"""Work 共用 Brief 渲染。

只把 Front Brief 渲染成**来源明确**的事实块；内置 / Pi Work Runtime
共用这一份渲染。旧 Team / 旧动作引擎 prompt 已随 Team 模式移除。
"""

from __future__ import annotations

import json
from typing import Any, List, Mapping, Optional


def render_brief_sections(brief: Optional[Mapping[str, Any]]) -> str:
    """把 Front Brief 渲染成**来源明确**的事实块。

    🔒 不把整个 JSON 直接丢给 Worker：Worker 需要知道哪些是 Human 原话、
       哪些是 Front 的任务说明、哪些只是 Front 的建议。
    """
    if not brief:
        return "（没有额外 Brief；使用任务描述）"
    parts: List[str] = []
    human = str(brief.get("human_text") or "").strip()
    task = str(brief.get("task_text") or "").strip()
    notes = str(brief.get("front_notes") or "").strip()
    if human:
        parts.append(
            "Human 对 Front 的原话（不一定是需求）：\n" + human)
    if task:
        parts.append("Front 给 Worker 的任务说明：\n" + task)
    if notes:
        parts.append("Front 的建议（非硬要求）：\n" + notes)
    files = brief.get("files") or []
    if files:
        parts.append(
            "Front 提供的文件：\n"
            + json.dumps(files, ensure_ascii=False, indent=2))
    if not parts:
        goal = str(brief.get("goal") or "").strip()
        if goal:
            parts.append("Front 给 Worker 的任务说明：\n" + goal)
    return "\n\n".join(parts) or "（Brief 为空）"


__all__ = ["render_brief_sections"]
