"""Builtin Work 的工作讨论能力：懒创建、发帖、邀请、wait。"""
from __future__ import annotations

import json
from types import SimpleNamespace

from core.task import Task, TaskMode, TaskStatus
from core.task_store import TaskStore
from storage.database import create_memory_database
from work.builtin_native_runtime import BuiltinNativeRuntime
from work.discussion_service import DiscussionService
from work.native_tools import NativeToolbox
from work.task_directory import TaskDirectoryManager
from work.work_environment import WorkEnvironment


class _ScriptAgent:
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


def _task(store, tmp_path, task_id="task_builtin_disc"):
    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)
    task = Task.create(
        task_id=task_id,
        creator="agent_b",
        description="需要协作的任务",
        participants=["agent_b"],
        acceptance={
            "criteria": ["完成"],
            "workdir": str(workdir),
            "brief": {"goal": "协作", "task_text": "协作"},
        },
        mode=TaskMode.SOLO,
    )
    task.claim_producer("agent_b")
    store.save(task)
    return task, workdir


def test_native_toolbox_work_discussion_lazy_creation_and_roles(tmp_path):
    db = create_memory_database()
    service = DiscussionService(db)
    store = TaskStore(db)
    task, workdir = _task(store, tmp_path)
    env = WorkEnvironment(workdir)
    toolbox = NativeToolbox(
        env,
        agent_id="agent_b",
        task_id=task.task_id,
        task=task,
        discussion_service=service,
        discussion_agents=["agent_b", "agent_c"],
        discussion_roles=[
            {"id": "frontend_engineer", "name": "前端工程师",
             "description": "界面"},
            {"id": "qa_verifier", "name": "质量验证者",
             "description": "验证"},
        ],
    )
    names = {
        item["function"]["name"] for item in toolbox.schemas()
    }
    assert {
        "discussion_read", "discussion_invite", "discussion_post",
        "discussion_wait", "discussion_close",
    } <= names
    try:
        # 尚未发起时读取为空，不创建 thread
        initial = toolbox.execute("discussion_read", {})
        assert initial["ok"] is True and initial["thread"] is None
        assert service.get_thread_for_task(task.task_id) is None

        # wait 在未发起 / 无其他成员时拒绝
        no_thread = toolbox.execute("discussion_wait", {})
        assert no_thread["ok"] is False
        assert no_thread["code"] == "no_discussion_thread"

        # 邀请时懒创建 thread，并写入讨论角色
        invited = toolbox.execute("discussion_invite", {
            "agent_id": "agent_c",
            "roles": ["frontend_engineer", "qa_verifier"],
        })
        assert invited["ok"] is True, invited
        thread = service.get_thread_for_task(task.task_id)
        assert thread is not None and thread["status"] == "open"
        member = service.get_member(
            thread["thread_id"], "agent_c")
        assert member["role_ids"] == [
            "frontend_engineer", "qa_verifier"]

        # 重复邀请可以更新讨论角色
        updated = toolbox.execute("discussion_invite", {
            "agent_id": "agent_c",
            "roles": ["qa_verifier"],
        })
        assert updated["ok"] is True
        assert service.get_member(
            thread["thread_id"], "agent_c")["role_ids"] == ["qa_verifier"]

        # 非法 Agent / 角色被拒绝
        bad_agent = toolbox.execute(
            "discussion_invite", {"agent_id": "agent_a"})
        assert bad_agent["ok"] is False
        bad_role = toolbox.execute("discussion_invite", {
            "agent_id": "agent_c", "roles": ["nope"]})
        assert bad_role["ok"] is False

        # 发帖 + @
        posted = toolbox.execute("discussion_post", {
            "content": "请帮忙看下方案",
            "mentions": ["agent_c"],
        })
        assert posted["ok"] is True, posted
        posts = service.list_posts(thread["thread_id"])
        assert [p["author_agent"] for p in posts] == ["agent_b"]
        assert posts[0]["mentions"] == ["agent_c"]

        # wait 成功设置停止标记
        waited = toolbox.execute(
            "discussion_wait", {"reason": "等回复"})
        assert waited["ok"] is True
        assert toolbox.discussion_wait_requested is True

        closed = toolbox.execute("discussion_close", {})
        assert closed["ok"] is True and closed["closed"] is True
        assert service.get_thread(thread["thread_id"])["status"] == "closed"
    finally:
        db.close()


def test_builtin_owner_resumes_after_member_reply(tmp_path):
    from work.controller import AIEOSController, WorkJob
    from work.worker_roles import WorkerRoleStore

    db = create_memory_database()
    service = DiscussionService(db)
    store = TaskStore(db)
    task, workdir = _task(store, tmp_path, task_id="task_builtin_resume")
    thread = service.ensure_task_thread(
        task.task_id, "agent_b", "继续讨论")
    service.add_member(thread["thread_id"], "agent_c", actor="agent_b")
    service.post(thread["thread_id"], "agent_c", "建议先做 A 方案")
    agent = _ScriptAgent([
        _response("", [_tool_call(
            "done", "work_complete",
            {"result_ref": "out", "summary": "已结合讨论完成"})]),
    ])
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": agent,
        "agent_c": SimpleNamespace(name="小希", has_brain=True),
    }
    runtime = SimpleNamespace(
        directory=SimpleNamespace(all=lambda: [
            SimpleNamespace(agent_id=aid, available=True)
            for aid in agents
        ]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=store,
        communication=None,
        resolved_config=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        pi_work_agents=[],
        discussion_service=service,
        worker_roles_path=tmp_path / "worker_roles.yaml",
        task_root=tmp_path / "tasks",
    )
    try:
        controller._discussion_waiting[task.task_id] = thread["thread_id"]
        job = WorkJob(
            job_id="job_builtin_resume",
            human_text="",
            task_id=task.task_id,
            leader="agent_b",
        )
        controller._run_discussion_resume(
            job, task.task_id, thread["thread_id"])
        assert job.status == "COMPLETED", job.error
        saved = store.get(task.task_id)
        assert saved.status == TaskStatus.COMPLETED
        assert service.get_thread(thread["thread_id"])["status"] == "closed"
        assert agent.calls, "Builtin Owner 应该被恢复并继续执行"
        prompt = str(agent.calls[0]["messages"][0]["content"])
        assert "建议先做 A 方案" in prompt
        assert "工作讨论区（可选）" in prompt
        tool_names = {
            item["function"]["name"]
            for item in agent.calls[0]["tools"]
        }
        assert "discussion_post" in tool_names
    finally:
        controller.close()
        db.close()


def test_builtin_runtime_posts_and_waits_for_discussion(tmp_path):
    db = create_memory_database()
    service = DiscussionService(db)
    store = TaskStore(db)
    task, workdir = _task(store, tmp_path, task_id="task_builtin_wait")
    agent = _ScriptAgent([
        _response("", [_tool_call(
            "c1", "discussion_invite",
            {"agent_id": "agent_c", "roles": ["frontend_engineer"]})]),
        _response("", [_tool_call(
            "c2", "discussion_post",
            {"content": "先确认方案", "mentions": ["agent_c"]})]),
        _response("", [_tool_call(
            "c3", "discussion_wait", {"reason": "等成员回复"})]),
    ])
    runtime = SimpleNamespace(
        tasks=store,
        economy=SimpleNamespace(agent=lambda aid: (
            agent if aid == "agent_b" else None)),
        communication=None,
        resolved_config=None,
    )
    task_directory = TaskDirectoryManager(
        tmp_path / "tasks").for_task(task.task_id, workdir=workdir)
    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=task_directory,
        discussion_service=service,
        discussion_agents=["agent_b", "agent_c"],
        discussion_roles=[{
            "id": "frontend_engineer",
            "name": "前端工程师",
            "description": "界面",
        }],
        max_turns=6,
    )
    result = runner.run()

    assert result.waiting_discussion is True, result.error
    assert result.ok is False
    assert store.get(task.task_id).status == TaskStatus.IN_PROGRESS
    thread = service.get_thread_for_task(task.task_id)
    assert thread is not None
    assert service.get_member(
        thread["thread_id"], "agent_c")["role_ids"] == ["frontend_engineer"]
    assert [
        p["content"] for p in service.list_posts(thread["thread_id"])
    ] == ["先确认方案"]
    # 初始 prompt 注入了工作讨论能力与角色目录
    first_messages = agent.calls[0]["messages"]
    prompt = str(first_messages[0].get("content") or "")
    assert "工作讨论区（可选）" in prompt
    assert "frontend_engineer" in prompt
    assert "discussion_post" in prompt
    db.close()
