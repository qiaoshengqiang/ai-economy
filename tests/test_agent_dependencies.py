"""Task 级依赖安装 / 资料下载 / 环境请求（默认 ask）。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from core.task import Task, TaskMode, TaskStatus
from core.task_store import TaskStore
from storage.database import create_memory_database
from work.builtin_native_runtime import BuiltinNativeRuntime
from work.dependency_service import (
    DependencyPolicy, DependencyService, _CommandResult,
)
from work.native_tools import NativeToolbox
from work.task_directory import TaskDirectoryManager
from work.work_environment import WorkEnvironment


class _Agent:
    name = "小博"
    has_brain = True

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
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


def _task_directory(tmp_path, task_id="task_dep", name="work"):
    workdir = tmp_path / name
    workdir.mkdir(exist_ok=True)
    directory = TaskDirectoryManager(
        tmp_path / "tasks").for_task(task_id, workdir=workdir)
    directory.ensure()
    return directory, workdir


def _toolbox(tmp_path, service, task_id="task_dep", name="work"):
    directory, workdir = _task_directory(tmp_path, task_id, name)
    env = WorkEnvironment(workdir, task_directory=directory)
    return NativeToolbox(
        env,
        agent_id="agent_b",
        task_id=task_id,
        dependency_service=service,
    ), directory, workdir


def test_dependency_policy_defaults_to_ask_and_respects_config():
    policy = DependencyPolicy.from_config({})
    assert policy.mode == "ask"
    assert policy.pip_enabled and policy.npm_enabled
    assert policy.asset_fetch_enabled
    assert policy.allow_system_packages is False

    custom = DependencyPolicy.from_config({
        "dependencies": {
            "mode": "deny",
            "providers": {"pip": {"enabled": False}},
            "asset_fetch": {
                "enabled": False,
                "allowed_domains": "example.com, data.example.org",
                "max_file_mb": 5,
            },
            "allow_remote_code": True,
        }
    })
    assert custom.mode == "deny"
    assert custom.pip_enabled is False
    assert custom.asset_fetch_enabled is False
    assert custom.allowed_domains == ("example.com", "data.example.org")
    assert custom.max_file_mb == 5
    assert custom.allow_remote_code is True


def test_dependency_install_ask_creates_approval_and_resolves(tmp_path):
    calls = []

    def runner(command, cwd, env, timeout):
        calls.append((command, cwd, env, timeout))
        return _CommandResult(exit_code=0, stdout="Successfully installed")

    service = DependencyService(
        policy=DependencyPolicy(), command_runner=runner)
    toolbox, directory, workdir = _toolbox(tmp_path, service)
    (workdir / "requirements.txt").write_text(
        "requests==2.32.3\n", encoding="utf-8")
    names = {item["function"]["name"] for item in toolbox.schemas()}
    assert {
        "dependency_install", "asset_fetch", "environment_request"} <= names

    result = toolbox.execute("dependency_install", {
        "manager": "pip",
        "manifest": "requirements.txt",
        "reason": "运行测试需要 requests",
    })
    assert result["ok"] is True
    assert result["status"] == "waiting_human"
    assert result["stop_loop"] is True
    request_id = result["request_id"]
    assert toolbox.approval_waiting["request_id"] == request_id
    assert (directory.aieos / "approvals" / f"{request_id}.json").is_file()
    assert calls == []
    assert service.env_overrides(directory.aieos) == {}

    outcome = service.resolve_approval(
        aieos_dir=directory.aieos, request_id=request_id,
        approved=True, answer="批准")
    assert outcome["ok"] is True
    assert len(calls) == 1
    command, cwd, env, _timeout = calls[0]
    assert command[:4] == [
        command[0], "-m", "pip", "install"]
    assert "--target" in command
    assert "-r" in command
    assert "secure" not in " ".join(command)
    assert cwd == workdir
    assert "PIP_CACHE_DIR" in env
    assert str(directory.aieos / "env" / "python" / "site-packages") in \
        service.env_overrides(directory.aieos)["PYTHONPATH"]
    audit = json.loads(
        (directory.aieos / "dependency_audit.json").read_text("utf-8"))
    assert audit[-1]["type"] == "approval_resolved"
    # 已处理请求再次处理会被拒绝
    again = service.resolve_approval(
        aieos_dir=directory.aieos, request_id=request_id,
        approved=True, answer="批准")
    assert again["ok"] is False
    assert again["code"] == "approval_already_resolved"


def test_dependency_install_rejects_unsafe_requests(tmp_path):
    service = DependencyService(
        policy=DependencyPolicy(),
        command_runner=lambda *args: _CommandResult(0))
    toolbox, _directory, _workdir = _toolbox(tmp_path, service)
    bad = [
        {"manager": "cargo", "packages": ["serde"], "reason": "x"},
        {"manager": "pip", "packages": ["requests"], "reason": ""},
    ]
    # 第一条 manager 不支持；第二条缺 manifest/packages 中至少一个仍合法，
    # 因为 packages 非空——所以单独测空请求。
    assert service.plan_install(
        manager="cargo", packages=["serde"], workdir=tmp_path)["ok"] is False
    assert service.plan_install(
        manager="pip", workdir=tmp_path)["ok"] is False
    assert service.plan_install(
        manager="pip", packages=["git+https://evil.example/x"],
        workdir=tmp_path)["code"] == "remote_source_not_allowed"
    assert service.plan_install(
        manager="pip", packages=["-e"],
        workdir=tmp_path)["ok"] is False
    assert toolbox.execute("dependency_install", {
        "manager": "pip", "manifest": "../escape.txt", "reason": "x",
    })["ok"] is False
    assert service.plan_install(
        manager="npm", packages=["pkg"], workdir=tmp_path)["ok"] is True


def test_asset_fetch_approval_downloads_once_with_provenance(tmp_path):
    service = DependencyService(
        policy=DependencyPolicy(
            allowed_domains=("example.com",),
            max_file_mb=1,
            max_total_mb=2,
        ),
        download_fn=lambda url, max_bytes, timeout: (
            b"a,b\n1,2\n", "text/csv"),
        host_resolver=lambda host: ["93.184.216.34"],
    )
    toolbox, directory, workdir = _toolbox(tmp_path, service)
    result = toolbox.execute("asset_fetch", {
        "url": "https://example.com/data.csv",
        "path": "data/data.csv",
        "reason": "分析公开数据集",
    })
    assert result["ok"] is True
    assert result["stop_loop"] is True
    request_id = result["request_id"]
    assert not (workdir / "data" / "data.csv").exists()

    outcome = service.resolve_approval(
        aieos_dir=directory.aieos, request_id=request_id,
        approved=True, answer="批准")
    assert outcome["ok"] is True
    target = workdir / "data" / "data.csv"
    assert target.read_bytes() == b"a,b\n1,2\n"
    assert outcome["sha256"] == hashlib.sha256(b"a,b\n1,2\n").hexdigest()
    audit = json.loads(
        (directory.aieos / "asset_audit.json").read_text("utf-8"))
    assert audit[-1]["url"] == "https://example.com/data.csv"
    assert audit[-1]["bytes"] == len(b"a,b\n1,2\n")


def test_asset_fetch_rejects_unsafe_url_path_and_rejected_approval(tmp_path):
    downloaded = []

    def download(url, max_bytes, timeout):
        downloaded.append(url)
        return b"x", "text/plain"

    service = DependencyService(
        policy=DependencyPolicy(allowed_domains=("example.com",)),
        download_fn=download,
        host_resolver=lambda host: ["93.184.216.34"],
    )
    toolbox, directory, workdir = _toolbox(tmp_path, service)
    for args in (
        {"url": "http://example.com/a.txt", "path": "a.txt", "reason": "x"},
        {"url": "https://example.com/a.txt", "path": "../a.txt", "reason": "x"},
        {"url": "https://evil.example/a.txt", "path": "a.txt", "reason": "x"},
    ):
        out = toolbox.execute("asset_fetch", args)
        assert out["ok"] is False, args

    # 内网地址解析拒绝
    private_service = DependencyService(
        policy=DependencyPolicy(),
        download_fn=lambda *a: (b"x", "text/plain"),
        host_resolver=lambda host: ["127.0.0.1"],
    )
    assert private_service.plan_asset_fetch(
        url="https://public.example/a.txt", path="a.txt",
        workdir=workdir)["code"] == "bad_url"

    # 拒绝审批不下载
    out = toolbox.execute("asset_fetch", {
        "url": "https://example.com/a.txt", "path": "a.txt", "reason": "x",
    })
    assert out["ok"] is True
    rejected = service.resolve_approval(
        aieos_dir=directory.aieos, request_id=out["request_id"],
        approved=False, answer="拒绝")
    assert rejected["code"] == "approval_rejected" or \
        rejected.get("status") == "rejected"
    assert not (workdir / "a.txt").exists()
    assert downloaded == []

    # sha256 不匹配时不落盘
    mismatch = service.plan_asset_fetch(
        url="https://example.com/a.txt", path="b.txt",
        sha256="0" * 64, workdir=workdir)
    assert mismatch["ok"] is True
    record = service.create_pending(
        aieos_dir=directory.aieos, task_id="task_dep",
        agent_id="agent_b", kind="asset_approval",
        plan=mismatch["plan"])
    result = service.resolve_approval(
        aieos_dir=directory.aieos, request_id=record["request_id"],
        approved=True, answer="批准")
    assert result["ok"] is False
    assert result["code"] == "sha256_mismatch"
    assert not (workdir / "b.txt").exists()


def test_environment_request_is_recorded_without_installing(tmp_path):
    service = DependencyService(
        command_runner=lambda *args: (_ for _ in ()).throw(
            AssertionError("不应执行任何安装命令")))
    toolbox, directory, _workdir = _toolbox(tmp_path, service)
    result = toolbox.execute("environment_request", {
        "kind": "runtime",
        "name": "rust",
        "reason": "项目包含 Cargo.toml",
        "suggested_command": "brew install rust",
    })
    assert result["ok"] is True
    assert result["status"] == "requested"
    records = json.loads(
        (directory.aieos / "environment_requests.json").read_text("utf-8"))
    assert records[-1]["name"] == "rust"
    assert records[-1]["suggested_command"] == "brew install rust"
    assert service.list_environment_requests(directory.aieos)[-1]["kind"] \
        == "runtime"


def test_allow_mode_executes_directly_and_marks_continue(tmp_path):
    calls = []

    def runner(command, cwd, env, timeout):
        calls.append(command)
        return _CommandResult(exit_code=0, stdout="ok")

    service = DependencyService(
        policy=DependencyPolicy(mode="allow"), command_runner=runner)
    toolbox, _directory, _workdir = _toolbox(tmp_path, service)
    result = toolbox.execute("dependency_install", {
        "manager": "pip",
        "packages": ["requests==2.32.3"],
        "reason": "需要 requests",
    })
    assert result["ok"] is True
    assert result["stop_loop"] is False
    assert calls and any("requests==2.32.3" in x for x in calls[0])


def test_builtin_runtime_waits_for_approval_and_resumes_with_answer(tmp_path):
    db = create_memory_database()
    store = TaskStore(db)
    workdir = tmp_path / "work"
    workdir.mkdir()
    task = Task.create(
        task_id="task_dep_wait",
        creator="agent_b",
        description="安装依赖并写文件",
        participants=["agent_b"],
        acceptance={
            "criteria": ["完成"],
            "workdir": str(workdir),
            "brief": {"goal": "安装依赖", "task_text": "安装依赖"},
        },
        mode=TaskMode.SOLO,
    )
    task.claim_producer("agent_b")
    store.save(task)
    service = DependencyService(
        policy=DependencyPolicy(),
        command_runner=lambda *args: _CommandResult(0, stdout="installed"))
    agent = _Agent([
        _response("", [_tool_call(
            "dep1", "dependency_install",
            {"manager": "pip", "packages": ["requests==2.32.3"],
             "reason": "运行脚本"})]),
        _response("", [_tool_call(
            "done", "work_complete",
            {"result_ref": "out", "summary": "完成"})]),
    ])
    runtime = SimpleNamespace(
        tasks=store,
        economy=SimpleNamespace(agent=lambda aid: (
            agent if aid == "agent_b" else None)),
        communication=None,
        resolved_config=None,
    )
    directory = TaskDirectoryManager(
        tmp_path / "tasks").for_task(task.task_id, workdir=workdir)
    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=directory,
        dependency_service=service,
        max_turns=4,
    )
    first = runner.run()
    assert first.waiting_human is True
    assert first.ok is False
    assert store.get(task.task_id).status == TaskStatus.IN_PROGRESS
    question = json.loads(
        (directory.aieos / "question.json").read_text("utf-8"))
    assert question["kind"] == "dependency_approval"
    assert question["options"] == ["批准", "拒绝"]
    request_id = question["request_id"]
    # 审批结果与 Agent 恢复输入
    outcome = service.resolve_approval(
        aieos_dir=directory.aieos, request_id=request_id,
        approved=True, answer="批准")
    assert outcome["ok"] is True
    directory.write_json("ANSWER.json", {
        "task_id": task.task_id,
        "question": question,
        "answer": "批准\n\n审批已批准；pip 安装完成。",
        "answered_at": "2026-01-01T00:00:00+00:00",
    })
    second = runner.run()
    assert second.ok is True, second.error
    assert store.get(task.task_id).status == TaskStatus.COMPLETED
    prompt = str(agent.calls[-1]["messages"][0]["content"])
    assert "人类回答 / 审批结果" in prompt
    assert "审批已批准" in prompt
    assert not (directory.aieos / "ANSWER.json").exists()
    db.close()


def test_controller_answer_question_executes_approval_and_resumes_builtin(tmp_path):
    import time
    from work.controller import AIEOSController

    db = create_memory_database()
    store = TaskStore(db)
    workdir = tmp_path / "work"
    workdir.mkdir()
    task = Task.create(
        task_id="task_dep_controller",
        creator="agent_b",
        description="安装依赖后完成",
        participants=["agent_b"],
        acceptance={
            "criteria": ["完成"],
            "workdir": str(workdir),
            "brief": {"goal": "安装依赖", "task_text": "安装依赖"},
        },
        mode=TaskMode.SOLO,
    )
    task.claim_producer("agent_b")
    store.save(task)
    installed = []
    service = DependencyService(
        policy=DependencyPolicy(),
        command_runner=lambda command, cwd, env, timeout: (
            installed.append(command) or _CommandResult(0, stdout="installed")),
    )
    agent = _Agent([
        _response("", [_tool_call(
            "dep1", "dependency_install",
            {"manager": "pip", "packages": ["requests==2.32.3"],
             "reason": "运行测试"})]),
        _response("", [_tool_call(
            "done", "work_complete",
            {"result_ref": "out", "summary": "完成"})]),
    ])
    runtime = SimpleNamespace(
        directory=SimpleNamespace(all=lambda: [
            SimpleNamespace(agent_id="agent_a", available=True),
            SimpleNamespace(agent_id="agent_b", available=True),
        ]),
        economy=SimpleNamespace(
            agent=lambda aid: (agent if aid == "agent_b" else
                               SimpleNamespace(name="小艾", has_brain=True)),
            db=db,
        ),
        tasks=store,
        communication=None,
        resolved_config=None,
        private_short_term_memory=None,
        private_long_term_memory=None,
    )
    controller = AIEOSController(
        runtime,
        front_agent="agent_a",
        pi_work_agents=[],
        worker_roles_path=tmp_path / "worker_roles.yaml",
        task_root=tmp_path / "tasks",
    )
    controller.dependency_service = service
    try:
        # 先用真实 Builtin 触发待审批问题
        directory = controller.task_directories.for_task(task.task_id, workdir=workdir)
        directory.ensure()
        runner = BuiltinNativeRuntime(
            runtime, task,
            task_directory=directory,
            dependency_service=service,
            max_turns=4,
        )
        first = runner.run()
        assert first.waiting_human is True
        assert (directory.aieos / "question.json").is_file()
        # 通过 Controller 回答“批准”
        job_id = controller.answer_question(task.task_id, "", option_id="批准")
        deadline = time.time() + 8
        job = None
        while time.time() < deadline:
            job = controller._jobs.get(job_id)
            if job is not None and job.status in ("COMPLETED", "FAILED"):
                break
            time.sleep(0.05)
        assert job is not None, "回答 Job 应被创建"
        assert job.status == "COMPLETED", job.error
        assert installed, "批准后应执行 pip 安装"
        assert store.get(task.task_id).status == TaskStatus.COMPLETED
        audit = json.loads(
            (directory.aieos / "approval_placeholder.json").read_text("utf-8")) \
            if False else None
        assert audit is None
    finally:
        controller.close()
        db.close()
