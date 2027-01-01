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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from work.context_compaction import (
    COMPACTION_SYSTEM_PROMPT,
    compact_messages,
    estimate_context_tokens,
    should_compact,
)

#: 单条工具结果回传给模型的最大字符数。
DEFAULT_MAX_TOOL_RESULT_CHARS = 12_000

#: 输出被 token 上限截断后的自动续写 / 重试预算。
DEFAULT_MAX_TRUNCATION_RETRIES = 40
#: 模型 max_output_tokens 未知时的兜底续写预算；已知时按 ×2 计算。
DEFAULT_MAX_CONTINUATION_TOKENS = 16384
CONTINUATION_BUDGET_MULTIPLIER = 2
#: 单次截断/续写链的续写成本上限（AIC）；0 = 不额外限制。
DEFAULT_MAX_CONTINUATION_COST_AI = 5.0
#: 网络中断后保留部分增量并继续续写的最大次数。
DEFAULT_MAX_INTERRUPTION_RETRIES = 2

TRUNCATED_TOOL_CALL_PROMPT = (
    "上一次响应因 token 上限被截断，工具调用参数不完整，未执行。"
    "请重新输出完整的工具调用，或直接给出最终回答。"
)
TRUNCATED_TEXT_CONTINUE_PROMPT = (
    "你上一轮的输出因 token 上限被截断。"
    "请紧接上面的最后一个字符继续输出剩余内容："
    "不要重复已经输出的内容，不要解释，不要添加前言。"
)
TRUNCATED_EMPTY_PROMPT = (
    "上一次没有输出任何内容。请直接输出下一步：调用工具，或给出最终回答。"
)

#: 需要串行执行的写状态 / 控制类工具；同一批里出现这些工具时整批按顺序执行。
_SEQUENTIAL_TOOL_NAMES = frozenset({
    "workspace_write",
    "workspace_edit",
    "workspace_delete",
    "workspace_promote_drafts",
    "draft_write",
    "draft_append",
    "draft_delete",
    "private_write",
    "private_delete",
    "public_working_memory_update",
    "private_working_memory_update",
    "short_term_memory_add",
    "short_term_memory_update",
    "short_term_memory_reinforce",
    "long_term_memory_consolidate",
    "message_send",
    "work_complete",
    "dependency_install",
    "asset_fetch",
    "environment_request",
})
_SEQUENTIAL_TOOL_PREFIXES = (
    "workspace_write",
    "workspace_edit",
    "workspace_delete",
    "draft_",
    "private_write",
    "private_delete",
    "short_term_memory_",
    "long_term_memory_consolidate",
    "public_working_memory_update",
    "private_working_memory_update",
)


def _requires_sequential_tool(name: str) -> bool:
    value = str(name or "")
    if value in _SEQUENTIAL_TOOL_NAMES:
        return True
    return any(value.startswith(prefix) for prefix in _SEQUENTIAL_TOOL_PREFIXES)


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
    continuations: int = 0
    continuation_tokens: int = 0
    continuation_cost_ai: float = 0.0
    continuation_budget: int = 0
    max_continuations: int = 0
    max_continuation_cost_ai: float = 0.0
    max_output_tokens: int = 0
    overrun_reason: str = ""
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
            "continuations": self.continuations,
            "continuation_tokens": self.continuation_tokens,
            "continuation_cost_ai": self.continuation_cost_ai,
            "continuation_budget": self.continuation_budget,
            "max_continuations": self.max_continuations,
            "max_continuation_cost_ai": self.max_continuation_cost_ai,
            "max_output_tokens": self.max_output_tokens,
            "overrun_reason": self.overrun_reason,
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
    stop_tool_names: Sequence[str] = (),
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
    parallel_tool_calls: bool = True,
    context_window: int = 0,
    compact_remaining_percent: int = 0,
    compact_keep_recent_tokens: Optional[int] = None,
    stream_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    max_truncation_retries: int = DEFAULT_MAX_TRUNCATION_RETRIES,
    max_continuation_tokens: Optional[int] = None,
    max_continuation_cost_ai: float = DEFAULT_MAX_CONTINUATION_COST_AI,
    max_output_tokens: int = 0,
    max_interruption_retries: int = DEFAULT_MAX_INTERRUPTION_RETRIES,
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
    stop_names = {
        str(name) for name in (stop_tool_names or ()) if str(name)}
    stop_fn = should_stop or (lambda: False)
    turn_limit = (
        int(max_turns) if max_turns is not None and int(max_turns) > 0
        else None)
    tool_call_limit = (
        int(max_tool_calls)
        if max_tool_calls is not None and int(max_tool_calls) > 0
        else None)
    call_extras = dict(generate_kwargs or {})
    context_window = max(0, int(context_window or 0))
    compact_remaining_percent = max(
        0, min(90, int(compact_remaining_percent or 0)))
    compaction_enabled = bool(
        context_window > 0 and compact_remaining_percent > 0)
    if compact_keep_recent_tokens is not None and int(
            compact_keep_recent_tokens) > 0:
        effective_keep_recent = int(compact_keep_recent_tokens)
    else:
        effective_keep_recent = min(
            20000, max(64, int(context_window * 0.2)))
    context_tokens = estimate_context_tokens(history)
    compaction_disabled = False
    parallel_enabled = bool(parallel_tool_calls)

    def _summarize_transcript(transcript: str) -> str:
        summary_kwargs: Dict[str, Any] = {
            "task_id": task_id,
            "cognitive": False,
            "call_purpose": "utility",
        }
        experiment_run_id = call_extras.get("experiment_run_id")
        if experiment_run_id:
            summary_kwargs["experiment_run_id"] = experiment_run_id
        response = agent.generate(
            messages=[{
                "role": "user",
                "content": "请压缩以下旧对话：\n\n" + transcript,
            }],
            system=COMPACTION_SYSTEM_PROMPT,
            **summary_kwargs,
        )
        return str(getattr(response, "content", "") or "")

    def _emit(event: Dict[str, Any]) -> None:
        result.events.append(event)
        if on_event is not None:
            try:
                on_event(event)
            except Exception:                                 # noqa: BLE001
                pass

    def _stream(event: Dict[str, Any]) -> None:
        if stream_callback is None:
            return
        try:
            stream_callback(event)
        except Exception:                                     # noqa: BLE001
            pass

    truncation_limit = max(0, int(max_truncation_retries))
    effective_max_output = max(0, int(max_output_tokens or 0))
    if max_continuation_tokens is None:
        continuation_budget = (
            effective_max_output * CONTINUATION_BUDGET_MULTIPLIER
            if effective_max_output > 0
            else DEFAULT_MAX_CONTINUATION_TOKENS)
    else:
        continuation_budget = max(0, int(max_continuation_tokens))
    truncation_attempts = 0
    continuation_tokens = 0
    continuation_cost_ai = 0.0
    cost_cap = max(0.0, float(max_continuation_cost_ai or 0.0))
    interruption_retries = 0
    interruption_limit = max(0, int(max_interruption_retries or 0))
    in_continuation = False
    pending_text = ""
    reset_next_stream = True
    result.max_continuations = truncation_limit
    result.continuation_budget = continuation_budget
    result.max_continuation_cost_ai = cost_cap
    result.max_output_tokens = effective_max_output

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
                injected_message = {
                    "role": "user", "content": injected}
                history.append(injected_message)
                context_tokens += estimate_context_tokens(
                    [injected_message])
        if (compaction_enabled and not compaction_disabled
                and should_compact(
                    context_tokens, context_window,
                    compact_remaining_percent)):
            compaction = compact_messages(
                history,
                summarize=_summarize_transcript,
                context_window=context_window,
                keep_recent_tokens=effective_keep_recent,
            )
            if compaction.compacted and compaction.messages is not None:
                history = compaction.messages
                context_tokens = compaction.after_tokens
                _emit({
                    "type": "context_compaction",
                    "turn": turn_no,
                    "before_tokens": compaction.before_tokens,
                    "after_tokens": compaction.after_tokens,
                    "summary_chars": len(compaction.summary),
                    "fallback": compaction.fallback,
                    "error": compaction.error,
                })
            else:
                if compaction.reason not in (
                        "no_old_messages", "not_enough_messages"):
                    compaction_disabled = True
                if compaction.reason not in (
                        "no_old_messages", "not_enough_messages"):
                    _emit({
                        "type": "context_compaction_skipped",
                        "turn": turn_no,
                        "before_tokens": compaction.before_tokens,
                        "after_tokens": compaction.after_tokens,
                        "reason": compaction.reason,
                    })
        kwargs: Dict[str, Any] = dict(call_extras)
        if system_prompt:
            kwargs["system"] = system_prompt
        if tools:
            kwargs["tools"] = [dict(item) for item in tools]
            kwargs.setdefault("tool_choice", "auto")
        kwargs.setdefault("call_purpose", call_purpose)
        if task_id:
            kwargs.setdefault("task_id", task_id)
        partial: Dict[str, Any] = {
            "reasoning": [], "content": [], "tool_calls": False,
        }

        def _capture_stream_delta(delta: Any) -> None:
            if isinstance(delta, Mapping):
                kind = str(delta.get("type") or "")
                if kind == "reasoning_delta":
                    partial["reasoning"].append(
                        str(delta.get("text") or ""))
                elif kind == "content_delta":
                    partial["content"].append(
                        str(delta.get("text") or ""))
                elif kind in ("tool_call_delta", "tool_start"):
                    partial["tool_calls"] = True
            if stream_callback is not None:
                stream_callback(delta)

        kwargs["on_stream_delta"] = _capture_stream_delta
        if reset_next_stream:
            _stream({"type": "reset", "turn": turn_no})
        reset_next_stream = True

        try:
            response = agent.generate(
                messages=list(history), **kwargs)
        except Exception as exc:                              # noqa: BLE001
            partial_text = "".join(partial["content"])
            partial_reasoning = "".join(partial["reasoning"])
            has_partial = bool(
                partial_text.strip()
                or partial_reasoning.strip()
                or partial["tool_calls"])
            error_text = f"{type(exc).__name__}: {exc}"
            if has_partial and interruption_retries < interruption_limit:
                interruption_retries += 1
                result.turns = turn_no
                result.continuations = truncation_attempts
                result.continuation_tokens = continuation_tokens
                result.continuation_cost_ai = continuation_cost_ai
                interrupted_event = {
                    "type": "stream_interrupted",
                    "turn": turn_no,
                    "error": error_text,
                    "has_content": bool(partial_text.strip()),
                    "has_tool_calls": bool(partial["tool_calls"]),
                    "partial_chars": len(partial_text),
                    "retry": interruption_retries,
                }
                _emit(interrupted_event)
                _stream(interrupted_event)
                _stream({"type": "status", "status": "continuing"})
                if partial["tool_calls"]:
                    if partial_text.strip():
                        pending_text += partial_text
                        history.append({
                            "role": "assistant", "content": partial_text})
                    history.append({
                        "role": "user",
                        "content": TRUNCATED_TOOL_CALL_PROMPT,
                    })
                    reset_next_stream = True
                elif partial_text.strip():
                    pending_text += partial_text
                    history.append({
                        "role": "assistant", "content": partial_text})
                    history.append({
                        "role": "user",
                        "content": TRUNCATED_TEXT_CONTINUE_PROMPT,
                    })
                    reset_next_stream = False
                else:
                    history.append({
                        "role": "user", "content": TRUNCATED_EMPTY_PROMPT})
                    reset_next_stream = True
                continue
            result.turns = turn_no
            result.stop_reason = "error"
            result.error = error_text
            result.messages = history
            result.continuations = truncation_attempts
            result.continuation_tokens = continuation_tokens
            result.continuation_cost_ai = continuation_cost_ai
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
        usage_cost = 0.0
        if isinstance(usage, Mapping):
            usage_cost = float(usage.get("cost_ai") or 0.0)
            result.cost_ai += usage_cost
        was_continuation = in_continuation
        if was_continuation:
            continuation_cost_ai += usage_cost
        result.continuations = truncation_attempts
        result.continuation_tokens = continuation_tokens
        result.continuation_cost_ai = continuation_cost_ai

        content = str(getattr(response, "content", "") or "")
        raw_calls = list(getattr(response, "tool_calls", None) or [])
        tool_calls: List[Dict[str, Any]] = []
        for index, raw_call in enumerate(raw_calls, start=1):
            normalized = _normalize_tool_call(
                raw_call, turn=turn_no, index=index)
            if normalized is not None:
                tool_calls.append(normalized)
        source = str(getattr(response, "tool_calls_source", "") or "none")
        finish_reason = getattr(response, "finish_reason", None)
        finish_text = str(finish_reason or "").strip().lower()
        truncated = finish_text == "length"
        output_tokens = int(
            getattr(response, "output_tokens", None)
            or len(content) or 0)

        if truncated:
            truncation_attempts += 1
            # 初始被截断的响应不计入续写预算；只有后续续写响应才消耗
            # 额外 output token 预算（默认 max_output_tokens × 2）
            # 与续写成本上限。
            if was_continuation:
                continuation_tokens += max(0, output_tokens)
            else:
                in_continuation = True
            result.continuations = truncation_attempts
            result.continuation_tokens = continuation_tokens
            result.continuation_cost_ai = continuation_cost_ai
            overrun_reason = ""
            if truncation_attempts > truncation_limit:
                overrun_reason = "max_continuations"
            elif (
                continuation_budget > 0
                and continuation_tokens >= continuation_budget
            ):
                overrun_reason = "token_budget"
            elif (
                cost_cap > 0
                and was_continuation
                and continuation_cost_ai >= cost_cap
            ):
                overrun_reason = "cost_cap"
            _emit({
                "type": "truncated",
                "turn": turn_no,
                "finish_reason": finish_reason,
                "has_tool_calls": bool(tool_calls),
                "content_chars": len(content),
                "attempt": truncation_attempts,
                "continuation": truncation_attempts,
                "continuation_tokens": continuation_tokens,
                "continuation_cost_ai": continuation_cost_ai,
                "continuation_budget": continuation_budget,
                "max_continuations": truncation_limit,
                "max_continuation_cost_ai": cost_cap,
                "max_output_tokens": effective_max_output,
                "overrun_reason": overrun_reason,
            })
            _stream({"type": "status", "status": "continuing"})
            exhausted = bool(overrun_reason)
            if exhausted:
                result.final_text = pending_text + content if not tool_calls else ""
                result.messages = history
                result.stop_reason = "truncated"
                result.overrun_reason = overrun_reason
                result.error = (
                    "模型输出因 token 上限被截断"
                    f"（续写/重试预算耗尽：{overrun_reason}）")
                _stream({
                    "type": "generation_result",
                    "truncated": True,
                    "finish_reason": "length",
                    "overrun_reason": overrun_reason,
                    "continuation": result.continuations,
                    "continuation_tokens": result.continuation_tokens,
                    "continuation_cost_ai": result.continuation_cost_ai,
                    "total_cost_ai": result.cost_ai,
                    "max_continuations": truncation_limit,
                    "max_continuation_tokens": continuation_budget,
                    "max_continuation_cost_ai": cost_cap,
                    "max_output_tokens": effective_max_output,
                })
                return result
            if tool_calls:
                # 🔒 截断响应里的工具调用参数可能不完整：绝不执行。
                #    只保留已产生的正文，然后要求模型重新输出完整调用。
                if content:
                    history.append({"role": "assistant", "content": content})
                history.append({
                    "role": "user",
                    "content": TRUNCATED_TOOL_CALL_PROMPT,
                })
                reset_next_stream = True
                continue
            if content:
                pending_text += content
                history.append({"role": "assistant", "content": content})
                history.append({
                    "role": "user",
                    "content": TRUNCATED_TEXT_CONTINUE_PROMPT,
                })
                reset_next_stream = False
            else:
                history.append({
                    "role": "user",
                    "content": TRUNCATED_EMPTY_PROMPT,
                })
                reset_next_stream = True
            continue

        result.continuation_tokens = continuation_tokens
        result.continuation_cost_ai = continuation_cost_ai
        in_continuation = False
        continuation_tokens = 0
        content = pending_text + content
        pending_text = ""

        if not tool_calls:
            assistant = {"role": "assistant", "content": content}
            history.append(assistant)
            context_tokens = int(tokens or 0) or estimate_context_tokens(
                history)
            result.final_text = content
            result.messages = history
            result.stop_reason = "final"
            _stream({
                "type": "generation_result",
                "truncated": False,
                "finish_reason": finish_reason or "stop",
                "overrun_reason": "",
                "continuation": result.continuations,
                "continuation_tokens": result.continuation_tokens,
                "continuation_cost_ai": result.continuation_cost_ai,
                "total_cost_ai": result.cost_ai,
                "max_continuations": truncation_limit,
                "max_continuation_tokens": continuation_budget,
                "max_continuation_cost_ai": cost_cap,
                "max_output_tokens": effective_max_output,
            })
            _emit({
                "type": "model",
                "turn": turn_no,
                "content": content,
                "model_reasoning": str(
                    getattr(response, "reasoning", "") or ""),
                "tokens": tokens,
                "finish_reason": finish_reason,
                "tool_calls": [],
                "tool_calls_source": source,
                "phase": "work",
            })
            _emit({"type": "round_complete", "turn": turn_no})
            return result

        history.append({
            "role": "assistant",
            "content": content,
            "tool_calls": tool_calls,
        })
        context_tokens = int(tokens or 0) or estimate_context_tokens(history)
        _emit({
            "type": "model",
            "turn": turn_no,
            "content": content,
            "model_reasoning": str(
                getattr(response, "reasoning", "") or ""),
            "tokens": tokens,
            "finish_reason": finish_reason,
            "tool_calls": tool_calls,
            "tool_calls_source": source,
            "phase": "work",
        })

        batch_calls = list(tool_calls)
        truncated_by_limit = False
        if tool_call_limit is not None:
            remaining_calls = max(0, tool_call_limit - result.tool_calls)
            if remaining_calls <= 0:
                result.stop_reason = "max_tool_calls"
                result.error = (
                    f"达到工具调用上限 "
                    f"max_tool_calls={tool_call_limit}")
                result.messages = history
                return result
            if len(batch_calls) > remaining_calls:
                batch_calls = batch_calls[:remaining_calls]
                truncated_by_limit = True

        def _append_tool_outcome(
            call: Mapping[str, Any],
            name: str,
            parsed_arguments: Dict[str, Any],
            raw_result: Any,
        ) -> bool:
            nonlocal context_tokens
            call_id = str(call.get("id") or "")
            ok = _result_ok(raw_result)
            error = _result_error(raw_result) if not ok else ""
            text = _clip_text(
                _result_to_text(raw_result), max_tool_result_chars)
            tool_message = {
                "role": "tool",
                "tool_call_id": call_id,
                "name": name,
                "content": text,
            }
            history.append(tool_message)
            context_tokens += estimate_context_tokens([tool_message])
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
            _stream({
                "type": "tool_done",
                "id": call_id,
                "name": name,
                "ok": ok,
                "error": error,
            })
            return ok

        def _stream_tool_start(
            call: Mapping[str, Any], name: str, arguments: Dict[str, Any],
        ) -> None:
            _stream({
                "type": "tool_start",
                "id": str(call.get("id") or ""),
                "name": name,
                "arguments": _result_to_text(arguments),
            })

        def _invalid_args(parse_error: str) -> Dict[str, Any]:
            return {
                "ok": False,
                "error": parse_error or "invalid_arguments",
                "message": parse_error or "arguments 必须是 JSON 对象",
            }

        batch_names = [
            str(((call.get("function") or {}).get("name") or ""))
            for call in batch_calls
        ]
        use_parallel = bool(
            parallel_enabled
            and len(batch_calls) > 1
            and not any(
                name in complete_names
                or name in stop_names
                or _requires_sequential_tool(name)
                for name in batch_names
            )
        )

        if use_parallel:
            reason = _stopped()
            if reason:
                result.stop_reason = reason
                result.error = (
                    "任务已被停止" if reason == "cancelled"
                    else "工具循环超时")
                result.messages = history
                return result
            parsed_entries: List[
                tuple[Mapping[str, Any], str, Optional[Dict[str, Any]], str]
            ] = []
            for call in batch_calls:
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                arguments_text = str(function.get("arguments") or "")
                arguments, parse_error = _parse_arguments(arguments_text)
                parsed_entries.append((
                    call,
                    name,
                    arguments,
                    "" if arguments is not None
                    else (parse_error or "invalid_arguments"),
                ))
            for entry in parsed_entries:
                _stream_tool_start(
                    entry[0], entry[1],
                    entry[2] if entry[2] is not None else {})
            result.tool_calls += len(batch_calls)

            def _execute_parallel(
                entry: tuple[
                    Mapping[str, Any], str, Optional[Dict[str, Any]], str
                ],
            ) -> tuple[
                tuple[Mapping[str, Any], str, Optional[Dict[str, Any]], str],
                Any,
            ]:
                _call, name, arguments, parse_error = entry
                if arguments is None:
                    return entry, _invalid_args(parse_error)
                try:
                    return entry, execute_tool(name, arguments)
                except Exception as exc:                      # noqa: BLE001
                    return entry, {
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                        "message": f"{type(exc).__name__}: {exc}",
                    }

            with ThreadPoolExecutor(
                max_workers=min(8, len(parsed_entries)),
            ) as pool:
                outcomes = list(pool.map(_execute_parallel, parsed_entries))
            for entry, raw_result in outcomes:
                call, name, arguments, _parse_error = entry
                _append_tool_outcome(
                    call, name,
                    arguments if arguments is not None else {},
                    raw_result)
            if truncated_by_limit:
                result.stop_reason = "max_tool_calls"
                result.error = (
                    f"达到工具调用上限 "
                    f"max_tool_calls={tool_call_limit}")
                result.messages = history
                return result
        else:
            for call in batch_calls:
                reason = _stopped()
                if reason:
                    result.stop_reason = reason
                    result.error = (
                        "任务已被停止" if reason == "cancelled"
                        else "工具循环超时")
                    result.messages = history
                    return result
                result.tool_calls += 1
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                arguments_text = str(function.get("arguments") or "")
                arguments, parse_error = _parse_arguments(arguments_text)
                if arguments is None:
                    raw_result: Any = _invalid_args(parse_error)
                    parsed_arguments: Dict[str, Any] = {}
                else:
                    parsed_arguments = arguments
                _stream_tool_start(call, name, parsed_arguments)
                if arguments is not None:
                    try:
                        raw_result = execute_tool(name, parsed_arguments)
                    except Exception as exc:                  # noqa: BLE001
                        raw_result = {
                            "ok": False,
                            "error": f"{type(exc).__name__}: {exc}",
                            "message": f"{type(exc).__name__}: {exc}",
                        }
                ok = _append_tool_outcome(
                    call, name, parsed_arguments, raw_result)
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
                stop_loop = True
                if (isinstance(raw_result, Mapping)
                        and raw_result.get("stop_loop") is False):
                    stop_loop = False
                if name in stop_names and ok and stop_loop:
                    result.completed = False
                    result.stop_reason = "stopped"
                    result.summary = str(
                        raw_result.get("message")
                        if isinstance(raw_result, Mapping) else ""
                        or "")
                    result.messages = history
                    return result
            if truncated_by_limit:
                result.stop_reason = "max_tool_calls"
                result.error = (
                    f"达到工具调用上限 "
                    f"max_tool_calls={tool_call_limit}")
                result.messages = history
                return result

        _emit({"type": "round_complete", "turn": turn_no})

    result.messages = history
    result.stop_reason = "max_turns"
    result.error = f"达到工具循环上限 max_turns={turn_limit}"
    return result


__all__ = [
    "DEFAULT_MAX_CONTINUATION_TOKENS",
    "DEFAULT_MAX_TOOL_RESULT_CHARS",
    "DEFAULT_MAX_TRUNCATION_RETRIES",
    "ToolLoopResult",
    "run_tool_loop",
]
