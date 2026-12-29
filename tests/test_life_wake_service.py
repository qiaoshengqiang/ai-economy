"""LifeWakeService：消息 / 闹钟 → Life Turn 的唤醒决策。"""

from __future__ import annotations

import json

from core.alarm import WakeupEvent
from core.alarm_store import AlarmStore
from work.life_policy import LifePolicy
from work.life_turn import LifeStimulus, LifeTurnResult
from work.life_wake_service import LifeWakeService


class _Availability:
    def __init__(self, idle: bool = True) -> None:
        self.idle = idle
        self.acquired = 0

    def is_idle(self, _agent_id: str) -> bool:
        return self.idle

    def try_acquire(self, _agent_id: str) -> bool:
        if not self.idle:
            return False
        self.idle = False
        self.acquired += 1
        return True

    def release(self, _agent_id: str) -> None:
        self.idle = True


class _Turn:
    def __init__(self, result: LifeTurnResult) -> None:
        self.result = result
        self.calls = []

    def run(self, stimulus: LifeStimulus, policy: LifePolicy):
        self.calls.append((stimulus, policy))
        return self.result


def _row(
    message_id: str,
    *,
    from_agent: str = "agent_a",
    text: str = "你好",
    conversation: str = "conv_1",
    payload=None,
    message_type: str = "TEXT",
):
    body = {"text": text, "kind": "agent_message"}
    body.update(payload or {})
    return {
        "message_id": message_id,
        "from_agent": from_agent,
        "message_type": message_type,
        "conversation_id": conversation,
        "trace_id": "trc_1",
        "created_at": "2026-11-16T10:00:00+00:00",
        "payload": json.dumps(body, ensure_ascii=False),
    }


def _service(
    db,
    *,
    rows=None,
    turn=None,
    availability=None,
    policy=None,
    conversation=None,
):
    policy = policy or LifePolicy(
        enabled=True, wake_on_message=True, wake_on_alarm=True,
        min_interval_seconds=0, max_turns_per_hour=20)
    availability = availability or _Availability()
    turn = turn or _Turn(LifeTurnResult(
        outcome="replied", summary="你好小艾", reply="你好小艾"))
    rows = rows if rows is not None else {}
    processed = []
    service = LifeWakeService(
        policy_fn=lambda _aid: policy,
        turn_runtime=turn,
        availability=availability,
        agent_ids=["agent_e"],
        pending_messages_fn=lambda aid: rows.get(aid, []),
        mark_processed_fn=lambda aid, ids: processed.extend(ids),
        conversation_fn=conversation or (lambda _cid: []),
        alarm_store=AlarmStore(db),
        poll_seconds=1.0,
    )
    return service, turn, availability, processed


def _empty_error_row(message_id: str = "msg_error") -> dict:
    return {
        "message_id": message_id,
        "from_agent": "agent_a",
        "message_type": "ERROR",
        "conversation_id": "conv_1",
        "trace_id": "trc_1",
        "created_at": "2026-11-16T10:00:00+00:00",
        "payload": json.dumps({"errors": ["缺少 price"]}),
    }


def test_empty_or_non_text_inbox_does_not_wake(db):
    service, turn, _availability, processed = _service(
        db, rows={"agent_e": [_empty_error_row()]})

    started = service.scan_once()

    assert started == 0
    assert turn.calls == []
    assert processed == []


def test_request_message_wakes_idle_agent(db):
    service, turn, _availability, processed = _service(
        db,
        rows={"agent_e": [_row(
            "msg_req", text="请查一下浙江高考物理赋分",
            message_type="REQUEST")]},
    )

    started = service.scan_once()

    assert started == 1
    assert len(turn.calls) == 1
    assert turn.calls[0][0].messages[0].message_type == "REQUEST"
    assert processed == ["msg_req"]


def test_message_wakes_idle_agent_and_consumes_after_success(db):
    rows = {"agent_e": [_row("msg_1")]}
    service, turn, availability, processed = _service(db, rows=rows)

    started = service.scan_once()

    assert started == 1
    assert len(turn.calls) == 1
    assert turn.calls[0][0].agent_id == "agent_e"
    assert turn.calls[0][0].messages[0].message_id == "msg_1"
    assert processed == ["msg_1"]
    assert availability.acquired == 1
    assert availability.idle is True
    runs = AlarmStore(db).recent_runs("agent_e")
    assert runs[0]["kind"] == "message"
    assert runs[0]["outcome"] == "replied"


def test_busy_agent_is_not_interrupted(db):
    service, turn, _availability, processed = _service(
        db,
        rows={"agent_e": [_row("msg_1")]},
        availability=_Availability(idle=False),
    )

    started = service.scan_once()

    assert started == 0
    assert turn.calls == []
    assert processed == []


def test_no_op_consumes_message_and_records_no_notify(db):
    service, _turn, _availability, processed = _service(
        db,
        rows={"agent_e": [_row("msg_1")]},
        turn=_Turn(LifeTurnResult(outcome="no_op", summary="no_op")),
    )

    started = service.scan_once()

    assert started == 1
    assert processed == ["msg_1"]
    runs = AlarmStore(db).recent_runs("agent_e")
    assert runs[0]["outcome"] == "no_notify"


def test_failure_keeps_message_for_retry(db):
    service, turn, _availability, processed = _service(
        db,
        rows={"agent_e": [_row("msg_1")]},
        turn=_Turn(LifeTurnResult(outcome="failed", summary="boom")),
    )

    started = service.scan_once()

    assert started == 1
    assert processed == []
    runs = AlarmStore(db).recent_runs("agent_e")
    assert runs[0]["outcome"] == "failed"


def test_rate_limit_stops_message_wakeups(db):
    service, turn, _availability, processed = _service(
        db,
        rows={"agent_e": [_row("msg_1")]},
        policy=LifePolicy(
            enabled=True, wake_on_message=True,
            max_turns_per_hour=1, min_interval_seconds=0),
    )
    store = AlarmStore(db)
    store.begin_run(
        wakeup_id="old_wake", agent_id="agent_e",
        scheduled_for="2026-11-16T10:00:00+00:00", kind="message")

    started = service.scan_once()

    assert started == 0
    assert turn.calls == []
    assert processed == []


def test_conversation_limit_consumes_and_records_throttled(db):
    service, turn, _availability, processed = _service(
        db,
        rows={"agent_e": [_row("msg_1")]},
        policy=LifePolicy(
            enabled=True, wake_on_message=True,
            max_turns_per_hour=20, max_conversation_turns=1,
            min_interval_seconds=0),
        conversation=lambda _cid: [
            _row("msg_old", payload={"life": True, "auto": True}),
        ],
    )

    started = service.scan_once()

    assert started == 0
    assert turn.calls == []
    assert processed == ["msg_1"]
    runs = AlarmStore(db).recent_runs("agent_e")
    assert runs[0]["outcome"] == "throttled"


def test_pending_message_is_marked_processed_after_success(db):
    rows = {"agent_e": [_row("msg_1")]}
    service, turn, _availability, processed = _service(
        db, rows=rows)

    started = service.scan_once()

    assert started == 1
    assert turn.calls[0][0].messages[0].from_agent == "agent_a"
    assert processed == ["msg_1"]


def test_alarm_wakes_idle_agent(db):
    service, turn, _availability, _ = _service(db)
    event = WakeupEvent(
        wakeup_id="alarm_1",
        agent_id="agent_e",
        reason="检查一下",
        instruction="看看消息",
        created_by="agent_a",
        scheduled_for="2026-11-16T10:00:00+00:00",
    )

    result = service.run_alarm(event)

    assert result.outcome == "replied"
    assert len(turn.calls) == 1
    assert turn.calls[0][0].kind == "alarm"
    assert turn.calls[0][0].created_by == "agent_a"


def test_alarm_is_skipped_when_agent_busy(db):
    service, turn, _availability, _ = _service(
        db, availability=_Availability(idle=False))
    event = WakeupEvent(wakeup_id="alarm_1", agent_id="agent_e")

    result = service.run_alarm(event)

    assert result.outcome == "skipped_busy"
    assert turn.calls == []


def test_disabled_life_rejects_alarm(db):
    service, turn, _availability, _ = _service(
        db, policy=LifePolicy(enabled=False))
    event = WakeupEvent(wakeup_id="alarm_1", agent_id="agent_e")

    result = service.run_alarm(event)

    assert result.outcome == "rejected"
    assert result.summary == "life_disabled"
    assert turn.calls == []


def test_system_sender_does_not_wake_builtin_agent(db):
    rows = {"agent_e": [_row("msg_1", from_agent="system")]}
    service, turn, _availability, _ = _service(db, rows=rows)

    started = service.scan_once()

    assert started == 0
    assert turn.calls == []


def test_passive_message_does_not_wake_but_alarm_delivers_it(db):
    rows = {"agent_e": [_row(
        "msg_mention", payload={
            "kind": "discussion_mention", "wake": False})]}
    service, turn, _availability, processed = _service(db, rows=rows)

    # 被动消息（如 @ 通知）只进信箱，不触发消息唤醒，也不被消费。
    assert service.scan_once() == 0
    assert turn.calls == []
    assert processed == []

    # 下一次真实唤醒（周期/普通闹钟）会把它一起带给 Agent 并消费。
    result = service.run_alarm(WakeupEvent(
        wakeup_id="alarm_cycle", agent_id="agent_e",
        kind="life_cycle", created_by="system",
        scheduled_for="2026-12-29T00:00:00+00:00"))
    assert result.outcome == "replied"
    assert len(turn.calls) == 1
    stimulus = turn.calls[0][0]
    assert stimulus.kind == "alarm"
    assert len(stimulus.messages) == 1
    assert stimulus.messages[0].message_id == "msg_mention"
    assert stimulus.messages[0].is_passive is True
    assert stimulus.senders() == []
    assert stimulus.reply_target_with_reason()[0] == ""
    assert processed == ["msg_mention"]


def test_active_message_wakes_and_includes_passive_inbox(db):
    rows = {"agent_e": [
        _row("msg_mention", payload={
            "kind": "discussion_mention", "wake": False}),
        _row("msg_normal", text="真正的消息"),
    ]}
    service, turn, _availability, processed = _service(db, rows=rows)

    started = service.scan_once()

    assert started == 1
    assert len(turn.calls) == 1
    stimulus = turn.calls[0][0]
    assert [m.message_id for m in stimulus.messages] == [
        "msg_mention", "msg_normal"]
    assert stimulus.senders() == ["agent_a"]
    assert processed == ["msg_mention", "msg_normal"]
