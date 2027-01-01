"""
Front 层数据契约
=================

Brief 承载来源分层的 Work 指令：

    human_text   Human 对 Front 的原话（不一定是需求）
    task_text    Front 给 Worker 的任务说明（Worker 执行的内容）
    front_notes  Front 自己的判断 / 建议（非硬要求）
    files        Front 准备好的文件
    reply_style  Front 要求的回复格式

🔒 `reply` 只给人类看，不是 Worker 指令。
Result 是 Work 回到 Front 的**可读结果**，不是 Task 状态。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from core.identity import utc_now_iso


class FrontIntent:
    """Front 对 Human 输入的意图分类。"""

    #: 直接回答，不创建任何工作
    DIRECT_REPLY = "direct_reply"
    #: 新工作 → Brief → Team Lead 创建 Task
    HANDOFF = "handoff"
    #: 对已完成 Task 的返工 → 路由给 Creator → Reopen
    REWORK = "rework"
    #: 对进行中 Task 的追问 / 补充 → 路由给 Creator。
    #: 正在执行时投递到执行 Agent 的 Inbox；未运行时恢复执行。
    FOLLOW_UP = "follow_up"
    #: Human 要求暂停进行中的 Task：停止当前执行，但 Task 保持
    #: IN_PROGRESS，之后可以用 follow_up 继续
    INTERRUPT = "interrupt"
    #: Human 明确要求停止进行中的 Task（终态，不可继续）
    CANCEL = "cancel"
    #: Human 要求查看某个 Task 的产物（导出到宿主机）
    ARTIFACTS = "artifacts"
    #: 意图不明确，向 Human 澄清
    CLARIFY = "clarify"
    #: 只读查看 Task 事实（不是最终决定；Front 可以在决定前调用）
    INSPECT = "inspect"
    #: 修改 Front / Work 的全局模式
    SET_MODE = "set_mode"
    #: 闹钟唤醒后决定不打扰人类；仍然写 Activity Record。
    NO_NOTIFY = "no_notify"

    @classmethod
    def all(cls) -> List[str]:
        return [
            cls.DIRECT_REPLY, cls.HANDOFF, cls.REWORK,
            cls.FOLLOW_UP, cls.INTERRUPT, cls.CANCEL,
            cls.ARTIFACTS, cls.CLARIFY,
            cls.INSPECT, cls.SET_MODE,
            cls.NO_NOTIFY,
        ]


@dataclass
class FrontBrief:
    """
    Front → Worker 的工作 Brief。

    🔒 `human_text` 永远是 Human 对 Front 的原话，**不一定本身是需求**；
       `task_text` 是 Front 给 Worker 的任务说明（Worker 执行的内容）；
       `front_notes` 是 Front 自己的判断 / 建议，**不是硬要求**。
    """

    goal: str
    brief_id: str = ""
    #: 给人类看的任务卡片摘要（一句话目标 + 交付物）；不替代 task_text。
    summary: str = ""
    human_text: str = ""
    #: 交给 Work Agent 的任务文本。可以是 Human 原文，也可以是 Front
    #: 判断后做的忠实重述；必须保持原意。所有需求 / 约束 / 验收都应
    #: 直接写在这里。
    task_text: str = ""
    #: Front 自己的判断 / 建议 / 取舍说明；Worker 可以看到，但它不是
    #: Human 要求，也不是必须执行的 DoD。
    front_notes: str = ""
    #: 旧版结构化字段：只保留给 CLI / 旧 job log 兼容。
    #: Front handoff 不再解析它们，Controller 也不传给 Worker。
    deliverables: List[str] = field(default_factory=list)
    constraints: List[str] = field(default_factory=list)
    acceptance_expectations: List[str] = field(default_factory=list)
    ambiguities: List[str] = field(default_factory=list)
    non_goals: List[str] = field(default_factory=list)
    context_refs: List[str] = field(default_factory=list)
    #: Front 自己准备好的文件，随 Brief 交给 Work Agent。
    #:
    #: 每项：
    #:   {"path": "index.html", "content": "<完整内容>"}
    #:   {"path": "index.html", "from_private": "snake.html"}
    #:   {"path": "index.html", "draft_id": "draft_..."}
    #: 后两种由组合根从 Front 的私有空间 / 草稿解析成 content。
    files: List[Dict[str, str]] = field(default_factory=list)
    #: Front 给 Work Agent 的最终回复格式要求（不是任务需求）。
    reply_style: str = ""
    created_at: str = ""
    fallback: bool = False

    def __post_init__(self) -> None:
        self.goal = str(self.goal or "").strip()
        if not self.goal:
            raise ValueError("FrontBrief 需要 goal")
        self.human_text = str(self.human_text or "").strip()
        self.task_text = str(
            self.task_text or self.goal or self.human_text).strip()
        summary = " ".join(str(self.summary or "").split()).strip()
        if not summary:
            summary = " ".join(
                (self.goal or self.task_text or self.human_text).split()
            ).strip()
        self.summary = summary[:120]
        self.front_notes = str(self.front_notes or "").strip()
        self.brief_id = str(self.brief_id or f"brief_{uuid.uuid4().hex[:12]}")
        self.created_at = str(self.created_at or utc_now_iso())
        self.deliverables = _strings(self.deliverables)
        self.constraints = _strings(self.constraints)
        self.acceptance_expectations = _strings(self.acceptance_expectations)
        self.ambiguities = _strings(self.ambiguities)
        self.non_goals = _strings(self.non_goals)
        self.context_refs = _strings(self.context_refs)
        self.files = _files(self.files)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "brief_id": self.brief_id,
            "goal": self.goal,
            "summary": self.summary,
            "human_text": self.human_text,
            "task_text": self.task_text,
            "front_notes": self.front_notes,
            "deliverables": list(self.deliverables),
            "constraints": list(self.constraints),
            "acceptance_expectations": list(self.acceptance_expectations),
            "ambiguities": list(self.ambiguities),
            "non_goals": list(self.non_goals),
            "context_refs": list(self.context_refs),
            "files": [dict(item) for item in self.files],
            "reply_style": self.reply_style,
            "created_at": self.created_at,
            "fallback": self.fallback,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "FrontBrief":
        return cls(
            goal=str(data.get("goal") or ""),
            brief_id=str(data.get("brief_id") or ""),
            summary=str(data.get("summary") or ""),
            human_text=str(data.get("human_text") or ""),
            task_text=str(data.get("task_text") or ""),
            front_notes=str(data.get("front_notes") or ""),
            deliverables=data.get("deliverables") or [],
            constraints=data.get("constraints") or [],
            acceptance_expectations=(
                data.get("acceptance_expectations") or []),
            ambiguities=data.get("ambiguities") or [],
            non_goals=data.get("non_goals") or [],
            context_refs=data.get("context_refs") or [],
            files=data.get("files") or [],
            reply_style=str(data.get("reply_style") or ""),
            created_at=str(data.get("created_at") or ""),
            fallback=bool(data.get("fallback")),
        )


@dataclass
class FrontDecision:
    """一次 Human 输入的 Front 决策。"""

    intent: str
    #: direct_reply
    reply: str = ""
    #: handoff / rework / follow_up：Worker 执行说明与来源分层。
    brief: Optional[FrontBrief] = None
    #: rework / follow_up
    task_id: str = ""
    #: clarify：可选结构化提问窗口；reply 中仍然可以直接向人类提问。
    question: str = ""
    #: clarify：可选选项（最多 5 个）；空 = 自由文本回答。
    options: List[str] = field(default_factory=list)
    #: clarify：是否允许自由文本补充；没有选项时始终允许。
    allow_free_text: bool = True
    #: handoff：给 Work Agent / 最终回复的格式要求（不是任务需求）
    reply_style: str = ""
    #: handoff：Human 显式指定的执行者（路由约束，不是任务内容）。
    #: 空字符串 = 不指定 Agent，发布为开放任务等空闲 Agent 自己领取。
    preferred_agent: str = ""
    #: handoff：任务预算 / 报酬（AIC）。没有指定 Agent 时必填，
    #: 由 Front 定价；Human 明确给出预算时必须采用 Human 数值。
    budget: Optional[float] = None
    #: handoff：开放任务过期时间（ISO 8601）。空 = 永不过期。
    expires_at: str = ""
    #: handoff：任务级专业角色（见 work.worker_roles）。
    #: 旧字段，保留为主角色 / 兼容旧格式；新格式使用 roles。
    role: str = ""
    #: handoff / rework / follow_up：任务级角色列表，第一个为主角色。
    roles: List[str] = field(default_factory=list)
    #: handoff：相对当前根工作目录的执行子目录；空 = 根目录本身。
    #: 由系统解析并限制在根目录内部，不能是绝对路径或逃逸。
    workdir: str = ""
    #: handoff：交付模式 direct / standard / creative_product。
    work_profile: str = "standard"
    #: set_mode：Front 模式 autonomous / relay；空 = 不修改。
    front_mode: str = ""
    #: set_mode：Work 模式 autonomous / discussion；空 = 不修改。
    work_mode: str = ""
    #: rework：返工范围 fix / enhance / redesign。
    rework_scope: str = ""
    confidence: float = 1.0
    reason: str = ""
    #: 产生这个决定的模型原始输出（可审计，不参与逻辑）。
    raw_output: str = ""

    def __post_init__(self) -> None:
        if self.intent not in FrontIntent.all():
            raise ValueError(
                f"未知 FrontIntent：{self.intent!r}；"
                f"合法值：{FrontIntent.all()}")
        if self.intent == FrontIntent.HANDOFF and self.brief is None:
            raise ValueError("handoff 必须带 FrontBrief")
        if self.intent in (
            FrontIntent.REWORK, FrontIntent.FOLLOW_UP,
            FrontIntent.CANCEL, FrontIntent.ARTIFACTS,
            FrontIntent.INSPECT,
        ):
            if not str(self.task_id or "").strip():
                raise ValueError(f"{self.intent} 必须带 task_id")

        self.workdir = str(self.workdir or "").strip()
        self.expires_at = str(self.expires_at or "").strip()
        if self.budget is not None:
            try:
                self.budget = float(self.budget)
            except (TypeError, ValueError):
                self.budget = None

        clean_roles: List[str] = []
        raw_roles: List[Any] = []
        if isinstance(self.roles, (list, tuple)):
            raw_roles = list(self.roles)
        elif str(self.roles or "").strip():
            raw_roles = [self.roles]
        for item in raw_roles:
            value = str(item or "").strip()
            if value and value not in clean_roles:
                clean_roles.append(value)
        legacy_role = str(self.role or "").strip()
        if not clean_roles and legacy_role:
            clean_roles = [legacy_role]
        self.roles = clean_roles
        self.role = clean_roles[0] if clean_roles else legacy_role

        if self.intent == FrontIntent.CLARIFY:
            if not str(self.question or "").strip():
                self.question = "我需要再确认一下你的目标，能具体说明吗？"
            clean_options: List[str] = []
            raw_options = self.options
            if isinstance(raw_options, (list, tuple)):
                for item in raw_options:
                    value = " ".join(str(item or "").split()).strip()
                    if value and value not in clean_options:
                        clean_options.append(value[:80])
                    if len(clean_options) >= 5:
                        break
            self.options = clean_options
            self.allow_free_text = bool(self.allow_free_text)
            if not self.options:
                self.allow_free_text = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "intent": self.intent,
            "reply": self.reply,
            "brief": self.brief.to_dict() if self.brief else None,
            # 顶层也放一份，方便 job log / UI 直接读，不必解 brief。
            "task_text": self.brief.task_text if self.brief else "",
            "front_notes": self.brief.front_notes if self.brief else "",
            "task_id": self.task_id,
            "question": self.question,
            "options": list(self.options),
            "allow_free_text": bool(self.allow_free_text),
            "reply_style": self.reply_style,
            "preferred_agent": self.preferred_agent,
            "budget": self.budget,
            "expires_at": self.expires_at,
            "role": self.role,
            "roles": list(self.roles),
            "workdir": self.workdir,
            "work_profile": self.work_profile,
            "front_mode": self.front_mode,
            "work_mode": self.work_mode,
            "rework_scope": self.rework_scope,
            "confidence": self.confidence,
            "reason": self.reason,
            "raw_output": self.raw_output,
        }


@dataclass
class FrontTurn:
    """一次 Front 决策回合：可以包含多个最终动作。"""

    decisions: List[FrontDecision] = field(default_factory=list)
    raw_output: str = ""
    action_history: List[Dict[str, Any]] = field(default_factory=list)
    #: 本回合每次 LLM 尝试的原始输出 / 解析错误 / 动作类型。
    #: 只用于诊断，不参与决策。
    attempts: List[Dict[str, Any]] = field(default_factory=list)
    #: 最终输出是否仍因 token 上限被截断（续写次数 / 预算耗尽）。
    truncated: bool = False
    #: 本回合最后一次 think 触发的自动续写次数。
    continuations: int = 0

    @property
    def primary(self) -> FrontDecision:
        if not self.decisions:
            raise ValueError("FrontTurn 没有任何 decision")
        return self.decisions[0]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "decisions": [item.to_dict() for item in self.decisions],
            "raw_output": self.raw_output,
            "actions": list(self.action_history),
            "attempts": list(self.attempts),
            "truncated": bool(self.truncated),
            "continuations": int(self.continuations),
        }


@dataclass
class FrontResult:
    """
    Work → Front 的结果。

    🔒 它不是 Task 状态；`status` 只是从 Task Core 读到的快照引用。
    """

    task_id: str
    status: str
    summary: str = ""
    artifacts: List[str] = field(default_factory=list)
    next_actions: List[str] = field(default_factory=list)
    iteration: int = 1
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "summary": self.summary,
            "artifacts": list(self.artifacts),
            "next_actions": list(self.next_actions),
            "iteration": self.iteration,
            "error": self.error,
        }

    def to_human_text(self) -> str:
        """把结果整理成 Human 可读文本。"""
        lines = [f"任务 {self.task_id}：{self.status}（第 {self.iteration} 轮）"]
        if self.summary:
            lines.append(self.summary)
        if self.artifacts:
            lines.append("产物：")
            lines.extend(f"- {item}" for item in self.artifacts)
        if self.error:
            lines.append(f"问题：{self.error}")
        if self.next_actions:
            lines.append("下一步：")
            lines.extend(f"- {item}" for item in self.next_actions)
        return "\n".join(lines)


def _files(value: Any) -> List[Dict[str, str]]:
    if not isinstance(value, (list, tuple)):
        return []
    out: List[Dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        if not path:
            continue
        entry: Dict[str, str] = {"path": path}
        content = item.get("content")
        if isinstance(content, str):
            entry["content"] = content
        source = item.get("from_private")
        if source:
            entry["from_private"] = str(source).strip()
        draft_id = item.get("draft_id")
        if draft_id:
            entry["draft_id"] = str(draft_id).strip()
        # 没有内容来源的条目没有意义，不保留。
        if len(entry) == 1:
            continue
        out.append(entry)
    return out


def _strings(value: Any) -> List[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    out: List[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out
