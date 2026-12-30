"""BuiltinNativeRuntime：真实 workdir + 原生 Tool Loop 的最小闭环。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from core.task import Task, TaskMode, TaskStatus
from core.task_store import TaskStore
from storage.database import create_memory_database
from work.builtin_native_runtime import BuiltinNativeRuntime
from work.context_compaction import COMPACTION_SYSTEM_PROMPT
from work.native_tools import NativeToolbox
from work.project_lock import ProjectLockManager
from work.task_directory import TaskDirectoryManager
from work.work_environment import WorkEnvironment


class _ScriptAgent:
    name = "小博"
    has_brain = True

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.last_usage = {"cost_ai": 0.05}

    def generate(self, messages=None, **kwargs):
        self.calls.append({"messages": list(messages or []), **kwargs})
        return self.responses[min(
            len(self.calls) - 1, len(self.responses) - 1)]


def _response(content="", tool_calls=None, tokens=10):
    return SimpleNamespace(
        content=content,
        tool_calls=list(tool_calls or []),
        tool_calls_source="api" if tool_calls else "none",
        total_tokens=tokens,
        finish_reason="tool_calls" if tool_calls else "stop",
        reasoning="",
    )


def _tool_call(call_id, name, arguments):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments, ensure_ascii=False),
        },
    }


def _setup(tmp_path, responses):
    db = create_memory_database()
    store = TaskStore(db)
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    task = Task.create(
        task_id="task_native_1",
        creator="agent_b",
        description="在真实目录写一个文件",
        participants=["agent_b"],
        acceptance={
            "criteria": ["创建 hello.txt"],
            "workdir": str(workdir),
            "brief": {
                "goal": "写文件",
                "human_text": "写 hello.txt",
                "task_text": "写 hello.txt",
                "front_notes": "",
            },
        },
        mode=TaskMode.SOLO,
    )
    task.claim_producer("agent_b")
    store.save(task)
    agent = _ScriptAgent(responses)
    runtime = SimpleNamespace(
        tasks=store,
        economy=SimpleNamespace(agent=lambda aid: (
            agent if aid == "agent_b" else None)),
        communication=None,
        resolved_config=None,
    )
    task_directory = TaskDirectoryManager(
        tmp_path / "tasks").for_task(task.task_id, workdir=workdir)
    return runtime, task, task_directory, agent, workdir, store


def test_native_runtime_writes_real_file_and_completes_via_tool(tmp_path):
    runtime, task, task_directory, agent, workdir, store = _setup(
        tmp_path,
        [
            _response("", [_tool_call(
                "call_1", "workspace_write",
                {"path": "hello.txt", "content": "hi"})], tokens=12),
            _response("", [_tool_call(
                "call_done", "work_complete",
                {"result_ref": "hello", "summary": "写好了"})], tokens=8),
        ],
    )
    rounds = []
    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=task_directory,
        project_lock_manager=ProjectLockManager(tmp_path / "locks"),
        max_turns=4,
        max_tool_calls=4,
        round_sink=rounds.append,
    )

    result = runner.run()

    assert result.ok is True, result.error
    assert result.status == TaskStatus.COMPLETED
    assert result.turns == 2
    assert result.summary == "写好了"
    assert (workdir / "hello.txt").read_text("utf-8") == "hi"
    saved = store.get(task.task_id)
    assert saved.status == TaskStatus.COMPLETED
    assert saved.contractor == "agent_b"
    # 第一次调用带 tools；第二次调用回传了原生 tool 消息
    assert agent.calls[0]["tools"]
    names = {
        item["function"]["name"] for item in agent.calls[0]["tools"]}
    assert {"workspace_write", "workspace_read", "work_complete"} <= names
    second_messages = agent.calls[1]["messages"]
    assert second_messages[-1]["role"] == "tool"
    assert second_messages[-1]["tool_call_id"] == "call_1"
    assert "hello.txt" in second_messages[-1]["content"]
    assert len(rounds) == 2
    assert "summary" not in rounds[0]
    assert "summary" not in rounds[1]
    segment = rounds[0]["segments"][0]
    assert segment["segment_id"] == "turn-1"
    assert segment["status"] == "done"
    assert segment["actions"][0]["action_type"] == "workspace_write"
    assert segment["results"][0]["success"] is True


def test_native_runtime_auto_completes_on_final_reply(tmp_path):
    runtime, task, task_directory, agent, workdir, store = _setup(
        tmp_path,
        [
            _response("", [_tool_call(
                "call_1", "workspace_write",
                {"path": "a.txt", "content": "hello world"})]),
            _response("", [_tool_call(
                "call_2", "workspace_edit",
                {"path": "a.txt", "old_string": "world",
                 "new_string": "AIEOS"})]),
            _response("已完成，文件在 a.txt"),
        ],
    )
    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=task_directory,
        max_turns=5,
    )

    result = runner.run()

    assert result.ok is True, result.error
    assert result.status == TaskStatus.COMPLETED
    assert result.summary == "已完成，文件在 a.txt"
    assert (workdir / "a.txt").read_text("utf-8") == "hello AIEOS"
    assert store.get(task.task_id).status == TaskStatus.COMPLETED


def test_native_runtime_default_has_no_turn_cap(tmp_path):
    runtime, task, task_directory, agent, workdir, store = _setup(
        tmp_path,
        [
            *[
                _response("", [_tool_call(
                    f"call_{index}", "workspace_list", {})])
                for index in range(26)
            ],
            _response("全部完成"),
        ],
    )
    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=task_directory,
    )

    result = runner.run()

    assert result.ok is True, result.error
    assert result.turns == 27
    assert result.actions == 26
    assert result.status == TaskStatus.COMPLETED
    assert store.get(task.task_id).status == TaskStatus.COMPLETED


def test_native_runtime_timeout_is_interruption(tmp_path):
    from work.controller import _is_interruption

    runtime, task, task_directory, agent, workdir, store = _setup(
        tmp_path, [_response("done")])
    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=task_directory,
        timeout_seconds=1e-9,
    )

    result = runner.run()

    assert result.ok is False
    assert "超时" in result.error
    assert _is_interruption(result.error)
    assert result.status == TaskStatus.IN_PROGRESS
    assert agent.calls == []


def test_native_runtime_respects_cancellation_and_releases_lock(tmp_path):
    runtime, task, task_directory, _agent, _workdir, _store = _setup(
        tmp_path, [_response("done")])
    locks = ProjectLockManager(tmp_path / "locks")
    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=task_directory,
        project_lock_manager=locks,
        should_stop=lambda: True,
    )

    result = runner.run()

    assert result.ok is False
    assert result.error == "任务已被停止"
    # 锁没有被占用：能再次 acquire
    lock = locks.acquire(task_directory.workdir)
    lock.release()


def test_native_toolbox_message_send_schema_and_validation(tmp_path):
    workdir = tmp_path / "project"
    workdir.mkdir()
    env = WorkEnvironment(workdir)
    calls = []

    def send(*, to_agent, text):
        calls.append((to_agent, text))
        return {
            "ok": True,
            "message_id": "msg_1",
            "to": to_agent,
            "message_type": "TEXT",
        }

    toolbox = NativeToolbox(
        env,
        agent_id="agent_b",
        task_id="task_x",
        message_send_fn=send,
    )
    schema = next(
        item["function"] for item in toolbox.schemas()
        if item["function"]["name"] == "message_send"
    )
    props = schema["parameters"]["properties"]
    assert set(props) == {"to", "text"}
    assert schema["parameters"]["required"] == ["to", "text"]
    assert "from_agent" not in props
    assert "message_type" not in props
    assert "payload" not in props

    ok = toolbox.execute("message_send", {
        "to": "agent_c", "text": "请检查接口"})
    assert ok == {
        "ok": True,
        "message_id": "msg_1",
        "to": "agent_c",
        "message_type": "TEXT",
    }
    assert calls == [("agent_c", "请检查接口")]

    self_send = toolbox.execute("message_send", {
        "to": "agent_b", "text": "hi"})
    assert self_send["ok"] is False
    assert self_send["code"] == "self_recipient"
    missing_to = toolbox.execute("message_send", {"text": "hi"})
    assert missing_to["code"] == "missing_recipient"
    empty_text = toolbox.execute("message_send", {
        "to": "agent_c", "text": "   "})
    assert empty_text["code"] == "empty_message"
    assert len(calls) == 1

    no_comm = NativeToolbox(
        env, agent_id="agent_b", task_id="task_x")
    names = {item["function"]["name"] for item in no_comm.schemas()}
    assert "message_send" not in names


def test_native_runtime_message_send_delivers_and_receives_reply(tmp_path):
    from types import SimpleNamespace as NS

    from communication import CommunicationManager, LocalTransport
    from communication.recorder import CommunicationRecorder
    from storage.database import Database
    from work.comm_bridge import run_coro

    runtime, task, task_directory, agent, workdir, store = _setup(
        tmp_path,
        [
            _response("", [_tool_call(
                "call_msg", "message_send",
                {"to": "agent_c", "text": "请确认接口签名"})]),
            _response("已收到回复并继续"),
        ],
    )
    db = Database(":memory:")
    db.initialize()
    recorder = CommunicationRecorder(db=db, store_payload=True)
    manager = CommunicationManager(LocalTransport(), recorder=recorder)
    for aid in ("agent_b", "agent_c"):
        manager.register(NS(agent_id=aid, name=aid), capabilities=())
        recorder.initialize_inbox(
            aid, enabled=True,
            cutover_at="2000-01-01T00:00:00+00:00")
    runtime.communication = manager

    original_generate = agent.generate

    def generate(messages=None, **kwargs):
        response = original_generate(messages=messages, **kwargs)
        if len(agent.calls) == 1:
            run_coro(manager.send(
                "agent_c", "agent_b", text="接口已确认",
                message_type="TEXT",
                payload={"kind": "agent_message", "text": "接口已确认"}))
        return response

    agent.generate = generate
    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=task_directory,
        max_turns=4,
        agent_unavailable_reason_fn=(
            lambda aid: "" if aid == "agent_c"
            else f"未知 Agent：{aid}"),
    )

    result = runner.run()

    assert result.ok is True, result.error
    tool_names = {
        item["function"]["name"] for item in agent.calls[0]["tools"]}
    assert "message_send" in tool_names
    rows = recorder.conversation("conv_task_native_1_agent_b_agent_c")
    assert len(rows) == 1
    row = rows[0]
    assert row["message_type"] == "TEXT"
    assert row["from_agent"] == "agent_b"
    assert row["to_agent"] == "agent_c"
    assert row["trace_id"] == "task_native_1"
    payload = json.loads(row["payload"])
    assert payload == {
        "kind": "agent_message",
        "task_id": "task_native_1",
        "text": "请确认接口签名",
    }

    second_messages = agent.calls[1]["messages"]
    tool_results = [
        item.get("content", "") for item in second_messages
        if item.get("role") == "tool"
    ]
    assert any('"ok": true' in text and "message_id" in text
               for text in tool_results)
    injected = "\n".join(
        str(item.get("content") or "") for item in second_messages
        if item.get("role") == "user"
    )
    assert "接口已确认" in injected
    assert recorder.list_pending("agent_b") == []
    pending_to_c = recorder.list_pending("agent_c")
    assert len(pending_to_c) == 1
    assert pending_to_c[0]["message_id"] == rows[0]["message_id"]


def test_native_runtime_message_send_rejects_unavailable_recipient(tmp_path):
    from types import SimpleNamespace as NS

    from communication import CommunicationManager, LocalTransport
    from communication.recorder import CommunicationRecorder
    from storage.database import Database

    runtime, task, task_directory, agent, workdir, store = _setup(
        tmp_path,
        [
            _response("", [_tool_call(
                "call_msg", "message_send",
                {"to": "agent_f", "text": "hi"})]),
            _response("已跳过不可用收件人"),
        ],
    )
    db = Database(":memory:")
    db.initialize()
    recorder = CommunicationRecorder(db=db, store_payload=True)
    manager = CommunicationManager(LocalTransport(), recorder=recorder)
    for aid in ("agent_b", "agent_f"):
        manager.register(NS(agent_id=aid, name=aid), capabilities=())
        recorder.initialize_inbox(
            aid, enabled=True,
            cutover_at="2000-01-01T00:00:00+00:00")
    runtime.communication = manager

    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=task_directory,
        max_turns=3,
        agent_unavailable_reason_fn=(
            lambda aid: f"Agent {aid} 已停用或归档"
            if aid == "agent_f" else ""),
    )
    result = runner.run()

    assert result.ok is True, result.error
    tool_results = [
        item.get("content", "")
        for item in agent.calls[1]["messages"]
        if item.get("role") == "tool"
    ]
    assert any("agent_unavailable" in text and "已停用" in text
               for text in tool_results)
    assert recorder.conversation(
        "conv_task_native_1_agent_b_agent_f") == []


def test_native_toolbox_workspace_tools_and_path_errors(tmp_path):
    workdir = tmp_path / "project"
    workdir.mkdir()
    env = WorkEnvironment(workdir)
    complete_calls = []
    toolbox = NativeToolbox(
        env,
        agent_id="agent_b",
        task_id="task_x",
        complete_fn=lambda **kwargs: (
            complete_calls.append(kwargs) or {
                "ok": True, "status": TaskStatus.COMPLETED}),
    )

    assert toolbox.execute("workspace_write", {
        "path": "a.txt", "content": "hello"})["ok"] is True
    assert toolbox.execute("workspace_read", {
        "path": "a.txt"})["content"] == "hello"
    assert toolbox.execute("workspace_search", {
        "query": "hello"})["matches"][0]["path"] == "a.txt"
    assert toolbox.execute("workspace_list", {})["ok"] is True

    escaped = toolbox.execute("workspace_read", {"path": "../x.txt"})
    assert escaped["ok"] is False
    assert escaped["code"] == "bad_path"

    unknown = toolbox.execute("no_such_tool", {})
    assert unknown["ok"] is False
    assert unknown["code"] == "unknown_tool"

    done = toolbox.execute("work_complete", {
        "result_ref": "r1", "summary": "done"})
    assert done["ok"] is True
    assert complete_calls[0]["result_ref"] == "r1"


def test_native_toolbox_draft_tools_promote_to_real_workdir(tmp_path):
    workdir = tmp_path / "project"
    workdir.mkdir()
    env = WorkEnvironment(workdir)
    from work.drafts import TaskDraftStore

    drafts = TaskDraftStore(
        task_id="task_x", workspace_of=lambda _aid: None)
    toolbox = NativeToolbox(
        env,
        agent_id="agent_b",
        task_id="task_x",
        drafts=drafts,
    )
    names = {item["function"]["name"] for item in toolbox.schemas()}
    assert {
        "draft_write", "draft_append", "draft_read", "draft_list",
        "draft_delete", "workspace_promote_drafts",
    } <= names

    written = toolbox.execute("draft_write", {
        "content": "line1\n", "label": "note"})
    assert written["ok"] is True
    draft_id = written["draft_id"]
    assert not (workdir / "out.txt").exists()

    appended = toolbox.execute("draft_append", {
        "draft_id": draft_id, "content": "line2\n"})
    assert appended["ok"] is True
    read = toolbox.execute("draft_read", {"draft_id": draft_id})
    assert "line1" in read["content"] and "line2" in read["content"]
    assert toolbox.execute("draft_list", {})["count"] == 1

    promoted = toolbox.execute("workspace_promote_drafts", {
        "items": [{
            "draft_id": draft_id,
            "path": "out.txt",
            "write_mode": "create",
        }]})
    assert promoted["ok"] is True
    assert (workdir / "out.txt").read_text("utf-8") == "line1\nline2\n"

    escaped = toolbox.execute("workspace_promote_drafts", {
        "items": [{
            "draft_id": draft_id,
            "path": "../escape.txt",
            "write_mode": "create",
        }]})
    assert escaped["ok"] is False
    assert escaped["results"][0]["code"] == "bad_path"

    assert toolbox.execute("draft_delete", {
        "draft_id": draft_id})["ok"] is True
    assert toolbox.execute("draft_list", {})["count"] == 0


def test_native_toolbox_public_working_memory_tools(tmp_path):
    workdir = tmp_path / "project"
    workdir.mkdir()
    env = WorkEnvironment(workdir)

    class _Memory:
        def __init__(self, revision):
            self.revision = revision

        def to_dict(self):
            return {"revision": self.revision, "items": {}}

    class _Service:
        def __init__(self):
            self.calls = []

        def read(self, task_id, agent_id):
            self.calls.append(("read", task_id, agent_id))
            return _Memory(0)

        def update(self, task_id, agent_id, **kwargs):
            self.calls.append(("update", task_id, agent_id, kwargs))
            return _Memory(1)

    service = _Service()
    runtime = SimpleNamespace(public_working_memory=service)
    toolbox = NativeToolbox(
        env,
        agent_id="agent_b",
        task_id="task_x",
        runtime=runtime,
    )
    names = {item["function"]["name"] for item in toolbox.schemas()}
    assert {
        "public_working_memory_read",
        "public_working_memory_update",
    } <= names

    read = toolbox.execute("public_working_memory_read", {})
    assert read["ok"] is True
    assert read["memory"]["revision"] == 0

    updated = toolbox.execute("public_working_memory_update", {
        "expected_revision": 0,
        "content": "hello",
    })
    assert updated["ok"] is True
    assert service.calls[-1][3]["items"] == {
        "note": {"kind": "note", "value": "hello"}}
    assert service.calls[-1][3]["expected_revision"] == 0

    missing = toolbox.execute("public_working_memory_update", {
        "content": "hello",
    })
    assert missing["ok"] is False
    assert missing["code"] == "missing_expected_revision"


def test_controller_builtin_solo_task_uses_real_workdir_and_blocks_busy(
    tmp_path,
):
    from front import FrontBrief, FrontDecision, FrontIntent
    from work.controller import AIEOSController

    db = create_memory_database()
    store = TaskStore(db)
    project = tmp_path / "project"
    project.mkdir()
    runtime = SimpleNamespace(
        directory=SimpleNamespace(all=lambda: [
            SimpleNamespace(agent_id="agent_a", available=True),
            SimpleNamespace(agent_id="agent_b", available=True),
        ]),
        economy=SimpleNamespace(agent=lambda _aid: SimpleNamespace(
            has_brain=True, brain=None)),
        tasks=store,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        task_root=tmp_path / "tasks",
        settings_path=tmp_path / "ui_settings.json",
    )
    decision = FrontDecision(
        intent=FrontIntent.HANDOFF,
        brief=FrontBrief(goal="修改项目", task_text="修改项目"),
    )
    job = SimpleNamespace(
        job_id="job_builtin", workdir=str(project))
    try:
        created = controller._create_solo_task(job, "agent_b", decision)
        assert created["ok"] is True, created
        task = store.get(created["task_id"])
        assert task.acceptance["workdir"] == str(project.resolve())
        assert task.acceptance["brief"]["goal"] == "修改项目"
        assert task.acceptance["work_mode"] == "autonomous"
        assert job.workdir == str(project.resolve())

        # 同一真实工作目录的未完成任务占用中 → 拒绝新建
        controller._is_live = lambda _tid: True
        busy = controller._create_solo_task(
            SimpleNamespace(job_id="job_builtin_2",
                            workdir=str(project)),
            "agent_b", decision)
        assert busy["ok"] is False
        assert busy["code"] == "project_busy"
    finally:
        controller.close()


def test_native_toolbox_run_tool_executes_in_real_workdir(tmp_path):
    from tool_runtime import ToolLibrary, ToolRunner

    root = Path(__file__).resolve().parent.parent
    workdir = tmp_path / "project"
    workdir.mkdir()
    (workdir / "hello.py").write_text(
        "from pathlib import Path\n"
        "print(Path.cwd())\n"
        "print('hello-real-workdir')\n"
        "(Path.cwd() / 'created.txt').write_text('ok')\n",
        encoding="utf-8",
    )
    runner = ToolRunner(
        ToolLibrary.from_directory(root),
        run_root=tmp_path / "tool_runs",
    )
    env = WorkEnvironment(workdir)
    runtime = SimpleNamespace(tool_runner=runner)
    toolbox = NativeToolbox(
        env,
        agent_id="agent_b",
        task_id="task_x",
        runtime=runtime,
    )
    names = {item["function"]["name"] for item in toolbox.schemas()}
    assert {"run_tool", "tool_help"} <= names

    result = toolbox.execute("run_tool", {
        "tool": "python",
        "args": ["hello.py"],
        "source": "task",
    })
    assert result["ok"] is True, result
    assert "hello-real-workdir" in str(result.get("stdout") or "")
    assert (workdir / "created.txt").read_text("utf-8") == "ok"
    # bootstrap 文件不得写进真实工作目录
    assert not (workdir / "requirements.txt").exists()
    assert not (workdir / "package.json").exists()

    help_result = toolbox.execute("tool_help", {"tool": "python"})
    assert help_result["ok"] is True

    bad = toolbox.execute("run_tool", {
        "tool": "..",
        "args": [],
        "source": "task",
    })
    assert bad["ok"] is False


def test_builtin_runtime_uses_model_context_window_for_compaction(tmp_path):
    runtime, task, task_directory, agent, workdir, store = _setup(
        tmp_path,
        [
            _response("", [_tool_call(
                "call_1", "workspace_write",
                {"path": "a.txt", "content": "x" * 2000})], tokens=20),
            _response("", [_tool_call(
                "call_2", "workspace_write",
                {"path": "b.txt", "content": "y" * 2000})], tokens=75),
            _response("", [_tool_call(
                "call_done", "work_complete",
                {"result_ref": "done", "summary": "完成"})], tokens=10),
        ],
    )
    agent.brain = SimpleNamespace(
        settings=SimpleNamespace(context_window=100))
    summary_calls = []
    original_generate = agent.generate

    def generate(messages=None, **kwargs):
        if kwargs.get("system") == COMPACTION_SYSTEM_PROMPT:
            summary_calls.append(list(messages or []))
            return _response("压缩摘要", tokens=5)
        return original_generate(messages=messages, **kwargs)

    agent.generate = generate

    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=task_directory,
        project_lock_manager=ProjectLockManager(tmp_path / "locks"),
        compact_remaining_percent=30,
    )
    result = runner.run()

    assert result.ok is True, result.error
    assert result.status == TaskStatus.COMPLETED
    assert len(summary_calls) == 1
    assert any(
        "上下文压缩摘要" in str(item.get("content") or "")
        for item in result.events[-1].get("messages", [])
    ) or any(
        item.get("type") == "context_compaction"
        for item in result.events
    )


def test_native_runtime_streams_model_callback_and_emits_end(tmp_path):
    runtime, task, task_directory, agent, workdir, store = _setup(
        tmp_path,
        [
            _response("", [_tool_call(
                "call_1", "workspace_write",
                {"path": "hello.txt", "content": "hi"})], tokens=12),
            _response("完成了", tokens=5),
        ],
    )
    events = []
    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=task_directory,
        project_lock_manager=ProjectLockManager(tmp_path / "locks"),
        max_turns=4,
        max_tool_calls=4,
        stream_callback=events.append,
    )

    result = runner.run()

    assert result.ok is True, result.error
    kinds = [item.get("type") for item in events]
    assert kinds.count("reset") == 2
    assert kinds[-1] == "stream_end"
    assert "tool_start" in kinds
    assert "tool_done" in kinds
    assert all(
        callable(call.get("on_stream_delta"))
        for call in agent.calls
    )
    agent.brain = SimpleNamespace(
        settings=SimpleNamespace(max_output_tokens=65536, max_tokens=65536))
    assert runner._max_output_tokens("agent_b") == 65536


def test_native_runtime_flushes_completed_round_before_next_model_call(
    tmp_path,
):
    runtime, task, task_directory, agent, workdir, store = _setup(
        tmp_path,
        [
            _response("", [_tool_call(
                "call_1", "workspace_write",
                {"path": "hello.txt", "content": "hi"})], tokens=12),
            _response("", [_tool_call(
                "call_done", "work_complete",
                {"result_ref": "hello", "summary": "写好了"})], tokens=8),
        ],
    )
    rounds = []
    observed_round_counts = []
    original_generate = agent.generate

    def generate(messages=None, **kwargs):
        observed_round_counts.append(len(rounds))
        return original_generate(messages=messages, **kwargs)

    agent.generate = generate
    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=task_directory,
        project_lock_manager=ProjectLockManager(tmp_path / "locks"),
        max_turns=4,
        max_tool_calls=4,
        round_sink=rounds.append,
    )

    result = runner.run()

    assert result.ok is True, result.error
    assert observed_round_counts[0] == 0
    # 第二轮模型调用开始时，第一轮已完成并写入 round_sink。
    assert observed_round_counts[1] == 1
    assert len(rounds) == 2
