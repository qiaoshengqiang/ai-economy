"""
Work 层 V1：Task-scoped lifecycle / 动作集合 / prompt / availability
=====================================================================

验证：

    · Solo WorkLifecycle 走完 SUBMIT → VERIFY → COMPLETE；
    · Reopen 保留旧执行历史；
    · Work 动作集合**没有**消息 / 经济 / 验收指派；
    · Work prompt 不包含钱包 / 价格 / AIC / 消息动作；
    · AgentAvailability 原子 IDLE → WORKING；
    · TeamRegistry 并行上限 3、WORKING 不可加入；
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
from work.actions import (
    FORBIDDEN_WORK_ACTION_TYPES,
    WORK_ACTION_TYPES,
    build_work_dispatcher,
)
from work.availability import AgentAvailability
from work.drafts import TaskDraftStore
from work.lifecycle import WorkLifecycle, WorkLifecycleError
from work.prompt import (
    build_cognition_prompt, build_lead_plan_prompt, build_work_prompt,
)
from work.roles import WorkContext, WorkRole
from work.team_registry import TeamRegistry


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
# 2. 动作集合
# ============================================================
class _FakeGateway:
    def list(self, ws_id, path, agent_id):
        return SimpleNamespace(success=True, result={"entries": []})


class _FakeRuntime:
    def __init__(self):
        self.workspace_gateway = _FakeGateway()
        self.tool_runner = None
        self.alignment = None
        self.economy = None
        self.private_working_memory = None
        self.private_short_term_memory = None
        self.private_long_term_memory = None


def _dispatcher(*, include_public_memory=True):
    task = Task.create(
        task_id="T-DISPATCH", creator="agent_a",
        participants=["agent_a"], mode=TaskMode.SOLO,
        workspace_id="WS-X")
    drafts = SimpleNamespace(
        write=lambda *a, **k: {"ok": False},
        append=lambda *a, **k: {"ok": False},
        read=lambda *a, **k: {"ok": False},
        list=lambda *a, **k: {"ok": True, "drafts": []},
        delete=lambda *a, **k: {"ok": False},
    )
    return build_work_dispatcher(
        _FakeRuntime(), task=task, drafts=drafts,
        promote_drafts=lambda *a, **k: {"ok": True, "results": []},
        complete_fn=lambda **k: {"ok": False},
        item_done_fn=lambda **k: {"ok": False},
        item_blocked_fn=lambda **k: {"ok": False},
        qa_verdict_fn=lambda **k: {"ok": False},
        plan_update_fn=lambda **k: {"ok": False},
        include_public_memory=include_public_memory,
    )


class TestWorkActions:
    def test_forbidden_actions_absent(self):
        dispatcher = _dispatcher()
        registered = set(dispatcher.action_types)
        assert not (registered & FORBIDDEN_WORK_ACTION_TYPES)
        for name in ("message_send", "task_create", "assign_acceptance"):
            assert name not in registered

    def test_expected_actions_present(self):
        registered = set(_dispatcher().action_types)
        assert WORK_ACTION_TYPES <= registered
        assert "work_complete" in registered
        assert "workspace_promote_drafts" in registered
        assert "tool_help" in registered

    def test_every_registered_action_has_a_capability_summary(self):
        """动作清单从 dispatcher 读取；每个动作都必须有一句中性摘要。"""
        from work.capabilities import ACTION_SUMMARIES

        registered = set(_dispatcher().action_types)
        missing = registered - set(ACTION_SUMMARIES)
        assert not missing, f"缺少能力摘要：{sorted(missing)}"

    def test_every_registered_action_has_parameter_schema(self):
        from work.capabilities import ACTION_PARAMS

        registered = set(_dispatcher().action_types)
        missing = registered - set(ACTION_PARAMS)
        assert not missing, f"缺少参数说明：{sorted(missing)}"

    def test_action_params_render_only_requested_actions(self):
        from work.capabilities import describe_action_params

        params = describe_action_params(
            {"workspace_write", "run_tool", "work_complete"})
        assert "workspace_write" in params
        assert "work_complete" in params
        assert "work_item_done" not in params
        assert "public_working_memory_update" not in params

    def test_builtin_dispatcher_excludes_public_working_memory(self):
        registered = set(_dispatcher(
            include_public_memory=False).action_types)
        assert "public_working_memory_read" not in registered
        assert "public_working_memory_update" not in registered
        assert "workspace_read" in registered


# ============================================================
# 3. Prompt
# ============================================================
class TestWorkPrompt:
    def test_prompt_excludes_economy_and_messages(self):
        context = WorkContext(
            task_id="T-1", agent_id="agent_a", role=WorkRole.SOLO,
            workspace_id="WS-X",
            acceptance_criteria=["hello.txt exists"],
        )
        prompt = build_work_prompt(
            context, task_description="写 hello.txt",
            runtime=None)

        for banned in (
            "wallet", "Wallet", "AIC", "钱包", "价格", "议价",
            "message_send", "task_create", "assign_acceptance",
            "inbox",
        ):
            assert banned not in prompt, banned
        assert "work_complete" in prompt
        assert "PUBLIC WORKING MEMORY" not in prompt
        assert "hello.txt exists" in prompt

    def test_prompt_separates_name_and_agent_id(self):
        context = WorkContext(
            task_id="T-1", agent_id="agent_a", agent_name="小艾",
            role=WorkRole.SOLO)
        prompt = build_work_prompt(
            context, task_description="写 hello.txt", runtime=None)

        assert "你的名字是：小艾" in prompt
        assert "你的 Agent ID 是：agent_a" in prompt
        assert "小艾（agent_a）" not in prompt

    def test_work_prompt_labels_human_task_and_front_notes(self):
        context = WorkContext(
            task_id="T-1", agent_id="agent_a", role=WorkRole.SOLO,
            brief={
                "goal": "把格子改成正方形",
                "human_text": "格子看起来有点变形",
                "task_text": "把格子改成正方形",
                "front_notes": "建议保持竖屏；这只是建议。",
            })
        prompt = build_work_prompt(
            context, task_description="把格子改成正方形", runtime=None)

        assert "Human 对 Front 的原话（不一定是需求）" in prompt
        assert "Front 给 Worker 的任务说明" in prompt
        assert "Front 的建议（非硬要求）" in prompt
        assert "格子看起来有点变形" in prompt
        assert "把格子改成正方形" in prompt
        assert "保持竖屏" in prompt

    def test_team_prompt_shows_participant_names_with_agent_ids(self):
        context = WorkContext(
            task_id="T-1", agent_id="agent_a", agent_name="小艾",
            agent_names={"agent_b": "小博", "agent_c": "小希"},
            role=WorkRole.LEAD)
        prompt = build_lead_plan_prompt(
            context,
            task_description="做一个网页",
            participants=["agent_b", "agent_c"],
        )

        assert "小博（Agent ID: agent_b）" in prompt
        assert "小希（Agent ID: agent_c）" in prompt
        assert "小博（agent_b）" not in prompt

    def test_prompt_falls_back_to_agent_id_when_name_missing(self):
        context = WorkContext(
            task_id="T-1", agent_id="agent_a", role=WorkRole.SOLO)
        prompt = build_work_prompt(
            context, task_description="写 hello.txt", runtime=None)

        assert "你的名字是：agent_a" in prompt
        assert "你的 Agent ID 是：agent_a" in prompt

    def test_cognition_prompt_includes_environment_and_tools(self):
        context = WorkContext(
            task_id="T-1", agent_id="agent_a", role=WorkRole.SOLO,
            workspace_id="WS-X",
            acceptance_criteria=["页面可打开"])
        prompt = build_cognition_prompt(
            context,
            task_description="做一个鹈鹕骑自行车网页",
            runtime=None,
            tool_catalog=[{
                "name": "playwright",
                "description": "浏览器测试",
            }],
            max_steps=2,
            available_actions={"workspace_read", "tool_help"},
            next_actions={"workspace_write", "workspace_edit", "run_tool",
                          "tool_help"},
        )

        assert "任务认知" in prompt
        assert "做一个鹈鹕骑自行车网页" in prompt
        assert "playwright" in prompt
        assert "workspace_read" in prompt
        assert "只读" in prompt
        assert "Work 阶段动作" in prompt
        assert "workspace_write" in prompt
        assert "Work 动作参数" in prompt
        assert '"write_mode"' in prompt
        assert "只支持公共工具库" in prompt
        assert "工具文档" in prompt
        assert "## 3. Technical approach" not in prompt
        assert '"actions":[{"type":"tool_help"' in prompt
        assert "普通 JSON 语法" in prompt
        assert "工具调用标记" in prompt

    def test_all_registered_builtin_actions_are_visible(self):
        """能力清单来自 dispatcher：注册了什么，prompt 里就必须有什么。"""
        context = WorkContext(
            task_id="T-1", agent_id="agent_a", role=WorkRole.SOLO)
        actions = _dispatcher(include_public_memory=False).action_types
        prompt = build_work_prompt(
            context, task_description="d", runtime=None,
            available_actions=actions)

        for name in actions:
            assert name in prompt, f"prompt 缺少已注册动作：{name}"

    def test_work_prompt_reinjects_tool_docs(self):
        context = WorkContext(
            task_id="T-1", agent_id="agent_a", role=WorkRole.SOLO)
        prompt = build_work_prompt(
            context, task_description="用 playwright 测试", runtime=None,
            tool_docs={"playwright": "SPEC-MUST-BE-*.spec.js"})

        assert "工具文档（已读取" in prompt
        assert "SPEC-MUST-BE-*.spec.js" in prompt
        assert "工具文档是权威来源" in prompt

    def test_prompt_exposes_thinking_but_not_budget_control(self):
        context = WorkContext(
            task_id="T-1", agent_id="agent_a", role=WorkRole.SOLO)
        prompt = build_work_prompt(
            context, task_description="做一个分模块游戏", runtime=None,
            last_turn={
                "status_before": "IN_PROGRESS",
                "status_after": "IN_PROGRESS",
                "action_types": ["workspace_write"],
                "tokens": 100,
                "truncated": True,
                "thinking": {"*": {"enabled": True, "effort": "high"}},
                "cognitive_budget": {
                    "requested": 65536,
                    "effective": 32768,
                    "clipped": "above_max",
                },
                "rewrites": {"index.html": 3},
                "summary_actions_ignored": ["workspace_write"],
                "round_summary": "ROUND-1 完整总结：已写 config.js。",
                "action_feedback": [
                    {"action": "workspace_edit",
                     "target": "app/service.py", "ok": False,
                     "executed": True, "code": "old_string_not_found",
                     "error": "old_string 在文件里没有找到"},
                    {"action": "workspace_write",
                     "target": "js/game.js", "ok": True,
                     "executed": True, "code": "", "error": ""},
                ],
            })

        assert "decision" in prompt and "work" in prompt
        assert "thinking" in prompt
        assert "low / high / max" in prompt
        assert "cognitive_budget" not in prompt
        assert "65536" not in prompt
        assert "输出预算：effective=32768 tokens（Work 固定）" in prompt
        assert "index.html x 3" in prompt
        assert "workspace_edit" in prompt
        assert "该输出中的动作没有执行" in prompt
        assert '"actions"' in prompt
        assert "动作按顺序执行" in prompt
        assert "summary 阶段返回的动作被忽略" in prompt
        assert "workspace_write" in prompt
        assert "上一轮总结（完整）" in prompt
        assert "ROUND-1 完整总结：已写 config.js。" in prompt
        assert "上一轮动作结果" in prompt
        assert "workspace_edit app/service.py：失败" in prompt
        assert "old_string_not_found" in prompt

    def test_prompt_has_work_actions(self):
        context = WorkContext(
            task_id="T-1", agent_id="agent_a", role=WorkRole.SOLO)
        prompt = build_work_prompt(
            context, task_description="d", runtime=None,
            available_actions=_dispatcher(
                include_public_memory=False).action_types)
        for action in ("workspace_read", "workspace_edit", "run_tool",
                       "tool_help", "draft_write",
                       "private_working_memory_update"):
            assert action in prompt
        assert "public_working_memory_update" not in prompt
        assert "工具文档是权威来源" in prompt

    def test_worker_prompt_includes_item_notes_and_public_memory(self):
        from work.plan import WorkItem
        from work.prompt import build_team_worker_prompt

        context = WorkContext(
            task_id="T-1", agent_id="agent_b", role=WorkRole.MEMBER,
            public_memory_facts="[plan] contract: use Game.CONFIG")
        item = WorkItem(
            item_id="item_1", agent_id="agent_b", goal="写 player.js",
            notes="接口契约：Game.Player.update(dt, input)")
        prompt = build_team_worker_prompt(
            context,
            task_description="打飞机游戏",
            items=[item],
            item_state={},
            runtime=None,
        )
        assert "Game.Player.update(dt, input)" in prompt
        assert "Game.CONFIG" in prompt
        assert "公共工作记忆里已有契约时，直接以它为团队契约" in prompt


# ============================================================
# 4. Availability / TeamRegistry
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

    def test_working_agent_cannot_join_second_team(self):
        availability = AgentAvailability()
        registry = TeamRegistry(availability, max_parallel_teams=3)
        ok, _, _ = registry.register(
            task_id="task_1", lead="agent_a",
            members=["agent_b"])
        assert ok is True

        ok2, error, _ = registry.register(
            task_id="task_2", lead="agent_c",
            members=["agent_a"])
        assert ok2 is False
        assert "agents_busy" in error

    def test_parallel_limit_is_three(self):
        availability = AgentAvailability()
        registry = TeamRegistry(availability, max_parallel_teams=3)
        for index in range(3):
            ok, error, _ = registry.register(
                task_id=f"task_{index}",
                lead=f"lead_{index}", members=[f"m_{index}"])
            assert ok is True, error

        ok, error, _ = registry.register(
            task_id="task_4", lead="lead_4", members=["m_4"])
        assert ok is False
        assert error == "max_parallel_teams"

    def test_release_frees_agents(self):
        availability = AgentAvailability()
        registry = TeamRegistry(availability)
        registry.register(task_id="task_1", lead="agent_a", members=["agent_b"])
        assert registry.release("task_1") is True
        assert availability.is_idle("agent_a") is True
        assert availability.is_idle("agent_b") is True
        assert registry.active_count() == 0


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


def test_work_prompt_renders_front_supplied_files():
    context = WorkContext(
        task_id="T-FILES", agent_id="agent_a", role=WorkRole.SOLO,
        brief={"goal": "落盘 Front 给的文件", "files": [
            {"path": "index.html", "content": "FRONT-CODE"},
        ]})
    prompt = build_work_prompt(
        context, task_description="写 index.html", runtime=None)

    assert "Front 提供的文件" in prompt
    assert "FRONT-CODE" in prompt


