"""Phase 3：流式输出检查点持久化、断点续写与成本上限审计。"""

from __future__ import annotations

from types import SimpleNamespace

from front import FrontIntent
from front.runtime import FrontAgentRuntime
from llm.stream_checkpoint import (
    StreamCheckpoint, StreamCheckpointStore,
)
from work.controller import AIEOSController

def _runtime_for(agent_id="agent_a", agent=None):
    if agent is None:
        agent = SimpleNamespace(has_brain=True, last_response=None,
                                last_usage=None)
    agents = []
    if agent_id == "agent_a":
        agents = [SimpleNamespace(agent_id="agent_a", available=True)]
    else:
        agents = [
            SimpleNamespace(agent_id="agent_a", available=True),
            SimpleNamespace(agent_id=agent_id, available=True),
        ]
    return SimpleNamespace(
        directory=SimpleNamespace(all=lambda: agents),
        economy=SimpleNamespace(agent=lambda aid: agent),
        tasks=SimpleNamespace(list_tasks=lambda limit=50: []),
    )


def _controller(tmp_path, agent=None, agent_id="agent_a"):
    controller = AIEOSController(
        _runtime_for(agent_id=agent_id, agent=agent),
        front_agent=agent_id,
        task_root=tmp_path / "tasks",
        settings_path=tmp_path / "ui_settings.json",
    )
    return controller


def test_stream_checkpoint_store_persists_lookup_and_interrupt_recovery(
    tmp_path,
):
    directory = tmp_path / "checkpoints"
    store = StreamCheckpointStore(directory)
    checkpoint = store.get_or_create(
        "front:job_1",
        stream_id="front:job_1",
        kind="front",
        metadata={"human_text": "你好"},
    )
    checkpoint.content = "半截输出"
    checkpoint.reasoning = "思考"
    checkpoint.call_id = "call_1"
    checkpoint.call_ids = ["call_1"]
    checkpoint.prompt = "完整 prompt 原文"
    checkpoint.status = "active"
    store.save(checkpoint)

    fresh = StreamCheckpointStore(directory)
    by_call = fresh.find_by_call_id("call_1")
    assert by_call is not None
    assert by_call.content == "半截输出"
    assert "prompt" not in by_call.public_dict()

    changed = fresh.mark_stale_interrupted()
    assert len(changed) == 1
    interrupted = fresh.load("front:job_1")
    assert interrupted.status == "interrupted"
    assert interrupted.resumable is True
    assert fresh.find_by_call_id("call_1").status == "interrupted"

    assert fresh.delete("front:job_1") is True
    assert fresh.load("front:job_1") is None


def test_stream_checkpoint_prune_keeps_resumable_and_recent_completed(
    tmp_path,
):
    store = StreamCheckpointStore(tmp_path / "checkpoints")
    for index in range(3):
        item = StreamCheckpoint(
            checkpoint_id=f"done_{index}", status="completed",
            resumable=False, updated_at=f"2026-12-30T00:00:0{index}Z")
        store.save(item)
    resumable = StreamCheckpoint(
        checkpoint_id="resumable_1", status="interrupted",
        resumable=True, content="partial",
        updated_at="2026-12-30T00:00:00Z")
    store.save(resumable)

    removed = store.prune(keep_completed=1)
    assert removed == 2
    remaining = {
        item.checkpoint_id for item in store.list_checkpoints()
    }
    assert remaining == {"done_2", "resumable_1"}


def test_front_network_interruption_resumes_from_persisted_partial(
    tmp_path,
):
    class _FlakyFrontAgent:
        has_brain = True
        last_usage = {"cost_ai": 0.1}

        def __init__(self):
            self.calls = []
            self.last_response = None

        def think(self, prompt, **kwargs):
            self.calls.append((prompt, kwargs))
            callback = kwargs.get("on_stream_delta")
            if len(self.calls) == 1:
                if callable(callback):
                    callback({
                        "type": "reasoning_delta",
                        "text": "先想",
                        "call_id": "call_front_1",
                    })
                    callback({
                        "type": "content_delta",
                        "text": '{"intent":"direct_reply","reply":"你',
                        "call_id": "call_front_1",
                    })
                self.last_response = SimpleNamespace(
                    finish_reason="length", output_tokens=10)
                raise RuntimeError("connection reset")
            if callable(callback):
                callback({
                    "type": "content_delta",
                    "text": '好"}',
                    "call_id": "call_front_2",
                })
            self.last_response = SimpleNamespace(
                finish_reason="stop", output_tokens=3)
            return '好"}'

    agent = _FlakyFrontAgent()
    controller = _controller(tmp_path, agent=agent)
    try:
        controller._front_stream_start("job_flaky", human_text="你好")
        front = controller._front_runtime(
            checkpoint_id=controller._front_checkpoint_id("job_flaky"))
        decision = front.decide("你好")

        assert decision.intent == FrontIntent.DIRECT_REPLY
        assert decision.reply == "你好"
        assert front.last_continuations == 1
        assert front.last_truncated is False
        # 第二次调用把半截 assistant 内容作为续写上下文回喂。
        assert len(agent.calls) == 2
        continuation_messages = agent.calls[1][0]
        assert isinstance(continuation_messages, list)
        assert any(
            item.get("role") == "assistant"
            and "你" in (item.get("content") or "")
            for item in continuation_messages
        )
        checkpoint = controller.stream_checkpoint_for_call("call_front_1")
        assert checkpoint is not None
        assert checkpoint["continuation"] == 1
        assert checkpoint["overrun_reason"] == ""
        assert checkpoint["max_continuation_cost_ai"] > 0
        assert '{"intent":"direct_reply","reply":"你好"}' in (
            checkpoint["content"])
        assert "prompt" not in checkpoint
        controller._front_stream_stop("job_flaky", completed=True)
        final = controller.stream_checkpoints.find_by_call_id(
            "call_front_1")
        assert final.status == "completed"
        assert final.resumable is False
    finally:
        controller.close()


def test_front_process_restart_resumes_interrupted_checkpoint(tmp_path):
    controller1 = _controller(tmp_path)
    try:
        controller1._front_stream_start("job_old", human_text="你好")
        controller1._front_stream_delta({
            "type": "reset",
            "prompt": "系统提示\n用户：你好",
            "max_continuations": 40,
            "max_continuation_tokens": 1024,
            "max_continuation_cost_ai": 5.0,
        })
        controller1._front_stream_delta({
            "type": "reasoning_delta", "text": "想"})
        controller1._front_stream_delta({
            "type": "content_delta",
            "text": '{"intent":"direct_reply","reply":"' + "半" * 300,
            "call_id": "call_old",
        })
        # 模拟进程被终止：不调用 _front_stream_stop。
    finally:
        controller1.close()

    controller2 = _controller(tmp_path)
    try:
        stale = controller2.stream_checkpoints.load("front:job_old")
        assert stale.status == "interrupted"
        assert stale.resumable is True

        job = SimpleNamespace(job_id="job_new", human_text="你好")
        resumed = controller2._consumable_front_checkpoint(job)
        assert resumed is not None
        assert resumed["content"].endswith("半")
        assert resumed["reasoning"] == "想"
        assert resumed["prompt"].startswith("系统提示")

        # 已消费的检查点不会再次被同文本任务重放。
        assert controller2._consumable_front_checkpoint(job) is None
        old = controller2.stream_checkpoints.load("front:job_old")
        assert old.status == "resumed"
        assert old.resumable is False
    finally:
        controller2.close()


def test_front_resume_checkpoint_seeds_continuation(tmp_path):
    seen_messages = []

    def think(messages):
        seen_messages.append(messages)
        state["response"] = SimpleNamespace(
            finish_reason="stop", output_tokens=2)
        return '好"}'

    state = {"response": None}
    store = StreamCheckpointStore(tmp_path / "checkpoints")
    checkpoint = store.get_or_create("front:resume", kind="front")
    checkpoint.prompt = "原始 prompt"
    checkpoint.content = '{"intent":"direct_reply","reply":"你'
    checkpoint.continuation = 1
    checkpoint.continuation_tokens = 10
    checkpoint.continuation_cost_ai = 0.2
    store.save(checkpoint)

    runtime = FrontAgentRuntime(
        "front", lambda _p: "",
        think_messages=think,
        last_response_fn=lambda: state["response"],
        checkpoint_store=store,
        checkpoint_id="front:resume",
        resume_checkpoint=checkpoint.to_dict(),
    )
    raw = runtime._think_with_retry("新 prompt")
    assert raw == '{"intent":"direct_reply","reply":"你好"}'
    assert runtime.last_continuations == 2
    assert len(seen_messages) == 1
    assert seen_messages[0][1]["content"].endswith("你")
    updated = store.load("front:resume")
    assert updated.content == raw
    assert updated.continuation == 2
    assert updated.total_cost_ai >= 0.2


def test_front_cost_cap_stops_continuation_with_audit_reason(tmp_path):
    calls = []
    state = {"response": None}

    def think(_prompt):
        calls.append(1)
        state["response"] = SimpleNamespace(
            finish_reason="length", output_tokens=10)
        return chr(ord("a") + len(calls) - 1)

    store = StreamCheckpointStore(tmp_path / "checkpoints")
    store.get_or_create("front:cost", kind="front")
    runtime = FrontAgentRuntime(
        "front", think,
        last_response_fn=lambda: state["response"],
        last_usage_fn=lambda: {"cost_ai": 0.1},
        checkpoint_store=store,
        checkpoint_id="front:cost",
        max_continuations=10,
        max_continuation_tokens=10000,
        max_continuation_cost_ai=0.25,
    )
    raw = runtime._think_with_retry("p")
    assert raw == "abcd"
    assert len(calls) == 4
    assert runtime.last_continuations == 3
    assert runtime.last_continuation_cost_ai >= 0.25
    assert runtime.last_overrun_reason == "cost_cap"
    assert runtime.last_truncated is True
    checkpoint = store.load("front:cost")
    assert checkpoint.overrun_reason == "cost_cap"
    assert checkpoint.max_continuation_cost_ai == 0.25
    assert checkpoint.truncated is True


def test_tool_loop_network_interruption_resumes_partial_content():
    from work.tool_loop import (
        TRUNCATED_TEXT_CONTINUE_PROMPT, run_tool_loop,
    )

    class _FlakyAgent:
        name = "小博"
        has_brain = True
        last_usage = {"cost_ai": 0.05}

        def __init__(self):
            self.calls = []

        def generate(self, messages=None, **kwargs):
            self.calls.append({"messages": list(messages or []), **kwargs})
            callback = kwargs.get("on_stream_delta")
            if len(self.calls) == 1:
                if callable(callback):
                    callback({"type": "reasoning_delta", "text": "先想"})
                    callback({"type": "content_delta", "text": "hello "})
                raise ConnectionError("stream reset")
            return SimpleNamespace(
                content="world", tool_calls=[],
                tool_calls_source="none", total_tokens=10,
                output_tokens=5, finish_reason="stop", reasoning="",
            )

    agent = _FlakyAgent()
    events = []
    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "说点什么"}],
        execute_tool=lambda name, args: {"ok": True},
        max_turns=4,
        stream_callback=events.append,
    )

    assert result.stop_reason == "final"
    assert result.final_text == "hello world"
    assert len(agent.calls) == 2
    second_messages = agent.calls[1]["messages"]
    assert any(
        item.get("role") == "assistant" and item.get("content") == "hello "
        for item in second_messages
    )
    assert second_messages[-1] == {
        "role": "user", "content": TRUNCATED_TEXT_CONTINUE_PROMPT}
    assert any(
        item.get("type") == "stream_interrupted"
        and item.get("retry") == 1
        for item in events
    )


def test_tool_loop_exception_without_partial_still_errors():
    from work.tool_loop import run_tool_loop

    class _BrokenAgent:
        name = "小博"
        has_brain = True
        last_usage = None

        def __init__(self):
            self.calls = []

        def generate(self, messages=None, **kwargs):
            self.calls.append(1)
            raise ConnectionError("no bytes")

    agent = _BrokenAgent()
    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "x"}],
        execute_tool=lambda name, args: {"ok": True},
    )
    assert result.stop_reason == "error"
    assert "ConnectionError: no bytes" in result.error
    assert len(agent.calls) == 1


def test_tool_loop_cost_cap_stops_continuation_with_audit():
    from work.tool_loop import run_tool_loop

    class _Agent:
        name = "小博"
        has_brain = True
        last_usage = {"cost_ai": 0.1}

        def __init__(self):
            self.calls = []

        def generate(self, messages=None, **kwargs):
            self.calls.append(1)
            return SimpleNamespace(
                content="x", tool_calls=[],
                tool_calls_source="none", total_tokens=5,
                output_tokens=10, finish_reason="length", reasoning="",
            )

    agent = _Agent()
    result = run_tool_loop(
        agent=agent,
        messages=[{"role": "user", "content": "x"}],
        execute_tool=lambda name, args: {"ok": True},
        max_turns=20,
        max_output_tokens=1000,
        max_continuation_cost_ai=0.15,
    )
    assert result.stop_reason == "truncated"
    assert result.overrun_reason == "cost_cap"
    assert result.continuation_cost_ai >= 0.15
    assert result.max_continuation_cost_ai == 0.15
    assert len(agent.calls) == 3


def test_controller_agent_stream_persists_checkpoint_by_call_id(tmp_path):
    controller = _controller(tmp_path)
    try:
        callback = controller._task_stream_callback("task_9", "agent_b")
        callback({"type": "reset"})
        callback({
            "type": "content_delta", "text": "输出",
            "call_id": "call_agent_9",
        })
        callback({
            "type": "generation_result",
            "truncated": True,
            "finish_reason": "length",
            "overrun_reason": "token_budget",
            "continuation": 2,
            "continuation_tokens": 50,
            "continuation_cost_ai": 0.2,
            "total_cost_ai": 0.3,
            "max_continuations": 40,
            "max_continuation_tokens": 1000,
            "max_continuation_cost_ai": 5.0,
        })
        checkpoint = controller.stream_checkpoint_for_call("call_agent_9")
        assert checkpoint is not None
        assert checkpoint["content"] == "输出"
        assert checkpoint["kind"] == "work"
        assert checkpoint["task_id"] == "task_9"
        assert checkpoint["continuation"] == 2
        assert checkpoint["continuation_tokens"] == 50
        assert checkpoint["continuation_cost_ai"] == 0.2
        assert checkpoint["max_continuation_tokens"] == 1000
        assert checkpoint["overrun_reason"] == "token_budget"

        state = controller.state()
        assert "stream_checkpoints" in state
        assert all(
            "prompt" not in item
            for item in state["stream_checkpoints"]
        )

        callback({"type": "stream_end"})
        assert controller.agent_streams_snapshot() == []
        fresh = StreamCheckpointStore(controller.stream_checkpoints.directory)
        persisted = fresh.find_by_call_id("call_agent_9")
        assert persisted is not None
        assert persisted.status == "completed"
        assert persisted.resumable is False
        assert persisted.content == "输出"
    finally:
        controller.close()


def test_live_stream_rolling_window_keeps_updating_after_cap(tmp_path):
    from work.controller import AIEOSController, FRONT_STREAM_TEXT_LIMIT

    controller = _controller(tmp_path)
    try:
        controller._front_stream_start("job_roll")
        first = "a" * FRONT_STREAM_TEXT_LIMIT
        controller._front_stream_delta({
            "type": "content_delta", "text": first})
        controller._front_stream_delta({
            "type": "content_delta", "text": "TAIL"})
        snapshot = controller.front_stream_snapshot()
        assert snapshot["content"].endswith("TAIL")
        assert len(snapshot["content"]) == FRONT_STREAM_TEXT_LIMIT
        assert snapshot["content_chars"] == FRONT_STREAM_TEXT_LIMIT + 4
        assert snapshot["content_truncated"] is True

        controller._front_stream_delta({
            "type": "content_delta", "text": "MORE"})
        snapshot = controller.front_stream_snapshot()
        assert snapshot["content"].endswith("MORE")
        assert snapshot["content_chars"] == FRONT_STREAM_TEXT_LIMIT + 8
        checkpoint = controller.stream_checkpoints.load("front:job_roll")
        assert checkpoint.content == first + "TAIL" + "MORE"

        callback = controller._task_stream_callback("task_roll", "agent_b")
        callback({"type": "reset"})
        callback({
            "type": "content_delta",
            "text": "b" * FRONT_STREAM_TEXT_LIMIT,
            "call_id": "call_roll",
        })
        callback({
            "type": "content_delta", "text": "NEW",
            "call_id": "call_roll",
        })
        item = controller.agent_streams_snapshot()[0]
        assert item["content"].endswith("NEW")
        assert len(item["content"]) == FRONT_STREAM_TEXT_LIMIT
        assert item["content_chars"] == FRONT_STREAM_TEXT_LIMIT + 3
        assert item["content_truncated"] is True
    finally:
        controller.close()


def test_controller_record_round_bumps_event_snapshot_revision(tmp_path):
    from ui.rounds import TaskRoundLog
    from ui.server import _sse_change

    controller = _controller(tmp_path)
    controller.round_log = TaskRoundLog(tmp_path / "rounds")
    try:
        before = controller.event_snapshot()
        controller._record_round("task_round_live", {"round": 1})
        after = controller.event_snapshot()
        assert after["round_revisions"]["task_round_live"] == 1
        assert _sse_change(before, after) is not None
        controller._record_round("task_round_live", {"round": 2})
        again = controller.event_snapshot()
        assert again["round_revisions"]["task_round_live"] == 2
        assert _sse_change(after, again) is not None
    finally:
        controller.close()


def test_tool_loop_emits_round_complete_after_each_turn():
    from work.tool_loop import run_tool_loop

    class _Agent:
        name = "小博"
        has_brain = True
        last_usage = {"cost_ai": 0.01}

        def __init__(self):
            self.calls = 0

        def generate(self, messages=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return SimpleNamespace(
                    content="先写文件",
                    tool_calls=[{
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "workspace_write",
                            "arguments": '{"path":"a.txt","content":"hi"}',
                        },
                    }],
                    tool_calls_source="api",
                    total_tokens=10,
                    output_tokens=4,
                    finish_reason="tool_calls",
                    reasoning="",
                )
            return SimpleNamespace(
                content="完成", tool_calls=[],
                tool_calls_source="none", total_tokens=8,
                output_tokens=2, finish_reason="stop", reasoning="",
            )

    result = run_tool_loop(
        agent=_Agent(),
        messages=[{"role": "user", "content": "写文件"}],
        tools=[{"type": "function", "function": {
            "name": "workspace_write"}}],
        execute_tool=lambda name, args: {"ok": True},
        max_turns=4,
        max_tool_calls=4,
    )
    kinds = [item.get("type") for item in result.events]
    assert kinds == [
        "model", "tool", "round_complete",
        "model", "round_complete",
    ]
