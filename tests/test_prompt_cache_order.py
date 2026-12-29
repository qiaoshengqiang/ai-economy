"""Prompt cache layout：稳定指令在前，易变上下文在后。"""

from __future__ import annotations

from front.runtime import FrontAgentRuntime


def test_front_prompt_keeps_stable_instructions_before_volatile_context():
    runtime = FrontAgentRuntime(
        "agent_a", lambda _prompt: "", agent_name="小艾",
        action_types=("artifact_read", "private_read", "web_search"),
    )
    prompt = runtime._prompt(
        "你好",
        active=[],
        completed=[],
        conversation=[{"role": "人类", "text": "之前"}],
        agents=[],
        inspection=[],
        action_history=[],
        context="",
        project_context="",
        memory_facts="短期记忆：偏好简洁",
    )

    stable_action = prompt.index("========== Front 动作")
    stable_judgment = prompt.index("========== 任务判断事实")
    stable_intent = prompt.index("========== 意图")
    current_time = prompt.index("当前时间：")
    conversation = prompt.index("========== 最近对话")
    agent_facts = prompt.index("========== Agent 事实")

    memory = prompt.index("========== 记忆（只读")
    assert stable_judgment < memory
    assert stable_action < memory
    assert stable_intent < memory
    assert memory < conversation
    assert conversation < current_time
    assert agent_facts < current_time
