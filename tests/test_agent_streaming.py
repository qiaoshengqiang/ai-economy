"""所有 Agent 的流式输出：Tool Loop / Builtin / Life / Pi / Controller。"""

from __future__ import annotations

import json
from types import SimpleNamespace

from work.life_policy import LifePolicy
from work.life_turn import LifeMessage, LifeStimulus, LifeTurnRuntime
from work.tool_loop import (
    TRUNCATED_EMPTY_PROMPT,
    TRUNCATED_TEXT_CONTINUE_PROMPT,
    TRUNCATED_TOOL_CALL_PROMPT,
    run_tool_loop,
)


def _response(
    content="", tool_calls=None, *, finish_reason=None, output_tokens=10,
    reasoning="",
):
    return SimpleNamespace(
        content=content,
        tool_calls=list(tool_calls or []),
        tool_calls_source="api" if tool_calls else "none",
        total_tokens=10,
        output_tokens=output_tokens,
        finish_reason=(
            finish_reason
            if finish_reason is not None
            else ("tool_calls" if tool_calls else "stop")),
        reasoning=reasoning,
    )


class _ScriptAgent:
    name = "小博"
    has_brain = True

    def __init__(self, responses, *, emit_deltas=False):
        self.responses = list(responses)
        self.calls = []
        self.last_usage = {"cost_ai": 0.125}
        self.emit_deltas = emit_deltas

    def generate(self, messages=None, **kwargs):
        self.calls.append({"messages": list(messages or []), **kwargs})
        response = self.responses[min(
            len(self.calls) - 1, len(self.responses) - 1)]
        callback = kwargs.get("on_stream_delta")
        if self.emit_deltas and callable(callback):
            callback({"type": "reasoning_delta", "text": "想"})
            callback({"type": "content_delta", "text": response.content})
            for call in response.tool_calls:
                callback({
                    "type": "tool_call_delta",
                    "index": 0,
                    "id": call.get("id") or "",
                    "name": call.get("function", {}).get("name") or "",
                    "arguments": call.get("function", {}).get("arguments") or "",
                })
        return response


def _tool_call(call_id, name, arguments):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": (
                arguments if isinstance(arguments, str)
                else json.dumps(arguments)),
        },
    }


def test_tool_loop_streams_deltas_and_tool_status():
    agent = _ScriptAgent([
        _response("", [_tool_call("call_1", "workspace_read", {"path": "a"})]),
        _response("done"),
    ], emit_deltas=True)
    events = []
    executed = []

    def execute(name, args):
        executed.append((name, args))
        return {"ok": True}

    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "做"}],
        tools=[{"type": "function", "function": {"name": "workspace_read"}}],
        execute_tool=execute,
        max_turns=4,
        max_tool_calls=4,
        stream_callback=events.append,
    )

    assert result.stop_reason == "final"
    assert result.final_text == "done"
    assert executed == [("workspace_read", {"path": "a"})]
    kinds = [item.get("type") for item in events]
    assert kinds.count("reset") == 2
    assert "reasoning_delta" in kinds
    assert "content_delta" in kinds
    assert "tool_call_delta" in kinds
    assert "tool_start" in kinds
    assert "tool_done" in kinds
    # 每次实际模型调用都带上 on_stream_delta 注入点
    assert all(callable(call.get("on_stream_delta")) for call in agent.calls)
    assert not any(item.get("type") == "stream_end" for item in events)


def test_tool_loop_never_executes_truncated_tool_call_and_retries():
    truncated = _response(
        "", [_tool_call("call_bad", "workspace_write", '{"path":"a"')],
        finish_reason="length", output_tokens=100)
    complete = _response(
        "", [_tool_call("call_ok", "workspace_write",
                        {"path": "a", "content": "hi"})])
    agent = _ScriptAgent([truncated, complete, _response("done")])
    executed = []
    events = []

    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "写文件"}],
        tools=[{"type": "function", "function": {
            "name": "workspace_write"}}],
        execute_tool=lambda name, args: (
            executed.append((name, args)) or {"ok": True}),
        max_turns=6,
        max_tool_calls=6,
        stream_callback=events.append,
    )

    assert result.stop_reason == "final"
    assert result.final_text == "done"
    assert executed == [("workspace_write", {"path": "a", "content": "hi"})]
    second_messages = agent.calls[1]["messages"]
    assert second_messages[-1] == {
        "role": "user", "content": TRUNCATED_TOOL_CALL_PROMPT}
    # 截断的 tool_calls 不能进入 assistant 历史
    assert all(
        not (
            message.get("role") == "assistant"
            and any(
                call.get("id") == "call_bad"
                for call in (message.get("tool_calls") or []))
        )
        for message in second_messages
    )
    kinds = [item.get("type") for item in events]
    assert "status" in kinds
    assert any(
        item.get("type") == "truncated"
        and item.get("has_tool_calls") is True
        for item in result.events)


def test_tool_loop_truncated_tool_call_stops_when_budget_exhausted():
    truncated = _response(
        "", [_tool_call("call_bad", "workspace_write", '{"path":')],
        finish_reason="length", output_tokens=100)
    agent = _ScriptAgent([truncated])
    executed = []

    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "写文件"}],
        tools=[{"type": "function", "function": {
            "name": "workspace_write"}}],
        execute_tool=lambda name, args: (
            executed.append(name) or {"ok": True}),
        max_turns=10,
        max_truncation_retries=2,
        max_continuation_tokens=100000,
    )

    assert result.stop_reason == "truncated"
    assert "截断" in result.error
    assert executed == []
    assert len(agent.calls) == 3


def test_tool_loop_continues_truncated_final_text_and_merges():
    agent = _ScriptAgent([
        _response("hello ", finish_reason="length", output_tokens=100),
        _response("world", finish_reason="stop", output_tokens=20),
    ])
    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "说点什么"}],
        execute_tool=lambda name, args: {"ok": True},
        max_turns=6,
    )

    assert result.stop_reason == "final"
    assert result.final_text == "hello world"
    assert agent.calls[1]["messages"][-1] == {
        "role": "user", "content": TRUNCATED_TEXT_CONTINUE_PROMPT}


def test_tool_loop_continuation_budget_is_twice_max_output_tokens():
    agent = _ScriptAgent([
        _response("x", finish_reason="length", output_tokens=100),
    ])
    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "做"}],
        execute_tool=lambda name, args: {"ok": True},
        max_turns=20,
        max_output_tokens=100,
    )

    # 初始截断响应不占用续写预算；额外允许 100 × 2 = 200 output tokens。
    # 每次续写输出 100：第 1 次 100 < 200，第 2 次 200 -> 停止。
    assert result.stop_reason == "truncated"
    assert len(agent.calls) == 3
    assert result.final_text == "xxx"


def test_tool_loop_initial_truncation_does_not_consume_budget():
    agent = _ScriptAgent([
        _response("a", finish_reason="length", output_tokens=500),
        _response("b", finish_reason="stop", output_tokens=10),
    ])
    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "做"}],
        execute_tool=lambda name, args: {"ok": True},
        max_turns=6,
        max_output_tokens=100,
    )

    assert result.stop_reason == "final"
    assert result.final_text == "ab"
    assert len(agent.calls) == 2


def test_tool_loop_empty_truncated_response_retries_with_prompt():
    agent = _ScriptAgent([
        _response("", finish_reason="length", output_tokens=100),
        _response("好的", finish_reason="stop"),
    ])
    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "做"}],
        execute_tool=lambda name, args: {"ok": True},
        max_turns=6,
    )

    assert result.final_text == "好的"
    assert agent.calls[1]["messages"][-1] == {
        "role": "user", "content": TRUNCATED_EMPTY_PROMPT}


def test_life_turn_passes_stream_callback_to_model():
    class _Agent:
        name = "小伊"
        has_brain = True
        last_usage = {"cost_ai": 0.1, "total_tokens": 5}

        def __init__(self):
            self.calls = []

        def generate(self, **kwargs):
            self.calls.append(kwargs)
            callback = kwargs.get("on_stream_delta")
            if callable(callback):
                callback({"type": "reasoning_delta", "text": "想"})
                callback({"type": "content_delta", "text": '{"reply":"好"}'})
            return SimpleNamespace(
                content='{"reply":"好"}', total_tokens=5,
                model="m", provider="p", finish_reason="stop")

    agent = _Agent()
    runtime = LifeTurnRuntime(
        agent_lookup=lambda aid: agent,
        send_fn=lambda **kwargs: {"ok": True, "message_id": "msg_1"},
        system_prompt_fn=lambda _aid: "你是小伊。",
    )
    events = []
    message = LifeMessage(
        message_id="msg_in", from_agent="agent_a", text="你好",
        conversation_id="conv", payload={"kind": "agent_message"})
    stimulus = LifeStimulus(
        agent_id="agent_e", wake_id="wake_1", kind="message",
        conversation_id="conv", messages=[message])
    result = runtime.run(
        stimulus, LifePolicy(enabled=True),
        stream_callback=events.append)

    assert result.outcome == "replied"
    assert agent.calls
    assert callable(agent.calls[0].get("on_stream_delta"))
    kinds = [item.get("type") for item in events]
    assert "reset" in kinds
    assert "reasoning_delta" in kinds
    assert "content_delta" in kinds


def test_llm_proxy_emits_stream_deltas():
    from work.llm_proxy import AIEOSLLMProxy

    deltas = []
    proxy = AIEOSLLMProxy(
        SimpleNamespace(recorder=None),
        agent_id="agent_pi", task_id="task_pi",
        api_key="fake", upstream_base_url="http://127.0.0.1:1",
        on_stream_delta=deltas.append,
    )
    proxy.emit_openai_delta({"reasoning_content": "想"})
    proxy.emit_openai_delta({"content": "正文"})
    proxy.emit_openai_delta({"tool_calls": [{
        "index": 0, "id": "call_1",
        "function": {"name": "read", "arguments": '{"path":'}}]})

    assert deltas[0] == {"type": "reasoning_delta", "text": "想"}
    assert deltas[1] == {"type": "content_delta", "text": "正文"}
    assert deltas[2]["type"] == "tool_call_delta"
    assert deltas[2]["id"] == "call_1"
    assert deltas[2]["name"] == "read"
    assert deltas[2]["arguments"] == '{"path":'


def test_controller_agent_stream_snapshot_reset_tools_and_task_detail(
    tmp_path,
):
    from work.controller import AIEOSController

    runtime = SimpleNamespace(
        directory=SimpleNamespace(all=lambda: [
            SimpleNamespace(agent_id="agent_a", available=True),
            SimpleNamespace(agent_id="agent_b", available=True),
        ]),
        economy=SimpleNamespace(
            agent=lambda aid: SimpleNamespace(has_brain=True)),
        tasks=SimpleNamespace(list_tasks=lambda limit=50: []),
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        task_root=tmp_path / "tasks",
        settings_path=tmp_path / "ui_settings.json",
    )
    try:
        callback = controller._task_stream_callback("task_1", "agent_b")
        callback({"type": "reset"})
        callback({"type": "reasoning_delta", "text": "思考"})
        callback({"type": "content_delta", "text": "输出"})
        callback({"type": "tool_call_delta", "index": 0, "id": "call_1",
                  "name": "workspace_write", "arguments": '{"path":"a"}'})
        callback({"type": "tool_done", "id": "call_1",
                  "name": "workspace_write", "ok": True})
        snapshot = controller.agent_streams_snapshot()
        assert len(snapshot) == 1
        item = snapshot[0]
        assert item["stream_id"] == "task:task_1"
        assert item["agent_id"] == "agent_b"
        assert item["task_id"] == "task_1"
        assert item["reasoning"] == "思考"
        assert item["content"] == "输出"
        assert item["tool_calls"][0]["name"] == "workspace_write"
        assert item["tool_calls"][0]["status"] == "done"
        assert controller.state()["agent_streams"] == snapshot
        assert controller.agent_streams_for_task("task_1") == snapshot
        assert controller.agent_streams_for_task("task_x") == []

        callback({"type": "reset"})
        item = controller.agent_streams_snapshot()[0]
        assert item["reasoning"] == ""
        assert item["content"] == ""
        assert item["tool_calls"] == []

        callback({"type": "stream_end"})
        assert controller.agent_streams_snapshot() == []
    finally:
        controller.close()


def test_controller_continuation_budget_uses_max_output_tokens_times_two():
    from work.controller import AIEOSController

    agent = SimpleNamespace(
        has_brain=True,
        brain=SimpleNamespace(settings=SimpleNamespace(
            max_output_tokens=65536, max_tokens=65536)),
    )
    runtime = SimpleNamespace(
        directory=SimpleNamespace(all=lambda: [
            SimpleNamespace(agent_id="agent_a", available=True),
        ]),
        economy=SimpleNamespace(agent=lambda aid: agent),
        tasks=SimpleNamespace(list_tasks=lambda limit=50: []),
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        task_root=None,
        settings_path=None,
    )
    try:
        assert controller._continuation_token_budget("agent_a") == 131072
        front = controller._front_runtime()
        assert front is not None
        assert front.max_continuation_tokens == 131072
    finally:
        controller.close()

    # 低于 Provider 下限时按实际下限 256 计算。
    agent.brain.settings.max_output_tokens = 100
    agent.brain.settings.max_tokens = 100
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        task_root=None,
        settings_path=None,
    )
    try:
        assert controller._continuation_token_budget("agent_a") == 512
    finally:
        controller.close()


def test_ui_wires_generic_agent_streams():
    from pathlib import Path

    static = Path(__file__).resolve().parent.parent / "ui" / "static"
    index = (static / "index.html").read_text(encoding="utf-8")
    app = (static / "app.js").read_text(encoding="utf-8")
    task_html = (static / "task.html").read_text(encoding="utf-8")
    task_js = (static / "task.js").read_text(encoding="utf-8")
    server = (
        Path(__file__).resolve().parent.parent / "ui" / "server.py"
    ).read_text(encoding="utf-8")

    assert 'id="agent-streams"' in index
    assert 'id="agent-stream-btn"' in index
    assert 'id="agent-stream-drawer"' in index
    assert "Agent 思考" in index
    # 后台 Agent 的实时流不再放进对话区域；只通过首页入口的抽屉查看。
    chat_start = index.index('<section class="panel chat-panel">')
    chat_end = index.index("</section>", chat_start)
    chat_panel = index[chat_start:chat_end]
    assert 'id="agent-streams"' not in chat_panel
    assert "updateAgentStreams" in app
    assert "setAgentStreamsOpen" in app
    assert "agent_streams" in app
    assert 'id="task-live"' in task_html
    assert "renderLiveStream" in task_js
    assert "agent_streams" in task_js
    assert '"agent_streams"' in server
