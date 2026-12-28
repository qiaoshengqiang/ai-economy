"""通用原生 Tool Calling 循环。

职责边界：

    Brain / Provider : 单次模型调用 + 原生工具协议
    ToolLoop         : 连续模型调用、工具分发、tool 结果回传、停止条件
    Runtime          : 任务初始化、真实工作环境、预算、状态与收尾

本模块不依赖 Task / Workspace / Controller，方便先用 fake agent / fake tools
做协议测试，再被新的 Builtin Runtime 注入真实工具服务。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

#: 单条工具结果回传给模型的最大字符数。
DEFAULT_MAX_TOOL_RESULT_CHARS = 12_000


@dataclass
class ToolLoopResult:
    messages: List[Dict[str, Any]] = field(default_factory=list)
    final_text: str = ""
    turns: int = 0
    tool_calls: int = 0
    tokens: int = 0
    cost_ai: float = 0.0
    stop_reason: str = ""
    error: str = ""
    completed: bool = False
    summary: str = ""
    events: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "messages": list(self.messages),
            "final_text": self.final_text,
            "turns": self.turns,
            "tool_calls": self.tool_calls,
            "tokens": self.tokens,
            "cost_ai": self.cost_ai,
            "stop_reason": self.stop_reason,
            "error": self.error,
            "completed": self.completed,
            "summary": self.summary,
            "events": list(self.events),
        }


def _clip_text(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + f"\n（工具结果已截断；完整 {len(text)} 字符）"


def _result_to_text(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, bytes):
        return result.decode("utf-8", errors="replace")
    if isinstance(result, Mapping):
        try:
            return json.dumps(result, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(result)
    if isinstance(result, (list, tuple)):
        try:
            return json.dumps(list(result), ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(result)
    return str(result)


def _result_ok(result: Any) -> bool:
    if isinstance(result, Mapping):
        if result.get("ok") is False:
            return False
        if result.get("success") is False:
            return False
    return True


def _result_error(result: Any) -> str:
    if isinstance(result, Mapping):
        return str(
            result.get("message") or result.get("error") or "")
    return ""


def _normalize_tool_call(
    raw: Any, *, turn: int, index: int,
) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, Mapping):
        return None
    fn = raw.get("function")
    if isinstance(fn, Mapping):
        name = str(fn.get("name") or "").strip()
        arguments = fn.get("arguments", "")
    else:
        name = str(raw.get("name") or "").strip()
        arguments = raw.get("arguments", "")
    if not name:
        return None
    if isinstance(arguments, Mapping):
        arguments_text = json.dumps(arguments, ensure_ascii=False)
    elif isinstance(arguments, str):
        arguments_text = arguments
    elif arguments is None:
        arguments_text = "{}"
    else:
        arguments_text = json.dumps(arguments, ensure_ascii=False)
    call_id = str(raw.get("id") or "").strip()
    if not call_id:
        call_id = f"call_{turn}_{index}"
    return {
        "id": call_id,
        "type": str(raw.get("type") or "function"),
        "function": {"name": name, "arguments": arguments_text},
    }


def _parse_arguments(arguments: str) -> tuple[Optional[Dict[str, Any]], str]:
    text = str(arguments or "").strip()
    if not text:
        return {}, ""
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError) as exc:
        return None, f"invalid_json: {exc}"
    if not isinstance(parsed, dict):
        return None, "arguments 必须是 JSON 对象"
    return parsed, ""


def run_tool_loop(
    *,
    agent: Any,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] = (),
    execute_tool: Callable[[str, Dict[str, Any]], Any],
    system_prompt: str = "",
    complete_tool_names: Sequence[str] = ("work_complete",),
    max_turns: Optional[int] = None,
    max_tool_calls: Optional[int] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    deadline: Optional[float] = None,
    max_tool_result_chars: int = DEFAULT_MAX_TOOL_RESULT_CHARS,
    task_id: str = "",
    call_purpose: str = "work",
    generate_kwargs: Optional[Dict[str, Any]] = None,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    before_call: Optional[Callable[[int], Optional[str]]] = None,
) -> ToolLoopResult:
    """跑一轮原生 Tool Calling 循环。

    停止条件：
      - 模型返回无 tool_calls 的最终回复（stop_reason="final"）；
      - 完成工具成功（stop_reason="completed", completed=True）；
      - should_stop() 为真（stop_reason="cancelled"）；
      - 超过 deadline（stop_reason="timeout"）；
      - 显式设置 max_turns / max_tool_calls 时超过对应上限；
      - 模型调用异常（stop_reason="error"）。

    max_turns / max_tool_calls 为 None 或 <=0 表示不限制；默认由 total
    deadline 控制，与 Pi 引擎的总时限语义一致。
    """
    history: List[Dict[str, Any]] = [
        dict(item) for item in (messages or ())]
    result = ToolLoopResult(messages=history)
    complete_names = {
        str(name) for name in (complete_tool_names or ()) if str(name)}
    stop_fn = should_stop or (lambda: False)
    turn_limit = (
        int(max_turns) if max_turns is not None and int(max_turns) > 0
        else None)
    tool_call_limit = (
        int(max_tool_calls)
        if max_tool_calls is not None and int(max_tool_calls) > 0
        else None)
    call_extras = dict(generate_kwargs or {})

    def _emit(event: Dict[str, Any]) -> None:
        result.events.append(event)
        if on_event is not None:
            try:
                on_event(event)
            except Exception:                                 # noqa: BLE001
                pass

    def _stopped() -> Optional[str]:
        try:
            if stop_fn():
                return "cancelled"
        except Exception:                                     # noqa: BLE001
            pass
        if deadline is not None and time.monotonic() >= float(deadline):
            return "timeout"
        return None

    while turn_limit is None or result.turns < turn_limit:
        reason = _stopped()
        if reason:
            result.stop_reason = reason
            result.error = (
                "任务已被停止" if reason == "cancelled"
                else "工具循环超时")
            result.messages = history
            return result

        turn_no = result.turns + 1
        if before_call is not None:
            try:
                injected = before_call(turn_no)
            except Exception:                                 # noqa: BLE001
                injected = None
            if isinstance(injected, str) and injected.strip():
                history.append({
                    "role": "user", "content": injected})
        kwargs: Dict[str, Any] = dict(call_extras)
        if system_prompt:
            kwargs["system"] = system_prompt
        if tools:
            kwargs["tools"] = [dict(item) for item in tools]
            kwargs.setdefault("tool_choice", "auto")
        kwargs.setdefault("call_purpose", call_purpose)
        if task_id:
            kwargs.setdefault("task_id", task_id)

        try:
            response = agent.generate(
                messages=list(history), **kwargs)
        except Exception as exc:                              # noqa: BLE001
            result.turns = turn_no
            result.stop_reason = "error"
            result.error = f"{type(exc).__name__}: {exc}"
            result.messages = history
            _emit({
                "type": "error",
                "turn": turn_no,
                "error": result.error,
            })
            return result

        result.turns = turn_no
        tokens = int(getattr(response, "total_tokens", 0) or 0)
        result.tokens += tokens
        usage = getattr(agent, "last_usage", None)
        if isinstance(usage, Mapping):
            result.cost_ai += float(usage.get("cost_ai") or 0.0)

        content = str(getattr(response, "content", "") or "")
        raw_calls = list(getattr(response, "tool_calls", None) or [])
        tool_calls: List[Dict[str, Any]] = []
        for index, raw_call in enumerate(raw_calls, start=1):
            normalized = _normalize_tool_call(
                raw_call, turn=turn_no, index=index)
            if normalized is not None:
                tool_calls.append(normalized)
        source = str(getattr(response, "tool_calls_source", "") or "none")

        if not tool_calls:
            assistant = {"role": "assistant", "content": content}
            history.append(assistant)
            result.final_text = content
            result.messages = history
            result.stop_reason = "final"
            _emit({
                "type": "model",
                "turn": turn_no,
                "content": content,
                "model_reasoning": str(
                    getattr(response, "reasoning", "") or ""),
                "tokens": tokens,
                "finish_reason": getattr(response, "finish_reason", None),
                "tool_calls": [],
                "tool_calls_source": source,
                "phase": "work",
            })
            return result

        history.append({
            "role": "assistant",
            "content": content,
            "tool_calls": tool_calls,
        })
        _emit({
            "type": "model",
            "turn": turn_no,
            "content": content,
            "model_reasoning": str(
                getattr(response, "reasoning", "") or ""),
            "tokens": tokens,
            "finish_reason": getattr(response, "finish_reason", None),
            "tool_calls": tool_calls,
            "tool_calls_source": source,
            "phase": "work",
        })

        for call in tool_calls:
            if (tool_call_limit is not None
                    and result.tool_calls >= tool_call_limit):
                result.stop_reason = "max_tool_calls"
                result.error = (
                    f"达到工具调用上限 "
                    f"max_tool_calls={tool_call_limit}")
                result.messages = history
                return result
            reason = _stopped()
            if reason:
                result.stop_reason = reason
                result.error = (
                    "任务已被停止" if reason == "cancelled"
                    else "工具循环超时")
                result.messages = history
                return result

            result.tool_calls += 1
            call_id = str(call.get("id") or "")
            function = call.get("function") or {}
            name = str(function.get("name") or "")
            arguments_text = str(function.get("arguments") or "")
            arguments, parse_error = _parse_arguments(arguments_text)
            if arguments is None:
                raw_result: Any = {
                    "ok": False,
                    "error": parse_error or "invalid_arguments",
                    "message": parse_error or "arguments 必须是 JSON 对象",
                }
                parsed_arguments: Dict[str, Any] = {}
            else:
                parsed_arguments = arguments
                try:
                    raw_result = execute_tool(name, parsed_arguments)
                except Exception as exc:                      # noqa: BLE001
                    raw_result = {
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                        "message": f"{type(exc).__name__}: {exc}",
                    }
            ok = _result_ok(raw_result)
            error = _result_error(raw_result) if not ok else ""
            text = _clip_text(
                _result_to_text(raw_result), max_tool_result_chars)
            history.append({
                "role": "tool",
                "tool_call_id": call_id,
                "name": name,
                "content": text,
            })
            _emit({
                "type": "tool",
                "turn": turn_no,
                "tool_call_id": call_id,
                "name": name,
                "parameters": parsed_arguments,
                "ok": ok,
                "result": text,
                "error": error,
            })
            if name in complete_names and ok:
                result.completed = True
                result.stop_reason = "completed"
                result.summary = str(
                    parsed_arguments.get("summary")
                    or (raw_result.get("summary")
                        if isinstance(raw_result, Mapping) else "")
                    or "")
                result.messages = history
                return result

    result.messages = history
    result.stop_reason = "max_turns"
    result.error = f"达到工具循环上限 max_turns={turn_limit}"
    return result


__all__ = [
    "DEFAULT_MAX_TOOL_RESULT_CHARS",
    "ToolLoopResult",
    "run_tool_loop",
]
