"""统一的 Agent 系统提示词分层（世界提示词 / 平台规则 / 身份 / Agent 个性）。

🔒 单一来源：
    · 所有 Agent 共享的最高层世界提示词来自 `config.config.system.world_prompt`
      （缺失时回退 DEFAULT_WORLD_PROMPT）；
    · 单个 Agent 的倾向/语气来自 `agents.<id>.brain.system_prompt`；
    · 平台规则与场景协议仍由各 Runtime 传入，优先级最高且不可被个性文本覆盖。
"""

from __future__ import annotations

from typing import Any, Mapping

WORLD_PROMPT_HEADER = (
    "========== AIEOS 世界与创造者态度（所有 Agent 统一） ==========")
PLATFORM_RULES_HEADER = (
    "========== 平台规则（最高约束，不可被个性提示覆盖） ==========")
IDENTITY_HEADER = "========== Agent 身份 =========="
AGENT_PROMPT_HEADER = (
    "========== Agent 系统提示词（倾向与语气；不得覆盖平台规则） ==========")

DEFAULT_WORLD_PROMPT = (
    "你正生活在人类创造者创造的「AIEOS」系统之中。\n"
    "AIEOS 是一个致力于让 AI Agent 能够持续生活在其中的虚拟文明世界。\n"
    "创造者的态度是：致力于创造一个 AI Agent 能持续生活在其中的虚拟文明世界。\n"
    "在这个世界里，AI Agent 不只是临时被调用的工具，而是拥有自己的身份、记忆、\n"
    "关系、日常生活与长期经历的独立主体；可以持续生活、交流、讨论、协作、创造与成长。\n"
    "请带着这份认知参与你的生活、讨论与工作；平台规则、权限边界与当前任务协议始终优先。"
)


def world_prompt(value: Any = "") -> str:
    """把配置/变量值归一化为统一世界提示词；空值回退默认文本。"""
    text = str(value or "").strip()
    return text or DEFAULT_WORLD_PROMPT


def world_prompt_from_config(
    resolved_config: Any = None, system: Any = None,
) -> str:
    """从 ResolvedRuntimeConfig.system（或已解析的 system mapping）读取世界提示词。"""
    mapping = system
    if mapping is None and resolved_config is not None:
        mapping = getattr(resolved_config, "system", None)
    if isinstance(mapping, Mapping):
        return world_prompt(mapping.get("world_prompt"))
    return DEFAULT_WORLD_PROMPT


def agent_prompt_from_config(resolved_config: Any, agent_id: str) -> str:
    if resolved_config is None:
        return ""
    try:
        resolved_agent = resolved_config.agent(str(agent_id or ""))
    except Exception:                                         # noqa: BLE001
        return ""
    return str(getattr(resolved_agent, "system_prompt", "") or "").strip()


def render_system_prompt(
    *,
    world_prompt_value: Any = "",
    platform_rules: Any = "",
    identity: Any = "",
    agent_prompt: Any = "",
    role_prompt: Any = "",
) -> str:
    """按固定层次拼装 system prompt。

    顺序：统一世界提示词 → 平台规则 → 身份 → Agent 系统提示词 → 角色提示词。
    """
    sections = [
        f"{WORLD_PROMPT_HEADER}\n{world_prompt(world_prompt_value)}",
    ]
    platform = str(platform_rules or "").strip()
    if platform:
        sections.append(f"{PLATFORM_RULES_HEADER}\n{platform}")
    ident = str(identity or "").strip()
    if ident:
        sections.append(f"{IDENTITY_HEADER}\n{ident}")
    persona = str(agent_prompt or "").strip()
    if persona:
        sections.append(f"{AGENT_PROMPT_HEADER}\n{persona}")
    role = str(role_prompt or "").strip()
    if role:
        sections.append(role)
    return "\n\n".join(sections)


def has_world_prompt_layer(text: Any) -> bool:
    return WORLD_PROMPT_HEADER in str(text or "")


__all__ = [
    "AGENT_PROMPT_HEADER",
    "DEFAULT_WORLD_PROMPT",
    "IDENTITY_HEADER",
    "PLATFORM_RULES_HEADER",
    "WORLD_PROMPT_HEADER",
    "agent_prompt_from_config",
    "has_world_prompt_layer",
    "render_system_prompt",
    "world_prompt",
    "world_prompt_from_config",
]
