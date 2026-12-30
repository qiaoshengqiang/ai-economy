"""LLM 流式输出 / 续写检查点。

把 Controller 的实时流缓冲持久化为可按 stream_id / call_id 查找的检查点，
用于：

    · 网络中断后从已有部分输出继续续写；
    · 进程重启后恢复未完成的续写；
    · 审计续写次数、输出预算、成本上限与累计消耗。

🔒 它只是**生成过程**的检查点，不是 Task / Workspace / 共享事实。
   文件存储在本地（默认由 Controller 注入目录），不进入经济账本。
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Union

from core.identity import utc_now_iso


@dataclass
class StreamCheckpoint:
    checkpoint_id: str
    call_id: str = ""
    stream_id: str = ""
    agent_id: str = ""
    agent_name: str = ""
    task_id: str = ""
    kind: str = ""
    title: str = ""
    #: active / completed / interrupted / resumed / failed
    status: str = "active"
    resumable: bool = False
    reasoning: str = ""
    content: str = ""
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    #: 本检查点关联过的所有 LLM call_id（按出现顺序去重）。
    call_ids: List[str] = field(default_factory=list)
    continuation: int = 0
    continuation_tokens: int = 0
    continuation_cost_ai: float = 0.0
    #: 整个生成链累计成本（初始调用 + 续写调用）；未知时为 0。
    total_cost_ai: float = 0.0
    max_output_tokens: int = 0
    max_continuations: int = 0
    max_continuation_tokens: int = 0
    max_continuation_cost_ai: float = 0.0
    truncated: bool = False
    finish_reason: str = ""
    #: 续写停止原因：max_continuations / token_budget / cost_cap /
    #: empty_output / duplicate_output / network_error 等。
    overrun_reason: str = ""
    error: str = ""
    seq: int = 0
    last_event_type: str = ""
    #: 仅 Front 等需要原样回喂的生成使用；不会进入 API/UI 快照。
    prompt: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    completed_at: str = ""

    def __post_init__(self) -> None:
        if not self.checkpoint_id:
            self.checkpoint_id = str(self.stream_id or "")
        if not self.stream_id:
            self.stream_id = str(self.checkpoint_id or "")
        now = utc_now_iso()
        if not self.created_at:
            self.created_at = now
        if not self.updated_at:
            self.updated_at = self.created_at

    def to_dict(self) -> Dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "call_id": self.call_id,
            "stream_id": self.stream_id,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "task_id": self.task_id,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "resumable": bool(self.resumable),
            "reasoning": self.reasoning,
            "content": self.content,
            "tool_calls": [dict(item) for item in self.tool_calls],
            "call_ids": list(self.call_ids),
            "continuation": int(self.continuation),
            "continuation_tokens": int(self.continuation_tokens),
            "continuation_cost_ai": float(self.continuation_cost_ai),
            "total_cost_ai": float(self.total_cost_ai),
            "max_output_tokens": int(self.max_output_tokens),
            "max_continuations": int(self.max_continuations),
            "max_continuation_tokens": int(self.max_continuation_tokens),
            "max_continuation_cost_ai": float(
                self.max_continuation_cost_ai),
            "truncated": bool(self.truncated),
            "finish_reason": str(self.finish_reason or ""),
            "overrun_reason": str(self.overrun_reason or ""),
            "error": str(self.error or ""),
            "seq": int(self.seq),
            "last_event_type": str(self.last_event_type or ""),
            "prompt": self.prompt,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "StreamCheckpoint":
        tool_calls = data.get("tool_calls")
        call_ids = data.get("call_ids")
        metadata = data.get("metadata")
        return cls(
            checkpoint_id=str(data.get("checkpoint_id") or ""),
            call_id=str(data.get("call_id") or ""),
            stream_id=str(data.get("stream_id") or ""),
            agent_id=str(data.get("agent_id") or ""),
            agent_name=str(data.get("agent_name") or ""),
            task_id=str(data.get("task_id") or ""),
            kind=str(data.get("kind") or ""),
            title=str(data.get("title") or ""),
            status=str(data.get("status") or "active"),
            resumable=bool(data.get("resumable")),
            reasoning=str(data.get("reasoning") or ""),
            content=str(data.get("content") or ""),
            tool_calls=(
                [dict(item) for item in tool_calls
                 if isinstance(item, Mapping)]
                if isinstance(tool_calls, list) else []),
            call_ids=(
                [str(item) for item in call_ids if item]
                if isinstance(call_ids, list) else []),
            continuation=int(data.get("continuation") or 0),
            continuation_tokens=int(data.get("continuation_tokens") or 0),
            continuation_cost_ai=float(
                data.get("continuation_cost_ai") or 0.0),
            total_cost_ai=float(data.get("total_cost_ai") or 0.0),
            max_output_tokens=int(data.get("max_output_tokens") or 0),
            max_continuations=int(data.get("max_continuations") or 0),
            max_continuation_tokens=int(
                data.get("max_continuation_tokens") or 0),
            max_continuation_cost_ai=float(
                data.get("max_continuation_cost_ai") or 0.0),
            truncated=bool(data.get("truncated")),
            finish_reason=str(data.get("finish_reason") or ""),
            overrun_reason=str(data.get("overrun_reason") or ""),
            error=str(data.get("error") or ""),
            seq=int(data.get("seq") or 0),
            last_event_type=str(data.get("last_event_type") or ""),
            prompt=str(data.get("prompt") or ""),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            completed_at=str(data.get("completed_at") or ""),
        )

    def public_dict(self) -> Dict[str, Any]:
        """给 UI / API 的摘要：不包含庞大的 prompt 原文。"""
        data = self.to_dict()
        data.pop("prompt", None)
        metadata = dict(data.get("metadata") or {})
        metadata.pop("prompt", None)
        data["metadata"] = metadata
        return data


class StreamCheckpointStore:
    """JSON 文件检查点存储；无目录时退化为进程内 dict。"""

    def __init__(self, directory: Optional[Union[str, Path]] = None) -> None:
        self.directory = Path(directory) if directory else None
        self._lock = threading.RLock()
        self._memory: Dict[str, StreamCheckpoint] = {}

    def _path_for(self, checkpoint_id: str) -> Optional[Path]:
        if self.directory is None:
            return None
        digest = hashlib.sha256(
            str(checkpoint_id).encode("utf-8")).hexdigest()[:32]
        return self.directory / f"{digest}.json"

    def save(self, checkpoint: StreamCheckpoint) -> None:
        checkpoint.updated_at = utc_now_iso()
        with self._lock:
            self._memory[checkpoint.checkpoint_id] = checkpoint
            path = self._path_for(checkpoint.checkpoint_id)
            if path is None:
                return
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".json.tmp")
                tmp.write_text(
                    json.dumps(
                        checkpoint.to_dict(), ensure_ascii=False, indent=2),
                    encoding="utf-8")
                tmp.replace(path)
            except OSError:
                pass

    def load(self, checkpoint_id: str) -> Optional[StreamCheckpoint]:
        key = str(checkpoint_id or "")
        with self._lock:
            cached = self._memory.get(key)
            if cached is not None:
                return cached
            path = self._path_for(key)
            if path is not None and path.is_file():
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(data, Mapping):
                        checkpoint = StreamCheckpoint.from_dict(data)
                        self._memory[key] = checkpoint
                        return checkpoint
                except (OSError, ValueError, TypeError):
                    return None
            return None

    def get_or_create(
        self, checkpoint_id: str, **fields: Any,
    ) -> StreamCheckpoint:
        """按 id 取检查点；不存在时用 fields 创建。"""
        key = str(checkpoint_id or "")
        with self._lock:
            checkpoint = self.load(key)
            if checkpoint is None:
                allowed = {
                    name for name in StreamCheckpoint.__dataclass_fields__
                    if name != "checkpoint_id"
                }
                payload = {
                    k: v for k, v in fields.items() if k in allowed
                }
                payload.setdefault("stream_id", key)
                checkpoint = StreamCheckpoint(
                    checkpoint_id=key, **payload)
                self.save(checkpoint)
            return checkpoint

    def update(
        self, checkpoint_id: str, **fields: Any,
    ) -> Optional[StreamCheckpoint]:
        """原地更新已存在的检查点并落盘。"""
        key = str(checkpoint_id or "")
        with self._lock:
            checkpoint = self.load(key)
            if checkpoint is None:
                return None
            allowed = set(StreamCheckpoint.__dataclass_fields__)
            for name, value in fields.items():
                if name in allowed and name not in (
                        "checkpoint_id", "created_at"):
                    setattr(checkpoint, name, value)
            self.save(checkpoint)
            return checkpoint

    def delete(self, checkpoint_id: str) -> bool:
        key = str(checkpoint_id or "")
        with self._lock:
            removed = self._memory.pop(key, None) is not None
            path = self._path_for(key)
            if path is not None and path.is_file():
                try:
                    path.unlink()
                    removed = True
                except OSError:
                    pass
            return removed

    def list_checkpoints(
        self,
        *,
        status: Optional[str] = None,
        resumable: Optional[bool] = None,
    ) -> List[StreamCheckpoint]:
        with self._lock:
            items: Dict[str, StreamCheckpoint] = dict(self._memory)
            if self.directory is not None and self.directory.is_dir():
                for path in self.directory.glob("*.json"):
                    try:
                        data = json.loads(path.read_text(encoding="utf-8"))
                        if not isinstance(data, Mapping):
                            continue
                        checkpoint = StreamCheckpoint.from_dict(data)
                        items.setdefault(checkpoint.checkpoint_id, checkpoint)
                    except (OSError, ValueError, TypeError):
                        continue
            result = list(items.values())
        if status is not None:
            result = [item for item in result if item.status == status]
        if resumable is not None:
            result = [
                item for item in result
                if bool(item.resumable) == bool(resumable)]
        result.sort(key=lambda item: (item.updated_at, item.checkpoint_id))
        return result

    def find_by_call_id(self, call_id: str) -> Optional[StreamCheckpoint]:
        key = str(call_id or "")
        if not key:
            return None
        for item in reversed(self.list_checkpoints()):
            if item.call_id == key or key in (item.call_ids or []):
                return item
        return None

    def mark_stale_interrupted(self) -> List[StreamCheckpoint]:
        """进程启动时调用：把上次进程遗留的 active 检查点标为 interrupted。"""
        changed: List[StreamCheckpoint] = []
        for item in self.list_checkpoints(status="active"):
            item.status = "interrupted"
            item.resumable = bool(
                item.content.strip()
                or item.reasoning.strip()
                or item.continuation > 0)
            item.updated_at = utc_now_iso()
            self.save(item)
            changed.append(item)
        return changed

    def prune(self, keep_completed: int = 200) -> int:
        """清理旧的已完成检查点；未完成/可续写的检查点永远保留。"""
        keep = max(0, int(keep_completed))
        completed = [
            item for item in self.list_checkpoints(status="completed")
            if not item.resumable
        ]
        completed.sort(
            key=lambda item: (item.updated_at, item.checkpoint_id),
            reverse=True)
        removed = 0
        for item in completed[keep:]:
            if self.delete(item.checkpoint_id):
                removed += 1
        return removed
