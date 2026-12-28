"""通用 Agent Tool Loop：原生 tool_calls → 执行 → tool result → 继续调用。"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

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
