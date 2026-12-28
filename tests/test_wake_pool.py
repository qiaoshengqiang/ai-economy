"""WakePool：不同 Agent 并发 / 同 Agent 串行 / 异步消息唤醒。"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from core.alarm import WakeupResult
from core.alarm_store import AlarmStore
from core.identity import utc_now_iso
from services.alarm_service import AlarmService, WakeupDispatcher
from services.wake_pool import WakePool
from storage.database import create_database, create_memory_database
from work.availability import AgentAvailability
from work.life_policy import LifePolicy
from work.life_turn import LifeStimulus, LifeTurnResult
from work.life_wake_service import LifeWakeService


def _wait_threads(coordinator: WakePool, timeout: float = 3.0) -> bool:
    return coordinator.wait_idle(timeout=timeout)


def test_different_agents_run_concurrently():
    coordinator = WakePool(max_concurrency=3)
    barrier = threading.Barrier(3, timeout=3)
    started: list[str] = []
    lock = threading.Lock()

    def work(agent_id: str) -> str:
        with lock:
            started.append(agent_id)
        barrier.wait(timeout=3)
        return agent_id

    try:
        futures = [
            coordinator.submit(agent_id, work, agent_id)
            for agent_id in ("agent_a", "agent_b", "agent_c")
        ]
        assert all(future is not None for future in futures)
        assert [future.result(timeout=3) for future in futures] == [
            "agent_a", "agent_b", "agent_c"]
        assert sorted(started) == ["agent_a", "agent_b", "agent_c"]
        assert _wait_threads(coordinator)
    finally:
        coordinator.shutdown(wait=True, timeout=2)


def test_same_agent_is_serialized_in_fifo_order():
    coordinator = WakePool(max_concurrency=3)
    events: list[tuple[str, int]] = []
    lock = threading.Lock()

    def work(number: int) -> int:
        with lock:
            events.append(("start", number))
        time.sleep(0.03)
        with lock:
            events.append(("end", number))
        return number

    try:
        first = coordinator.submit("agent_a", work, 1)
        second = coordinator.submit("agent_a", work, 2)
        third = coordinator.submit("agent_a", work, 3)
        assert first and second and third
        assert [first.result(3), second.result(3), third.result(3)] == [1, 2, 3]
        assert events == [
            ("start", 1), ("end", 1),
            ("start", 2), ("end", 2),
            ("start", 3), ("end", 3),
        ]
    finally:
        coordinator.shutdown(wait=True, timeout=2)


def test_alarm_service_with_coordinator_dispatches_in_parallel(tmp_path: Path):
    db = create_database(str(tmp_path / "alarm_parallel.db"))
    store = AlarmStore(db)
    dispatcher = WakeupDispatcher()
    coordinator = WakePool(max_concurrency=3)
    barrier = threading.Barrier(3, timeout=3)

    class _ParallelHandler:
        def can_wake(self, _agent_id: str) -> bool:
            return True

        def wake(self, event):
            barrier.wait(timeout=3)
            return WakeupResult(outcome="no_notify", summary="ok")

    handler = _ParallelHandler()
    try:
        for agent_id in ("agent_a", "agent_b", "agent_c"):
            dispatcher.register(agent_id, handler)
        service = AlarmService(store, dispatcher, coordinator=coordinator)
        alarms = [
            store.create(
                agent_id=agent_id,
                reason="并行检查",
                instruction="查看状态",
                task_ids=[],
                schedule_kind="once",
                next_fire_at=utc_now_iso(),
            )
            for agent_id in ("agent_a", "agent_b", "agent_c")
        ]
        for alarm in alarms:
            service._dispatch(alarm)
        assert _wait_threads(coordinator, 4)
        for agent_id in ("agent_a", "agent_b", "agent_c"):
            runs = store.recent_runs(agent_id)
            assert runs[0]["outcome"] == "no_notify"
        assert all(
            store.get(alarm.alarm_id).status == "COMPLETED"
            for alarm in alarms
        )
    finally:
        coordinator.shutdown(wait=True, timeout=2)
        db.close()


def test_cancelled_queued_discussion_alarm_does_not_call_handler():
    db = create_memory_database()
    store = AlarmStore(db)
    dispatcher = WakeupDispatcher()
    coordinator = WakePool(max_concurrency=1)
    hold = threading.Event()
    first_started = threading.Event()
    second_called: list[str] = []

    class _BlockingHandler:
        def can_wake(self, _agent_id: str) -> bool:
            return True

        def wake(self, event):
            if event.agent_id == "agent_a":
                first_started.set()
                hold.wait(timeout=3)
            else:
                second_called.append(event.agent_id)
            return WakeupResult(outcome="no_notify", summary="ok")

    handler = _BlockingHandler()
    try:
        dispatcher.register("agent_a", handler)
        dispatcher.register("agent_b", handler)
        service = AlarmService(store, dispatcher, coordinator=coordinator)
        alarm_a = store.create(
            agent_id="agent_a", reason="阻塞", instruction="等待",
            task_ids=[], schedule_kind="once",
            next_fire_at=utc_now_iso(), kind="discussion",
            context={"thread_id": "disc_1"},
        )
        alarm_b = store.create(
            agent_id="agent_b", reason="排队", instruction="等待",
            task_ids=[], schedule_kind="once",
            next_fire_at=utc_now_iso(), kind="discussion",
            context={"thread_id": "disc_1"},
        )
        service._dispatch(alarm_a)
        assert first_started.wait(timeout=2)
        service._dispatch(alarm_b)
        # 在 worker 执行前取消 B
        assert service.cancel("agent_b", alarm_b.alarm_id) is True
        hold.set()
        assert _wait_threads(coordinator, 4)
        assert second_called == []
        run = store.recent_runs("agent_b")[0]
        assert run["outcome"] == "cancelled"
        assert run["summary"] == "alarm_cancelled"
        assert store.get(alarm_a.alarm_id).status == "COMPLETED"
    finally:
        hold.set()
        coordinator.shutdown(wait=True, timeout=2)
        db.close()


class _MessageTurn:
    def __init__(self, barrier: threading.Barrier) -> None:
        self.barrier = barrier
        self.agents: list[str] = []
        self.lock = threading.Lock()

    def run(self, stimulus: LifeStimulus, _policy: LifePolicy):
        with self.lock:
            self.agents.append(stimulus.agent_id)
        self.barrier.wait(timeout=3)
        return LifeTurnResult(
            outcome="replied", summary="收到", reply="收到")


def test_life_wake_message_scan_uses_coordinator_in_parallel(tmp_path: Path):
    db = create_database(str(tmp_path / "wake.db"))
    coordinator = WakePool(max_concurrency=3)
    availability = AgentAvailability()
    agents = ("agent_a", "agent_b", "agent_c")
    for agent_id in agents:
        availability.register(agent_id)
    barrier = threading.Barrier(3, timeout=3)
    turn = _MessageTurn(barrier)
    rows = {}
    by_id = {}
    for index, agent_id in enumerate(agents, start=1):
        row = {
            "message_id": f"msg_{index}",
            "from_agent": "agent_x",
            "message_type": "TEXT",
            "conversation_id": "conv_1",
            "trace_id": "trc_1",
            "created_at": "2026-12-28T00:00:00+00:00",
            "payload": json.dumps({
                "text": f"给 {agent_id} 的消息",
                "kind": "agent_message",
            }, ensure_ascii=False),
        }
        rows[agent_id] = [row]
        by_id[row["message_id"]] = row
    processed: list[tuple[str, list[str]]] = []
    policy = LifePolicy(
        enabled=True, wake_on_message=True, wake_on_alarm=True,
        min_interval_seconds=0, max_turns_per_hour=20)
    service = LifeWakeService(
        policy_fn=lambda _aid: policy,
        turn_runtime=turn,
        availability=availability,
        agent_ids=list(agents),
        pi_agents=[],
        pi_bridge_fn=lambda _aid: None,
        pending_messages_fn=lambda aid: rows.get(aid, []),
        message_lookup_fn=lambda mid: by_id.get(mid),
        mark_processed_fn=lambda aid, ids: processed.append((aid, list(ids))),
        conversation_fn=lambda _cid: [],
        alarm_store=AlarmStore(db),
        wake_pool=coordinator,
        poll_seconds=0.2,
    )
    try:
        started = service.scan_once()
        assert started == 3
        assert coordinator.wait_idle(timeout=4)
        assert sorted(turn.agents) == list(agents)
        assert sorted(agent for agent, _ in processed) == list(agents)
        assert all(availability.is_idle(agent) for agent in agents)
    finally:
        coordinator.shutdown(wait=True, timeout=2)
        db.close()


def test_shutdown_cancels_pending_and_wakes_waiters():
    coordinator = WakePool(max_concurrency=1)
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def block() -> str:
        entered.set()
        release.wait(timeout=3)
        return "done"

    def queued(agent_id: str) -> str:
        calls.append(agent_id)
        return agent_id

    try:
        first = coordinator.submit("agent_a", block)
        assert first is not None
        assert entered.wait(timeout=2)
        second = coordinator.submit("agent_b", queued, "agent_b")
        assert second is not None
        coordinator.shutdown(wait=False)
        assert second.cancelled()
        release.set()
        assert first.result(timeout=3) == "done"
        assert calls == []
        assert coordinator.wait_idle(timeout=2)
    finally:
        release.set()
        coordinator.shutdown(wait=False)
