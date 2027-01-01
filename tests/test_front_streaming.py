"""Front 思考流式展示 + 截断续写回归。"""

from __future__ import annotations

import socket
from types import SimpleNamespace

import pytest

from front import FrontIntent
from front.runtime import (
    FRONT_CONTINUE_PROMPT,
    FrontAgentRuntime,
    _merge_continuation,
)


class _Response:
    def __init__(self, finish_reason, output_tokens=None):
        self.finish_reason = finish_reason
        self.output_tokens = output_tokens


def test_openai_compatible_stream_aggregates_reasoning_content_usage():
    from llm.deepseek import DeepSeekProvider, HTTPResult

    seen = {}

    def stream_post(url, payload, headers, timeout, on_line):
        seen["url"] = url
        seen["payload"] = payload
        seen["headers"] = headers
        for line in [
            'data: {"model":"deepseek-chat","choices":[{"index":0,'
            '"delta":{"role":"assistant","reasoning_content":"先想"}}]}',
            "",
            'data: {"choices":[{"index":0,'
            '"delta":{"reasoning_content":"一下"}}]}',
            'data: {"choices":[{"index":0,'
            '"delta":{"content":"{\\"intent\\":\\"direct_reply\\","}}]}',
            'data: {"choices":[{"index":0,'
            '"delta":{"content":"\\"reply\\":\\"好\\"}"}}]}',
            'data: {"choices":[{"index":0,"delta":{},'
            '"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":10,"completion_tokens":5,'
            '"total_tokens":15}}',
            "data: [DONE]",
        ]:
            on_line(line)
        return HTTPResult(200, "")

    provider = DeepSeekProvider(
        {}, "deepseek-chat",
        api_key_override="sk-test",
        http_post_stream=stream_post,
    )
    deltas = []
    response = provider.generate(
        messages="hi", on_stream_delta=deltas.append)

    assert response.content == '{"intent":"direct_reply","reply":"好"}'
    assert response.reasoning == "先想一下"
    assert response.finish_reason == "stop"
    assert response.total_tokens == 15
    assert response.token_source == "api"

    assert seen["payload"]["stream"] is True
    assert seen["payload"]["stream_options"] == {"include_usage": True}
    assert "text/event-stream" in seen["headers"]["Accept"]
    kinds = [item.get("type") for item in deltas]
    assert kinds == [
        "reasoning_delta", "reasoning_delta",
        "content_delta", "content_delta",
    ]
    assert "".join(
        item["text"] for item in deltas
        if item.get("type") == "reasoning_delta") == "先想一下"
    assert "".join(
        item["text"] for item in deltas
        if item.get("type") == "content_delta") == response.content


def test_openai_compatible_stream_aggregates_tool_call_arguments():
    from llm.deepseek import DeepSeekProvider, HTTPResult

    def stream_post(url, payload, headers, timeout, on_line):
        for line in [
            'data: {"model":"deepseek-chat","choices":[{"index":0,'
            '"delta":{"tool_calls":[{"index":0,"id":"call_1",'
            '"type":"function","function":{"name":"task_get",'
            '"arguments":"{\\"task_id\\":"}}]}}]}',
            'data: {"choices":[{"index":0,"delta":{"tool_calls":'
            '[{"index":0,"function":{"arguments":"\\"task_1\\"}"}}]}}]}',
            'data: {"choices":[{"index":0,"delta":{},'
            '"finish_reason":"tool_calls"}],'
            '"usage":{"prompt_tokens":8,"completion_tokens":4,'
            '"total_tokens":12}}',
            "data: [DONE]",
        ]:
            on_line(line)
        return HTTPResult(200, "")

    provider = DeepSeekProvider(
        {}, "deepseek-chat",
        api_key_override="sk-test",
        http_post_stream=stream_post,
    )
    deltas = []
    response = provider.generate(
        messages="hi", on_stream_delta=deltas.append)

    assert response.content == ""
    assert response.finish_reason == "tool_calls"
    assert response.tool_calls == [{
        "id": "call_1",
        "type": "function",
        "function": {
            "name": "task_get",
            "arguments": '{"task_id":"task_1"}',
        },
    }]
    assert any(
        item.get("type") == "tool_call_delta" for item in deltas)


def test_mock_provider_emits_stream_delta():
    from llm.mock import MockProvider

    provider = MockProvider(fixed_content="你好")
    deltas = []
    response = provider.generate(
        messages="hi", on_stream_delta=deltas.append)

    assert response.content == "你好"
    assert deltas == [{"type": "content_delta", "text": "你好"}]


def test_front_continues_truncated_output_with_mixed_turn_messages():
    prompts = []
    calls = []
    state = {"response": None}

    def plain_think(prompt):
        prompts.append(prompt)
        state["response"] = _Response("length")
        return '{"intent":"direct_reply","reply":"你'

    def think_messages(messages):
        calls.append(messages)
        state["response"] = _Response("stop")
        return '好"}'

    events = []
    runtime = FrontAgentRuntime(
        "front", plain_think,
        think_messages=think_messages,
        last_response_fn=lambda: state["response"],
        stream_callback=events.append,
    )
    turn = runtime.decide_turn("你好")

    assert turn.primary.intent == FrontIntent.DIRECT_REPLY
    assert turn.primary.reply == "你好"
    assert turn.raw_output == '{"intent":"direct_reply","reply":"你好"}'
    assert runtime.last_continuations == 1
    assert len(prompts) == 1
    assert "你好" in prompts[0]
    assert len(calls) == 1
    assert [item["role"] for item in calls[0]] == [
        "user", "assistant", "user"]
    assert calls[0][1]["content"] == (
        '{"intent":"direct_reply","reply":"你')
    assert calls[0][2]["content"] == FRONT_CONTINUE_PROMPT
    assert any(
        item.get("type") == "continuation"
        and item.get("count") == 1
        for item in events)


def test_front_continues_truncated_output_with_plain_think_fallback():
    prompts = []
    state = {"response": None}

    def think(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            state["response"] = _Response("length")
            return '{"intent":"direct_reply","reply":"a'
        state["response"] = _Response("stop")
        return 'b"}'

    runtime = FrontAgentRuntime(
        "front", think,
        last_response_fn=lambda: state["response"],
    )
    turn = runtime.decide_turn("你好")

    assert turn.primary.intent == FrontIntent.DIRECT_REPLY
    assert turn.primary.reply == "ab"
    assert len(prompts) == 2
    assert '{"intent":"direct_reply","reply":"a' in prompts[1]
    assert "你上一轮已输出的内容（因 token 上限被截断）" in prompts[1]
    assert FRONT_CONTINUE_PROMPT in prompts[1]
    assert runtime.last_raw_output == (
        '{"intent":"direct_reply","reply":"ab"}')


def test_front_continuation_is_bounded():
    calls = []

    def think(_prompt):
        calls.append(1)
        state["response"] = _Response("length")
        return chr(ord("a") + len(calls) - 1)

    state = {"response": None}
    runtime = FrontAgentRuntime(
        "front", think,
        last_response_fn=lambda: state["response"],
        max_continuations=2,
    )
    raw = runtime._think_with_retry("p")

    assert len(calls) == 3
    assert raw == "abc"
    assert runtime.last_continuations == 2
    assert runtime.last_truncated is True


def test_front_continuation_stops_at_token_budget():
    calls = []

    def think(_prompt):
        calls.append(1)
        state["response"] = _Response("length", output_tokens=256)
        return "x" * len(calls)

    state = {"response": None}
    runtime = FrontAgentRuntime(
        "front", think,
        last_response_fn=lambda: state["response"],
        max_continuations=10,
        max_continuation_tokens=200,
    )
    raw = runtime._think_with_retry("p")

    assert len(calls) == 2
    assert raw == "xx"
    assert runtime.last_continuations == 1
    assert runtime.last_truncated is True


def test_front_turn_marks_truncated_prose_fallback():
    calls = []

    def think(_prompt):
        calls.append(1)
        state["response"] = _Response("length", output_tokens=100)
        return "这是一个没有 JSON 的长 prose 回答，内容很长很长很长。"

    state = {"response": None}
    runtime = FrontAgentRuntime(
        "front", think,
        last_response_fn=lambda: state["response"],
        max_continuations=0,
    )
    turn = runtime.decide_turn("你好")

    assert calls
    assert turn.primary.intent == FrontIntent.DIRECT_REPLY
    assert turn.truncated is True
    assert turn.to_dict()["truncated"] is True


def test_front_emits_retry_event_after_failed_attempt():
    calls = []
    events = []

    def think(_prompt):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("stream idle timeout")
        return '{"intent":"direct_reply","reply":"好了"}'

    runtime = FrontAgentRuntime(
        "front", think,
        stream_callback=events.append,
        think_retries=1,
    )
    turn = runtime.decide_turn("你好")

    assert turn.primary.reply == "好了"
    retries = [item for item in events if item.get("type") == "retry"]
    assert len(retries) == 1
    assert retries[0]["attempt"] == 1
    assert retries[0]["next_attempt"] == 2
    assert retries[0]["max_attempts"] == 2
    assert "stream idle timeout" in retries[0]["error"]


def test_controller_warns_when_front_reply_still_truncated(tmp_path):
    from front.contracts import FrontDecision, FrontTurn
    from work.controller import AIEOSController, WorkJob

    class _Front:
        def decide_turn(self, _text, **_kwargs):
            return FrontTurn(
                decisions=[FrontDecision(
                    intent=FrontIntent.DIRECT_REPLY,
                    reply="只有十章")],
                raw_output="只有十章",
                truncated=True,
                continuations=4,
            )

    runtime = SimpleNamespace(
        directory=SimpleNamespace(all=lambda: [
            SimpleNamespace(agent_id="agent_a", available=True)]),
        economy=SimpleNamespace(
            agent=lambda aid: SimpleNamespace(has_brain=True, brain=None)),
        tasks=SimpleNamespace(list_tasks=lambda limit=50: []),
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        task_root=tmp_path / "tasks",
        settings_path=tmp_path / "ui_settings.json",
    )
    controller._front_runtime = lambda *_args, **_kwargs: _Front()
    job = WorkJob(job_id="job_trunc", human_text="背道德经")
    controller._jobs[job.job_id] = job
    try:
        controller._run_job(job)
        messages = controller._messages
    finally:
        controller.close()

    assert job.front_decision["truncated"] is True
    assert job.front_decision["continuations"] == 4
    assert any(
        item.get("role") == "system"
        and "已自动续写 4 次" in (item.get("text") or "")
        for item in messages)


def test_merge_continuation_handles_restart_and_long_overlap():
    assert _merge_continuation("abc", "abcdef") == "abcdef"
    assert _merge_continuation("abc", "def") == "abcdef"
    accumulated = "0123456789abcdefgh"
    assert _merge_continuation(
        accumulated, "abcdefghXYZ") == accumulated + "XYZ"
    # 短输出即使字符重合也不会凭空多出或少掉内容
    assert _merge_continuation("x", "xx") == "xx"
    assert _merge_continuation("x", "y") == "xy"


def test_controller_front_stream_snapshot_reset_and_cap(tmp_path):
    from work.controller import (
        AIEOSController, FRONT_STREAM_TEXT_LIMIT,
    )

    runtime = SimpleNamespace(
        directory=SimpleNamespace(all=lambda: [
            SimpleNamespace(agent_id="agent_a", available=True)]),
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
        assert controller.front_stream_snapshot() is None
        controller._front_stream_start("job_1")
        controller._front_stream_delta({
            "type": "reasoning_delta", "text": "想"})
        controller._front_stream_delta({
            "type": "content_delta", "text": '{"intent":'})
        snapshot = controller.front_stream_snapshot()
        assert snapshot["job_id"] == "job_1"
        assert snapshot["reasoning"] == "想"
        assert snapshot["content"] == '{"intent":'
        assert snapshot["active"] is True
        assert snapshot["seq"] == 2
        assert controller.state()["front_stream"]["content"] == '{"intent":'

        controller._front_stream_delta({
            "type": "continuation", "count": 1})
        snapshot = controller.front_stream_snapshot()
        assert snapshot["status"] == "continuing"
        assert snapshot["continuation"] == 1

        controller._front_stream_delta({
            "type": "retry", "attempt": 1, "max_attempts": 3,
            "error": "LLMTimeoutError: 流式输出空闲超时"})
        snapshot = controller.front_stream_snapshot()
        assert snapshot["status"] == "retrying"
        assert snapshot["retry_attempt"] == 1
        assert snapshot["retry_max_attempts"] == 3
        assert "超时" in snapshot["last_error"]

        controller._front_stream_delta({"type": "reset"})
        snapshot = controller.front_stream_snapshot()
        assert snapshot["reasoning"] == ""
        assert snapshot["content"] == ""
        assert snapshot["continuation"] == 0
        assert snapshot["status"] == "thinking"
        assert snapshot["retry_attempt"] == 0
        assert snapshot["last_error"] == ""

        controller._front_stream_delta({
            "type": "content_delta",
            "text": "x" * (FRONT_STREAM_TEXT_LIMIT + 5),
        })
        snapshot = controller.front_stream_snapshot()
        assert len(snapshot["content"]) == FRONT_STREAM_TEXT_LIMIT
        assert snapshot["content_truncated"] is True

        controller._front_stream_stop("other_job")
        assert controller.front_stream_snapshot() is not None
        controller._front_stream_stop("job_1")
        assert controller.front_stream_snapshot() is None
    finally:
        controller.close()


def test_controller_front_runtime_streams_through_think_callback(tmp_path):
    from work.controller import AIEOSController

    class _Agent:
        has_brain = True
        last_response = None

        def __init__(self):
            self.seen = []

        def think(self, prompt, **kwargs):
            self.seen.append(kwargs)
            callback = kwargs.get("on_stream_delta")
            if callable(callback):
                callback({"type": "reasoning_delta", "text": "先想一想"})
                callback({
                    "type": "content_delta",
                    "text": '{"intent":"direct_reply","reply":"好"}',
                })
            return '{"intent":"direct_reply","reply":"好"}'

    agent = _Agent()
    runtime = SimpleNamespace(
        directory=SimpleNamespace(all=lambda: [
            SimpleNamespace(agent_id="agent_a", available=True)]),
        economy=SimpleNamespace(agent=lambda aid: agent),
        tasks=SimpleNamespace(list_tasks=lambda limit=50: []),
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        task_root=tmp_path / "tasks",
        settings_path=tmp_path / "ui_settings.json",
    )
    try:
        controller._front_stream_start("job_stream")
        front = controller._front_runtime()
        decision = front.decide("你好")
        snapshot = controller.front_stream_snapshot()
        assert decision.reply == "好"
        assert snapshot["reasoning"] == "先想一想"
        assert snapshot["content"] == (
            '{"intent":"direct_reply","reply":"好"}')
        assert snapshot["seq"] >= 3
        assert agent.seen and callable(agent.seen[0].get("on_stream_delta"))
        controller._front_stream_stop("job_stream")
        assert controller.front_stream_snapshot() is None
    finally:
        controller.close()


def test_front_live_panel_wired_in_ui():
    from pathlib import Path

    static = Path(__file__).resolve().parent.parent / "ui" / "static"
    index = (static / "index.html").read_text(encoding="utf-8")
    app = (static / "app.js").read_text(encoding="utf-8")
    style = (static / "style.css").read_text(encoding="utf-8")
    server = (
        Path(__file__).resolve().parent.parent / "ui" / "server.py"
    ).read_text(encoding="utf-8")

    assert 'id="front-live"' in index
    assert 'id="front-live-reasoning"' in index
    assert 'id="front-live-content"' in index
    assert "updateLiveStream" in app
    assert "front_stream" in app
    assert "EventSource" in app
    assert "仅显示最近内容" in app
    assert "等待上一条 Front 请求结束" in app
    assert "上次响应超时" in app
    assert "正在重试" in app
    assert "等待模型响应" in app
    assert "content_chars" in app
    assert ".front-live" in style
    assert '"front_stream"' in server or "front_stream" in server
    task_js = (static / "task.js").read_text(encoding="utf-8")
    assert "仅显示最近内容" in task_js
    assert "content_chars" in task_js


def test_streaming_uses_shorter_idle_timeout(monkeypatch):
    from llm.deepseek import DeepSeekProvider, HTTPResult

    seen = {}

    def stream_post(url, payload, headers, timeout, on_line):
        seen["timeout"] = timeout
        for line in [
            'data: {"choices":[{"index":0,"delta":{"content":"ok"},'
            '"finish_reason":"stop"}]}',
            "data: [DONE]",
        ]:
            on_line(line)
        return HTTPResult(200, "")

    provider = DeepSeekProvider(
        {"timeout_seconds": 300},
        "deepseek-chat",
        api_key_override="sk-test",
        http_post_stream=stream_post,
    )
    response = provider.generate(
        messages="hi", on_stream_delta=lambda _delta: None)

    assert response.content == "ok"
    assert seen["timeout"] == 300.0
    assert provider.stream_idle_timeout == provider.DEFAULT_STREAM_IDLE_TIMEOUT == 90.0


def test_default_stream_reports_idle_timeout_after_partial_output(monkeypatch):
    from llm.base import LLMTimeoutError
    from llm.openai_compatible import default_http_post_stream

    class _StallResponse:
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def __iter__(self):
            yield (
                'data: {"choices":[{"index":0,"delta":'
                '{"reasoning_content":"partial"}}]}\n'
            ).encode("utf-8")
            raise socket.timeout("stalled")

    monkeypatch.setattr(
        "llm.openai_compatible.urllib.request.urlopen",
        lambda *_args, **_kwargs: _StallResponse(),
    )
    lines = []
    with pytest.raises(LLMTimeoutError) as excinfo:
        default_http_post_stream(
            "https://example.invalid/chat",
            {"model": "x"},
            {},
            300.0,
            lines.append,
            idle_timeout=90.0,
        )
    assert "流式输出空闲超时" in str(excinfo.value)
    assert lines
