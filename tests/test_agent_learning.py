"""Agent 学习资产：目录脚手架、索引注入、任务结束反思。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

from core.task import Task, TaskMode, TaskStatus
from core.task_store import TaskStore
from core.workspace import Workspace
from learning import LearningService, ensure_learning_scaffold
from learning.scaffold import LEARNING_DIRS
from storage.database import create_memory_database
from work.builtin_native_runtime import BuiltinNativeRuntime
from work.pi_runtime import PiWorkRuntime
from work.pi_rpc import PiRunResult
from work.project_lock import ProjectLockManager
from work.task_directory import TaskDirectoryManager


def test_learning_scaffold_creates_dirs_and_templates(tmp_path):
    root = tmp_path / "agent_x" / "workspace"
    out = ensure_learning_scaffold(root, agent_id="agent_x")

    assert out["created_index"] is True
    assert out["created_readme"] is True
    for relative in LEARNING_DIRS:
        assert (root / relative).is_dir(), relative
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "agent_x" in readme
    assert "学习资产" in readme
    assert "knowledge/heuristics/" in readme
    assert "启发式规则" in readme
    assert "index.md" in readme
    index = (root / "index.md").read_text(encoding="utf-8")
    assert "学习资产索引" in index and "## 工具" in index
    assert "## 启发式规则" in index
    assert "## 原则" in index

    (root / "index.md").write_text(
        "# 我的索引\n\n- 自定义条目\n", encoding="utf-8")
    asset = root / "knowledge" / "experiences" / "e1.md"
    asset.write_text("我的经验", encoding="utf-8")

    again = ensure_learning_scaffold(root, agent_id="agent_x")
    assert again["created_index"] is False
    assert again["created_readme"] is False
    assert again["updated_readme"] is False
    assert (root / "index.md").read_text(encoding="utf-8") == (
        "# 我的索引\n\n- 自定义条目\n")
    assert asset.read_text(encoding="utf-8") == "我的经验"


def test_existing_readme_gets_learning_section_without_overwriting(tmp_path):
    root = tmp_path / "agent_old" / "workspace"
    root.mkdir(parents=True)
    old_readme = "# 私有 workspace\n\n我自己写的说明\n- 保留这一行\n"
    (root / "README.md").write_text(old_readme, encoding="utf-8")
    old_index = "# 我的旧索引\n\n- 原有资产条目\n"
    (root / "index.md").write_text(old_index, encoding="utf-8")
    asset = root / "notes" / "keep.md"
    asset.parent.mkdir(parents=True)
    asset.write_text("原有资产不能动", encoding="utf-8")

    out = ensure_learning_scaffold(root, agent_id="agent_old")
    assert out["created_readme"] is False
    assert out["updated_readme"] is True
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert readme.startswith(old_readme)
    assert "我自己写的说明" in readme
    assert "## 学习资产" in readme
    assert "knowledge/heuristics/" in readme
    assert "QuickLook 预览不能作为公式缺失的证据" in readme
    # 已有 index 与资产文件保持原样
    assert (root / "index.md").read_text(encoding="utf-8") == old_index
    assert asset.read_text(encoding="utf-8") == "原有资产不能动"
    # 再次执行不会重复追加
    again = ensure_learning_scaffold(root, agent_id="agent_old")
    assert again["updated_readme"] is False
    assert (root / "README.md").read_text(encoding="utf-8").count(
        "## 学习资产") == 1


def test_learning_service_injects_index_and_reflection_rules(tmp_path):
    agents_dir = tmp_path / "agents"
    root = agents_dir / "agent_l" / "workspace"
    service = LearningService(agents_dir=agents_dir)

    context = service.task_context("agent_l")
    assert (root / "index.md").is_file()
    assert "私有学习资产" in context
    assert "学习资产索引" in context
    assert "knowledge/heuristics/" in context
    assert "启发式规则" in context
    assert "优先怎么做" in context
    assert "QuickLook" in context

    (root / "index.md").write_text(
        "# 索引\n\n- tools/scripts/hello.py — 输出 hello\n",
        encoding="utf-8")
    context = service.task_context("agent_l")
    assert "tools/scripts/hello.py — 输出 hello" in context
    assert "不要修改 AIEOS 系统代码" in context
    other_context = service.task_context("agent_other")
    assert "tools/scripts/hello.py — 输出 hello" not in other_context

    front_context = service.task_context(
        "agent_l",
        extra_lines=("当前阶段没有执行代码的能力。",),
    )
    assert "当前阶段没有执行代码的能力。" in front_context

    prompt = service.reflection_prompt(
        "agent_l", task_id="task_l", description="写脚本",
        status="COMPLETED", summary="已完成")
    assert "任务结束反思" in prompt
    assert "没有值得保留的内容：直接结束，不要新增" in prompt
    assert "knowledge/heuristics/" in prompt
    assert "「启发式规则」分区" in prompt
    assert "反例" in prompt and "history/" in prompt
    assert "tools/scripts/hello.py — 输出 hello" in prompt


def test_new_agent_creation_creates_learning_dirs(monkeypatch, tmp_path):
    import core.paths as core_paths
    from work.settings_admin import SystemConfigAdmin

    monkeypatch.setattr(core_paths, "AGENTS_DIR", tmp_path / "agents")
    config = tmp_path / "config.yaml"
    llm = tmp_path / "llm.yaml"
    env = tmp_path / ".env"
    shutil.copy(core_paths.GLOBAL_CONFIG_FILE, config)
    shutil.copy(core_paths.GLOBAL_LLM_CONFIG_FILE, llm)
    env.write_text("DEEPSEEK_KEY_AGENT_C=existing\n", encoding="utf-8")
    admin = SystemConfigAdmin(
        config_path=config,
        llm_path=llm,
        env_path=env,
        backup_dir=tmp_path / "backups",
    )
    snap = admin.apply("agent.create", {
        "agent_id": "agent_learn_new",
        "name": "学习测试",
        "model": "deepseek_chat",
        "credential": "deepseek_key_a",
        "initial_balance": 10,
    })
    assert snap["created_agent"] == "agent_learn_new"
    root = tmp_path / "agents" / "agent_learn_new" / "workspace"
    assert (root / "index.md").is_file()
    for relative in LEARNING_DIRS:
        assert (root / relative).is_dir(), relative


class _ScriptAgent:
    name = "小博"
    has_brain = True

    def __init__(self, responses, workspace):
        self.responses = list(responses)
        self.calls = []
        self.workspace = workspace
        self.last_usage = {"cost_ai": 0.01}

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


def test_builtin_injects_index_and_reflects_to_learning_assets(tmp_path):
    db = create_memory_database()
    store = TaskStore(db)
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    task = Task.create(
        task_id="task_learn_builtin",
        creator="agent_b",
        description="写一个 hello 文件",
        participants=["agent_b"],
        acceptance={
            "criteria": ["创建 hello.txt"],
            "workdir": str(workdir),
            "brief": {"goal": "写文件", "human_text": "写 hello",
                      "task_text": "写 hello", "front_notes": ""},
        },
        mode=TaskMode.SOLO,
    )
    task.claim_producer("agent_b")
    store.save(task)

    workspace = Workspace(tmp_path / "agents" / "agent_b" / "workspace", "agent_b")
    workspace.write_text(
        "index.md", "# 索引\n\n- 经验：先写测试再实现\n")
    service = LearningService(agents_dir=tmp_path / "agents")
    agent = _ScriptAgent([
        _response("", [_tool_call(
            "call_done", "work_complete",
            {"result_ref": "hello", "summary": "写好了"})], tokens=12),
        _response("", [_tool_call(
            "call_asset", "private_write",
            {"path": "knowledge/experiences/exp1.md",
             "content": "经验：先写 hello 再验证"})], tokens=8),
        _response("", [_tool_call(
            "call_index", "private_write",
            {"path": "index.md",
             "content": "# 索引\n\n- knowledge/experiences/exp1.md — 先写再验证\n"})],
            tokens=6),
        _response("反思完成", tokens=3),
    ], workspace)
    runtime = SimpleNamespace(
        tasks=store,
        economy=SimpleNamespace(agent=lambda aid: (
            agent if aid == "agent_b" else None)),
        communication=None,
        resolved_config=None,
        learning_service=service,
    )
    task_directory = TaskDirectoryManager(
        tmp_path / "tasks").for_task(task.task_id, workdir=workdir)
    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=task_directory,
        project_lock_manager=ProjectLockManager(tmp_path / "locks"),
        max_turns=4, max_tool_calls=4,
    )

    result = runner.run()

    assert result.ok is True, result.error
    first_prompt = agent.calls[0]["messages"][0]["content"]
    assert "私有学习资产" in first_prompt
    assert "经验：先写测试再实现" in first_prompt
    assert (workspace.root / "knowledge/experiences/exp1.md").read_text(
        encoding="utf-8") == "经验：先写 hello 再验证"
    assert "exp1.md" in (workspace.root / "index.md").read_text(
        encoding="utf-8")
    learning_calls = [
        call for call in agent.calls
        if call.get("call_purpose") == "learning"]
    assert learning_calls
    assert any(
        event.get("type") == "learning_reflection"
        and event.get("ok") is True
        for event in result.events)
    assert result.tokens == 12 + 8 + 6 + 3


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
    def render(self, _agent_id, _task_id):
        return "revision = 1\n（空）"

    def read(self, _agent_id, _task_id):
        return SimpleNamespace(revision=1)

    def update(self, _agent_id, _task_id, *, expected_revision, nodes,
               remove_nodes=None):
        return SimpleNamespace(revision=2, to_dict=lambda: {"revision": 2})


class _FakeShortMemory:
    def render(self, _agent_id):
        return "（空）"

    def add_from_final(self, *args):
        return None


class _FakeLongMemory:
    def render_top(self, _agent_id):
        return "（空）"


class _Recorder:
    def __init__(self):
        self.calls = []

    def record(self, **kwargs):
        self.calls.append(kwargs)
        return "call_1"


def test_pi_injects_index_and_runs_post_task_reflection(monkeypatch, tmp_path):
    task = Task.create(
        task_id="T-PI-LEARN",
        creator="agent_c",
        description="写一个 hello.txt",
        workspace_id="WS-PI-LEARN",
        participants=["agent_c"],
        acceptance={"work_profile": "creative_product"},
        mode=TaskMode.SOLO,
    )
    task.claim_producer("agent_c")
    store = TaskStore(create_memory_database())
    store.save(task)

    workspace = _FakeWorkspace(tmp_path / "agent_c")
    ensure_learning_scaffold(workspace.root, agent_id="agent_c")
    (workspace.root / "index.md").write_text(
        "# 索引\n\n- 经验：Pi 先看现有实现\n", encoding="utf-8")
    runtime = SimpleNamespace(
        tasks=store,
        economy=SimpleNamespace(agent=lambda aid: SimpleNamespace(
            has_brain=True, brain=_FakeBrain(), workspace=workspace,
            name="小希")),
        private_working_memory=_FakeWorkingMemory(),
        private_short_term_memory=_FakeShortMemory(),
        private_long_term_memory=_FakeLongMemory(),
        recorder=_Recorder(),
        experiment_run_id="exp-pi-learn",
        learning_service=LearningService(),
    )
    directory = TaskDirectoryManager(tmp_path / "tasks").for_task(task.task_id)
    prompts = []

    class _FakePiClient:
        def __init__(self, **kwargs):
            self.cwd = Path(kwargs["cwd"])
            self.kwargs = kwargs

        def run(self, prompt, *, timeout_seconds, should_stop, event_sink):
            prompts.append(prompt)
            if "任务结束反思" in prompt:
                (workspace.root / "knowledge/experiences/pi-exp.md").write_text(
                    "经验：Pi 先读现有文件", encoding="utf-8")
                (workspace.root / "index.md").write_text(
                    "# 索引\n\n- knowledge/experiences/pi-exp.md — Pi 经验\n",
                    encoding="utf-8")
            else:
                (directory.aieos / "RESULT.md").write_text(
                    "已写出 hello.txt", encoding="utf-8")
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
                        "content": [{"type": "text", "text": "ok"}],
                        "usage": {"input": 10, "output": 5,
                                  "cacheRead": 0, "cacheWrite": 0,
                                  "totalTokens": 15},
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
        project_lock_manager=ProjectLockManager(tmp_path / "locks"),
    )

    result = runner.run()

    assert result.ok is True, result.error
    assert result.status == TaskStatus.COMPLETED
    assert len(prompts) == 2
    assert "私有学习资产" in prompts[0]
    assert "Pi 先看现有实现" in prompts[0]
    assert "任务结束反思" in prompts[1]
    assert (workspace.root / "knowledge/experiences/pi-exp.md").is_file()
    assert "pi-exp.md" in (workspace.root / "index.md").read_text(
        encoding="utf-8")
    assert any(
        event.get("type") == "learning_reflection"
        and event.get("ok") is True
        for event in result.events)
    assert result.tokens == 30


def test_front_learning_context_only_injects_on_first_step(tmp_path):
    from front.runtime import FrontAgentRuntime

    prompts = []
    responses = [
        '{"actions":[{"type":"private_write","parameters":'
        '{"path":"notes/front.md","content":"front 经验"}}]}',
        '{"intent":"direct_reply","reply":"好了"}',
    ]

    def think(prompt):
        prompts.append(prompt)
        return responses[min(len(prompts) - 1, len(responses) - 1)]

    runtime = FrontAgentRuntime(
        "agent_a", think,
        action_types=["private_write"],
        execute_actions=lambda _actions: "private_write ok",
    )
    turn = runtime.decide_turn(
        "你好",
        learning_context=(
            "========== 私有学习资产 ==========\n"
            "LEARN-FIRST-STEP-MARKER\n"
            "index.md 内容"),
    )

    assert turn.primary.reply == "好了"
    assert len(prompts) == 2
    assert "LEARN-FIRST-STEP-MARKER" in prompts[0]
    assert "LEARN-FIRST-STEP-MARKER" not in prompts[1]


def test_controller_front_learning_context_uses_index_and_no_exec_note(tmp_path):
    from work.controller import AIEOSController

    workspace = Workspace(
        tmp_path / "agents" / "agent_a" / "workspace", "agent_a")
    workspace.write_text(
        "index.md", "# 索引\n\n- knowledge/experiences/f.md — Front 经验\n")
    learning = LearningService(agents_dir=tmp_path / "agents")
    runtime = SimpleNamespace(
        directory=SimpleNamespace(all=lambda: [
            SimpleNamespace(agent_id="agent_a", available=True)]),
        economy=SimpleNamespace(agent=lambda aid: SimpleNamespace(
            has_brain=True, brain=None, workspace=workspace)),
        tasks=SimpleNamespace(list_tasks=lambda limit=50: []),
        learning_service=learning,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        task_root=tmp_path / "tasks",
        settings_path=tmp_path / "ui_settings.json",
    )
    try:
        context = controller._front_learning_context()
    finally:
        controller.close()

    assert "私有学习资产" in context
    assert "knowledge/experiences/f.md — Front 经验" in context
    assert "当前阶段没有执行代码的能力" in context
    assert "private_write" in context

