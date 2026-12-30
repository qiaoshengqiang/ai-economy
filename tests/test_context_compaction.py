"""内置引擎上下文压缩：阈值、切分、摘要与失败降级。"""

from __future__ import annotations

from work.context_compaction import (
    COMPACTION_PREFIX,
    COMPACTION_SYSTEM_PROMPT,
    compact_messages,
    should_compact,
)


def test_should_compact_uses_remaining_threshold():
    # 最大 100，剩余阈值 30% → 已用 70 触发。
    assert should_compact(70, 100, 30) is True
    assert should_compact(69, 100, 30) is False
    assert should_compact(100, 100, 30) is True
    # 0 表示关闭 / 无窗口不触发。
    assert should_compact(90, 100, 0) is False
    assert should_compact(90, 0, 30) is False


def test_compact_messages_keeps_initial_task_and_tool_group():
    messages = [
        {"role": "user", "content": "初始任务：实现一个页面"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {"name": "workspace_write",
                             "arguments": "{\"path\":\"a.html\"}"},
            }],
        },
        {"role": "tool", "tool_call_id": "call_1",
         "name": "workspace_write",
         "content": "已写入 a.html " + "x" * 1000},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call_2",
                "type": "function",
                "function": {"name": "workspace_read",
                             "arguments": "{\"path\":\"a.html\"}"},
            }],
        },
        {"role": "tool", "tool_call_id": "call_2",
         "name": "workspace_read", "content": "<html>...</html>"},
    ]
    seen_transcripts = []

    def summarize(transcript):
        seen_transcripts.append(transcript)
        return "已完成页面写入，下一步检查运行效果。"

    result = compact_messages(
        messages,
        summarize=summarize,
        context_window=100,
        keep_recent_tokens=1,
    )

    assert result.compacted is True
    assert result.fallback is False
    assert result.after_tokens < result.before_tokens
    assert seen_transcripts and "a.html" in seen_transcripts[0]
    assert result.messages is not None
    assert result.messages[0] == messages[0]
    assert result.messages[1]["role"] == "user"
    assert result.messages[1]["content"].startswith(COMPACTION_PREFIX)
    assert "已完成页面写入" in result.messages[1]["content"]
    # 最近一段保留 assistant(tool_calls) + 对应 tool 结果。
    recent = result.messages[2:]
    assert [item["role"] for item in recent] == ["assistant", "tool"]
    assert recent[0]["tool_calls"][0]["id"] == "call_2"
    assert recent[1]["tool_call_id"] == "call_2"


def test_compact_messages_falls_back_when_summary_fails():
    messages = [
        {"role": "user", "content": "初始任务"},
        {"role": "assistant", "content": "旧回答 " + "x" * 5000},
        {"role": "tool", "tool_call_id": "c1", "name": "ping",
         "content": "旧工具结果 " + "y" * 5000},
        {"role": "assistant", "content": "最近回答"},
    ]

    def summarize(_transcript):
        raise RuntimeError("summary provider unavailable")

    result = compact_messages(
        messages,
        summarize=summarize,
        context_window=100,
        keep_recent_tokens=1,
    )

    assert result.compacted is True
    assert result.fallback is True
    assert "summary provider unavailable" in result.error
    assert result.messages is not None
    assert result.messages[0] == messages[0]
    assert result.messages[1]["content"].startswith(COMPACTION_PREFIX)
    assert "旧回答" in result.messages[1]["content"]
    assert result.after_tokens < result.before_tokens


def test_compaction_prompt_is_explicit_and_does_not_call_tools():
    assert "上下文压缩助手" in COMPACTION_SYSTEM_PROMPT
    assert "不要调用工具" in COMPACTION_SYSTEM_PROMPT
    assert "不编造" in COMPACTION_SYSTEM_PROMPT
