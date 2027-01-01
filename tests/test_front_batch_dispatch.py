"""Front 批量 handoff：根目录下互不重叠的子目录可以并行派发。"""

from __future__ import annotations

from types import SimpleNamespace

from front import FrontBrief, FrontDecision, FrontIntent, FrontTurn
from work.controller import (
    AIEOSController,
    JobStatus,
    WorkJob,
)


class _Directory:
    def __init__(self, ids):
        self.entries = [
            SimpleNamespace(agent_id=aid, available=True) for aid in ids
        ]

    def all(self):
        return list(self.entries)


class _Executor:
    def __init__(self):
        self.jobs = []

    def submit(self, fn, job):
        self.jobs.append((fn, job))

    def shutdown(self, *args, **kwargs):
        return None


def _controller(tmp_path, ids=("agent_a", "agent_b", "agent_c")):
    runtime = SimpleNamespace(
        directory=_Directory(ids),
        economy=SimpleNamespace(
            agent=lambda aid: SimpleNamespace(has_brain=True, brain=None)),
        tasks=SimpleNamespace(
            list_tasks=lambda limit=50: [],
            get=lambda tid: None,
        ),
    )
    controller = AIEOSController(
        runtime,
        front_agent="agent_a",
        task_root=tmp_path / "tasks",
        settings_path=tmp_path / "ui_settings.json",
    )
    executor = _Executor()
    controller._executor = executor
    return controller, executor


def _handoff(goal, *, preferred="", reply="", workdir=""):
    return FrontDecision(
        intent=FrontIntent.HANDOFF,
        brief=FrontBrief(goal=goal, task_text=goal),
        preferred_agent=preferred,
        reply=reply,
        workdir=workdir,
    )


def test_front_control_job_runs_when_all_worker_slots_are_full(tmp_path):
    controller, _executor = _controller(tmp_path)
    controller.max_parallel_teams = 1
    controller._active_jobs = 1  # 模拟已有 1 个 Worker Task 占满并行槽位
    controller._front_runtime = lambda *args, **kwargs: object()
    controller._front_turn = lambda *args, **kwargs: FrontTurn(
        decisions=[FrontDecision(
            intent=FrontIntent.DIRECT_REPLY,
            reply="明白，正在处理停止请求")],
        raw_output="{}",
    )
    job = WorkJob(job_id="job_control", human_text="把正在做的任务停止")
    controller._jobs[job.job_id] = job
    controller._job_order.append(job.job_id)
    try:
        controller._run_job(job)
        assert job.status == JobStatus.DIRECT_REPLY
        assert job.summary == "明白，正在处理停止请求"
        assert controller._active_jobs == 1, "Front 控制请求不占任务槽位"
    finally:
        controller.close()


def test_batch_dispatch_uses_distinct_workdirs_and_reserves_workers(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    controller, executor = _controller(tmp_path)
    parent = WorkJob(
        job_id="job_batch",
        human_text="做两个页面",
        workdir=str(project),
    )
    try:
        children = controller._dispatch_batch(parent, [
            _handoff(
                "写前端页面", preferred="agent_b",
                workdir="frontend", reply="前端开始"),
            _handoff(
                "写后端接口", preferred="agent_c",
                workdir="backend/api", reply="后端开始"),
        ])

        assert children == ["job_batch_b1", "job_batch_b2"]
        assert parent.status == JobStatus.BATCH_DISPATCHED
        assert parent.batch_id == "job_batch"
        assert parent.batch_size == 2
        assert parent.front_intent == "batch"
        assert parent.summary == "已创建 2 个任务"
        assert len(executor.jobs) == 2
        front_dir = (project / "frontend").resolve()
        backend_dir = (project / "backend" / "api").resolve()
        assert front_dir.is_dir()
        assert backend_dir.is_dir()

        first = controller._jobs["job_batch_b1"]
        second = controller._jobs["job_batch_b2"]
        assert first.workdir == str(front_dir)
        assert second.workdir == str(backend_dir)
        assert first.assigned_worker == ""
        assert second.assigned_worker == ""
        assert first.batch_id == "job_batch"
        assert first.parent_job_id == "job_batch"
        assert first.batch_index == 1
        assert second.batch_index == 2
        assert first.batch_size == 2
        assert first.precomputed_decision.brief.task_text == "写前端页面"
        assert controller.availability.state("agent_b") == "IDLE"
        assert controller.availability.state("agent_c") == "IDLE"
        front_messages = [
            item["text"] for item in controller._messages
            if item["role"] == "front"
        ]
        assert any(
            "前端开始" in text
            and "写前端页面" in text
            and "写后端接口" in text
            for text in front_messages)
    finally:
        controller.close()


def test_batch_reserves_preferred_workers_before_auto_assignment(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    controller, executor = _controller(tmp_path)
    parent = WorkJob(
        job_id="job_priority", human_text="两个任务",
        workdir=str(project),
    )
    try:
        assert controller._dispatch_batch(parent, [
            _handoff("自动任务", workdir="auto"),
            _handoff("指定任务", preferred="agent_b", workdir="manual"),
        ]) == ["job_priority_b1", "job_priority_b2"]
        children = [job for _fn, job in executor.jobs]
        assert [job.precomputed_decision.preferred_agent
                for job in children] == ["", "agent_b"]
        assert [job.assigned_worker for job in children] == ["", ""]
    finally:
        controller.close()


def test_batch_dispatch_rejects_missing_workdir(tmp_path):
    controller, executor = _controller(tmp_path)
    parent = WorkJob(job_id="job_batch", human_text="做两个页面")
    try:
        assert controller._dispatch_batch(parent, [
            _handoff("写前端页面", preferred="agent_b"),
            _handoff("写后端接口", preferred="agent_c"),
        ]) == []
        assert parent.status == JobStatus.FAILED
        assert "缺少 workdir" in parent.error
        assert executor.jobs == []
        assert controller.availability.state("agent_b") == "IDLE"
        assert controller.availability.state("agent_c") == "IDLE"
    finally:
        controller.close()


def test_batch_dispatch_rejects_same_or_overlapping_workdirs(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    controller, executor = _controller(tmp_path)
    try:
        for first, second in (
            ("same", "same"),
            ("frontend", "frontend/sub"),
            (".", "frontend"),
        ):
            parent = WorkJob(
                job_id="job_overlap", human_text="重叠目录",
                workdir=str(project),
            )
            assert controller._dispatch_batch(parent, [
                _handoff("任务一", preferred="agent_b", workdir=first),
                _handoff("任务二", preferred="agent_c", workdir=second),
            ]) == []
            assert parent.status == JobStatus.FAILED
            assert "不能相同或互相包含" in parent.error
            assert controller.availability.state("agent_b") == "IDLE"
            assert controller.availability.state("agent_c") == "IDLE"
            assert executor.jobs == []
            # 校验失败前不会创建子目录。
            assert not (project / "same").exists()
            assert not (project / "frontend").exists()
    finally:
        controller.close()


def test_batch_dispatch_rejects_invalid_workdir_paths(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (project / "link").symlink_to(outside)
    (project / "a-file").write_text("x", encoding="utf-8")
    controller, executor = _controller(tmp_path)
    try:
        cases = (
            ("/abs/path", "必须是相对当前工作目录的路径"),
            ("../escape", "不能包含 .."),
            ("link", "超出当前工作目录"),
            ("link/sub", "超出当前工作目录"),
            ("a-file", "不是目录"),
        )
        for raw, expected in cases:
            parent = WorkJob(
                job_id="job_invalid", human_text="非法目录",
                workdir=str(project),
            )
            assert controller._dispatch_batch(parent, [
                _handoff("任务一", preferred="agent_b", workdir=raw),
                _handoff("任务二", preferred="agent_c", workdir="other"),
            ]) == []
            assert parent.status == JobStatus.FAILED
            assert expected in parent.error
            assert controller.availability.state("agent_b") == "IDLE"
            assert controller.availability.state("agent_c") == "IDLE"
            assert executor.jobs == []
            assert not (project / "other").exists()
    finally:
        controller.close()


def test_batch_dispatch_queues_instead_of_rejecting_worker_shortage(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    controller, executor = _controller(
        tmp_path, ids=("agent_a", "agent_b"))
    try:
        parent = WorkJob(
            job_id="job_workers", human_text="两个任务",
            workdir=str(project),
        )
        children = controller._dispatch_batch(parent, [
            _handoff("任务一", preferred="agent_b", workdir="one"),
            _handoff("任务二", preferred="agent_b", workdir="two"),
        ])
        assert children == ["job_workers_b1", "job_workers_b2"]
        assert parent.status == JobStatus.BATCH_DISPATCHED
        assert controller.availability.state("agent_b") == "IDLE"
        assert len(executor.jobs) == 2
        assert (project / "one").is_dir()
        assert (project / "two").is_dir()

        parent2 = WorkJob(
            job_id="job_workers2", human_text="两个开放任务",
            workdir=str(project),
        )
        children2 = controller._dispatch_batch(parent2, [
            _handoff("任务一", workdir="three"),
            _handoff("任务二", workdir="four"),
        ])
        assert children2 == ["job_workers2_b1", "job_workers2_b2"]
        assert parent2.status == JobStatus.BATCH_DISPATCHED
        assert controller.availability.state("agent_b") == "IDLE"
    finally:
        controller.close()


def test_batch_rejects_mixed_execution_actions(tmp_path):
    controller, executor = _controller(tmp_path)
    parent = WorkJob(job_id="job_mixed", human_text="混合动作")
    try:
        controller._dispatch_batch(parent, [
            _handoff("任务一", workdir="one"),
            FrontDecision(intent=FrontIntent.FOLLOW_UP, task_id="task_x"),
        ])
        assert parent.status == JobStatus.FAILED
        assert "只支持 handoff" in parent.error
        assert executor.jobs == []
    finally:
        controller.close()


def test_child_job_skips_front_and_uses_assigned_worker(tmp_path):
    controller, _executor = _controller(tmp_path)
    assert controller.availability.try_acquire("agent_b")
    child = WorkJob(
        job_id="job_batch_b1",
        human_text="子任务",
        batch_id="job_batch",
        parent_job_id="job_batch",
        batch_index=1,
        batch_size=1,
        assigned_worker="agent_b",
        precomputed_decision=_handoff("子任务"),
    )
    called = []

    def fake_handoff(job, decision, front):
        called.append((decision.brief.goal, front, job.assigned_worker))
        job.status = JobStatus.COMPLETED
        return "agent_b", []

    def fail_front(*args, **kwargs):
        raise AssertionError("子 Job 不应再次调用 Front")

    controller._run_handoff_solo = fake_handoff
    controller._front_runtime = fail_front
    try:
        controller._run_job(child)

        assert called == [("子任务", None, "agent_b")]
        assert child.status == JobStatus.COMPLETED
        assert controller.availability.state("agent_b") == "IDLE"
    finally:
        controller.close()


def test_batch_child_releases_worker_assigned_during_handoff(tmp_path):
    controller, _executor = _controller(tmp_path)
    child = WorkJob(
        job_id="job_batch_auto_b1",
        human_text="子任务",
        batch_id="job_batch_auto",
        parent_job_id="job_batch_auto",
        batch_index=1,
        batch_size=1,
        precomputed_decision=_handoff("自动分配子任务"),
    )
    acquired = controller.availability.try_acquire("agent_b")
    assert acquired is True
    controller._bind_agent("agent_b", child, "WORKER")
    controller._bind_task_to_agents(["agent_b"], "task_auto")

    def fake_handoff(job, decision, front):
        assert job.assigned_worker == ""
        return "agent_b", []

    controller._run_handoff_solo = fake_handoff
    try:
        controller._run_job(child)
        assert controller.availability.state("agent_b") == "IDLE"
        assert "agent_b" not in controller._agent_tasks
    finally:
        controller.close()


def test_alarm_work_batch_uses_relative_workdirs_under_default_workspace(
    tmp_path,
):
    controller, executor = _controller(
        tmp_path, ids=("agent_a", "agent_b", "agent_c", "agent_d"))
    parent = WorkJob(
        job_id="job_alarm_batch",
        human_text="",
        source="alarm",
        wakeup_id="alarm_1",
    )
    try:
        result = controller._dispatch_alarm_work(parent, [
            _handoff("任务一", preferred="agent_b", workdir="one"),
            _handoff("任务二", preferred="agent_c", workdir="two/sub"),
        ])
        assert result["ok"] is True
        assert result["mode"] == "batch"
        assert result["dispatched"] == 2
        assert result["children"] == [
            "job_alarm_batch_b1", "job_alarm_batch_b2"]
        assert parent.status == JobStatus.BATCH_DISPATCHED
        assert len(executor.jobs) == 2
        root = (tmp_path / "workspace").resolve()
        assert controller._jobs["job_alarm_batch_b1"].workdir == str(
            (root / "one").resolve())
        assert controller._jobs["job_alarm_batch_b2"].workdir == str(
            (root / "two" / "sub").resolve())
        assert controller._jobs["job_alarm_batch_b1"].source == "alarm"
        assert controller._jobs["job_alarm_batch_b1"].wakeup_id == "alarm_1"
    finally:
        controller.close()


def test_alarm_work_batch_still_rejects_overlap(tmp_path):
    controller, executor = _controller(
        tmp_path, ids=("agent_a", "agent_b", "agent_c", "agent_d"))
    parent = WorkJob(
        job_id="job_alarm_batch",
        human_text="",
        source="alarm",
        wakeup_id="alarm_1",
    )
    try:
        result = controller._dispatch_alarm_work(parent, [
            _handoff("任务一", preferred="agent_b", workdir="one"),
            _handoff("任务二", preferred="agent_c", workdir="one/sub"),
        ])
        assert result["ok"] is False
        assert parent.status == JobStatus.FAILED
        assert "不能相同或互相包含" in parent.error
        assert executor.jobs == []
        assert controller.availability.state("agent_b") == "IDLE"
        assert controller.availability.state("agent_c") == "IDLE"
    finally:
        controller.close()


def test_alarm_single_handoff_resolves_workdir_under_default_workspace(
    tmp_path,
):
    controller, executor = _controller(
        tmp_path, ids=("agent_a", "agent_b", "agent_c"))
    parent = WorkJob(
        job_id="job_alarm_one",
        human_text="",
        source="alarm",
        wakeup_id="alarm_1",
    )
    try:
        result = controller._dispatch_alarm_work(parent, [
            _handoff("任务一", preferred="agent_b", workdir="frontend"),
        ])
        assert result["ok"] is True
        assert result["mode"] == "single"
        child = controller._jobs["job_alarm_one_w1"]
        assert child.workdir == str(
            (tmp_path / "workspace" / "frontend").resolve())
        assert (tmp_path / "workspace" / "frontend").is_dir()
        assert len(executor.jobs) == 1
    finally:
        controller.close()


def test_human_single_handoff_resolves_relative_workdir(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    controller, _executor = _controller(tmp_path)

    class _Front:
        def decide_turn(self, human_text, **kwargs):
            return FrontTurn(
                decisions=[_handoff("写前端页面", workdir="frontend")],
                raw_output="{}",
            )

    captured = {}

    def fake_handoff(job, decision, front):
        captured["workdir"] = job.workdir
        job.status = JobStatus.COMPLETED
        return "agent_b", []

    monkeypatch.setattr(controller, "_front_runtime", lambda *_args: _Front())
    monkeypatch.setattr(controller, "_run_handoff_solo", fake_handoff)
    job = WorkJob(
        job_id="job_human_single",
        human_text="在 frontend 目录写页面",
        workdir=str(project),
    )
    try:
        controller._run_job(job)
        assert captured["workdir"] == str(
            (project / "frontend").resolve())
        assert (project / "frontend").is_dir()
        assert job.status == JobStatus.COMPLETED
    finally:
        controller.close()


def test_human_single_handoff_rejects_escaping_workdir(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    controller, _executor = _controller(tmp_path)

    class _Front:
        def decide_turn(self, human_text, **kwargs):
            return FrontTurn(
                decisions=[_handoff("逃逸", workdir="../outside")],
                raw_output="{}",
            )

    called = []

    def fake_handoff(job, decision, front):
        called.append(job.job_id)
        return "", []

    monkeypatch.setattr(controller, "_front_runtime", lambda *_args: _Front())
    monkeypatch.setattr(controller, "_run_handoff_solo", fake_handoff)
    job = WorkJob(
        job_id="job_human_escape",
        human_text="逃逸",
        workdir=str(project),
    )
    try:
        controller._run_job(job)
        assert job.status == JobStatus.FAILED
        assert "不能包含 .." in job.error
        assert called == []
    finally:
        controller.close()


def test_open_project_task_detects_parent_child_overlap(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    controller, _executor = _controller(tmp_path)
    live_task = SimpleNamespace(
        task_id="task_live",
        is_open=True,
        acceptance={"workdir": str(project)},
    )
    controller.rt.tasks = SimpleNamespace(
        list_tasks=lambda limit=200: [live_task])
    controller._is_live = lambda task_id: task_id == "task_live"
    try:
        assert controller._open_project_task(str(project)) is live_task
        assert controller._open_project_task(
            str(project / "frontend")) is live_task
        assert controller._open_project_task(str(other)) is None
    finally:
        controller.close()
