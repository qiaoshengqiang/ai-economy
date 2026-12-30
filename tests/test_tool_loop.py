"""通用 Agent Tool Loop：原生 tool_calls → 执行 → tool result → 继续调用。"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

from work.context_compaction import (
    COMPACTION_PREFIX,
    COMPACTION_SYSTEM_PROMPT,
)
from work.tool_loop import run_tool_loop


class _ScriptAgent:
    name = "小博"
    has_brain = True

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.last_usage = {"cost_ai": 0.125}

    def generate(self, messages=None, **kwargs):
        self.calls.append({"messages": list(messages or []), **kwargs})
        response = self.responses[min(
            len(self.calls) - 1, len(self.responses) - 1)]
        if isinstance(response, Exception):
            raise response
        return response


def _response(content="", tool_calls=None, tokens=10):
    return SimpleNamespace(
        content=content,
        tool_calls=list(tool_calls or []),
        tool_calls_source="api" if tool_calls else "none",
        total_tokens=tokens,
        finish_reason="tool_calls" if tool_calls else "stop",
        reasoning="",
    )


def test_tool_loop_runs_tool_then_returns_tool_result_to_model():
    agent = _ScriptAgent([
        _response("", [{
            "id": "call_1",
            "type": "function",
            "function": {
                "name": "workspace_write",
                "arguments": json.dumps({
                    "path": "a.txt", "content": "hello"}),
            },
        }], tokens=11),
        _response("done", tokens=7),
    ])
    seen = []

    def execute(name, arguments):
        seen.append((name, arguments))
        return {"ok": True, "path": arguments["path"], "chars": 5}

    messages = [{"role": "user", "content": "写文件"}]
    tools = [{"type": "function", "function": {
        "name": "workspace_write", "parameters": {"type": "object"}}}]
    result = run_tool_loop(
        agent=agent,
        messages=messages,
        tools=tools,
        execute_tool=execute,
        system_prompt="sys",
        max_turns=5,
        max_tool_calls=5,
    )

    assert result.stop_reason == "final"
    assert result.final_text == "done"
    assert result.turns == 2
    assert result.tool_calls == 1
    assert result.tokens == 18
    assert result.cost_ai == 0.25
    assert seen == [("workspace_write", {"path": "a.txt", "content": "hello"})]

    assert "tools" in agent.calls[0]
    assert agent.calls[0]["tool_choice"] == "auto"
    second_messages = agent.calls[1]["messages"]
    assert second_messages[-2]["role"] == "assistant"
    assert second_messages[-2]["tool_calls"][0]["id"] == "call_1"
    assert second_messages[-1]["role"] == "tool"
    assert second_messages[-1]["tool_call_id"] == "call_1"
    assert '"ok": true' in second_messages[-1]["content"]


def test_work_complete_stops_loop_and_marks_completed():
    agent = _ScriptAgent([
        _response("", [{
            "id": "call_done",
            "type": "function",
            "function": {
                "name": "work_complete",
                "arguments": json.dumps({
                    "result_ref": "result_1", "summary": "完成了"}),
            },
        }]),
        _response("不应该再调用"),
    ])
    called = []

    def execute(name, arguments):
        called.append((name, arguments))
        return {"ok": True, "status": "COMPLETED", "summary": arguments["summary"]}

    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "做"}],
        tools=[{"type": "function", "function": {"name": "work_complete"}}],
        execute_tool=execute,
        max_turns=4,
        max_tool_calls=4,
    )

    assert result.completed is True
    assert result.stop_reason == "completed"
    assert result.summary == "完成了"
    assert result.turns == 1
    assert len(agent.calls) == 1
    assert called == [("work_complete", {
        "result_ref": "result_1", "summary": "完成了"})]


def test_tool_errors_are_fed_back_and_loop_can_continue():
    agent = _ScriptAgent([
        _response("", [{
            "id": "call_bad",
            "type": "function",
            "function": {"name": "workspace_read", "arguments": "{bad"},
        }]),
        _response("", [{
            "id": "call_unknown",
            "type": "function",
            "function": {"name": "unknown", "arguments": "{}"},
        }]),
        _response("我修正了", tokens=3),
    ])
    calls = []

    def execute(name, arguments):
        calls.append(name)
        if name == "unknown":
            raise RuntimeError("boom")
        return {"ok": True}

    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "读"}],
        tools=[{"type": "function", "function": {"name": "workspace_read"}}],
        execute_tool=execute,
        max_turns=5,
        max_tool_calls=5,
    )

    assert result.stop_reason == "final"
    assert result.final_text == "我修正了"
    assert result.tool_calls == 2
    assert calls == ["unknown"]
    tool_messages = [
        item for item in result.messages if item.get("role") == "tool"]
    assert "invalid_json" in tool_messages[0]["content"]
    assert "RuntimeError: boom" in tool_messages[1]["content"]


def test_loop_stops_on_cancel_timeout_and_budget():
    agent = _ScriptAgent([_response("")])

    cancelled = run_tool_loop(
        agent=agent, messages=[{"role": "user", "content": "x"}],
        execute_tool=lambda *_a: {"ok": True},
        should_stop=lambda: True,
    )
    assert cancelled.stop_reason == "cancelled"
    assert cancelled.error == "任务已被停止"

    timed = run_tool_loop(
        agent=agent, messages=[{"role": "user", "content": "x"}],
        execute_tool=lambda *_a: {"ok": True},
        deadline=time.monotonic() - 1,
    )
    assert timed.stop_reason == "timeout"

    max_turns_agent = _ScriptAgent([
        _response("", [{
            "id": "c1", "type": "function",
            "function": {"name": "work_complete", "arguments": "{}"},
        }]),
    ])
    # work_complete with empty result_ref still returns ok from fake executor,
    # so use a non-complete tool to test max_turns.
    budget = run_tool_loop(
        agent=max_turns_agent,
        messages=[{"role": "user", "content": "x"}],
        execute_tool=lambda *_a: {"ok": True},
        complete_tool_names=(),
        max_turns=1,
    )
    assert budget.stop_reason == "max_turns"


def test_default_loop_has_no_turn_or_tool_call_limit():
    sequential = [
        _response("", [{
            "id": f"call_{index}",
            "type": "function",
            "function": {"name": "ping", "arguments": "{}"},
        }]) for index in range(30)
    ] + [_response("done")]
    result = run_tool_loop(
        agent=_ScriptAgent(sequential),
        messages=[{"role": "user", "content": "run"}],
        tools=[{"type": "function", "function": {"name": "ping"}}],
        execute_tool=lambda *_args: {"ok": True},
        complete_tool_names=(),
    )
    assert result.stop_reason == "final"
    assert result.turns == 31
    assert result.tool_calls == 30

    parallel = [
        _response("", [{
            "id": f"call_{index}",
            "type": "function",
            "function": {"name": "ping", "arguments": "{}"},
        } for index in range(70)]),
        _response("done"),
    ]
    parallel_result = run_tool_loop(
        agent=_ScriptAgent(parallel),
        messages=[{"role": "user", "content": "run"}],
        tools=[{"type": "function", "function": {"name": "ping"}}],
        execute_tool=lambda *_args: {"ok": True},
        complete_tool_names=(),
    )
    assert parallel_result.stop_reason == "final"
    assert parallel_result.tool_calls == 70


class _CompactionAgent(_ScriptAgent):
    def __init__(self, responses, *, summary_error=None):
        super().__init__(responses)
        self.summary_calls = []
        self.summary_error = summary_error

    def generate(self, messages=None, **kwargs):
        if kwargs.get("system") == COMPACTION_SYSTEM_PROMPT:
            self.summary_calls.append({
                "messages": list(messages or []), **kwargs})
            if self.summary_error is not None:
                raise self.summary_error
            return _response("压缩摘要：已完成部分工作", tokens=5)
        return super().generate(messages=messages, **kwargs)


def _ping_call(call_id, name="ping"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": "{}"},
    }


def _ping_tools(*names):
    return [{"type": "function", "function": {"name": name}}
            for name in names]


def test_tool_loop_compacts_context_before_next_call():
    script = [
        _response("", [_ping_call("call_1")], tokens=20),
        _response("", [_ping_call("call_2")], tokens=75),
        _response("done", tokens=10),
    ]
    agent = _CompactionAgent(script)
    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "初始任务"}],
        tools=_ping_tools("ping"),
        execute_tool=lambda *_a: {"ok": True, "data": "x" * 2000},
        complete_tool_names=(),
        context_window=100,
        compact_remaining_percent=30,
        compact_keep_recent_tokens=1,
    )

    assert result.stop_reason == "final"
    assert result.final_text == "done"
    # 第 3 次模型调用前已压缩：上下文里出现摘要消息。
    assert len(agent.summary_calls) == 1
    assert len(agent.calls) == 3
    third_messages = agent.calls[2]["messages"]
    assert any(
        COMPACTION_PREFIX in str(item.get("content") or "")
        for item in third_messages
    )
    compaction_events = [
        item for item in result.events
        if item.get("type") == "context_compaction"
    ]
    assert len(compaction_events) == 1
    event = compaction_events[0]
    assert event["turn"] == 3
    assert event["after_tokens"] < event["before_tokens"]
    assert event["fallback"] is False


def test_tool_loop_compaction_falls_back_without_breaking_loop():
    script = [
        _response("", [_ping_call("call_1")], tokens=20),
        _response("", [_ping_call("call_2")], tokens=75),
        _response("done", tokens=10),
    ]
    agent = _CompactionAgent(
        script, summary_error=RuntimeError("summary unavailable"))
    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "初始任务"}],
        execute_tool=lambda *_a: {"ok": True, "data": "x" * 6000},
        context_window=100,
        compact_remaining_percent=30,
        compact_keep_recent_tokens=1,
    )

    assert result.stop_reason == "final"
    assert result.final_text == "done"
    event = next(
        item for item in result.events
        if item.get("type") == "context_compaction")
    assert event["fallback"] is True
    assert "summary unavailable" in event["error"]


def test_tool_loop_runs_parallel_safe_tool_calls_concurrently():
    barrier = threading.Barrier(2, timeout=2)
    seen = []
    lock = threading.Lock()

    def execute(name, arguments):
        with lock:
            seen.append(name)
        barrier.wait()
        time.sleep(0.01)
        return {"ok": True, "name": name}

    agent = _ScriptAgent([
        _response("", [
            _ping_call("call_1", "ping_a"),
            _ping_call("call_2", "ping_b"),
        ]),
        _response("done"),
    ])
    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "并行调用"}],
        execute_tool=execute,
        complete_tool_names=(),
        parallel_tool_calls=True,
    )

    assert result.stop_reason == "final"
    assert result.tool_calls == 2
    assert sorted(seen) == ["ping_a", "ping_b"]
    tool_events = [
        item for item in result.events if item.get("type") == "tool"]
    assert [item["tool_call_id"] for item in tool_events] == [
        "call_1", "call_2"]
    assert all(item["ok"] for item in tool_events)
    tool_messages = [
        item for item in result.messages if item.get("role") == "tool"]
    assert [item["tool_call_id"] for item in tool_messages] == [
        "call_1", "call_2"]


def test_tool_loop_isolates_error_in_parallel_batch():
    def execute(name, arguments):
        if name == "boom":
            raise RuntimeError("boom")
        return {"ok": True, "name": name}

    agent = _ScriptAgent([
        _response("", [
            _ping_call("call_1", "boom"),
            _ping_call("call_2", "ok"),
        ]),
        _response("done"),
    ])
    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "并行异常"}],
        execute_tool=execute,
        complete_tool_names=(),
        parallel_tool_calls=True,
    )

    assert result.stop_reason == "final"
    assert result.tool_calls == 2
    tool_messages = [
        item for item in result.messages if item.get("role") == "tool"]
    assert len(tool_messages) == 2
    assert "RuntimeError: boom" in tool_messages[0]["content"]
    assert '"ok": true' in tool_messages[1]["content"]


def test_write_tools_in_same_batch_stay_sequential():
    active = 0
    max_active = 0
    order = []
    lock = threading.Lock()

    def execute(name, arguments):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            order.append(arguments["path"])
        time.sleep(0.03)
        with lock:
            active -= 1
        return {"ok": True, "path": arguments["path"]}

    agent = _ScriptAgent([
        _response("", [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "workspace_write",
                    "arguments": json.dumps({"path": "a.txt",
                                             "content": "a"}),
                },
            },
            {
                "id": "call_2",
                "type": "function",
                "function": {
                    "name": "workspace_write",
                    "arguments": json.dumps({"path": "b.txt",
                                             "content": "b"}),
                },
            },
        ]),
        _response("done"),
    ])
    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "写两个文件"}],
        execute_tool=execute,
        complete_tool_names=(),
        parallel_tool_calls=True,
    )

    assert result.stop_reason == "final"
    assert max_active == 1
    assert order == ["a.txt", "b.txt"]


def test_before_call_can_inject_user_message():
    agent = _ScriptAgent([_response("done")])
    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "start"}],
        execute_tool=lambda *_a: {"ok": True},
        before_call=lambda _turn: "补充要求",
    )
    assert result.stop_reason == "final"
    assert agent.calls[0]["messages"][-1] == {
        "role": "user", "content": "补充要求"}
