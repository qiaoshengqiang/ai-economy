"""分页字段契约：按行用 start_line / max_lines，按字符用 start_char / max_chars。

`offset` / `limit` 只作为执行器 / 适配器里的过渡别名存在；
Agent 能看到的 prompt 与动作 schema 不应再暴露它们，
否则同一组字段在不同动作里会代表不同单位。
"""

from __future__ import annotations

from front.runtime import FrontAgentRuntime


def _front_prompt() -> str:
    runtime = FrontAgentRuntime(
        "agent_a", lambda _prompt: "", agent_name="小艾",
        action_types=(
            "artifact_read", "project_list", "project_read",
            "private_read", "draft_read", "web_search",
        ),
    )
    return runtime._prompt(
        "你好",
        active=[],
        completed=[],
        conversation=[],
        agents=[],
        inspection=[],
        action_history=[],
        context="",
        project_context="",
        memory_facts="",
    )


def test_front_prompt_does_not_expose_ambiguous_paging_fields():
    prompt = _front_prompt()

    assert '"offset"' not in prompt
    assert '"limit"' not in prompt
    assert "start_line" in prompt
    assert "start_char" in prompt
