"""Discussion Mode：任务讨论区 + 公共论坛 + 只读工作目录 + 唤醒闭环。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from core.task import Task, TaskMode, TaskStatus
from core.task_store import TaskStore
from front import FrontBrief, FrontDecision, FrontIntent
from storage.database import create_memory_database
from work.controller import AIEOSController, JobStatus, WorkJob
from work.discussion_service import DiscussionService
from work.discussion_turn import DiscussionTurnRuntime, PiDiscussionOutbox
from work.life_policy import LIFE_ACTIONS, LifePolicy
from work.pi_runtime import PiWorkRuntime
from work.task_directory import TaskDirectoryManager
from work.worker_roles import ROLES, render_discussion_role_prompt


class _ThinkAgent:
    def __init__(self, name: str, responses):
        self.name = name
        self.responses = list(responses)
        self.calls = []

    def think(self, prompt, **kwargs):
        self.calls.append((prompt, kwargs))
        if not self.responses:
            return ""
        item = self.responses.pop(0)
        return item(prompt) if callable(item) else item


class _Directory:
    def __init__(self, ids):
        self.entries = [
            SimpleNamespace(agent_id=aid, available=True) for aid in ids
        ]

    def all(self):
        return list(self.entries)


def _task(db, tmp_path, task_id="task_disc", owner="agent_b"):
    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)
    (workdir / "index.html").write_text(
        "<html><title>Demo</title><body>hello</body></html>",
        encoding="utf-8")
    task = Task.create(
        task_id=task_id, creator=owner,
        description="做一个页面并在讨论区征求意见",
        workspace_id="", participants=[owner],
        acceptance={
            "work_mode": "discussion",
            "workdir": str(workdir),
            "role": "frontend_engineer",
        },
        mode=TaskMode.SOLO,
    )
    task.claim_producer(owner)
    TaskStore(db).save(task)
    return task, workdir


def _service(db):
    return DiscussionService(db)


# ------------------------------------------------------------
# Service
# ------------------------------------------------------------
def test_task_thread_members_posts_and_explicit_mentions(tmp_path):
    db = create_memory_database()
    service = _service(db)
    thread = service.ensure_task_thread("task_1", "agent_b", "标题")
    assert thread["scope"] == "task"
    assert service.ensure_task_thread("task_1", "agent_b")["thread_id"] == (
        thread["thread_id"])

    service.add_member(thread["thread_id"], "agent_c", actor="agent_b",
                       role_id="frontend_engineer")
    # 非 Owner 不能邀请
    try:
        service.add_member(thread["thread_id"], "agent_d", actor="agent_c")
        raise AssertionError("member must not invite")
    except ValueError as exc:
        assert "任务 Owner" in str(exc)

    first = service.post(
        thread["thread_id"], "agent_b", "帮我看一下",
        mentions=["agent_c"])
    wakes = service.pending_member_wakes()
    assert len(wakes) == 1
    assert wakes[0]["agent_id"] == "agent_c"
    assert wakes[0]["max_seq"] == first["seq"]

    # 没有被 @ 的成员不会被唤醒；但 Owner 会收到成员的新帖
    service.add_member(thread["thread_id"], "agent_d", actor="agent_b")
    service.post(thread["thread_id"], "agent_c", "建议用 Canvas",
                 mentions=[])
    owner_wakes = service.pending_owner_wakes()
    assert owner_wakes and owner_wakes[0]["owner_agent"] == "agent_b"
    assert all(item["agent_id"] != "agent_d"
               for item in service.pending_member_wakes())
    assert all(item["agent_id"] != "agent_b"
               for item in service.pending_member_wakes())

    # @ 任何 Agent：自动成为参与者（即使一开始没被邀请）
    service.post(thread["thread_id"], "agent_b", "@ 外人",
                 mentions=["agent_x"])
    outsider = service.get_member(thread["thread_id"], "agent_x")
    assert outsider is not None and outsider["state"] == "active"
    assert int(outsider["recap_pending"]) == 1
    assert service.pending_member_wakes()

    assert service.close_thread(thread["thread_id"], actor="agent_b")
    try:
        service.post(thread["thread_id"], "agent_b", "closed")
        raise AssertionError("closed thread should reject posts")
    except ValueError as exc:
        assert "已关闭" in str(exc)
    db.close()


def test_public_forum_mention_auto_membership_and_wake(tmp_path):
    db = create_memory_database()
    service = _service(db)
    thread = service.create_public_thread("agent_b", "公共讨论：页面性能")
    post = service.post(
        thread["thread_id"], "agent_b", "有人愿意聊聊缓存吗",
        mentions=["agent_d"])
    assert post["seq"] == 1
    member = service.get_member(thread["thread_id"], "agent_d")
    assert member is not None and member["state"] == "active"
    wakes = service.pending_member_wakes()
    assert any(item["agent_id"] == "agent_d"
               and item["scope"] == "life" for item in wakes)
    # 公共论坛普通发帖不会广播唤醒其他人
    service.post(thread["thread_id"], "agent_b", "普通补充", mentions=[])
    assert all(item["agent_id"] != "agent_c"
               for item in service.pending_member_wakes())
    db.close()


def test_rework_reopens_task_discussion_and_resets_member_turns(tmp_path):
    db = create_memory_database()
    service = _service(db)
    thread = service.ensure_task_thread("task_rework", "agent_b", "返工讨论")
    service.add_member(thread["thread_id"], "agent_c", actor="agent_b")
    service.post(thread["thread_id"], "agent_b", "第一轮讨论",
                 mentions=["agent_c"])
    # 模拟成员第一轮已用满自动轮次
    service.count_turn(thread["thread_id"], "agent_c")
    service.count_turn(thread["thread_id"], "agent_c")
    assert service.close_thread(thread["thread_id"], actor="agent_b")
    assert service.get_thread(thread["thread_id"])["status"] == "closed"

    reopened = service.reopen_task_thread("task_rework")
    assert reopened is not None and reopened["status"] == "open"
    assert service.get_member(thread["thread_id"], "agent_c")["turns"] == 0
    # 已经在 open 状态时再次调用（中断续跑）不应重置成员轮次
    service.count_turn(thread["thread_id"], "agent_c")
    assert service.reopen_task_thread("task_rework")["status"] == "open"
    assert service.get_member(thread["thread_id"], "agent_c")["turns"] == 1
    # 旧帖子保留；返工后可以继续发帖并 @ 唤醒成员
    assert len(service.list_posts(thread["thread_id"])) == 1
    post = service.post(thread["thread_id"], "agent_b", "@小希 返工了",
                        mentions=["agent_c"])
    assert post["seq"] == 2
    wakes = service.pending_member_wakes()
    assert any(item["agent_id"] == "agent_c"
               and item["thread_id"] == thread["thread_id"]
               for item in wakes)
    db.close()


# ------------------------------------------------------------
# DiscussionTurn: 成员只读工作目录 + 发帖
# ------------------------------------------------------------
def test_member_turn_reads_workdir_readonly_and_posts(db, tmp_path):
    task, workdir = _task(db, tmp_path)
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "页面讨论")
    service.add_member(thread["thread_id"], "agent_c", actor="agent_b",
                       role_id="frontend_engineer")
    service.post(thread["thread_id"], "agent_b", "@agent_c 请看下页面",
                 mentions=["agent_c"])
    agent = _ThinkAgent("小希", [
        json.dumps({"actions": [
            {"type": "project_read", "parameters": {
                "path": "index.html", "start_line": 1, "max_lines": 20}},
            {"type": "project_read", "parameters": {
                "path": "../outside.txt", "start_line": 1, "max_lines": 5}},
        ]}),
        json.dumps({"post": "页面标题是 Demo，建议补充交互",
                    "mentions": ["agent_b"]}),
    ])
    runtime = SimpleNamespace(
        economy=SimpleNamespace(agent=lambda _aid: agent),
        tasks=TaskStore(db),
    )
    turn = DiscussionTurnRuntime(
        runtime, service,
        thread_id=thread["thread_id"], agent_id="agent_c",
        role_id="frontend_engineer",
        role_prompt=render_discussion_role_prompt(
            ROLES["frontend_engineer"]),
    )
    result = turn.run()
    assert result.ok is True, result.error
    assert result.steps == 2
    assert "页面标题是 Demo" in result.post
    assert result.mentions == ["agent_b"]
    # 第二次 prompt 里必须包含刚读到的文件内容
    assert "hello" in agent.calls[1][0]
    assert "frontend_engineer" in agent.calls[0][1]["system"]
    # 越界读取被拒绝
    assert any(
        (item["output"] or {}).get("ok") is False
        for item in result.reads if "outside" in str(item.get("path")))
    # 只读：工作目录没有多出文件
    assert sorted(path.name for path in workdir.iterdir()) == ["index.html"]
    db.close()


# ------------------------------------------------------------
# Pi Owner: 讨论 outbox + wait 暂停（不完成 Task）
# ------------------------------------------------------------
def test_pi_discussion_outbox_invite_post_wait(tmp_path):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_pi")
    store = TaskStore(db)
    service = _service(db)
    controller_dir = TaskDirectoryManager(tmp_path / "tasks")
    directory = controller_dir.for_task(task.task_id, workdir=workdir)
    directory.ensure()
    service.ensure_task_thread(task.task_id, "agent_b", "页面讨论")
    runtime = SimpleNamespace(
        tasks=store,
        economy=SimpleNamespace(agent=lambda _aid: SimpleNamespace(
            has_brain=True, brain=SimpleNamespace(
                provider="deepseek", model="fake"),
            workspace=SimpleNamespace(
                root=tmp_path / "agent_ws", memory_dir=tmp_path / "memory")),
        ),
        private_working_memory=SimpleNamespace(
            render=lambda *_a, **_k: "",
            read=lambda *_a, **_k: SimpleNamespace(revision=1),
            update=lambda *_a, **_k: (_ for _ in ()).throw(
                AssertionError("no memory update")),
        ),
        private_short_term_memory=SimpleNamespace(render=lambda *_a: ""),
        private_long_term_memory=SimpleNamespace(render_top=lambda *_a: ""),
    )
    # Memory bridge 需要 workspace 具体行为，简单用 fake methods
    (tmp_path / "agent_ws").mkdir()
    (tmp_path / "memory").mkdir()

    class _FakePiClient:
        def __init__(self, **kwargs):
            self.cwd = Path(kwargs["cwd"])
            assert "讨论模式" in str(kwargs.get("system_prompt") or "")

        def run(self, prompt, *, timeout_seconds, should_stop, event_sink):
            outbox = directory.aieos / "discussion-outbox"
            outbox.mkdir(parents=True, exist_ok=True)
            (outbox / "01-invite.json").write_text(json.dumps({
                "action": "invite", "agent_id": "agent_c",
                "role_id": "frontend_engineer"}), encoding="utf-8")
            (outbox / "02-post.json").write_text(json.dumps({
                "action": "post", "content": "大家怎么看布局",
                "mentions": ["agent_c"]}), encoding="utf-8")
            (outbox / "03-wait.json").write_text(
                json.dumps({"action": "wait"}), encoding="utf-8")
            (outbox / "04-bad.json").write_text(
                '{"action":"post","content</arg_key:x><arg_value:x>坏 JSON"}',
                encoding="utf-8")
            events = [
                {"type": "turn_start", "_received_at": 1.0},
                {"type": "message_end", "_received_at": 2.0, "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "已发帖等待回复"}],
                }},
                {"type": "turn_end", "_received_at": 3.0},
                {"type": "agent_settled", "_received_at": 3.1},
            ]
            if event_sink is not None:
                for event in events:
                    event_sink(event)
            from work.pi_rpc import PiRunResult
            return PiRunResult(events=events, exit_code=0)

    import work.pi_runtime as pi_runtime_module
    original = pi_runtime_module.PiRpcClient
    pi_runtime_module.PiRpcClient = _FakePiClient
    try:
        runner = PiWorkRuntime(
            runtime, task,
            task_directory=directory,
            pi_cli_path="fake-pi",
            use_llm_proxy=False,
            work_mode="discussion",
            discussion_service=service,
            discussion_thread_id=service.get_thread_for_task(
                task.task_id)["thread_id"],
            discussion_agents=["agent_b", "agent_c"],
            phase_plan=["discussion"],
        )
        result = runner.run()
    finally:
        pi_runtime_module.PiRpcClient = original

    assert result.waiting_discussion is True, result.error
    assert result.ok is False
    assert store.get(task.task_id).status == TaskStatus.IN_PROGRESS
    state = json.loads(
        (directory.aieos / "work_state.json").read_text("utf-8"))
    assert state["status"] == "waiting_discussion"
    warnings = state.get("discussion_warnings") or []
    assert any(
        item.get("file") == "04-bad.json"
        and item.get("error") == "invalid_json"
        for item in warnings
    )
    thread = service.get_thread_for_task(task.task_id)
    posts = service.list_posts(thread["thread_id"])
    assert [post["author_agent"] for post in posts] == ["agent_b"]
    assert service.get_member(thread["thread_id"], "agent_c") is not None
    wakes = service.pending_member_wakes()
    assert [item["agent_id"] for item in wakes] == ["agent_c"]
    db.close()


# ------------------------------------------------------------
# Controller: 成员 @ 唤醒 + Owner 等待恢复
# ------------------------------------------------------------
def test_controller_member_post_notifies_waiting_owner(tmp_path):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_ctrl")
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "讨论")
    service.add_member(thread["thread_id"], "agent_c", actor="agent_b",
                       role_id="frontend_engineer")
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": SimpleNamespace(name="小希", has_brain=True),
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db),
        communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        pi_work_agents=["agent_b"],
        discussion_service=service,
        task_root=tmp_path / "tasks",
    )
    try:
        controller._discussion_waiting[task.task_id] = thread["thread_id"]
        called = []
        controller._resume_discussion_task = (
            lambda task_id, thread_id: called.append((task_id, thread_id)) or True)
        # 任何成员回帖（不需要 @ Owner）都会直接通知等待中的 Owner。
        service.post(thread["thread_id"], "agent_c", "我建议保留现有结构",
                     mentions=[])
        assert called == [(task.task_id, thread["thread_id"])]
    finally:
        controller.close()
        db.close()


def test_controller_discussion_wake_invite_self_wake_and_interrupt(tmp_path, monkeypatch):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_wake_sched")
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "讨论")
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": SimpleNamespace(name="小希", has_brain=True),
        "agent_d": SimpleNamespace(name="小迪", has_brain=True),
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c", "agent_d"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db),
        communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        pi_work_agents=["agent_b"],
        discussion_service=service,
        task_root=tmp_path / "tasks",
        alarms_enabled=True,
    )
    try:
        controller.alarm_service.stop()  # 测试只检查闹钟写入/手动触发，停后台线程避免内存库并发
        # 邀请 → 立即到期 discussion alarm
        service.add_member(thread["thread_id"], "agent_c", actor="agent_b")
        alarms = [a for a in controller.alarm_service.store.list_for_agent("agent_c")
                  if a.kind == "discussion"]
        assert len(alarms) == 1
        assert alarms[0].context["thread_id"] == thread["thread_id"]
        assert alarms[0].context["trigger"] == "invite"

        # 任务讨论区 @ 非成员 → 自动成为参与者 + 信箱消息 + 立即讨论唤醒
        service.post(thread["thread_id"], "agent_b", "@小迪 来看看",
                     mentions=["agent_d"])
        member = service.get_member(thread["thread_id"], "agent_d")
        assert member and member["state"] == "active"
        assert int(member["recap_pending"]) == 1
        alarms_d = [a for a in controller.alarm_service.store.list_for_agent("agent_d")
                    if a.kind == "discussion"]
        assert len(alarms_d) == 1 and alarms_d[0].context["trigger"] == "mention"

        # 参与者自设下次讨论唤醒：复用 agent_alarms
        result = service.schedule_self_wake(
            thread["thread_id"], "agent_c", 120, reason="晚点再看")
        assert result["ok"] is True
        alarms_c = [a for a in controller.alarm_service.store.list_for_agent("agent_c")
                    if a.kind == "discussion"]
        assert len(alarms_c) == 1
        assert alarms_c[0].context["trigger"] == "self"
        assert alarms_c[0].dedupe_key == (
            f"discussion:{thread['thread_id']}:agent_c")

        # 任务中断 → 讨论区 paused、取消所有讨论闹钟、禁止发帖/@/自设唤醒
        service.pause_task_thread(task.task_id)
        assert service.get_thread(thread["thread_id"])["status"] == "paused"
        remaining = [
            a for a in controller.alarm_service.store.list_active_by_kind("discussion")
            if a.context.get("thread_id") == thread["thread_id"]
        ]
        assert remaining == []
        try:
            service.post(thread["thread_id"], "agent_c", "还能说吗")
            raise AssertionError("paused thread must reject post")
        except ValueError as exc:
            assert "暂停" in str(exc)
        denied = service.schedule_self_wake(
            thread["thread_id"], "agent_c", 60)
        assert denied["ok"] is False and denied["error"] == "discussion_not_open"

        # 续跑/返工重新开启：epoch+1，旧历史保留，重新允许设置唤醒
        reopened = service.reopen_task_thread(task.task_id)
        assert reopened["status"] == "open"
        assert int(reopened["epoch"]) == 2
        assert service.post(thread["thread_id"], "agent_c", "继续讨论")["seq"] >= 1
        ok = service.schedule_self_wake(thread["thread_id"], "agent_c", 60)
        assert ok["ok"] is True

        # 完成关闭 → 历史可读，不能再设置/发帖
        service.close_task_thread(task.task_id)
        assert service.get_thread(thread["thread_id"])["status"] == "closed"
        assert service.schedule_self_wake(
            thread["thread_id"], "agent_c", 60)["ok"] is False
        assert "历史帖子" or True
        assert service.list_posts(thread["thread_id"])
    finally:
        controller.close()
        db.close()


def test_discussion_context_recap_ack_and_nonparticipant_not_pushed(tmp_path):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_ctx")
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "页面讨论")
    service.add_member(thread["thread_id"], "agent_c", actor="agent_b",
                       role_id="frontend_engineer")
    service.post(thread["thread_id"], "agent_b", "@小希 第一轮问题",
                 mentions=["agent_c"])
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": SimpleNamespace(name="小希", has_brain=True),
        "agent_d": SimpleNamespace(name="小迪", has_brain=True),
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c", "agent_d"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db),
        communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=["agent_b"],
        discussion_service=service, task_root=tmp_path / "tasks",
    )
    try:
        # 非参与者只看到主题概览，不会自动收到帖子正文
        other = controller._discussion_context_for_agent("agent_d")
        assert other["ack"] == []
        assert "生活区" in other["text"] and "工作区" in other["text"]
        assert "页面讨论" in other["text"]  # 只给标题/状态
        assert "第一轮问题" not in other["text"]
        assert "做一个页面并在讨论区征求意见" not in other["text"]
        assert "未参与的工作区主题这里只显示标题" in other["text"]
        assert "任务说明和帖子正文" in other["text"]

        # 被邀请的参与者首次唤醒：历史回顾 + @ 未读 + 任务说明
        ctx = controller._discussion_context_for_agent("agent_c")
        assert ctx["text"]
        assert "第一轮问题" in ctx["text"]
        assert "页面讨论" in ctx["text"]
        assert "task_ctx" in ctx["text"]
        assert "当前任务说明（仅参与者可见，只读）：" in ctx["text"]
        assert "做一个页面并在讨论区征求意见" in ctx["text"]
        assert ctx["ack"] and ctx["ack"][0]["thread_id"] == thread["thread_id"]

        # 成功消费后推进已见/epoch，不再重复整段回顾
        controller._discussion_ack_for_agent("agent_c", ctx["ack"])
        member = service.get_member(thread["thread_id"], "agent_c")
        assert int(member["last_seen_seq"]) >= 1
        assert int(member["seen_epoch"]) == 1
        assert int(member["recap_pending"]) == 0
        again = controller._discussion_context_for_agent("agent_c")
        assert again["ack"] == []
        assert "第一轮问题" not in again["text"]

        # 任务中断后重新开启：epoch+1 → 首次唤醒得到续接回顾
        service.pause_task_thread(task.task_id)
        service.reopen_task_thread(task.task_id)
        recap = controller._discussion_context_for_agent("agent_c")
        assert "重新开启" in recap["text"]
        assert "第一轮问题" in recap["text"]
        assert recap["ack"][0]["epoch"] == 2
        controller._discussion_ack_for_agent("agent_c", recap["ack"])
        after = controller._discussion_context_for_agent("agent_c")
        assert after["ack"] == []
        assert "第一轮问题" not in after["text"]
    finally:
        controller.close()
        db.close()


def test_discussion_wake_run_posts_and_acks_context(tmp_path):
    """统一 Life wake 运行：讨论参与者被唤醒、看到上下文、回帖并推进游标。"""
    from core.alarm import WakeupEvent

    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_unified")
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "统一唤醒")
    service.add_member(thread["thread_id"], "agent_c", actor="agent_b")
    service.post(thread["thread_id"], "agent_b", "@小希 请回帖",
                 mentions=["agent_c"])
    member_agent = _ThinkAgent("小希", [json.dumps({"actions": [{
        "type": "discussion_post",
        "thread_id": thread["thread_id"],
        "content": "统一唤醒收到，我来回复",
        "mentions": ["agent_b"],
    }]})])
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": member_agent,
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db),
        communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=["agent_b"],
        discussion_service=service, task_root=tmp_path / "tasks",
        alarms_enabled=True,
    )
    try:
        controller.alarm_service.stop()
        event = WakeupEvent(
            wakeup_id="wake_disc_test", agent_id="agent_c",
            kind="discussion", reason="你被拉入讨论",
            instruction="查看讨论区并回复",
            context={"thread_id": thread["thread_id"],
                     "task_id": task.task_id, "trigger": "mention", "seq": 1})
        result = controller._life_wake.run_alarm(event)
        assert result.outcome == "replied", result.summary
        prompt = member_agent.calls[0][0]
        assert "讨论区" in prompt
        assert "请回帖" in prompt
        posts = service.list_posts(thread["thread_id"])
        assert any(p["author_agent"] == "agent_c"
                   and "统一唤醒收到" in p["content"] for p in posts)
        member = service.get_member(thread["thread_id"], "agent_c")
        assert int(member["last_seen_seq"]) >= 1
    finally:
        controller.close()
        db.close()


# ------------------------------------------------------------
# Public forum via Life tools + wake
# ------------------------------------------------------------
def test_discussion_post_limit_visible_to_agents(tmp_path):
    db = create_memory_database()
    service = DiscussionService(db, max_posts_per_thread=10)
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": SimpleNamespace(name="小希", has_brain=True),
        "agent_d": SimpleNamespace(name="小迪", has_brain=True),
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c", "agent_d"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db),
        communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=[],
        discussion_service=service, task_root=tmp_path / "tasks",
    )
    try:
        tools = controller._life_tools()
        created = tools.discussion_create("agent_b", "满帖主题")
        assert created["ok"] is True
        tid = created["thread"]["thread_id"]
        assert created["thread"]["post_count"] == 0
        assert created["thread"]["max_posts"] == 10
        assert created["thread"]["is_full"] is False

        for index in range(10):
            author = "agent_c" if index == 5 else "agent_b"
            posted = tools.discussion_post(
                author, tid, f"帖子 {index}", [])
            assert posted["ok"] is True

        listing = tools.discussion_list("agent_b", 10, "life")
        entry = next(
            item for item in listing["threads"]
            if item["thread_id"] == tid)
        assert entry["post_count"] == 10
        assert entry["max_posts"] == 10
        assert entry["posts_remaining"] == 0
        assert entry["is_full"] is True
        assert entry["can_post"] is False

        read = tools.discussion_read("agent_d", tid, 10)
        assert read["ok"] is True
        assert read["is_full"] is True
        assert read["post_count"] == 10
        assert read["thread"]["is_full"] is True
        assert "10/10" in read["rendered"]
        assert "已满" in read["rendered"]
        assert "discussion_create" in read["rendered"]

        forum_listing = tools.forum_list("agent_c", 5)
        assert forum_listing["threads"][0]["is_full"] is True
        assert forum_listing["threads"][0]["can_post"] is False
        forum_read = tools.forum_read("agent_c", tid, 5)
        assert forum_read["is_full"] is True

        denied = tools.discussion_post("agent_c", tid, "还能回吗", [])
        assert denied["ok"] is False
        assert denied["error"] == "thread_posts_full"
        assert "10/10" in denied["message"]
        assert "discussion_create" in denied["message"]
        assert service.post_stats(tid)["post_count"] == 10

        overview = controller._discussion_context_for_agent("agent_d")
        assert "帖子:10/10（已满）" in overview["text"]
        assert "is_full=true 时不要再 discussion_post" in overview["text"]
        participant = controller._discussion_context_for_agent("agent_b")
        assert "本主题帖子已满" in participant["text"]
        assert "帖子: 10/10" in participant["text"]
        assert "不要再使用 discussion_post 回帖" in participant["text"]

        # Service 层错误信息也带配额与替代动作
        try:
            service.post(tid, "agent_c", "越界")
            raise AssertionError("full thread should reject direct post")
        except ValueError as exc:
            assert "已达上限" in str(exc)
            assert "10/10" in str(exc)
            assert "discussion_create" in str(exc)
    finally:
        controller.close()
        db.close()


def test_pi_discussion_outbox_skips_post_when_thread_full(tmp_path):
    db = create_memory_database()
    service = DiscussionService(db, max_posts_per_thread=10)
    thread = service.create_life_thread("agent_b", "满帖主题")
    tid = thread["thread_id"]
    for index in range(10):
        service.post(tid, "agent_b", f"p{index}")
    service.add_member(tid, "agent_c", actor="agent_b")
    outbox = PiDiscussionOutbox(tmp_path / "aieos")
    outbox.pending.mkdir(parents=True, exist_ok=True)
    (outbox.pending / "01-post.json").write_text(
        json.dumps({"action": "post", "content": "再多说一句"}),
        encoding="utf-8")
    (outbox.pending / "02-wait.json").write_text(
        json.dumps({"action": "wait"}), encoding="utf-8")

    outcome = outbox.drain(service, thread_id=tid, actor="agent_b")

    assert outcome["errors"] == []
    assert outcome["wait"] is True
    assert any(
        item.get("action") == "post"
        and item.get("error") == "thread_posts_full"
        for item in outcome["warnings"])
    assert any(
        item.get("file") == "01-post.json"
        for item in outcome["skipped"])
    assert service.post_stats(tid)["post_count"] == 10
    db.close()


def test_public_forum_life_tools_and_wake(tmp_path):
    db = create_memory_database()
    service = _service(db)
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": SimpleNamespace(name="小希", has_brain=True),
        "agent_d": SimpleNamespace(name="小迪", has_brain=True),
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c", "agent_d"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db),
        communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=[],
        discussion_service=service, task_root=tmp_path / "tasks")
    try:
        tools = controller._life_tools()
        created = tools.forum_thread_create("agent_b", "开放讨论")
        assert created["ok"] is True
        tid = created["thread"]["thread_id"]
        posted = tools.forum_post("agent_b", tid, "@agent_d 来看看",
                                  ["agent_d"])
        assert posted["ok"] is True
        listing = tools.forum_list("agent_c", 5)
        assert listing["ok"] is True and listing["threads"][0]["thread_id"] == tid
        read = tools.forum_read("agent_c", tid, 10)
        assert read["ok"] is True and "@agent_d" in read["rendered"]
        assert "forum_list" in LIFE_ACTIONS
        assert LifePolicy().allows("forum_post")
        wakes = service.pending_member_wakes()
        assert any(item["agent_id"] == "agent_d" and item["scope"] == "life"
                   for item in wakes)
    finally:
        controller.close()
        db.close()


def test_nonparticipant_life_tools_can_view_and_reply_then_joins(tmp_path):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_viewer")
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "围观讨论")
    service.post(thread["thread_id"], "agent_b", "有人想参与吗")
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": SimpleNamespace(name="小希", has_brain=True),
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db), communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=["agent_b"],
        discussion_service=service, task_root=tmp_path / "tasks",
    )
    try:
        tools = controller._life_tools()
        # 未参与者只看到主题概览，帖子正文不自动进入上下文
        view = controller._discussion_context_for_agent("agent_c")
        assert view["ack"] == []
        assert "围观讨论" in view["text"]
        assert "有人想参与吗" not in view["text"]
        listing = tools.discussion_list("agent_c", 10)
        assert listing["ok"] is True
        assert listing["threads"][0]["thread_id"] == thread["thread_id"]
        assert listing["threads"][0]["participant"] is False
        read = tools.discussion_read("agent_c", thread["thread_id"], 10)
        assert read["ok"] is True and "有人想参与吗" in read["rendered"]
        assert service.get_member(thread["thread_id"], "agent_c") is None
        # 非参与者不能读任务工作目录
        assert tools.project_read(
            "agent_c", thread["thread_id"], "index.html")["ok"] is False
        # 主动回帖后自动成为参与者
        posted = tools.discussion_post(
            "agent_c", thread["thread_id"], "我也来看看", [])
        assert posted["ok"] is True
        member = service.get_member(thread["thread_id"], "agent_c")
        assert member["state"] == "active"
        assert int(member["recap_pending"]) == 0
        # 加入后可以只读工作目录
        project = tools.project_read(
            "agent_c", thread["thread_id"], "index.html")
        assert project["ok"] is True and "hello" in project["content"]
    finally:
        controller.close()
        db.close()


def test_unified_wake_reads_image_and_posts(tmp_path):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_img")
    (workdir / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "看图讨论")
    service.add_member(thread["thread_id"], "agent_c", actor="agent_b")
    service.post(thread["thread_id"], "agent_b", "@小希 看截图",
                 mentions=["agent_c"])

    class _ImageThinkAgent(_ThinkAgent):
        brain = SimpleNamespace(
            settings=SimpleNamespace(supports_image_input=True))

    member_agent = _ImageThinkAgent("小希", [
        json.dumps({"actions": [{
            "type": "project_read_image",
            "thread_id": thread["thread_id"],
            "path": "shot.png",
        }]}),
        json.dumps({"actions": [{
            "type": "discussion_post",
            "thread_id": thread["thread_id"],
            "content": "看到截图了",
            "mentions": ["agent_b"],
        }]}),
    ])
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": member_agent,
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db), communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=["agent_b"],
        discussion_service=service, task_root=tmp_path / "tasks",
        alarms_enabled=True,
    )
    try:
        controller.alarm_service.stop()
        from core.alarm import WakeupEvent
        event = WakeupEvent(
            wakeup_id="wake_img", agent_id="agent_c", kind="discussion",
            reason="被 @", instruction="看图回复",
            context={"thread_id": thread["thread_id"],
                     "task_id": task.task_id, "trigger": "mention", "seq": 1})
        result = controller._life_wake.run_alarm(event)
        assert result.outcome == "replied", result.summary
        # 第二次模型调用用多模态 content parts 携带图片
        second_prompt = member_agent.calls[1][0]
        assert isinstance(second_prompt, list)
        parts = second_prompt[0]["content"]
        assert any(part.get("type") == "image_url" for part in parts)
        assert "data:image" not in json.dumps(
            result.detail.get("reads") or [], ensure_ascii=False)
        posts = service.list_posts(thread["thread_id"])
        assert any("看到截图了" in p["content"] for p in posts)
    finally:
        controller.close()
        db.close()


def test_life_cycle_alarm_created_and_runs_alongside_discussion(tmp_path):
    db = create_memory_database()
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
    }
    resolved_agent = SimpleNamespace(
        raw={"life": {"enabled": True, "wake_on_alarm": True}},
        system_prompt="你是小博。",
    )
    front = SimpleNamespace(raw={}, system_prompt="你是小艾。")
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db),
        communication=None,
        resolved_config=SimpleNamespace(
            agent=lambda aid: resolved_agent if aid == "agent_b" else front),
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=[],
        task_root=tmp_path / "tasks", alarms_enabled=True,
    )
    try:
        controller.alarm_service.stop()
        cycles = controller.alarm_service.store.list_active_by_kind("life_cycle")
        assert len(cycles) == 1
        assert cycles[0].agent_id == "agent_b"
        assert cycles[0].interval_seconds == 300
        assert cycles[0].reason == "生活层周期唤醒"
        assert cycles[0].instruction == "当前状态：生活层周期唤醒"
        assert "no_op" not in cycles[0].instruction
        assert "查看" not in cycles[0].instruction
        legacy_id = cycles[0].alarm_id
        with db.transaction() as conn:
            conn.execute(
                "UPDATE agent_alarms SET instruction = ? WHERE alarm_id = ?",
                ("生活层循环闹钟：查看消息；没有需要处理的事情可以 no_op。",
                 legacy_id))
        controller._sync_life_cycle_alarms()
        updated = controller.alarm_service.store.get(legacy_id)
        assert updated is not None
        assert updated.status == "ACTIVE"
        assert updated.instruction == "当前状态：生活层周期唤醒"
        # 讨论自设唤醒与生活循环闹钟同时存在，不互相压制
        service = DiscussionService(db)
        task, workdir = _task(db, tmp_path, task_id="task_cycle")
        thread = service.ensure_task_thread(task.task_id, "agent_b", "生活并行")
        service.bind_wake_hooks(scheduler=controller._schedule_discussion_wake)
        result = service.schedule_self_wake(thread["thread_id"], "agent_b", 120)
        assert result["ok"] is True
        kinds = {a.kind for a in controller.alarm_service.store.list_for_agent("agent_b")}
        assert {"life_cycle", "discussion"} <= kinds
    finally:
        controller.close()
        db.close()


def test_controller_interrupt_pause_and_cancel_discussion_alarms(tmp_path):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_int")
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "中断讨论")
    service.add_member(thread["thread_id"], "agent_c", actor="agent_b")
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": SimpleNamespace(name="小希", has_brain=True),
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db), communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=["agent_b"],
        discussion_service=service, task_root=tmp_path / "tasks",
        alarms_enabled=True,
    )
    try:
        controller.alarm_service.stop()
        assert service.schedule_self_wake(
            thread["thread_id"], "agent_c", 60)["ok"] is True
        job = WorkJob(
            job_id="job_interrupt", human_text="", task_id=task.task_id,
            status="RUNNING", stop_mode="interrupt")
        controller._finish_cancelled(job, task.task_id)
        assert controller._is_live(task.task_id) is False
        assert service.get_thread(thread["thread_id"])["status"] == "paused"
        active = [
            a for a in controller.alarm_service.store.list_active_by_kind("discussion")
            if a.context.get("thread_id") == thread["thread_id"]
        ]
        assert active == []
        # 中断后不能发帖、不能 @、不能设下次唤醒
        try:
            service.post(thread["thread_id"], "agent_c", "@agent_b 还在吗",
                         mentions=["agent_b"])
            raise AssertionError("paused thread must reject post")
        except ValueError as exc:
            assert "暂停" in str(exc)
        assert service.schedule_self_wake(
            thread["thread_id"], "agent_c", 60)["ok"] is False
    finally:
        controller.close()
        db.close()


def test_interrupt_pauses_discussion_immediately_before_owner_finishes(tmp_path):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_int_imm")
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "立即暂停")
    service.add_member(thread["thread_id"], "agent_c", actor="agent_b")
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": SimpleNamespace(name="小希", has_brain=True),
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db), communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=["agent_b"],
        discussion_service=service, task_root=tmp_path / "tasks",
        alarms_enabled=True,
    )
    try:
        controller.alarm_service.stop()
        assert service.schedule_self_wake(
            thread["thread_id"], "agent_c", 60)["ok"] is True
        target = WorkJob(
            job_id="job_run", human_text="", status=JobStatus.RUNNING,
            task_id=task.task_id, leader="agent_b")
        with controller._lock:
            controller._jobs[target.job_id] = target
        request = WorkJob(job_id="job_front", human_text="先暂停")
        decision = SimpleNamespace(task_id=task.task_id, reply="")
        controller._interrupt_work(request, decision)
        # Owner 还在当前步骤里：讨论区已经立即暂停、所有讨论闹钟已取消
        assert target.status == JobStatus.CANCELLING
        assert service.get_thread(thread["thread_id"])["status"] == "paused"
        assert [
            a for a in controller.alarm_service.store.list_active_by_kind(
                "discussion")
            if a.context.get("thread_id") == thread["thread_id"]
        ] == []
        # 之后 Owner 结束当前步骤
        controller._finish_cancelled(target, task.task_id)
        assert target.status == JobStatus.INTERRUPTED
    finally:
        controller.close()
        db.close()


def test_interrupt_waiting_discussion_job_stops_immediately(tmp_path):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_wait_int")
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "等待中断")
    service.add_member(thread["thread_id"], "agent_c", actor="agent_b")
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": SimpleNamespace(name="小希", has_brain=True),
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db), communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=["agent_b"],
        discussion_service=service, task_root=tmp_path / "tasks",
        alarms_enabled=True,
    )
    try:
        controller.alarm_service.stop()
        assert service.schedule_self_wake(
            thread["thread_id"], "agent_c", 60)["ok"] is True
        target = WorkJob(
            job_id="job_wait", human_text="", status=JobStatus.WAITING_DISCUSSION,
            task_id=task.task_id, leader="agent_b")
        with controller._lock:
            controller._jobs[target.job_id] = target
            controller._discussion_waiting[task.task_id] = thread["thread_id"]
        request = WorkJob(job_id="job_front", human_text="先暂停")
        decision = SimpleNamespace(task_id=task.task_id, reply="")
        controller._interrupt_work(request, decision)
        assert target.status == JobStatus.INTERRUPTED
        assert target.stop_mode == "interrupt"
        assert task.task_id not in controller._discussion_waiting
        assert service.get_thread(thread["thread_id"])["status"] == "paused"
        assert [
            a for a in controller.alarm_service.store.list_active_by_kind(
                "discussion")
            if a.context.get("thread_id") == thread["thread_id"]
        ] == []
        assert service.schedule_self_wake(
            thread["thread_id"], "agent_c", 60)["ok"] is False
    finally:
        controller.close()
        db.close()


def test_inflight_discussion_wake_cancelled_when_thread_pauses_mid_call(tmp_path):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_mid_pause")
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "中途暂停")
    service.add_member(thread["thread_id"], "agent_c", actor="agent_b")
    service.post(thread["thread_id"], "agent_b", "@小希 看下",
                 mentions=["agent_c"])

    class _PauseDuringCallAgent(_ThinkAgent):
        def __init__(self, name, service, task_id, responses):
            super().__init__(name, responses)
            self._service = service
            self._task_id = task_id
            self._paused_once = False

        def think(self, prompt, **kwargs):
            if not self._paused_once:
                self._paused_once = True
                self._service.pause_task_thread(self._task_id)
            return super().think(prompt, **kwargs)

    member_agent = _PauseDuringCallAgent("小希", service, task.task_id, [
        json.dumps({"actions": [{
            "type": "discussion_post",
            "thread_id": thread["thread_id"],
            "content": "暂停后不应发出的帖子",
        }]}),
        json.dumps({"actions": []}),
    ])
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": member_agent,
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db), communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=["agent_b"],
        discussion_service=service, task_root=tmp_path / "tasks",
        alarms_enabled=True,
    )
    try:
        controller.alarm_service.stop()
        from core.alarm import WakeupEvent
        event = WakeupEvent(
            wakeup_id="wake_mid", agent_id="agent_c", kind="discussion",
            reason="被 @", instruction="回复",
            context={"thread_id": thread["thread_id"],
                     "task_id": task.task_id, "trigger": "mention", "seq": 1})
        result = controller._life_wake.run_alarm(event)
        assert result.outcome == "cancelled", result.summary
        assert len(member_agent.calls) == 1
        posts = service.list_posts(thread["thread_id"])
        assert all("不应发出" not in p["content"] for p in posts)
        # 取消的 run 不推进已见游标
        member = service.get_member(thread["thread_id"], "agent_c")
        assert int(member["last_seen_seq"]) == 0
    finally:
        controller.close()
        db.close()


def test_life_and_work_boards_create_list_visibility_and_readonly_paused(tmp_path):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_boards")
    service = _service(db)
    work_thread = service.ensure_task_thread(task.task_id, "agent_b", "任务讨论")
    service.post(work_thread["thread_id"], "agent_b", "任务内的问题")
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": SimpleNamespace(name="小希", has_brain=True),
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db), communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=["agent_b"],
        discussion_service=service, task_root=tmp_path / "tasks",
    )
    try:
        tools = controller._life_tools()
        # 任何 Agent 都能在生活区创建自己的主题
        created = tools.discussion_create("agent_c", "周末聊什么")
        assert created["ok"] is True
        life_thread = created["thread"]
        assert life_thread["board"] == "life"
        assert life_thread["scope"] == "life"
        assert life_thread["participant"] is True
        lid = life_thread["thread_id"]
        assert service.get_member(lid, "agent_c")["state"] == "active"

        # 分区列表：life 只含生活区，work 只含任务讨论，all 都含
        life = tools.discussion_list("agent_b", 20, "life")
        assert [t["thread_id"] for t in life["threads"]] == [lid]
        assert all(t["board"] == "life" for t in life["threads"])
        work = tools.discussion_list("agent_b", 20, "work")
        assert [t["thread_id"] for t in work["threads"]] == [
            work_thread["thread_id"]]
        assert work["threads"][0]["board"] == "work"
        assert work["threads"][0]["task_id"] == task.task_id
        assert work["threads"][0]["participant"] is True
        all_threads = tools.discussion_list("agent_d" if False else "agent_b")
        assert {t["thread_id"] for t in all_threads["threads"]} == {
            lid, work_thread["thread_id"]}
        # 非参与者可主动查看生活区和工作区
        read_life = tools.discussion_read("agent_b", lid, 10)
        assert read_life["ok"] is True and read_life["participant"] is False
        owner_read = tools.discussion_read("agent_c", lid, 10)
        assert owner_read["ok"] is True and owner_read["participant"] is True
        read_work = tools.discussion_read("agent_c", work_thread["thread_id"], 10)
        assert read_work["ok"] is True
        assert "任务内的问题" in read_work["rendered"]
        assert read_work["participant"] is False
        # 非参与者回帖后自动加入
        replied = tools.discussion_post(
            "agent_c", work_thread["thread_id"], "我也来说一句", [])
        assert replied["ok"] is True
        assert service.get_member(
            work_thread["thread_id"], "agent_c")["state"] == "active"

        # 任务中断（paused）/关闭（closed）后仍在工作区可见但只读
        service.pause_task_thread(task.task_id)
        work2 = tools.discussion_list("agent_b", 20, "work")
        assert work2["threads"][0]["status"] == "paused"
        assert work2["threads"][0]["can_post"] is False
        denied = tools.discussion_post(
            "agent_b", work_thread["thread_id"], "暂停后不能发", [])
        assert denied["ok"] is False
        service.close_task_thread(task.task_id)
        work3 = tools.discussion_list("agent_b", 20, "work")
        assert work3["threads"][0]["status"] == "closed"
        assert work3["threads"][0]["can_post"] is False
        assert tools.discussion_read(
            "agent_b", work_thread["thread_id"], 10)["ok"] is True

        # 旧 forum_* 别名指向生活区；UI API 分区/详情支持任意区
        forum_life = tools.forum_list("agent_b", 10)
        assert [t["thread_id"] for t in forum_life["threads"]] == [lid]
        x = tools.forum_thread_create("agent_b", "另一个生活主题")
        assert x["ok"] is True and x["thread"]["scope"] == "life"
        api_life = controller.forum_list("life")
        assert any(t["thread_id"] == lid for t in api_life["threads"])
        assert all(t["board"] == "life" for t in api_life["threads"])
        api_work = controller.forum_list("work")
        assert api_work["threads"][0]["thread_id"] == work_thread["thread_id"]
        assert api_work["threads"][0]["board"] == "work"
        assert api_work["threads"][0]["can_post"] is False
        detail = controller.forum_detail(work_thread["thread_id"])
        assert detail["ok"] is True
        assert detail["thread"]["board"] == "work"
        detail_life = controller.forum_detail(lid)
        assert detail_life["ok"] is True
        assert detail_life["thread"]["board"] == "life"
    finally:
        controller.close()
        db.close()


def test_disabled_or_archived_agents_are_not_invited_or_mentioned(tmp_path):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_unavailable")
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "不可用校验")
    directory = TaskDirectoryManager(tmp_path / "tasks").for_task(
        task.task_id, workdir=workdir)
    directory.ensure()
    outbox_dir = directory.aieos / "discussion-outbox"
    outbox_dir.mkdir(parents=True, exist_ok=True)
    (outbox_dir / "01-invite-f.json").write_text(json.dumps({
        "action": "invite", "agent_id": "agent_f",
        "role_id": "generalist"}), encoding="utf-8")
    (outbox_dir / "02-invite-c.json").write_text(json.dumps({
        "action": "invite", "agent_id": "agent_c",
        "role_id": "frontend_engineer"}), encoding="utf-8")
    (outbox_dir / "03-post.json").write_text(json.dumps({
        "action": "post",
        "content": "请各位发言，包含不可用的 agent_f 也不应被 @",
        "mentions": ["agent_f", "agent_c", "agent_a"],
    }), encoding="utf-8")
    (outbox_dir / "04-wait.json").write_text(
        json.dumps({"action": "wait"}), encoding="utf-8")

    outbox = PiDiscussionOutbox(directory.aieos)
    outcome = outbox.drain(
        service, thread_id=thread["thread_id"], actor="agent_b",
        valid_agents=["agent_b", "agent_c", "agent_d", "agent_e", "agent_o"],
    )
    assert outcome["errors"] == []
    assert outcome["wait"] is True
    # agent_f 的邀请被跳过（非致命），不成为成员
    assert len(outcome["skipped"]) == 1
    assert outcome["skipped"][0]["agent_id"] == "agent_f"
    assert service.get_member(thread["thread_id"], "agent_f") is None
    # Front / 已停用 Agent 不在 mention 中；可用 agent_c 正常被 @
    assert service.get_member(thread["thread_id"], "agent_a") is None
    assert service.get_member(thread["thread_id"], "agent_c")["state"] == "active"
    post = service.list_posts(thread["thread_id"])[-1]
    assert post["mentions"] == ["agent_c"]
    assert "agent_f" in post["content"]  # 正文仍可提到它，只是不 @ 不唤醒
    warnings = outcome["warnings"]
    assert any(item.get("action") == "invite" and item["agent_id"] == "agent_f"
               for item in warnings)
    assert any(item.get("action") == "post"
               and item["ignored_mentions"] == ["agent_f", "agent_a"]
               for item in warnings)
    # 被跳过的邀请文件进入 skipped，不进入 failed；合法邀请/发帖进入 sent
    assert (outbox.skipped / "01-invite-f.json").exists()
    assert not (outbox.failed / "01-invite-f.json").exists()
    assert (outbox.sent / "02-invite-c.json").exists()
    assert (outbox.sent / "03-post.json").exists()
    db.close()


def test_controller_eligible_agents_and_pi_prompt_exclude_disabled_and_front(tmp_path):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_elig")
    service = _service(db)
    service.ensure_task_thread(task.task_id, "agent_b", "可用名单")
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": SimpleNamespace(name="小希", has_brain=True),
        "agent_d": SimpleNamespace(name="小迪", has_brain=True),
        "agent_e": SimpleNamespace(name="小伊", has_brain=True),
        "agent_f": SimpleNamespace(name="小肥鱼", has_brain=True),
        "agent_o": SimpleNamespace(name="小欧", has_brain=True),
    }
    runtime = SimpleNamespace(
        directory=_Directory(
            ["agent_a", "agent_b", "agent_c", "agent_d", "agent_e",
             "agent_f", "agent_o"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db), communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=["agent_b"],
        discussion_service=service, task_root=tmp_path / "tasks",
    )
    try:
        controller.disabled_agents.add("agent_f")
        controller.archived_agents.add("agent_f")
        eligible = controller._discussion_eligible_agents()
        assert eligible == [
            "agent_b", "agent_c", "agent_d", "agent_e", "agent_o"]
        tools = controller._life_tools()
        thread = service.get_thread_for_task(task.task_id)
        denied = tools.discussion_post(
            "agent_b", thread["thread_id"], "不能 @ 他们",
            ["agent_f", "agent_a"])
        assert denied["ok"] is False
        assert "agents_unavailable" in denied["error"]
        assert "agent_f" in denied["error"] and "agent_a" in denied["error"]
        assert service.get_member(thread["thread_id"], "agent_f") is None
        assert service.get_member(thread["thread_id"], "agent_a") is None
        ok = tools.discussion_post(
            "agent_b", thread["thread_id"], "正常 @", ["agent_c"])
        assert ok["ok"] is True
        assert service.get_member(
            thread["thread_id"], "agent_c")["state"] == "active"

        # Pi Owner prompt 明确给出可用 Agent 名单，不再把 agent_f / Front 当可邀请对象
        runner = controller._pi_runner(task, role_prompt="ROLE")
        assert runner.discussion_agents == tuple(eligible)
        prompt = runner._discussion_system_prompt()
        assert "可邀请 / @ 参与讨论的可用 Agent" in prompt
        available_line = prompt.split(
            "可邀请 / @ 参与讨论的可用 Agent")[1].split("\n", 1)[0]
        assert "agent_c, agent_d, agent_e, agent_o" in available_line
        assert "agent_f" not in available_line
        assert "agent_a" not in available_line
        assert "已停用、归档或 Front Agent 不在可用列表中" in prompt
    finally:
        controller.close()
        db.close()


def test_life_discussion_mention_emits_inbox_event_not_wake(tmp_path):
    db = create_memory_database()
    service = _service(db)
    thread = service.create_life_thread("agent_b", "生活区提及只进信箱")
    wakes = []
    mentions = []
    service.bind_wake_hooks(
        scheduler=lambda event: wakes.append(dict(event)) or {"ok": True},
        mention_inbox=lambda event: mentions.append(dict(event)) or {"ok": True},
    )

    post = service.post(
        thread["thread_id"], "agent_b", "@小迪 来聊天", mentions=["agent_d"])

    assert wakes == []
    assert len(mentions) == 1
    event = mentions[0]
    assert event["agent_id"] == "agent_d"
    assert event["thread_id"] == thread["thread_id"]
    assert event["post_id"] == post["post_id"]
    assert event["seq"] == post["seq"]
    assert event["scope"] == "life"
    assert event["author_agent"] == "agent_b"
    assert "来聊天" in event["content"]
    db.close()


def test_task_discussion_mention_emits_inbox_and_immediate_wake(tmp_path):
    db = create_memory_database()
    task, _workdir = _task(db, tmp_path, task_id="task_mention_inbox")
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "工作区提及")
    wakes = []
    mentions = []
    service.bind_wake_hooks(
        scheduler=lambda event: wakes.append(dict(event)) or {"ok": True},
        mention_inbox=lambda event: mentions.append(dict(event)) or {"ok": True},
    )

    post = service.post(
        thread["thread_id"], "agent_b", "@小迪 第一轮", mentions=["agent_d"])

    mention_wakes = [item for item in wakes if item.get("trigger") == "mention"]
    assert len(mention_wakes) == 1
    assert mention_wakes[0]["agent_id"] == "agent_d"
    assert mention_wakes[0]["seq"] == post["seq"]
    assert len(mentions) == 1 and mentions[0]["agent_id"] == "agent_d"
    assert mentions[0]["scope"] == "task"

    # 任务讨论区 Owner 被 @ 时只走 member_post 唤醒（不重复发 mention 唤醒），
    # 但信箱事件仍然生成；避免等待讨论的 Task 停住或重复唤醒。
    before = len(wakes)
    service.post(thread["thread_id"], "agent_d", "@小博 回你",
                 mentions=["agent_b"])
    new_wakes = wakes[before:]
    assert [item["trigger"] for item in new_wakes] == ["member_post"]
    assert new_wakes[0]["agent_id"] == "agent_b"
    assert any(item["agent_id"] == "agent_b" for item in mentions)
    db.close()


def test_controller_mention_sends_passive_inbox_message(tmp_path):
    db = create_memory_database()
    service = _service(db)
    agents = {
        "agent_a": SimpleNamespace(name="小艾", has_brain=True),
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
        "agent_c": SimpleNamespace(name="小希", has_brain=True),
        "agent_d": SimpleNamespace(name="小迪", has_brain=True),
    }

    class _Comm:
        def __init__(self):
            self.sent = []

        async def send(self, **kwargs):
            self.sent.append(kwargs)
            return SimpleNamespace(message_id=f"msg_m{len(self.sent)}")

        def is_woken(self, _agent_id):
            return False

    comm = _Comm()
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c", "agent_d"]),
        economy=SimpleNamespace(
            agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db),
        communication=comm,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=[],
        discussion_service=service, task_root=tmp_path / "tasks",
        alarms_enabled=True,
    )
    try:
        controller.alarm_service.stop()
        thread = service.create_life_thread("agent_b", "能力提升讨论")
        result = controller._life_tools().discussion_post(
            "agent_b", thread["thread_id"], "来聊聊怎么提升能力",
            ["agent_c"])
        assert result["ok"] is True

        assert len(comm.sent) == 1
        sent = comm.sent[0]
        assert sent["from_agent"] == "agent_b"
        assert sent["to"] == "agent_c"
        assert sent["message_type"] == "TEXT"
        assert "能力提升讨论" in sent["text"]
        assert "agent_b" in sent["text"]
        payload = sent["payload"]
        assert payload["kind"] == "discussion_mention"
        assert payload["wake"] is False
        assert payload["thread_id"] == thread["thread_id"]
        assert payload["seq"] == result["post"]["seq"]
        assert payload["scope"] == "life"

        # 生活区 @ 不创建 discussion 立即唤醒。
        alarms = [
            alarm for alarm in controller.alarm_service.store.list_for_agent(
                "agent_c", include_inactive=True)
            if alarm.kind == "discussion"
        ]
        assert alarms == []

        # 工作区任务讨论 @：仍然投递信箱消息，并额外立即创建 discussion 唤醒。
        task, _ = _task(db, tmp_path, task_id="task_mention_ctrl")
        task_thread = service.ensure_task_thread(
            task.task_id, "agent_b", "任务讨论提及")
        task_post = controller._life_tools().discussion_post(
            "agent_b", task_thread["thread_id"], "任务里 @ 你", ["agent_c"])
        assert task_post["ok"] is True
        assert len(comm.sent) == 2
        assert comm.sent[1]["payload"]["wake"] is False
        assert comm.sent[1]["payload"]["scope"] == "task"
        task_alarms = [
            alarm for alarm in controller.alarm_service.store.list_for_agent(
                "agent_c", include_inactive=True)
            if alarm.kind == "discussion"
            and alarm.context.get("thread_id") == task_thread["thread_id"]
        ]
        assert len(task_alarms) == 1
        assert task_alarms[0].context["trigger"] == "mention"
    finally:
        controller.close()
        db.close()


def test_malformed_outbox_json_is_skipped_and_wait_still_applies(tmp_path):
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_bad_outbox")
    service = _service(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "坏 JSON")
    directory = TaskDirectoryManager(tmp_path / "tasks").for_task(
        task.task_id, workdir=workdir)
    directory.ensure()
    outbox_dir = directory.aieos / "discussion-outbox"
    outbox_dir.mkdir(parents=True, exist_ok=True)
    (outbox_dir / "01-bad.json").write_text(
        '{"action":"post","content</arg_key:6124c78e>'
        '<arg_value:6124c78e>正文\\n","mentions":["agent_c"]}\n',
        encoding="utf-8",
    )
    (outbox_dir / "02-valid-post.json").write_text(json.dumps({
        "action": "post", "content": "合法帖子", "mentions": ["agent_c"],
    }, ensure_ascii=False), encoding="utf-8")
    (outbox_dir / "03-wait.json").write_text(
        json.dumps({"action": "wait"}), encoding="utf-8")

    outbox = PiDiscussionOutbox(directory.aieos)
    outcome = outbox.drain(
        service, thread_id=thread["thread_id"], actor="agent_b",
        valid_agents=["agent_b", "agent_c"],
    )
    assert outcome["errors"] == []
    assert outcome["wait"] is True
    warnings = outcome["warnings"]
    assert len(warnings) == 1
    assert warnings[0]["file"] == "01-bad.json"
    assert warnings[0]["error"] == "invalid_json"
    assert "JSONDecodeError" in warnings[0]["parse_error"]
    assert (outbox.failed / "01-bad.json").exists()
    assert (outbox.sent / "02-valid-post.json").exists()
    assert (outbox.sent / "03-wait.json").exists()
    posts = service.list_posts(thread["thread_id"])
    assert [post["content"] for post in posts] == ["合法帖子"]
    assert posts[0]["mentions"] == ["agent_c"]
    db.close()


def test_controller_front_posts_life_discussion_and_cannot_write_work(tmp_path):
    """Front：生活区可建主题/回帖；工作区任务讨论只读。"""
    db = create_memory_database()
    task, workdir = _task(db, tmp_path, task_id="task_front_ro")
    service = _service(db)
    work_thread = service.ensure_task_thread(
        task.task_id, "agent_b", "工作区只读")
    agent_a = _ThinkAgent("小艾", [])
    agent_a.has_brain = True
    agents = {
        "agent_a": agent_a,
        "agent_b": SimpleNamespace(name="小博", has_brain=True),
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db),
        communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        discussion_service=service,
        task_root=tmp_path / "tasks",
    )
    try:
        calls = []

        def think(prompt, **kwargs):
            calls.append(prompt)
            if len(calls) == 1:
                return json.dumps({"actions": [{
                    "type": "discussion_create",
                    "parameters": {"title": "Front 的生活区主题"}}]})
            if len(calls) == 2:
                thread_id = service.list_threads(
                    scope="life", limit=10)[0]["thread_id"]
                return json.dumps({"actions": [{
                    "type": "discussion_post",
                    "parameters": {
                        "thread_id": thread_id,
                        "content": "来自 Front 的帖子",
                        "mentions": [],
                    }}]})
            return json.dumps({
                "intent": "direct_reply", "reply": "已发布到生活区"})

        agent_a.think = think
        front = controller._front_runtime()
        assert front is not None
        assert {
            "discussion_list", "discussion_read",
            "discussion_create", "discussion_post",
        } <= set(front.action_types)
        turn = front.decide_turn("帮我在生活区发个帖子")
        assert turn.decisions[0].intent == "direct_reply"

        threads = service.list_threads(scope="life", limit=10)
        assert len(threads) == 1
        assert threads[0]["owner_agent"] == "agent_a"
        posts = service.list_posts(threads[0]["thread_id"])
        assert len(posts) == 1
        assert posts[0]["author_agent"] == "agent_a"
        assert posts[0]["content"] == "来自 Front 的帖子"
        assert [t.task_id for t in controller.rt.tasks.list_tasks(limit=50)] == [
            task.task_id]

        # 工作区任务讨论：Front 可以读，但不能回帖。
        read = controller._discussion_tool_read(
            "agent_a", work_thread["thread_id"])
        assert read["ok"] is True
        assert read["thread"]["board"] == "work"

        denied_calls = []

        def think_work(prompt, **kwargs):
            denied_calls.append(prompt)
            if len(denied_calls) == 1:
                return json.dumps({"actions": [{
                    "type": "discussion_post",
                    "parameters": {
                        "thread_id": work_thread["thread_id"],
                        "content": "Front 不能在工作区回帖",
                    }}]})
            return json.dumps({
                "intent": "direct_reply",
                "reply": "工作区任务讨论只读，不能回帖"})

        agent_a.think = think_work
        front = controller._front_runtime()
        assert front is not None
        turn = front.decide_turn("帮我在任务讨论里回一句")
        assert turn.decisions[0].intent == "direct_reply"
        assert "front_post_life_only" in denied_calls[1]
        assert service.list_posts(work_thread["thread_id"]) == []
        assert service.get_member(
            work_thread["thread_id"], "agent_a") is None
    finally:
        controller.close()
        db.close()
