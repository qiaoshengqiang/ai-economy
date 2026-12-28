"""简化工作目录模型守卫：快照 / 提交 / 交付清单入口不得回流。"""

from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace

from core.task import Task, TaskMode
from work.controller import AIEOSController
from work.task_directory import TaskDirectoryManager

ROOT = Path(__file__).resolve().parent.parent

#: 已移除的概念：源码中不应再出现这些入口 / 依赖。
_FORBIDDEN = (
    "work.task_snapshot",
    "work.workspace_plan",
    "TaskSnapshotStore",
    "OutputCommitService",
    "CommitStore",
    "commit_confirm",
    "commit_mode",
    "commit_output_repo",
    "snapshot.git",
    "snapshots.json",
    "manifest.json",
    "write_manifest",
    "workspace_plan.json",
)

#: 守卫扫描范围：用户可见入口与 Pi 主执行路径。
_GUARDED_FILES = (
    "work/task_directory.py",
    "work/pi_runtime.py",
    "work/controller.py",
    "work/pi_memory.py",
    "front/contracts.py",
    "front/parser.py",
    "front/runtime.py",
    "ui/server.py",
    "ui/static/app.js",
    "ui/static/settings.js",
    "ui/static/task.js",
)


def _violations(text: str):
    found = []
    for token in _FORBIDDEN:
        if token in text:
            found.append(token)
    return found


def test_no_snapshot_or_commit_entries_in_active_code():
    violations = {}
    for rel in _GUARDED_FILES:
        path = ROOT / rel
        assert path.is_file(), rel
        hits = _violations(path.read_text(encoding="utf-8"))
        if hits:
            violations[rel] = hits
    assert violations == {}, violations


def test_guard_detects_injected_violation():
    """反向测试：把违规文本注入后守卫必须变红。"""
    injected = 'from work.task_snapshot import TaskSnapshotStore\ncommit_mode = "auto"\n'
    hits = _violations(injected)
    assert "work.task_snapshot" in hits
    assert "TaskSnapshotStore" in hits
    assert "commit_mode" in hits


def test_removed_modules_are_gone():
    assert not (ROOT / "work" / "task_snapshot.py").exists()
    assert not (ROOT / "work" / "workspace_plan.py").exists()
    assert not (ROOT / "commit").exists()


def test_default_workdir_is_workspace_under_project(tmp_path):
    manager = TaskDirectoryManager(tmp_path / "tasks")
    assert manager.default_workdir == (tmp_path / "workspace").resolve()
    default_dir = manager.for_task("task_default")
    assert default_dir.workdir == (tmp_path / "workspace").resolve()
    custom = tmp_path / "custom"
    custom.mkdir()
    custom_dir = manager.for_task("task_custom", workdir=custom)
    assert custom_dir.workdir == custom.resolve()
    assert not hasattr(default_dir, "project_mode")
    assert not hasattr(default_dir, "manifest")
    assert not hasattr(default_dir, "write_manifest")


def test_controller_accepts_default_or_custom_workdir(tmp_path):
    runtime = SimpleNamespace(
        directory=SimpleNamespace(all=lambda: [
            SimpleNamespace(agent_id="agent_a", available=True)]),
        economy=SimpleNamespace(agent=lambda _aid: None),
        tasks=SimpleNamespace(list_tasks=lambda limit=50: []),
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        task_root=tmp_path / "tasks",
        settings_path=tmp_path / "ui_settings.json",
    )
    try:
        default = controller._validate_workdir("")
        assert default == str((tmp_path / "workspace").resolve())
        assert Path(default).is_dir()
        custom = tmp_path / "project"
        custom.mkdir()
        assert controller._validate_workdir(str(custom)) == str(
            custom.resolve())
        info = controller.workdir_info("")
        assert info["is_default"] is True
        settings = controller.settings_dict()
        assert not any(key.startswith("commit_") for key in settings)
        assert not hasattr(controller, "commit_service")
    finally:
        controller.close()


def test_controller_submit_signature_has_no_commit_repo():
    sig = inspect.signature(AIEOSController.submit)
    assert "commit_repo" not in sig.parameters
    assert "workdir" in sig.parameters


def test_pi_acceptance_stores_only_workdir(db, tmp_path):
    from core.task_store import TaskStore
    from front import FrontBrief, FrontDecision, FrontIntent

    project = tmp_path / "project"
    project.mkdir()
    store = TaskStore(db)
    runtime = SimpleNamespace(
        directory=SimpleNamespace(all=lambda: [
            SimpleNamespace(agent_id="agent_a", available=True),
            SimpleNamespace(agent_id="agent_c", available=True),
        ]),
        economy=SimpleNamespace(agent=lambda _aid: SimpleNamespace(
            has_brain=True, brain=None)),
        tasks=store,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        pi_work_agents=["agent_c"],
        task_root=tmp_path / "tasks",
    )
    decision = FrontDecision(
        intent=FrontIntent.HANDOFF,
        brief=FrontBrief(goal="修改项目", task_text="修改项目"),
    )
    try:
        created = controller._create_solo_task(
            SimpleNamespace(job_id="job_w", workdir=str(project)),
            "agent_c", decision)
        assert created["ok"] is True
        task = store.get(created["task_id"])
        assert task.acceptance["workdir"] == str(project.resolve())
        for key in (
                "workspace_mode", "project_path", "commit_mode",
                "commit_output_repo", "commit_output_repo_mode"):
            assert key not in task.acceptance
    finally:
        controller.close()


def test_ui_hides_commit_settings_and_task_workspace_switch():
    index = (ROOT / "ui" / "static" / "index.html").read_text("utf-8")
    app = (ROOT / "ui" / "static" / "app.js").read_text("utf-8")
    settings = (ROOT / "ui" / "static" / "settings.js").read_text("utf-8")
    assert "交付与提交" not in index
    assert "commit-output-enabled" not in index
    assert 'id="workspace-use-task"' not in index
    assert 'id="workspace-use-default"' in index
    assert "workspace-use-task" not in app
    assert "commit-output-enabled" not in settings
    assert "commit_mode" not in settings
