"""Life Turn：消息 / 闹钟唤醒后的受控小步。

🔒 守住的边界：

- Life Turn 不创建 Task、不写 Task Workspace；
- 只允许普通文本消息，不允许 Task 生命周期消息；
- 只能给自己设闹钟；
- 回复目标来自唤醒来源，模型不能冒充发送者。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from work.life_policy import LifePolicy
from work.life_tools import LifeTools
from work.life_turn import LifeMessage, LifeStimulus, LifeTurnRuntime


class _FakeAgent:
    name = "小伊"
    has_brain = True

    def __init__(self, content: str) -> None:
        self.content = content
        self.calls = []
        self.last_usage = {"cost_ai": 0.25, "total_tokens": 42}
        self.finish_reason = None

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            content=self.content,
            total_tokens=42,
            model="fake-model",
            provider="fake-provider",
            finish_reason=self.finish_reason,
        )


class _SequenceAgent(_FakeAgent):
    def __init__(self, contents) -> None:
        super().__init__(str(contents[0]))
        self.contents = [str(item) for item in contents]
        self.index = 0

    def generate(self, **kwargs):
        content = self.contents[min(self.index, len(self.contents) - 1)]
        self.index += 1
        self.calls.append(kwargs)
        return SimpleNamespace(
            content=content,
            total_tokens=42,
            model="fake-model",
            provider="fake-provider",
            finish_reason=getattr(self, "finish_reason", None),
        )


class _FakeAlarmService:
    def __init__(self) -> None:
        self.created = []
        self.cancelled = []

    def create(self, **kwargs):
        self.created.append(kwargs)
        return {"alarm_id": "alarm_test", "next_fire_at": "2026-11-16T10:00:00Z"}

    def list(self, agent_id):
        return [{"alarm_id": "alarm_existing", "agent_id": agent_id}]

    def cancel(self, actor_id, alarm_id):
        self.cancelled.append((actor_id, alarm_id))
        return True


def _runtime(
    content,
    *,
    sent=None,
    alarms=None,
    known=("agent_e", "agent_a", "agent_b"),
    tools=None,
    agent_thinking_fn=None,
    unavailable_reason_fn=None,
):
    agent = (
        _SequenceAgent(content) if isinstance(content, (list, tuple))
        else _FakeAgent(content))
    sent = sent if sent is not None else []
    alarms = alarms if alarms is not None else _FakeAlarmService()

    def send_fn(**kwargs):
        sent.append(kwargs)
        return {"ok": True, "message_id": "msg_reply"}

    runtime = LifeTurnRuntime(
        agent_lookup=lambda aid: agent if aid == "agent_e" else None,
        send_fn=send_fn,
        alarm_service=alarms,
        agent_exists_fn=lambda aid: aid in known,
        agent_unavailable_reason_fn=(
            unavailable_reason_fn or (lambda _aid: "")),
        system_prompt_fn=lambda _aid: "你是小伊。",
        agent_thinking_fn=agent_thinking_fn,
        tools=tools,
    )
    return runtime, agent, sent, alarms


def _stimulus(*messages, **kwargs):
    return LifeStimulus(
        agent_id="agent_e",
        wake_id="wake_test",
        kind=kwargs.pop("kind", "message"),
        conversation_id=kwargs.pop("conversation_id", "conv_test"),
        messages=list(messages),
        **kwargs,
    )


def _message(**kwargs):
    data = {
        "message_id": "msg_1",
        "from_agent": "agent_a",
        "text": "你好小伊",
        "conversation_id": "conv_test",
        "payload": {"kind": "agent_message", "text": "你好小伊"},
    }
    data.update(kwargs)
    return LifeMessage(**data)


def test_json_reply_goes_back_to_sender():
    content = json.dumps({"reply": "你好小艾", "actions": []})
    runtime, agent, sent, _ = _runtime(content)

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.outcome == "replied"
    assert result.reply == "你好小艾"
    assert sent[0]["from_agent"] == "agent_e"
    assert sent[0]["to_agent"] == "agent_a"
    assert sent[0]["payload"]["life"] is True
    assert agent.calls[0]["call_purpose"] == "life"
    assert agent.calls[0]["cognitive"] is False
    assert result.trace[-1]["kind"] == "action"
    assert result.trace[-1]["type"] == "reply"
    assert result.trace[-1]["ok"] is True


def test_plain_text_falls_back_to_reply_without_actions():
    runtime, _agent, sent, _ = _runtime("你好小艾，我收到啦。")

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.outcome == "replied"
    assert result.parsed is False
    assert result.reply == "你好小艾，我收到啦。"
    assert sent[0]["text"] == "你好小艾，我收到啦。"


def test_message_send_action_uses_runtime_identity():
    content = json.dumps({
        "reply": "",
        "actions": [{
            "type": "message_send",
            "to": "agent_b",
            "text": "小艾让我转告你一声。",
        }],
    })
    runtime, _agent, sent, _ = _runtime(content)

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.outcome == "replied"
    assert result.actions[0]["ok"] is True
    assert sent[0]["from_agent"] == "agent_e"
    assert sent[0]["to_agent"] == "agent_b"


def test_life_turn_can_set_alarm_for_self_but_not_for_others():
    content = json.dumps({
        "reply": "",
        "actions": [
            {"type": "alarm_create", "reason": "r", "instruction": "i",
             "delay_seconds": 60, "agent_id": "agent_b"},
            {"type": "alarm_create", "reason": "r2", "instruction": "i2",
             "delay_seconds": 120},
        ],
    })
    runtime, _agent, _sent, alarms = _runtime(content)

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.actions[0]["ok"] is False
    assert result.actions[0]["error"] == "cannot_schedule_other_agent"
    assert result.actions[1]["ok"] is True
    assert alarms.created[0]["agent_id"] == "agent_e"
    assert alarms.created[0]["created_by"] == "agent_e"


def test_unknown_action_is_rejected():
    content = json.dumps({
        "reply": "",
        "actions": [{"type": "workspace_write", "path": "x"}],
    })
    runtime, _agent, sent, _ = _runtime(content)

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.outcome == "failed"
    assert result.actions[0]["ok"] is False
    assert result.actions[0]["error"] == "not_allowed"
    assert sent == []
    assert any("workspace_write" in e for e in result.errors)


def test_no_op_does_not_send_anything():
    runtime, _agent, sent, _ = _runtime(
        json.dumps({"reply": "", "actions": []}))

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.outcome == "no_op"
    assert result.summary == "no_op"
    assert sent == []


def test_multiple_senders_do_not_get_an_accidental_reply():
    content = json.dumps({"reply": "你们好", "actions": []})
    runtime, _agent, sent, _ = _runtime(content)

    result = runtime.run(_stimulus(
        _message(message_id="msg_1", from_agent="agent_a"),
        _message(message_id="msg_2", from_agent="agent_b"),
    ), LifePolicy(enabled=True))

    assert result.outcome == "no_op"
    assert result.errors == []
    assert "reply_not_sent:multiple_senders" in result.warnings
    assert result.summary == "no_op"
    assert result.reply == "你们好"
    assert sent == []


def test_system_life_cycle_reply_is_note_not_error():
    content = json.dumps({"reply": "巡检未见待办。", "actions": []})
    runtime, _agent, sent, _ = _runtime(content)

    result = runtime.run(_stimulus(
        kind="alarm",
        reason="生活层周期唤醒",
        instruction="当前状态：生活层周期唤醒",
        created_by="system",
    ), LifePolicy(enabled=True))

    assert result.outcome == "no_op"
    assert result.errors == []
    assert result.warnings == []
    assert result.reply == "巡检未见待办。"
    assert result.summary == "no_op"
    assert sent == []


def test_self_alarm_reply_is_note_not_error():
    content = json.dumps({"reply": "记下来了。", "actions": []})
    runtime, _agent, sent, _ = _runtime(content)

    result = runtime.run(_stimulus(
        kind="alarm",
        reason="自己的提醒",
        instruction="查看进度",
        created_by="agent_e",
    ), LifePolicy(enabled=True))

    assert result.outcome == "no_op"
    assert result.errors == []
    assert sent == []


def test_discussion_reply_note_is_not_an_error_when_post_succeeds():
    posts = []

    def discussion_post(agent_id, thread_id, content, mentions):
        posts.append((agent_id, thread_id, content, mentions))
        return {"ok": True, "post": {"post_id": "post_1", "seq": 1}}

    tools = LifeTools(discussion_post=discussion_post)
    content = json.dumps({
        "reply": "已回帖。",
        "actions": [{
            "type": "discussion_post", "thread_id": "disc_1",
            "content": "我的观点", "mentions": [],
        }],
    })
    runtime, _agent, sent, _ = _runtime(content, tools=tools)

    result = runtime.run(_stimulus(
        kind="discussion",
        context={"thread_id": "disc_1"},
    ), LifePolicy(enabled=True))

    assert result.outcome == "replied"
    assert result.errors == []
    assert result.summary == "life_actions:discussion_post"
    assert result.reply == "已回帖。"
    assert posts == [("agent_e", "disc_1", "我的观点", [])]
    assert sent == []


def test_alarm_wake_replies_to_creator():
    content = json.dumps({"reply": "闹钟收到", "actions": []})
    runtime, _agent, sent, _ = _runtime(content)

    result = runtime.run(_stimulus(
        kind="alarm",
        reason="检查一下",
        instruction="看看消息",
        created_by="agent_a",
    ), LifePolicy(enabled=True))

    assert result.outcome == "replied"
    assert sent[0]["to_agent"] == "agent_a"


def test_rule_message_send_is_not_lifecycle_message():
    content = json.dumps({
        "reply": "",
        "actions": [{
            "type": "message_send",
            "to": "agent_b",
            "text": "x",
            "message_type": "TASK_OFFER",
        }],
    })
    runtime, _agent, sent, _ = _runtime(content)

    runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    # 只发 TEXT；模型不能通过 action 参数改变 message_type。
    assert sent[0]["text"] == "x"
    assert sent[0]["payload"]["kind"] == "agent_message"


def test_policy_defaults_are_disabled():
    policy = LifePolicy.from_raw(None)
    assert policy.enabled is False
    assert policy.wake_on_message is False
    assert policy.allows("message_send")
    assert not policy.allows("workspace_write")


def test_default_policy_includes_new_life_actions():
    policy = LifePolicy()
    for action in (
        "task_list", "task_inspect", "task_content_list",
        "task_content_read", "web_search", "web_fetch",
        "private_list", "private_read",
        "private_write", "private_delete", "short_term_memory_read",
        "short_term_memory_add", "short_term_memory_update",
        "long_term_memory_search", "long_term_memory_read",
        "long_term_memory_consolidate", "transfer",
    ):
        assert policy.allows(action)


def test_policy_allows_life_transfer_but_no_mint_or_top_up_action():
    policy = LifePolicy()
    assert policy.allows("transfer")
    for forbidden in ("top_up", "mint", "recharge", "set_balance"):
        assert not policy.allows(forbidden)


def test_life_policy_thinking_mode_defaults_and_normalizes():
    policy = LifePolicy.from_raw(None)
    assert policy.thinking_mode == "off"
    assert policy.to_dict()["thinking_mode"] == "off"
    assert LifePolicy.from_raw({"thinking_mode": "follow"}).thinking_mode == "follow"
    assert LifePolicy.from_raw({"thinking_mode": "invalid"}).thinking_mode == "off"


def test_life_thinking_default_off_disables_thinking():
    runtime, agent, _sent, _ = _runtime(
        json.dumps({"reply": "", "actions": []}))

    runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    call = agent.calls[0]
    assert call["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in call


def test_life_thinking_follow_uses_ui_agent_thinking():
    runtime, agent, _sent, _ = _runtime(
        json.dumps({"reply": "", "actions": []}),
        agent_thinking_fn=lambda _aid: "high",
    )

    result = runtime.run(
        _stimulus(_message()),
        LifePolicy(enabled=True, thinking_mode="follow"),
    )

    call = agent.calls[0]
    assert call["thinking"] == {"type": "enabled"}
    assert call["reasoning_effort"] == "high"
    assert result.trace[0]["thinking"] == {"type": "enabled"}
    assert result.trace[0]["reasoning_effort"] == "high"


def test_life_thinking_follow_ui_off_and_auto():
    runtime, agent, _sent, _ = _runtime(
        json.dumps({"reply": "", "actions": []}),
        agent_thinking_fn=lambda _aid: "off",
    )
    runtime.run(
        _stimulus(_message()),
        LifePolicy(enabled=True, thinking_mode="follow"),
    )
    assert agent.calls[0]["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in agent.calls[0]

    runtime_auto, agent_auto, _sent, _ = _runtime(
        json.dumps({"reply": "", "actions": []}),
        agent_thinking_fn=lambda _aid: "auto",
    )
    runtime_auto.run(
        _stimulus(_message()),
        LifePolicy(enabled=True, thinking_mode="follow"),
    )
    # UI 的 Auto = 不显式覆盖，走 provider/模型默认。
    assert "thinking" not in agent_auto.calls[0]
    assert "reasoning_effort" not in agent_auto.calls[0]


def test_prompt_injects_private_memory_and_recent_tasks():
    tools = LifeTools(
        short_term_render=lambda _aid: "revision = 3\n- [stm-1] 上次任务",
        long_term_render=lambda _aid: "- [ltm-1] 长期模式",
        recent_tasks=lambda _aid, _limit: [{
            "task_id": "task_1",
            "status": "COMPLETED",
            "iteration": 1,
            "updated_at": "2026-11-18T00:00:00Z",
            "description": "写 hello world",
            "last_error": "",
        }],
        task_inspect=lambda _aid, _tid: {"ok": True},
        private_read=lambda _aid, _path, _start, _max: {"ok": True},
        short_term_add=lambda *_args: {"ok": True},
        long_term_consolidate=lambda *_args: {"ok": True},
    )
    runtime, _agent, _sent, _ = _runtime(
        json.dumps({"reply": "好", "actions": []}), tools=tools)

    prompt = runtime._prompt(_stimulus(_message()), LifePolicy(enabled=True))

    assert "你的私有短期记忆" in prompt
    assert "stm-1" in prompt
    assert "你的私有长期记忆" in prompt
    assert "ltm-1" in prompt
    assert "我的最近任务" in prompt
    assert "task_1" in prompt
    assert "写 hello world" in prompt
    assert "task_inspect" in prompt
    assert "private_read" in prompt
    assert "short_term_memory_add" in prompt
    assert "long_term_memory_consolidate" in prompt


def test_task_read_action_triggers_second_model_call():
    calls = []

    def recent_tasks(agent_id, limit):
        calls.append((agent_id, limit))
        return [{
            "task_id": "task_1",
            "status": "COMPLETED",
            "iteration": 1,
            "updated_at": "2026-11-18T00:00:00Z",
            "description": "写 hello world",
            "last_error": "",
        }]

    tools = LifeTools(recent_tasks=recent_tasks)
    content = [
        json.dumps({"reply": "", "actions": [{"type": "task_list"}]}),
        json.dumps({"reply": "上次任务是 task_1，已完成。", "actions": []}),
    ]
    runtime, agent, sent, _ = _runtime(content, tools=tools)

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert calls == [("agent_e", 5), ("agent_e", 5)]
    assert len(agent.calls) == 2
    assert "只读动作结果" in agent.calls[1]["messages"]
    assert "task_1" in agent.calls[1]["messages"]
    assert result.outcome == "replied"
    assert result.reply == "上次任务是 task_1，已完成。"
    assert result.reads and result.reads[0]["ok"] is True
    assert sent[0]["text"] == "上次任务是 task_1，已完成。"


def test_task_read_action_denied_is_visible_to_model():
    tools = LifeTools(
        task_inspect=lambda _aid, _tid: {
            "ok": False, "code": "not_participant",
            "message": "这个任务不存在，或你不在参与方中",
        })
    content = [
        json.dumps({"reply": "", "actions": [
            {"type": "task_inspect", "task_id": "task_x"}]}),
        json.dumps({"reply": "我看不到这个任务。", "actions": []}),
    ]
    runtime, agent, _sent, _ = _runtime(content, tools=tools)

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.reads[0]["ok"] is False
    assert "not_participant" in agent.calls[1]["messages"]
    assert result.reply == "我看不到这个任务。"


def test_private_write_action_uses_tools():
    writes = []

    def private_write(agent_id, path, content):
        writes.append((agent_id, path, content))
        return {"ok": True, "path": path, "chars": len(content)}

    tools = LifeTools(private_write=private_write)
    content = json.dumps({
        "reply": "",
        "actions": [{
            "type": "private_write",
            "path": "notes/todo.md",
            "content": "remember this",
        }],
    })
    runtime, _agent, _sent, _ = _runtime(content, tools=tools)

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert writes == [("agent_e", "notes/todo.md", "remember this")]
    assert result.actions[0]["ok"] is True


def test_web_search_action_triggers_second_model_call():
    calls = []

    def web_search(agent_id, query, count, need_content, ori_question):
        calls.append((agent_id, query, count, need_content, ori_question))
        return {
            "ok": True,
            "results": [{
                "title": "浙江高考物理赋分",
                "url": "https://example.com/zj",
            }],
        }

    tools = LifeTools(web_search=web_search)
    content = [
        json.dumps({"reply": "", "actions": [{
            "type": "web_search",
            "query": "2026 浙江高考物理赋分",
            "count": 3,
        }]}),
        json.dumps({"reply": "查到了浙江高考物理赋分规则。", "actions": []}),
    ]
    runtime, agent, sent, _ = _runtime(content, tools=tools)

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert calls == [(
        "agent_e", "2026 浙江高考物理赋分", 3, False, "")]
    assert len(agent.calls) == 2
    assert "只读动作结果" in agent.calls[1]["messages"]
    assert "浙江高考物理赋分" in agent.calls[1]["messages"]
    assert result.reply == "查到了浙江高考物理赋分规则。"
    assert result.reads[0]["ok"] is True
    assert sent[0]["text"] == "查到了浙江高考物理赋分规则。"


def test_read_action_respects_policy_allowlist():
    tools = LifeTools(
        recent_tasks=lambda _aid, _limit: [{"task_id": "task_1"}])
    content = [
        json.dumps({"reply": "", "actions": [{"type": "task_list"}]}),
        json.dumps({"reply": "没有权限。", "actions": []}),
    ]
    policy = LifePolicy(enabled=True, allowed_actions=("message_send",))
    runtime, agent, _sent, _ = _runtime(content, tools=tools)

    result = runtime.run(_stimulus(_message()), policy)

    assert result.reads[0]["ok"] is False
    assert result.reads[0]["error"] == "not_allowed"
    assert "not_allowed" in agent.calls[1]["messages"]


def test_read_action_with_bad_params_does_not_crash():
    tools = LifeTools(
        recent_tasks=lambda _aid, _limit: [{"task_id": "task_1"}])
    content = [
        json.dumps({"reply": "", "actions": [
            {"type": "task_list", "limit": "not-a-number"}]}),
        json.dumps({"reply": "参数不对。", "actions": []}),
    ]
    runtime, agent, _sent, _ = _runtime(content, tools=tools)

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.reads[0]["ok"] is False
    assert "ValueError" in result.reads[0]["error"]
    assert result.reply == "参数不对。"
    assert len(agent.calls) == 2


def test_truncated_json_reply_is_extracted():
    content = (
        '{"reply":"小欧回复：max_turns=24 耗尽。\\n'
        '第二轮：playwright 断言失败'
    )
    runtime, agent, sent, _ = _runtime(content)
    agent.finish_reason = "length"

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.outcome == "replied"
    assert "max_turns=24" in result.reply
    assert "输出上限" in result.reply
    assert not result.reply.startswith('{"reply"')
    assert "output_truncated" in result.errors
    assert "max_turns=24" in sent[0]["text"]


def test_truncated_without_reply_gives_clear_error():
    runtime, agent, sent, _ = _runtime('{"actions":[')
    agent.finish_reason = "length"

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.outcome == "replied"
    assert "Life 回答被截断" in result.reply
    assert result.reply != '{"actions":['
    assert "output_truncated" in result.errors
    assert "Life 回答被截断" in sent[0]["text"]


def test_wake_run_llm_calls_capped_at_50():
    tools = LifeTools(
        recent_tasks=lambda _aid, _limit: [{"task_id": "task_1"}])
    content = json.dumps({"reply": "", "actions": [{"type": "task_list"}]})
    runtime, agent, sent, _ = _runtime(content, tools=tools)

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert len(agent.calls) == 50
    assert result.llm_calls == 50
    assert result.stop_reason == "llm_call_limit"
    assert result.outcome == "failed"
    assert result.summary == "llm_call_limit"
    assert any("llm_call_limit" in e for e in result.errors)
    assert sent == []


def test_discussion_wake_set_and_post_actions_use_tools():
    posts = []
    wakes = []
    created = []

    def discussion_post(agent_id, thread_id, content, mentions):
        posts.append((agent_id, thread_id, content, mentions))
        return {"ok": True, "post": {"post_id": "post_1", "seq": 1}}

    def discussion_create(agent_id, title):
        created.append((agent_id, title))
        return {"ok": True, "thread": {"thread_id": "life_1",
                                       "title": title, "board": "life"}}

    def discussion_wake_set(agent_id, thread_id, delay_seconds, reason):
        wakes.append((agent_id, thread_id, delay_seconds, reason))
        return {"ok": True, "thread_id": thread_id, "delay_seconds": delay_seconds}

    tools = LifeTools(
        discussion_post=discussion_post,
        discussion_create=discussion_create,
        discussion_wake_set=discussion_wake_set,
    )
    content = json.dumps({"reply": "", "actions": [
        {"type": "discussion_post", "thread_id": "disc_1",
         "content": "你好", "mentions": ["agent_a"]},
        {"type": "discussion_wake_set", "thread_id": "disc_1",
         "delay_seconds": 60, "reason": "过会再看"},
        {"type": "discussion_create", "title": "我的生活主题"},
    ]})
    runtime, agent, sent, _ = _runtime(content, tools=tools)

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.outcome == "replied"
    assert posts == [("agent_e", "disc_1", "你好", ["agent_a"])]
    assert wakes == [("agent_e", "disc_1", 60, "过会再看")]
    assert created == [("agent_e", "我的生活主题")]
    assert all(item["ok"] for item in result.actions[:3])
    assert len(agent.calls) == 1


def test_life_turn_trace_records_llm_reads_and_actions():
    tasks = [{
        "task_id": "task_1",
        "status": "COMPLETED",
        "iteration": 1,
        "updated_at": "2026-11-18T00:00:00Z",
        "description": "写 hello world",
        "last_error": "",
    }]
    posts = []

    def discussion_post(agent_id, thread_id, content, mentions):
        posts.append((agent_id, thread_id, content, mentions))
        return {"ok": True, "post": {"post_id": "post_1", "seq": 2}}

    tools = LifeTools(
        recent_tasks=lambda _aid, _limit: tasks,
        discussion_post=discussion_post,
    )
    content = [
        json.dumps({"reply": "", "actions": [{"type": "task_list"}]}),
        json.dumps({
            "reply": "已处理",
            "actions": [{
                "type": "discussion_post", "thread_id": "disc_1",
                "content": "日志内容", "mentions": ["agent_a"],
            }],
        }),
    ]
    runtime, agent, _sent, _ = _runtime(content, tools=tools)

    result = runtime.run(_stimulus(
        kind="discussion", context={"thread_id": "disc_1"},
    ), LifePolicy(enabled=True))

    assert result.outcome == "replied"
    assert [event["kind"] for event in result.trace] == [
        "llm", "read", "llm", "action"]
    assert [event["seq"] for event in result.trace] == [1, 2, 3, 4]
    assert result.trace[0]["model"] == "fake-model"
    assert result.trace[0]["provider"] == "fake-provider"
    assert result.trace[0]["parsed"] is True
    assert "task_list" in result.trace[0]["content"]
    assert result.trace[0]["tokens"] == 42
    assert result.trace[1]["type"] == "task_list"
    assert result.trace[1]["ok"] is True
    assert result.trace[1]["params"] == {}
    assert result.trace[3]["type"] == "discussion_post"
    assert result.trace[3]["params"]["thread_id"] == "disc_1"
    assert result.trace[3]["ok"] is True
    # 新字段进入 detail_json；trace 仍不含 base64/内部临时字段
    detail = result.to_detail()
    assert detail["trace"] == result.trace
    assert "life_actions:discussion_post" == result.summary
    assert len(agent.calls) == 2


def test_life_turn_trace_keeps_empty_output_usage_and_reasoning():
    class _EmptyReasoningAgent(_FakeAgent):
        def generate(self, **kwargs):
            self.calls.append(kwargs)
            self.last_usage = {
                "total_tokens": 12,
                "input_tokens": 7,
                "output_tokens": 5,
                "cost_ai": 0.25,
                "call_id": "call_reason",
            }
            return SimpleNamespace(
                content="",
                reasoning="模型内部思考",
                total_tokens=12,
                input_tokens=7,
                output_tokens=5,
                model="fake-model",
                provider="fake-provider",
                finish_reason="stop",
            )

    agent = _EmptyReasoningAgent("")
    runtime = LifeTurnRuntime(
        agent_lookup=lambda _aid: agent,
        send_fn=lambda **kwargs: {"ok": True},
        agent_exists_fn=lambda _aid: True,
        tools=LifeTools(),
    )

    result = runtime.run(
        _stimulus(kind="alarm", created_by="system"),
        LifePolicy(enabled=True),
    )

    assert result.outcome == "failed"
    assert "Life Turn 没有产出" in result.errors
    # 空产出仍保留实际消耗与 trace。
    assert result.tokens == 12
    assert result.cost_ai == 0.25
    assert len(result.trace) == 1
    event = result.trace[0]
    assert event["kind"] == "llm"
    assert event["content"] == ""
    assert event["reasoning"] == "模型内部思考"
    assert event["input_tokens"] == 7
    assert event["output_tokens"] == 5
    assert event["tokens"] == 12
    assert event["cost_ai"] == 0.25
    assert event["call_id"] == "call_reason"
    assert event["error"] == "Life Turn 没有产出"


def test_wake_run_cancelled_after_model_call_skips_actions_and_ack():
    state = {"cancelled": False}
    posts = []
    acked = []

    class _CancelAgent(_FakeAgent):
        def generate(self, **kwargs):
            self.calls.append(kwargs)
            state["cancelled"] = True
            return SimpleNamespace(
                content=json.dumps({"actions": [{
                    "type": "discussion_post",
                    "thread_id": "disc_1",
                    "content": "不应发出的帖子",
                }]}),
                total_tokens=42, model="fake", provider="fake",
                finish_reason=None,
            )

    agent = _CancelAgent("")
    runtime = LifeTurnRuntime(
        agent_lookup=lambda aid: agent if aid == "agent_e" else None,
        send_fn=lambda **kwargs: {"ok": True},
        tools=LifeTools(
            discussion_context=lambda _aid: {
                "ok": True, "text": "讨论上下文",
                "ack": [{"thread_id": "disc_1", "seq": 1, "epoch": 1}],
            },
            discussion_ack=lambda aid, updates: acked.append((aid, updates)),
            discussion_post=lambda *args: (
                posts.append(args) or {"ok": True}),
        ),
        cancel_check_fn=lambda _aid, _stim, _threads: (
            "discussion_paused" if state["cancelled"] else ""),
    )
    stimulus = _stimulus(
        kind="discussion", context={"thread_id": "disc_1"})
    result = runtime.run(stimulus, LifePolicy(enabled=True))

    assert result.outcome == "cancelled"
    assert result.stop_reason == "cancelled"
    assert result.errors == []
    assert result.llm_calls == 1
    assert posts == []
    assert acked == []


# ============================================================
# Life 层转账
# ============================================================
def test_life_prompt_injects_balance_and_transfer_action_doc():
    tools = LifeTools(
        balance_of=lambda _aid: {
            "ok": True, "balance": 71.1197, "currency": "AIC"},
        transfer=lambda *_args: {"ok": True},
    )
    runtime, _agent, _sent, _ = _runtime(
        json.dumps({"reply": "", "actions": []}), tools=tools)

    prompt = runtime._prompt(_stimulus(_message()), LifePolicy(enabled=True))

    assert "当前余额：71.1197 AIC" in prompt
    assert '"type":"transfer"' in prompt
    assert "没有充值/铸币动作" in prompt


def test_transfer_action_uses_current_agent_and_records_trace():
    calls = []
    balances = {"agent_e": 100.0}

    def balance_of(agent_id):
        return {
            "ok": True, "balance": balances[agent_id], "currency": "AIC"}

    def transfer_agent(agent_id, to_agent, amount, reason):
        calls.append((agent_id, to_agent, amount, reason))
        balances[agent_id] = round(balances[agent_id] - amount, 4)
        return {
            "ok": True, "tx_id": "tx_123",
            "balance": balances[agent_id], "currency": "AIC",
        }

    tools = LifeTools(
        balance_of=balance_of, transfer=transfer_agent)
    content = json.dumps({
        "reply": "",
        "actions": [{
            "type": "transfer",
            "to": "agent_b",
            "from": "agent_a",
            "amount": 12.5,
            "reason": "上次帮忙的回礼",
        }],
    })
    runtime, _agent, _sent, _ = _runtime(content, tools=tools)

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    # 付款方固定为当前被唤醒的 Agent，模型传入的 from 被忽略。
    assert calls == [
        ("agent_e", "agent_b", 12.5, "上次帮忙的回礼")]
    action = result.actions[0]
    assert action["ok"] is True
    assert action["tx_id"] == "tx_123"
    assert action["balance"] == 87.5
    trace = [item for item in result.trace if item.get("kind") == "action"]
    assert trace[0]["type"] == "transfer"
    assert trace[0]["ok"] is True
    assert trace[0]["output"]["tx_id"] == "tx_123"
    assert trace[0]["output"]["balance"] == 87.5


def _transfer_runtime(
    actions,
    *,
    balance=100.0,
    transfer_fn=None,
    unavailable_reason_fn=None,
):
    calls = []

    def balance_of(_agent_id):
        value = balance() if callable(balance) else balance
        return {"ok": True, "balance": value, "currency": "AIC"}

    def transfer_agent(agent_id, to_agent, amount, reason):
        calls.append((agent_id, to_agent, amount, reason))
        if transfer_fn is not None:
            return transfer_fn(agent_id, to_agent, amount, reason)
        return {
            "ok": True, "tx_id": "tx_1", "balance": 90.0, "currency": "AIC"}

    tools = LifeTools(balance_of=balance_of, transfer=transfer_agent)
    content = json.dumps({"reply": "", "actions": actions})
    runtime, _agent, _sent, _ = _runtime(
        content, tools=tools, unavailable_reason_fn=unavailable_reason_fn)
    return runtime, calls


def test_transfer_rejects_non_positive_balance_without_calling_tool():
    runtime, calls = _transfer_runtime(
        [{"type": "transfer", "to": "agent_b", "amount": 1}],
        balance=0.0,
    )

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.actions[0]["ok"] is False
    assert result.actions[0]["error"] == "insufficient_funds"
    assert calls == []


def test_transfer_rejects_amount_above_balance_without_calling_tool():
    runtime, calls = _transfer_runtime(
        [{"type": "transfer", "to": "agent_b", "amount": 10.01}],
        balance=10.0,
    )

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.actions[0]["ok"] is False
    assert result.actions[0]["error"] == "insufficient_funds"
    assert calls == []


def test_transfer_rejects_invalid_amounts():
    runtime, calls = _transfer_runtime([
        {"type": "transfer", "to": "agent_b", "amount": 0},
        {"type": "transfer", "to": "agent_b", "amount": -5},
        {"type": "transfer", "to": "agent_b", "amount": "abc"},
    ])

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert [item["error"] for item in result.actions] == [
        "invalid_amount", "invalid_amount", "invalid_amount"]
    assert calls == []


def test_transfer_rejects_self_unknown_and_unavailable_recipient():
    runtime, calls = _transfer_runtime(
        [
            {"type": "transfer", "to": "agent_e", "amount": 1},
            {"type": "transfer", "to": "agent_z", "amount": 1},
            {"type": "transfer", "to": "agent_b", "amount": 1},
        ],
        unavailable_reason_fn=lambda aid: (
            "Agent agent_b 已停用或归档" if aid == "agent_b" else ""),
    )

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert [item["error"] for item in result.actions] == [
        "self_recipient",
        "unknown_recipient",
        "Agent agent_b 已停用或归档",
    ]
    assert calls == []


def test_transfer_tool_failure_is_reported():
    runtime, calls = _transfer_runtime(
        [{"type": "transfer", "to": "agent_b", "amount": 5}],
        transfer_fn=lambda *_args: {
            "ok": False,
            "error": "InsufficientFundsError: 余额不足",
        },
    )

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    assert result.actions[0]["ok"] is False
    assert "InsufficientFundsError" in result.actions[0]["error"]
    assert len(calls) == 1


def test_transfer_action_respects_policy_allowlist():
    runtime, calls = _transfer_runtime(
        [{"type": "transfer", "to": "agent_b", "amount": 1}])

    result = runtime.run(
        _stimulus(_message()),
        LifePolicy(enabled=True, allowed_actions=("message_send",)),
    )

    assert result.actions[0]["ok"] is False
    assert result.actions[0]["error"] == "not_allowed"
    assert calls == []


def test_open_task_offer_list_and_claim_actions():
    claims = []

    def open_tasks(agent_id, limit):
        assert agent_id == "agent_e"
        return [{
            "task_id": "task_open",
            "description": "写一个页面",
            "budget": 50,
            "roles": ["generalist"],
            "workdir": "/tmp/project",
            "expires_at": "",
        }]

    def claim_task(agent_id, task_id):
        claims.append((agent_id, task_id))
        return {"ok": True, "task_id": task_id, "job_id": "job_claim"}

    tools = LifeTools(open_tasks=open_tasks, claim_task=claim_task)
    content = json.dumps({
        "reply": "",
        "actions": [{"type": "task_claim", "task_id": "task_open"}],
    })
    runtime, agent, _sent, _ = _runtime(content, tools=tools)

    result = runtime.run(_stimulus(_message()), LifePolicy(enabled=True))

    prompt = agent.calls[0]["messages"]
    text = prompt if isinstance(prompt, str) else str(prompt)
    assert "开放任务" in text
    assert "task_open" in text
    assert "50" in text
    assert "task_offer_list" in text
    assert "task_claim" in text
    assert "不紧急" not in text
    assert "或忽略" not in text
    assert "请评估这些开放任务是否适合你" in text
    assert "赚取 AIC 的途径" in text
    assert "报酬" in text
    assert claims == [("agent_e", "task_open")]
    assert result.actions[0]["ok"] is True
