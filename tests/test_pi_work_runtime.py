"""
PiWorkRuntime：真实目录 + Pi 事件 + 记忆桥 + Task Core 的冒烟测试。

不启动真实 Pi；用 fake PiRpcClient 检查：
    · Pi 在真实工作目录中落盘文件；
    · Pi turn / tool / usage 映射成 WorkResult / round；
    · working.md / inbox 被 AIEOS 记忆桥摄取；
    · Task Core 最终 COMPLETED。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from core.task import Task, TaskMode, TaskStatus
from core.task_store import TaskStore
from work.pi_runtime import PiWorkRuntime
from work.pi_rpc import PiRunResult
from work.project_lock import ProjectLockManager
from work.task_directory import TaskDirectoryManager


class _FakeBrain:
    provider = "deepseek"
    model = "deepseek-flash"
    settings = SimpleNamespace(
        context_window=600000,
        max_output_tokens=32768,
        supports_reasoning=True,
        thinking_levels=("off", "low", "high", "max"),
        max_tokens=2048,
    )

    def credential_for(self, _provider):
        return SimpleNamespace(material="fake-key")


class _FakeWorkspace:
    def __init__(self, root: Path) -> None:
        self.root = root / "workspace"
        self.memory_dir = root / "memory"
        self.root.mkdir(parents=True, exist_ok=True)
        self.memory_dir.mkdir(parents=True, exist_ok=True)


class _FakeWorkingMemory:
    def __init__(self):
        self.updated = None

    def render(self, _agent_id, _task_id):
        return "revision = 1\n（空）"

    def read(self, _agent_id, _task_id):
        return SimpleNamespace(revision=1)

    def update(self, _agent_id, _task_id, *, expected_revision, nodes,
               remove_nodes=None):
        self.updated = (expected_revision, nodes)
        return SimpleNamespace(
            revision=2,
            to_dict=lambda: {
                "revision": 2,
                "nodes": nodes,
            },
        )


class _FakeShortMemory:
    def __init__(self):
        self.added = None

    def render(self, _agent_id):
        return "（空）"

    def add_from_final(self, agent_id, task_id, snapshot):
        self.added = (agent_id, task_id, snapshot)


class _FakeLongMemory:
    def render_top(self, _agent_id):
        return "（空）"


class _Recorder:
    def __init__(self):
        self.calls = []
        self.PURPOSE_COGNITION = "cognition"

    def record(self, **kwargs):
        self.calls.append(kwargs)
        return "call_1"


def test_pi_work_runtime_completes_and_ingests_memory(db, monkeypatch, tmp_path):
    task = Task.create(
        task_id="T-PI-WORK", creator="agent_c",
        description="写一个 hello.txt",
        workspace_id="WS-PI", participants=["agent_c"],
        acceptance={"work_profile": "creative_product"},
        mode=TaskMode.SOLO)
    task.claim_producer("agent_c")
    store = TaskStore(db)
    store.save(task)

    workspace = _FakeWorkspace(tmp_path / "agent_c")
    working = _FakeWorkingMemory()
    short = _FakeShortMemory()
    recorder = _Recorder()
    runtime = SimpleNamespace(
        tasks=store,
        economy=SimpleNamespace(agent=lambda aid: SimpleNamespace(
            has_brain=True, brain=_FakeBrain(), workspace=workspace)),
        private_working_memory=working,
        private_short_term_memory=short,
        private_long_term_memory=_FakeLongMemory(),
        recorder=recorder,
        experiment_run_id="exp-pi",
    )

    directory = TaskDirectoryManager(tmp_path / "tasks").for_task(task.task_id)
    rounds = []

    class _FakePiClient:
        def __init__(self, **kwargs):
            self.cwd = Path(kwargs["cwd"])
            self.kwargs = kwargs

        def run(self, prompt, *, timeout_seconds, should_stop, event_sink):
            (self.cwd / "hello.txt").write_text("hello", encoding="utf-8")
            if "原型阶段" in prompt:
                (self.cwd / "PROTOTYPE.md").write_text(
                    "prototype design", encoding="utf-8")
            elif "工程阶段" in prompt:
                (self.cwd / "ENGINEERING.md").write_text(
                    "engineering verification", encoding="utf-8")
            else:
                (directory.aieos / "RESULT.md").write_text(
                    "已写出 hello.txt", encoding="utf-8")
                inbox = workspace.memory_dir / "pi" / "inbox"
                inbox.mkdir(parents=True, exist_ok=True)
                (inbox / "note.md").write_text(
                    "next time use a cat", encoding="utf-8")
            events = [
                {"type": "turn_start", "_received_at": 1.0},
                {
                    "type": "message_end",
                    "_received_at": 2.0,
                    "message": {
                        "role": "assistant",
                        "provider": "deepseek",
                        "model": "deepseek-flash",
                        "stopReason": "toolUse",
                        "content": [
                            {"type": "text", "text": "准备写文件"},
                            {"type": "thinking", "thinking": "先检查目录"},
                        ],
                        "usage": {
                            "input": 10, "output": 5,
                            "cacheRead": 0, "cacheWrite": 0,
                            "totalTokens": 15,
                        },
                    },
                },
                {
                    "type": "tool_execution_start",
                    "toolCallId": "call_1",
                    "toolName": "write",
                    "args": {"path": "hello.txt"},
                },
                {
                    "type": "tool_execution_end",
                    "toolCallId": "call_1",
                    "toolName": "write",
                    "result": "ok",
                    "isError": False,
                    "durationMs": 12,
                },
                {"type": "turn_end", "_received_at": 3.0},
                {"type": "agent_settled", "_received_at": 3.1},
            ]
            if event_sink is not None:
                for event in events:
                    event_sink(event)
                    if event.get("type") == "turn_end":
                        # 轮次完成即写入 round_sink，不等整个 run 返回。
                        assert rounds and rounds[0]["round"] == 1
            return PiRunResult(events=events, exit_code=0)

    monkeypatch.setattr(
        "work.pi_runtime.PiRpcClient", _FakePiClient, raising=True)

    runner = PiWorkRuntime(
        runtime, task,
        task_directory=directory,
        pi_cli_path="fake-pi",
        use_llm_proxy=False,
        role_prompt="ROLE-MARKER: game developer",
        round_sink=rounds.append,
    )
    result = runner.run()

    assert result.ok is True, result.error
    assert result.status == TaskStatus.COMPLETED
    assert store.get(task.task_id).status == TaskStatus.COMPLETED
    assert (directory.workdir / "hello.txt").read_text() == "hello"
    assert result.turns == 1
    assert result.tokens == 15
    assert result.actions == 1
    assert result.summary == "已写出 hello.txt"
    assert runner._phase_thinking("autonomous") == "high"
    assert runner.extra_args == ["--no-skills", "--no-context-files"]
    assert (directory.aieos / "TASK_DOC.md").exists()
    plan, resumed, reason = runner._phase_plan_for_run({
        "iteration": 1, "phase": "autonomous",
        "phase_status": "running"})
    assert plan == ["autonomous"]
    assert resumed is True
    assert reason == "task_resume"
    assert runner._phase_plan_for_run({})[0] == ["autonomous"]
    assert result.artifacts == []
    assert working.updated is not None
    assert short.added is not None
    assert recorder.calls and recorder.calls[0]["task_id"] == "T-PI-WORK"
    assert rounds and rounds[0]["round"] == 1
    assert "summary" not in rounds[0]
    assert rounds[0]["segments"][0]["segment_id"] == "seg-1"
    assert rounds[0]["segments"][0]["status"] == "done"
    assert [item["phase"] for item in rounds] == ["autonomous"]
    assert (directory.aieos / "work_state.json").exists()
    assert not (directory.aieos / "manifest.json").exists()
    assert not (directory.aieos / "snapshot.git").exists()
    state_path = directory.aieos / "work_state.json"
    state = json.loads(state_path.read_text("utf-8"))
    assert state["session_id"] == "T-PI-WORK"
    runner._write_work_state(
        "prototype", status="failed", thinking="max",
        error="Pi 超时（1800.0s）")
    state = json.loads(state_path.read_text("utf-8"))
    assert state["last_error"] == "Pi 超时（1800.0s）"
    runner._write_work_state(
        "prototype", status="completed", thinking="max")
    state = json.loads(state_path.read_text("utf-8"))
    assert state["last_error"] == ""

    models_dir = runner._write_pi_models(
        "http://127.0.0.1:9/v1", "glm-5.3-flash")
    pi_settings = json.loads(
        (models_dir / "settings.json").read_text("utf-8"))
    assert pi_settings["httpIdleTimeoutMs"] == 300_000

    runner._write_work_state("prototype", status="running", thinking="max")
    state = json.loads(state_path.read_text("utf-8"))
    assert state["status"] == "running"
    assert rounds[0]["segments"][0]["actions"][0]["action_type"] == "write"
    assert rounds[0]["segments"][0]["results"][0]["success"] is True

    from work.worker_roles import ROLES
    role_runner = PiWorkRuntime(
        runtime, task,
        task_directory=directory,
        pi_cli_path="fake-pi",
        use_llm_proxy=False,
        role=ROLES["game_developer"],
        work_mode="discussion",
        discussion_thread_id="disc_test",
    )
    role_prompt = role_runner._discussion_system_prompt()
    assert "以游戏开发者的方式工作" in role_prompt
    assert "核心玩法必须可操作" not in role_prompt
    assert "角色额外总结项" not in role_prompt
    assert "讨论模式" in role_prompt
    assert "disc_test" in role_prompt

    pi_agent_dir = runner._write_pi_models("http://127.0.0.1:1", "m")
    model_cfg = (pi_agent_dir / "models.json").read_text("utf-8")
    assert '"maxTokens": 32768' in model_cfg
    assert '"contextWindow": 600000' in model_cfg
    assert '"max": "max"' in model_cfg
    assert '"medium": null' in model_cfg
    pi_settings = json.loads(
        (pi_agent_dir / "settings.json").read_text("utf-8"))
    assert pi_settings["compaction"] == {
        "enabled": True,
        "reserveTokens": 16384,
        "keepRecentTokens": 20000,
    }

    monkeypatch.setenv(
        "AIEOS_WEB_SEARCH_CMD", "/opt/aieos/aieos_web_search.py")
    prompt = runner._minimal_system_prompt()
    assert "aieos_web_search.py search" in prompt
    assert "aieos_web_search.py fetch" in prompt


def test_pi_prompts_separate_name_and_agent_id(db, tmp_path):
    task = Task.create(
        task_id="T-PI-IDENTITY", creator="agent_c",
        description="身份提示词。",
        workspace_id="WS-PI-ID", participants=["agent_c"],
        acceptance={"brief": {
            "goal": "把格子改成正方形",
            "human_text": "格子看起来有点变形",
            "task_text": "把格子改成正方形",
            "front_notes": "建议保持竖屏；这只是建议。",
        }},
        mode=TaskMode.SOLO)
    task.claim_producer("agent_c")
    store = TaskStore(db)
    store.save(task)

    workspace = _FakeWorkspace(tmp_path / "agent_c")
    runtime = SimpleNamespace(
        resolved_config=SimpleNamespace(
            agent=lambda _aid: SimpleNamespace(name="小希")),
        tasks=store,
        economy=SimpleNamespace(agent=lambda _aid: SimpleNamespace(
            has_brain=True, brain=_FakeBrain(),
            workspace=workspace, name="小希")),
        private_working_memory=_FakeWorkingMemory(),
        private_short_term_memory=_FakeShortMemory(),
        private_long_term_memory=_FakeLongMemory(),
        recorder=_Recorder(),
        experiment_run_id="exp-identity",
    )
    directory = TaskDirectoryManager(tmp_path / "tasks").for_task(task.task_id)
    runner = PiWorkRuntime(
        runtime, task,
        task_directory=directory,
        use_llm_proxy=False,
    )

    for prompt in (
        runner._minimal_system_prompt(),
        runner._system_prompt(""),
    ):
        assert "你的名字是：小希" in prompt
        assert "你的 Agent ID 是：agent_c" in prompt
        assert "小希（agent_c）" not in prompt
        assert "Human 对 Front 的原话（不一定是需求）" in prompt
        assert "Front 给 Worker 的任务说明" in prompt
        assert "Front 的建议（非硬要求）" in prompt
        assert "格子看起来有点变形" in prompt
        assert "保持竖屏" in prompt


def test_autonomous_mode_uses_single_minimal_run(db, monkeypatch, tmp_path):
    task = Task.create(
        task_id="T-AUTONOMOUS", creator="agent_c",
        description="做一个温暖的阅读页。",
        workspace_id="WS-AUTO", participants=["agent_c"],
        acceptance={
            "work_profile": "creative_product",
            "work_mode": "autonomous",
        },
        mode=TaskMode.SOLO)
    task.claim_producer("agent_c")
    store = TaskStore(db)
    store.save(task)

    workspace = _FakeWorkspace(tmp_path / "agent_c")
    runtime = SimpleNamespace(
        tasks=store,
        economy=SimpleNamespace(agent=lambda aid: SimpleNamespace(
            has_brain=True, brain=_FakeBrain(), workspace=workspace)),
        private_working_memory=_FakeWorkingMemory(),
        private_short_term_memory=_FakeShortMemory(),
        private_long_term_memory=_FakeLongMemory(),
        recorder=_Recorder(),
        experiment_run_id="exp-auto",
    )
    directory = TaskDirectoryManager(
        tmp_path / "tasks").for_task(task.task_id)
    runner = PiWorkRuntime(
        runtime, task,
        task_directory=directory,
        pi_cli_path="fake-pi",
        use_llm_proxy=False,
        work_mode="autonomous",
    )

    assert runner._base_phase_plan() == ["autonomous"]
    plan, resumed, _ = runner._phase_plan_for_run({})
    assert plan == ["autonomous"]
    assert resumed is False
    plan, resumed, _ = runner._phase_plan_for_run({
        "phase": "autonomous", "phase_status": "running", "iteration": 1})
    assert plan == ["autonomous"]
    assert resumed is True

    assert runner._phase_prompt("autonomous", "") == task.description
    assert runner._phase_thinking("autonomous") == "high"
    system = runner._minimal_system_prompt()
    assert "原型阶段" not in system
    assert "工程阶段" not in system
    assert "QUESTION.json" not in system
    assert "TASK_DOC.md" not in system
    assert str(directory.workdir) in system
    assert "read/write/edit/bash" in system
    # 私有 workspace 的用途（正向表述，不含负向约束）
    assert "私有 workspace" in system
    assert "草稿" in system
    assert "中间产物" in system
    assert "tools/" in system
    # 结束方式：告诉它写到哪里、最后输出什么，不规定“何时算完成”
    assert "========== 结束方式 ==========" in system
    assert str(directory.aieos / "RESULT.md") in system
    assert "TASK_COMPLETE" in system
    assert "系统会优先读取这个文件作为任务总结" in system
    assert "不要" not in system
    assert "禁止" not in system
    assert "不允许" not in system
    # Work 层专注任务：不注入 Life 层的钱包 / 转账动作。
    for forbidden in ("transfer", "top_up", "AIC", "余额", "转账", "钱包"):
        assert forbidden not in system

    class _FakePiClient:
        def __init__(self, **kwargs):
            self.cwd = Path(kwargs["cwd"])

        def run(self, prompt, *, timeout_seconds, should_stop, event_sink):
            (self.cwd / "autonomous.txt").write_text("ok", encoding="utf-8")
            events = [
                {"type": "turn_start", "_received_at": 1.0},
                {
                    "type": "message_end",
                    "_received_at": 2.0,
                    "message": {
                        "role": "assistant",
                        "provider": "deepseek",
                        "model": "deepseek-flash",
                        "content": [{"type": "text", "text": "done"}],
                        "usage": {
                            "input": 1, "output": 1,
                            "cacheRead": 0, "cacheWrite": 0,
                            "totalTokens": 2,
                        },
                    },
                },
                {"type": "turn_end", "_received_at": 3.0},
                {"type": "agent_settled", "_received_at": 3.1},
            ]
            if event_sink is not None:
                for event in events:
                    event_sink(event)
            return PiRunResult(events=events, exit_code=0)

    monkeypatch.setattr(
        "work.pi_runtime.PiRpcClient", _FakePiClient, raising=True)
    result = runner.run()
    assert result.ok is True, result.error
    assert (directory.workdir / "autonomous.txt").read_text() == "ok"
    state = json.loads(
        (directory.aieos / "work_state.json").read_text("utf-8"))
    assert state["phase"] == "complete"
    assert state["history"][-1]["phase"] == "autonomous"


def test_pi_workdir_modifies_existing_project(db, monkeypatch, tmp_path):
    project = tmp_path / "existing-project"
    project.mkdir()
    (project / "app.py").write_text("value = 1\n", encoding="utf-8")
    (project / "README.md").write_text("old project\n", encoding="utf-8")

    task = Task.create(
        task_id="T-PI-PROJECT", creator="agent_c",
        description="把 app.py 的值改成 2",
        workspace_id="WS-PROJECT", participants=["agent_c"],
        acceptance={
            "workdir": str(project),
            "work_mode": "autonomous",
        },
        mode=TaskMode.SOLO)
    task.claim_producer("agent_c")
    store = TaskStore(db)
    store.save(task)

    workspace = _FakeWorkspace(tmp_path / "agent_c")
    runtime = SimpleNamespace(
        tasks=store,
        economy=SimpleNamespace(agent=lambda aid: SimpleNamespace(
            has_brain=True, brain=_FakeBrain(), workspace=workspace)),
        private_working_memory=_FakeWorkingMemory(),
        private_short_term_memory=_FakeShortMemory(),
        private_long_term_memory=_FakeLongMemory(),
        recorder=_Recorder(),
        experiment_run_id="exp-project",
    )
    directory = TaskDirectoryManager(
        tmp_path / "tasks").for_task(task.task_id, workdir=project)
    seen = []

    class _FakePiClient:
        def __init__(self, **kwargs):
            self.cwd = Path(kwargs["cwd"])
            seen.append(self.cwd)

        def run(self, prompt, *, timeout_seconds, should_stop, event_sink):
            (self.cwd / "app.py").write_text(
                "value = 2\n", encoding="utf-8")
            (self.cwd / "new_module.py").write_text(
                "added = True\n", encoding="utf-8")
            events = [
                {"type": "turn_start", "_received_at": 1.0},
                {
                    "type": "message_end", "_received_at": 2.0,
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "项目已修改"}],
                    },
                },
                {"type": "turn_end", "_received_at": 3.0},
                {"type": "agent_settled", "_received_at": 3.1},
            ]
            if event_sink is not None:
                for event in events:
                    event_sink(event)
            return PiRunResult(events=events, exit_code=0)

    monkeypatch.setattr(
        "work.pi_runtime.PiRpcClient", _FakePiClient, raising=True)
    runner = PiWorkRuntime(
        runtime, task,
        task_directory=directory,
        pi_cli_path="fake-pi",
        use_llm_proxy=False,
        work_mode="autonomous",
        phase_plan=["autonomous"],
        project_lock_manager=ProjectLockManager(tmp_path / "locks"),
    )
    result = runner.run()

    assert result.ok is True, result.error
    assert seen == [project.resolve()], "直接在用户选择的工作目录运行"
    assert (project / "app.py").read_text(encoding="utf-8") == "value = 2\n"
    assert (project / "new_module.py").exists()
    assert not (project / "TASK_DOC.md").exists()
    assert not (project / "RESULT.md").exists()
    assert (directory.aieos / "TASK_DOC.md").exists()
    assert not (directory.aieos / "manifest.json").exists()
    assert not (directory.aieos / "workspace_plan.json").exists()
    assert not (directory.aieos / "snapshot.git").exists()


def test_pi_provider_spec_uses_resolved_provider_endpoint(tmp_path):
    task = Task.create(
        task_id="T-PROVIDER-SPEC",
        creator="agent_o",
        description="provider spec",
        workspace_id="WS-PROVIDER",
        participants=["agent_o"],
        mode=TaskMode.SOLO,
    )
    directory = TaskDirectoryManager(tmp_path / "tasks").for_task(task.task_id)
    provider = SimpleNamespace(
        name="opencode",
        adapter="openai_compatible",
        base_url="https://opencode.ai/inference/go/openai/v1",
        chat_path="/chat/completions",
        request={"extra_headers": {"x-opencode-session": "ses_test"}},
    )
    resolved_agent = SimpleNamespace(provider=provider, model_id="glm-5.3")
    resolved = SimpleNamespace(
        agent=lambda _aid: resolved_agent,
        provider=lambda _name: provider,
    )
    runtime = SimpleNamespace(
        resolved_config=resolved,
        tasks=SimpleNamespace(),
        economy=SimpleNamespace(agent=lambda _aid: SimpleNamespace(
            has_brain=True, brain=_FakeBrain(),
            workspace=_FakeWorkspace(tmp_path / "agent_o"))),
        communication=None,
    )

    runner = PiWorkRuntime(
        runtime, task,
        task_directory=directory,
        use_llm_proxy=False,
    )
    spec = runner._provider_spec()

    assert spec.provider == "opencode"
    assert spec.model == "glm-5.3"
    assert spec.adapter == "openai_compatible"
    assert spec.base_url == "https://opencode.ai/inference/go/openai/v1"
    assert spec.chat_url == (
        "https://opencode.ai/inference/go/openai/v1/chat/completions")
    assert spec.request["extra_headers"]["x-opencode-session"] == "ses_test"


def test_rounds_record_upstream_error(tmp_path):
    task = Task.create(
        task_id="T-PI-ROUND-ERROR", creator="agent_c",
        description="recon error round",
        workspace_id="WS-ROUND-ERROR", participants=["agent_c"],
        mode=TaskMode.SOLO)
    task.claim_producer("agent_c")
    directory = TaskDirectoryManager(
        tmp_path / "tasks").for_task(task.task_id)
    runtime = SimpleNamespace(
        tasks=SimpleNamespace(),
        economy=SimpleNamespace(agent=lambda _aid: SimpleNamespace(
            has_brain=True, brain=_FakeBrain(),
            workspace=_FakeWorkspace(tmp_path / "agent_c"))),
        communication=None,
    )
    runner = PiWorkRuntime(
        runtime, task,
        task_directory=directory,
        use_llm_proxy=False,
    )
    events = [
        {"type": "turn_start", "_received_at": 1.0},
        {"type": "message_end", "_received_at": 2.0, "message": {
            "role": "assistant",
            "stopReason": "error",
            "errorMessage": "terminated: Body Timeout Error",
            "content": [{"type": "text", "text": "partial plan"}],
        }},
        {"type": "turn_end", "_received_at": 3.0},
    ]

    rounds = runner._rounds_from_events(events, "agent_c", phase="autonomous")

    assert rounds[0]["segments"][0]["error"] == (
        "terminated: Body Timeout Error")
    assert rounds[0]["segments"][0]["finish_reason"] == "error"


def test_last_assistant_error_surfaces_upstream_message():
    events = [
        {"type": "message_end", "message": {
            "role": "assistant", "stopReason": "toolUse", "content": []}},
        {"type": "message_end", "message": {
            "role": "assistant", "stopReason": "error",
            "errorMessage": "401: Authentication Fails"}},
    ]
    assert PiWorkRuntime._last_assistant_error(events) == (
        "401: Authentication Fails")


def test_pi_runtime_reads_unified_inbox_at_phase_start():
    from communication import CommunicationManager, LocalTransport
    from communication.recorder import CommunicationRecorder
    from storage.database import Database
    from work.comm_bridge import run_coro

    db = Database(":memory:")
    db.initialize()
    try:
        recorder = CommunicationRecorder(db=db, store_payload=True)
        manager = CommunicationManager(LocalTransport(), recorder=recorder)
        for agent_id in ("agent_a", "agent_c"):
            manager.register(
                SimpleNamespace(agent_id=agent_id, name=agent_id),
                capabilities=())
        recorder.initialize_inbox(
            "agent_c", enabled=True,
            cutover_at="2000-01-01T00:00:00+00:00")
        message = run_coro(manager.send(
            "agent_a", "agent_c", text="统一信箱消息",
            message_type="TEXT",
            payload={"kind": "agent_message"}))
        runner = PiWorkRuntime.__new__(PiWorkRuntime)
        runner.rt = SimpleNamespace(communication=manager)

        text = runner._drain_inbox("agent_c")

        assert "Agent 收件箱" in text
        assert "统一信箱消息" in text
        assert recorder.get_message(message.message_id)["processed_once"] == 1
        assert runner._drain_inbox("agent_c") == ""
    finally:
        db.close()


def test_pi_prompts_include_unified_world_and_agent_persona(db, tmp_path):
    from core.system_prompt import WORLD_PROMPT_HEADER, AGENT_PROMPT_HEADER
    from work.task_directory import TaskDirectoryManager

    task = Task.create(
        task_id="T-PI-PROMPTS", creator="agent_c",
        description="写一个讨论页面。",
        workspace_id="WS-PI-PROMPTS", participants=["agent_c"],
        acceptance={"work_mode": "discussion"},
        mode=TaskMode.SOLO)
    task.claim_producer("agent_c")
    store = TaskStore(db)
    store.save(task)

    workspace = _FakeWorkspace(tmp_path / "agent_c")
    runtime = SimpleNamespace(
        resolved_config=SimpleNamespace(
            system={"world_prompt": "WORLD-PI-CUSTOM"},
            agent=lambda _aid: SimpleNamespace(
                name="小希", system_prompt="PERSONA-PI-CUSTOM")),
        tasks=store,
        economy=SimpleNamespace(agent=lambda _aid: SimpleNamespace(
            has_brain=True, brain=_FakeBrain(),
            workspace=workspace, name="小希")),
        private_working_memory=_FakeWorkingMemory(),
        private_short_term_memory=_FakeShortMemory(),
        private_long_term_memory=_FakeLongMemory(),
        recorder=_Recorder(),
        experiment_run_id="exp-prompts",
    )
    directory = TaskDirectoryManager(
        tmp_path / "tasks").for_task(task.task_id)
    for mode in ("discussion", "autonomous"):
        runner = PiWorkRuntime(
            runtime, task,
            task_directory=directory,
            use_llm_proxy=False,
            work_mode=mode,
            discussion_thread_id="disc_prompt" if mode == "discussion" else "",
        )
        prompt = runner._minimal_system_prompt()
        assert prompt.startswith(WORLD_PROMPT_HEADER)
        assert "WORLD-PI-CUSTOM" in prompt
        assert AGENT_PROMPT_HEADER in prompt
        assert "PERSONA-PI-CUSTOM" in prompt
        # 世界提示词在最前，平台/场景规则在后，Agent 个性提示在后
        assert prompt.index("WORLD-PI-CUSTOM") < prompt.index("你的名字是")
        assert prompt.index("你的名字是") < prompt.index("PERSONA-PI-CUSTOM")
        if mode == "discussion":
            assert "讨论模式" in prompt
