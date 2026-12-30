"""开放任务（OFFERED）：定价、托管、先到先得领取、取消与过期。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core.money import Money
from core.task import TaskStatus
from core.task_store import TaskStore
from front import FrontBrief, FrontDecision, FrontIntent
from work.task_offer_service import TaskOfferService, escrow_id_for_task
from work.controller import AIEOSController, JobStatus, WorkJob


class _Directory:
    def __init__(self, ids):
        self.entries = [
            SimpleNamespace(agent_id=aid, available=True) for aid in ids
        ]

    def all(self):
        return list(self.entries)


class _Executor:
    def __init__(self):
        self.submitted = []

    def submit(self, fn, *args, **kwargs):
        self.submitted.append((fn, args, kwargs))

    def shutdown(self, *args, **kwargs):
        return None


def _offer_service(economy):
    return TaskOfferService(TaskStore(economy.db), economy)


def test_offer_publish_claim_moves_escrow_and_records_agreement(funded_agents):
    economy, agent_a, agent_b = funded_agents
    store = TaskStore(economy.db)
    service = TaskOfferService(store, economy)

    published = service.publish(
        creator="agent_a",
        description="写一个页面",
        budget_aic=100,
        acceptance={"workdir": "/tmp/demo"},
    )
    assert published["ok"] is True
    task = store.get(published["task"].task_id)
    assert task.status == TaskStatus.OFFERED
    assert task.budget == Money(100, "AIC")
    assert agent_a.balance == 0
    assert economy.escrow_status(escrow_id_for_task(task.task_id))["status"] == "LOCKED"
    assert economy.audit()["balanced"] is True

    claimed = service.claim(task.task_id, "agent_b")
    assert claimed["ok"] is True
    task = store.get(task.task_id)
    assert task.status == TaskStatus.ACCEPTED
    assert task.contractor == "agent_b"
    assert task.agreed_price == Money(100, "AIC")
    assert agent_b.balance == 200
    assert store.latest_agreement(task.task_id) is not None
    assert economy.escrow_status(escrow_id_for_task(task.task_id))["status"] == "RELEASED"
    assert economy.audit()["balanced"] is True


def test_offer_claim_is_first_come_first_served(funded_agents):
    economy, agent_a, agent_b = funded_agents
    store = TaskStore(economy.db)
    service = TaskOfferService(store, economy)
    published = service.publish(
        creator="agent_a", description="只有一个名额", budget_aic=30)
    task_id = published["task"].task_id

    assert service.claim(task_id, "agent_b")["ok"] is True
    second = service.claim(task_id, "agent_b")
    assert second["ok"] is False
    assert second["code"] == "already_claimed"


def test_offer_cancel_refunds_unclaimed_task(funded_agents):
    economy, agent_a, _agent_b = funded_agents
    store = TaskStore(economy.db)
    service = TaskOfferService(store, economy)
    published = service.publish(
        creator="agent_a", description="取消我", budget_aic=40)
    task_id = published["task"].task_id
    assert agent_a.balance == 60
    result = service.cancel_open(task_id, reason="front_cancel")
    assert result["ok"] is True
    assert store.get(task_id).status == TaskStatus.CANCELLED
    assert agent_a.balance == 100
    assert economy.escrow_status(escrow_id_for_task(task_id))["status"] == "REFUNDED"
    assert economy.audit()["balanced"] is True
    # 幂等：再次取消不会再退款
    again = service.cancel_open(task_id, reason="front_cancel")
    assert again["ok"] is False
    assert agent_a.balance == 100


def test_offer_expiry_refunds_and_rejects_claim(funded_agents):
    economy, agent_a, _agent_b = funded_agents
    store = TaskStore(economy.db)
    service = TaskOfferService(store, economy)
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    published = service.publish(
        creator="agent_a", description="会过期", budget_aic=25,
        expires_at=future)
    task_id = published["task"].task_id
    assert agent_a.balance == 75

    expired = service.expire_due(now=datetime.now(timezone.utc) + timedelta(hours=2))
    assert task_id in expired
    assert store.get(task_id).status == TaskStatus.EXPIRED
    assert agent_a.balance == 100
    claim = service.claim(task_id, "agent_b")
    assert claim["ok"] is False
    assert claim["code"] in ("task_expired", "not_offered")


def test_offer_publish_rejects_budget_beyond_wallet(funded_agents):
    economy, _agent_a, _agent_b = funded_agents
    service = _offer_service(economy)
    result = service.publish(
        creator="agent_a", description="太贵", budget_aic=1000)
    assert result["ok"] is False
    assert result["code"] == "escrow_lock_failed"


def test_controller_publishes_open_task_and_claims_it(funded_agents, tmp_path):
    economy, agent_a, agent_b = funded_agents
    agent_a.attach_brain(SimpleNamespace(settings=SimpleNamespace(
        supports_image_input=False)))
    agent_b.attach_brain(SimpleNamespace(settings=SimpleNamespace(
        supports_image_input=False)))
    tasks = TaskStore(economy.db)
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b"]),
        economy=economy,
        tasks=tasks,
        communication=None,
    )
    controller = AIEOSController(
        runtime,
        front_agent="agent_a",
        task_root=tmp_path / "tasks",
        settings_path=tmp_path / "settings.json",
    )
    executor = _Executor()
    controller._executor = executor
    decision = FrontDecision(
        intent=FrontIntent.HANDOFF,
        brief=FrontBrief(goal="写页面", task_text="写页面"),
        budget=50,
        reply="已发布任务",
    )
    job = WorkJob(job_id="job_open", human_text="写页面")
    try:
        controller._run_handoff_solo(job, decision, None)
        assert job.status == JobStatus.DISPATCHED
        assert job.task_id
        task = tasks.get(job.task_id)
        assert task.status == TaskStatus.OFFERED
        assert task.creator == "agent_a"
        assert task.budget == Money(50, "AIC")
        assert agent_a.balance == 50

        listed = controller._list_open_tasks("agent_b", 10)
        assert [item["task_id"] for item in listed] == [job.task_id]
        assert listed[0]["budget"] == 50

        result = controller._claim_open_task("agent_b", job.task_id)
        assert result["ok"] is True
        task = tasks.get(job.task_id)
        assert task.status == TaskStatus.ACCEPTED
        assert task.contractor == "agent_b"
        assert agent_b.balance == 150
        assert len(executor.submitted) == 1
        assert controller.availability.state("agent_b") == "WORKING"
    finally:
        controller.availability.release("agent_b")
        controller.close()


def test_controller_front_cancels_unclaimed_open_task(funded_agents, tmp_path):
    economy, agent_a, agent_b = funded_agents
    agent_a.attach_brain(SimpleNamespace(settings=SimpleNamespace(
        supports_image_input=False)))
    agent_b.attach_brain(SimpleNamespace(settings=SimpleNamespace(
        supports_image_input=False)))
    tasks = TaskStore(economy.db)
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b"]),
        economy=economy,
        tasks=tasks,
        communication=None,
    )
    controller = AIEOSController(
        runtime,
        front_agent="agent_a",
        task_root=tmp_path / "tasks",
        settings_path=tmp_path / "settings.json",
    )
    controller._executor = _Executor()
    try:
        decision = FrontDecision(
            intent=FrontIntent.HANDOFF,
            brief=FrontBrief(goal="取消我", task_text="取消我"),
            budget=60,
        )
        job = WorkJob(job_id="job_open2", human_text="取消我")
        controller._run_handoff_solo(job, decision, None)
        task_id = job.task_id
        assert agent_a.balance == 40

        cancel_job = WorkJob(job_id="job_cancel", human_text="取消那个任务")
        cancel_decision = FrontDecision(
            intent=FrontIntent.CANCEL, task_id=task_id, reply="已取消")
        controller._cancel_work(cancel_job, cancel_decision)
        assert tasks.get(task_id).status == TaskStatus.CANCELLED
        assert agent_a.balance == 100
        assert any("已取消" in str(m.get("text") or "")
                   for m in controller.state()["messages"])
    finally:
        controller.close()


def test_front_parser_reads_budget_and_expires_at():
    import json
    from front.parser import parse_front_decision

    raw = json.dumps({
        "intent": "handoff",
        "task_text": "写页面",
        "budget": 120,
        "expires_at": "2099-01-01T00:00:00+00:00",
    }, ensure_ascii=False)
    decision, error = parse_front_decision(raw)
    assert error == ""
    assert decision.budget == 120.0
    assert decision.expires_at == "2099-01-01T00:00:00+00:00"

    bad, bad_error = parse_front_decision(json.dumps({
        "intent": "handoff", "task_text": "x", "budget": -1,
    }))
    assert bad is None
    assert bad_error == "handoff_bad_budget"


def test_commercial_solo_verify_complete_does_not_require_front_client(funded_agents):
    economy, _agent_a, _agent_b = funded_agents
    store = TaskStore(economy.db)
    task = __import__("core.task", fromlist=["Task"]).Task.create(
        creator="agent_a",
        description="开放任务",
        budget=Money(30, "AIC"),
        mode="SOLO",
    )
    store.save(task)
    task.offer()
    store.save(task)
    task.accept(Money(30, "AIC"), contractor="agent_b")
    store.save(task)

    from core.task_execution import TaskResultRef
    from work.lifecycle import WorkLifecycle

    lifecycle = WorkLifecycle(store)
    task = lifecycle.start(task, actor="agent_b")
    task = lifecycle.submit(
        task, actor="agent_b",
        result=TaskResultRef(result_ref="open_1", summary="done"))
    lifecycle.client = _FailClient()
    task = lifecycle.verify(task, actor="agent_b", passed=True)
    task = lifecycle.complete(task, actor="agent_b")
    assert task.status == TaskStatus.COMPLETED


class _FailClient:
    def __getattr__(self, name):
        raise AssertionError(f"commercial Solo should not call client.{name}")


def test_claimed_task_runs_and_completes_in_worker_name(
    funded_agents, tmp_path, monkeypatch,
):
    economy, agent_a, agent_b = funded_agents
    agent_a.attach_brain(SimpleNamespace(settings=SimpleNamespace(
        supports_image_input=False)))
    agent_b.attach_brain(SimpleNamespace(settings=SimpleNamespace(
        supports_image_input=False)))
    tasks = TaskStore(economy.db)
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b"]),
        economy=economy,
        tasks=tasks,
        communication=None,
    )
    controller = AIEOSController(
        runtime,
        front_agent="agent_a",
        task_root=tmp_path / "tasks",
        settings_path=tmp_path / "settings.json",
    )
    executor = _Executor()
    controller._executor = executor
    import work.controller as controller_module
    from core.task_execution import TaskResultRef
    from work.lifecycle import WorkLifecycle

    class _Runner:
        def __init__(self, rt, task, **_kwargs):
            self.rt = rt
            self.task = task
            self.lifecycle = WorkLifecycle(rt.tasks)

        def run(self):
            task = self.lifecycle.start(
                self.task, actor=self.task.contractor)
            self.lifecycle.submit(
                task, actor=self.task.contractor,
                result=TaskResultRef(result_ref="doc", summary="done"))
            self.lifecycle.verify(task, actor=self.task.contractor, passed=True)
            self.lifecycle.complete(task, actor=self.task.contractor)
            return SimpleNamespace(
                ok=True, tokens=3, turns=1, summary="done",
                status="COMPLETED", error="")

    monkeypatch.setattr(controller_module, "BuiltinWorkRuntime", _Runner)
    try:
        decision = FrontDecision(
            intent=FrontIntent.HANDOFF,
            brief=FrontBrief(goal="写文档", task_text="写文档"),
            budget=20,
        )
        publish_job = WorkJob(job_id="job_pub", human_text="写文档")
        controller._run_handoff_solo(publish_job, decision, None)
        task_id = publish_job.task_id
        result = controller._claim_open_task("agent_b", task_id)
        assert result["ok"] is True
        fn, args, _kwargs = executor.submitted[0]
        fn(*args)
        task = tasks.get(task_id)
        assert task.status == TaskStatus.COMPLETED
        assert task.contractor == "agent_b"
        assert agent_b.balance == 120
        assert controller.availability.state("agent_b") == "IDLE"
        assert controller._claimed_working == set()
    finally:
        controller.availability.release("agent_b")
        controller.close()
