"""统一最高层系统提示词 + 单 Agent 系统提示词 + 生活层提示词修订。"""

from __future__ import annotations

import json
from types import SimpleNamespace

from core.system_prompt import (
    AGENT_PROMPT_HEADER,
    DEFAULT_WORLD_PROMPT,
    PLATFORM_RULES_HEADER,
    WORLD_PROMPT_HEADER,
    render_system_prompt,
    world_prompt_from_config,
)
from llm.base import LLMResponse
from work.life_policy import LifePolicy
from work.life_tools import LifeTools
from work.life_turn import LifeStimulus, LifeTurnRuntime


def test_compose_system_prompt_layer_order():
    text = render_system_prompt(
        world_prompt_value="WORLD-MARKER",
        platform_rules="PLATFORM-MARKER",
        identity="IDENTITY-MARKER",
        agent_prompt="PERSONA-MARKER",
        role_prompt="ROLE-MARKER",
    )
    order = [
        WORLD_PROMPT_HEADER, "WORLD-MARKER", PLATFORM_RULES_HEADER,
        "PLATFORM-MARKER", "IDENTITY-MARKER", AGENT_PROMPT_HEADER,
        "PERSONA-MARKER", "ROLE-MARKER",
    ]
    positions = [text.index(item) for item in order]
    assert positions == sorted(positions)
    # 空世界提示词回退默认；默认包含创造者态度
    default_text = render_system_prompt(
        world_prompt_value="", platform_rules="RULE")
    assert DEFAULT_WORLD_PROMPT in default_text
    assert "虚拟文明世界" in default_text
    assert "AIEOS" in default_text
    resolved = SimpleNamespace(system={"world_prompt": "CUSTOM"})
    assert world_prompt_from_config(resolved) == "CUSTOM"
    assert world_prompt_from_config(SimpleNamespace(system={})) == (
        DEFAULT_WORLD_PROMPT)


def test_brain_injects_world_then_platform_then_agent_prompt_and_no_duplicate():
    from agents.brain import Brain, BrainSettings

    captured = []

    class _Router:
        def generate(self, **kwargs):
            captured.append(kwargs)
            return LLMResponse(
                content="ok", provider="mock", model="mock",
                input_tokens=1, output_tokens=1, total_tokens=2)

    brain = Brain(
        router=_Router(),
        settings=BrainSettings(
            agent_id="agent_b", provider="mock", model="mock",
            system_prompt="PERSONA-AGENT-B",
            world_prompt="WORLD-UNIFIED",
        ),
    )
    brain.generate(messages="hi", cognitive=False)
    system = captured[-1]["system"]
    assert system.startswith(WORLD_PROMPT_HEADER)
    assert system.index("WORLD-UNIFIED") < system.index("PERSONA-AGENT-B")
    assert system.count(WORLD_PROMPT_HEADER) == 1

    brain.generate(
        messages="hi", system="PLATFORM-LIFE-RULE", cognitive=False)
    system = captured[-1]["system"]
    assert system.index("WORLD-UNIFIED") < system.index("PLATFORM-LIFE-RULE")
    assert system.index("PLATFORM-LIFE-RULE") < system.index("PERSONA-AGENT-B")

    # 已经分层组装过的 system 不重复注入
    composed = render_system_prompt(
        world_prompt_value="WORLD-UNIFIED",
        platform_rules="PLATFORM-LIFE-RULE",
        agent_prompt="PERSONA-AGENT-B",
    )
    brain.generate(messages="hi", system=composed, cognitive=False)
    assert captured[-1]["system"] == composed
    assert captured[-1]["system"].count(WORLD_PROMPT_HEADER) == 1


def _life_runtime():
    class _Agent:
        name = "小博"
        has_brain = True

        def think(self, *args, **kwargs):
            return json.dumps({"reply": "", "actions": []})

    agent = _Agent()
    tools = LifeTools(
        discussion_list=lambda *a, **k: {"ok": True, "threads": []},
        discussion_read=lambda *a, **k: {"ok": True, "rendered": ""},
        discussion_post=lambda *a, **k: {"ok": True},
        discussion_create=lambda *a, **k: {"ok": True},
        discussion_wake_set=lambda *a, **k: {"ok": True},
        discussion_wake_cancel=lambda *a, **k: {"ok": True},
        forum_list=lambda *a, **k: {"ok": True, "threads": []},
        forum_read=lambda *a, **k: {"ok": True},
        forum_thread_create=lambda *a, **k: {"ok": True},
        forum_post=lambda *a, **k: {"ok": True},
    )
    runtime = LifeTurnRuntime(
        agent_lookup=lambda _aid: agent,
        send_fn=lambda **kwargs: {"ok": True},
        system_prompt_fn=lambda _aid: "PERSONA-LIFE",
        world_prompt_fn=lambda _aid: "WORLD-LIFE",
        tools=tools,
    )
    return runtime, agent


def test_life_system_prompt_layers_and_wake_prompt_revisions():
    runtime, agent = _life_runtime()
    stimulus = LifeStimulus(
        agent_id="agent_b", wake_id="wake_life", kind="alarm",
        reason="生活层周期唤醒", instruction="查看消息和讨论区",
    )
    system = runtime._system_prompt(stimulus, agent)
    assert system.startswith(WORLD_PROMPT_HEADER)
    assert system.index("WORLD-LIFE") < system.index("这是 Life 层唤醒")
    assert system.index("这是 Life 层唤醒") < system.index("PERSONA-LIFE")
    assert "主动查看是允许的" in system
    assert "可以多轮执行只读动作" in system

    prompt = runtime._prompt(
        stimulus, LifePolicy(enabled=True),
        discussion_text="========== 讨论区入口（生活区 / 工作区） ==========\n概览")
    # 旧 forum_* 动作不再暴露给模型（尽管 tools 上仍注册了兼容实现）
    for legacy in (
        '"forum_list"', '"forum_read"',
        '"forum_thread_create"', '"forum_post"',
    ):
        assert legacy not in prompt, legacy
    # 统一 discussion_* 动作文档存在
    for action in (
        '"discussion_list"', '"discussion_read"', '"discussion_post"',
        '"discussion_create"', '"discussion_wake_set"',
        '"discussion_wake_cancel"',
    ):
        assert action in prompt
    assert "is_full=true 时不要再 discussion_post" in prompt
    assert "discussion_create 开新主题" in prompt
    assert "is_full=true 时不要继续 discussion_post" in system
    assert "post_count / max_posts / posts_remaining / is_full" in system
    # 点 3：只读范围按能力分开写，不再说只读动作仅用于自己的 Task/私有空间
    assert "只读动作只用于自己参与过的 Task 和自己的私有空间/记忆" not in prompt
    assert "任何 Agent 都可以主动查看生活区和工作区的主题与帖子" in prompt
    assert "未参与的讨论区不会自动推送正文" in prompt
    assert "只有你是该任务讨论区活跃参与者且讨论区 open 时可读" in prompt
    # 点 4：多步循环 / 50 次上限 / 不混用只读与副作用
    assert "第一步只输出只读动作" not in prompt
    assert "一次 wake run 最多 50 次 LLM 调用" in prompt
    assert "可逐步读取多次" in prompt
    assert "不要把只读动作和副作用动作混在同一轮" in prompt
    assert "下一步可以继续只读" in prompt
    # 概览在 prompt 中注入
    assert "========== 讨论区入口（生活区 / 工作区） ==========" in prompt


def test_life_read_results_prompt_mentions_multi_step_and_no_legacy_forum():
    runtime, _agent = _life_runtime()
    prompt = runtime._read_results_prompt(
        "BASE", [{"type": "discussion_read", "ok": True,
                  "output": {"rendered": "hello"}}])
    assert "可以继续输出只读动作" in prompt
    assert "只读动作与副作用动作不要混在同一轮" in prompt
    assert "一次 wake run 最多 50 次 LLM 调用" in prompt


def test_system_prompt_editors_are_exposed_in_settings_ui():
    from pathlib import Path

    static = Path(__file__).resolve().parent.parent / "ui" / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    js = (static / "settings.js").read_text(encoding="utf-8")
    assert 'data-pane="system-world"' in html
    assert 'id="world-prompt"' in html
    assert 'id="agent-system-prompt"' in html
    assert "统一提示词" in html
    assert "Agent 系统提示词" in html
    assert "system.prompt.update" in js
    assert "worldSnapshot" in js
    assert "renderWorldPrompt" in js
    assert "world_prompt" in js
    assert "update.system_prompt" in js
    assert "agent.systemPrompt" in js
