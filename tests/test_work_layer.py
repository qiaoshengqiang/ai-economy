"""
Work 层基础：Solo lifecycle / availability / drafts
====================================================

验证：

    · Solo WorkLifecycle 走完 SUBMIT → VERIFY → COMPLETE；
    · Reopen 保留旧执行历史；
    · AgentAvailability 原子 IDLE → WORKING；
    · TaskDraftStore 按 Task 持久化到私有空间。
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from actions import ActionIntent
from core.task import Task, TaskMode, TaskStatus
from core.task_execution import TaskResultRef
from core.task_store import TaskStore
from core.workspace import Workspace
from work.availability import AgentAvailability
from work.drafts import TaskDraftStore
from work.lifecycle import WorkLifecycle, WorkLifecycleError


def solo_task(store: TaskStore, *, agent: str = "agent_a") -> Task:
    task = Task.create(
        task_id="T-SOLO-WORK",
        creator=agent,
        description="写一个 hello.txt",
        workspace_id="WS-SOLO",
        participants=[agent],
        mode=TaskMode.SOLO,
    )
    task.claim_producer(agent)
    store.save(task)
    return task


# ============================================================
# 1. Lifecycle
# ============================================================
class TestWorkLifecycle:
    def test_start_submit_verify_complete(self, db):
        store = TaskStore(db)
        task = solo_task(store)
        lifecycle = WorkLifecycle(store)

        lifecycle.start(task, actor="agent_a")
        assert task.status == TaskStatus.IN_PROGRESS

        lifecycle.submit(
            task, actor="agent_a",
            result=TaskResultRef(result_ref="hello-v1"))
        assert task.status == TaskStatus.SUBMITTED

        lifecycle.verify(task, actor="agent_a", passed=True)
        assert task.status == TaskStatus.VERIFIED

        lifecycle.complete(task, actor="agent_a")
        assert task.status == TaskStatus.COMPLETED
        assert store.get(task.task_id).status == TaskStatus.COMPLETED
        assert store.count_executions(task.task_id) == 4

    def test_complete_solo_is_idempotent(self, db):
        store = TaskStore(db)
        task = solo_task(store)
        lifecycle = WorkLifecycle(store)
        lifecycle.start(task, actor="agent_a")

        first = lifecycle.complete_solo(
            task, actor="agent_a",
            result=TaskResultRef(result_ref="hello-v1"))
        second = lifecycle.complete_solo(
            task, actor="agent_a",
            result=TaskResultRef(result_ref="hello-v2"))

        assert first["ok"] is True
        assert second["already_completed"] is True
        assert store.count_executions(task.task_id) == 4

    def test_team_task_cannot_use_solo_complete(self, db):
        store = TaskStore(db)
        task = Task.create(
            task_id="T-TEAM-WORK", creator="agent_a",
            participants=["agent_a", "agent_b"], mode=TaskMode.TEAM)
        task.claim_producer("agent_b")
        task.start()
        store.save(task)

        lifecycle = WorkLifecycle(store)
        with pytest.raises(WorkLifecycleError, match="Solo"):
            lifecycle.verify(task, actor="agent_b", passed=True)

    def test_non_contractor_cannot_complete(self, db):
        store = TaskStore(db)
        task = solo_task(store)
        lifecycle = WorkLifecycle(store)
        lifecycle.start(task, actor="agent_a")

        with pytest.raises(WorkLifecycleError, match="承接方"):
            lifecycle.complete_solo(
                task, actor="agent_b",
                result=TaskResultRef(result_ref="x"))

    def test_reopen_preserves_history(self, db):
        store = TaskStore(db)
        task = solo_task(store)
        lifecycle = WorkLifecycle(store)
        lifecycle.start(task, actor="agent_a")
        lifecycle.complete_solo(
            task, actor="agent_a",
            result=TaskResultRef(result_ref="hello-v1"))
        before = store.count_executions(task.task_id)

        lifecycle.reopen(task, actor="agent_a", reason="Human 要求返工")

        assert task.status == TaskStatus.IN_PROGRESS
        assert task.iteration == 2
        assert store.count_executions(task.task_id) == before
        assert store.get(task.task_id).iteration == 2

    def test_only_creator_can_reopen(self, db):
        store = TaskStore(db)
        task = solo_task(store)
        lifecycle = WorkLifecycle(store)
        lifecycle.start(task, actor="agent_a")
        lifecycle.complete_solo(
            task, actor="agent_a",
            result=TaskResultRef(result_ref="hello-v1"))

        with pytest.raises(WorkLifecycleError, match="Creator"):
            lifecycle.reopen(task, actor="agent_b")


# ============================================================
# 1.5 Work 动作参数适配
# ============================================================
class TestWorkActionAdapters:
    def test_read_start_line_zero_is_normalized_to_one(self):
        from actions.workspace_read import WorkspaceReadExecutor
        from work.adapters import WorkWorkspaceReadExecutor

        seen = {}

        def read_fn(*_args, **kwargs):
            seen.update(kwargs)
            return {"ok": True, "path": "a.js", "content": "x",
                    "revision": 1}

        adapter = WorkWorkspaceReadExecutor(
            WorkspaceReadExecutor(read_fn))
        intent = ActionIntent(
            action_type="workspace_read",
            parameters={"path": "a.js", "offset": 0, "limit": 10},
            agent_id="agent_a")
        result = adapter.execute(intent)

        assert result.success is True
        assert seen["start_line"] == 1
        assert seen["max_lines"] == 10

    def test_conflicting_row_aliases_are_rejected(self):
        from actions.workspace_read import WorkspaceReadExecutor
        from work.adapters import WorkWorkspaceReadExecutor

        adapter = WorkWorkspaceReadExecutor(
            WorkspaceReadExecutor(lambda *_a, **_k: {"ok": True}))
        result = adapter.execute(ActionIntent(
            action_type="workspace_read",
            parameters={"path": "a.js", "start_line": 1, "offset": 2},
            agent_id="agent_a"))

        assert result.success is False
        assert result.metadata["code"] == "bad_pagination"

    def test_missing_write_mode_defaults_to_create(self):
        from actions.workspace_write import WorkspaceWriteExecutor
        from work.adapters import WorkWorkspaceWriteExecutor

        seen = {}

        def write_fn(*args, **kwargs):
            seen.update(kwargs)
            return {"ok": True, "path": "a.js", "mode": "create",
                    "revision": 1, "chars": 1}

        adapter = WorkWorkspaceWriteExecutor(
            WorkspaceWriteExecutor(write_fn))
        intent = ActionIntent(
            action_type="workspace_write",
            parameters={"path": "a.js", "content": "x"},
            agent_id="agent_a")
        result = adapter.execute(intent)

        assert result.success is True
        assert seen["write_mode"] == "create"

    def test_target_alias_is_accepted(self):
        from actions.workspace_write import WorkspaceWriteExecutor
        from work.adapters import WorkWorkspaceWriteExecutor

        seen = {}

        def write_fn(*args, **kwargs):
            seen["path"] = args[3]
            return {"ok": True, "path": "a.js", "mode": "create",
                    "revision": 1, "chars": 1}

        adapter = WorkWorkspaceWriteExecutor(
            WorkspaceWriteExecutor(write_fn))
        intent = ActionIntent(
            action_type="workspace_write",
            parameters={"target": "a.js", "content": "x",
                        "write_mode": "create"},
            agent_id="agent_a")
        result = adapter.execute(intent)

        assert result.success is True
        assert seen["path"] == "a.js"


def test_work_image_resolver_reads_run_screenshot(tmp_path):
    from types import SimpleNamespace
    from work.images import make_image_resolver

    run_root = tmp_path / "tool_runs"
    work = run_root / "run_1" / "work"
    work.mkdir(parents=True)
    (work / "shot.png").write_bytes(b"png-bytes")

    runtime = SimpleNamespace(
        tool_runner=SimpleNamespace(run_root=run_root))
    resolver = make_image_resolver(runtime)

    url = resolver("run_1", "shot.png")
    assert url is not None
    assert url.startswith("data:image/png;base64,")
    assert resolver("run_1", "missing.png") is None
    assert resolver("../run_1", "shot.png") is None


# ============================================================
# 4. Availability
# ============================================================
class TestAvailability:
    def test_idle_to_working_is_atomic(self):
        availability = AgentAvailability()
        availability.register("agent_a")
        results = []

        def acquire():
            results.append(availability.try_acquire("agent_a"))

        threads = [threading.Thread(target=acquire) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert results.count(True) == 1
        assert availability.state("agent_a") == AgentAvailability.WORKING

    def test_release_returns_to_idle(self):
        availability = AgentAvailability()
        assert availability.try_acquire("agent_a") is True
        assert availability.release("agent_a") is True
        assert availability.is_idle("agent_a") is True

# ============================================================
# 5. TaskDraftStore 持久化
# ============================================================
class TestTaskDraftStore:
    def test_round_trip_survives_new_instance(self, tmp_path):
        workspace = Workspace(tmp_path / "agent_a", "agent_a")
        store = TaskDraftStore(
            task_id="task_1",
            workspace_of=lambda aid: workspace)

        written = store.write("agent_a", "hello", label="greeting")
        assert written["ok"] is True

        reloaded = TaskDraftStore(
            task_id="task_1",
            workspace_of=lambda aid: workspace)
        read = reloaded.read("agent_a", written["draft_id"])
        assert read["ok"] is True
        assert read["content"] == "hello"

    def test_tasks_are_isolated(self, tmp_path):
        workspace = Workspace(tmp_path / "agent_a", "agent_a")
        first = TaskDraftStore(
            task_id="task_1", workspace_of=lambda aid: workspace)
        second = TaskDraftStore(
            task_id="task_2", workspace_of=lambda aid: workspace)

        draft = first.write("agent_a", "task 1 draft")
        assert second.read("agent_a", draft["draft_id"])["ok"] is False
        assert second.list("agent_a")["count"] == 0

    def test_read_pages_by_char_with_cursor(self, tmp_path):
        workspace = Workspace(tmp_path / "agent_a", "agent_a")
        store = TaskDraftStore(
            task_id="task_1", workspace_of=lambda aid: workspace)
        draft = store.write("agent_a", "0123456789")

        first = store.read(
            "agent_a", draft["draft_id"], start_char=0, max_chars=4)
        assert first["content"] == "0123"
        assert first["next_start_char"] == 4

        rest = store.read(
            "agent_a", draft["draft_id"],
            start_char=first["next_start_char"], max_chars=10)
        assert rest["content"] == "456789"
        assert rest["next_start_char"] is None


def test_replace_missing_file_suggests_create():
    from actions.workspace_write import WorkspaceWriteExecutor
    from work.adapters import WorkWorkspaceWriteExecutor

    executor = WorkWorkspaceWriteExecutor(WorkspaceWriteExecutor(
        lambda *_args, **_kwargs: {
            "ok": False, "code": "not_found",
            "message": "路径不存在：/x.md",
        }))
    result = executor.execute(ActionIntent(
        action_type="workspace_write",
        parameters={"path": "x.md", "content": "x",
                    "write_mode": "replace"},
        agent_id="agent_a"))

    assert result.success is False
    assert result.metadata["code"] == "not_found"
    assert "write_mode='create'" in result.error

