"""Agent 间工作期消息：共享发送校验与 Pi outbox 对齐。"""

from __future__ import annotations

import json
from types import SimpleNamespace

from communication import CommunicationManager, LocalTransport
from communication.recorder import CommunicationRecorder
from storage.database import Database
from work.agent_messaging import (
    MAX_AGENT_MESSAGE_CHARS,
    build_agent_message_payload,
    send_agent_message,
)
from work.pi_comm import PiOutboxBridge


def _setup():
    db = Database(":memory:")
    db.initialize()
    recorder = CommunicationRecorder(db=db, store_payload=True)
    communication = CommunicationManager(LocalTransport(), recorder=recorder)
    for agent_id in ("agent_b", "agent_c"):
        communication.register(
            SimpleNamespace(agent_id=agent_id, name=agent_id),
            capabilities=(),
        )
    return communication, recorder


def test_send_agent_message_delivers_text_message_and_shared_shape():
    communication, recorder = _setup()

    result = send_agent_message(
        communication,
        from_agent="agent_b",
        to_agent="agent_c",
        text="请检查 shared/types.ts",
        task_id="task_1",
    )

    assert result["ok"] is True
    assert result["to"] == "agent_c"
    assert result["message_type"] == "TEXT"
    assert result["message_id"]
    rows = recorder.conversation("conv_task_1_agent_b_agent_c")
    assert len(rows) == 1
    row = rows[0]
    assert row["message_type"] == "TEXT"
    assert row["from_agent"] == "agent_b"
    assert row["to_agent"] == "agent_c"
    assert row["trace_id"] == "task_1"
    assert json.loads(row["payload"]) == build_agent_message_payload(
        "task_1", "请检查 shared/types.ts")


def test_send_agent_message_validation_errors_do_not_send():
    communication, recorder = _setup()
    cases = [
        ({"to_agent": "", "text": "hi"}, "missing_recipient"),
        ({"to_agent": "agent_b", "text": "hi"}, "self_recipient"),
        ({"to_agent": "agent_c", "text": "   "}, "empty_message"),
        ({
            "to_agent": "agent_c",
            "text": "x" * (MAX_AGENT_MESSAGE_CHARS + 1),
        }, "message_too_long"),
    ]
    for params, expected_code in cases:
        result = send_agent_message(
            communication,
            from_agent="agent_b",
            task_id="task_1",
            **params,
        )
        assert result["ok"] is False
        assert result["code"] == expected_code

    unavailable = send_agent_message(
        communication,
        from_agent="agent_b",
        to_agent="agent_f",
        text="hi",
        task_id="task_1",
        unavailable_reason_fn=lambda aid: f"Agent {aid} 已停用或归档",
    )
    assert unavailable["ok"] is False
    assert unavailable["code"] == "agent_unavailable"
    assert "已停用" in unavailable["message"]

    no_comm = send_agent_message(
        None,
        from_agent="agent_b",
        to_agent="agent_c",
        text="hi",
        task_id="task_1",
    )
    assert no_comm["ok"] is False
    assert no_comm["code"] == "communication_unavailable"
    assert recorder.conversation("conv_task_1_agent_b_agent_c") == []


def test_pi_outbox_uses_the_shared_agent_message_shape(tmp_path):
    communication, recorder = _setup()
    bridge = PiOutboxBridge(
        communication,
        actor="agent_b",
        task_id="task_1",
        aieos_dir=tmp_path,
    )
    bridge.pending.mkdir(parents=True)
    (bridge.pending / "msg-1.json").write_text(
        json.dumps({
            "to": "agent_c",
            "text": "注意权限边界",
            "task_id": "task_1",
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    assert bridge.drain_and_send() == 1
    rows = recorder.conversation("conv_task_1_agent_b_agent_c")
    assert len(rows) == 1
    assert json.loads(rows[0]["payload"]) == build_agent_message_payload(
        "task_1", "注意权限边界")
    assert rows[0]["message_type"] == "TEXT"
    assert rows[0]["trace_id"] == "task_1"
    assert (bridge.sent / "msg-1.json").exists()
