"""
AIEOSController —— Human → Front → Worker Agent 的持续运行控制面
==============================================================

只跑 SOLO Task（旧 Team 路径已移除）：

    Human 输入
      ↓
    FrontAgentRuntime（固定 Front Agent）
      ├─ direct_reply / clarify → 直接回给 Human
      ├─ follow_up / rework / cancel → 已有 Task / 开放任务
      └─ handoff → Brief
                    ├─ 指定 preferred_agent → 忙时排队 → 创建 SOLO Task
                    └─ 未指定 → 发布 OFFERED 开放任务（budget 托管）
                                 空闲 Agent 在周期唤醒中 task_claim
                    ↓
              BuiltinWorkRuntime / PiWorkRuntime
                    ↓
              FrontResult → Human

🔒 这里不重复实现 Task / Workspace / Memory / Work runtime；
   只负责编排已经存在的机制。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from llm import prompt_log
from llm.openai_compatible import OpenAICompatibleProvider
from llm.stream_checkpoint import StreamCheckpointStore
from llm.web_search import WebSearchClient, WebSearchError
from core.alarm import WakeupEvent, WakeupResult
from core.alarm_store import AlarmStore
from core.task import Task, TaskMode, TaskStatus
from core.system_prompt import world_prompt_from_config
from core.timezones import DEFAULT_TIMEZONE, normalize_timezone
from services.alarm_service import AlarmService, WakeupDispatcher
from services.wake_pool import WakePool
from services.artifacts import MAX_READ_LINES, read_artifact
from services.messaging import send_message_as
from services.role_library import RoleLibrary
from work.task_offer_service import TaskOfferService, is_expired
from services.private_workspace import (
    delete_private,
    list_private,
    read_private,
    write_private,
)
from work.artifact_export import (
    ArtifactExportError, export_task_workspace,
)
from front import (
    FRONT_SYSTEM_PROMPT, FrontAgentRuntime, FrontIntent, FrontResult,
    FrontTurn, FrontUnavailableError,
)
from communication.inbox import InboxPolicy
from communication.inbox_runtime import InboxConsumer
from work.availability import AgentAvailability
from work.checkpoint import (
    RunCheckpoint, checkpoint_from_rounds, dumps as checkpoint_dumps,
    round_summary_text,
)
from work.comm_bridge import run_coro
from work.drafts import TaskDraftStore
from work.front_actions import (
    build_front_dispatcher, execute_front_actions,
)
from work.front_wakeup import FrontWakeupHandler
from work.handoff import HandoffRuntime
from work.life_inbox_service import LifeInboxService
from work.life_policy import LifePolicy
from work.life_tools import LifeTools, clip_text, list_task_files, read_text_slice
from work.life_turn import LifeTurnRuntime
from work.life_wake_service import LifeAlarmWakeupHandler, LifeWakeService
from work.discussion_service import (
    DiscussionService, board_of_thread, normalize_scope,
)
from work.dependency_service import DependencyService
from work.images import read_image_data_url
from work.pi_runtime import PiWorkRuntime
from work.project_context import (
    ProjectAccessError, list_project, read_project_file, render_project_context,
)
from work.project_lock import ProjectLockManager, paths_overlap
from work.task_directory import TaskDirectoryManager
from work.worker_roles import (
    DEFAULT_ROLE, MAX_ROLES_PER_ASSIGNMENT, WorkerRoleError, WorkerRoleStore,
    normalize_role_ids, render_discussion_role_prompt,
    render_discussion_roles_prompt, render_roles_prompt,
)
from work.roles import resolve_agent_name
from work.builtin_native_runtime import (
    BuiltinNativeRuntime as BuiltinWorkRuntime,
)


logger = logging.getLogger(__name__)

#: 系统生活层循环闹钟：指令只陈述当前状态，不给行动引导。
LIFE_CYCLE_REASON = "生活层周期唤醒"
LIFE_CYCLE_INSTRUCTION = "当前状态：生活层周期唤醒"


class JobStatus:
    RECEIVED = "RECEIVED"
    QUEUED = "QUEUED"
    FRONT_ANALYZING = "FRONT_ANALYZING"
    WAITING_FOR_AGENT = "WAITING_FOR_AGENT"
    RUNNING = "RUNNING"
    CANCELLING = "CANCELLING"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    #: 父 Job：一次派发多个子任务，自己不执行 Task。
    BATCH_DISPATCHED = "BATCH_DISPATCHED"
    #: LLM 超时/中断：Task 仍是 IN_PROGRESS，后续可以 follow_up 续跑。
    INTERRUPTED = "INTERRUPTED"
    #: Agent 在 Work 中途等待人类回答；Task / 阶段都保持原状态。
    WAITING_HUMAN = "WAITING_HUMAN"
    #: 讨论模式：Owner 发帖后等待回复；Task 保持 IN_PROGRESS。
    WAITING_DISCUSSION = "WAITING_DISCUSSION"
    DIRECT_REPLY = "DIRECT_REPLY"
    CLARIFY = "CLARIFY"
    #: 闹钟唤醒 Job；不占用 Task 的 live 状态。
    ALARM_RUNNING = "ALARM_RUNNING"
    #: 闹钟唤醒后决定不打扰人类；Activity Record 仍会写入。
    NO_NOTIFY = "NO_NOTIFY"
    #: 闹钟唤醒派发了 Task；具体执行由子 Job 负责。
    DISPATCHED = "DISPATCHED"


#: 一次 Front 回合最多派发多少个独立 Task。
MAX_BATCH_TASKS = 8

#: Front 思考流式展示的缓冲上限（字符）。只用于实时展示，不落库。
FRONT_STREAM_TEXT_LIMIT = 20000


#: Job 仍占用 Task 的状态；其余状态下的开放 Task 视为「已中断」。
_RUNNING_JOB_STATUSES = frozenset({
    JobStatus.FRONT_ANALYZING,
    JobStatus.WAITING_FOR_AGENT,
    JobStatus.RUNNING,
    JobStatus.CANCELLING,
})

#: Job 已经结束的状态；其余状态下的 duration_ms 继续按当前时间增长。
_ENDED_JOB_STATUSES = frozenset({
    JobStatus.COMPLETED,
    JobStatus.FAILED,
    JobStatus.CANCELLED,
    JobStatus.INTERRUPTED,
    JobStatus.WAITING_HUMAN,
    JobStatus.WAITING_DISCUSSION,
    JobStatus.DIRECT_REPLY,
    JobStatus.CLARIFY,
    JobStatus.BATCH_DISPATCHED,
    JobStatus.NO_NOTIFY,
    JobStatus.DISPATCHED,
})


@dataclass
class WorkJob:
    job_id: str
    human_text: str
    status: str = JobStatus.RECEIVED
    front_intent: str = ""
    leader: str = ""
    members: List[str] = field(default_factory=list)
    task_id: str = ""
    #: 批量派发：父 Job ID / 子 Job 序号；普通 Job 为空。
    batch_id: str = ""
    parent_job_id: str = ""
    batch_index: int = 0
    batch_size: int = 0
    #: 批量派发时预先占用的 Worker；子 Job 不再重新竞争。
    assigned_worker: str = ""
    #: 子 Job 直接使用的 FrontDecision（跳过再次调用 Front）。
    precomputed_decision: Any = None
    #: Agent 的工作目录；空 = 系统默认 workspace/。
    workdir: str = ""
    #: Human Gateway 写入 Journal 后返回的消息 ID / 会话 ID。
    human_message_id: str = ""
    conversation_id: str = ""
    #: human / alarm。alarm Job 不来自 Human 消息。
    source: str = "human"
    wakeup_id: str = ""
    wakeup_event: Dict[str, Any] = field(default_factory=dict)
    #: Front → Worker 的 TASK_OFFER 消息 ID / handoff 会话 ID。
    handoff_message_id: str = ""
    handoff_conversation_id: str = ""
    #: UI 客户端幂等键；同一个键重试不会创建第二个 Job。
    client_message_id: str = ""
    summary: str = ""
    error: str = ""
    tokens: int = 0
    turns: int = 0
    #: Front 决策这次 Job 实际花的时间（毫秒）。
    front_ms: int = 0
    #: Front 决策这次调用实际请求的思考强度。
    front_thinking: Optional[Dict[str, Any]] = None
    #: 完整的 FrontDecision（含 brief / task_text / raw_output）。
    #: 🔒 只进 job log，不进高频轮询的 state。
    front_decision: Dict[str, Any] = field(default_factory=dict)
    #: Front 提问的回答上下文：人类回答之前 clarify 问题后继续处理。
    answer_context: Dict[str, Any] = field(default_factory=dict)
    #: Front 本轮执行过的私有空间 / 草稿动作（含真实结果）。
    front_actions: List[Dict[str, Any]] = field(default_factory=list)
    #: 这次 Job 是否可以直接重试（Front 调用失败 / 输出不可解析）。
    retryable: bool = False
    cancelled: bool = False
    #: cancel / interrupt。决定停止后 Job 的终态与 Task 是否保留。
    stop_mode: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "human_text": self.human_text,
            "status": self.status,
            "front_intent": self.front_intent,
            "leader": self.leader,
            "members": list(self.members),
            "task_id": self.task_id,
            "batch_id": self.batch_id,
            "parent_job_id": self.parent_job_id,
            "batch_index": self.batch_index,
            "batch_size": self.batch_size,
            "workdir": self.workdir,
            "human_message_id": self.human_message_id,
            "conversation_id": self.conversation_id,
            "source": self.source,
            "wakeup_id": self.wakeup_id,
            "handoff_message_id": self.handoff_message_id,
            "handoff_conversation_id": self.handoff_conversation_id,
            "client_message_id": self.client_message_id,
            "summary": self.summary,
            "error": self.error,
            "tokens": self.tokens,
            "turns": self.turns,
            "front_ms": int(self.front_ms or 0),
            "front_thinking": (
                dict(self.front_thinking)
                if isinstance(self.front_thinking, dict) else None),
            "duration_ms": _duration_ms(
                self.created_at,
                self.updated_at
                if self.status in _ENDED_JOB_STATUSES else _now()),
            "retryable": bool(self.retryable),
            "cancelled": self.cancelled,
            "stop_mode": self.stop_mode,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def to_log_dict(self) -> Dict[str, Any]:
        """Job log 的完整版本：包含 Front 决定 / 原始输出 / 动作结果。"""
        data = self.to_dict()
        data["front_decision"] = dict(self.front_decision)
        data["front_actions"] = list(self.front_actions)
        return data


class AIEOSController:
    """GUI 背后的编排器（线程安全）。"""

    def __init__(
        self,
        runtime: Any,
        *,
        front_agent: str = "agent_a",
        max_parallel_teams: int = 3,
        max_builtin_turns: Optional[int] = None,
        max_solo_turns: Optional[int] = None,
        max_read_only_turns: int = 8,
        front_max_inspect: int = 4,
        builtin_compact_remaining_percent: int = 30,
        cognitive_budget: int = 65536,
        pi_work_agents: Any = (),
        pi_cli_path: str = "pi",
        pi_provider: str = "",
        pi_model: str = "",
        pi_agent_dir: Optional[Path] = None,
        pi_timeout_seconds: float = 7200.0,
        pi_timeout_enabled: bool = True,
        task_root: Optional[Path] = None,
        settings_path: Optional[Path] = None,
        log_dir: Optional[Path] = None,
        round_log: Any = None,
        export_root: Optional[Path] = None,
        worker_roles_path: Optional[Path] = None,
        worker_roles_backup_dir: Optional[Path] = None,
        role_library: Any = None,
        prompt_log_path: Optional[Path] = None,
        system_settings: Any = None,
        human_gateway: Any = None,
        discussion_service: Any = None,
        alarms_enabled: bool = False,
        alarm_min_interval_seconds: int = 60,
        alarm_max_active_per_agent: int = 5,
        alarm_guard_max_per_agent: int = 0,
        alarm_guard_max_total: int = 0,
        wake_max_concurrency: int = 4,
    ) -> None:
        self.rt = runtime
        self.front_agent = str(front_agent)
        self.human_gateway = human_gateway
        self.discussion_service = (
            discussion_service or self._build_discussion_service())
        economy_config = getattr(
            getattr(runtime, "economy", None), "config", None)
        self.dependency_service = DependencyService(config=economy_config)
        self._discussion_waiting: Dict[str, str] = {}
        self.alarms_enabled = bool(alarms_enabled)
        self.alarm_min_interval_seconds = max(
            1, int(alarm_min_interval_seconds))
        self.alarm_max_active_per_agent = max(
            1, int(alarm_max_active_per_agent))
        self.alarm_guard_max_per_agent = max(
            0, int(alarm_guard_max_per_agent))
        self.alarm_guard_max_total = max(0, int(alarm_guard_max_total))
        self.wake_max_concurrency = max(1, int(wake_max_concurrency))
        #: Wakeup V1：单进程内的闹钟服务。
        self.alarm_service: Optional[AlarmService] = None
        self._alarm_dispatcher = WakeupDispatcher()
        #: 统一唤醒并发调度器：不同 Agent 并行、同 Agent 串行。
        self._wake_pool: Optional[WakePool] = None
        #: Activity 未读水位：agent_id -> ISO 时间。
        self._activity_seen: Dict[str, str] = {}
        #: UI 客户端幂等：client_message_id → 已创建的 Job。
        self._submit_lock = threading.Lock()
        self._client_submissions: Dict[str, Dict[str, str]] = {}
        archive_base = (
            Path(settings_path).parent if settings_path
            else (Path(log_dir).parent if log_dir else None)
        )
        self._archive_path = (
            archive_base / "archived_tasks.json"
            if archive_base is not None else None)
        self._archived_tasks = self._load_archived_tasks()
        self._front_questions_path = (
            archive_base / "front_questions.json"
            if archive_base is not None else None)
        self._front_questions: Dict[str, Dict[str, Any]] = (
            self._load_front_questions())
        #: 历史字段名 max_parallel_teams：现在表示“最大并行任务数”。
        self.max_parallel_teams = max(1, int(max_parallel_teams))
        #: 旧设置兼容字段：仍读写 max_builtin_turns / max_solo_turns，
        #: 但不再作为内置引擎的执行轮次上限；内置与 Pi 共用 pi_timeout_*。
        builtin_turns = (
            max_builtin_turns
            if max_builtin_turns is not None
            else max_solo_turns
        )
        self.max_builtin_turns = max(
            1, int(builtin_turns if builtin_turns is not None else 24))
        self.max_read_only_turns = max(0, int(max_read_only_turns))
        #: Front 每次输入最多 inspect 几次；0 = 不限制。
        self.front_max_inspect = max(0, int(front_max_inspect))
        #: 内置 Work 引擎上下文剩余阈值（%）；0 = 关闭压缩。
        self.builtin_compact_remaining_percent = max(
            0, min(90, int(builtin_compact_remaining_percent)))
        self.cognitive_budget = max(1, int(cognitive_budget))
        self.pi_work_agents = {
            str(item).strip() for item in (pi_work_agents or ())
            if str(item).strip()
        }
        #: 停用的 Agent 不再接新任务；运行中的任务继续完成。
        self.disabled_agents: set[str] = set()
        #: 归档 Agent：从默认列表隐藏，并强制停用；历史保留。
        self.archived_agents: set[str] = set()
        #: Agent 卡片选择的思考强度；"auto" = 阶段策略。
        self.agent_thinking: Dict[str, str] = {}
        #: Work 模式：autonomous = 单阶段自主；discussion = 讨论模式。
        self.work_mode = "autonomous"
        #: Front 模式：autonomous = 当前会补全 brief；relay = 只传达。
        self.front_mode = "autonomous"
        #: Front prompt 里的「当前时间」时区；存储仍然是 UTC。
        self.timezone = DEFAULT_TIMEZONE
        self.pi_cli_path = str(pi_cli_path or "pi")
        self.pi_provider = str(pi_provider or "")
        self.pi_model = str(pi_model or "")
        self.pi_agent_dir = Path(pi_agent_dir) if pi_agent_dir else None
        self.pi_timeout_seconds = float(pi_timeout_seconds)
        self.pi_timeout_enabled = bool(pi_timeout_enabled)
        self.task_directories = TaskDirectoryManager(task_root)
        #: 系统默认工作目录：用户没有选择目录时 Agent 在这里工作。
        self.task_directories.default_workdir.mkdir(
            parents=True, exist_ok=True)
        self.project_locks = ProjectLockManager(
            self.task_directories.root.parent / "runs" / "project_locks")
        self.settings_path = Path(settings_path) if settings_path else None
        self.log_dir = Path(log_dir) if log_dir else None
        self.round_log = round_log
        self.export_root = (
            Path(export_root).expanduser().resolve()
            if export_root else Path("runs/exports").resolve()
        )
        self.worker_roles = WorkerRoleStore(
            worker_roles_path, backup_dir=worker_roles_backup_dir)
        #: 角色资料库只读访问器（设置页查看用；不提供写入入口）。
        self.role_library = (
            role_library if role_library is not None else RoleLibrary())
        self.prompt_log_path = (
            Path(prompt_log_path) if prompt_log_path is not None else None)
        self.prompt_log_enabled = False
        #: 系统设置（providers/models/credentials）的写入口。
        #: 由组合根注入；测试不注入时系统设置页只读。
        self.system_settings = system_settings
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)

        self.availability = AgentAvailability()
        self._agent_ids = self._load_agent_ids()
        for aid in self._agent_ids:
            self.availability.register(aid)

        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        # Front Agent 是固定入口；多个 Job 并发时不能同时改同一个 Brain 的
        # thinking/budget 状态。
        self._front_lock = threading.Lock()
        #: 当前正在思考的 Front 实时流（内存缓冲；同时落盘检查点）。
        self._front_stream: Optional[Dict[str, Any]] = None
        #: 其他 Agent 的实时流（Work / Life / Pi；内存缓冲 + 检查点）。
        self._agent_streams: Dict[str, Dict[str, Any]] = {}
        #: 持久化流/续写检查点（按 call_id / stream_id 查找）。
        self.stream_checkpoints = StreamCheckpointStore(
            self.task_directories.root / "stream_checkpoints")
        self._checkpoint_last_save: Dict[str, float] = {}
        self._checkpoint_saved_chars: Dict[str, int] = {}
        #: task_id -> 轮次写入版本；用于 SSE 实时通知详情页刷新。
        self._round_revisions: Dict[str, int] = {}
        #: 进程重启后，上次进程遗留的 active 检查点标记为 interrupted。
        self._interrupted_stream_checkpoints = (
            self.stream_checkpoints.mark_stale_interrupted())
        self._jobs: Dict[str, WorkJob] = {}
        self._job_order: List[str] = []
        self._messages: List[Dict[str, Any]] = []
        self._agent_tasks: Dict[str, Dict[str, str]] = {}
        # 线程池只负责承载等待中的 Job；真正的并行上限由
        # _active_jobs + max_parallel_teams 动态控制，这样设置可以即时生效。
        self._executor = ThreadPoolExecutor(
            max_workers=8,
            thread_name_prefix="aieos-jobs",
        )
        self._active_jobs = 0
        self._closed = False
        #: Phase 3：Front 的常驻收件箱消费者。
        self._front_inbox_consumer: Optional[InboxConsumer] = None
        #: Phase 5：Life 层空闲 Agent 的可选自动回复。
        self._life_inbox_service: Optional[LifeInboxService] = None
        #: Life Wake：消息 / 闹钟唤醒（独立于 Work 引擎）。
        self._life_wake: Optional[LifeWakeService] = None
        self._life_policy_cache: Dict[str, LifePolicy] = {}
        #: Front 自己的持久草稿（按 agent 私有空间隔离）。
        self._front_drafts_store: Optional[TaskDraftStore] = None
        #: 开放任务（OFFERED Task）编排：发布 / 领取 / 取消 / 过期。
        self.task_offers = TaskOfferService(
            getattr(self.rt, "tasks", None),
            getattr(self.rt, "economy", None),
            getattr(self.rt, "alignment", None),
        )
        #: Life 周期唤醒中领取了开放任务的 Worker：该轮结束时不要释放 WORKING，
        #: 由随后启动的 Work Job 在结束时释放。
        self._claimed_working: set[str] = set()
        self._expiry_stop = threading.Event()
        self._expiry_thread: Optional[threading.Thread] = None
        try:
            self.task_offers.expire_due()
        except Exception:                                     # noqa: BLE001
            pass
        self._load_settings()
        self._sync_inbox_services()
        self._apply_prompt_log_config()

        # 固定 Front Agent 不参与组队，也不显示为 WORKING。
        if self.front_agent not in self._agent_ids:
            raise ValueError(
                f"Front Agent {self.front_agent!r} 不在 Agent Directory 里")
        self._configure_front_brain()
        self._init_alarms()
        self._init_life_wake()
        self._bind_discussion_hooks()

    # ------------------------------------------------------------
    # 设置 / 状态
    # ------------------------------------------------------------
    def _load_agent_ids(self) -> List[str]:
        try:
            entries = self.rt.directory.all()
        except Exception:                                     # noqa: BLE001
            entries = []
        ids = []
        for entry in entries:
            aid = str(getattr(entry, "agent_id", "") or "").strip()
            if aid and aid not in ids:
                ids.append(aid)
        return ids

    def _load_settings(self) -> None:
        if self.settings_path is None or not self.settings_path.exists():
            return
        try:
            data = json.loads(self.settings_path.read_text("utf-8"))
        except (OSError, ValueError):
            return
        front = str(data.get("front_agent") or "").strip()
        if front in self._agent_ids:
            self.front_agent = front
        max_jobs = data.get("max_parallel_teams")
        if isinstance(max_jobs, int) and max_jobs > 0:
            self.max_parallel_teams = max_jobs
        max_turns = data.get("max_builtin_turns")
        if not isinstance(max_turns, int) or max_turns <= 0:
            # 兼容旧 settings 文件。
            max_turns = data.get("max_solo_turns")
        if isinstance(max_turns, int) and max_turns > 0:
            self.max_builtin_turns = max_turns
        max_read_only = data.get("max_read_only_turns")
        if isinstance(max_read_only, int) and 0 <= max_read_only <= 50:
            self.max_read_only_turns = max_read_only
        front_inspect = data.get("front_max_inspect")
        if isinstance(front_inspect, int) and 0 <= front_inspect <= 20:
            self.front_max_inspect = front_inspect
        compact_percent = data.get("builtin_compact_remaining_percent")
        if (
            isinstance(compact_percent, int)
            and 0 <= compact_percent <= 90
        ):
            self.builtin_compact_remaining_percent = compact_percent
        pi_agents = data.get("pi_work_agents")
        if isinstance(pi_agents, list):
            self.pi_work_agents = {
                str(item).strip() for item in pi_agents
                if str(item).strip() in self._agent_ids
            }
        disabled = data.get("disabled_agents")
        if isinstance(disabled, list):
            self.disabled_agents = {
                str(item).strip() for item in disabled
                if str(item).strip() in self._agent_ids
                and str(item).strip() != self.front_agent
            }
        archived = data.get("archived_agents")
        if isinstance(archived, list):
            self.archived_agents = {
                str(item).strip() for item in archived
                if str(item).strip() in self._agent_ids
                and str(item).strip() != self.front_agent
            }
        # 归档必须同时停用：否则调度器仍可能把任务给它。
        self.disabled_agents |= set(self.archived_agents)
        self.prompt_log_enabled = bool(data.get("prompt_log_enabled", False))
        if "pi_timeout_enabled" in data:
            self.pi_timeout_enabled = bool(data.get("pi_timeout_enabled"))
        try:
            timeout = float(data.get("pi_timeout_seconds") or 0)
        except (TypeError, ValueError):
            timeout = 0
        if timeout > 0:
            self.pi_timeout_seconds = timeout
        raw_thinking = data.get("agent_thinking")
        if isinstance(raw_thinking, dict):
            self.agent_thinking = {
                str(aid): str(level)
                for aid, level in raw_thinking.items()
                if str(aid) in self._agent_ids
            }
        raw_seen = data.get("activity_seen")
        if isinstance(raw_seen, dict):
            self._activity_seen = {
                str(aid): str(value)
                for aid, value in raw_seen.items()
                if str(aid) in self._agent_ids and str(value).strip()
            }
        mode = str(data.get("work_mode") or "autonomous").strip().lower()
        if mode == "workflow":
            mode = "autonomous"   # 旧配置迁移：工作流模式已移除
        if mode in ("autonomous", "discussion"):
            self.work_mode = mode
        front_mode = str(data.get("front_mode") or "autonomous").strip().lower()
        if front_mode in ("autonomous", "relay"):
            self.front_mode = front_mode
        try:
            self.timezone = normalize_timezone(data.get("timezone"))
        except ValueError:
            self.timezone = DEFAULT_TIMEZONE

    def update_settings(
        self,
        *,
        front_agent: Optional[str] = None,
        max_parallel_teams: Optional[int] = None,
        max_builtin_turns: Optional[int] = None,
        max_solo_turns: Optional[int] = None,
        max_read_only_turns: Optional[int] = None,
        front_max_inspect: Optional[int] = None,
        builtin_compact_remaining_percent: Optional[int] = None,
        pi_work_agents: Optional[List[str]] = None,
        disabled_agents: Optional[List[str]] = None,
        archived_agents: Optional[List[str]] = None,
        prompt_log_enabled: Optional[bool] = None,
        agent_thinking: Optional[Dict[str, str]] = None,
        pi_timeout_enabled: Optional[bool] = None,
        pi_timeout_seconds: Optional[float] = None,
        work_mode: Optional[str] = None,
        front_mode: Optional[str] = None,
        timezone: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if front_agent is not None:
                front_agent = str(front_agent).strip()
                if front_agent not in self._agent_ids:
                    raise ValueError(f"未知 Agent：{front_agent!r}")
                if (
                    front_agent != self.front_agent
                    and self.availability.state(front_agent) == AgentAvailability.WORKING
                ):
                    raise ValueError(
                        f"{front_agent} 正在任务中，不能切换为 Front Agent")
                self.front_agent = front_agent
            if max_parallel_teams is not None:
                value = int(max_parallel_teams)
                if value < 1 or value > 8:
                    raise ValueError("max_parallel_teams 必须在 1..8")
                self.max_parallel_teams = value
            builtin_turns = (
                max_builtin_turns
                if max_builtin_turns is not None
                else max_solo_turns
            )
            if builtin_turns is not None:
                value = int(builtin_turns)
                if value < 1 or value > 200:
                    raise ValueError("max_builtin_turns 必须在 1..200")
                self.max_builtin_turns = value
            if max_read_only_turns is not None:
                value = int(max_read_only_turns)
                if value < 0 or value > 50:
                    raise ValueError(
                        "max_read_only_turns 必须在 0..50")
                self.max_read_only_turns = value
            if front_max_inspect is not None:
                value = int(front_max_inspect)
                if value < 0 or value > 20:
                    raise ValueError(
                        "front_max_inspect 必须在 0..20")
                self.front_max_inspect = value
            if builtin_compact_remaining_percent is not None:
                value = int(builtin_compact_remaining_percent)
                if value < 0 or value > 90:
                    raise ValueError(
                        "builtin_compact_remaining_percent 必须在 0..90")
                self.builtin_compact_remaining_percent = value
            if pi_work_agents is not None:
                wanted = {
                    str(item).strip() for item in pi_work_agents
                    if str(item).strip()
                }
                unknown = wanted - set(self._agent_ids)
                if unknown:
                    raise ValueError(
                        f"未知 Agent：{sorted(unknown)}")
                self.pi_work_agents = wanted
            if disabled_agents is not None:
                wanted = {
                    str(item).strip() for item in disabled_agents
                    if str(item).strip()
                }
                unknown = wanted - set(self._agent_ids)
                if unknown:
                    raise ValueError(f"未知 Agent：{sorted(unknown)}")
                if self.front_agent in wanted:
                    raise ValueError("Front Agent 不能被停用")
                self.disabled_agents = wanted
            if archived_agents is not None:
                wanted = {
                    str(item).strip() for item in archived_agents
                    if str(item).strip()
                }
                unknown = wanted - set(self._agent_ids)
                if unknown:
                    raise ValueError(
                        f"未知 Agent：{sorted(unknown)}")
                if self.front_agent in wanted:
                    raise ValueError("Front Agent 不能被归档")
                self.archived_agents = wanted
                self.disabled_agents |= wanted - {self.front_agent}
            if prompt_log_enabled is not None:
                self.prompt_log_enabled = bool(prompt_log_enabled)
                self._apply_prompt_log_config()
            if agent_thinking is not None:
                # 部分更新：只覆盖 payload 里出现的 Agent；未出现的保持原值。
                # 显式 "auto" = 移除该 Agent 的显式设置（回落到自动）。
                merged: Dict[str, str] = dict(self.agent_thinking)
                for aid, level in dict(agent_thinking).items():
                    aid = str(aid).strip()
                    level = str(level).strip().lower()
                    if aid not in self._agent_ids:
                        raise ValueError(f"未知 Agent：{aid!r}")
                    if level == "auto":
                        merged.pop(aid, None)
                        continue
                    allowed = self._agent_thinking_levels(aid)
                    if allowed and level not in allowed:
                        raise ValueError(
                            f"{aid} 的模型不支持 thinking level {level!r}；"
                            f"支持：{list(allowed)}")
                    merged[aid] = level
                self.agent_thinking = merged
            if pi_timeout_enabled is not None:
                self.pi_timeout_enabled = bool(pi_timeout_enabled)
            if pi_timeout_seconds is not None:
                value = float(pi_timeout_seconds)
                if value <= 0:
                    raise ValueError("pi_timeout_seconds 必须 > 0")
                self.pi_timeout_seconds = value
            if work_mode is not None:
                mode = str(work_mode).strip().lower()
                if mode == "workflow":
                    raise ValueError(
                        "工作流模式已移除；work_mode 只能是 autonomous 或 discussion")
                if mode not in ("autonomous", "discussion"):
                    raise ValueError(
                        "work_mode 必须是 autonomous 或 discussion")
                self.work_mode = mode
            if front_mode is not None:
                mode = str(front_mode).strip().lower()
                if mode not in ("autonomous", "relay"):
                    raise ValueError(
                        "front_mode 必须是 autonomous 或 relay")
                self.front_mode = mode
            if timezone is not None:
                self.timezone = normalize_timezone(timezone)
            self._persist_settings()
            self._sync_inbox_services()
            self._sync_life_cycle_alarms()
            self._configure_front_brain()
            self._notify()
            return self.settings_dict()

    def settings_dict(self) -> Dict[str, Any]:
        return {
            "front_agent": self.front_agent,
            "max_parallel_teams": self.max_parallel_teams,
            "max_builtin_turns": self.max_builtin_turns,
            "max_read_only_turns": self.max_read_only_turns,
            "front_max_inspect": self.front_max_inspect,
            "builtin_compact_remaining_percent": (
                self.builtin_compact_remaining_percent),
            "pi_work_agents": sorted(self.pi_work_agents),
            "disabled_agents": sorted(self.disabled_agents),
            "archived_agents": sorted(self.archived_agents),
            "prompt_log_enabled": bool(self.prompt_log_enabled),
            "agent_thinking": dict(self.agent_thinking),
            "pi_timeout_enabled": bool(self.pi_timeout_enabled),
            "pi_timeout_seconds": float(self.pi_timeout_seconds),
            "work_mode": str(self.work_mode),
            "front_mode": str(self.front_mode),
            "timezone": str(self.timezone),
            "activity_seen": dict(self._activity_seen),
        }

    def _pi_timeout(self) -> float:
        """内置引擎与 Pi 引擎共用的单次 Work 总时限（秒）。

        历史命名保留为 _pi_timeout；0.0 表示不设总时限。
        """
        return (float(self.pi_timeout_seconds)
                if self.pi_timeout_enabled else 0.0)

    def _agent_thinking_levels(self, agent_id: str) -> tuple:
        agent = self._agent(str(agent_id))
        brain = getattr(agent, "brain", None) if agent is not None else None
        settings = getattr(brain, "settings", None)
        return tuple(getattr(settings, "thinking_levels", ()) or ())

    def _thinking_for_agent(self, agent_id: str) -> str:
        return str(self.agent_thinking.get(str(agent_id)) or "auto")

    def _apply_prompt_log_config(self) -> None:
        prompt_log.configure(
            bool(self.prompt_log_enabled),
            self.prompt_log_path,
        )

    def _task_directory(self, task: Any) -> Any:
        """Task 的工作目录（acceptance.workdir；缺省用系统默认 workspace/）。"""
        acceptance = getattr(task, "acceptance", None) or {}
        if not isinstance(acceptance, dict):
            acceptance = {}
        workdir = str(acceptance.get("workdir") or "").strip()
        if workdir:
            return self.task_directories.for_task(
                task.task_id, workdir=Path(workdir))
        return self.task_directories.for_task(task.task_id)

    def _open_project_task(self, path: str) -> Optional[Any]:
        target = str(Path(path).expanduser().resolve())
        try:
            tasks = self.rt.tasks.list_tasks(limit=200)
        except Exception:                                     # noqa: BLE001
            return None
        for task in tasks:
            if not getattr(task, "is_open", False):
                continue
            # 只有真正有运行中 Job 的 Task 才占用项目。
            # 旧的中断/等待任务不应永久阻塞同一项目的新任务；
            # 真正并发执行由 ProjectLockManager 再挡一次。
            if not self._is_live(task.task_id):
                continue
            acceptance = getattr(task, "acceptance", None) or {}
            if not isinstance(acceptance, dict):
                continue
            project = str(acceptance.get("workdir") or "").strip()
            if project and paths_overlap(project, target):
                return task
        return None

    def workdir_info(self, path: str = "") -> Dict[str, Any]:
        raw = str(path or "").strip()
        target = (
            Path(raw).expanduser().resolve()
            if raw else self.task_directories.default_workdir.resolve()
        )
        if not raw or target == self.task_directories.default_workdir.resolve():
            target.mkdir(parents=True, exist_ok=True)
        return {
            "path": str(target),
            "exists": target.exists(),
            "is_dir": target.is_dir(),
            "is_default": target == self.task_directories.default_workdir.resolve(),
            "error": (
                "" if target.is_dir()
                else ("目录不存在" if not target.exists() else "不是目录")
            ),
        }

    def _validate_workdir(self, path: str) -> str:
        """解析工作目录；空 = 系统默认 workspace/。"""
        raw = str(path or "").strip()
        if not raw:
            target = self.task_directories.default_workdir.resolve()
            target.mkdir(parents=True, exist_ok=True)
        else:
            if not Path(raw).is_absolute():
                raise ValueError("工作目录需要绝对路径")
            target = Path(raw).expanduser().resolve()
            if not target.is_dir():
                raise ValueError(f"工作目录不存在或不是目录：{target}")
        if target == self.task_directories.root or (
            self.task_directories.root in target.parents
        ):
            raise ValueError("工作目录不能位于 AIEOS 的 tasks/ 目录内")
        if target == self.task_directories.root.parent:
            raise ValueError("工作目录不能是 AIEOS 主仓库根目录")
        return str(target)

    def _resolve_handoff_workdir(
        self,
        root_workdir: str,
        relative: object,
        *,
        create: bool = True,
    ) -> str:
        """把 Front handoff 的相对 workdir 解析到根工作目录内。

        🔒 只能是当前根工作目录内部的相对子目录：
          拒绝绝对路径、`..`、symlink 逃逸、已有文件；
          `create=True` 时自动创建子目录。
        """
        root = Path(self._validate_workdir(root_workdir))
        raw = str(relative or "").strip()
        if not raw or raw == ".":
            return str(root)
        candidate_path = Path(raw)
        if candidate_path.is_absolute() or raw.startswith("~"):
            raise ValueError(
                f"handoff workdir 必须是相对当前工作目录的路径：{raw!r}")
        if ".." in candidate_path.parts:
            raise ValueError(f"handoff workdir 不能包含 ..：{raw!r}")
        target = (root / candidate_path).resolve()
        if target != root and root not in target.parents:
            raise ValueError(
                f"handoff workdir 超出当前工作目录：{raw!r}")
        if target.exists() and not target.is_dir():
            raise ValueError(f"handoff workdir 不是目录：{raw!r}")
        if create:
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ValueError(
                    f"handoff workdir 创建失败：{raw!r}（{exc}）") from exc
            target = target.resolve()
            if target != root and root not in target.parents:
                raise ValueError(
                    f"handoff workdir 超出当前工作目录：{raw!r}")
            if not target.is_dir():
                raise ValueError(f"handoff workdir 不是目录：{raw!r}")
            self._validate_workdir(str(target))
        return str(target)

    # ------------------------------------------------------------
    # 设置页：系统设置 / Worker Roles
    # ------------------------------------------------------------
    def settings_snapshot(self) -> Dict[str, Any]:
        system = {}
        if self.system_settings is not None:
            try:
                system = self.system_settings.snapshot()
            except Exception as exc:                          # noqa: BLE001
                system = {"error": f"{type(exc).__name__}: {exc}"}
        return {
            "regular": self.settings_dict(),
            "system": system,
            "roles": self.worker_roles.to_dict(),
            "agents": self._agent_settings_facts(),
        }

    def _pending_question(self, agent_id: str) -> Optional[Dict[str, Any]]:
        info = self._agent_tasks.get(str(agent_id), {}) or {}
        task_id = str(info.get("task_id") or "")
        if not task_id:
            return None
        path = self.task_directories.for_task(task_id).aieos / "question.json"
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _load_front_questions(self) -> Dict[str, Dict[str, Any]]:
        path = getattr(self, "_front_questions_path", None)
        if path is None or not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        items = raw.get("questions") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        for item in items:
            if not isinstance(item, Mapping):
                continue
            qid = str(item.get("question_id") or "").strip()
            if not qid:
                continue
            out[qid] = dict(item)
        return out

    def _save_front_questions(self) -> None:
        path = getattr(self, "_front_questions_path", None)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(
                    {"questions": self._front_question_list()},
                    ensure_ascii=False, indent=2),
                encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    def _front_question_list(self) -> List[Dict[str, Any]]:
        items = [dict(item) for item in self._front_questions.values()]
        items.sort(key=lambda item: str(item.get("asked_at") or ""))
        return items

    def _agent_name(self, agent_id: str) -> str:
        name = resolve_agent_name(self.rt, agent_id)
        return name or str(agent_id)

    def _economy_currency(self) -> str:
        economy = getattr(self.rt, "economy", None)
        return str(getattr(economy, "currency", "") or "AIC")

    def _economy_balance_value(self, agent_id: str) -> Optional[float]:
        """余额只从账本推导（经 Agent.wallet / ledger.balance_of），不读任何缓存字段。"""
        economy = getattr(self.rt, "economy", None)
        if economy is None:
            return None
        key = str(agent_id or "").strip()
        if not key:
            return None
        try:
            agent = economy.agent(key)
        except Exception:                                     # noqa: BLE001
            agent = None
        if agent is not None:
            try:
                raw = getattr(agent, "balance")
                if raw is not None:
                    return float(raw)
            except Exception:                                 # noqa: BLE001
                pass
        ledger = getattr(economy, "ledger", None)
        balance_of = getattr(ledger, "balance_of", None)
        if callable(balance_of):
            try:
                return float(balance_of(
                    key, getattr(economy, "currency", "AIC")))
            except Exception:                                 # noqa: BLE001
                return None
        return None

    def economy_balances(self) -> Dict[str, Any]:
        """所有 Agent 的当前余额（只读快照，来源为账本推导）。"""
        economy = getattr(self.rt, "economy", None)
        currency = self._economy_currency()
        agents: List[Dict[str, Any]] = []
        for aid in self._agent_ids:
            value = self._economy_balance_value(aid)
            agents.append({
                "agent_id": aid,
                "name": self._agent_name(aid),
                "balance": value,
                "currency": currency,
                "archived": aid in self.archived_agents,
                "enabled": (
                    aid not in self.disabled_agents
                    and aid not in self.archived_agents
                ),
            })
        return {
            "ok": economy is not None,
            "currency": currency,
            "agents": agents,
        }

    def top_up_agent(self, agent_id: str, amount: Any) -> Dict[str, Any]:
        """人类 / 系统管理入口：给已有 Agent 充值 AIC。

        这是**人类侧**入口，不是 Agent 动作；Agent 之间只能走
        Life 层 `transfer`（由 `Economy.transfer()` 记账）。
        """
        key = str(agent_id or "").strip()
        if not key or key not in self._agent_ids:
            raise ValueError(f"未知 Agent：{key!r}")
        economy = getattr(self.rt, "economy", None)
        top_up = getattr(economy, "top_up", None)
        if not callable(top_up):
            raise ValueError("当前 Runtime 不支持充值")
        try:
            tx = top_up(key, amount, reason="manual_topup")
        except Exception as exc:                              # noqa: BLE001
            raise ValueError(str(exc)) from exc
        tx_id = str(getattr(tx, "tx_id", "") or "")
        tx_amount = getattr(tx, "amount", amount)
        return {
            "ok": True,
            "agent_id": key,
            "amount": float(tx_amount),
            "tx_id": tx_id,
            "balance": self._economy_balance_value(key),
            "currency": self._economy_currency(),
        }

    def _agent_settings_facts(self) -> List[Dict[str, Any]]:
        facts: List[Dict[str, Any]] = []
        from core.config_resolver import ConfigLoader
        from core.paths import GLOBAL_CONFIG_FILE
        resolved_agents = {}
        try:
            config = ConfigLoader.from_file(GLOBAL_CONFIG_FILE).canonical
            for aid, raw in (config.get("agents") or {}).items():
                brain = (raw or {}).get("brain") or {}
                resolved_agents[aid] = {
                    "model": str(brain.get("model") or ""),
                    "credential": str(brain.get("credential") or ""),
                    "system_prompt": str(brain.get("system_prompt") or ""),
                    "life": dict((raw or {}).get("life") or {}),
                }
        except Exception:                                     # noqa: BLE001
            resolved_agents = {}
        for aid in self._agent_ids:
            info = resolved_agents.get(aid, {})
            archived = aid in self.archived_agents
            facts.append({
                "agent_id": aid,
                "name": self._agent_name(aid),
                "enabled": (
                    aid not in self.disabled_agents
                    and not archived
                ),
                "archived": archived,
                "is_front": aid == self.front_agent,
                "engine": "pi" if self._pi_enabled(aid) else "builtin",
                "model": info.get("model", ""),
                "credential": info.get("credential", ""),
                "system_prompt": info.get("system_prompt", ""),
                "status": self.availability.state(aid),
                "has_brain": self._agent_has_brain(aid),
                "balance": self._economy_balance_value(aid),
                "currency": self._economy_currency(),
                "thinking": self._thinking_for_agent(aid),
                "thinking_levels": list(
                    self._agent_thinking_levels(aid)),
                "life": LifePolicy.from_raw(
                    info.get("life") or {}).to_dict(),
            })
        return facts

    # ------------------------------------------------------------
    # Agent Inbox V1：只读观测（Phase 1 不启动消费者）
    # ------------------------------------------------------------
    def _inbox_recorder(self) -> Any:
        communication = getattr(self.rt, "communication", None)
        return getattr(communication, "recorder", None)

    @staticmethod
    def _inbox_payload(row: Dict[str, Any]) -> Any:
        payload = row.get("payload")
        if isinstance(payload, str):
            try:
                return json.loads(payload)
            except (TypeError, ValueError):
                return payload
        return payload

    def inbox_stats(self) -> Dict[str, Any]:
        recorder = self._inbox_recorder()
        resolved = getattr(self.rt, "resolved_config", None)
        enabled = bool(getattr(resolved, "inbox_enabled", False))
        agents: Dict[str, Any] = {}
        if recorder is not None:
            for agent_id in sorted(self._agent_ids):
                try:
                    agents[agent_id] = recorder.inbox_stats(agent_id)
                except Exception as exc:                      # noqa: BLE001
                    agents[agent_id] = {
                        "agent_id": agent_id,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
        return {"enabled": enabled, "agents": agents}

    def inbox_pending(
        self, agent_id: str, *, limit: int = 50,
    ) -> Dict[str, Any]:
        key = str(agent_id or "").strip()
        if key not in self._agent_ids:
            raise ValueError(f"未知 Agent：{key!r}")
        recorder = self._inbox_recorder()
        if recorder is None:
            return {
                "agent_id": key,
                "stats": {},
                "messages": [],
            }
        rows = recorder.list_pending(key, limit=max(1, min(200, int(limit))))
        messages = [
            {
                "message_id": row.get("message_id"),
                "from_agent": row.get("from_agent"),
                "to_agent": row.get("to_agent"),
                "message_type": row.get("message_type"),
                "status": row.get("status"),
                "created_at": row.get("created_at"),
                "processed_once": bool(int(row.get("processed_once") or 0)),
                "processed_at": row.get("processed_at"),
                "error_code": row.get("error_code"),
                "error_message": row.get("error_message"),
                "payload": self._inbox_payload(row),
            }
            for row in rows
        ]
        return {
            "agent_id": key,
            "stats": recorder.inbox_stats(key),
            "messages": messages,
        }

    def activities(self, agent_id: str, *, limit: int = 50) -> Dict[str, Any]:
        key = str(agent_id or "").strip()
        if key not in self._agent_ids:
            raise ValueError(f"未知 Agent：{key!r}")
        service = self.alarm_service
        items = service.recent_runs(key, limit=limit) if service else []
        seen = self._activity_seen.get(key, "")
        unread = service.count_runs(key, since=seen) if service else 0
        for item in items:
            started = str(item.get("started_at") or "")
            item["unread"] = (not seen) or started > seen
        return {
            "agent_id": key,
            "seen_at": seen,
            "unread": int(unread),
            "activities": items,
        }

    @staticmethod
    def _life_trigger_kind(run: Mapping[str, Any]) -> str:
        kind = str(run.get("kind") or "").strip().lower()
        detail = run.get("detail") or {}
        if kind == "alarm":
            alarm_kind = str(
                (detail.get("alarm_kind") if isinstance(detail, Mapping)
                 else "") or "").strip().lower()
            if alarm_kind in ("life_cycle", "discussion"):
                return alarm_kind
            return "alarm"
        if kind in ("life_cycle", "discussion", "message", "alarm"):
            return kind
        alarm_kind = str(
            (detail.get("alarm_kind") if isinstance(detail, Mapping)
             else "") or "").strip().lower()
        if alarm_kind in ("life_cycle", "discussion", "alarm"):
            return alarm_kind
        return kind or "alarm"

    @staticmethod
    def _life_action_view(item: Any) -> Dict[str, Any]:
        if not isinstance(item, Mapping):
            return {"type": "", "ok": False, "summary": "非法动作记录"}
        action_type = str(item.get("type") or "").strip()
        ok = bool(item.get("ok"))
        output = item.get("output")
        if not isinstance(output, Mapping):
            output = {}
        view: Dict[str, Any] = {"type": action_type, "ok": ok}
        if not ok:
            view["error"] = str(
                item.get("error") or output.get("error")
                or output.get("message") or "failed")
        if action_type == "discussion_post":
            post = output.get("post") if isinstance(
                output.get("post"), Mapping) else {}
            content = str(post.get("content") or "")
            view.update({
                "thread_id": str(post.get("thread_id") or ""),
                "post_id": str(post.get("post_id") or ""),
                "seq": int(post.get("seq") or 0),
                "excerpt": content[:120],
                "summary": (
                    f"讨论区回帖 #{post.get('seq')}：{content[:60]}"
                    if ok else "讨论区回帖失败"),
            })
        elif action_type in ("discussion_create", "forum_thread_create"):
            thread = output.get("thread") if isinstance(
                output.get("thread"), Mapping) else {}
            title = str(thread.get("title") or "")
            view.update({
                "thread_id": str(thread.get("thread_id") or ""),
                "title": title,
                "board": str(thread.get("board") or "life"),
                "summary": (
                    f"在生活区创建主题：{title[:60]}" if ok
                    else "创建主题失败"),
            })
        elif action_type in ("discussion_wake_set",):
            view.update({
                "thread_id": str(output.get("thread_id") or ""),
                "delay_seconds": output.get("delay_seconds"),
                "alarm_id": str(output.get("alarm_id") or ""),
                "summary": (
                    f"设置下次讨论唤醒：+{output.get('delay_seconds')}s"
                    if ok else "设置讨论唤醒失败"),
            })
        elif action_type in ("discussion_wake_cancel",):
            view.update({
                "thread_id": str(output.get("thread_id") or ""),
                "summary": "取消下次讨论唤醒" if ok else "取消讨论唤醒失败",
            })
        elif action_type == "message_send":
            to = str(item.get("to") or output.get("to") or "")
            view.update({
                "to": to,
                "message_id": str(output.get("message_id") or ""),
                "summary": f"给 {to} 发消息" if ok else "发消息失败",
            })
        elif action_type == "alarm_create":
            view.update({
                "alarm_id": str(output.get("alarm_id") or ""),
                "next_fire_at": str(output.get("next_fire_at") or ""),
                "summary": "设置自己的闹钟" if ok else "设置闹钟失败",
            })
        elif action_type == "alarm_cancel":
            view.update({
                "alarm_id": str(output.get("alarm_id") or ""),
                "summary": "取消自己的闹钟" if ok else "取消闹钟失败",
            })
        elif action_type in ("private_write", "private_delete"):
            path = str(output.get("path") or "")
            view.update({
                "path": path,
                "summary": (
                    ("写私有空间：" if action_type == "private_write"
                     else "删除私有空间：") + path[:80]
                    if ok else "私有空间操作失败"),
            })
        elif action_type.startswith("short_term_memory_") or (
                action_type.startswith("long_term_memory_")):
            view.update({
                "summary": (
                    f"记忆操作：{action_type}" if ok else "记忆操作失败"),
            })
        elif action_type in ("forum_post",):
            post = output.get("post") if isinstance(
                output.get("post"), Mapping) else {}
            view.update({
                "thread_id": str(post.get("thread_id") or ""),
                "post_id": str(post.get("post_id") or ""),
                "summary": "论坛回帖" if ok else "论坛回帖失败",
            })
        elif action_type == "reply":
            to = str(item.get("to") or output.get("to") or "")
            view.update({
                "to": to,
                "message_id": str(output.get("message_id") or ""),
                "summary": f"回复 {to}" if ok else "回复失败",
            })
        elif action_type == "no_op":
            view["summary"] = "no_op"
        else:
            view["summary"] = action_type or "未知动作"
        return view

    @staticmethod
    def _life_read_views(detail: Mapping[str, Any]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for item in (detail.get("reads") or [])[:20]:
            if not isinstance(item, Mapping):
                continue
            output = item.get("output") if isinstance(
                item.get("output"), Mapping) else {}
            path = str(output.get("path") or "")
            entry: Dict[str, Any] = {
                "type": str(item.get("type") or ""),
                "ok": bool(item.get("ok")),
            }
            if path:
                entry["path"] = path
            if not entry["ok"]:
                entry["error"] = str(
                    item.get("error") or output.get("error")
                    or output.get("message") or "failed")
            out.append(entry)
        return out

    @staticmethod
    def _life_factual_summary(
        action_views: List[Mapping[str, Any]],
        read_views: List[Mapping[str, Any]],
        *,
        outcome: str,
        stop_reason: str,
    ) -> str:
        """列表用系统事实摘要；不使用模型生成的叙事 summary。"""
        ok_parts = [
            str(item.get("summary") or item.get("type") or "")
            for item in action_views if item.get("ok")
        ]
        ok_parts = [part for part in ok_parts if part]
        if ok_parts:
            return "；".join(ok_parts[:4])
        if action_views:
            return "动作失败"
        if read_views:
            return f"读取 {len(read_views)} 项"
        if outcome == "no_op" or outcome == "no_notify":
            return "无动作"
        if outcome == "skipped_busy":
            return "忙碌跳过"
        if outcome == "cancelled":
            return "已取消"
        if outcome == "interrupted":
            return "已中断"
        if outcome == "failed":
            return stop_reason or "失败"
        return outcome or "无动作"

    def _life_run_summary(
        self, run: Mapping[str, Any], *, agent_names: Mapping[str, str],
    ) -> Dict[str, Any]:
        detail = run.get("detail")
        if not isinstance(detail, Mapping):
            detail = {}
        agent_id = str(run.get("agent_id") or "")
        action_views = [
            self._life_action_view(item)
            for item in (detail.get("actions") or [])
            if isinstance(item, Mapping)
        ]
        read_views = self._life_read_views(detail)
        errors: List[str] = []
        raw_errors = detail.get("errors")
        if isinstance(raw_errors, list):
            errors.extend(str(item) for item in raw_errors[:10] if item)
        if detail.get("error"):
            errors.append(str(detail.get("error")))
        warnings: List[str] = []
        raw_warnings = detail.get("warnings")
        if isinstance(raw_warnings, list):
            warnings.extend(str(item) for item in raw_warnings[:10] if item)
        outcome = str(run.get("outcome") or "")
        stop_reason = str(detail.get("stop_reason") or "")
        raw_trace = detail.get("trace")
        trace_steps = len(raw_trace) if isinstance(raw_trace, list) else 0
        return {
            "run_id": str(run.get("run_id") or ""),
            "wakeup_id": str(run.get("wakeup_id") or ""),
            "agent_id": agent_id,
            "agent_name": str(agent_names.get(agent_id) or agent_id),
            "trigger_kind": self._life_trigger_kind(run),
            "outcome": outcome,
            "summary": str(run.get("summary") or ""),
            "action_summary": self._life_factual_summary(
                action_views, read_views,
                outcome=outcome, stop_reason=stop_reason),
            "trace_steps": trace_steps,
            "started_at": str(run.get("started_at") or ""),
            "finished_at": str(run.get("finished_at") or ""),
            "scheduled_for": str(run.get("scheduled_for") or ""),
            "task_ids": list(detail.get("task_ids") or []),
            "alarm_id": str(detail.get("alarm_id") or ""),
            "context": dict(detail.get("context") or {})
            if isinstance(detail.get("context"), Mapping) else {},
            "reply": str(detail.get("reply") or ""),
            "actions": action_views,
            "reads": read_views,
            "errors": errors,
            "warnings": warnings,
            "llm_calls": int(detail.get("llm_calls") or 0),
            "tokens": int(detail.get("tokens") or 0),
            "cost_ai": float(detail.get("cost_ai") or 0.0),
            "model": str(detail.get("model") or ""),
            "provider": str(detail.get("provider") or ""),
            "stop_reason": stop_reason,
        }

    @staticmethod
    def _life_empty_agent_summary() -> Dict[str, Any]:
        return {
            "runs": 0, "triggers": {}, "outcomes": {},
            "actions": {}, "posts": 0, "threads_created": 0,
            "messages_sent": 0, "wake_set": 0, "wake_cancel": 0,
            "private_writes": 0, "memory_ops": 0,
            "llm_calls": 0, "tokens": 0, "cost_ai": 0.0,
        }

    def _life_accumulate(
        self, summary: Dict[str, Any], item: Mapping[str, Any],
    ) -> None:
        summary["runs"] += 1
        trigger = str(item.get("trigger_kind") or "")
        outcomes = summary["outcomes"]
        outcomes[str(item.get("outcome") or "")] = int(
            outcomes.get(str(item.get("outcome") or ""), 0)) + 1
        triggers = summary["triggers"]
        triggers[trigger] = int(triggers.get(trigger, 0)) + 1
        for action in (item.get("actions") or []):
            if not action.get("ok"):
                continue
            action_type = str(action.get("type") or "")
            counts = summary["actions"]
            counts[action_type] = int(counts.get(action_type, 0)) + 1
            if action_type == "discussion_post":
                summary["posts"] += 1
            elif action_type in ("discussion_create", "forum_thread_create"):
                summary["threads_created"] += 1
            elif action_type == "message_send":
                summary["messages_sent"] += 1
            elif action_type == "discussion_wake_set":
                summary["wake_set"] += 1
            elif action_type == "discussion_wake_cancel":
                summary["wake_cancel"] += 1
            elif action_type in ("private_write", "private_delete"):
                summary["private_writes"] += 1
            elif action_type.startswith(
                    "short_term_memory_") or action_type.startswith(
                    "long_term_memory_"):
                summary["memory_ops"] += 1
        summary["llm_calls"] += int(item.get("llm_calls") or 0)
        summary["tokens"] += int(item.get("tokens") or 0)
        summary["cost_ai"] = round(
            float(summary["cost_ai"]) + float(item.get("cost_ai") or 0.0), 8)

    def life_log(
        self,
        *,
        date: str = "",
        agent_id: str = "all",
        trigger: str = "all",
    ) -> Dict[str, Any]:
        """Agent 每日生活层唤醒日志：按控制器时区聚合，不含 Work 执行。"""
        tz_name = str(self.timezone or DEFAULT_TIMEZONE)
        try:
            tz = ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            tz = timezone.utc
            tz_name = "UTC"
        raw_date = str(date or "").strip()
        if raw_date:
            try:
                day = datetime.strptime(raw_date, "%Y-%m-%d").date()
            except ValueError as exc:
                raise ValueError("date 必须是 YYYY-MM-DD") from exc
        else:
            day = datetime.now(tz).date()
        start_local = datetime(
            day.year, day.month, day.day, tzinfo=tz)
        end_local = start_local + timedelta(days=1)
        since = start_local.astimezone(timezone.utc).isoformat()
        until = end_local.astimezone(timezone.utc).isoformat()
        trigger_key = str(trigger or "all").strip().lower()
        allowed_triggers = {"all", "life_cycle", "message", "discussion", "alarm"}
        if trigger_key not in allowed_triggers:
            raise ValueError(
                "trigger 必须是 all / life_cycle / message / discussion / alarm")
        agent_key = str(agent_id or "all").strip()
        if agent_key in ("", "*"):
            agent_key = "all"
        if agent_key != "all" and agent_key not in self._agent_ids:
            raise ValueError(f"未知 Agent：{agent_key!r}")
        agent_names = {
            aid: self._agent_name(aid) for aid in self._agent_ids
        }
        runs: List[Dict[str, Any]] = []
        service = self.alarm_service
        if service is not None:
            raw_runs = service.store.list_runs_between(
                since=since, until=until,
                agent_id="" if agent_key == "all" else agent_key,
                limit=3000,
            )
            for run in raw_runs:
                item = self._life_run_summary(run, agent_names=agent_names)
                if (trigger_key != "all"
                        and item["trigger_kind"] != trigger_key):
                    continue
                runs.append(item)
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for item in runs:
            grouped.setdefault(str(item.get("agent_id") or ""), []).append(item)
        agent_ids = [
            aid for aid in self._agent_ids if aid in grouped
        ]
        if agent_key != "all" and agent_key not in agent_ids:
            agent_ids = [agent_key]
        agents_out: List[Dict[str, Any]] = []
        total_summary = self._life_empty_agent_summary()
        for aid in agent_ids:
            items = grouped.get(aid, [])
            summary = self._life_empty_agent_summary()
            for item in items:
                self._life_accumulate(summary, item)
            for key in ("runs", "posts", "threads_created", "messages_sent",
                        "wake_set", "wake_cancel", "private_writes",
                        "memory_ops", "llm_calls", "tokens"):
                total_summary[key] += int(summary[key])
            total_summary["cost_ai"] = round(
                float(total_summary["cost_ai"])
                + float(summary["cost_ai"]), 8)
            agents_out.append({
                "agent_id": aid,
                "name": str(agent_names.get(aid) or aid),
                "summary": summary,
                "runs": items,
            })
        return {
            "ok": True,
            "date": day.isoformat(),
            "timezone": tz_name,
            "since": since,
            "until": until,
            "agent_id": agent_key,
            "trigger": trigger_key,
            "agents": agents_out,
            "totals": total_summary,
        }

    def life_log_detail(self, run_id: str) -> Dict[str, Any]:
        """单条生活唤醒日志完整详情（原始 detail 原样返回）。"""
        key = str(run_id or "").strip()
        service = self.alarm_service
        run = service.run_detail(key) if (service and key) else None
        if run is None:
            raise ValueError("生活日志记录不存在")
        detail = run.get("detail")
        trace = (
            detail.get("trace")
            if isinstance(detail, Mapping)
            and isinstance(detail.get("trace"), list)
            else []
        )
        return {
            "ok": True,
            "activity": run,
            "trigger_kind": self._life_trigger_kind(run),
            "trace": trace,
        }

    def agent_memory(self, agent_id: str) -> Dict[str, Any]:
        """Agent 的短期 / 长期记忆快照（只读）。"""
        key = str(agent_id or "").strip()
        if key not in self._agent_ids:
            raise ValueError(f"未知 Agent：{key!r}")
        short_service = getattr(
            self.rt, "private_short_term_memory", None)
        long_service = getattr(
            self.rt, "private_long_term_memory", None)
        memory = short_service.read(key) if short_service else None
        entries = [entry.to_dict() for entry in memory.entries] if memory else []
        long_entries = (
            [entry.to_dict() for entry in long_service.all(key)]
            if long_service else [])
        return {
            "agent_id": key,
            "short": {
                "revision": int(memory.revision) if memory else 0,
                "entries": entries,
                "needs_compaction": bool(memory.needs_compaction)
                if memory else False,
            },
            "long": long_entries,
        }

    def delete_agent_memory(
        self, agent_id: str, *, kind: str, entry_id: str,
        expected_revision: Optional[int] = None,
    ) -> Dict[str, Any]:
        """删除一条短期 / 长期记忆。"""
        key = str(agent_id or "").strip()
        if key not in self._agent_ids:
            raise ValueError(f"未知 Agent：{key!r}")
        target = str(entry_id or "").strip()
        if not target:
            raise ValueError("缺少 entry_id")
        if kind == "short":
            service = getattr(self.rt, "private_short_term_memory", None)
            if service is None:
                raise ValueError("短期记忆服务未启用")
            memory = service.read(key)
            revision = (
                int(expected_revision)
                if expected_revision is not None
                else int(memory.revision))
            service.update(
                key, expected_revision=revision,
                entry_id=target, remove=True)
        elif kind == "long":
            service = getattr(self.rt, "private_long_term_memory", None)
            if service is None:
                raise ValueError("长期记忆服务未启用")
            if not service.delete(key, target):
                raise ValueError("长期记忆不存在")
        else:
            raise ValueError("kind 必须是 short / long")
        return self.agent_memory(key)

    def clear_agent_memory(self, agent_id: str) -> Dict[str, Any]:
        """清空该 Agent 的短期 + 归档 + 长期记忆；不可恢复。"""
        key = str(agent_id or "").strip()
        if key not in self._agent_ids:
            raise ValueError(f"未知 Agent：{key!r}")
        short_service = getattr(
            self.rt, "private_short_term_memory", None)
        long_service = getattr(
            self.rt, "private_long_term_memory", None)
        deleted: Dict[str, int] = {
            "short_term": 0, "archived": 0, "long_term": 0}
        if short_service is not None:
            deleted.update(short_service.clear(key))
        if long_service is not None:
            deleted["long_term"] = int(long_service.clear(key))
        return {
            "agent_id": key,
            "deleted": deleted,
            "memory": self.agent_memory(key),
        }

    def activity_detail(self, run_id: str) -> Dict[str, Any]:
        """单条 Activity 详情：打开时取一次，不参与轮询。"""
        key = str(run_id or "").strip()
        service = self.alarm_service
        run = service.run_detail(key) if (service and key) else None
        if run is None or str(run.get("agent_id") or "") != self.front_agent:
            # 不区分「不存在」和「不属于当前 Front」，避免泄露其他 Agent。
            raise ValueError("活动记录不存在")
        return {"ok": True, "activity": run}

    def mark_activities_seen(
        self, agent_id: str, *, run_id: str = "",
    ) -> Dict[str, Any]:
        """把未读水位推进到 `run_id` 的 started_at；不传则推进到现在。"""
        key = str(agent_id or "").strip()
        if key not in self._agent_ids:
            raise ValueError(f"未知 Agent：{key!r}")
        seen = _now()
        target = str(run_id or "").strip()
        if target:
            service = self.alarm_service
            run = service.run_detail(target) if service else None
            if run is None or str(run.get("agent_id") or "") != key:
                raise ValueError("活动记录不存在")
            seen = str(run.get("started_at") or "") or seen
            current = self._activity_seen.get(key, "")
            if current and current >= seen:
                seen = current
        with self._lock:
            self._activity_seen[key] = seen
        self._persist_settings()
        service = self.alarm_service
        unread = service.count_runs(key, since=seen) if service else 0
        return {"agent_id": key, "seen_at": seen, "unread": int(unread)}

    def apply_system_settings(
        self, action: str, payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        if self.system_settings is None:
            raise ValueError("系统设置写入未启用")
        with self._lock:
            result = self.system_settings.apply(action, payload or {})
        self._notify()
        return result

    def apply_worker_roles(
        self, action: str, payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        payload = dict(payload or {})
        with self._lock:
            if action == "upsert":
                self.worker_roles.upsert(payload)
            elif action == "archive":
                self.worker_roles.archive(str(payload.get("role_id") or ""))
            elif action == "reset":
                self.worker_roles.reset(str(payload.get("role_id") or ""))
            else:
                raise WorkerRoleError(f"未知角色动作：{action!r}")
        self._notify()
        return self.worker_roles.to_dict()

    # ---- 角色资料库（只读） ----
    def role_library_overview(self) -> Dict[str, Any]:
        """角色配置 + 是否有只读资料库；只读、不创建任何目录。"""
        roles = []
        seen = set()
        for item in self.worker_roles.to_dict().get("roles", []):
            role_id = str(item.get("role_id") or "")
            listed = self.role_library.list_docs(role_id)
            has_library = bool(listed.get("ok"))
            seen.add(role_id)
            roles.append({
                "role_id": role_id,
                "name": item.get("name") or role_id,
                "description": item.get("description") or "",
                "builtin": bool(item.get("builtin")),
                "archived": bool(item.get("archived")),
                "configured": True,
                "has_library": has_library,
                "doc_count": int(listed.get("count") or 0)
                if has_library else 0,
                "library_name": str(listed.get("name") or "")
                if has_library else "",
                "library_description": str(
                    listed.get("description") or "") if has_library else "",
            })
        # 资料库存在但角色配置里没有对应定义时也展示（只读目录事实）。
        for role_id in self.role_library.available_roles():
            if role_id in seen:
                continue
            listed = self.role_library.list_docs(role_id)
            if not listed.get("ok"):
                continue
            roles.append({
                "role_id": role_id,
                "name": str(listed.get("name") or role_id),
                "description": "",
                "builtin": False,
                "archived": False,
                "configured": False,
                "has_library": True,
                "doc_count": int(listed.get("count") or 0),
                "library_name": str(listed.get("name") or ""),
                "library_description": str(listed.get("description") or ""),
            })
        return {
            "ok": True,
            "roles": roles,
            "available": self.role_library.available_roles(),
        }

    def role_library_docs(self, role_id: str) -> Dict[str, Any]:
        return self.role_library.list_docs(str(role_id or ""))

    def role_library_doc(
        self, role_id: str, doc: str = "",
    ) -> Dict[str, Any]:
        return self.role_library.read_doc(str(role_id or ""), doc)

    def role_library_search(
        self, role_id: str, query: str, *, max_results: int = 10,
    ) -> Dict[str, Any]:
        return self.role_library.search(
            str(role_id or ""), query, max_results=max_results)

    # ---- 角色分配解析（任务级 / 讨论成员级） ----
    def _resolve_assignment_roles(
        self,
        raw_roles: Any,
        *,
        include_archived: bool = False,
        context: str = "Front 选择了未知 Worker 角色",
    ) -> tuple[List[Any], str]:
        ids = normalize_role_ids(raw_roles)
        if not ids:
            ids = [DEFAULT_ROLE]
        if len(ids) > MAX_ROLES_PER_ASSIGNMENT:
            return [], (
                f"一次最多分配 {MAX_ROLES_PER_ASSIGNMENT} 个角色："
                + ", ".join(ids))
        roles, missing = self.worker_roles.resolve_many(
            ids, include_archived=include_archived)
        if missing or not roles:
            label = missing[0] if missing else ids[0]
            return [], f"{context}：{label!r}"
        return roles, ""

    def _resolve_task_roles(self, acceptance: Any) -> List[Any]:
        raw: Any = None
        if isinstance(acceptance, Mapping):
            raw = acceptance.get("roles")
            if not normalize_role_ids(raw):
                raw = acceptance.get("role")
        roles, _missing = self.worker_roles.resolve_many(
            raw or [DEFAULT_ROLE], include_archived=True)
        if not roles:
            fallback = self.worker_roles.resolve(
                DEFAULT_ROLE, include_archived=True)
            return [fallback] if fallback is not None else []
        return roles

    def _persist_settings(self) -> None:
        if self.settings_path is None:
            return
        try:
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            self.settings_path.write_text(
                json.dumps(self.settings_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    # ------------------------------------------------------------
    # 提交
    # ------------------------------------------------------------
    def submit(
        self,
        human_text: str,
        *,
        workdir: str = "",
        client_message_id: str = "",
        answer_context: Optional[Mapping[str, Any]] = None,
    ) -> str:
        text = str(human_text or "").strip()
        if not text:
            raise ValueError("输入不能为空")
        # 工作目录在这里只保存；路径校验和「同项目只有一个任务」放到
        # 真正创建 Task 的 handoff 阶段。否则像“提交”这样的控制消息
        # 会因为当前选区里还有未完成项目而被 400 拒绝。
        target_workdir = str(workdir or "").strip()
        client_id = str(client_message_id or "").strip()[:128]

        with self._submit_lock:
            if client_id:
                existing = self._client_submissions.get(client_id)
                if existing is not None:
                    if (
                        existing.get("text") != text
                        or existing.get("workdir") != target_workdir
                    ):
                        raise ValueError(
                            "同一个 client_message_id 不能对应不同的提交内容")
                    return existing["job_id"]

            job = WorkJob(
                job_id=f"job_{uuid.uuid4().hex[:10]}",
                human_text=text,
                workdir=target_workdir,
                client_message_id=client_id,
                answer_context=dict(answer_context or {}),
                created_at=_now(),
                updated_at=_now(),
            )
            # 先登记 Job，再发消息：Front Inbox Handler 可能立刻消费，
            # 必须能按 payload.job_id 找到它。
            with self._lock:
                self._jobs[job.job_id] = job
                self._job_order.append(job.job_id)

            conversation_id = ""
            human_message_id = ""
            if self.human_gateway is not None:
                try:
                    conversation_id = self.human_gateway.conversation_id(
                        self.front_agent)
                    job.conversation_id = conversation_id
                    human_message_id = self.human_gateway.send_human_message(
                        text,
                        to_agent=self.front_agent,
                        job_id=job.job_id,
                        conversation_id=conversation_id,
                        client_message_id=client_id,
                    )
                except Exception as exc:                      # noqa: BLE001
                    logger.warning("Human Gateway 写入失败：%s", exc)
            job.conversation_id = conversation_id
            job.human_message_id = human_message_id
            with self._lock:
                self._message(
                    "human", text, job_id=job.job_id,
                    message_id=human_message_id)
            if client_id:
                self._client_submissions[client_id] = {
                    "job_id": job.job_id,
                    "text": text,
                    "workdir": target_workdir,
                }

            # Phase 3：Front Inbox 消费到 human_message 后派发 Job。
            # 没有 Front consumer / Gateway 失败时保留直连回退，
            # 避免测试、CLI 和老部署中的 Job 卡死。
            if (self._front_inbox_consumer is not None
                    and self._front_inbox_consumer.running
                    and human_message_id):
                return job.job_id
            self._executor.submit(self._run_job, job)
            return job.job_id

    def answer_question(
        self, task_id: str, answer: str, *, option_id: str = "",
    ) -> str:
        """Human 直接回答 Agent 的中途问题；不经过 Front。"""
        text = str(answer or "").strip()
        with self._lock:
            try:
                task = self.rt.tasks.get(str(task_id))
            except Exception:                                 # noqa: BLE001
                task = None
            if task is None:
                raise ValueError("找不到这个 Task")
            if not getattr(task, "is_open", False):
                raise ValueError(f"Task 当前是 {task.status}，不能回答问题")
            directory = self.task_directories.for_task(task.task_id)
            qpath = directory.aieos / "question.json"
            try:
                question = json.loads(qpath.read_text("utf-8"))
            except (OSError, ValueError):
                question = None
            if not isinstance(question, dict):
                raise ValueError("这个 Task 当前没有待回答的问题")
            options = question.get("options") or []
            chosen = ""
            if option_id:
                for index, item in enumerate(options):
                    label = str(item)
                    if option_id in (label, str(index), str(index + 1)):
                        chosen = label
                        break
            answer_text = "\n".join(
                item for item in (chosen, text) if item)
            if not answer_text:
                raise ValueError("回答不能为空")
            if question.get("kind") in (
                    "dependency_approval", "asset_approval"):
                if "批准" not in answer_text and "拒绝" not in answer_text:
                    raise ValueError("请选择批准或拒绝")
            worker = str(task.contractor or task.creator or "")
            if not worker:
                raise ValueError("Task 没有执行 Agent")
            directory.write_json("ANSWER.json", {
                "task_id": task.task_id,
                "question": question,
                "answer": answer_text,
                "answered_at": _now(),
            })
            try:
                qpath.unlink()
            except OSError:
                pass
            history_path = directory.aieos / "questions.json"
            try:
                history = json.loads(
                    history_path.read_text("utf-8"))
            except (OSError, ValueError):
                history = []
            if not isinstance(history, list):
                history = []
            history.append({
                **question,
                "answer": answer_text,
                "answered_at": _now(),
            })
            directory.write_json("questions.json", history)
            job = WorkJob(
                job_id=f"job_{uuid.uuid4().hex[:10]}",
                human_text=f"回答：{answer_text}",
                task_id=task.task_id,
                front_intent="answer",
                front_decision={
                    "intent": "answer",
                    "task_id": task.task_id,
                    "answer": answer_text,
                    "question": question,
                },
                created_at=_now(),
                updated_at=_now(),
            )
            self._jobs[job.job_id] = job
            self._job_order.append(job.job_id)
            self._message(
                "human", f"回答：{answer_text}",
                job_id=job.job_id, task_id=task.task_id)
        self._executor.submit(self._run_answer_job, job)
        return job.job_id

    def answer_front_question(
        self, question_id: str, answer: str = "", *, option_id: str = "",
    ) -> str:
        """人类回答 Front 的 clarify 提问，并让 Front 带着上下文继续。"""
        qid = str(question_id or "").strip()
        free_text = str(answer or "").strip()
        chosen = ""
        with self._lock:
            question = self._front_questions.get(qid)
            if question is None:
                raise ValueError("这个 Front 提问不存在或已回答")
            options = question.get("options") or []
            if option_id:
                for index, item in enumerate(options):
                    label = str(item)
                    if option_id in (label, str(index), str(index + 1)):
                        chosen = label
                        break
            if question.get("allow_free_text") is False:
                if not chosen:
                    raise ValueError("这个问题需要从选项中选择一个回答")
                free_text = ""
            answer_text = "\n".join(
                item for item in (chosen, free_text) if item)
            if not answer_text:
                raise ValueError("回答不能为空")
            self._front_questions.pop(qid, None)
            self._save_front_questions()
            context = {
                "question_id": qid,
                "question": str(question.get("question") or ""),
                "options": list(options),
                "selected_option": chosen,
                "answer": answer_text,
                "asked_at": str(question.get("asked_at") or ""),
            }
            workdir = str(question.get("workdir") or "")
        try:
            return self.submit(
                answer_text, workdir=workdir, answer_context=context)
        except Exception:
            with self._lock:
                self._front_questions[qid] = question
                self._save_front_questions()
            raise

    @staticmethod
    def _approval_result_text(outcome: Any) -> str:
        if not isinstance(outcome, Mapping):
            return "审批已处理"
        if outcome.get("status") == "rejected":
            return "人类拒绝了该请求。"
        if outcome.get("ok"):
            if outcome.get("kind") == "asset_fetch":
                return (
                    f"审批已批准；资料已下载到 {outcome.get('path')}"
                    f"（{outcome.get('bytes')} bytes，sha256="
                    f"{outcome.get('sha256')}）。")
            manager = outcome.get("manager") or "依赖"
            return (
                f"审批已批准；{manager} 安装完成，环境路径："
                f"{outcome.get('env_path')}。")
        return (
            "审批已批准，但执行失败："
            + str(outcome.get("message") or outcome.get("code")
                  or "未知错误"))
    def _run_answer_job(self, job: WorkJob) -> None:
        """回答后直接恢复 Agent；不调用 Front。"""
        worker = ""
        admitted = False
        prompt_log.bind_job(job.job_id)
        try:
            if not self._admit_job(job):
                return
            admitted = True
            task = self.rt.tasks.get(job.task_id)
            if task is None:
                self._fail(job, "找不到要恢复的 Task")
                return
            worker = str(task.contractor or task.creator or "")
            if not worker:
                self._fail(job, "Task 没有执行 Agent")
                return
            with self._condition:
                while not self._closed:
                    if self.availability.try_acquire(worker):
                        break
                    job.status = JobStatus.WAITING_FOR_AGENT
                    self._touch(job)
                    self._condition.wait(timeout=0.5)
                else:
                    return
            job.leader = worker
            job.members = [worker]
            self._bind_agent(worker, job, "LEADER")
            self._bind_task_to_agents([worker], task.task_id)
            self._set_job(job, JobStatus.RUNNING)
            answer_text = ""
            question: Dict[str, Any] = {}
            if isinstance(job.front_decision, Mapping):
                answer_text = str(
                    job.front_decision.get("answer") or "").strip()
                raw_q = job.front_decision.get("question")
                if isinstance(raw_q, Mapping):
                    question = dict(raw_q)
            if question.get("kind") in (
                    "dependency_approval", "asset_approval"):
                request_id = str(question.get("request_id") or "")
                approved = (
                    "拒绝" not in answer_text
                    and "批准" in answer_text)
                directory = self._task_directory(task)
                outcome = self.dependency_service.resolve_approval(
                    aieos_dir=directory.aieos,
                    request_id=request_id,
                    approved=approved,
                    answer=answer_text,
                )
                summary = self._approval_result_text(outcome)
                combined = (answer_text + "\n\n" + summary).strip()
                directory.write_json("ANSWER.json", {
                    "task_id": task.task_id,
                    "question": question,
                    "answer": combined,
                    "answered_at": _now(),
                })
                self._message(
                    "system",
                    f"人类已处理审批：{summary}",
                    job_id=job.job_id, task_id=task.task_id)
            self._message(
                "system",
                f"人类已回答，{worker} 继续 Task {task.task_id}。",
                job_id=job.job_id, task_id=task.task_id)
            acceptance = getattr(task, "acceptance", None) or {}
            roles = self._resolve_task_roles(acceptance)
            role = roles[0] if roles else None
            role_ids = [item.role_id for item in roles]
            role_prompt = render_roles_prompt(roles) if roles else ""
            if self._pi_enabled(worker):
                runner = self._pi_runner(
                    task,
                    round_sink=lambda payload: self._record_round(
                        task.task_id, payload),
                    should_stop=lambda: job.cancelled,
                    role_prompt=role_prompt,
                    role=role,
                    roles=roles,
                    role_ids=role_ids,
                )
            else:
                brief = acceptance.get("brief")
                if not isinstance(brief, Mapping):
                    brief = {"goal": task.description,
                             "task_text": task.description}
                task_directory = self._task_directory(task)
                checkpoint = self._read_checkpoint(task.task_id)
                resume_context = (
                    checkpoint.render() if checkpoint is not None else "")
                runner = BuiltinWorkRuntime(
                    self.rt, task,
                    task_directory=task_directory,
                    workdir=Path(task_directory.workdir),
                    project_lock_manager=self.project_locks,
                    brief=dict(brief),
                    max_read_only_turns=self.max_read_only_turns,
                    cognitive_budget=self.cognitive_budget,
                    compact_remaining_percent=(
                        self.builtin_compact_remaining_percent),
                    timeout_seconds=self._pi_timeout(),
                    resume_context=resume_context,
                    role_prompt=role_prompt,
                    role_ids=role_ids,
                    agent_unavailable_reason_fn=(
                        self._life_agent_unavailable_reason),
                    should_stop=lambda: job.cancelled,
                    round_sink=lambda payload: self._record_round(
                        task.task_id, payload),
                    stream_callback=self._task_stream_callback(
                        task.task_id, worker),
                    **self._discussion_runtime_kwargs(task),
                    dependency_service=self.dependency_service,
                )
            result = runner.run()
            if job.cancelled:
                self._finish_cancelled(job, task.task_id)
            else:
                self._finish_work(job, None, task.task_id, result)
        except Exception as exc:                              # noqa: BLE001
            self._fail(job, f"{type(exc).__name__}: {exc}")
        finally:
            if worker:
                self.availability.release(worker)
                if job.status not in (JobStatus.WAITING_HUMAN, JobStatus.WAITING_DISCUSSION):
                    self._unbind_agent(worker)
            if admitted:
                with self._condition:
                    self._active_jobs = max(0, self._active_jobs - 1)
            prompt_log.clear_job()
            self._write_job_log(job)
            self._notify()

    def _admit_job(self, job: WorkJob) -> bool:
        """等待一个并行任务槽位；设置修改后可立即生效。"""
        with self._condition:
            while not self._closed:
                if self._active_jobs < self.max_parallel_teams:
                    self._active_jobs += 1
                    return True
                job.status = JobStatus.QUEUED
                self._touch(job)
                self._condition.wait(timeout=0.5)
        return False

    @staticmethod
    def _front_truncated_note(continuations: int) -> str:
        return (
            "⚠️ Front 输出达到模型 token 上限："
            f"已自动续写 {int(continuations)} 次仍未结束，"
            "以上内容可能不完整。")

    def _run_job(self, job: WorkJob) -> None:
        leader = str(getattr(job, "assigned_worker", "") or "")
        members: List[str] = []
        admitted = False
        turn_truncated = False
        turn_continuations = 0
        prompt_log.bind_job(job.job_id)
        try:
            # 批量派发的子 Job：Front 已在本轮完成决策，直接执行 handoff。
            precomputed = getattr(job, "precomputed_decision", None)
            if precomputed is not None:
                if not self._admit_job(job):
                    return
                admitted = True
                self._set_job(job, JobStatus.RUNNING)
                if precomputed.intent in (
                        FrontIntent.REWORK, FrontIntent.FOLLOW_UP):
                    leader, members = self._resume_or_rework(
                        job, precomputed, None)
                else:
                    leader, members = self._run_handoff_solo(
                        job, precomputed, None)
                return
            # Front 决策本身不占任务并行槽位：即使已有 max_parallel_teams
            # 个 Task 在跑，人类仍能及时提交 cancel / interrupt / follow_up
            # 等控制指令并看到 Front 思考过程；真正执行 Task 前再占位。
            if self._closed:
                return
            self._set_job(job, JobStatus.FRONT_ANALYZING)
            front = self._front_runtime(
                self._front_project_root(job),
                self._front_checkpoint_id(job.job_id),
                self._consumable_front_checkpoint(job),
            )
            if front is None:
                self._fail(job, "Front Agent 没有可用的 Brain")
                return

            active, completed = self._task_refs()
            with self._front_lock:
                front_started = time.perf_counter()
                self._front_stream_start(
                    job.job_id, human_text=job.human_text,
                    conversation_id=job.conversation_id)
                front_completed = False
                front_error = ""
                try:
                    try:
                        turn = self._front_turn(
                            front, job, active, completed)
                    except FrontUnavailableError as exc:
                        front_error = str(exc)
                        job.front_ms = max(0, int(
                            (time.perf_counter() - front_started) * 1000))
                        job.front_actions = list(
                            getattr(front, "last_action_history", []) or [])
                        job.front_decision = {
                            "error": str(exc),
                            "raw_output": str(
                                getattr(front, "last_raw_output", "") or ""),
                            "attempts": list(
                                getattr(front, "last_attempts", []) or []),
                        }
                        self._interrupt_front(job, str(exc))
                        return
                    front_completed = True
                    job.front_ms = max(0, int(
                        (time.perf_counter() - front_started) * 1000))
                    job.front_thinking = self._thinking_for(
                        self.front_agent, "decision")
                finally:
                    self._front_stream_stop(
                        job.job_id, completed=front_completed,
                        error=front_error)

            turn_truncated = bool(getattr(turn, "truncated", False))
            turn_continuations = int(
                getattr(turn, "continuations", 0) or 0)
            decisions = [item for item in (turn.decisions or [])]
            if not decisions:
                self._fail(job, "Front 没有给出任何决定")
                return
            control = [
                item for item in decisions
                if item.intent not in (
                    FrontIntent.HANDOFF, FrontIntent.REWORK,
                    FrontIntent.FOLLOW_UP,
                )
            ]
            work = [
                item for item in decisions
                if item.intent in (
                    FrontIntent.HANDOFF, FrontIntent.REWORK,
                    FrontIntent.FOLLOW_UP,
                )
            ]
            headline = work[0] if work else decisions[0]
            self._apply_front_mode(
                headline,
                front_mode=self._effective_front_mode(decisions))
            job.front_intent = headline.intent
            front_data = headline.to_dict()
            front_data["decisions"] = [
                item.to_dict() for item in decisions]
            front_data["raw_output"] = (
                str(getattr(turn, "raw_output", "") or "")
                or headline.raw_output)
            front_data["attempts"] = list(
                getattr(turn, "attempts", []) or [])
            front_data["truncated"] = turn_truncated
            front_data["continuations"] = turn_continuations
            job.front_decision = front_data
            job.front_actions = list(
                getattr(turn, "action_history", None)
                or getattr(front, "last_action_history", [])
                or [])
            self._set_job(job, job.status)

            # 控制类动作可以先执行多个；执行类动作：
            #   · 一个 worker 一回合最多一个；
            #   · 多个 handoff 走批量派发（每个 worker 一个）；
            #   · rework / follow_up 仍然最多一个。
            for item in control:
                self._apply_control_decision(job, item)
            if len(work) > 1:
                self._dispatch_batch(job, work)
                return
            if not work:
                return
            decision = work[0]

            # 单任务执行 / 续跑 / 返工需要占用一个并行任务槽位。
            if not self._admit_job(job):
                return
            admitted = True

            if decision.intent in (
                FrontIntent.REWORK, FrontIntent.FOLLOW_UP,
            ):
                leader, members = self._resume_or_rework(
                    job, decision, front)
                return

            # ---- handoff ----
            if (decision.intent == FrontIntent.HANDOFF
                    and str(getattr(decision, "workdir", "") or "").strip()):
                try:
                    job.workdir = self._resolve_handoff_workdir(
                        str(getattr(job, "workdir", "") or ""),
                        decision.workdir)
                except ValueError as exc:
                    self._fail(job, str(exc))
                    return
            leader, members = self._run_handoff_solo(
                job, decision, front)
            return
        except Exception as exc:                              # noqa: BLE001
            self._fail(job, f"{type(exc).__name__}: {exc}")
        finally:
            for aid in [leader, *members]:
                if aid:
                    self.availability.release(aid)
                    # WAITING_HUMAN 保留 agent→task 绑定，UI 才能继续显示
                    # 气泡并知道回答属于哪个 Task。
                    if job.status not in (JobStatus.WAITING_HUMAN, JobStatus.WAITING_DISCUSSION):
                        self._unbind_agent(aid)
            if turn_truncated:
                self._message(
                    "system",
                    self._front_truncated_note(turn_continuations),
                    job_id=job.job_id)
            if admitted:
                with self._condition:
                    self._active_jobs = max(0, self._active_jobs - 1)
            prompt_log.clear_job()
            self._write_job_log(job)
            self._notify()

    # ------------------------------------------------------------
    # Front / Leader / Task
    # ------------------------------------------------------------
    def _web_search_client(self, agent_id: str) -> WebSearchClient:
        agent = self._agent(str(agent_id or ""))
        if agent is None:
            raise WebSearchError(f"未知 Agent：{agent_id!r}")
        brain = getattr(agent, "brain", None)
        credential = None
        try:
            credential = brain.credential_for("deepseek") if brain else None
        except Exception:                                     # noqa: BLE001
            credential = None
        material = str(getattr(credential, "material", "") or "")
        if not material:
            raise WebSearchError(
                f"{agent_id} 没有可用的 DeepSeek credential，无法搜索。")
        return WebSearchClient(
            material,
            base_url=os.environ.get(
                "AIEOS_WEB_SEARCH_BASE_URL", "https://api.deepseek.com"),
            timeout_seconds=30.0,
        )

    def web_search(
        self, agent_id: str, query: str, *,
        count: int = 5, need_content: bool = False,
        ori_question: str = "",
    ) -> Dict[str, Any]:
        return self._web_search_client(agent_id).search(
            query, count=count, need_content=need_content,
            ori_question=ori_question)

    def web_fetch(self, agent_id: str, url: str) -> Dict[str, Any]:
        return self._web_search_client(agent_id).fetch(url)

    def _front_project_root(self, job: WorkJob) -> str:
        """Front 只读项目能力绑定的目录（默认工作目录或用户选择的目录）。"""
        raw = str(getattr(job, "workdir", "") or "").strip()
        try:
            return self._validate_workdir(raw)
        except ValueError:
            return ""

    def _front_memory_facts(self) -> str:
        """Front 的跨对话记忆：短期 + 长期 top N。

        🔒 只读注入；写入由 Front 自己的记忆动作完成。
        """
        agent_id = self.front_agent
        parts: List[str] = []
        short_service = getattr(
            self.rt, "private_short_term_memory", None)
        if short_service is not None:
            try:
                memory = short_service.read(agent_id)
                if memory.entries:
                    parts.append(
                        "短期记忆（最近的经验）：\n"
                        + short_service.render(agent_id))
            except Exception:                                 # noqa: BLE001
                pass
        long_service = getattr(
            self.rt, "private_long_term_memory", None)
        if long_service is not None:
            try:
                if long_service.top(agent_id, limit=5):
                    parts.append(
                        "长期记忆（top 5）：\n"
                        + long_service.render_top(agent_id, limit=5))
            except Exception:                                 # noqa: BLE001
                pass
        return "\n\n".join(parts)

    def _delegated_alarm_allowed(self, agent_id: str) -> tuple:
        """目标 Agent 是否接受别人给它设置的闹钟。

        🔒 委托闹钟是 **wake request**，不是消息、不是命令。
           目标 Agent 必须显式开启 `life.accept_delegated_alarms`。
        """
        key = str(agent_id or "").strip()
        if not key:
            return False, "缺少目标 Agent"
        if key not in self._agent_ids:
            return False, f"未知 Agent：{key}"
        if key in self.disabled_agents or key in self.archived_agents:
            return False, f"Agent {key} 已停用或归档，不能设置闹钟"
        resolved = getattr(self.rt, "resolved_config", None)
        if resolved is None:
            return False, "当前 Runtime 没有解析配置，无法校验闹钟目标"
        policy = self._life_policy(key)
        if not policy.enabled:
            return False, f"Agent {key} 没有开启 life"
        if not policy.accept_delegated_alarms:
            return False, f"Agent {key} 没有接受委托闹钟"
        if not policy.wake_on_alarm:
            return False, f"Agent {key} 不会因闹钟唤醒"
        return True, ""

    def _agent_busy(self, agent_id: str) -> bool:
        """Front 的 message_send 只允许发给空闲 Agent。"""
        key = str(agent_id or "").strip()
        if not key:
            return False
        if self.availability.state(key) == AgentAvailability.WORKING:
            return True
        with self._lock:
            for job in self._jobs.values():
                if job.status not in _RUNNING_JOB_STATUSES:
                    continue
                if key == str(getattr(job, "leader", "") or ""):
                    return True
                if key in (getattr(job, "members", None) or []):
                    return True
        return False

    def _send_front_message(
        self,
        *,
        to_agent: str,
        text: Any = None,
        message_type: str = "TEXT",
        payload: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Front 作为发送方，经 CommunicationManager 发一条消息。"""
        communication = getattr(self.rt, "communication", None)
        if communication is None:
            return {"ok": False, "code": "no_communication",
                    "message": "当前 Runtime 没有通信层"}
        try:
            return run_coro(send_message_as(
                communication,
                from_agent=self.front_agent,
                to_agent=to_agent,
                message_type=message_type,
                text=None if text is None else str(text),
                payload=payload,
            ))
        except Exception as exc:                              # noqa: BLE001
            return {
                "ok": False, "code": "send_failed",
                "message": f"{type(exc).__name__}: {exc}",
            }

    def _front_message_send_fn(self, _comm: Any = None,
                               **kwargs: Any) -> Dict[str, Any]:
        """`MessageSendExecutor` 的注入 fn。"""
        return self._send_front_message(
            to_agent=str(kwargs.get("to_agent") or ""),
            text=kwargs.get("text"),
            message_type=str(kwargs.get("message_type") or "TEXT"),
            payload=kwargs.get("payload"),
        )

    # ------------------------------------------------------------
    # Front 实时思考流（只用于展示，不改变决策语义）
    # ------------------------------------------------------------
    # ---- 流检查点持久化（Phase 3）-------------------------------
    @staticmethod
    def _front_checkpoint_id(job_id: str) -> str:
        return f"front:{str(job_id or '')}"

    @staticmethod
    def _agent_checkpoint_id(stream_id: str) -> str:
        return f"agent:{str(stream_id or '')}"

    def _save_checkpoint_safely(
        self, checkpoint_id: str, *, force: bool = True,
        min_interval: float = 0.25,
    ) -> None:
        """按节流间隔落盘检查点；结构化事件/错误/首批增量时强制 flush。"""
        key = str(checkpoint_id or "")
        if not key:
            return
        checkpoint = self.stream_checkpoints.load(key)
        if checkpoint is None:
            return
        now = time.monotonic()
        if not force:
            total_chars = (
                len(str(checkpoint.content or ""))
                + len(str(checkpoint.reasoning or "")))
            last = self._checkpoint_last_save.get(key, 0.0)
            saved_chars = self._checkpoint_saved_chars.get(key, 0)
            first_partial = total_chars > 0 and saved_chars <= 0
            flushed_enough = total_chars - saved_chars >= 256
            if (now - last < min_interval
                    and not first_partial and not flushed_enough):
                return
        try:
            self.stream_checkpoints.save(checkpoint)
        except Exception:                                     # noqa: BLE001
            return
        self._checkpoint_last_save[key] = now
        self._checkpoint_saved_chars[key] = (
            len(str(checkpoint.content or ""))
            + len(str(checkpoint.reasoning or "")))

    def _sync_checkpoint_call_id(
        self, checkpoint: Any, call_id: str,
    ) -> None:
        key = str(call_id or "").strip()
        if not key:
            return
        checkpoint.call_id = key
        ids = list(getattr(checkpoint, "call_ids", None) or [])
        if key not in ids:
            ids.append(key)
        checkpoint.call_ids = ids

    def _front_stream_start(
        self, job_id: str, *, human_text: str = "",
        conversation_id: str = "",
    ) -> None:
        checkpoint_id = self._front_checkpoint_id(job_id)
        with self._lock:
            checkpoint = self.stream_checkpoints.get_or_create(
                checkpoint_id,
                stream_id=checkpoint_id,
                agent_id=self.front_agent,
                agent_name=self._agent_name(self.front_agent),
                kind="front",
                title="Front 思考中",
                status="active",
                resumable=False,
                max_output_tokens=(
                    self._max_output_tokens_for_agent(self.front_agent)),
                metadata={
                    "human_text": str(human_text or ""),
                    "conversation_id": str(conversation_id or ""),
                    "job_id": str(job_id or ""),
                },
            )
            checkpoint.status = "active"
            checkpoint.resumable = False
            checkpoint.completed_at = ""
            checkpoint.error = ""
            checkpoint.content = ""
            checkpoint.reasoning = ""
            checkpoint.last_event_type = "stream_start"
            self._save_checkpoint_safely(checkpoint_id, force=True)
            self._front_stream = {
                "job_id": str(job_id or ""),
                "checkpoint_id": checkpoint_id,
                "status": "thinking",
                "seq": 0,
                "reasoning": "",
                "content": "",
                "reasoning_chars": 0,
                "content_chars": 0,
                "reasoning_truncated": False,
                "content_truncated": False,
                "continuation": 0,
                "continuation_tokens": 0,
                "continuation_cost_ai": 0.0,
                "total_cost_ai": 0.0,
                "truncated": False,
                "finish_reason": "",
                "overrun_reason": "",
                "call_id": "",
                "call_ids": [],
                "retry_attempt": 0,
                "retry_max_attempts": 0,
                "last_error": "",
                "updated_at": _now(),
            }

    def _front_stream_stop(
        self, job_id: str = "", *, completed: bool = True,
        error: str = "",
    ) -> None:
        checkpoint_id = ""
        with self._lock:
            current = self._front_stream
            if current is None:
                return
            if job_id and str(current.get("job_id") or "") != str(job_id):
                return
            checkpoint_id = str(current.get("checkpoint_id") or "")
            self._front_stream = None
        if not checkpoint_id:
            return
        checkpoint = self.stream_checkpoints.load(checkpoint_id)
        if checkpoint is None:
            return
        if completed:
            checkpoint.status = "completed"
            checkpoint.resumable = False
            checkpoint.completed_at = _now()
            if error:
                checkpoint.error = str(error)
        else:
            checkpoint.status = "interrupted"
            checkpoint.resumable = bool(
                str(checkpoint.content or "").strip()
                or str(checkpoint.reasoning or "").strip()
                or int(checkpoint.continuation or 0) > 0)
            checkpoint.error = str(error or checkpoint.error or "")
        checkpoint.last_event_type = (
            "stream_end" if completed else "stream_interrupted")
        self._save_checkpoint_safely(checkpoint_id, force=True)

    def _front_stream_delta(self, delta: Any) -> None:
        if not isinstance(delta, Mapping):
            return
        kind = str(delta.get("type") or "")
        checkpoint_id = ""
        call_id = str(delta.get("call_id") or "").strip()
        with self._lock:
            stream = self._front_stream
            if not isinstance(stream, dict):
                return
            checkpoint_id = str(stream.get("checkpoint_id") or "")
            checkpoint = (
                self.stream_checkpoints.load(checkpoint_id)
                if checkpoint_id else None)
            changed = False
            if kind == "reset":
                stream["reasoning"] = ""
                stream["content"] = ""
                stream["reasoning_chars"] = 0
                stream["content_chars"] = 0
                stream["reasoning_truncated"] = False
                stream["content_truncated"] = False
                stream["continuation"] = 0
                stream["continuation_tokens"] = 0
                stream["continuation_cost_ai"] = 0.0
                stream["total_cost_ai"] = 0.0
                stream["truncated"] = False
                stream["finish_reason"] = ""
                stream["overrun_reason"] = ""
                stream["retry_attempt"] = 0
                stream["retry_max_attempts"] = 0
                stream["last_error"] = ""
                stream["status"] = "thinking"
                if checkpoint is not None:
                    checkpoint.reasoning = ""
                    checkpoint.content = ""
                    checkpoint.continuation = 0
                    checkpoint.continuation_tokens = 0
                    checkpoint.continuation_cost_ai = 0.0
                    checkpoint.total_cost_ai = 0.0
                    checkpoint.truncated = False
                    checkpoint.finish_reason = ""
                    checkpoint.overrun_reason = ""
                    checkpoint.error = ""
                    checkpoint.status = "active"
                    checkpoint.resumable = False
                    if delta.get("prompt"):
                        checkpoint.prompt = str(delta.get("prompt") or "")
                    for field_name in (
                        "max_continuations", "max_continuation_tokens",
                        "max_continuation_cost_ai",
                    ):
                        if field_name in delta:
                            setattr(
                                checkpoint, field_name,
                                delta.get(field_name) or 0)
                changed = True
            elif kind == "continuation":
                try:
                    count = int(delta.get("count") or 0)
                except (TypeError, ValueError):
                    count = 0
                stream["continuation"] = max(
                    int(stream.get("continuation") or 0), count)
                stream["status"] = "continuing"
                for field_name in (
                    "continuation_tokens", "continuation_cost_ai",
                    "max_continuations", "max_continuation_tokens",
                    "max_continuation_cost_ai",
                ):
                    if field_name in delta:
                        key = (
                            "continuation"
                            if field_name == "continuation"
                            else field_name)
                        stream[key] = delta.get(field_name) or (
                            0.0 if "cost" in field_name else 0)
                if checkpoint is not None:
                    checkpoint.continuation = max(
                        int(checkpoint.continuation or 0), count)
                    for field_name in (
                        "continuation_tokens", "continuation_cost_ai",
                        "max_continuations", "max_continuation_tokens",
                        "max_continuation_cost_ai",
                    ):
                        if field_name in delta:
                            setattr(
                                checkpoint, field_name,
                                delta.get(field_name) or 0)
                changed = True
            elif kind == "resume_seed":
                seed_content = str(delta.get("content") or "")
                seed_reasoning = str(delta.get("reasoning") or "")
                stream["content"] = seed_content[-FRONT_STREAM_TEXT_LIMIT:]
                stream["reasoning"] = (
                    seed_reasoning[-FRONT_STREAM_TEXT_LIMIT:])
                stream["content_chars"] = len(seed_content)
                stream["reasoning_chars"] = len(seed_reasoning)
                stream["content_truncated"] = (
                    len(seed_content) > FRONT_STREAM_TEXT_LIMIT)
                stream["reasoning_truncated"] = (
                    len(seed_reasoning) > FRONT_STREAM_TEXT_LIMIT)
                stream["continuation"] = int(
                    delta.get("continuation") or 0)
                stream["continuation_tokens"] = int(
                    delta.get("continuation_tokens") or 0)
                stream["continuation_cost_ai"] = float(
                    delta.get("continuation_cost_ai") or 0.0)
                stream["total_cost_ai"] = float(
                    delta.get("total_cost_ai") or 0.0)
                stream["status"] = "continuing"
                if checkpoint is not None:
                    checkpoint.content = seed_content
                    checkpoint.reasoning = seed_reasoning
                    checkpoint.prompt = str(
                        delta.get("prompt")
                        or checkpoint.prompt or "")
                    checkpoint.continuation = int(
                        delta.get("continuation") or 0)
                    checkpoint.continuation_tokens = int(
                        delta.get("continuation_tokens") or 0)
                    checkpoint.continuation_cost_ai = float(
                        delta.get("continuation_cost_ai") or 0.0)
                    checkpoint.total_cost_ai = float(
                        delta.get("total_cost_ai") or 0.0)
                    for field_name in (
                        "max_continuations", "max_continuation_tokens",
                        "max_continuation_cost_ai",
                    ):
                        if field_name in delta:
                            setattr(
                                checkpoint, field_name,
                                delta.get(field_name) or 0)
                    checkpoint.status = "active"
                    checkpoint.resumable = bool(
                        seed_content.strip() or seed_reasoning.strip())
                changed = True
            elif kind == "continuation_result":
                stream["continuation"] = int(
                    delta.get("continuation") or 0)
                stream["continuation_tokens"] = int(
                    delta.get("continuation_tokens") or 0)
                stream["continuation_cost_ai"] = float(
                    delta.get("continuation_cost_ai") or 0.0)
                stream["total_cost_ai"] = float(
                    delta.get("total_cost_ai") or 0.0)
                stream["truncated"] = bool(delta.get("truncated"))
                stream["finish_reason"] = str(
                    delta.get("finish_reason") or "")
                stream["status"] = "continuing"
                if checkpoint is not None:
                    checkpoint.continuation = stream["continuation"]
                    checkpoint.continuation_tokens = stream[
                        "continuation_tokens"]
                    checkpoint.continuation_cost_ai = stream[
                        "continuation_cost_ai"]
                    checkpoint.total_cost_ai = stream["total_cost_ai"]
                    checkpoint.truncated = stream["truncated"]
                    checkpoint.finish_reason = stream["finish_reason"]
                    for field_name in (
                        "max_continuations", "max_continuation_tokens",
                        "max_continuation_cost_ai",
                    ):
                        if field_name in delta:
                            setattr(
                                checkpoint, field_name,
                                delta.get(field_name) or 0)
                changed = True
            elif kind == "generation_result":
                stream["truncated"] = bool(delta.get("truncated"))
                stream["finish_reason"] = str(
                    delta.get("finish_reason") or "")
                stream["overrun_reason"] = str(
                    delta.get("overrun_reason") or "")
                stream["continuation"] = int(
                    delta.get("continuation") or 0)
                stream["continuation_tokens"] = int(
                    delta.get("continuation_tokens") or 0)
                stream["continuation_cost_ai"] = float(
                    delta.get("continuation_cost_ai") or 0.0)
                stream["total_cost_ai"] = float(
                    delta.get("total_cost_ai") or 0.0)
                if checkpoint is not None:
                    checkpoint.truncated = stream["truncated"]
                    checkpoint.finish_reason = stream["finish_reason"]
                    checkpoint.overrun_reason = stream["overrun_reason"]
                    checkpoint.continuation = stream["continuation"]
                    checkpoint.continuation_tokens = stream[
                        "continuation_tokens"]
                    checkpoint.continuation_cost_ai = stream[
                        "continuation_cost_ai"]
                    checkpoint.total_cost_ai = stream["total_cost_ai"]
                    for field_name in (
                        "max_continuations", "max_continuation_tokens",
                        "max_continuation_cost_ai",
                    ):
                        if field_name in delta:
                            setattr(
                                checkpoint, field_name,
                                delta.get(field_name) or 0)
                    checkpoint.resumable = bool(
                        str(checkpoint.content or "").strip())
                changed = True
            elif kind == "checkpoint_flush":
                changed = True
            elif kind == "retry":
                stream["status"] = "retrying"
                stream["retry_attempt"] = int(
                    delta.get("attempt") or 0)
                stream["retry_max_attempts"] = int(
                    delta.get("max_attempts") or 0)
                stream["last_error"] = str(
                    delta.get("error") or "")[:500]
                if checkpoint is not None:
                    checkpoint.error = stream["last_error"]
                changed = True
            elif kind in ("reasoning_delta", "content_delta"):
                text = delta.get("text")
                if not isinstance(text, str) or not text:
                    return
                key = (
                    "reasoning" if kind == "reasoning_delta"
                    else "content")
                self._stream_store_text(
                    stream, key, text, FRONT_STREAM_TEXT_LIMIT)
                if checkpoint is not None:
                    # 检查点保存完整增量，不受 UI 展示上限限制。
                    setattr(
                        checkpoint, key,
                        str(getattr(checkpoint, key) or "") + text)
                changed = True
            if kind in (
                "generation_result", "continuation_result",
            ):
                # 这些字段也可能直接来自事件，统一按 stream 回写。
                if checkpoint is not None:
                    checkpoint.continuation = int(
                        stream.get("continuation") or 0)
                    checkpoint.continuation_tokens = int(
                        stream.get("continuation_tokens") or 0)
                    checkpoint.continuation_cost_ai = float(
                        stream.get("continuation_cost_ai") or 0.0)
                    checkpoint.total_cost_ai = float(
                        stream.get("total_cost_ai") or 0.0)
                    checkpoint.truncated = bool(
                        stream.get("truncated"))
                    checkpoint.finish_reason = str(
                        stream.get("finish_reason") or "")
                    checkpoint.overrun_reason = str(
                        stream.get("overrun_reason") or "")
            if checkpoint is not None and call_id:
                self._sync_checkpoint_call_id(checkpoint, call_id)
                if call_id not in stream["call_ids"]:
                    stream["call_ids"].append(call_id)
                stream["call_id"] = call_id
            if changed:
                stream["seq"] = int(stream.get("seq") or 0) + 1
                stream["updated_at"] = _now()
                if checkpoint is not None:
                    checkpoint.seq = int(stream.get("seq") or 0)
                    checkpoint.last_event_type = kind
        if checkpoint_id:
            self._save_checkpoint_safely(
                checkpoint_id,
                force=kind not in ("reasoning_delta", "content_delta"))

    def front_stream_snapshot(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            stream = self._front_stream
            if not isinstance(stream, dict):
                return None
            return {
                "job_id": str(stream.get("job_id") or ""),
                "status": str(stream.get("status") or "thinking"),
                "seq": int(stream.get("seq") or 0),
                "reasoning": str(stream.get("reasoning") or ""),
                "content": str(stream.get("content") or ""),
                "reasoning_chars": int(
                    stream.get("reasoning_chars") or 0),
                "content_chars": int(stream.get("content_chars") or 0),
                "reasoning_truncated": bool(
                    stream.get("reasoning_truncated")),
                "content_truncated": bool(
                    stream.get("content_truncated")),
                "continuation": int(stream.get("continuation") or 0),
                "continuation_tokens": int(
                    stream.get("continuation_tokens") or 0),
                "continuation_cost_ai": float(
                    stream.get("continuation_cost_ai") or 0.0),
                "total_cost_ai": float(
                    stream.get("total_cost_ai") or 0.0),
                "truncated": bool(stream.get("truncated")),
                "finish_reason": str(stream.get("finish_reason") or ""),
                "overrun_reason": str(
                    stream.get("overrun_reason") or ""),
                "call_id": str(stream.get("call_id") or ""),
                "checkpoint_id": str(stream.get("checkpoint_id") or ""),
                "retry_attempt": int(stream.get("retry_attempt") or 0),
                "retry_max_attempts": int(
                    stream.get("retry_max_attempts") or 0),
                "last_error": str(stream.get("last_error") or ""),
                "active": True,
                "updated_at": str(stream.get("updated_at") or ""),
            }

    # ------------------------------------------------------------
    # 其他 Agent 的实时流（Work / Life / Pi；只用于展示）
    # ------------------------------------------------------------
    @staticmethod
    def _stream_store_text(
        stream: Dict[str, Any], key: str, text: str, limit: int,
    ) -> None:
        """追加实时显示文本；超过上限时保留最新尾部窗口并持续更新。"""
        if limit <= 0 or not text:
            return
        chars_key = f"{key}_chars"
        stream[chars_key] = int(stream.get(chars_key) or 0) + len(text)
        current = str(stream.get(key) or "")
        combined = current + text
        flag = f"{key}_truncated"
        if len(combined) > limit:
            stream[key] = combined[-limit:]
            stream[flag] = True
        else:
            stream[key] = combined

    def _apply_agent_stream_delta(
        self, stream: Dict[str, Any], delta: Mapping[str, Any],
    ) -> bool:
        kind = str(delta.get("type") or "")
        call_id = str(delta.get("call_id") or "").strip()
        if call_id:
            stream["call_id"] = call_id
            ids = stream.get("call_ids")
            if not isinstance(ids, list):
                ids = []
                stream["call_ids"] = ids
            if call_id not in ids:
                ids.append(call_id)
        if kind == "reset":
            stream["reasoning"] = ""
            stream["content"] = ""
            stream["checkpoint_reasoning"] = ""
            stream["checkpoint_content"] = ""
            stream["reasoning_chars"] = 0
            stream["content_chars"] = 0
            stream["reasoning_truncated"] = False
            stream["content_truncated"] = False
            stream["continuation"] = 0
            stream["continuation_tokens"] = 0
            stream["continuation_cost_ai"] = 0.0
            stream["total_cost_ai"] = 0.0
            stream["truncated"] = False
            stream["finish_reason"] = ""
            stream["overrun_reason"] = ""
            stream["tool_calls"] = []
            stream["status"] = "thinking"
            return True
        if kind == "resume_seed":
            seed_content = str(delta.get("content") or "")
            seed_reasoning = str(delta.get("reasoning") or "")
            stream["content"] = seed_content[-FRONT_STREAM_TEXT_LIMIT:]
            stream["reasoning"] = seed_reasoning[-FRONT_STREAM_TEXT_LIMIT:]
            stream["content_chars"] = len(seed_content)
            stream["reasoning_chars"] = len(seed_reasoning)
            stream["checkpoint_content"] = seed_content
            stream["checkpoint_reasoning"] = seed_reasoning
            stream["content_truncated"] = (
                len(seed_content) > FRONT_STREAM_TEXT_LIMIT)
            stream["reasoning_truncated"] = (
                len(seed_reasoning) > FRONT_STREAM_TEXT_LIMIT)
            stream["continuation"] = int(
                delta.get("continuation") or 0)
            stream["continuation_tokens"] = int(
                delta.get("continuation_tokens") or 0)
            stream["continuation_cost_ai"] = float(
                delta.get("continuation_cost_ai") or 0.0)
            stream["total_cost_ai"] = float(
                delta.get("total_cost_ai") or 0.0)
            stream["status"] = "continuing"
            return True
        if kind == "continuation":
            try:
                count = int(delta.get("count") or 0)
            except (TypeError, ValueError):
                count = 0
            stream["continuation"] = max(
                int(stream.get("continuation") or 0), count)
            for field_name in (
                "continuation_tokens", "continuation_cost_ai",
                "max_continuations", "max_continuation_tokens",
                "max_continuation_cost_ai", "max_output_tokens",
            ):
                if field_name in delta:
                    stream[field_name] = delta.get(field_name) or (
                        0.0 if "cost" in field_name else 0)
            stream["status"] = "continuing"
            return True
        if kind in ("reasoning_delta", "content_delta"):
            text = delta.get("text")
            if not isinstance(text, str) or not text:
                return False
            key = (
                "reasoning" if kind == "reasoning_delta" else "content")
            self._stream_store_text(
                stream, key, text, FRONT_STREAM_TEXT_LIMIT)
            full_key = f"checkpoint_{key}"
            stream[full_key] = str(stream.get(full_key) or "") + text
            return True
        if kind in ("continuation_result", "generation_result"):
            for field_name in (
                "continuation", "continuation_tokens",
                "continuation_cost_ai", "total_cost_ai",
                "max_continuations", "max_continuation_tokens",
                "max_continuation_cost_ai", "max_output_tokens",
            ):
                if field_name in delta:
                    value = delta.get(field_name) or 0
                    stream[field_name] = value
            if "truncated" in delta:
                stream["truncated"] = bool(delta.get("truncated"))
            if "finish_reason" in delta:
                stream["finish_reason"] = str(
                    delta.get("finish_reason") or "")
            if "overrun_reason" in delta:
                stream["overrun_reason"] = str(
                    delta.get("overrun_reason") or "")
            if kind == "continuation_result":
                stream["status"] = "continuing"
            return True
        if kind == "truncated":
            try:
                attempt = int(delta.get("attempt") or 0)
            except (TypeError, ValueError):
                attempt = 0
            stream["continuation"] = max(
                int(stream.get("continuation") or 0), attempt)
            if "continuation_tokens" in delta:
                stream["continuation_tokens"] = int(
                    delta.get("continuation_tokens") or 0)
            if "continuation_cost_ai" in delta:
                stream["continuation_cost_ai"] = float(
                    delta.get("continuation_cost_ai") or 0.0)
            if "continuation_budget" in delta:
                stream["max_continuation_tokens"] = int(
                    delta.get("continuation_budget") or 0)
            for field_name in (
                "max_continuations", "max_continuation_cost_ai",
                "max_output_tokens",
            ):
                if field_name in delta:
                    value = delta.get(field_name) or 0
                    stream[field_name] = value
            stream["overrun_reason"] = str(
                delta.get("overrun_reason") or "")
            stream["truncated"] = True
            stream["finish_reason"] = str(
                delta.get("finish_reason") or "")
            stream["status"] = "continuing"
            return True
        if kind == "stream_interrupted":
            stream["status"] = "continuing"
            return True
        if kind == "checkpoint_flush":
            return True
        if kind == "status":
            status = str(delta.get("status") or "")
            if not status:
                return False
            stream["status"] = status
            return True
        if kind in ("tool_call_delta", "tool_start", "tool_done"):
            entries = stream.get("tool_calls")
            if not isinstance(entries, list):
                entries = []
                stream["tool_calls"] = entries
            call_id = str(delta.get("id") or "")
            name = str(delta.get("name") or "")
            try:
                index = int(delta.get("index") or 0)
            except (TypeError, ValueError):
                index = 0
            entry = None
            if call_id:
                for item in entries:
                    if isinstance(item, dict) and item.get("id") == call_id:
                        entry = item
                        break
            if entry is None and kind == "tool_call_delta":
                for item in entries:
                    if isinstance(item, dict) and item.get("index") == index:
                        entry = item
                        break
            if entry is None and name and kind in ("tool_start", "tool_done"):
                for item in entries:
                    if isinstance(item, dict) and item.get("name") == name:
                        entry = item
                        break
            if entry is None:
                entry = {
                    "index": index,
                    "id": call_id,
                    "name": name,
                    "arguments": "",
                    "status": "streaming",
                    "ok": None,
                    "error": "",
                }
                entries.append(entry)
                if len(entries) > 20:
                    del entries[:-20]
            if call_id and not entry.get("id"):
                entry["id"] = call_id
            if name and not entry.get("name"):
                entry["name"] = name
            if kind == "tool_call_delta":
                arguments = delta.get("arguments")
                if isinstance(arguments, str) and arguments:
                    current = str(entry.get("arguments") or "")
                    remaining = 4000 - len(current)
                    if remaining > 0:
                        entry["arguments"] = current + arguments[:remaining]
                entry["status"] = "streaming"
                return True
            if kind == "tool_start":
                arguments = delta.get("arguments")
                if isinstance(arguments, str) and arguments:
                    if not entry.get("arguments"):
                        entry["arguments"] = arguments[:4000]
                entry["status"] = "running"
                stream["status"] = "tool"
                return True
            ok = bool(delta.get("ok", True))
            entry["status"] = "done" if ok else "error"
            entry["ok"] = ok
            error = delta.get("error")
            if error:
                entry["error"] = str(error)[:500]
            stream["status"] = "thinking"
            return True
        return False

    def _agent_stream_callback(
        self, stream_id: str, *,
        agent_id: str = "",
        task_id: str = "",
        kind: str = "work",
        title: str = "",
    ) -> Callable[[Dict[str, Any]], None]:
        key = str(stream_id or "").strip()
        aid = str(agent_id or "").strip()
        tid = str(task_id or "").strip()
        stream_kind = str(kind or "work")

        checkpoint_id = self._agent_checkpoint_id(key)

        def callback(delta: Any) -> None:
            if not isinstance(delta, Mapping):
                return
            kind = str(delta.get("type") or "")
            if kind == "stream_end":
                self._agent_stream_stop(key)
                return
            with self._lock:
                stream = self._agent_streams.get(key)
                if stream is None:
                    stream = {
                        "stream_id": key,
                        "checkpoint_id": checkpoint_id,
                        "agent_id": aid,
                        "agent_name": (
                            self._agent_name(aid) if aid else ""),
                        "task_id": tid,
                        "kind": stream_kind,
                        "title": str(title or ""),
                        "status": "thinking",
                        "seq": 0,
                        "reasoning": "",
                        "content": "",
                        "reasoning_chars": 0,
                        "content_chars": 0,
                        "checkpoint_reasoning": "",
                        "checkpoint_content": "",
                        "reasoning_truncated": False,
                        "content_truncated": False,
                        "continuation": 0,
                        "continuation_tokens": 0,
                        "continuation_cost_ai": 0.0,
                        "total_cost_ai": 0.0,
                        "max_continuations": 0,
                        "max_continuation_tokens": 0,
                        "max_continuation_cost_ai": 0.0,
                        "max_output_tokens": 0,
                        "truncated": False,
                        "finish_reason": "",
                        "overrun_reason": "",
                        "call_id": "",
                        "call_ids": [],
                        "tool_calls": [],
                        "updated_at": _now(),
                    }
                    self._agent_streams[key] = stream
                if self._apply_agent_stream_delta(stream, delta):
                    stream["seq"] = int(stream.get("seq") or 0) + 1
                    stream["updated_at"] = _now()
                    checkpoint = self.stream_checkpoints.get_or_create(
                        checkpoint_id,
                        stream_id=key,
                        agent_id=aid,
                        agent_name=str(stream.get("agent_name") or ""),
                        task_id=tid,
                        kind=str(stream.get("kind") or "work"),
                        title=str(stream.get("title") or ""),
                    )
                    checkpoint.agent_name = str(
                        stream.get("agent_name") or "")
                    checkpoint.status = "active"
                    checkpoint.reasoning = str(
                        stream.get("checkpoint_reasoning") or "")
                    checkpoint.content = str(
                        stream.get("checkpoint_content") or "")
                    checkpoint.tool_calls = [
                        dict(item)
                        for item in (stream.get("tool_calls") or [])
                        if isinstance(item, Mapping)
                    ]
                    checkpoint.continuation = int(
                        stream.get("continuation") or 0)
                    checkpoint.continuation_tokens = int(
                        stream.get("continuation_tokens") or 0)
                    checkpoint.continuation_cost_ai = float(
                        stream.get("continuation_cost_ai") or 0.0)
                    checkpoint.total_cost_ai = float(
                        stream.get("total_cost_ai") or 0.0)
                    checkpoint.max_continuations = int(
                        stream.get("max_continuations") or 0)
                    checkpoint.max_continuation_tokens = int(
                        stream.get("max_continuation_tokens") or 0)
                    checkpoint.max_continuation_cost_ai = float(
                        stream.get("max_continuation_cost_ai") or 0.0)
                    if stream.get("max_output_tokens"):
                        checkpoint.max_output_tokens = int(
                            stream.get("max_output_tokens") or 0)
                    checkpoint.truncated = bool(
                        stream.get("truncated"))
                    checkpoint.finish_reason = str(
                        stream.get("finish_reason") or "")
                    checkpoint.overrun_reason = str(
                        stream.get("overrun_reason") or "")
                    call_id = str(stream.get("call_id") or "").strip()
                    if call_id:
                        self._sync_checkpoint_call_id(
                            checkpoint, call_id)
                    checkpoint.seq = int(stream.get("seq") or 0)
                    checkpoint.last_event_type = kind
                    checkpoint.resumable = bool(
                        checkpoint.content.strip()
                        or checkpoint.reasoning.strip()
                        or checkpoint.continuation > 0)
                    self._save_checkpoint_safely(
                        checkpoint_id,
                        force=kind not in (
                            "reasoning_delta", "content_delta",
                            "tool_call_delta"))

        return callback

    def _task_stream_callback(
        self, task_id: str, agent_id: str,
    ) -> Callable[[Dict[str, Any]], None]:
        return self._agent_stream_callback(
            f"task:{str(task_id or '')}",
            agent_id=agent_id,
            task_id=task_id,
            kind="work",
            title="Work 执行中",
        )

    def _agent_stream_stop(self, stream_id: str) -> None:
        key = str(stream_id or "")
        with self._lock:
            stream = self._agent_streams.pop(key, None)
            checkpoint_id = self._agent_checkpoint_id(key)
        checkpoint = self.stream_checkpoints.load(checkpoint_id)
        if checkpoint is not None:
            checkpoint.status = "completed"
            checkpoint.resumable = False
            checkpoint.completed_at = _now()
            checkpoint.last_event_type = "stream_end"
            self._save_checkpoint_safely(checkpoint_id, force=True)
        _ = stream

    def agent_streams_snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            items: List[Dict[str, Any]] = []
            for stream in self._agent_streams.values():
                tools = []
                for item in (stream.get("tool_calls") or []):
                    if isinstance(item, Mapping):
                        tools.append(dict(item))
                items.append({
                    "stream_id": str(stream.get("stream_id") or ""),
                    "agent_id": str(stream.get("agent_id") or ""),
                    "agent_name": str(stream.get("agent_name") or ""),
                    "task_id": str(stream.get("task_id") or ""),
                    "kind": str(stream.get("kind") or "work"),
                    "title": str(stream.get("title") or ""),
                    "status": str(stream.get("status") or "thinking"),
                    "seq": int(stream.get("seq") or 0),
                    "reasoning": str(stream.get("reasoning") or ""),
                    "content": str(stream.get("content") or ""),
                    "reasoning_chars": int(
                        stream.get("reasoning_chars") or 0),
                    "content_chars": int(
                        stream.get("content_chars") or 0),
                    "reasoning_truncated": bool(
                        stream.get("reasoning_truncated")),
                    "content_truncated": bool(
                        stream.get("content_truncated")),
                    "continuation": int(stream.get("continuation") or 0),
                    "continuation_tokens": int(
                        stream.get("continuation_tokens") or 0),
                    "continuation_cost_ai": float(
                        stream.get("continuation_cost_ai") or 0.0),
                    "total_cost_ai": float(
                        stream.get("total_cost_ai") or 0.0),
                    "truncated": bool(stream.get("truncated")),
                    "finish_reason": str(
                        stream.get("finish_reason") or ""),
                    "overrun_reason": str(
                        stream.get("overrun_reason") or ""),
                    "call_id": str(stream.get("call_id") or ""),
                    "checkpoint_id": str(
                        stream.get("checkpoint_id") or ""),
                    "tool_calls": tools,
                    "updated_at": str(stream.get("updated_at") or ""),
                })
        items.sort(key=lambda item: (
            item.get("updated_at") or "", item.get("stream_id") or ""))
        return items

    def agent_streams_for_task(self, task_id: str) -> List[Dict[str, Any]]:
        key = str(task_id or "")
        return [
            item for item in self.agent_streams_snapshot()
            if item.get("task_id") == key
        ]

    # ------------------------------------------------------------
    # 持久化流检查点（按 call_id / checkpoint_id 查询）
    # ------------------------------------------------------------
    def stream_checkpoint_for_call(
        self, call_id: str,
    ) -> Optional[Dict[str, Any]]:
        item = self.stream_checkpoints.find_by_call_id(
            str(call_id or ""))
        return item.public_dict() if item is not None else None

    def stream_checkpoints_snapshot(
        self, *, limit: int = 20, clip: int = 0,
        status: Optional[str] = None,
        resumable: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        try:
            items = self.stream_checkpoints.list_checkpoints(
                status=status, resumable=resumable)
        except Exception:                                     # noqa: BLE001
            return []
        items = sorted(
            items,
            key=lambda item: (item.updated_at, item.checkpoint_id),
            reverse=True)
        max_items = max(0, int(limit or 0))
        if max_items:
            items = items[:max_items]
        result: List[Dict[str, Any]] = []
        for item in items:
            data = item.public_dict()
            if clip and int(clip) > 0:
                for key in ("content", "reasoning"):
                    value = str(data.get(key) or "")
                    if len(value) > int(clip):
                        data[key] = value[:int(clip)] + "…"
                        data[f"{key}_chars"] = len(value)
            result.append(data)
        return result

    def resumable_stream_checkpoints(self) -> List[Dict[str, Any]]:
        return self.stream_checkpoints_snapshot(
            limit=50, clip=0, resumable=True)

    def cleanup_stream_checkpoints(self, *, keep_completed: int = 200) -> int:
        return self.stream_checkpoints.prune(keep_completed=keep_completed)

    def _max_output_tokens_for_agent(self, agent_id: str) -> int:
        """当前 Agent 模型 profile 的单次有效输出上限。"""
        agent = self._agent(str(agent_id or ""))
        settings = getattr(getattr(agent, "brain", None), "settings", None)
        floor = int(getattr(
            OpenAICompatibleProvider, "MIN_COGNITIVE_BUDGET", 256))
        for attr in ("max_output_tokens", "max_tokens"):
            try:
                value = int(getattr(settings, attr, None) or 0)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                # Provider 会把低于结构下限的请求抬到 MIN。
                return max(value, floor)
        return 0

    def _continuation_token_budget(self, agent_id: str) -> int:
        max_output = self._max_output_tokens_for_agent(agent_id)
        return max_output * 2 if max_output > 0 else 0

    def _consumable_front_checkpoint(
        self, job: Any,
    ) -> Optional[Dict[str, Any]]:
        """找到进程重启前遗留、且与当前输入匹配的可续写 Front 检查点。"""
        human_text = str(getattr(job, "human_text", "") or "").strip()
        if not human_text:
            return None
        try:
            items = self.stream_checkpoints.list_checkpoints(
                status="interrupted", resumable=True)
        except Exception:                                     # noqa: BLE001
            return None
        for item in reversed(items):
            if item.kind != "front":
                continue
            metadata = item.metadata if isinstance(item.metadata, Mapping) else {}
            if str(metadata.get("human_text") or "").strip() != human_text:
                continue
            data = item.to_dict()
            # 立即标记已消费，避免后续同文本提交无限重放旧检查点。
            item.status = "resumed"
            item.resumable = False
            item.metadata = {
                **dict(metadata),
                "resumed_by_job": str(getattr(job, "job_id", "") or ""),
            }
            self._save_checkpoint_safely(item.checkpoint_id, force=True)
            return data
        return None

    def _front_runtime(
        self, project_root: str = "",
        checkpoint_id: str = "",
        resume_checkpoint: Optional[Mapping[str, Any]] = None,
    ) -> Optional[FrontAgentRuntime]:
        agent = self._agent(self.front_agent)
        if agent is None or not getattr(agent, "has_brain", False):
            return None

        discussion_callbacks: Dict[str, Any] = {}
        if self.discussion_service is not None:
            discussion_callbacks = {
                "discussion_list_fn": self._discussion_tool_list,
                "discussion_read_fn": self._discussion_tool_read,
                "discussion_create_fn": self._discussion_tool_create,
                "discussion_post_fn": self._front_discussion_post,
            }
        life_log_callbacks: Dict[str, Any] = {}
        if self.alarm_service is not None:
            life_log_callbacks = {
                "life_log_list_fn": self._front_life_log_list,
                "life_log_read_fn": self._front_life_log_read,
            }
        dispatcher = build_front_dispatcher(
            workspace_of=self._workspace_of_agent,
            drafts=self._front_drafts(),
            artifact_read_fn=self._front_artifact_read,
            message_send_fn=self._front_message_send_fn,
            agent_busy_fn=self._agent_busy,
            front_agent=self.front_agent,
            web_search_fn=lambda query, **kwargs: self.web_search(
                self.front_agent, query, **kwargs),
            web_fetch_fn=lambda url: self.web_fetch(
                self.front_agent, url),
            project_root=project_root,
            alarm_service=self.alarm_service,
            delegated_alarm_allowed_fn=self._delegated_alarm_allowed,
            short_term_memory=getattr(
                self.rt, "private_short_term_memory", None),
            long_term_memory=getattr(
                self.rt, "private_long_term_memory", None),
            **discussion_callbacks,
            **life_log_callbacks,
        )
        system_prompt = FRONT_SYSTEM_PROMPT
        if "short_term_memory_add" in dispatcher.action_types:
            system_prompt += (
                " 当用户要求你记住偏好、约定或结论时，"
                "必须先调用 short_term_memory_add 写入记忆，再回复；"
                "只回复「记住了」不算记住。")

        def _front_think(prompt: str) -> str:
            # 🔒 Front 不注入 Agent 的身份 / 经济 / Constitution，
            #    也不看自我模型。它的判断材料已经在 prompt 里。
            return agent.think(
                prompt,
                cognitive=False,
                system=system_prompt,
                call_purpose="front",
                on_stream_delta=self._front_stream_delta,
            )

        def _front_think_messages(
            messages: List[Dict[str, Any]],
        ) -> str:
            # 截断续写：把原始 user 消息、已输出的 assistant 半截内容、
            # 续写指令作为多轮消息回喂给模型。
            return agent.think(
                messages,
                cognitive=False,
                system=system_prompt,
                call_purpose="front",
                on_stream_delta=self._front_stream_delta,
            )

        def _front_image_think(
            prompt: str, images: List[Dict[str, Any]],
        ) -> str:
            messages = [{
                "role": "user",
                "content": [
                    {"type": "text", "text": str(prompt or "")},
                    *list(images or []),
                ],
            }]
            return agent.think(
                messages,
                cognitive=False,
                system=system_prompt,
                call_purpose="front",
                on_stream_delta=self._front_stream_delta,
            )

        def _front_read_image(path: str) -> Dict[str, Any]:
            if not str(project_root or "").strip():
                return {"ok": False, "code": "no_workdir",
                        "message": "当前没有工作目录"}
            if not self._agent_supports_image_input(self.front_agent):
                return {
                    "ok": False, "code": "model_no_image_input",
                    "message": "当前 Front 模型未开启图片输入（supports_image_input=false）",
                }
            return read_image_data_url(project_root, path)

        def _execute(actions: List[Dict[str, Any]]) -> str:
            return execute_front_actions(
                dispatcher, actions, agent_id=self.front_agent)

        continuation_kwargs: Dict[str, Any] = {}
        continuation_budget = self._continuation_token_budget(
            self.front_agent)
        if continuation_budget > 0:
            continuation_kwargs["max_continuation_tokens"] = (
                continuation_budget)
        return FrontAgentRuntime(
            self.front_agent, _front_think,
            agent_name=self._agent_name(self.front_agent),
            inspect_fn=self._front_inspect_facts,
            roles=self.worker_roles.catalog(),
            execute_actions=_execute,
            action_types=dispatcher.action_types,
            read_image_fn=_front_read_image,
            image_think=_front_image_think,
            think_messages=_front_think_messages,
            stream_callback=self._front_stream_delta,
            last_response_fn=lambda: getattr(agent, "last_response", None),
            last_usage_fn=lambda: getattr(agent, "last_usage", None),
            checkpoint_store=self.stream_checkpoints,
            checkpoint_id=str(checkpoint_id or ""),
            resume_checkpoint=resume_checkpoint,
            think_retries=2,
            front_mode=self.front_mode,
            timezone=self.timezone,
            **continuation_kwargs)

    def _pi_enabled(self, agent_id: str) -> bool:
        return str(agent_id or "") in self.pi_work_agents

    def _agent_supports_image_input(self, agent_id: str) -> bool:
        agent = self._agent(str(agent_id or ""))
        settings = getattr(getattr(agent, "brain", None), "settings", None)
        return bool(getattr(settings, "supports_image_input", False))

    def _stop_front_inbox(self) -> None:
        consumer = self._front_inbox_consumer
        if consumer is None:
            return
        agent_id = consumer.agent_id
        consumer.stop()
        self._front_inbox_consumer = None
        recorder = self._inbox_recorder()
        if recorder is not None:
            try:
                recorder.set_inbox_enabled(agent_id, False)
            except Exception:                                 # noqa: BLE001
                logger.warning(
                    "Front inbox state 关闭失败：%s", agent_id, exc_info=True)

    def _inbox_policy_for(self, agent_id: str) -> InboxPolicy:
        """从 Agent 原始配置读取 inbox 策略；缺省永不自动回复。"""
        resolved = getattr(self.rt, "resolved_config", None)
        if resolved is None:
            return InboxPolicy()
        try:
            raw = getattr(resolved.agent(agent_id), "raw", None) or {}
        except Exception:                                     # noqa: BLE001
            return InboxPolicy()
        block = raw.get("inbox") if isinstance(raw, Mapping) else None
        if not isinstance(block, Mapping):
            return InboxPolicy()
        try:
            return InboxPolicy(
                reply_mode=str(block.get("reply_mode") or "never"),
                max_auto_replies_per_conversation=int(
                    block.get("max_auto_replies_per_conversation", 3)),
                max_cost_per_message=float(
                    block.get("max_cost_per_message", 0.0)),
            )
        except (TypeError, ValueError):
            logger.warning(
                "Agent inbox 策略不合法，回退 never：%s", agent_id,
                exc_info=True)
            return InboxPolicy()

    def _sync_inbox_services(self) -> None:
        """按当前设置同步统一 Agent Inbox（DB pending）与 Front Inbox。

        内置 / Pi 引擎共用同一套待处理信箱：不再为 Pi 启动常驻
        PiInboxBridge 搬运消息，也不再提前标记 processed。
        """
        resolved = getattr(self.rt, "resolved_config", None)
        enabled = bool(getattr(resolved, "inbox_enabled", False))
        communication = getattr(self.rt, "communication", None)

        # ---- Front Inbox（Phase 3）----
        if (not enabled or communication is None
                or self.human_gateway is None):
            self._stop_front_inbox()
        else:
            current = self._front_inbox_consumer
            if current is not None and (
                not current.running or current.agent_id != self.front_agent
            ):
                self._stop_front_inbox()
            if self._front_inbox_consumer is None:
                consumer = InboxConsumer(
                    communication,
                    agent_id=self.front_agent,
                    handler=self._on_front_inbox_message,
                    name="front-inbox",
                )
                if consumer.start():
                    self._front_inbox_consumer = consumer
                    recorder = self._inbox_recorder()
                    if recorder is not None:
                        try:
                            recorder.set_inbox_enabled(
                                self.front_agent, True)
                        except Exception:                 # noqa: BLE001
                            logger.warning(
                                "Front inbox state 开启失败：%s",
                                self.front_agent, exc_info=True)

        # ---- 统一 Agent Inbox（内置 + Pi）----
        # inbox_enabled 状态对两种引擎一致；消息只在 Life / Work
        # 真正取走时标记 processed，不再由引擎适配器提前认领。
        if communication is None:
            return
        recorder = self._inbox_recorder()
        if recorder is None:
            return
        for agent_id in sorted(self._agent_ids):
            if agent_id == self.front_agent:
                continue
            desired = (
                enabled
                and agent_id not in self.disabled_agents
                and agent_id not in self.archived_agents
            )
            try:
                state = recorder.get_inbox_state(agent_id)
                if state is None or bool(state.get("enabled")) != desired:
                    recorder.set_inbox_enabled(agent_id, desired)
            except Exception:                             # noqa: BLE001
                logger.warning(
                    "Agent inbox state 更新失败：%s", agent_id,
                    exc_info=True)

        # ---- Life 层自动回复（Phase 5，默认 never）----
        if not enabled or communication is None:
            if self._life_inbox_service is not None:
                self._life_inbox_service.stop()
                self._life_inbox_service = None
            return
        auto_policies: Dict[str, InboxPolicy] = {}
        for agent_id in sorted(self._agent_ids):
            if agent_id == self.front_agent:
                continue
            if (agent_id in self.disabled_agents
                    or agent_id in self.archived_agents):
                continue
            life = self._life_policy(agent_id)
            if life.enabled and life.wake_on_message:
                # Life Wake Service 已经接管这个 Agent 的消息唤醒；
                # 不再叠加旧的 LifeInboxService，避免双重回复。
                continue
            policy = self._inbox_policy_for(agent_id)
            if policy.reply_mode == "auto":
                auto_policies[agent_id] = policy
        if auto_policies:
            if self._life_inbox_service is None:
                self._life_inbox_service = LifeInboxService(
                    self.rt, self.availability)
            self._life_inbox_service.sync(auto_policies)
        elif self._life_inbox_service is not None:
            self._life_inbox_service.stop()
            self._life_inbox_service = None

    def _agent_display_name(self, agent_id: str) -> str:
        key = str(agent_id or "").strip()
        resolved = getattr(self.rt, "resolved_config", None)
        if resolved is not None and key:
            try:
                name = str(resolved.agent(key).name or "").strip()
                if name:
                    return f"{name}（{key}）"
            except Exception:                                 # noqa: BLE001
                pass
        return key or "Agent"

    def _on_front_inbox_message(self, message: Any) -> None:
        """Front Inbox → 把 human_message 对应的 Job 交给执行器。

        Life 层 Agent 的回复（`payload.life=true`）在这里转成一条
        人类可见的 Front 中转消息；不创建 Task，也不创建新 Job。
        """
        payload = getattr(message, "payload", None) or {}
        if not isinstance(payload, dict):
            return
        kind = str(payload.get("kind") or "")
        if kind == "agent_message" and payload.get("life"):
            text = str(payload.get("text") or "").strip()
            from_agent = str(getattr(message, "from_agent", "") or "")
            if text and from_agent and from_agent != self.front_agent:
                self._message(
                    "front",
                    f"{self._agent_display_name(from_agent)} 回复：{text}",
                )
            return
        if kind != "human_message":
            return
        job_id = str(payload.get("job_id") or "").strip()
        if not job_id:
            return
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                logger.warning("Front Inbox：找不到 Job %s", job_id)
                return
            if job.status != JobStatus.RECEIVED:
                # 重复消息 / 已经派发：不重复执行。
                return
            job.status = JobStatus.QUEUED
            self._touch(job)
        try:
            self._executor.submit(self._run_job, job)
        except Exception as exc:                              # noqa: BLE001
            self._fail(
                job, f"Front Inbox 派发 Job 失败：{type(exc).__name__}: {exc}")

    def _build_discussion_service(self) -> Optional[DiscussionService]:
        economy = getattr(self.rt, "economy", None)
        db = getattr(economy, "db", None)
        if db is None:
            return None
        try:
            return DiscussionService(db)
        except Exception:                                     # noqa: BLE001
            return None

    def _discussion_eligible_agents(self) -> List[str]:
        """可被邀请 / @ 参与讨论的 Agent：排除 Front、停用、归档。"""
        return [
            aid for aid in self._agent_ids
            if aid != self.front_agent
            and aid not in self.disabled_agents
            and aid not in self.archived_agents
        ]

    def _discussion_role_catalog(self) -> List[Dict[str, Any]]:
        return [
            dict(item) for item in self.worker_roles.catalog()
            if isinstance(item, Mapping)
        ]

    def _discussion_runtime_kwargs(self, task: Any) -> Dict[str, Any]:
        """Work runtime 的讨论能力参数；讨论区由 Agent 首次发帖懒创建。"""
        thread_id = ""
        service = self.discussion_service
        if service is not None and task is not None:
            try:
                thread = service.get_thread_for_task(
                    str(getattr(task, "task_id", "") or ""))
            except Exception:                                 # noqa: BLE001
                thread = None
            if thread is not None:
                thread_id = str(thread.get("thread_id") or "")
        return {
            "discussion_service": service,
            "discussion_thread_id": thread_id,
            "discussion_agents": self._discussion_eligible_agents(),
            "discussion_roles": self._discussion_role_catalog(),
        }

    # ------------------------------------------------------------
    # 共享讨论区工具（LifeTools 与 Front 动作共用）
    # ------------------------------------------------------------
    def _discussion_thread_view(
        self, agent_id: str, thread: Mapping[str, Any],
    ) -> Dict[str, Any]:
        service = self.discussion_service
        board = board_of_thread(thread)
        member = (
            service.get_member(thread["thread_id"], agent_id)
            if service is not None else None)
        task_id = str(thread.get("task_id") or "")
        task_status = ""
        if board == "work" and task_id:
            try:
                task = self.rt.tasks.get(task_id)
            except Exception:                                 # noqa: BLE001
                task = None
            if task is not None:
                task_status = str(getattr(task, "status", "") or "")
        stats = (
            service.post_stats(thread["thread_id"])
            if service is not None else {
                "post_count": 0, "max_posts": 0,
                "posts_remaining": 0, "is_full": False,
            }
        )
        return {
            "thread_id": thread.get("thread_id"),
            "board": board,
            "scope": normalize_scope(thread.get("scope")) or "life",
            "task_id": task_id,
            "task_status": task_status,
            "title": thread.get("title"),
            "owner_agent": thread.get("owner_agent"),
            "status": thread.get("status"),
            "can_post": (
                str(thread.get("status") or "") == "open"
                and not stats["is_full"]),
            "epoch": int(thread.get("epoch") or 1),
            "updated_at": thread.get("updated_at"),
            "participant": bool(
                member and str(member.get("state") or "") == "active"),
            "latest_seq": int(stats["post_count"]),
            **stats,
        }

    def _discussion_tool_list(
        self, agent_id: str, limit: int = 20, scope: str = "all",
    ) -> Dict[str, Any]:
        service = self.discussion_service
        if service is None:
            return {"ok": False, "error": "discussion_unavailable"}
        board = str(scope or "all").strip().lower()
        if board not in ("all", "life", "work", "task", "public"):
            return {"ok": False, "error": "invalid_scope"}
        query_scope = "" if board == "all" else normalize_scope(board)
        try:
            threads = service.list_threads(
                scope=query_scope, status="",
                limit=max(1, min(int(limit or 20), 50)))
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {
            "ok": True,
            "scope": "all" if board == "all" else (
                "work" if query_scope == "task" else "life"),
            "threads": [
                self._discussion_thread_view(agent_id, item)
                for item in threads
            ],
        }

    def _discussion_tool_read(
        self, agent_id: str, thread_id: str, limit: int = 30,
    ) -> Dict[str, Any]:
        service = self.discussion_service
        if service is None:
            return {"ok": False, "error": "discussion_unavailable"}
        thread = service.get_thread(str(thread_id or ""))
        if thread is None:
            return {"ok": False, "error": "thread_not_found"}
        try:
            posts = service.list_posts(
                thread["thread_id"], after_seq=0,
                limit=max(1, min(int(limit or 30), 100)))
            rendered = service.render_thread(
                thread["thread_id"], viewer=agent_id,
                limit_posts=max(1, min(int(limit or 30), 100)))
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        member = service.get_member(thread["thread_id"], agent_id)
        stats = service.post_stats(thread["thread_id"])
        return {
            "ok": True,
            "thread": {**thread, **stats},
            **stats,
            "participant": bool(
                member and str(member.get("state") or "") == "active"),
            "members": service.list_members(thread["thread_id"]),
            "posts": posts,
            "rendered": rendered,
        }

    def _discussion_tool_create(
        self, agent_id: str, title: str,
    ) -> Dict[str, Any]:
        service = self.discussion_service
        if service is None:
            return {"ok": False, "error": "discussion_unavailable"}
        if agent_id not in self._agent_ids:
            return {"ok": False, "error": "unknown_agent"}
        try:
            thread = service.create_life_thread(agent_id, title)
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "thread": self._discussion_thread_view(agent_id, thread),
        }

    def _discussion_tool_post(
        self, agent_id: str, thread_id: str, content: str,
        mentions: List[str],
    ) -> Dict[str, Any]:
        service = self.discussion_service
        if service is None:
            return {"ok": False, "error": "discussion_unavailable"}
        if agent_id not in self._agent_ids:
            return {"ok": False, "error": "unknown_agent"}
        clean_mentions = [
            str(item) for item in (mentions or []) if str(item or "").strip()
        ]
        unknown = [
            item for item in clean_mentions if item not in self._agent_ids
        ]
        if unknown:
            return {"ok": False, "error": f"unknown_agents: {unknown}"}
        eligible = set(self._discussion_eligible_agents())
        unavailable = [
            item for item in clean_mentions
            if item in self._agent_ids and item not in eligible
        ]
        if unavailable:
            return {
                "ok": False,
                "error": f"agents_unavailable: {unavailable}",
                "message": (
                    "这些 Agent 已停用、归档或为 Front Agent，"
                    "不能被 @ 提及参与讨论。可 @ 的 Agent："
                    + ", ".join(sorted(eligible))
                ),
            }
        thread = service.get_thread(str(thread_id or ""))
        if thread is None:
            return {"ok": False, "error": "thread_not_found"}
        stats = service.post_stats(thread["thread_id"])
        if stats["is_full"]:
            return {
                "ok": False,
                "error": "thread_posts_full",
                "message": (
                    f"本主题帖子已达上限（{stats['post_count']}/"
                    f"{stats['max_posts']}），不能再回帖；"
                    "请改用 discussion_create 开新主题，或停止讨论。"),
                **stats,
            }
        try:
            post = service.post(
                thread["thread_id"], agent_id, content,
                mentions=clean_mentions)
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "post": post}

    def _front_discussion_post(
        self, agent_id: str, thread_id: str, content: str,
        mentions: List[str],
    ) -> Dict[str, Any]:
        """Front 只能在生活区发帖/回帖；工作区任务讨论对 Front 只读。"""
        service = self.discussion_service
        if service is None:
            return {"ok": False, "error": "discussion_unavailable"}
        thread = service.get_thread(str(thread_id or ""))
        if thread is None:
            return {"ok": False, "error": "thread_not_found"}
        if board_of_thread(thread) != "life":
            return {
                "ok": False,
                "error": "front_post_life_only",
                "message": (
                    "Front 只能查看工作区任务讨论，不能在生活区以外发帖或回帖。"),
            }
        return self._discussion_tool_post(
            agent_id, thread_id, content, mentions)

    # ------------------------------------------------------------
    # Front 只读生活日志工具
    # ------------------------------------------------------------
    def _front_life_log_list(
        self, *, date: str = "", agent_id: str = "all",
        trigger: str = "all",
    ) -> Dict[str, Any]:
        try:
            data = self.life_log(
                date=date, agent_id=agent_id, trigger=trigger)
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        agents_out: List[Dict[str, Any]] = []
        max_runs = 20
        for item in data.get("agents") or []:
            runs = sorted(
                list(item.get("runs") or []),
                key=lambda run: str(run.get("started_at") or ""),
                reverse=True,
            )
            compact_runs = [
                {
                    "run_id": str(run.get("run_id") or ""),
                    "started_at": str(run.get("started_at") or ""),
                    "finished_at": str(run.get("finished_at") or ""),
                    "trigger_kind": str(run.get("trigger_kind") or ""),
                    "outcome": str(run.get("outcome") or ""),
                    "action_summary": str(run.get("action_summary") or ""),
                    "summary": str(run.get("summary") or ""),
                    "errors": list(run.get("errors") or [])[:5],
                    "warnings": list(run.get("warnings") or [])[:5],
                    "tokens": int(run.get("tokens") or 0),
                    "cost_ai": float(run.get("cost_ai") or 0.0),
                }
                for run in runs[:max_runs]
            ]
            agents_out.append({
                "agent_id": str(item.get("agent_id") or ""),
                "name": str(item.get("name") or ""),
                "summary": dict(item.get("summary") or {}),
                "runs": compact_runs,
                "runs_total": len(runs),
                "truncated": len(runs) > len(compact_runs),
            })
        return {
            "ok": True,
            "date": data.get("date"),
            "timezone": data.get("timezone"),
            "agent_id": data.get("agent_id"),
            "trigger": data.get("trigger"),
            "agents": agents_out,
            "totals": dict(data.get("totals") or {}),
        }

    def _front_life_log_read(self, run_id: str) -> Dict[str, Any]:
        key = str(run_id or "").strip()
        if not key:
            return {"ok": False, "error": "missing_run_id"}
        try:
            payload = self.life_log_detail(key)
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        activity = payload.get("activity") or {}
        agent_names = {
            aid: self._agent_name(aid) for aid in self._agent_ids
        }
        run = self._life_run_summary(
            activity, agent_names=agent_names)
        trace_out: List[Dict[str, Any]] = []
        for item in (payload.get("trace") or [])[:40]:
            if not isinstance(item, Mapping):
                continue
            kind = str(item.get("kind") or "")
            entry: Dict[str, Any] = {
                "seq": int(item.get("seq") or 0),
                "kind": kind,
            }
            if kind == "llm":
                entry.update({
                    "content": clip_text(item.get("content"), 3000),
                    "reasoning": clip_text(item.get("reasoning"), 1500),
                    "tokens": int(item.get("tokens") or 0),
                    "model": str(item.get("model") or ""),
                    "provider": str(item.get("provider") or ""),
                    "parsed": bool(item.get("parsed")),
                    "error": str(item.get("error") or ""),
                })
            else:
                entry.update({
                    "type": str(item.get("type") or ""),
                    "ok": bool(item.get("ok")),
                    "error": str(item.get("error") or ""),
                })
                params = item.get("params")
                if isinstance(params, Mapping) and params:
                    entry["params"] = clip_text(
                        json.dumps(params, ensure_ascii=False, default=str),
                        1000)
            trace_out.append(entry)
        return {
            "ok": True,
            "run": run,
            "trace": trace_out,
            "trace_total": len(payload.get("trace") or []),
        }

    def _ensure_task_discussion(self, task: Any) -> Optional[Dict[str, Any]]:
        service = self.discussion_service
        if service is None:
            return None
        owner = str(
            getattr(task, "contractor", "") or getattr(task, "creator", "")
            or "").strip()
        if not owner:
            return None
        title = (str(getattr(task, "description", "") or "")
                 .strip().splitlines() or [task.task_id])[0][:80]
        try:
            return service.ensure_task_thread(task.task_id, owner, title=title)
        except Exception as exc:                              # noqa: BLE001
            logger.warning("任务讨论区创建失败：%s", exc)
            return None

    def _close_task_discussion(self, task_id: str) -> None:
        with self._lock:
            self._discussion_waiting.pop(str(task_id or ""), None)
        service = self.discussion_service
        if service is None:
            return
        try:
            service.close_task_thread(str(task_id or ""))
        except Exception:                                     # noqa: BLE001
            logger.warning("任务讨论区关闭失败：%s", task_id, exc_info=True)

    # ------------------------------------------------------------
    # 统一讨论唤醒：复用 AlarmService（不再有 discussion-wake 轮询线程）
    # ------------------------------------------------------------
    def _bind_discussion_hooks(self) -> None:
        service = self.discussion_service
        if service is None:
            return
        try:
            service.bind_wake_hooks(
                scheduler=self._schedule_discussion_wake,
                cancel_thread=self._cancel_discussion_thread_alarms,
                cancel_member=self._cancel_discussion_member_alarm,
                mention_inbox=self._send_discussion_mention_message,
            )
        except Exception:                                     # noqa: BLE001
            logger.warning("绑定讨论唤醒钩子失败", exc_info=True)

    def _cancel_discussion_thread_alarms(self, thread_id: str) -> int:
        if self.alarm_service is None:
            return 0
        return int(self.alarm_service.cancel_discussion_thread(thread_id) or 0)

    def _cancel_discussion_member_alarm(self, thread_id: str, agent_id: str) -> int:
        if self.alarm_service is None:
            return 0
        return int(
            self.alarm_service.cancel_discussion_member(thread_id, agent_id) or 0)

    def _send_discussion_mention_message(
        self, event: Mapping[str, Any],
    ) -> Dict[str, Any]:
        """讨论区 @ → 被 @ 者信箱的被动消息（wake=false，不直接唤醒）。"""
        if getattr(self.rt, "communication", None) is None:
            return {"ok": False, "error": "no_communication"}
        target = str(event.get("agent_id") or "").strip()
        author = str(event.get("author_agent") or "").strip()
        thread_id = str(event.get("thread_id") or "").strip()
        if not target or not author or not thread_id:
            return {"ok": False, "error": "missing_mention_fields"}
        title = str(event.get("title") or thread_id)
        scope = str(event.get("scope") or "life")
        area = "工作区" if scope == "task" else "生活区"
        seq = int(event.get("seq") or 0)
        content = str(event.get("content") or "").strip()
        excerpt = content if len(content) <= 400 else content[:400] + "…"
        text = (
            f"你在{area}「{title}」#{seq} 被 {author} @ 了"
            f"（thread_id: {thread_id}）：{excerpt}")
        payload: Dict[str, Any] = {
            "kind": "discussion_mention",
            "wake": False,
            "thread_id": thread_id,
            "post_id": str(event.get("post_id") or ""),
            "seq": seq,
            "scope": scope,
            "task_id": str(event.get("task_id") or ""),
            "title": title,
            "author_agent": author,
        }
        result = self._send_life_message(
            from_agent=author,
            to_agent=target,
            text=text,
            payload=payload,
            conversation_id=f"conv_discussion_{thread_id}",
        )
        if not result.get("ok"):
            logger.warning(
                "讨论区 @ 信箱消息投递失败：%s → %s: %s",
                author, target, result.get("message") or result.get("error"))
        return result

    def _schedule_discussion_wake(self, event: Mapping[str, Any]) -> Dict[str, Any]:
        """DiscussionService 的唤醒事件 → 统一 agent_alarms（kind=discussion）。"""
        service = self.discussion_service
        if service is None:
            return {"ok": False, "error": "discussion_unavailable"}
        agent_id = str(event.get("agent_id") or "").strip()
        thread_id = str(event.get("thread_id") or "").strip()
        task_id = str(event.get("task_id") or "").strip()
        trigger = str(event.get("trigger") or "").strip()
        if not agent_id or not thread_id:
            return {"ok": False, "error": "missing_agent_or_thread"}
        if (agent_id not in self._agent_ids or agent_id == self.front_agent
                or agent_id in self.disabled_agents
                or agent_id in self.archived_agents):
            return {"ok": False, "error": "agent_unavailable"}
        thread = service.get_thread(thread_id)
        if thread is None:
            return {"ok": False, "error": "thread_not_found"}
        if str(thread.get("status") or "") != "open":
            return {"ok": False, "error": "discussion_not_open"}
        if str(thread.get("scope") or "") == "task":
            if not task_id:
                task_id = str(thread.get("task_id") or "")
            try:
                task = self.rt.tasks.get(task_id) if task_id else None
            except Exception:                                 # noqa: BLE001
                task = None
            if task is None or not getattr(task, "is_open", False):
                return {"ok": False, "error": "task_not_open"}

        # Owner 正在等讨论回复：成员新帖/被 @ 直接恢复 Task，不额外跑 Life Turn。
        if (str(thread.get("scope") or "") == "task" and task_id
                and trigger in ("member_post", "mention")
                and agent_id == str(thread.get("owner_agent") or "")):
            if (self._task_is_waiting_discussion(task_id, thread_id)
                    and self._discussion_waiting.get(task_id) == thread_id):
                if (self.availability.is_idle(agent_id)
                        and self._resume_discussion_task(task_id, thread_id)):
                    seq = int(event.get("seq") or 0)
                    if seq:
                        try:
                            service.mark_notified(thread_id, agent_id, seq)
                            service.mark_seen(thread_id, agent_id, seq)
                        except Exception:                     # noqa: BLE001
                            pass
                    return {"ok": True, "resumed": True, "thread_id": thread_id}
            # Owner 仍在执行该 Task：不制造忙时队列，等它到 wait 后由下次回复恢复。
            if self._is_live(task_id):
                return {"ok": False, "error": "owner_live"}

        if self.alarm_service is None:
            return {"ok": False, "error": "alarm_unavailable"}
        delay = event.get("delay_seconds")
        if delay is None:
            delay = 1  # 立即到期（1 秒内由 AlarmService 调度）
        try:
            delay_value = int(delay)
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid_delay_seconds"}
        delay_value = max(1, delay_value)
        dedupe_key = f"discussion:{thread_id}:{agent_id}"
        context = {
            "thread_id": thread_id,
            "task_id": task_id,
            "scope": str(thread.get("scope") or ""),
            "trigger": trigger,
            "seq": int(event.get("seq") or 0),
        }
        reason = str(event.get("reason") or f"讨论唤醒：{trigger}")
        instruction = str(event.get("instruction") or (
            "查看你参与的讨论区未读内容，按需要发帖/@ 其他 Agent，"
            "或设置下次讨论唤醒时间。"))
        try:
            # 合并而非取消重建：已有 ACTIVE 待执行时原地更新上下文，
            # 保留更早的触发时间，避免连续 @ 把上一条唤醒取消掉。
            active = self.alarm_service.find_active_dedupe(
                agent_id, dedupe_key)
            if active is not None:
                merged = dict(active.context or {})
                old_seq = int(merged.get("seq") or 0)
                new_seq = int(context.get("seq") or 0)
                merged.update(context)
                if old_seq > new_seq:
                    merged["seq"] = old_seq
                updated = self.alarm_service.update_active_dedupe(
                    agent_id, dedupe_key,
                    reason=reason, instruction=instruction,
                    context=merged,
                    delay_seconds=delay_value,
                )
                if updated is not None:
                    return {
                        "ok": True,
                        "alarm_id": str(updated.get("alarm_id") or ""),
                        "next_fire_at": str(
                            updated.get("next_fire_at") or ""),
                        "thread_id": thread_id,
                        "coalesced": True,
                    }
            # 该 Agent 正在执行上一条 discussion 唤醒时，允许创建一个
            # ACTIVE 后续唤醒（同一 dedupe_key），当前结束后再执行。
            existing = self.alarm_service.store.find_dedupe(
                agent_id, dedupe_key)
            created = self.alarm_service.create(
                agent_id=agent_id,
                reason=reason,
                instruction=instruction,
                task_ids=[task_id] if task_id else [],
                schedule="once",
                delay_seconds=delay_value,
                dedupe_key=dedupe_key,
                created_by=str(event.get("actor") or agent_id),
                kind="discussion",
                context=context,
                allow_duplicate=existing is not None,
            )
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False,
                    "error": f"{type(exc).__name__}: {exc}"}
        return {
            "ok": True,
            "alarm_id": str(created.get("alarm_id") or ""),
            "next_fire_at": str(created.get("next_fire_at") or ""),
            "thread_id": thread_id,
        }

    def _alarm_precheck(self, event: WakeupEvent) -> tuple:
        """讨论闹钟在调用 LLM 前检查：讨论区仍开放且目标仍是参与者。"""
        kind = str(getattr(event, "kind", "") or "")
        if kind != "discussion":
            return True, ""
        context = dict(getattr(event, "context", None) or {})
        thread_id = str(context.get("thread_id") or "").strip()
        service = self.discussion_service
        if not thread_id or service is None:
            return False, "discussion_context_missing"
        thread = service.get_thread(thread_id)
        if thread is None:
            return False, "thread_not_found"
        if str(thread.get("status") or "") != "open":
            return False, "discussion_not_open"
        if str(thread.get("scope") or "") == "task":
            task_id = str(thread.get("task_id") or context.get("task_id") or "")
            try:
                task = self.rt.tasks.get(task_id) if task_id else None
            except Exception:                                 # noqa: BLE001
                task = None
            if task is None or not getattr(task, "is_open", False):
                return False, "task_not_open"
        member = service.get_member(thread_id, str(event.agent_id or ""))
        if member is None or str(member.get("state") or "") != "active":
            return False, "not_participant"
        return True, ""

    def _life_turn_cancel_reason(
        self, agent_id: str, stimulus: Any, thread_ids: List[str],
    ) -> str:
        """统一唤醒的协作取消检查：Agent 停用，或涉及的讨论区/任务不再开放。

        在每次 LLM 调用前与调用返回后检查；任务暂停/完成时能立即停止
        后续调用与副作用（不等待 Agent 自己结束整轮循环）。
        """
        if (agent_id in self.disabled_agents
                or agent_id in self.archived_agents):
            return "agent_disabled"
        service = self.discussion_service
        if service is None:
            return ""
        context = dict(getattr(stimulus, "context", None) or {})
        ids: List[str] = []
        for item in list(thread_ids or []) + [
            context.get("thread_id") or ""
        ]:
            value = str(item or "").strip()
            if value and value not in ids:
                ids.append(value)
        for thread_id in ids:
            thread = service.get_thread(thread_id)
            if thread is None:
                return "thread_not_found"
            status = str(thread.get("status") or "")
            if status != "open":
                return f"discussion_{status}"
            if str(thread.get("scope") or "task") == "task":
                task_id = str(
                    thread.get("task_id") or context.get("task_id") or "")
                try:
                    task = self.rt.tasks.get(task_id) if task_id else None
                except Exception:                             # noqa: BLE001
                    task = None
                if task is None or not getattr(task, "is_open", False):
                    return "task_closed"
        if (not ids
                and str(getattr(stimulus, "kind", "") or "") == "discussion"):
            return "discussion_context_missing"
        return ""

    def _pause_task_discussion(self, task_id: str) -> None:
        service = self.discussion_service
        if service is None:
            return
        try:
            service.pause_task_thread(str(task_id or ""))
        except Exception:                                     # noqa: BLE001
            logger.warning("任务讨论区暂停失败：%s", task_id, exc_info=True)
        with self._lock:
            self._discussion_waiting.pop(str(task_id or ""), None)

    # ------------------------------------------------------------
    # 讨论上下文（统一唤醒 prompt）与只读项目视图
    # ------------------------------------------------------------
    @staticmethod
    def _format_history_posts(
        posts: List[Dict[str, Any]], *, max_posts: int = 20,
        max_chars: int = 6000,
    ) -> List[str]:
        selected = list(posts)[-max_posts:]
        lines: List[str] = []
        used = 0
        for item in selected:
            mentions = item.get("mentions") or []
            mention_text = (
                " @ " + ", ".join(str(x) for x in mentions) if mentions else "")
            text = str(item.get("content") or "")
            if len(text) > 1500:
                text = text[:1500] + "…（截断）"
            line = (
                f"- #{item.get('seq')} {item.get('author_agent')}"
                f"{mention_text}：{text}")
            if used + len(line) > max_chars:
                lines.insert(0, "…（更早的历史内容已截断）")
                break
            lines.append(line)
            used += len(line)
        return lines

    def _discussion_workdir(self, thread: Mapping[str, Any]) -> Optional[Path]:
        task_id = str(thread.get("task_id") or "").strip()
        if not task_id:
            return None
        try:
            task = self.rt.tasks.get(task_id)
        except Exception:                                     # noqa: BLE001
            task = None
        if task is None:
            return None
        try:
            return Path(self._task_directory(task).workdir)
        except Exception:                                     # noqa: BLE001
            return None

    def _discussion_context_for_agent(self, agent_id: str) -> Dict[str, Any]:
        """构造唤醒用讨论上下文：两区概览（无正文）+ 参与者未读/续接内容。"""
        service = self.discussion_service
        if service is None:
            return {"ok": True, "text": "", "ack": []}
        try:
            all_threads = service.list_threads(status="", limit=200)
        except Exception:                                     # noqa: BLE001
            return {"ok": True, "text": "", "ack": []}

        # ---- 两区入口概览：只有标题/状态/是否参与，不含任何帖子正文 ----
        overview: List[str] = [
            "========== 讨论区入口（生活区 / 工作区） ==========",
            "生活区：Agent 自己的话题，任何 Agent 都可以查看、回帖（回帖即参与），"
            "也可以用 discussion_create 发新主题。",
            "工作区：任务绑定的讨论，任何 Agent 都可以主动查看、回帖；"
            "任务暂停/关闭后只读。",
            "以下只列主题元数据；帖子正文请用 discussion_read 主动查看"
            "（你参与的未读/续接内容会列在下方）。",
            "注意：未参与的工作区主题这里只显示标题、任务 ID 与任务状态，"
            "不自动注入任务说明和帖子正文；可用 discussion_read 查看帖子，"
            "回帖或被 @ 后成为参与者，之后唤醒会获得任务说明、未读/续接回顾"
            "与工作目录只读能力。",
            "每个主题的帖子数有上限；discussion_list / discussion_read 会返回"
            " post_count / max_posts / posts_remaining / is_full。"
            "主题 is_full=true 时不要再 discussion_post，请改用 discussion_create "
            "开新主题，或停止讨论。",
        ]
        life_items: List[str] = []
        work_open_items: List[str] = []
        work_closed_items: List[str] = []
        for thread in all_threads:
            thread_id = str(thread.get("thread_id") or "")
            if not thread_id:
                continue
            board = board_of_thread(thread)
            member = service.get_member(thread_id, agent_id)
            joined = bool(
                member and str(member.get("state") or "") == "active")
            title = str(thread.get("title") or thread_id)
            status = str(thread.get("status") or "")
            stats = service.post_stats(thread_id)
            quota = (
                f" · 帖子:{stats['post_count']}/{stats['max_posts']}"
                + ("（已满）" if stats["is_full"] else "")
            )
            if board == "life":
                life_items.append(
                    f"- [{thread_id}] {title} · {status}{quota}"
                    + (" · 已参与" if joined else " · 未参与"))
            else:
                task_id = str(thread.get("task_id") or "")
                task_status = ""
                try:
                    task = self.rt.tasks.get(task_id) if task_id else None
                except Exception:                             # noqa: BLE001
                    task = None
                if task is not None:
                    task_status = str(getattr(task, "status", "") or "")
                line = (
                    f"- [{thread_id}] {title} · 讨论:{status}{quota}"
                    + (f" · 任务:{task_id}({task_status})" if task_id else "")
                    + (" · 已参与" if joined else " · 未参与"))
                if status == "open":
                    work_open_items.append(line)
                else:
                    work_closed_items.append(line)
        overview.append("生活区主题：")
        overview.extend(life_items[:10] or ["（暂无主题；可用 discussion_create 创建）"])
        overview.append("工作区主题：")
        work_visible = work_open_items[:10]
        if len(work_visible) < 10:
            work_visible += work_closed_items[:10 - len(work_visible)]
        overview.extend(work_visible or ["（暂无任务讨论）"])
        overview.append(
            "可用动作：discussion_list(scope=all|life|work)、discussion_read(thread_id)、"
            "discussion_post(thread_id, content, mentions)、"
            "discussion_create(title，仅生活区)、"
            "discussion_wake_set / discussion_wake_cancel。")
        eligible = self._discussion_eligible_agents()
        overview.append(
            "当前可邀请 / @ 的 Agent：" + (", ".join(eligible) or "（无）")
            + "。已停用、归档或 Front Agent 不在此列表中，不能邀请或 @。")
        overview_text = "\n".join(overview)

        # ---- 参与者未读 / 续接上下文（含正文） ----
        sections: List[str] = []
        ack: List[Dict[str, Any]] = []
        total_chars = len(overview_text)
        for thread in all_threads:
            if str(thread.get("status") or "") != "open":
                continue
            thread_id = str(thread.get("thread_id") or "")
            if not thread_id:
                continue
            scope = str(thread.get("scope") or "task")
            task_id = str(thread.get("task_id") or "")
            task = None
            if scope == "task":
                try:
                    task = self.rt.tasks.get(task_id) if task_id else None
                except Exception:                             # noqa: BLE001
                    task = None
                if task is None or not getattr(task, "is_open", False):
                    continue
            member = service.get_member(thread_id, agent_id)
            if member is None or str(member.get("state") or "") != "active":
                continue
            epoch = int(thread.get("epoch") or 1)
            seen_epoch = int(member.get("seen_epoch") or 1)
            needs_recap = bool(int(member.get("recap_pending") or 0)) or (
                seen_epoch < epoch)
            last_seen = int(member.get("last_seen_seq") or 0)
            try:
                all_posts = service.list_posts(thread_id, after_seq=0, limit=200)
            except Exception:                                 # noqa: BLE001
                continue
            unread = [
                item for item in all_posts
                if int(item.get("seq") or 0) > last_seen
                and item.get("author_agent") != agent_id
            ]
            if not needs_recap and not unread:
                continue
            stats = service.post_stats(thread_id)
            lines: List[str] = [
                f"========== 讨论区（{'工作区' if scope == 'task' else '生活区'}）："
                f"{thread.get('title') or thread_id} ==========",
                f"thread_id: {thread_id} | scope: {scope}"
                + (f" | task_id: {task_id}" if task_id else "")
                + f" | 已开启轮次 epoch: {epoch}"
                + f" | 帖子: {stats['post_count']}/{stats['max_posts']}",
            ]
            if stats["is_full"]:
                lines.append(
                    "⚠️ 本主题帖子已满（"
                    f"{stats['post_count']}/{stats['max_posts']}），"
                    "不能再 discussion_post；请改用 discussion_create "
                    "开新主题，或停止讨论。")
            if scope == "task" and task is not None:
                description = str(getattr(task, "description", "") or "")
                if len(description) > 2800:
                    description = (
                        description[:900] + "\n…（截断）…\n"
                        + description[-1800:])
                lines.extend([
                    f"任务状态：{getattr(task, 'status', '')}"
                    f" | iteration: {getattr(task, 'iteration', 1)}",
                    "当前任务说明（仅参与者可见，只读）：" + description,
                ])
            raw_member_roles = normalize_role_ids(member.get("role_ids"))
            if not raw_member_roles:
                raw_member_roles = normalize_role_ids(member.get("role_id"))
            if raw_member_roles:
                role_prompt = self._discussion_member_role_prompt(
                    raw_member_roles)
                if role_prompt:
                    lines.extend(["", role_prompt])
            if needs_recap:
                if epoch > 1:
                    lines.append(
                        f"【任务已重新开启】这是第 {epoch} 轮讨论；"
                        "以下回顾来自之前轮次的讨论（历史观点，不是系统事实）。")
                else:
                    lines.append(
                        "【加入讨论】以下是你加入前的近期讨论历史"
                        "（历史观点，不是系统事实）。")
                history = [
                    item for item in all_posts
                    if int(item.get("seq") or 0) <= last_seen
                ]
                if not history:
                    history = all_posts[-20:]
                hist_lines = self._format_history_posts(
                    history, max_posts=20, max_chars=6000)
                lines.append("---- 历史讨论回顾 ----")
                lines.extend(hist_lines or ["（没有历史帖子）"])
                mentioned = [
                    item for item in history
                    if agent_id in (item.get("mentions") or [])
                ]
                if mentioned:
                    lines.append("---- 历史中 @ 你的帖子（可能仍需回应） ----")
                    lines.extend(self._format_history_posts(
                        mentioned[-8:], max_posts=8, max_chars=2000))
            if unread:
                lines.append("---- 未读新帖 ----")
                lines.extend(self._format_history_posts(
                    unread, max_posts=20, max_chars=6000))
            else:
                lines.append("---- 未读新帖 ----")
                lines.append("（没有新的未读帖子）")
            workdir = self._discussion_workdir(thread)
            if workdir is not None:
                lines.append(
                    f"该任务工作目录（只读，仅参与者）：{workdir}；"
                    "可用 project_list / project_read / project_read_image。")
            else:
                lines.append("这是生活区主题，没有任务工作目录。")
            if stats["is_full"]:
                lines.append(
                    "本主题帖子已满：不要再使用 discussion_post 回帖；"
                    "请改用 discussion_create 开新主题，或停止讨论"
                    "（可用 discussion_wake_cancel 取消后续唤醒）。")
            else:
                lines.append(
                    f"可用 discussion_post 回帖/@其他 Agent"
                    f"（本主题还可发 {stats['posts_remaining']} 条）；"
                    "用 discussion_wake_set 设置下次讨论唤醒，"
                    "或用 discussion_wake_cancel 取消。")
            section = "\n".join(lines)
            if total_chars + len(section) > 24000 and sections:
                break
            if len(section) > 12000:
                section = section[:12000] + "\n…（讨论上下文已截断）"
            sections.append(section)
            total_chars += len(section)
            snapshot = max(
                [last_seen] + [
                    int(item.get("seq") or 0) for item in all_posts
                ])
            ack.append({
                "thread_id": thread_id,
                "seq": snapshot,
                "epoch": epoch,
            })
        text = overview_text
        if sections:
            text += (
                "\n\n========== 你参与的讨论区（未读 / 续接内容） ==========\n"
                + "\n\n".join(sections))
        return {"ok": True, "text": text, "ack": ack}

    def _discussion_ack_for_agent(
        self, agent_id: str, updates: List[Dict[str, Any]],
    ) -> None:
        service = self.discussion_service
        if service is None:
            return
        for item in updates or []:
            if not isinstance(item, Mapping):
                continue
            service.ack_discussion_context(
                str(item.get("thread_id") or ""),
                str(agent_id or ""),
                int(item.get("seq") or 0),
                int(item.get("epoch") or 1),
            )

    def _task_is_waiting_discussion(
        self, task_id: str, thread_id: str,
    ) -> bool:
        """内存标记优先；进程重启后从 work_state.json 恢复等待状态。"""
        with self._lock:
            if self._discussion_waiting.get(task_id) == thread_id:
                return True
        try:
            task = self.rt.tasks.get(task_id)
            if task is None:
                return False
            directory = self._task_directory(task)
            state_path = directory.aieos / "work_state.json"
            if not state_path.is_file():
                return False
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:                                     # noqa: BLE001
            return False
        if not isinstance(state, dict):
            return False
        waiting = (
            str(state.get("status") or "") == "waiting_discussion"
            or str(state.get("phase_status") or "") == "waiting_discussion")
        if waiting:
            with self._lock:
                self._discussion_waiting[task_id] = thread_id
        return waiting

    def _discussion_member_role_prompt(self, role_id: Any) -> str:
        role_ids = normalize_role_ids(role_id)
        roles = []
        for rid in role_ids:
            role = self.worker_roles.resolve(rid, include_archived=True)
            if role is not None:
                roles.append(role)
        if not roles:
            return ""
        return render_discussion_roles_prompt(roles)

    def _resume_discussion_task(self, task_id: str, thread_id: str) -> bool:
        with self._lock:
            if self._closed:
                return False
            if self._discussion_waiting.get(task_id) != thread_id:
                return False
            job = WorkJob(
                job_id=f"job_{uuid.uuid4().hex[:10]}",
                human_text="",
                task_id=task_id,
                front_intent="discussion_resume",
                source="discussion",
                created_at=_now(),
                updated_at=_now(),
            )
            self._jobs[job.job_id] = job
            self._job_order.append(job.job_id)
        try:
            self._executor.submit(
                self._run_discussion_resume, job, task_id, thread_id)
        except Exception:                                     # noqa: BLE001
            self._fail(job, "讨论恢复 Job 提交失败")
            return False
        return True

    def _run_discussion_resume(
        self, job: WorkJob, task_id: str, thread_id: str,
    ) -> None:
        worker = ""
        admitted = False
        prompt_log.bind_job(job.job_id)
        try:
            if not self._admit_job(job):
                return
            admitted = True
            task = self.rt.tasks.get(task_id)
            if task is None:
                self._fail(job, "讨论恢复：找不到 Task")
                return
            if not getattr(task, "is_open", False):
                self._fail(job, "讨论恢复：Task 已结束")
                return
            worker = str(task.contractor or task.creator or "")
            if not worker:
                self._fail(job, "Task 没有执行 Agent")
                return
            with self._condition:
                while not self._closed:
                    if self.availability.try_acquire(worker):
                        break
                    job.status = JobStatus.WAITING_FOR_AGENT
                    self._touch(job)
                    self._condition.wait(timeout=0.5)
                else:
                    return
            with self._lock:
                if self._discussion_waiting.get(task_id) != thread_id:
                    self.availability.release(worker)
                    return
                self._discussion_waiting.pop(task_id, None)
            job.leader = worker
            job.members = [worker]
            self._bind_agent(worker, job, "LEADER")
            self._bind_task_to_agents([worker], task_id)
            self._set_job(job, JobStatus.RUNNING)
            self._message(
                "system",
                f"{worker} 收到讨论区新回复，继续 Task {task_id}。",
                job_id=job.job_id, task_id=task_id)
            acceptance = getattr(task, "acceptance", None) or {}
            roles = self._resolve_task_roles(acceptance)
            role = roles[0] if roles else None
            role_ids = [item.role_id for item in roles]
            role_prompt = render_roles_prompt(roles) if roles else ""
            if self._pi_enabled(worker):
                runner = self._pi_runner(
                    task,
                    round_sink=lambda payload: self._record_round(
                        task.task_id, payload),
                    should_stop=lambda: job.cancelled,
                    role_prompt=role_prompt,
                    role=role,
                    roles=roles,
                    role_ids=role_ids,
                )
            else:
                brief = acceptance.get("brief")
                if not isinstance(brief, Mapping):
                    brief = {"goal": task.description,
                             "task_text": task.description}
                task_directory = self._task_directory(task)
                runner = BuiltinWorkRuntime(
                    self.rt, task,
                    task_directory=task_directory,
                    workdir=Path(task_directory.workdir),
                    project_lock_manager=self.project_locks,
                    brief=dict(brief),
                    max_read_only_turns=self.max_read_only_turns,
                    cognitive_budget=self.cognitive_budget,
                    compact_remaining_percent=(
                        self.builtin_compact_remaining_percent),
                    timeout_seconds=self._pi_timeout(),
                    role_prompt=role_prompt,
                    role_ids=role_ids,
                    agent_unavailable_reason_fn=(
                        self._life_agent_unavailable_reason),
                    should_stop=lambda: job.cancelled,
                    round_sink=lambda payload: self._record_round(
                        task.task_id, payload),
                    stream_callback=self._task_stream_callback(
                        task.task_id, worker),
                    **self._discussion_runtime_kwargs(task),
                    dependency_service=self.dependency_service,
                )
            result = runner.run()
            if job.cancelled:
                self._finish_cancelled(job, task.task_id)
            else:
                self._finish_work(job, None, task.task_id, result)
        except Exception as exc:                              # noqa: BLE001
            self._fail(job, f"{type(exc).__name__}: {exc}")
        finally:
            if worker:
                self.availability.release(worker)
                if job.status not in (
                        JobStatus.WAITING_HUMAN,
                        JobStatus.WAITING_DISCUSSION):
                    self._unbind_agent(worker)
            if admitted:
                with self._condition:
                    self._active_jobs = max(0, self._active_jobs - 1)
            prompt_log.clear_job()
            self._write_job_log(job)
            self._notify()

    def _pi_runner(
        self,
        task: Any,
        *,
        round_sink: Any = None,
        should_stop: Any = None,
        role_prompt: str = "",
        role: Any = None,
        roles: Optional[List[Any]] = None,
        role_ids: Optional[List[str]] = None,
    ) -> PiWorkRuntime:
        role_list = list(roles or ([role] if role is not None else []))
        ids_list = list(role_ids or [])
        if not ids_list:
            ids_list = [
                str(getattr(item, "role_id", "") or "")
                for item in role_list if getattr(item, "role_id", "")
            ]
        if not ids_list and getattr(role, "role_id", ""):
            ids_list = [str(role.role_id)]
        return PiWorkRuntime(
            self.rt, task,
            task_directory=self._task_directory(task),
            pi_cli_path=self.pi_cli_path,
            pi_provider=self.pi_provider,
            pi_model=self.pi_model,
            timeout_seconds=self._pi_timeout(),
            proxy_timeout_seconds=(
                self.pi_timeout_seconds if self.pi_timeout_seconds > 0
                else 300.0),
            should_stop=should_stop or (lambda: False),
            round_sink=round_sink,
            stream_callback=self._task_stream_callback(
                task.task_id, task.contractor or task.creator),
            pi_agent_dir=self.pi_agent_dir,
            role_prompt=role_prompt,
            role=role,
            roles=role_list,
            role_ids=ids_list,
            thinking=self._thinking_for_agent(
                task.contractor or task.creator),
            project_lock_manager=self.project_locks,
            available_role_ids=[
                str(item.get("id") or "")
                for item in self.worker_roles.catalog()
                if item.get("id")
            ],
            **self._discussion_runtime_kwargs(task),
        )

    def _front_learning_context(self) -> str:
        service = getattr(self.rt, "learning_service", None)
        if service is None:
            return ""
        try:
            workspace = self._workspace_of_agent(self.front_agent)
            root = getattr(workspace, "root", None)
            return str(service.task_context(
                self.front_agent,
                workspace_root=root,
                extra_lines=(
                    "你可以在私有 workspace 的 tools/scripts/、"
                    "tools/utilities/ 保存自己的代码、脚本和工具说明；"
                    "当前阶段没有执行代码的能力，写下的工具属于待验证资产。",
                    "本轮中如果发现值得长期保留的经验、工具或流程，"
                    "可以用 private_write 写入对应文件，并同步更新 "
                    "index.md；没有值得保留的内容就不新增。",
                )) or "")
        except Exception:                                     # noqa: BLE001
            return ""

    def _front_turn(
        self,
        front: Any,
        job: WorkJob,
        active: List[Dict[str, Any]],
        completed: List[Dict[str, Any]],
        *,
        wakeup: Optional[Dict[str, Any]] = None,
    ) -> FrontTurn:
        """优先走多动作接口；旧 Front 实现仍按单动作兼容。"""
        method = getattr(front, "decide_turn", None)
        context = (
            f"当前 Front 模式：{self.front_mode}\n"
            "Worker 不需要预设工作模式：是否发起工作区讨论由 Worker Agent 自己决定。\n"
            "可用 set_mode 修改 Front 模式；修改后对新任务生效。")
        answer_context = getattr(job, "answer_context", None)
        if isinstance(answer_context, Mapping) and answer_context.get("question"):
            context += (
                "\n\n人类正在回答你之前的 clarify 提问：\n"
                f"问题：{answer_context.get('question')}\n"
                + (
                    "可选答案：" + " / ".join(
                        str(item) for item in (answer_context.get("options") or []))
                    + "\n"
                    if answer_context.get("options") else ""
                )
                + f"人类回答：{answer_context.get('answer') or ''}"
            )
        project_context = "当前没有可用的工作目录。"
        workdir = str(getattr(job, "workdir", "") or "").strip()
        try:
            project_context = render_project_context(
                self._validate_workdir(workdir))
        except ValueError as exc:
            project_context = f"当前工作目录不可用：{exc}"
        kwargs = {
            "active_tasks": active,
            "completed_tasks": completed,
            "conversation": self._conversation(job),
            "agents": self._agent_facts(),
            "context": context,
            "project_context": project_context,
            "memory_facts": self._front_memory_facts(),
        }
        learning_context = self._front_learning_context()
        if learning_context:
            kwargs["learning_context"] = learning_context
        if wakeup is not None:
            kwargs["wakeup"] = wakeup
        if callable(method):
            return method(
                job.human_text,
                max_inspect=self.front_max_inspect,
                **kwargs)
        decision = front.decide(job.human_text, **kwargs)
        return FrontTurn(
            decisions=[decision],
            raw_output=str(getattr(decision, "raw_output", "") or ""),
        )

    def _apply_control_decision(
        self, job: WorkJob, decision: Any,
    ) -> None:
        """执行不启动 Task 的 Front 动作。"""
        intent = str(getattr(decision, "intent", "") or "")
        if intent == FrontIntent.DIRECT_REPLY:
            text = str(getattr(decision, "reply", "") or "")
            self._message(
                "front", text, job_id=job.job_id,
                duration_ms=job.front_ms,
                thinking=job.front_thinking)
            job.status = JobStatus.DIRECT_REPLY
            job.summary = text
            self._touch(job)
            return
        if intent == FrontIntent.NO_NOTIFY:
            if getattr(job, "source", "") != "alarm":
                raise ValueError("no_notify 只允许用于闹钟唤醒")
            job.status = JobStatus.NO_NOTIFY
            job.summary = str(getattr(decision, "reason", "") or "no_notify")
            self._touch(job)
            return
        if intent == FrontIntent.CLARIFY:
            text = str(getattr(decision, "question", "") or "")
            options = list(getattr(decision, "options", None) or [])
            allow_free_text = bool(
                getattr(decision, "allow_free_text", True))
            if not options:
                allow_free_text = True
            question_id = f"fq_{uuid.uuid4().hex[:12]}"
            record = {
                "question_id": question_id,
                "source": "front",
                "agent_id": self.front_agent,
                "agent_name": self._agent_name(self.front_agent),
                "task_id": "",
                "job_id": job.job_id,
                "conversation_id": job.conversation_id,
                "workdir": job.workdir,
                "question": text,
                "options": options,
                "allow_free_text": allow_free_text,
                "asked_at": _now(),
            }
            with self._lock:
                self._front_questions[question_id] = record
            self._save_front_questions()
            chat_lines = [text]
            if options:
                chat_lines.extend(f"- {item}" for item in options)
            self._message(
                "front", "\n".join(chat_lines), job_id=job.job_id,
                duration_ms=job.front_ms,
                thinking=job.front_thinking)
            job.status = JobStatus.CLARIFY
            job.summary = text
            self._touch(job)
            return
        if intent == FrontIntent.INTERRUPT:
            self._interrupt_work(job, decision)
            return
        if intent == FrontIntent.CANCEL:
            self._cancel_work(job, decision)
            return
        if intent == FrontIntent.ARTIFACTS:
            self._export_artifacts(job, decision)
            return
        if intent == FrontIntent.SET_MODE:
            self._apply_mode_change(job, decision)
            return
        raise ValueError(f"不支持的 Front 控制动作：{intent!r}")

    def _apply_mode_change(self, job: WorkJob, decision: Any) -> None:
        front_mode = str(
            getattr(decision, "front_mode", "") or "").strip().lower()
        work_mode = str(
            getattr(decision, "work_mode", "") or "").strip().lower()
        if not front_mode:
            if work_mode:
                self._reply_direct(
                    job,
                    "Work 已不再区分自主/讨论模式；是否发起工作区讨论由 "
                    "Worker Agent 自行决定，无需切换模式。")
                return
            self._reply_direct(
                job, "没有指定要修改的模式；请说明 Front 模式。")
            return
        try:
            self.update_settings(front_mode=front_mode)
        except ValueError as exc:
            self._reply_direct(job, f"模式修改失败：{exc}")
            return
        text = str(getattr(decision, "reply", "") or "").strip()
        if not text:
            text = f"已更新：Front 模式 → {front_mode}。"
        self._reply_direct(job, text)

    def _acquire_worker(self, job: WorkJob) -> Optional[str]:
        """Solo 模式：等待一个空闲 Agent 承接整个 Task。"""
        candidates = [
            aid for aid in self._agent_ids
            if aid != self.front_agent
            and aid not in self.disabled_agents
            and self._agent_has_brain(aid)
        ]
        with self._condition:
            while not self._closed:
                for aid in sorted(candidates):
                    if self.availability.try_acquire(aid):
                        return aid
                job.status = JobStatus.WAITING_FOR_AGENT
                self._touch(job)
                self._condition.wait(timeout=1.0)
        return None

    def _acquire_preferred_worker(
        self, job: WorkJob, agent_id: str) -> Optional[str]:
        """指定执行者：只能用指定 Worker；忙时排队等它空闲。"""
        if agent_id == self.front_agent:
            self._fail(
                job, f"preferred_agent_is_front: {agent_id}")
            return None
        if (agent_id not in self._agent_ids
                or agent_id in self.disabled_agents
                or agent_id in self.archived_agents
                or not self._agent_has_brain(agent_id)):
            self._fail(
                job, f"preferred_agent_unavailable: {agent_id}")
            return None
        with self._condition:
            while not self._closed:
                if (agent_id in self.disabled_agents
                        or agent_id in self.archived_agents):
                    self._fail(
                        job, f"preferred_agent_unavailable: {agent_id}")
                    return None
                if self.availability.try_acquire(agent_id):
                    return agent_id
                job.status = JobStatus.WAITING_FOR_AGENT
                self._touch(job)
                self._condition.wait(timeout=0.5)
        return None

    def _agent_facts(self) -> List[Dict[str, Any]]:
        """给 Front 的只读 Agent 事实；不替它做选择。"""
        facts = []
        for aid in self._agent_ids:
            facts.append({
                "agent_id": aid,
                "name": self._agent_name(aid),
                "status": self.availability.state(aid),
                "role": (
                    "FRONT" if aid == self.front_agent else "WORKER"),
                "can_work": (
                    aid != self.front_agent
                    and aid not in self.disabled_agents
                    and self._agent_has_brain(aid)),
            })
        return facts

    def _front_inspect_facts(self, task_id: str) -> Dict[str, Any]:
        """只读 Task 事实（紧凑版），供 Front 的 inspect 使用。"""
        try:
            detail = self.task_detail(task_id)
        except Exception as exc:                              # noqa: BLE001
            return {"error": f"{type(exc).__name__}: {exc}"}

        task = dict(detail.get("task") or {})
        # Inspect 是只读事实入口：把 Task 工作目录的真实宿主机路径
        # 一并交给 Front，避免它为了回答“文件在哪”去走 artifacts 导出。
        try:
            try:
                task_obj = self.rt.tasks.get(task_id)
                task_dir = self._task_directory(task_obj)
            except Exception:                                 # noqa: BLE001
                task_dir = self.task_directories.for_task(task_id)
            if task_dir is not None and task_dir.exists():
                task["workspace_path"] = str(task_dir.workdir)
        except Exception:                                     # noqa: BLE001
            pass
        job = dict(detail.get("job") or {})
        rounds = []
        for item in (detail.get("rounds") or [])[-5:]:
            rounds.append({
                "round": item.get("round"),
                "status_before": item.get("status_before"),
                "status_after": item.get("status_after"),
                "tokens": item.get("tokens"),
                "summary": round_summary_text(item)[:800],
            })
        files = []
        for item in (detail.get("workspace_files") or [])[:30]:
            files.append({
                "path": item.get("path"),
                "type": item.get("type"),
                "chars": item.get("chars"),
            })
        return {
            "task": task,
            "job": {
                "status": job.get("status"),
                "error": job.get("error"),
                "turns": job.get("turns"),
                "tokens": job.get("tokens"),
                "front_intent": job.get("front_intent"),
            },
            "rounds": rounds,
            "files": files,
            "llm": detail.get("llm") or {},
        }

    def _effective_front_mode(self, decisions: List[Any]) -> str:
        """同一回合里若 Front 先 set_mode，handoff 按新模式处理。"""
        mode = self.front_mode
        for item in decisions or []:
            if getattr(item, "intent", "") != FrontIntent.SET_MODE:
                continue
            candidate = str(
                getattr(item, "front_mode", "") or "").strip().lower()
            if candidate in ("autonomous", "relay"):
                mode = candidate
        return mode

    def _apply_front_mode(
        self, decision: Any, *, front_mode: str = "",
    ) -> None:
        """relay 模式只保留核心 task_text，不让 Front 扩写进 Task。"""
        if str(front_mode or self.front_mode) != "relay":
            return
        if getattr(decision, "intent", "") != FrontIntent.HANDOFF:
            return
        brief = getattr(decision, "brief", None)
        if brief is None:
            return
        text = str(
            getattr(brief, "task_text", "")
            or getattr(brief, "goal", "")
            or getattr(brief, "human_text", "")
        ).strip()
        if not text:
            return
        brief.task_text = text
        brief.goal = text
        brief.deliverables = []
        brief.constraints = []
        brief.acceptance_expectations = []
        brief.ambiguities = []
        brief.non_goals = []
        brief.context_refs = []
        brief.files = []
        brief.fallback = False

    def _batch_eligible_workers(self) -> List[str]:
        return [
            aid for aid in self._agent_ids
            if aid != self.front_agent
            and aid not in self.disabled_agents
            and aid not in self.archived_agents
            and self._agent_has_brain(aid)
        ]

    def _dispatch_batch(
        self, job: WorkJob, decisions: List[Any],
    ) -> List[str]:
        """批量派发 handoff：每个任务使用根目录下互不重叠的子目录。

        路径 / roles / work_profile 校验或子目录创建失败整批失败；
        Worker 占用推迟到子 Job 执行（忙则排队 / 未指定则发布开放任务）。
        """
        if len(decisions) > MAX_BATCH_TASKS:
            self._fail(
                job, f"一次最多派发 {MAX_BATCH_TASKS} 个任务")
            return []
        if any(item.intent != FrontIntent.HANDOFF for item in decisions):
            self._fail(
                job, "批量派发只支持 handoff；"
                "rework / follow_up 一次只能一个")
            return []
        root = str(getattr(job, "workdir", "") or "")
        candidate_dirs: List[str] = []
        for index, decision in enumerate(decisions, 1):
            raw = str(getattr(decision, "workdir", "") or "").strip()
            if not raw:
                self._fail(
                    job,
                    f"第 {index} 个 handoff 缺少 workdir；"
                    "批量派发时每个任务必须指定独立的相对子目录")
                return []
            try:
                target = self._resolve_handoff_workdir(
                    root, raw, create=False)
            except ValueError as exc:
                self._fail(
                    job, f"第 {index} 个 handoff 的 workdir 无效：{exc}")
                return []
            candidate_dirs.append(target)

        for index, first in enumerate(candidate_dirs):
            for second in candidate_dirs[index + 1:]:
                if paths_overlap(first, second):
                    self._fail(
                        job,
                        "批量 handoff 的 workdir 不能相同或互相包含："
                        f"{first} 与 {second}")
                    return []
        eligible = self._batch_eligible_workers()
        if not eligible:
            self._fail(job, "没有可用的 Worker")
            return []

        # 先校验所有 decision；Worker 占用推迟到子 Job 执行时（忙则排队 /
        # 未指定则发布为开放任务）。
        for index, item in enumerate(decisions):
            roles, role_error = self._resolve_assignment_roles(
                getattr(item, "roles", None)
                or getattr(item, "role", ""),
                include_archived=False)
            if role_error:
                self._fail(job, role_error)
                return []
            item.role = roles[0].role_id
            item.roles = [role.role_id for role in roles]
            profile = str(
                getattr(item, "work_profile", "") or "standard").strip()
            if profile not in ("direct", "standard", "creative_product"):
                self._fail(job, f"未知 work_profile：{profile!r}")
                return []
            item.work_profile = profile

            agent = str(
                getattr(item, "preferred_agent", "") or "").strip()
            if not agent:
                continue
            if agent not in eligible:
                self._fail(
                    job, f"preferred_agent_unavailable: {agent}")
                return []

        # 所有校验通过后，再创建子目录。
        resolved_dirs: List[str] = []
        try:
            for index, decision in enumerate(decisions, 1):
                try:
                    resolved_dirs.append(self._resolve_handoff_workdir(
                        root, getattr(decision, "workdir", ""),
                        create=True))
                except ValueError as exc:
                    raise ValueError(
                        f"第 {index} 个 handoff 的 workdir 创建失败：{exc}"
                    ) from exc
        except Exception as exc:                              # noqa: BLE001
            self._fail(job, str(exc))
            return []

        batch_size = len(decisions)
        children: List[WorkJob] = []
        for index, (decision, workdir) in enumerate(
                zip(decisions, resolved_dirs), 1):
            child = WorkJob(
                job_id=f"{job.job_id}_b{index}",
                human_text=job.human_text,
                status=JobStatus.QUEUED,
                front_intent=FrontIntent.HANDOFF,
                batch_id=job.job_id,
                parent_job_id=job.job_id,
                batch_index=index,
                batch_size=batch_size,
                assigned_worker="",
                precomputed_decision=decision,
                workdir=workdir,
                human_message_id=job.human_message_id,
                conversation_id=job.conversation_id,
                source=job.source,
                wakeup_id=job.wakeup_id,
                front_thinking=job.front_thinking,
                created_at=_now(),
                updated_at=_now(),
            )
            child.front_decision = decision.to_dict()
            with self._lock:
                self._jobs[child.job_id] = child
                self._job_order.append(child.job_id)
            children.append(child)

        job.status = JobStatus.BATCH_DISPATCHED
        job.batch_id = job.job_id
        job.batch_size = batch_size
        job.summary = f"已创建 {batch_size} 个任务"
        job.front_intent = "batch"
        lines = []
        for index, item in enumerate(decisions, 1):
            brief = getattr(item, "brief", None)
            goal = str(
                getattr(brief, "summary", "")
                or getattr(brief, "goal", "")
                or getattr(brief, "task_text", "")
                or "任务"
            ).strip()
            agent_id = str(
                getattr(item, "preferred_agent", "") or "").strip()
            target = (
                f"{self._agent_name(agent_id)}（Agent ID: {agent_id}，忙则排队）"
                if agent_id else "开放任务池（等待空闲 Agent 领取）")
            lines.append(f"{index}. {goal[:80]} → {target}")
        reply = str(
            getattr(decisions[0], "reply", "") or "").strip()
        headline = reply or "好，我把这次需求拆成多个任务："
        self._message(
            "front", headline + "\n\n" + "\n".join(lines),
            job_id=job.job_id)
        self._touch(job)
        self._write_job_log(job)
        self._notify()
        for child in children:
            self._executor.submit(self._run_job, child)
        return [child.job_id for child in children]

    def _dispatch_alarm_work(
        self, job: WorkJob, decisions: List[Any],
    ) -> Dict[str, Any]:
        """闹钟唤醒派发 handoff / rework / follow_up。

        🔒 只创建子 Job，不在 AlarmService 线程里执行 Task。
        """
        if not decisions:
            return {"ok": True, "dispatched": 0, "children": []}
        allowed = (
            FrontIntent.HANDOFF, FrontIntent.REWORK, FrontIntent.FOLLOW_UP)
        if any(item.intent not in allowed for item in decisions):
            self._fail(job, "alarm_wakeup_bad_work_intent")
            return {"ok": False, "error": job.error, "children": []}
        # relay 模式同样只保留核心 task_text。
        for item in decisions:
            self._apply_front_mode(
                item, front_mode=self._effective_front_mode(decisions))

        if len(decisions) > 1:
            # 机制事实：批量派发只支持 handoff；rework / follow_up
            # 一次只能一个（它们会改动已有 Task）。
            if any(
                item.intent != FrontIntent.HANDOFF
                for item in decisions
            ):
                self._fail(job, "rework / follow_up 一次只能派发一个")
                return {"ok": False, "error": job.error, "children": []}
            children = self._dispatch_batch(job, decisions)
            if job.status == JobStatus.FAILED:
                return {"ok": False, "error": job.error, "children": []}
            return {
                "ok": True,
                "mode": "batch",
                "dispatched": len(children),
                "children": list(children),
            }

        item = decisions[0]
        workdir = str(getattr(job, "workdir", "") or "")
        if (item.intent == FrontIntent.HANDOFF
                and str(getattr(item, "workdir", "") or "").strip()):
            try:
                workdir = self._resolve_handoff_workdir(
                    workdir, item.workdir)
            except ValueError as exc:
                self._fail(job, str(exc))
                return {"ok": False, "error": job.error, "children": []}
        child_id = f"{job.job_id}_w1"
        child = WorkJob(
            job_id=child_id,
            human_text=job.human_text,
            status=JobStatus.QUEUED,
            front_intent=item.intent,
            workdir=workdir,
            human_message_id=job.human_message_id,
            conversation_id=job.conversation_id,
            parent_job_id=job.job_id,
            batch_index=1,
            batch_size=1,
            precomputed_decision=item,
            front_thinking=job.front_thinking,
            source=job.source,
            wakeup_id=job.wakeup_id,
            created_at=_now(),
            updated_at=_now(),
        )
        child.front_decision = item.to_dict()
        with self._lock:
            self._jobs[child.job_id] = child
            self._job_order.append(child.job_id)
        self._executor.submit(self._run_job, child)
        job.status = JobStatus.DISPATCHED
        job.front_intent = item.intent
        job.summary = f"已派发 1 个任务（{item.intent}）"
        self._touch(job)
        self._notify()
        return {
            "ok": True,
            "mode": "single",
            "dispatched": 1,
            "children": [child.job_id],
        }

    # ------------------------------------------------------------
    # 开放任务（OFFERED）：Front 定价发布，空闲 Agent 自己领取
    # ------------------------------------------------------------
    def _ensure_expiry_worker(self) -> None:
        with self._lock:
            if self._closed:
                return
            if self._expiry_thread is not None and self._expiry_thread.is_alive():
                return
            self._expiry_stop.clear()
            self._expiry_thread = threading.Thread(
                target=self._expiry_loop,
                name="aieos-open-task-expiry",
                daemon=True,
            )
            self._expiry_thread.start()

    def _expiry_loop(self) -> None:
        while not self._expiry_stop.wait(5.0):
            if self._closed:
                return
            try:
                expired = self.task_offers.expire_due()
            except Exception:                                 # noqa: BLE001
                logger.warning("开放任务过期扫描失败", exc_info=True)
                continue
            if expired:
                for task_id in expired:
                    self._message(
                        "system",
                        f"开放任务 {task_id} 已过期，冻结预算已退回 Front。",
                        task_id=task_id,
                    )
                self._notify()

    def _publish_open_task(
        self,
        job: WorkJob,
        decision: Any,
        *,
        role: Any,
        role_ids: List[str],
        profile: str,
    ) -> None:
        budget = getattr(decision, "budget", None)
        if budget is None:
            self._fail(
                job,
                "missing_budget: 没有指定 Agent 时必须给任务预算（AIC）",
            )
            return
        try:
            if str(getattr(job, "workdir", "") or "").strip():
                workdir = self._validate_workdir(str(job.workdir))
            elif str(getattr(decision, "workdir", "") or "").strip():
                job.workdir = self._resolve_handoff_workdir(
                    "", decision.workdir, create=True)
                workdir = self._validate_workdir(str(job.workdir))
            else:
                workdir = self._validate_workdir("")
            job.workdir = workdir
        except ValueError as exc:
            self._fail(job, str(exc))
            return
        try:
            self._resolve_brief_files(decision.brief)
        except ValueError as exc:
            self._fail(job, str(exc))
            return
        brief = getattr(decision, "brief", None)
        brief_dict = brief.to_dict() if brief is not None else {}
        task_text = _task_text_from_brief(brief)
        expires_at = str(getattr(decision, "expires_at", "") or "").strip()
        acceptance = {
            "criteria": [task_text],
            "brief": brief_dict,
            "summary": _summary_from_brief(brief),
            "role": str(getattr(role, "role_id", "") or ""),
            "roles": list(role_ids),
            "work_profile": profile,
            "front_mode": str(self.front_mode),
            "workdir": workdir,
            "open_task": True,
        }
        result = self.task_offers.publish(
            creator=self.front_agent,
            description=_description_from_brief(brief),
            budget_aic=float(budget),
            acceptance=acceptance,
            expires_at=expires_at or None,
            note=f"aieos_open:{job.job_id}",
        )
        if not result.get("ok"):
            self._fail(
                job,
                str(result.get("message") or result.get("code")
                    or "开放任务发布失败"),
            )
            return
        task = result["task"]
        task_id = str(task.task_id)
        job.task_id = task_id
        job.front_intent = "open_task"
        job.summary = f"已发布开放任务，预算 {float(task.budget.amount):g} AIC"
        if decision.reply and not job.parent_job_id:
            self._message(
                "front", decision.reply,
                job_id=job.job_id, task_id=task_id,
                duration_ms=self._job_duration_ms(job),
                thinking=job.front_thinking)
        expiry_text = expires_at or "不过期"
        self._message(
            "system",
            f"已发布开放任务 {task_id}（预算 {float(task.budget.amount):g} AIC，"
            f"{expiry_text}），等待空闲 Agent 在周期唤醒时自行领取。",
            job_id=job.job_id, task_id=task_id)
        self._set_job(job, JobStatus.DISPATCHED)
        self._ensure_expiry_worker()
        self._notify()

    def _list_open_tasks(self, agent_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        try:
            self.task_offers.expire_due()
        except Exception:                                     # noqa: BLE001
            pass
        tasks = self.task_offers.list_open(limit)
        out: List[Dict[str, Any]] = []
        for task in tasks:
            acceptance = getattr(task, "acceptance", None) or {}
            if not isinstance(acceptance, Mapping):
                acceptance = {}
            roles = normalize_role_ids(acceptance.get("roles")) or (
                normalize_role_ids(acceptance.get("role")))
            budget = task.budget.amount if getattr(task, "budget", None) else None
            out.append({
                "task_id": task.task_id,
                "description": clip_text(task.description, 300),
                "budget": budget,
                "budget_aic": budget,
                "currency": str(getattr(getattr(task, "budget", None),
                                        "currency", "") or self._economy_currency()),
                "creator": task.creator,
                "roles": roles,
                "workdir": str(acceptance.get("workdir") or ""),
                "work_profile": str(acceptance.get("work_profile") or ""),
                "expires_at": str(task.expires_at or ""),
                "created_at": str(task.created_at or ""),
            })
        return out

    def _agent_has_active_work(self, agent_id: str) -> bool:
        key = str(agent_id or "").strip()
        if not key:
            return False
        with self._lock:
            if key in self._claimed_working:
                return True
            for job in self._jobs.values():
                if job.status not in _RUNNING_JOB_STATUSES and job.status not in (
                        JobStatus.QUEUED, JobStatus.WAITING_DISCUSSION):
                    continue
                if job.leader == key or key in (job.members or []):
                    return True
        return False

    def _claim_open_task(self, agent_id: str, task_id: str) -> Dict[str, Any]:
        agent_id = str(agent_id or "").strip()
        task_id = str(task_id or "").strip()
        if not task_id:
            return {"ok": False, "code": "missing_task_id",
                    "message": "task_claim 需要 task_id"}
        if (agent_id == self.front_agent
                or agent_id not in self._agent_ids
                or agent_id in self.disabled_agents
                or agent_id in self.archived_agents
                or not self._agent_has_brain(agent_id)):
            return {"ok": False, "code": "agent_unavailable",
                    "message": "当前 Agent 不能领取任务"}
        if self._agent_has_active_work(agent_id):
            return {"ok": False, "code": "agent_busy",
                    "message": "当前 Agent 正在执行任务，不能领取"}
        try:
            task = self.rt.tasks.get(task_id)
        except Exception:                                     # noqa: BLE001
            task = None
        if task is None:
            return {"ok": False, "code": "task_not_found",
                    "message": "任务不存在"}
        if task.status != TaskStatus.OFFERED:
            code = ("already_claimed"
                    if task.status in (
                        TaskStatus.ACCEPTED, TaskStatus.IN_PROGRESS,
                        TaskStatus.SUBMITTED, TaskStatus.VERIFIED,
                        TaskStatus.COMPLETED)
                    else "not_offered")
            return {"ok": False, "code": code,
                    "message": f"任务当前状态是 {task.status}，不能领取"}
        if is_expired(task):
            try:
                self.task_offers.expire_due()
            except Exception:                                 # noqa: BLE001
                pass
            return {"ok": False, "code": "task_expired",
                    "message": "任务已过期"}
        acceptance = getattr(task, "acceptance", None) or {}
        workdir = ""
        if isinstance(acceptance, Mapping):
            workdir = str(acceptance.get("workdir") or "").strip()
        if workdir:
            try:
                workdir = self._validate_workdir(workdir)
            except ValueError as exc:
                return {"ok": False, "code": "invalid_workdir",
                        "message": str(exc)}
            busy = self._open_project_task(workdir)
            if busy is not None:
                return {
                    "ok": False, "code": "workdir_busy",
                    "message": f"工作目录正被任务 {busy.task_id} 使用",
                }
        reserved_here = False
        if self.availability.is_idle(agent_id):
            if not self.availability.try_acquire(agent_id):
                return {"ok": False, "code": "agent_busy",
                        "message": "当前 Agent 正忙"}
            reserved_here = True
        with self._lock:
            self._claimed_working.add(agent_id)
        result = self.task_offers.claim(task_id, agent_id)
        if not result.get("ok"):
            if reserved_here:
                self.availability.release(agent_id)
            with self._lock:
                self._claimed_working.discard(agent_id)
            return {
                "ok": False,
                "code": str(result.get("code") or "claim_failed"),
                "message": str(result.get("message") or "领取失败"),
            }
        claimed = result["task"]
        job = WorkJob(
            job_id=f"job_claim_{uuid.uuid4().hex[:10]}",
            human_text="",
            status=JobStatus.QUEUED,
            front_intent="claim",
            task_id=task_id,
            leader=agent_id,
            members=[agent_id],
            workdir=workdir,
            source="open_task",
            created_at=_now(),
            updated_at=_now(),
        )
        with self._lock:
            self._jobs[job.job_id] = job
            self._job_order.append(job.job_id)
            self._bind_agent(agent_id, job, "WORKER")
            self._bind_task_to_agents([agent_id], task_id)
            self._touch(job)
        self._message(
            "system",
            f"Agent {agent_id} 领取了开放任务 {task_id}，开始执行。",
            job_id=job.job_id, task_id=task_id)
        try:
            self._executor.submit(
                self._run_claimed_task, job, task_id, agent_id)
        except Exception as exc:                              # noqa: BLE001
            with self._lock:
                self._claimed_working.discard(agent_id)
            self.availability.release(agent_id)
            self._fail(job, f"领取任务后启动执行失败：{exc}")
            return {"ok": False, "code": "start_failed",
                    "message": str(exc)}
        self._notify()
        budget = getattr(claimed, "budget", None)
        return {
            "ok": True,
            "task_id": task_id,
            "job_id": job.job_id,
            "budget": getattr(budget, "amount", None),
            "currency": getattr(budget, "currency", "AIC"),
        }

    def _run_claimed_task(
        self, job: WorkJob, task_id: str, worker: str,
    ) -> None:
        admitted = False
        prompt_log.bind_job(job.job_id)
        try:
            if not self._admit_job(job):
                return
            admitted = True
            task = self.rt.tasks.get(task_id)
            if task is None:
                self._fail(job, "领取的任务不存在")
                return
            self._bind_agent(worker, job, "WORKER")
            self._bind_task_to_agents([worker], task_id)
            self._set_job(job, JobStatus.RUNNING)
            acceptance = getattr(task, "acceptance", None) or {}
            if not isinstance(acceptance, Mapping):
                acceptance = {}
            roles = self._resolve_task_roles(acceptance)
            role = roles[0] if roles else None
            role_ids = [str(item.role_id) for item in roles if item is not None]
            role_prompt = render_roles_prompt(roles) if roles else ""
            brief = acceptance.get("brief")
            if not isinstance(brief, Mapping):
                brief = {
                    "goal": task.description,
                    "human_text": task.description,
                    "task_text": task.description,
                    "front_notes": "",
                    "reply_style": "",
                }
            brief = dict(brief)
            if self._pi_enabled(worker):
                runner = self._pi_runner(
                    task,
                    round_sink=lambda payload: self._record_round(
                        task.task_id, payload),
                    should_stop=lambda: job.cancelled,
                    role_prompt=role_prompt,
                    role=role,
                    roles=roles,
                    role_ids=role_ids,
                )
            else:
                task_directory = self._task_directory(task)
                runner = BuiltinWorkRuntime(
                    self.rt, task,
                    task_directory=task_directory,
                    workdir=Path(task_directory.workdir),
                    project_lock_manager=self.project_locks,
                    brief=brief,
                    max_read_only_turns=self.max_read_only_turns,
                    cognitive_budget=self.cognitive_budget,
                    compact_remaining_percent=(
                        self.builtin_compact_remaining_percent),
                    timeout_seconds=self._pi_timeout(),
                    role_prompt=role_prompt,
                    role_ids=role_ids,
                    agent_unavailable_reason_fn=(
                        self._life_agent_unavailable_reason),
                    should_stop=lambda: job.cancelled,
                    round_sink=lambda payload: self._record_round(
                        task.task_id, payload),
                    stream_callback=self._task_stream_callback(
                        task.task_id, worker),
                    **self._discussion_runtime_kwargs(task),
                    dependency_service=self.dependency_service,
                )
            result = runner.run()
            if job.cancelled:
                self._finish_cancelled(job, task.task_id)
            else:
                self._finish_work(job, None, task.task_id, result)
        except Exception as exc:                              # noqa: BLE001
            self._fail(job, f"{type(exc).__name__}: {exc}")
        finally:
            self.availability.release(worker)
            with self._lock:
                self._claimed_working.discard(worker)
            if job.status not in (
                    JobStatus.WAITING_HUMAN, JobStatus.WAITING_DISCUSSION):
                self._unbind_agent(worker)
            if admitted:
                with self._condition:
                    self._active_jobs = max(0, self._active_jobs - 1)
            prompt_log.clear_job()
            self._write_job_log(job)
            self._notify()

    def _run_handoff_solo(
        self,
        job: WorkJob,
        decision: Any,
        front: Any,
    ) -> tuple[str, List[str]]:
        """Front handoff → 一个 Agent → SOLO Task → Pi / 内置引擎。"""
        roles, role_error = self._resolve_assignment_roles(
            getattr(decision, "roles", None)
            or getattr(decision, "role", ""),
            include_archived=False)
        if role_error:
            self._fail(job, role_error)
            return "", []
        role = roles[0]
        role_ids = [item.role_id for item in roles]
        decision.role = role.role_id
        decision.roles = list(role_ids)
        if isinstance(job.front_decision, dict):
            job.front_decision["role"] = role.role_id
            job.front_decision["roles"] = list(role_ids)
        profile = str(
            getattr(decision, "work_profile", "") or "standard").strip()
        if profile not in ("direct", "standard", "creative_product"):
            self._fail(job, f"未知 work_profile：{profile!r}")
            return "", []
        decision.work_profile = profile
        if isinstance(job.front_decision, dict):
            job.front_decision["work_profile"] = profile
        preferred = str(
            getattr(decision, "preferred_agent", "") or "").strip()
        assigned = str(
            getattr(job, "assigned_worker", "") or "").strip()
        if not assigned and not preferred:
            self._publish_open_task(job, decision, role=role,
                                    role_ids=role_ids, profile=profile)
            return "", []
        role_prompt = render_roles_prompt(roles)
        if assigned:
            if (
                assigned not in self._agent_ids
                or assigned in self.disabled_agents
                or assigned in self.archived_agents
                or assigned == self.front_agent
                or not self._agent_has_brain(assigned)
            ):
                self._fail(
                    job, f"assigned_worker_unavailable: {assigned}")
                return "", []
            # 批量派发时 Worker 已在派发前占位；这里不再重复 acquire。
            worker = assigned
        elif preferred:
            worker = self._acquire_preferred_worker(job, preferred)
        else:
            worker = self._acquire_worker(job)
        if not worker:
            return "", []

        job.leader = worker
        self._bind_agent(worker, job, "WORKER")
        self._set_job(job, JobStatus.RUNNING)

        try:
            self._resolve_brief_files(decision.brief)
        except ValueError as exc:
            self._fail(job, str(exc))
            return worker, []

        handoff = HandoffRuntime(
            getattr(self.rt, "communication", None),
            front_agent=self.front_agent,
            worker=worker,
            job=job,
        )
        created = handoff.negotiate(
            decision,
            lambda: self._create_solo_task(job, worker, decision),
        )
        job.handoff_message_id = str(
            getattr(handoff.offer_message, "message_id", "") or "")
        job.handoff_conversation_id = handoff.conversation_id
        if not created.get("ok"):
            self._fail(job, created.get("message") or "Task 创建失败")
            return worker, []

        task_id = str(created["task_id"])
        job.task_id = task_id
        self._bind_task_to_agents([worker], task_id)
        if decision.reply and not job.parent_job_id:
            self._message(
                "front", decision.reply,
                job_id=job.job_id, task_id=task_id,
                duration_ms=self._job_duration_ms(job),
                thinking=job.front_thinking)
        self._message(
            "system",
            f"Agent {worker} 开始 Solo 执行；Task {task_id}。",
            job_id=job.job_id, task_id=task_id)

        task = self.rt.tasks.get(task_id)
        if task is None:
            self._fail(job, "Task 创建后无法读取")
            return worker, []

        if self._pi_enabled(worker):
            runner = self._pi_runner(
                task,
                round_sink=lambda payload: self._record_round(
                    task_id, payload),
                should_stop=lambda: job.cancelled,
                role_prompt=role_prompt,
                role=role,
                roles=roles,
                role_ids=role_ids)
        else:
            task_directory = self._task_directory(task)
            runner = BuiltinWorkRuntime(
                self.rt, task,
                task_directory=task_directory,
                workdir=Path(task_directory.workdir),
                project_lock_manager=self.project_locks,
                brief=decision.brief.to_dict(),
                max_read_only_turns=self.max_read_only_turns,
                cognitive_budget=self.cognitive_budget,
                compact_remaining_percent=(
                    self.builtin_compact_remaining_percent),
                timeout_seconds=self._pi_timeout(),
                role_prompt=role_prompt,
                role_ids=role_ids,
                agent_unavailable_reason_fn=(
                    self._life_agent_unavailable_reason),
                should_stop=lambda: job.cancelled,
                round_sink=lambda payload: self._record_round(
                    task_id, payload),
                stream_callback=self._task_stream_callback(
                    task_id, worker),
                **self._discussion_runtime_kwargs(task),
                dependency_service=self.dependency_service,
            )
        result = runner.run()
        if job.cancelled:
            self._finish_cancelled(job, task_id)
        else:
            self._finish_work(job, front, task_id, result)
        return worker, []

    def _resolve_brief_files(self, brief: Any) -> None:
        """把 Front 的 from_private / draft_id 附件解析成真实 content。

        🔒 只读 Front 自己的私有空间 / 草稿；跨 Agent 的默认无权读仍成立。
        """
        files = list(getattr(brief, "files", []) or [])
        if not files:
            return
        workspace = self._workspace_of_agent(self.front_agent)
        drafts = self._front_drafts()
        resolved: List[Dict[str, str]] = []
        for item in files:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "").strip()
            content = item.get("content")
            if not isinstance(content, str):
                source = str(item.get("from_private") or "").strip()
                if source:
                    if workspace is None:
                        raise ValueError(
                            f"Front 没有私有空间，无法读取附件 {source}")
                    try:
                        content = workspace.read_text(source)
                    except Exception as exc:              # noqa: BLE001
                        raise ValueError(
                            f"Front 附件读取失败 {source}："
                            f"{type(exc).__name__}: {exc}") from exc
                else:
                    draft_id = str(item.get("draft_id") or "").strip()
                    if draft_id:
                        read = drafts.read(self.front_agent, draft_id)
                        if not read.get("ok"):
                            raise ValueError(
                                f"Front 草稿读取失败 {draft_id}："
                                f"{read.get('message') or read.get('code')}")
                        content = read.get("content")
            if not isinstance(content, str):
                raise ValueError(f"Front 附件 {path or '?'} 没有内容来源")
            resolved.append({"path": path, "content": content})
        brief.files = resolved

    def _create_solo_task(
        self,
        job: WorkJob,
        worker: str,
        decision: Any,
    ) -> Dict[str, Any]:
        """按 Agent 的引擎创建 SOLO Task。"""
        if self._pi_enabled(worker):
            return self._create_solo_task_pi(job, worker, decision)
        return self._create_builtin_task(job, worker, decision)

    def _create_builtin_task(
        self,
        job: WorkJob,
        worker: str,
        decision: Any,
    ) -> Dict[str, Any]:
        """内置引擎的 SOLO Task：真实工作目录（与 Pi 共用 workdir 契约）。"""
        try:
            workdir = self._validate_workdir(
                str(getattr(job, "workdir", "") or ""))
        except ValueError as exc:
            return {
                "ok": False, "code": "invalid_workdir",
                "message": str(exc),
            }
        busy = self._open_project_task(workdir)
        if busy is not None:
            return {
                "ok": False, "code": "project_busy",
                "message": (
                    f"这个工作目录还有未完成的任务：{busy.task_id}；"
                    "请先完成或停止它"),
            }
        job.workdir = workdir
        criteria = [_task_text_from_brief(decision.brief)]
        acceptance = {
            "criteria": list(criteria),
            "brief": (
                decision.brief.to_dict()
                if getattr(decision, "brief", None) is not None else {}),
            "summary": _summary_from_brief(
                getattr(decision, "brief", None)),
            "role": str(
                getattr(decision, "role", "") or DEFAULT_ROLE),
            "roles": [
                str(item) for item in (
                    getattr(decision, "roles", None)
                    or [getattr(decision, "role", "") or DEFAULT_ROLE])
                if str(item).strip()
            ],
            "work_profile": str(
                getattr(decision, "work_profile", "") or "standard"),
            "front_mode": str(self.front_mode),
            "workdir": workdir,
        }
        try:
            task = Task.create(
                creator=worker,
                description=_description_from_brief(decision.brief),
                participants=[worker],
                acceptance=acceptance,
                note=f"demand_run:aieos_{job.job_id}",
                mode=TaskMode.SOLO,
            )
            task.claim_producer(worker)
            self.rt.tasks.save(task)
        except Exception as exc:                              # noqa: BLE001
            return {
                "ok": False, "code": "task_create_failed",
                "message": f"{type(exc).__name__}: {exc}",
            }
        return {
            "ok": True,
            "task_id": task.task_id,
            "workspace_id": "",
            "description": task.description,
        }

    def _create_solo_task_pi(
        self,
        job: WorkJob,
        worker: str,
        decision: Any,
    ) -> Dict[str, Any]:
        """Pi Work 的 Task：真实工作目录（默认 workspace/ 或用户选择）。"""
        try:
            workdir = self._validate_workdir(
                str(getattr(job, "workdir", "") or ""))
        except ValueError as exc:
            return {
                "ok": False, "code": "invalid_workdir",
                "message": str(exc),
            }
        busy = self._open_project_task(workdir)
        if busy is not None:
            return {
                "ok": False, "code": "project_busy",
                "message": (
                    f"这个工作目录还有未完成的任务：{busy.task_id}；"
                    "请先完成或停止它"),
            }
        job.workdir = workdir
        criteria = [_task_text_from_brief(decision.brief)]
        acceptance = {
            "criteria": list(criteria),
            # 🔒 Pi 只看 Task.description；来源分层必须随 Task 持久化。
            "brief": (
                decision.brief.to_dict()
                if getattr(decision, "brief", None) is not None else {}),
            "summary": _summary_from_brief(
                getattr(decision, "brief", None)),
            "role": str(
                getattr(decision, "role", "") or DEFAULT_ROLE),
            "roles": [
                str(item) for item in (
                    getattr(decision, "roles", None)
                    or [getattr(decision, "role", "") or DEFAULT_ROLE])
                if str(item).strip()
            ],
            "work_profile": str(
                getattr(decision, "work_profile", "") or "standard"),
            "front_mode": str(self.front_mode),
            "workdir": workdir,
        }
        try:
            task = Task.create(
                creator=worker,
                description=_description_from_brief(decision.brief),
                participants=[worker],
                acceptance=acceptance,
                note=f"demand_run:aieos_{job.job_id}",
                mode=TaskMode.SOLO,
            )
            task.claim_producer(worker)
            self.rt.tasks.save(task)
            # Work 只负责生产；Task 预算不再是 Pi Work 的前置约束。
            # 工作讨论区由 Agent 首次发帖 / 邀请时懒创建。
        except Exception as exc:                              # noqa: BLE001
            return {
                "ok": False, "code": "task_create_failed",
                "message": f"{type(exc).__name__}: {exc}",
            }
        return {
            "ok": True,
            "task_id": task.task_id,
            "workspace_id": "",
            "description": task.description,
        }

    # ------------------------------------------------------------
    # follow_up / rework：继续或重跑已有 Task
    # ------------------------------------------------------------
    def _deliver_live_follow_up(
        self, job: WorkJob, task: Any, decision: Any,
    ) -> None:
        """把 follow_up 的补充要求投递到正在执行 Agent 的 Inbox。"""
        worker = str(
            getattr(task, "contractor", "")
            or getattr(task, "creator", "")
            or "").strip()
        if not worker:
            self._reply_direct(
                job,
                f"任务 {task.task_id} 没有可用的执行 Agent，"
                "无法投递补充要求。",
                task.task_id,
            )
            return
        brief = getattr(decision, "brief", None)
        instruction = str(
            getattr(brief, "task_text", "")
            or job.human_text
            or "").strip()
        if not instruction:
            self._reply_direct(
                job, "补充要求为空，没有投递。", task.task_id)
            return
        job.task_id = task.task_id
        result = self._send_front_message(
            to_agent=worker,
            text=instruction,
            message_type="TEXT",
            payload={
                "kind": "task_follow_up",
                "task_id": task.task_id,
                "job_id": job.job_id,
            },
        )
        if not result.get("ok"):
            self._reply_direct(
                job,
                f"补充要求没有发出去："
                f"{result.get('message') or result.get('code') or '未知错误'}",
                task.task_id,
            )
            return
        self._reply_direct(
            job,
            f"已把补充要求转给正在执行的任务 {task.task_id}；"
            f"{worker} 会在下一个工作轮次 / 阶段边界看到它。",
            task.task_id,
        )

    def _resume_or_rework(
        self,
        job: WorkJob,
        decision: Any,
        front: Any,
    ) -> tuple[str, List[str]]:
        """Front 指向已有 Task：live follow_up 投递 Inbox；否则恢复 / Reopen。"""
        try:
            task = self.rt.tasks.get(decision.task_id)
        except Exception:                                     # noqa: BLE001
            task = None
        if task is None:
            self._reply_direct(
                job, "找不到这个任务；它可能已经被清理了。", decision.task_id)
            return "", []

        if self._is_live(task.task_id):
            if decision.intent == FrontIntent.FOLLOW_UP:
                self._deliver_live_follow_up(job, task, decision)
            else:
                self._reply_direct(
                    job,
                    f"任务 {task.task_id} 正在执行中（{task.status}），"
                    "完成后才能返工。",
                    task.task_id,
                )
            return "", []

        acceptance = getattr(task, "acceptance", None)
        raw_role_ids = (
            normalize_role_ids(getattr(decision, "roles", None))
            or normalize_role_ids(getattr(decision, "role", ""))
        )
        if not raw_role_ids and isinstance(acceptance, dict):
            raw_role_ids = (
                normalize_role_ids(acceptance.get("roles"))
                or normalize_role_ids(acceptance.get("role"))
            )
        roles, role_error = self._resolve_assignment_roles(
            raw_role_ids, include_archived=True)
        if role_error:
            self._fail(job, role_error)
            return "", []
        role = roles[0]
        role_ids = [item.role_id for item in roles]
        decision.role = role.role_id
        decision.roles = list(role_ids)
        if isinstance(job.front_decision, dict):
            job.front_decision["role"] = role.role_id
            job.front_decision["roles"] = list(role_ids)
        # 返工 / 续跑也可能换角色：把本轮选择写回 Task，
        # 否则下一次 resume 会退回旧角色。
        if not isinstance(acceptance, dict):
            acceptance = {}
        brief = getattr(decision, "brief", None)
        brief_dict = (
            brief.to_dict() if brief is not None else {
                "goal": job.human_text,
                "human_text": job.human_text,
                "task_text": job.human_text,
                "front_notes": "",
                "reply_style": "",
            }
        )
        acceptance["role"] = role.role_id
        acceptance["roles"] = list(role_ids)
        acceptance["brief"] = dict(brief_dict)
        task.acceptance = acceptance
        save_task = getattr(self.rt.tasks, "save", None)
        if callable(save_task):
            save_task(task)
        role_prompt = render_roles_prompt(roles)

        if task.mode != TaskMode.SOLO:
            self._reply_direct(
                job,
                f"任务 {task.task_id} 是旧的 Team 任务；旧 Team 模式已移除，"
                "不能继续它。请重新提交为一个新任务；"
                "如果要停止它，直接说停止。",
                task.task_id,
            )
            return "", []

        if task.status == TaskStatus.COMPLETED:
            if decision.intent != FrontIntent.REWORK:
                self._reply_direct(
                    job,
                    f"任务 {task.task_id} 已经完成了；"
                    "需要修改的话告诉我改什么。",
                    task.task_id,
                )
                return "", []
            action = "rework"
        elif task.is_open:
            action = "resume"
        else:
            self._reply_direct(
                job,
                f"任务 {task.task_id} 当前是 {task.status}，不能再继续或返工。",
                task.task_id,
            )
            return "", []

        leader = str(
            getattr(task, "contractor", "") or task.creator or "").strip()
        if not leader:
            self._reply_direct(
                job,
                f"任务 {task.task_id} 没有可用的执行 Agent，无法继续。",
                task.task_id,
            )
            return "", []
        if not self._acquire_preferred_worker(job, leader):
            return "", []
        members: List[str] = []

        job.leader = leader
        job.members = []
        job.task_id = task.task_id
        self._bind_agent(leader, job, "WORKER")
        self._bind_task_to_agents([leader], task.task_id)
        self._set_job(job, JobStatus.RUNNING)

        if decision.reply:
            self._message(
                "front", decision.reply,
                job_id=job.job_id, task_id=task.task_id,
                duration_ms=self._job_duration_ms(job),
                thinking=job.front_thinking)
        rework_scope = str(
            getattr(decision, "rework_scope", "") or "enhance").strip().lower()
        if rework_scope not in ("fix", "enhance", "redesign"):
            rework_scope = "enhance"
        instruction = str(
            brief_dict.get("task_text") or job.human_text).strip()
        if action == "rework":
            turn = int(getattr(task, "iteration", 1) or 1) + 1
            # Reopen 不覆盖旧历史；Task description 只追加本轮**执行说明**。
            # Human 原话 / Front 建议在 acceptance["brief"] 中分层保存。
            task.description = (
                f"{task.description}\n\n返工要求（第 {turn} 轮）：\n"
                f"{instruction}")
            if callable(save_task):
                save_task(task)
            self._message(
                "system", f"任务开始第 {turn} 轮返工。",
                job_id=job.job_id, task_id=task.task_id)
            reason = instruction
        else:
            if instruction:
                task.description = (
                    f"{task.description}\n\n续跑要求：\n{instruction}")
                if callable(save_task):
                    save_task(task)
            self._message(
                "system",
                f"任务 {task.task_id} 之前中断了，从现有状态继续。",
                job_id=job.job_id, task_id=task.task_id)
            reason = ""

        # 返工（rework）与中断续跑（follow_up / resume）：
        # 如果这个任务曾经发起过工作讨论，已关闭则重新打开；
        # 没有讨论区时不预创建，仍由 Agent 后续按需发起。
        if self.discussion_service is not None:
            try:
                existing_thread = self.discussion_service.get_thread_for_task(
                    task.task_id)
                if existing_thread is not None:
                    self.discussion_service.reopen_task_thread(task.task_id)
            except Exception:                                 # noqa: BLE001
                logger.warning("任务讨论区重新打开失败：%s", task.task_id,
                               exc_info=True)

        checkpoint = self._read_checkpoint(task.task_id)
        if checkpoint is None:
            rounds = self._rounds(task.task_id)
            if rounds:
                checkpoint = checkpoint_from_rounds(
                    task.task_id, rounds,
                    iteration=int(getattr(task, "iteration", 1) or 1),
                    status=str(task.status or ""),
                    files=self._workspace_files(task))
        resume_context = (
            checkpoint.render() if checkpoint is not None else "")
        if self._pi_enabled(leader):
            runner = self._pi_runner(
                task,
                round_sink=lambda payload: self._record_round(
                    task.task_id, payload),
                should_stop=lambda: job.cancelled,
                role_prompt=role_prompt,
                role=role,
                roles=roles,
                role_ids=role_ids)
        else:
            task_directory = self._task_directory(task)
            runner = BuiltinWorkRuntime(
                self.rt, task,
                task_directory=task_directory,
                workdir=Path(task_directory.workdir),
                project_lock_manager=self.project_locks,
                brief=brief_dict,
                max_read_only_turns=self.max_read_only_turns,
                cognitive_budget=self.cognitive_budget,
                compact_remaining_percent=(
                    self.builtin_compact_remaining_percent),
                timeout_seconds=self._pi_timeout(),
                resume_context=resume_context,
                role_prompt=role_prompt,
                role_ids=role_ids,
                agent_unavailable_reason_fn=(
                    self._life_agent_unavailable_reason),
                should_stop=lambda: job.cancelled,
                round_sink=lambda payload: self._record_round(
                    task.task_id, payload),
                stream_callback=self._task_stream_callback(
                    task.task_id, leader),
                **self._discussion_runtime_kwargs(task),
                dependency_service=self.dependency_service,
            )
        if action == "rework":
            if isinstance(runner, PiWorkRuntime):
                result = runner.reopen_and_run(
                    reason=reason, rework_scope=rework_scope)
            else:
                result = runner.reopen_and_run(reason=reason)
        else:
            result = runner.run()
        if job.cancelled:
            self._finish_cancelled(job, task.task_id)
        else:
            self._finish_work(job, front, task.task_id, result)
        return leader, members

    def _finish_work(
        self,
        job: WorkJob,
        front: Any,
        task_id: str,
        result: Any,
    ) -> None:
        job.tokens = int(getattr(result, "tokens", 0) or 0)
        job.turns = int(getattr(result, "turns", 0) or 0)
        if getattr(result, "waiting_discussion", False):
            thread_id = str(
                getattr(result, "discussion_thread_id", "") or "")
            if not thread_id and self.discussion_service is not None:
                thread = self.discussion_service.get_thread_for_task(task_id)
                if thread:
                    thread_id = str(thread.get("thread_id") or "")
            job.status = JobStatus.WAITING_DISCUSSION
            job.front_intent = "discussion_wait"
            job.summary = "等待讨论回复"
            job.error = ""
            if thread_id:
                with self._lock:
                    self._discussion_waiting[task_id] = thread_id
            self._message(
                "system",
                f"Task {task_id} 的讨论区已发帖，等待回复（{thread_id or '讨论区'}）。",
                job_id=job.job_id, task_id=task_id,
                duration_ms=self._job_duration_ms(job))
            self._write_checkpoint(task_id, result)
            self._touch(job)
            return
        if getattr(result, "waiting_human", False):
            question = dict(getattr(result, "question", None) or {})
            job.status = JobStatus.WAITING_HUMAN
            job.front_intent = "question"
            job.summary = str(question.get("question") or "等待人类回答")
            job.error = ""
            self._message(
                "system",
                "Agent 需要人类确认：" + job.summary,
                job_id=job.job_id, task_id=task_id,
                duration_ms=self._job_duration_ms(job))
            self._write_checkpoint(task_id, result)
            self._touch(job)
            return
        front_cls = front or FrontAgentRuntime
        front_result = front_cls.result_from_work(result)
        # 🔒 Work 结果不是 Front 的 LLM 回复。
        #    当前没有让 Front 重新处理这条结果，所以不能把它标成 front；
        #    用 system 明确表示「系统结果通知」。
        self._message(
            "system",
            front_cls.format_result(front_result),
            job_id=job.job_id, task_id=task_id,
            duration_ms=self._job_duration_ms(job))
        job.summary = front_result.summary or front_result.status
        if result.ok:
            job.status = JobStatus.COMPLETED
            self._close_task_discussion(task_id)
        elif _is_interruption(result.error):
            # 🔒 中断不是失败：Task 保持 IN_PROGRESS，
            #    Human 可以 follow_up 续跑；讨论区暂停（不能发帖/@/设唤醒）。
            job.status = JobStatus.INTERRUPTED
            job.error = result.error or "任务被中断"
            self._pause_task_discussion(task_id)
        else:
            job.status = JobStatus.FAILED
            job.error = result.error or f"Task {task_id} 未完成"
            self._close_task_discussion(task_id)
        self._write_checkpoint(task_id, result)
        self._touch(job)

    def _reply_direct(
        self, job: WorkJob, text: str, task_id: str = "",
    ) -> None:
        self._message(
            "front", text, job_id=job.job_id, task_id=task_id,
            duration_ms=self._job_duration_ms(job),
            thinking=job.front_thinking)
        job.status = JobStatus.DIRECT_REPLY
        job.summary = text
        self._touch(job)

    def _reply_system(
        self, job: WorkJob, text: str, task_id: str = "",
    ) -> None:
        """系统动作结果：不是 Front 的 LLM 回复，不能标成 front。"""
        self._message(
            "system", text, job_id=job.job_id, task_id=task_id,
            duration_ms=self._job_duration_ms(job))
        job.status = JobStatus.DIRECT_REPLY
        job.summary = text
        self._touch(job)

    # ------------------------------------------------------------
    # cancel：真正停止执行中的 Task
    # ------------------------------------------------------------
    def _interrupt_work(self, job: WorkJob, decision: Any) -> None:
        """暂停执行中的 Task：Job 停下，Task 保持 IN_PROGRESS。

        与 cancel 的区别：
            cancel    → Task CANCELLED，不能 follow_up
            interrupt → Task 保持 IN_PROGRESS，可以 follow_up 继续
        """
        task_id = str(getattr(decision, "task_id", "") or "").strip()
        try:
            task = self.rt.tasks.get(task_id)
        except Exception:                                     # noqa: BLE001
            task = None
        if task is None:
            self._reply_direct(
                job, "找不到要中断的任务；它可能已经被清理了。", task_id)
            return
        if task.status == TaskStatus.COMPLETED:
            self._reply_direct(
                job, f"任务 {task.task_id} 已经完成了，不需要中断。",
                task.task_id)
            return
        if not task.is_open:
            self._reply_direct(
                job,
                f"任务 {task.task_id} 当前是 {task.status}，没有在运行。",
                task.task_id,
            )
            return

        # 🔒 第一时间暂停讨论区并取消全部讨论闹钟：不等待 Owner 当前步骤结束，
        #    也不等仍处于 WAITING_DISCUSSION 的 Job 自然退出。
        self._pause_task_discussion(task.task_id)

        target = None
        with self._lock:
            for other in self._jobs.values():
                if other.job_id == job.job_id:
                    continue
                if other.task_id != task.task_id:
                    continue
                if (other.status in _RUNNING_JOB_STATUSES
                        or other.status == JobStatus.WAITING_DISCUSSION):
                    target = other
                    break

        if target is None:
            self._reply_direct(
                job,
                f"任务 {task.task_id} 当前没有在运行（{task.status}），"
                "可以直接告诉我继续。",
                task.task_id,
            )
            return

        target.cancelled = True
        target.stop_mode = "interrupt"
        if target.status == JobStatus.WAITING_DISCUSSION:
            # 等待讨论的 Job 没有协程在跑：立即落为 INTERRUPTED。
            with self._lock:
                target.status = JobStatus.INTERRUPTED
                target.summary = "任务已中断，可以继续"
                target.error = ""
                self._discussion_waiting.pop(task.task_id, None)
                self._touch(target)
                for aid in {target.leader, *list(target.members or [])}:
                    if aid:
                        self._unbind_agent(aid)
            self._write_job_log(target)
            self._notify()
        else:
            self._set_job(target, JobStatus.CANCELLING)
        self._reply_direct(
            job,
            self._front_reply_text(
                decision,
                f"正在中断任务 {task.task_id}。它会在当前步骤结束后停下，"
                "Task 保持 IN_PROGRESS，之后可以继续。"),
            task.task_id,
        )

    def _cancel_work(self, job: WorkJob, decision: Any) -> None:
        task_id = str(getattr(decision, "task_id", "") or "").strip()
        try:
            task = self.rt.tasks.get(task_id)
        except Exception:                                     # noqa: BLE001
            task = None
        if task is None:
            self._reply_direct(
                job, "找不到要停止的任务；它可能已经被清理了。", task_id)
            return
        if task.status == TaskStatus.COMPLETED:
            self._reply_direct(
                job, f"任务 {task.task_id} 已经完成了，不需要停止。",
                task.task_id)
            return
        if not task.is_open:
            self._reply_direct(
                job,
                f"任务 {task.task_id} 当前是 {task.status}，没有在运行。",
                task.task_id,
            )
            return

        if task.status == TaskStatus.OFFERED:
            if is_expired(task):
                try:
                    self.task_offers.expire_due()
                except Exception:                             # noqa: BLE001
                    pass
                self._reply_direct(
                    job,
                    f"任务 {task.task_id} 已过期，冻结预算已退回。",
                    task.task_id,
                )
                return
            result = self.task_offers.cancel_open(
                task.task_id, reason=f"Front: {job.human_text}")
            if result.get("ok"):
                self._reply_direct(
                    job,
                    self._front_reply_text(
                        decision, f"任务 {task.task_id} 已取消，冻结预算已退回。"),
                    task.task_id,
                )
            else:
                self._reply_direct(
                    job,
                    f"任务 {task.task_id} 取消失败："
                    f"{result.get('message') or result.get('code') or '未知原因'}",
                    task.task_id,
                )
            return

        target = None
        with self._lock:
            for other in self._jobs.values():
                if other.job_id == job.job_id:
                    continue
                if other.task_id != task.task_id:
                    continue
                if (other.status in _RUNNING_JOB_STATUSES
                        or other.status == JobStatus.WAITING_DISCUSSION):
                    target = other
                    break

        if target is None:
            if self._mark_task_cancelled(
                    task, reason=f"Human: {job.human_text}"):
                self._reply_direct(
                    job,
                    self._front_reply_text(
                        decision, f"任务 {task.task_id} 已停止。"),
                    task.task_id,
                )
            else:
                self._reply_direct(
                    job,
                    f"任务 {task.task_id} 停止失败，请稍后重试。",
                    task.task_id,
                )
            return

        target.cancelled = True
        target.stop_mode = "cancel"
        if target.status == JobStatus.WAITING_DISCUSSION:
            self._mark_task_cancelled(
                task, reason=f"Human: {job.human_text}")
            with self._lock:
                target.status = JobStatus.CANCELLED
                target.summary = "任务已停止"
                target.error = ""
                self._discussion_waiting.pop(task.task_id, None)
                self._touch(target)
                for aid in {target.leader, *list(target.members or [])}:
                    if aid:
                        self._unbind_agent(aid)
            self._write_job_log(target)
            self._notify()
            self._reply_direct(
                job,
                self._front_reply_text(
                    decision, f"任务 {task.task_id} 已停止。"),
                task.task_id,
            )
            return
        self._set_job(target, JobStatus.CANCELLING)
        self._mark_task_cancelled(
            task, reason=f"Human: {job.human_text}")
        self._reply_direct(
            job,
            self._front_reply_text(
                decision,
                f"正在停止任务 {task.task_id}。已经通知执行中的团队，"
                "他们会在当前步骤结束后停下。"),
            task.task_id,
        )

    def _export_artifacts(self, job: WorkJob, decision: Any) -> None:
        task_id = str(getattr(decision, "task_id", "") or "").strip()
        try:
            task = self.rt.tasks.get(task_id)
        except Exception:                                     # noqa: BLE001
            task = None
        if task is None:
            self._reply_direct(
                job, "找不到这个任务，无法导出产物。", task_id)
            return
        job.task_id = task.task_id
        acceptance = getattr(task, "acceptance", None) or {}
        if isinstance(acceptance, dict) and str(
                acceptance.get("workdir") or "").strip():
            workdir = str(acceptance.get("workdir")).strip()
            reply = str(getattr(decision, "reply", "") or "").strip()
            if reply:
                self._message(
                    "front", reply,
                    job_id=job.job_id, task_id=task.task_id,
                    duration_ms=self._job_duration_ms(job),
                    thinking=job.front_thinking)
            text = f"这个任务的成果直接在工作目录中：\n{workdir}"
            self._reply_direct(job, text, task.task_id)
            job.summary = workdir
            return
        actor = task.creator or (
            task.participants[0] if task.participants else "")
        try:
            exported = export_task_workspace(
                getattr(self.rt, "workspace_gateway", None),
                workspace_id=task.workspace_id or "",
                agent_id=actor,
                task_id=task.task_id,
                dest_root=self.export_root,
                task_meta={
                    "status": task.status,
                    "mode": task.mode,
                    "iteration": task.iteration,
                    "creator": task.creator,
                },
            )
        except ArtifactExportError as exc:
            self._reply_direct(
                job,
                f"产物导出失败：{exc.message}",
                task.task_id,
            )
            return
        except Exception as exc:                              # noqa: BLE001
            self._reply_direct(
                job,
                f"产物导出失败：{type(exc).__name__}: {exc}",
                task.task_id,
            )
            return

        reply = str(getattr(decision, "reply", "") or "").strip()
        if reply:
            self._message(
                "front", reply,
                job_id=job.job_id, task_id=task.task_id,
                duration_ms=self._job_duration_ms(job),
                thinking=job.front_thinking)
        lines = [
            f"产物已从数据库导出到宿主机目录：\n{exported['path']}",
            "",
            f"共 {exported['count']} 个文件：",
        ]
        lines.extend(
            f"- {item['path']}" for item in exported["files"])
        self._reply_direct(job, "\n".join(lines), task.task_id)
        job.summary = exported["path"]

    def _mark_task_cancelled(self, task: Any, *, reason: str) -> bool:
        try:
            if task.status in (
                TaskStatus.CREATED,
                TaskStatus.ACCEPTED,
                TaskStatus.IN_PROGRESS,
            ):
                task.cancel(reason=reason)
            elif task.status in (
                TaskStatus.SUBMITTED, TaskStatus.VERIFIED,
            ):
                task.fail(reason=reason)
            else:
                return False
            self.rt.tasks.save(task)
            self._close_task_discussion(getattr(task, "task_id", ""))
            return True
        except Exception as exc:                              # noqa: BLE001
            self._message(
                "system",
                f"停止任务 {getattr(task, 'task_id', '')} 失败："
                f"{type(exc).__name__}: {exc}",
                task_id=getattr(task, "task_id", ""),
            )
            return False

    def _finish_cancelled(self, job: WorkJob, task_id: str) -> None:
        if job.stop_mode == "interrupt":
            job.status = JobStatus.INTERRUPTED
            job.summary = "任务已中断，可以继续"
            job.error = ""
            self._pause_task_discussion(task_id)
            self._message(
                "system",
                f"任务 {task_id} 已中断；状态保持 IN_PROGRESS，"
                "可以用 follow_up 继续。",
                job_id=job.job_id, task_id=task_id)
            self._touch(job)
            return
        job.status = JobStatus.CANCELLED
        job.summary = "任务已停止"
        job.error = ""
        self._close_task_discussion(task_id)
        self._message(
            "system", f"任务 {task_id} 已停止。",
            job_id=job.job_id, task_id=task_id)
        self._touch(job)

    # ------------------------------------------------------------
    # 状态 / 消息
    # ------------------------------------------------------------
    def state(self) -> Dict[str, Any]:
        with self._lock:
            agents = []
            for aid in self._agent_ids:
                state = self.availability.state(aid)
                role = "FRONT" if aid == self.front_agent else ""
                task = self._agent_tasks.get(aid, {})
                if task:
                    role = task.get("role", "")
                    running_job = self._jobs.get(task.get("job_id"))
                    if (
                        state == "WORKING"
                        and running_job is not None
                        and running_job.status == JobStatus.CANCELLING
                    ):
                        state = "STOPPING"
                agents.append({
                    "agent_id": aid,
                    "name": self._agent_name(aid),
                    "archived": aid in self.archived_agents,
                    "status": state,
                    "role": role,
                    "task_id": task.get("task_id", ""),
                    "has_brain": self._agent_has_brain(aid),
                    "balance": self._economy_balance_value(aid),
                    "currency": self._economy_currency(),
                    "enabled": (
                        aid not in self.disabled_agents
                        and aid not in self.archived_agents
                    ),
                    "thinking": self._thinking_for_agent(aid),
                    "thinking_levels": list(
                        self._agent_thinking_levels(aid)),
                    "life": self._life_policy(aid).to_dict(),
                    "question": self._pending_question(aid),
                })
            jobs = [
                self._jobs[jid].to_dict()
                for jid in reversed(self._job_order[-30:])
                if jid in self._jobs
            ]
            messages = self._merged_messages()
            tasks = self._task_cards()
            activity_unread = 0
            if self.alarm_service is not None:
                activity_unread = self.alarm_service.count_runs(
                    self.front_agent,
                    since=self._activity_seen.get(self.front_agent, ""))
            return {
                "front_agent": self.front_agent,
                "settings": self.settings_dict(),
                "agents": agents,
                "tasks": tasks,
                "jobs": jobs,
                "messages": messages,
                "front_questions": self._front_question_list(),
                "activity_unread": int(activity_unread),
                "front_stream": self.front_stream_snapshot(),
                "agent_streams": self.agent_streams_snapshot(),
                "stream_checkpoints": self.stream_checkpoints_snapshot(
                    limit=10, clip=500),
                "running_jobs": sum(
                    1 for job in self._jobs.values()
                    if job.status in (
                        JobStatus.FRONT_ANALYZING,
                        JobStatus.WAITING_FOR_AGENT,
                        JobStatus.RUNNING,
                        JobStatus.ALARM_RUNNING,
                    )
                ),
            }

    def event_snapshot(self) -> Dict[str, Any]:
        """供 `/api/events` SSE 使用的轻量状态快照（只读、可比较）。"""
        state = self.state()
        pending_questions: List[Dict[str, Any]] = []
        for agent in state.get("agents") or []:
            question = agent.get("question")
            if not isinstance(question, dict):
                continue
            agent_id = str(agent.get("agent_id") or "")
            task_id = str(question.get("task_id") or "")
            asked_at = str(question.get("asked_at") or "")
            question_text = str(question.get("question") or "")
            pending_questions.append({
                "key": "|".join((agent_id, task_id, asked_at, question_text)),
                "agent_id": agent_id,
                "agent_name": str(agent.get("name") or agent_id),
                "task_id": task_id,
                "question": question_text[:300],
            })
        for question in state.get("front_questions") or []:
            if not isinstance(question, dict):
                continue
            question_id = str(question.get("question_id") or "")
            if not question_id:
                continue
            question_text = str(question.get("question") or "")
            pending_questions.append({
                "key": f"front|{question_id}|{question_text}",
                "source": "front",
                "question_id": question_id,
                "agent_id": str(question.get("agent_id") or ""),
                "agent_name": str(
                    question.get("agent_name") or "Front"),
                "task_id": "",
                "question": question_text[:300],
                "options": list(question.get("options") or []),
                "allow_free_text": bool(
                    question.get("allow_free_text", True)),
            })
        jobs = []
        for job in (state.get("jobs") or [])[:12]:
            jobs.append({
                key: job.get(key)
                for key in (
                    "job_id", "status", "task_id", "leader", "summary",
                )
            })
        tasks = []
        for task in (state.get("tasks") or [])[:30]:
            tasks.append({
                key: task.get(key)
                for key in (
                    "task_id", "status", "iteration", "updated_at", "live",
                )
            })
        messages = state.get("messages") or []
        last_message = ""
        if messages:
            last = messages[-1] if isinstance(messages[-1], dict) else {}
            last_message = "|".join(str(part) for part in (
                last.get("message_id") or last.get("id") or "",
                last.get("at") or "",
                str(last.get("text") or "")[:120],
            ))
        with self._lock:
            round_revisions = dict(self._round_revisions)
        return {
            "front_agent": str(state.get("front_agent") or ""),
            "running_jobs": int(state.get("running_jobs") or 0),
            "activity_unread": int(state.get("activity_unread") or 0),
            "pending_questions": pending_questions,
            "jobs": jobs,
            "tasks": tasks,
            "message_count": len(messages),
            "last_message": last_message,
            "round_revisions": round_revisions,
        }

    def task_detail(self, task_id: str) -> Dict[str, Any]:
        """任务卡片点击后的日志数据。"""
        try:
            task = self.rt.tasks.get(task_id)
        except Exception:                                     # noqa: BLE001
            task = None
        if task is None:
            raise ValueError(f"找不到 Task：{task_id}")

        executions = []
        try:
            for record in self.rt.tasks.executions_for(task_id):
                executions.append({
                    "event_type": record.event_type,
                    "from_agent": record.from_agent,
                    "status_after": record.status_after,
                    "created_at": record.created_at,
                    "result": (
                        record.result.to_dict() if record.result else None),
                    "verification": (
                        record.verification.to_dict()
                        if record.verification else None),
                })
        except Exception:                                     # noqa: BLE001
            executions = []

        job = None
        with self._lock:
            for item in self._jobs.values():
                if item.task_id == task_id:
                    job = item.to_dict()
        acceptance = getattr(task, "acceptance", None) or {}
        if not isinstance(acceptance, dict):
            acceptance = {}
        calls = self._llm_summary(task_id)
        environment_requests: List[Dict[str, Any]] = []
        try:
            directory = self._task_directory(task)
            environment_requests = (
                self.dependency_service.list_environment_requests(
                    directory.aieos))
        except Exception:                                     # noqa: BLE001
            environment_requests = []
        return {
            "environment_requests": environment_requests,
            "task": {
                "task_id": task.task_id,
                "status": task.status,
                "mode": task.mode,
                "iteration": task.iteration,
                "creator": task.creator,
                "contractor": task.contractor,
                "participants": list(task.participants or []),
                "budget": (
                    getattr(task.budget, "amount", None)
                    if getattr(task, "budget", None) else None),
                "currency": (
                    getattr(task.budget, "currency", "")
                    if getattr(task, "budget", None) else ""),
                "agreed_price": (
                    getattr(task.agreed_price, "amount", None)
                    if getattr(task, "agreed_price", None) else None),
                "expires_at": str(task.expires_at or ""),
                "workspace_id": task.workspace_id,
                "workdir": str(self._task_directory(task).workdir),
                "role": str(acceptance.get("role") or ""),
                "roles": list(
                    normalize_role_ids(acceptance.get("roles"))
                    or normalize_role_ids(acceptance.get("role"))
                ),
                "work_profile": str(acceptance.get("work_profile") or ""),
                "summary": _task_summary(task, acceptance),
                "description": task.description,
                "created_at": task.created_at,
                "updated_at": task.updated_at,
            },
            "job": job,
            "executions": executions,
            "workspace_files": [],
            "public_memory": self._public_memory_text(task),
            "llm": calls,
            "streams": self.agent_streams_for_task(task_id),
            "rounds": self._rounds(task_id),
            "discussion": self._task_discussion_detail(task_id),
            "messages": [
                message for message in self._messages
                if message.get("task_id") == task_id
            ],
        }

    def _task_discussion_detail(self, task_id: str) -> Optional[Dict[str, Any]]:
        service = self.discussion_service
        if service is None:
            return None
        try:
            thread = service.get_thread_for_task(str(task_id or ""))
            if thread is None:
                return None
            return self._discussion_payload(thread["thread_id"])
        except Exception:                                     # noqa: BLE001
            return None

    def _discussion_payload(self, thread_id: str) -> Optional[Dict[str, Any]]:
        service = self.discussion_service
        if service is None:
            return None
        thread = service.get_thread(thread_id)
        if thread is None:
            return None
        stats = service.post_stats(thread_id)
        return {
            "thread": {**thread, **stats},
            **stats,
            "members": service.list_members(thread_id),
            "posts": service.list_posts(thread_id, after_seq=0, limit=200),
            "rendered": service.render_thread(thread_id, limit_posts=200),
        }

    def _forum_thread_summary(self, thread: Mapping[str, Any]) -> Dict[str, Any]:
        item = dict(thread)
        board = board_of_thread(thread)
        task_id = str(thread.get("task_id") or "")
        task_status = ""
        if board == "work":
            try:
                task = self.rt.tasks.get(task_id) if task_id else None
            except Exception:                                 # noqa: BLE001
                task = None
            if task is not None:
                task_status = str(getattr(task, "status", "") or "")
        service = self.discussion_service
        stats = (
            service.post_stats(str(thread.get("thread_id") or ""))
            if service is not None else {
                "post_count": 0, "max_posts": 0,
                "posts_remaining": 0, "is_full": False,
            }
        )
        item.update({
            "board": board,
            "scope": normalize_scope(thread.get("scope")) or "life",
            "can_post": (
                str(thread.get("status") or "") == "open"
                and not stats["is_full"]),
            "task_status": task_status,
            **stats,
        })
        return item

    def forum_list(self, board: str = "all") -> Dict[str, Any]:
        """讨论区列表：生活区 / 工作区（含暂停/关闭，只读可见）。"""
        service = self.discussion_service
        if service is None:
            return {"ok": True, "board": board or "all", "threads": []}
        key = str(board or "all").strip().lower()
        if key in ("", "all"):
            scope = ""
        else:
            scope = normalize_scope(key)
        threads = service.list_threads(scope=scope, status="", limit=200)
        return {
            "ok": True,
            "board": key if key in ("life", "work") else "all",
            "threads": [self._forum_thread_summary(item) for item in threads],
        }

    def forum_detail(self, thread_id: str) -> Dict[str, Any]:
        """讨论区详情：生活区/工作区任意主题均可只读查看。"""
        service = self.discussion_service
        if service is None:
            return {"ok": False, "error": "forum_unavailable"}
        thread = service.get_thread(thread_id)
        if thread is None:
            return {"ok": False, "error": "thread_not_found"}
        payload = self._discussion_payload(thread_id)
        if payload is None:
            return {"ok": False, "error": "thread_not_found"}
        payload["thread"] = self._forum_thread_summary(thread)
        return {"ok": True, **payload}

    def _checkpoint_path(self, task_id: str) -> Optional[Path]:
        if self.round_log is None:
            return None
        safe = "".join(
            ch for ch in str(task_id or "")
            if ch.isalnum() or ch in ("_", "-", "."))
        root = Path(self.round_log.root).parent / "checkpoints"
        root.mkdir(parents=True, exist_ok=True)
        return root / f"{safe or 'unknown'}.json"

    def _write_checkpoint(self, task_id: str, result: Any) -> None:
        """把这次 run 的事实写成 resume 用的 checkpoint。"""
        path = self._checkpoint_path(task_id)
        if path is None:
            return
        try:
            task = self.rt.tasks.get(task_id)
        except Exception:                                     # noqa: BLE001
            task = None
        rounds = self._rounds(task_id)
        files: List[Dict[str, Any]] = []
        checkpoint = checkpoint_from_rounds(
            task_id,
            rounds,
            iteration=int(getattr(task, "iteration", 1) or 1),
            status=str(getattr(task, "status", "") or ""),
            error=str(getattr(result, "error", "") or ""),
            files=files,
        )
        if not checkpoint.summary:
            checkpoint.summary = str(getattr(result, "summary", "") or "")
        try:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(checkpoint_dumps(checkpoint), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    def _read_checkpoint(self, task_id: str) -> Optional[RunCheckpoint]:
        path = self._checkpoint_path(task_id)
        if path is None or not path.is_file():
            return None
        try:
            return RunCheckpoint.from_dict(
                json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            return None

    def _record_round(self, task_id: str, payload: Dict[str, Any]) -> None:
        if self.round_log is None:
            return
        key = str(task_id or "")
        try:
            self.round_log.append(key, payload)
        except Exception:                                     # noqa: BLE001
            return
        with self._lock:
            self._round_revisions[key] = int(
                self._round_revisions.get(key, 0)) + 1

    def _rounds(self, task_id: str) -> List[Dict[str, Any]]:
        if self.round_log is None:
            return []
        try:
            data = self.round_log.read(task_id)
        except Exception:                                     # noqa: BLE001
            return []
        return data if isinstance(data, list) else []

    def _llm_summary(self, task_id: str) -> Dict[str, Any]:
        try:
            row = self.rt.recorder.db.fetchone(
                """
                SELECT COUNT(*) AS calls,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(cache_read_tokens), 0)
                           AS cache_read_tokens,
                       COALESCE(SUM(cache_write_tokens), 0)
                           AS cache_write_tokens,
                       COALESCE(SUM(allowance_usd), 0) AS allowance_usd,
                       COALESCE(SUM(latency_ms), 0) AS latency_ms,
                       COALESCE(SUM(cost_ai), 0) AS cost_ai
                  FROM llm_calls
                 WHERE task_id = ?
                """,
                (str(task_id),),
            )
        except Exception:                                     # noqa: BLE001
            return {"calls": 0, "input_tokens": 0,
                    "output_tokens": 0, "total_tokens": 0,
                    "latency_ms": 0.0,
                    "avg_latency_ms": 0.0, "cost_ai": 0.0,
                    "cache_read_tokens": 0, "cache_write_tokens": 0,
                    "cache_hit_rate": 0.0, "allowance_usd": 0.0}
        if row is None:
            return {"calls": 0, "input_tokens": 0,
                    "output_tokens": 0, "total_tokens": 0,
                    "latency_ms": 0.0,
                    "avg_latency_ms": 0.0, "cost_ai": 0.0,
                    "cache_read_tokens": 0, "cache_write_tokens": 0,
                    "cache_hit_rate": 0.0, "allowance_usd": 0.0}
        def _value(name: str) -> Any:
            try:
                return row[name]
            except (KeyError, IndexError):
                return 0

        calls = int(row["calls"] or 0)
        latency_ms = round(float(row["latency_ms"] or 0), 1)
        input_tokens = int(row["input_tokens"] or 0)
        cache_read = int(_value("cache_read_tokens") or 0)
        cache_write = int(_value("cache_write_tokens") or 0)
        # 🔒 `input_tokens` 来自 `prompt_tokens`，已经包含 cache_read /
        #    cache_write（DeepSeek 与 OpenCode 实测如此）。
        #    命中率的分母就是它；不能再加一次 cache_read，
        #    否则 98% 会被算成 49%。
        cache_hit_rate = (
            min(1.0, cache_read / input_tokens)
            if input_tokens else 0.0)
        output_tokens = int(row["output_tokens"] or 0)
        return {
            "calls": calls,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "cache_hit_rate": round(cache_hit_rate, 4),
            "allowance_usd": round(float(_value("allowance_usd") or 0), 6),
            "latency_ms": latency_ms,
            "avg_latency_ms": (
                round(latency_ms / calls, 1) if calls else 0.0),
            "cost_ai": round(float(row["cost_ai"] or 0), 4),
        }

    def _workspace_files(self, task: Any) -> List[Dict[str, Any]]:
        """不再跟踪变更文件 / 交付清单。"""
        return []

    def _public_memory_text(self, task: Any) -> str:
        service = getattr(self.rt, "public_working_memory", None)
        if service is None:
            return ""
        try:
            return service.render(task.task_id, task.creator)
        except Exception:                                     # noqa: BLE001
            return ""

    def _load_archived_tasks(self) -> Dict[str, str]:
        if self._archive_path is None or not self._archive_path.is_file():
            return {}
        try:
            raw = json.loads(
                self._archive_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            str(task_id): str(at or "")
            for task_id, at in raw.items()
            if str(task_id).strip()
        }

    def _save_archived_tasks(self) -> None:
        if self._archive_path is None:
            return
        try:
            self._archive_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._archive_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self._archived_tasks, ensure_ascii=False, indent=2),
                encoding="utf-8")
            tmp.replace(self._archive_path)
        except OSError:
            pass

    def archive_task(self, task_id: str) -> Dict[str, Any]:
        key = str(task_id or "").strip()
        task = self.rt.tasks.get(key) if key else None
        if task is None:
            raise ValueError(f"找不到 Task：{task_id}")
        if self._is_live(key):
            raise ValueError("任务正在运行，不能归档；请先停止任务")
        self._archived_tasks[key] = _now()
        self._save_archived_tasks()
        return {"ok": True, "task_id": key, "archived": True}

    def unarchive_task(self, task_id: str) -> Dict[str, Any]:
        key = str(task_id or "").strip()
        if self.rt.tasks.get(key) is None:
            raise ValueError(f"找不到 Task：{task_id}")
        self._archived_tasks.pop(key, None)
        self._save_archived_tasks()
        return {"ok": True, "task_id": key, "archived": False}

    def delete_task(self, task_id: str) -> Dict[str, Any]:
        key = str(task_id or "").strip()
        task = self.rt.tasks.get(key) if key else None
        if task is None:
            raise ValueError(f"找不到 Task：{task_id}")
        if self._is_live(key):
            raise ValueError("任务正在运行，不能删除；请先停止任务")
        terminal = {
            TaskStatus.COMPLETED, TaskStatus.CANCELLED,
            TaskStatus.REJECTED, TaskStatus.EXPIRED, TaskStatus.FAILED,
        }
        if task.status not in terminal:
            raise ValueError(
                f"只有已结束的 Task 可以删除；当前是 {task.status}")
        deleted = self.rt.tasks.delete_task(key)
        try:
            directory = self.task_directories.for_task(key)
            shutil.rmtree(directory.root, ignore_errors=True)
        except (OSError, ValueError):
            pass
        self._archived_tasks.pop(key, None)
        self._save_archived_tasks()
        return {"ok": True, "task_id": key, "deleted": bool(deleted)}

    def _task_cards(self) -> List[Dict[str, Any]]:
        cards = []
        try:
            tasks = self.rt.tasks.list_tasks(limit=30)
        except Exception:                                     # noqa: BLE001
            tasks = []
        # 最近更新的在前
        tasks = sorted(
            tasks, key=lambda t: getattr(t, "updated_at", ""), reverse=True)
        live = self._live_task_ids()
        for task in tasks:
            status = task.status
            if (task.is_open and task.status != TaskStatus.OFFERED
                    and task.task_id not in live):
                status = "INTERRUPTED"
            acceptance = getattr(task, "acceptance", None)
            if not isinstance(acceptance, dict):
                acceptance = {}
            budget = getattr(task, "budget", None)
            members = list(getattr(task, "participants", None) or [])
            contractor = str(getattr(task, "contractor", "") or "")
            if contractor and contractor not in members:
                members.append(contractor)
            cards.append({
                "task_id": task.task_id,
                "status": status,
                "mode": task.mode,
                "iteration": task.iteration,
                "summary": _task_summary(task, acceptance),
                "description": (task.description or "")[:300],
                "leader": contractor or task.creator,
                "creator": task.creator,
                "contractor": contractor,
                "members": members,
                "budget": getattr(budget, "amount", None),
                "currency": getattr(budget, "currency", ""),
                "agreed_price": (
                    getattr(task.agreed_price, "amount", None)
                    if getattr(task, "agreed_price", None) else None),
                "expires_at": str(getattr(task, "expires_at", "") or ""),
                "front_mode": str(acceptance.get("front_mode") or ""),
                "workdir": str(
                    acceptance.get("workdir")
                    or self.task_directories.default_workdir),
                "updated_at": task.updated_at,
                "archived": task.task_id in self._archived_tasks,
                "live": self._is_live(task.task_id),
            })
        return cards

    def _live_task_ids(self) -> set:
        with self._lock:
            return {
                job.task_id for job in self._jobs.values()
                if job.task_id and (
                    job.status in _RUNNING_JOB_STATUSES
                    or job.status == JobStatus.QUEUED)
            }

    def _is_live(self, task_id: str) -> bool:
        return str(task_id) in self._live_task_ids()

    def _task_refs(self):
        active, completed = [], []
        try:
            tasks = self.rt.tasks.list_tasks(limit=50)
        except Exception:                                     # noqa: BLE001
            return active, completed
        live = self._live_task_ids()
        for task in tasks:
            # 归档 = 从 Front / UI 的默认上下文隐藏。
            # 否则 Front 会把一个用户在界面上看不到的 Task 当成
            # “可继续”对象（例如已归档的 INTERRUPTED 任务）。
            if task.task_id in self._archived_tasks:
                continue
            # Solo 模式不把旧的 TEAM 任务当作可继续 / 可返工的对象；
            # 它们只保留在任务卡片里作为历史。
            if task.mode != TaskMode.SOLO:
                continue
            ref = {
                "task_id": task.task_id,
                "status": task.status,
                "summary": (task.description or "")[:300],
            }
            if task.status == TaskStatus.COMPLETED:
                completed.append(ref)
            elif task.status == TaskStatus.OFFERED:
                ref["open"] = True
                active.append(ref)
            elif task.is_open:
                if task.task_id not in live:
                    # 状态仍是 IN_PROGRESS，但没有 Job 在跑（例如进程重启、
                    # 上一轮失败）。不能把它说成「正在处理中」。
                    ref["status"] = "INTERRUPTED"
                active.append(ref)
        return active, completed

    def _conversation(self, job: WorkJob) -> List[Dict[str, str]]:
        """最近 Human / Front 对话；不包含当前这条 Human 输入。"""
        with self._lock:
            items = self._merged_messages()
        out: List[Dict[str, str]] = []
        for item in items:
            role = str(item.get("role") or "")
            if role not in ("human", "front"):
                continue
            if role == "human" and item.get("job_id") == job.job_id:
                continue
            text = str(item.get("text") or "").strip()
            if text:
                out.append({"role": role, "text": text})
        return out[-12:]

    def _message(
        self,
        role: str,
        text: str,
        *,
        job_id: str = "",
        task_id: str = "",
        duration_ms: Optional[int] = None,
        thinking: Optional[Dict[str, Any]] = None,
        retryable: bool = False,
        message_id: str = "",
    ) -> None:
        if role == "front" and self.human_gateway is not None:
            mirrored = self._mirror_front_message(
                text, job_id=job_id, task_id=task_id)
            if mirrored:
                message_id = mirrored
        with self._lock:
            self._messages.append({
                "role": role,
                "text": str(text),
                "job_id": job_id,
                "task_id": task_id,
                "message_id": str(message_id or ""),
                "duration_ms": (
                    max(0, int(duration_ms))
                    if duration_ms is not None else None),
                "thinking": (
                    dict(thinking) if isinstance(thinking, dict) else None),
                "retryable": bool(retryable),
                "at": _now(),
            })

    def _mirror_front_message(
        self, text: str, *, job_id: str, task_id: str,
    ) -> str:
        with self._lock:
            job = self._jobs.get(str(job_id)) if job_id else None
            conversation_id = (
                getattr(job, "conversation_id", "") if job else "")
            reply_to = (
                getattr(job, "human_message_id", "") if job else "")
        if not conversation_id:
            conversation_id = self.human_gateway.conversation_id(
                self.front_agent)
        try:
            return self.human_gateway.send_front_reply(
                text,
                front_agent=self.front_agent,
                job_id=job_id,
                task_id=task_id,
                reply_to=reply_to,
                conversation_id=conversation_id,
            )
        except Exception as exc:                              # noqa: BLE001
            logger.warning("Front 回复写入 Human Gateway 失败：%s", exc)
            return ""

    def _journal_messages(self) -> list[Dict[str, Any]]:
        if self.human_gateway is None:
            return []
        try:
            return self.human_gateway.journal_messages(
                front_agent=self.front_agent, limit=200)
        except Exception as exc:                              # noqa: BLE001
            logger.warning("读取 Human Gateway Journal 失败：%s", exc)
            return []

    def _merged_messages(self) -> list[Dict[str, Any]]:
        base = list(self._messages[-100:])
        seen = {
            str(item.get("message_id") or "")
            for item in base
            if item.get("message_id")
        }
        for item in self._journal_messages():
            message_id = str(item.get("message_id") or "")
            if message_id and message_id in seen:
                continue
            base.append(item)
            if message_id:
                seen.add(message_id)
        base.sort(key=lambda item: str(item.get("at") or ""))
        return base[-100:]

    @staticmethod
    def _front_reply_text(decision: Any, fallback: str) -> str:
        """有 Front 自己的回复就用它；没有才用控制面事实。"""
        text = str(getattr(decision, "reply", "") or "").strip()
        return text or fallback

    @staticmethod
    def _job_duration_ms(job: WorkJob) -> int:
        """从 Human 提交到 Front 回复的真实耗时。"""
        return _duration_ms(job.created_at, _now())

    def _set_job(self, job: WorkJob, status: str) -> None:
        with self._lock:
            job.status = status
            self._touch(job)
        self._write_job_log(job)

    def _touch(self, job: WorkJob) -> None:
        job.updated_at = _now()

    def _write_job_log(self, job: WorkJob) -> None:
        """
        把一次 UI Job 的可见日志写到 `log_dir/<job_id>.json`。

        🔒 只保存已经发生的事实：job / messages。
           Task 的详细执行链仍在 DB，由 Task 卡片按需读取。
        """
        if self.log_dir is None:
            return
        try:
            with self._lock:
                messages = [
                    message for message in self._messages
                    if message.get("job_id") == job.job_id
                ]
                payload = {
                    "job": job.to_log_dict(),
                    "messages": messages,
                }
            self.log_dir.mkdir(parents=True, exist_ok=True)
            (self.log_dir / f"{job.job_id}.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _fail(self, job: WorkJob, message: str) -> None:
        with self._lock:
            job.status = JobStatus.FAILED
            job.error = str(message)
            self._touch(job)
            self._message(
                "system", f"任务失败：{message}", job_id=job.job_id)
        self._write_job_log(job)

    def _interrupt_front(self, job: WorkJob, message: str) -> None:
        """Front 调用失败：可重试，不伪装成 clarify，也不创建 Task。"""
        with self._lock:
            job.status = JobStatus.INTERRUPTED
            job.error = str(message)
            job.retryable = True
            self._touch(job)
            self._message(
                "front",
                "这次 Front 调用失败了，没有创建任务。可以点重试，或把需求再发一次。\n\n"
                f"原因：{message}",
                job_id=job.job_id,
                duration_ms=job.front_ms,
                thinking=job.front_thinking,
                retryable=True,
            )
        self._write_job_log(job)

    def retry(self, job_id: str) -> str:
        """用同一个 Human 输入重试一次 Front 调用。"""
        with self._lock:
            old = self._jobs.get(str(job_id))
            if old is None:
                raise ValueError(f"找不到 Job：{job_id}")
            if not old.retryable and old.status not in (
                    JobStatus.INTERRUPTED, JobStatus.FAILED):
                raise ValueError("这个 Job 当前不需要重试")
            text = str(old.human_text or "").strip()
        if not text:
            raise ValueError("原 Job 没有可重试的输入")
        return self.submit(text)

    def _bind_agent(self, aid: str, job: WorkJob, role: str) -> None:
        with self._lock:
            self._agent_tasks[aid] = {
                "task_id": job.task_id,
                "job_id": job.job_id,
                "role": role,
            }

    def _bind_task_to_agents(self, agents: List[str], task_id: str) -> None:
        with self._lock:
            for aid in agents:
                if aid in self._agent_tasks:
                    self._agent_tasks[aid]["task_id"] = task_id

    def _unbind_agent(self, aid: str) -> None:
        with self._lock:
            self._agent_tasks.pop(aid, None)

    def _ensure_wake_pool(self) -> WakePool:
        if self._wake_pool is None:
            self._wake_pool = WakePool(
                max_concurrency=self.wake_max_concurrency,
                thread_name_prefix="aieos-wake",
            )
        return self._wake_pool

    def _init_alarms(self) -> None:
        """V1：单进程内启动一个 deadline-driven AlarmScheduler。"""
        if not self.alarms_enabled:
            return
        economy = getattr(self.rt, "economy", None)
        db = getattr(economy, "db", None)
        if db is None:
            logger.warning("AlarmScheduler 未启动：Runtime 没有数据库")
            return
        if self.front_agent not in self._activity_seen:
            # 第一次启用 Activity：历史记录不算「未读」，从这一刻开始计。
            self._activity_seen[self.front_agent] = _now()
            self._persist_settings()
        coordinator = self._ensure_wake_pool()
        service = AlarmService(
            AlarmStore(db),
            self._alarm_dispatcher,
            min_interval_seconds=self.alarm_min_interval_seconds,
            max_active_per_agent=self.alarm_max_active_per_agent,
            task_status_fn=self._alarm_task_status,
            guard_max_per_agent=self.alarm_guard_max_per_agent,
            guard_max_total=self.alarm_guard_max_total,
            coordinator=coordinator,
        )
        self._alarm_dispatcher.register(
            self.front_agent,
            FrontWakeupHandler(self.run_front_wakeup),
        )
        self.alarm_service = service
        # 先在当前线程完成讨论钩子/生活循环闹钟的写入，再启动后台线程，
        # 避免内存库测试或共享连接上与 Life 扫描线程并发争用事务。
        self._bind_discussion_hooks()
        self._sync_life_cycle_alarms()
        # Life 唤醒服务需要在 AlarmService 启动前注册 Worker handler。
        self._init_life_wake()
        self._register_life_alarm_handlers()
        service.start()

    def _life_policy(self, agent_id: str) -> LifePolicy:
        key = str(agent_id or "").strip()
        if key in self._life_policy_cache:
            return self._life_policy_cache[key]
        resolved = getattr(self.rt, "resolved_config", None)
        if resolved is None or not key:
            policy = LifePolicy()
        else:
            try:
                raw = getattr(resolved.agent(key), "raw", None) or {}
            except Exception:                                 # noqa: BLE001
                raw = {}
            block = raw.get("life") if isinstance(raw, Mapping) else None
            policy = LifePolicy.from_raw(block)
        self._life_policy_cache[key] = policy
        return policy

    def _life_tools(self) -> LifeTools:
        """组合 Life 层的只读任务视图 + 私有空间/记忆动作。

        🔒 任务只读；私有空间/记忆走既有 Service；这里只做参数校验和裁剪。
        """
        def _agent_workspace(agent_id: str) -> Any:
            agent = self._agent(agent_id)
            return getattr(agent, "workspace", None)

        def _read_json(path: Path) -> Any:
            try:
                return json.loads(Path(path).read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                return None

        def _task_error(task: Any) -> str:
            try:
                directory = self._task_directory(task)
                state = _read_json(
                    directory.aieos / "work_state.json") or {}
                error = str(state.get("last_error") or "")
                if not error:
                    checkpoint = self._read_checkpoint(task.task_id)
                    if checkpoint is not None:
                        error = str(checkpoint.error or "")
                return clip_text(error, 300)
            except Exception:                                 # noqa: BLE001
                return ""

        def _own_task(agent_id: str, task_id: str) -> Any:
            try:
                task = self.rt.tasks.get(str(task_id or ""))
            except Exception:                                 # noqa: BLE001
                task = None
            if task is None or not task.is_participant(agent_id):
                return None
            return task

        def recent_tasks(
            agent_id: str, limit: int,
        ) -> List[Dict[str, Any]]:
            try:
                tasks = self.rt.tasks.list_tasks(limit=200)
            except Exception:                                 # noqa: BLE001
                return []
            own = [task for task in tasks
                   if task.is_participant(agent_id)]
            own.sort(
                key=lambda task: str(
                    getattr(task, "updated_at", "") or ""),
                reverse=True)
            out: List[Dict[str, Any]] = []
            for task in own[:max(1, min(int(limit or 5), 10))]:
                out.append({
                    "task_id": task.task_id,
                    "status": task.status,
                    "iteration": task.iteration,
                    "updated_at": task.updated_at,
                    "description": clip_text(task.description, 160),
                    "last_error": _task_error(task),
                })
            return out

        def open_tasks(
            agent_id: str, limit: int = 20,
        ) -> List[Dict[str, Any]]:
            return self._list_open_tasks(agent_id, limit)

        def claim_task(agent_id: str, task_id: str) -> Dict[str, Any]:
            return self._claim_open_task(agent_id, task_id)

        def task_inspect(
            agent_id: str, task_id: str,
        ) -> Dict[str, Any]:
            task = _own_task(agent_id, task_id)
            if task is None:
                return {
                    "ok": False, "code": "not_participant",
                    "message": "这个任务不存在，或你不在参与方中",
                }
            directory = self._task_directory(task)
            state = _read_json(directory.aieos / "work_state.json") or {}
            acceptance = getattr(task, "acceptance", None) or {}
            if not isinstance(acceptance, Mapping):
                acceptance = {}
            criteria = acceptance.get("criteria") or []
            if not isinstance(criteria, list):
                criteria = [criteria]
            rounds: List[Dict[str, Any]] = []
            for item in self._rounds(task.task_id)[-5:]:
                if not isinstance(item, Mapping):
                    continue
                errors = []
                for segment in item.get("segments") or []:
                    if (isinstance(segment, Mapping)
                            and segment.get("error")):
                        errors.append(clip_text(segment.get("error"), 300))
                rounds.append({
                    "round": item.get("round"),
                    "phase": item.get("phase"),
                    "tokens": item.get("tokens"),
                    "latency_ms": item.get("latency_ms"),
                    "summary": clip_text(
                        round_summary_text(item), 600),
                    "errors": errors[:3],
                })
            checkpoint_data: Any = None
            checkpoint = self._read_checkpoint(task.task_id)
            if checkpoint is not None:
                checkpoint_data = checkpoint.to_dict()
                checkpoint_data["summary"] = clip_text(
                    checkpoint_data.get("summary"), 1000)
                checkpoint_data["error"] = clip_text(
                    checkpoint_data.get("error"), 600)
                checkpoint_data["files"] = list(
                    checkpoint_data.get("files") or [])[:20]
            return {
                "ok": True,
                "task": {
                    "task_id": task.task_id,
                    "status": task.status,
                    "live": self._is_live(task.task_id),
                    "iteration": task.iteration,
                    "creator": task.creator,
                    "contractor": task.contractor,
                    "participants": list(task.participants or []),
                    "updated_at": task.updated_at,
                    "description": clip_text(task.description, 2000),
                    "acceptance": {
                        "workdir": str(directory.workdir),
                        "front_mode": acceptance.get("front_mode"),
                        "role": acceptance.get("role"),
                        "roles": list(
                            normalize_role_ids(acceptance.get("roles"))
                            or normalize_role_ids(acceptance.get("role"))
                        ),
                        "work_profile": acceptance.get("work_profile"),
                        "criteria": [
                            clip_text(item, 300)
                            for item in criteria[:3]
                        ],
                    },
                },
                "workspace": {
                    "workdir": str(directory.workdir),
                    "work_state": {
                        key: state.get(key)
                        for key in (
                            "phase", "status", "last_error",
                            "open_issues", "updated_at",
                        )
                    },
                    "work_history": list(
                        state.get("history") or [])[-5:],
                },
                "rounds": rounds,
                "checkpoint": checkpoint_data,
            }

        def task_files(
            agent_id: str, task_id: str,
        ) -> Dict[str, Any]:
            task = _own_task(agent_id, task_id)
            if task is None:
                return {
                    "ok": False, "code": "not_participant",
                    "message": "这个任务不存在，或你不在参与方中",
                }
            directory = self._task_directory(task)
            return list_task_files(directory.workdir)

        def task_read(
            agent_id: str, task_id: str, path: str,
            start_line: int, max_lines: int,
        ) -> Dict[str, Any]:
            task = _own_task(agent_id, task_id)
            if task is None:
                return {
                    "ok": False, "code": "not_participant",
                    "message": "这个任务不存在，或你不在参与方中",
                }
            directory = self._task_directory(task)
            return read_text_slice(
                directory.workdir, path,
                start_line=start_line, max_lines=max_lines)

        def web_search(
            agent_id: str, query: str, count: int,
            need_content: bool, ori_question: str,
        ) -> Dict[str, Any]:
            try:
                result = self.web_search(
                    agent_id, query, count=count,
                    need_content=need_content,
                    ori_question=ori_question)
                return {"ok": True, **result}
            except Exception as exc:                          # noqa: BLE001
                return {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }

        def web_fetch(agent_id: str, url: str) -> Dict[str, Any]:
            try:
                result = self.web_fetch(agent_id, url)
                return {"ok": True, **result}
            except Exception as exc:                          # noqa: BLE001
                return {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }

        def private_list(agent_id: str) -> Dict[str, Any]:
            workspace = _agent_workspace(agent_id)
            if workspace is None:
                return {"ok": False, "code": "no_private_workspace",
                        "message": "没有私有空间"}
            return list_private(workspace)

        def private_read(
            agent_id: str, path: str, start_line: int, max_lines: int,
        ) -> Dict[str, Any]:
            workspace = _agent_workspace(agent_id)
            if workspace is None:
                return {"ok": False, "code": "no_private_workspace",
                        "message": "没有私有空间"}
            return read_text_slice(
                workspace.root, path,
                start_line=start_line, max_lines=max_lines)

        def private_write(
            agent_id: str, path: str, content: Any,
        ) -> Dict[str, Any]:
            workspace = _agent_workspace(agent_id)
            if workspace is None:
                return {"ok": False, "code": "no_private_workspace",
                        "message": "没有私有空间"}
            return write_private(workspace, path, content)

        def private_delete(agent_id: str, path: str) -> Dict[str, Any]:
            workspace = _agent_workspace(agent_id)
            if workspace is None:
                return {"ok": False, "code": "no_private_workspace",
                        "message": "没有私有空间"}
            return delete_private(workspace, path)

        def short_term_service() -> Any:
            return getattr(self.rt, "private_short_term_memory", None)

        def long_term_service() -> Any:
            return getattr(self.rt, "private_long_term_memory", None)

        def short_term_render(agent_id: str) -> str:
            service = short_term_service()
            if service is None:
                return ""
            return service.render(agent_id)

        def long_term_render(agent_id: str) -> str:
            service = long_term_service()
            if service is None:
                return ""
            return service.render_top(agent_id)

        def short_term_read(agent_id: str) -> Dict[str, Any]:
            service = short_term_service()
            if service is None:
                return {"ok": False, "code": "memory_disabled",
                        "message": "短期记忆服务未启用"}
            memory = service.read(agent_id)
            return {"ok": True, "memory": memory.to_dict()}

        def short_term_add(
            agent_id: str, summary: str, architecture: str,
            notable: str, importance: int,
        ) -> Dict[str, Any]:
            service = short_term_service()
            if service is None:
                return {"ok": False, "code": "memory_disabled",
                        "message": "短期记忆服务未启用"}
            entry = service.add(
                agent_id, summary=summary,
                architecture=architecture, notable=notable,
                importance=importance)
            memory = service.read(agent_id)
            return {
                "ok": True, "entry": entry.to_dict(),
                "memory": memory.to_dict(),
            }

        def short_term_update(
            agent_id: str, expected_revision: int, entry_id: str,
            summary: Any, architecture: Any, notable: Any,
            importance: Any, remove: bool,
        ) -> Dict[str, Any]:
            service = short_term_service()
            if service is None:
                return {"ok": False, "code": "memory_disabled",
                        "message": "短期记忆服务未启用"}
            memory = service.update(
                agent_id,
                expected_revision=int(expected_revision),
                entry_id=entry_id,
                summary=summary,
                architecture=architecture,
                notable=notable,
                importance=importance,
                remove=bool(remove))
            return {"ok": True, "memory": memory.to_dict()}

        def short_term_reinforce(
            agent_id: str, expected_revision: int, entry_id: str,
            reason: str,
        ) -> Dict[str, Any]:
            service = short_term_service()
            if service is None:
                return {"ok": False, "code": "memory_disabled",
                        "message": "短期记忆服务未启用"}
            memory = service.reinforce(
                agent_id,
                expected_revision=int(expected_revision),
                entry_id=entry_id,
                reason=reason)
            return {"ok": True, "memory": memory.to_dict()}

        def long_term_search(
            agent_id: str, query: str,
        ) -> Dict[str, Any]:
            service = long_term_service()
            if service is None:
                return {"ok": False, "code": "memory_disabled",
                        "message": "长期记忆服务未启用"}
            entries = service.search(agent_id, query)
            return {
                "ok": True,
                "entries": [entry.to_dict() for entry in entries],
            }

        def long_term_read(
            agent_id: str, entry_id: str,
        ) -> Dict[str, Any]:
            service = long_term_service()
            if service is None:
                return {"ok": False, "code": "memory_disabled",
                        "message": "长期记忆服务未启用"}
            data = service.read(agent_id, entry_id)
            return {"ok": True, **data}

        def long_term_consolidate(
            agent_id: str, expected_revision: int, summary: str,
            tasks: List[Any], events: List[Any],
            short_term_entry_ids: List[Any],
        ) -> Dict[str, Any]:
            service = long_term_service()
            if service is None:
                return {"ok": False, "code": "memory_disabled",
                        "message": "长期记忆服务未启用"}
            entry, remaining = service.consolidate(
                agent_id, task_id="",
                expected_revision=int(expected_revision),
                summary=summary,
                tasks=list(tasks or []),
                events=list(events or []),
                short_term_entry_ids=list(
                    short_term_entry_ids or []))
            return {
                "ok": True,
                "entry": entry.to_dict(),
                "short_term_memory": remaining.to_dict(),
            }

        def forum_list(agent_id: str, limit: int = 10) -> Dict[str, Any]:
            """旧名兼容：列出生活区开放主题。"""
            service = self.discussion_service
            if service is None:
                return {"ok": False, "error": "forum_unavailable"}
            try:
                threads = service.list_threads(
                    scope="life", status="open",
                    limit=max(1, min(int(limit or 10), 30)))
            except Exception as exc:                          # noqa: BLE001
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            items = []
            for item in threads:
                stats = service.post_stats(str(item.get("thread_id") or ""))
                items.append({
                    "thread_id": item.get("thread_id"),
                    "title": item.get("title"),
                    "owner_agent": item.get("owner_agent"),
                    "updated_at": item.get("updated_at"),
                    "board": "life",
                    "scope": "life",
                    "status": item.get("status") or "open",
                    "can_post": (
                        str(item.get("status") or "open") == "open"
                        and not stats["is_full"]),
                    **stats,
                })
            return {"ok": True, "threads": items}

        def forum_read(
            agent_id: str, thread_id: str, limit: int = 30,
        ) -> Dict[str, Any]:
            service = self.discussion_service
            if service is None:
                return {"ok": False, "error": "forum_unavailable"}
            thread = service.get_thread(str(thread_id or ""))
            if thread is None:
                return {"ok": False, "error": "forum_thread_not_found"}
            stats = service.post_stats(thread["thread_id"])
            return {
                "ok": True,
                "thread": {**thread, **stats},
                **stats,
                "members": service.list_members(thread["thread_id"]),
                "posts": service.list_posts(
                    thread["thread_id"], after_seq=0,
                    limit=max(1, min(int(limit or 30), 100))),
                "rendered": service.render_thread(
                    thread["thread_id"], viewer=agent_id,
                    limit_posts=max(1, min(int(limit or 30), 100))),
            }

        def forum_thread_create(
            agent_id: str, title: str,
        ) -> Dict[str, Any]:
            service = self.discussion_service
            if service is None:
                return {"ok": False, "error": "forum_unavailable"}
            try:
                thread = service.create_life_thread(agent_id, title)
            except Exception as exc:                          # noqa: BLE001
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            return {"ok": True, "thread": thread}

        def forum_post(
            agent_id: str, thread_id: str, content: str,
            mentions: List[str],
        ) -> Dict[str, Any]:
            return discussion_post(
                agent_id, thread_id, content, mentions)

        def discussion_list(
            agent_id: str, limit: int = 20, scope: str = "all",
        ) -> Dict[str, Any]:
            return self._discussion_tool_list(
                agent_id, limit=limit, scope=scope)

        def discussion_read(
            agent_id: str, thread_id: str, limit: int = 30,
        ) -> Dict[str, Any]:
            return self._discussion_tool_read(
                agent_id, thread_id, limit=limit)

        def discussion_post(
            agent_id: str, thread_id: str, content: str,
            mentions: List[str],
        ) -> Dict[str, Any]:
            return self._discussion_tool_post(
                agent_id, thread_id, content, mentions)

        def discussion_create(
            agent_id: str, title: str,
        ) -> Dict[str, Any]:
            return self._discussion_tool_create(agent_id, title)

        # ---- 统一讨论区 / 参与者只读项目工具（供统一唤醒运行时使用） ----
        def discussion_context(agent_id: str) -> Dict[str, Any]:
            return self._discussion_context_for_agent(agent_id)

        def discussion_ack(
            agent_id: str, updates: List[Dict[str, Any]],
        ) -> None:
            self._discussion_ack_for_agent(agent_id, updates)

        def discussion_wake_set(
            agent_id: str, thread_id: str, delay_seconds: Any = None,
            reason: str = "",
        ) -> Dict[str, Any]:
            service = self.discussion_service
            if service is None:
                return {"ok": False, "error": "discussion_unavailable"}
            return service.schedule_self_wake(
                str(thread_id or ""), agent_id, delay_seconds,
                reason=str(reason or ""))

        def discussion_wake_cancel(
            agent_id: str, thread_id: str,
        ) -> Dict[str, Any]:
            service = self.discussion_service
            if service is None:
                return {"ok": False, "error": "discussion_unavailable"}
            return service.cancel_self_wake(
                str(thread_id or ""), agent_id)

        def _project_access(
            agent_id: str, thread_id: str,
        ) -> tuple:
            service = self.discussion_service
            if service is None:
                return None, "", "discussion_unavailable"
            thread = service.get_thread(str(thread_id or ""))
            if thread is None:
                return None, "", "thread_not_found"
            if str(thread.get("scope") or "") != "task":
                return None, "", "no_workdir"
            member = service.get_member(thread["thread_id"], agent_id)
            if member is None or str(member.get("state") or "") != "active":
                return None, "", "not_participant"
            if str(thread.get("status") or "") != "open":
                return None, "", "discussion_not_open"
            task_id = str(thread.get("task_id") or "")
            try:
                task = self.rt.tasks.get(task_id) if task_id else None
            except Exception:                                 # noqa: BLE001
                task = None
            if task is None or not getattr(task, "is_open", False):
                return None, "", "task_not_open"
            workdir = self._discussion_workdir(thread)
            if workdir is None:
                return None, "", "no_workdir"
            return thread, workdir, ""

        def project_list(
            agent_id: str, thread_id: str, path: str = "", depth: int = 1,
        ) -> Dict[str, Any]:
            _thread, workdir, error = _project_access(agent_id, thread_id)
            if error:
                return {"ok": False, "error": error}
            try:
                return list_project(workdir, path or "", depth or 1)
            except (ProjectAccessError, ValueError, OSError) as exc:
                return {"ok": False, "error": str(exc)}

        def project_read(
            agent_id: str, thread_id: str, path: str,
            start_line: int = 1, max_lines: int = 200,
        ) -> Dict[str, Any]:
            _thread, workdir, error = _project_access(agent_id, thread_id)
            if error:
                return {"ok": False, "error": error}
            try:
                return read_project_file(
                    workdir, path or "",
                    start_line=start_line, max_lines=max_lines)
            except (ProjectAccessError, ValueError, OSError) as exc:
                return {"ok": False, "error": str(exc)}

        def project_read_image(
            agent_id: str, thread_id: str, path: str,
        ) -> Dict[str, Any]:
            _thread, workdir, error = _project_access(agent_id, thread_id)
            if error:
                return {"ok": False, "error": error}
            agent = self._agent(agent_id)
            settings = getattr(getattr(agent, "brain", None), "settings", None)
            if not bool(getattr(settings, "supports_image_input", False)):
                return {
                    "ok": False, "code": "model_no_image_input",
                    "message": "当前模型未开启图片输入",
                }
            image = read_image_data_url(workdir, path or "")
            if not image.get("ok"):
                return {
                    "ok": False, "code": image.get("code"),
                    "message": image.get("message"),
                }
            return {
                "ok": True,
                "path": image.get("path"),
                "mime": image.get("mime"),
                "bytes": image.get("bytes"),
                "_image_data_url": image.get("data_url"),
            }

        def balance_of(agent_id: str) -> Dict[str, Any]:
            key = str(agent_id or "").strip()
            if key not in self._agent_ids:
                return {"ok": False, "error": "unknown_agent"}
            value = self._economy_balance_value(key)
            if value is None:
                return {"ok": False, "error": "balance_unavailable"}
            return {
                "ok": True,
                "agent_id": key,
                "balance": value,
                "currency": self._economy_currency(),
            }

        def transfer(
            agent_id: str, to_agent: str, amount: float, reason: str = "",
        ) -> Dict[str, Any]:
            economy = getattr(self.rt, "economy", None)
            if economy is None or not callable(
                    getattr(economy, "transfer", None)):
                return {"ok": False, "error": "economy_unavailable"}
            unavailable = self._life_agent_unavailable_reason(agent_id)
            if unavailable:
                return {"ok": False, "error": unavailable,
                        "message": unavailable}
            unavailable = self._life_agent_unavailable_reason(to_agent)
            if unavailable:
                return {"ok": False, "error": unavailable,
                        "message": unavailable}
            try:
                tx = economy.transfer(
                    from_agent_id=agent_id,
                    to_agent_id=to_agent,
                    amount=amount,
                    reason=str(reason or "life_transfer"),
                )
            except Exception as exc:                          # noqa: BLE001
                message = str(exc)
                return {
                    "ok": False,
                    "error": message,
                    "message": message,
                    "code": type(exc).__name__,
                }
            tx_id = getattr(tx, "tx_id", "")
            if not tx_id and isinstance(tx, Mapping):
                tx_id = tx.get("tx_id", "")
            tx_amount = getattr(tx, "amount", amount)
            if tx_amount is None and isinstance(tx, Mapping):
                tx_amount = tx.get("amount", amount)
            return {
                "ok": True,
                "tx_id": str(tx_id or ""),
                "to": to_agent,
                "amount": float(tx_amount),
                "balance": self._economy_balance_value(agent_id),
                "currency": self._economy_currency(),
            }

        return LifeTools(
            short_term_render=short_term_render,
            long_term_render=long_term_render,
            recent_tasks=recent_tasks,
            task_inspect=task_inspect,
            open_tasks=open_tasks,
            claim_task=claim_task,
            task_files=task_files,
            task_read=task_read,
            web_search=web_search,
            web_fetch=web_fetch,
            private_list=private_list,
            private_read=private_read,
            private_write=private_write,
            private_delete=private_delete,
            short_term_read=short_term_read,
            short_term_add=short_term_add,
            short_term_update=short_term_update,
            short_term_reinforce=short_term_reinforce,
            long_term_search=long_term_search,
            long_term_read=long_term_read,
            long_term_consolidate=long_term_consolidate,
            forum_list=forum_list,
            forum_read=forum_read,
            forum_thread_create=forum_thread_create,
            forum_post=forum_post,
            discussion_context=discussion_context,
            discussion_ack=discussion_ack,
            discussion_list=discussion_list,
            discussion_read=discussion_read,
            discussion_post=discussion_post,
            discussion_create=discussion_create,
            discussion_wake_set=discussion_wake_set,
            discussion_wake_cancel=discussion_wake_cancel,
            project_list=project_list,
            project_read=project_read,
            project_read_image=project_read_image,
            balance_of=balance_of,
            transfer=transfer,
        )

    def _init_life_wake(self) -> None:
        """启动消息 / 闹钟唤醒服务；没有任何 Agent 开启 life 时为空操作。"""
        if self._life_wake is not None:
            return
        resolved = getattr(self.rt, "resolved_config", None)
        enabled = [
            aid for aid in self._agent_ids
            if aid != self.front_agent and self._life_policy(aid).enabled
        ]
        # 普通 life 唤醒要求至少一个 Agent opt-in；开启统一闹钟时
        # 仍需统一唤醒服务来执行讨论闹钟（即使所有 Agent 都关了 life）。
        if not enabled and not self.alarms_enabled:
            return
        if resolved is None and not self.alarms_enabled:
            return
        turn = LifeTurnRuntime(
            agent_lookup=self._agent,
            send_fn=self._send_life_message,
            alarm_service=self.alarm_service,
            agent_exists_fn=lambda aid: aid in self._agent_ids,
            agent_unavailable_reason_fn=self._life_agent_unavailable_reason,
            system_prompt_fn=self._life_system_prompt,
            world_prompt_fn=self._world_system_prompt,
            agent_thinking_fn=self._thinking_for_agent,
            tools=self._life_tools(),
            cancel_check_fn=self._life_turn_cancel_reason,
        )
        self._life_wake = LifeWakeService(
            policy_fn=self._life_policy,
            turn_runtime=turn,
            availability=self.availability,
            agent_ids=[aid for aid in self._agent_ids
                       if aid != self.front_agent],
            pending_messages_fn=self._life_pending_messages,
            mark_processed_fn=self._life_mark_processed,
            conversation_fn=self._life_conversation,
            alarm_store=(
                self.alarm_service.store if self.alarm_service else None),
            disabled_fn=lambda aid: (
                aid in self.disabled_agents or aid in self.archived_agents),
            alarm_precheck_fn=self._alarm_precheck,
            wake_pool=self._ensure_wake_pool(),
            keep_working_fn=lambda aid: aid in self._claimed_working,
            stream_callback_fn=lambda stimulus: self._agent_stream_callback(
                f"life:{stimulus.agent_id}",
                agent_id=stimulus.agent_id,
                task_id=str(
                    (getattr(stimulus, "context", None) or {}).get(
                        "task_id") or ""),
                kind=str(getattr(stimulus, "kind", "life") or "life"),
                title="Life / 讨论唤醒",
            ),
        )
        self._life_wake.start()

    def _register_life_alarm_handlers(self) -> None:
        if self._life_wake is None:
            return
        handler = LifeAlarmWakeupHandler(self._life_wake)
        # 讨论唤醒对未开启 life.enabled 的参与者也可用（由 run_alarm 区分 kind）；
        # 因此只要统一 LifeWakeService 存在，就给所有非 Front Agent 注册。
        for agent_id in self._agent_ids:
            if agent_id == self.front_agent:
                continue
            if agent_id in self.disabled_agents or agent_id in self.archived_agents:
                continue
            self._alarm_dispatcher.register(agent_id, handler)

    def _sync_life_cycle_alarms(self) -> None:
        """为开启生活层唤醒的 Agent 确保一个循环闹钟（kind=life_cycle）。"""
        if self.alarm_service is None:
            return
        store = self.alarm_service.store
        desired: Dict[str, int] = {}
        for agent_id in self._agent_ids:
            if agent_id == self.front_agent:
                continue
            if (agent_id in self.disabled_agents
                    or agent_id in self.archived_agents):
                continue
            policy = self._life_policy(agent_id)
            if not policy.enabled:
                continue
            interval = int(getattr(policy, "cycle_interval_seconds", 0) or 0)
            if interval <= 0:
                continue
            desired[agent_id] = max(
                60, interval, int(self.alarm_min_interval_seconds))
        existing = store.list_active_by_kind("life_cycle")
        by_agent: Dict[str, List[Any]] = {}
        for alarm in existing:
            by_agent.setdefault(alarm.agent_id, []).append(alarm)
        for agent_id, interval in desired.items():
            alarms = by_agent.get(agent_id, [])
            keep = next(
                (item for item in alarms
                 if item.schedule_kind == "every"
                 and int(item.interval_seconds or 0) == interval
                 and item.status == "ACTIVE"),
                None)
            for item in alarms:
                if keep is not None and item.alarm_id == keep.alarm_id:
                    continue
                try:
                    store.cancel(agent_id, item.alarm_id)
                except Exception:                             # noqa: BLE001
                    pass
            if keep is not None:
                # 旧版本创建的活动闹钟可能带引导式指令；同步为纯状态描述。
                if (keep.reason != LIFE_CYCLE_REASON
                        or keep.instruction != LIFE_CYCLE_INSTRUCTION):
                    try:
                        store.update_content(
                            keep.alarm_id,
                            reason=LIFE_CYCLE_REASON,
                            instruction=LIFE_CYCLE_INSTRUCTION,
                        )
                    except Exception:                         # noqa: BLE001
                        logger.warning(
                            "更新生活层循环闹钟失败：%s",
                            agent_id, exc_info=True)
                continue
            try:
                self.alarm_service.create(
                    agent_id=agent_id,
                    reason=LIFE_CYCLE_REASON,
                    instruction=LIFE_CYCLE_INSTRUCTION,
                    schedule="every",
                    interval_seconds=interval,
                    dedupe_key=f"system:life_cycle:{agent_id}",
                    created_by="system",
                    kind="life_cycle",
                )
            except Exception:                                 # noqa: BLE001
                logger.warning(
                    "创建生活层循环闹钟失败：%s", agent_id, exc_info=True)
        # 不再需要循环闹钟的 Agent：清理旧闹钟。
        for agent_id, alarms in by_agent.items():
            if agent_id in desired:
                continue
            for item in alarms:
                try:
                    store.cancel(agent_id, item.alarm_id)
                except Exception:                             # noqa: BLE001
                    pass

    def _life_agent_unavailable_reason(self, agent_id: str) -> str:
        key = str(agent_id or "").strip()
        if not key or key not in self._agent_ids:
            return f"未知 Agent：{key}"
        if key in self.disabled_agents or key in self.archived_agents:
            return f"Agent {key} 已停用或归档"
        return ""

    def _life_system_prompt(self, agent_id: str) -> str:
        resolved = getattr(self.rt, "resolved_config", None)
        if resolved is None:
            return ""
        try:
            return str(resolved.agent(agent_id).system_prompt or "")
        except Exception:                                     # noqa: BLE001
            return ""

    def _world_system_prompt(self, agent_id: str = "") -> str:
        """所有 Agent 共享的统一最高层世界提示词（system.world_prompt）。"""
        return world_prompt_from_config(
            getattr(self.rt, "resolved_config", None))

    def _life_pending_messages(self, agent_id: str) -> List[Dict[str, Any]]:
        recorder = self._inbox_recorder()
        if recorder is None:
            return []
        try:
            # 统一 pending 读取；多留余量，避免大量被动通知挤占窗口。
            return list(recorder.list_pending(agent_id, limit=200) or [])
        except Exception:                                     # noqa: BLE001
            return []

    def _life_mark_processed(self, agent_id: str, message_ids: List[str]) -> int:
        recorder = self._inbox_recorder()
        if recorder is None:
            return 0
        count = 0
        for message_id in message_ids:
            try:
                if recorder.mark_processed_id(message_id, agent_id):
                    count += 1
            except Exception:                                 # noqa: BLE001
                logger.warning(
                    "Life 标记已处理失败：%s %s",
                    agent_id, message_id, exc_info=True)
        return count

    def _life_conversation(self, conversation_id: str) -> List[Dict[str, Any]]:
        recorder = self._inbox_recorder()
        if recorder is None:
            return []
        try:
            return list(recorder.conversation(conversation_id) or [])
        except Exception:                                     # noqa: BLE001
            return []

    def _send_life_message(
        self,
        *,
        from_agent: str,
        to_agent: str,
        text: str,
        payload: Optional[Mapping[str, Any]] = None,
        conversation_id: str = "",
        reply_to: str = "",
    ) -> Dict[str, Any]:
        communication = getattr(self.rt, "communication", None)
        if communication is None:
            return {"ok": False, "code": "no_communication",
                    "message": "当前 Runtime 没有通信层"}
        try:
            return run_coro(send_message_as(
                communication,
                from_agent=from_agent,
                to_agent=to_agent,
                message_type="TEXT",
                text=text,
                payload=payload,
                conversation_id=conversation_id or None,
                reply_to=reply_to or None,
            ))
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "code": "send_failed",
                    "message": f"{type(exc).__name__}: {exc}"}

    def _alarm_task_status(self, task_id: str) -> Dict[str, Any]:
        try:
            task = self.rt.tasks.get(str(task_id))
        except Exception:                                     # noqa: BLE001
            task = None
        if task is None:
            return {"task_id": str(task_id), "found": False, "status": ""}
        return {
            "task_id": str(task_id),
            "found": True,
            "status": str(getattr(task, "status", "") or ""),
        }

    @staticmethod
    def _wakeup_calls(turn: Any) -> List[Dict[str, Any]]:
        """一次唤醒里的每次模型输出 —— 原样保存，不做摘要。"""
        receipts: Dict[str, str] = {}
        for item in getattr(turn, "action_history", None) or ():
            if not isinstance(item, dict):
                continue
            raw = str(item.get("raw_output") or "")
            if raw and raw not in receipts:
                receipts[raw] = str(item.get("receipt") or "")
        calls: List[Dict[str, Any]] = []
        for index, attempt in enumerate(
                getattr(turn, "attempts", None) or (), 1):
            if not isinstance(attempt, dict):
                continue
            raw = str(attempt.get("raw_output") or "")
            calls.append({
                "step": int(attempt.get("step") or index),
                "raw_output": raw,
                "decision_error": str(
                    attempt.get("decision_error") or ""),
                "action_error": str(attempt.get("action_error") or ""),
                "decisions": [
                    str(value)
                    for value in (attempt.get("decisions") or ())],
                "actions": [
                    str(value)
                    for value in (attempt.get("actions") or ())],
                "receipt": receipts.get(raw, ""),
            })
        return calls

    def run_front_wakeup(self, event: WakeupEvent) -> WakeupResult:
        """AlarmService 的 Front handler：同步执行一次 Front wake turn。"""
        event_dict = event.to_dict()
        task_ids = list(event.task_ids or [])
        job = WorkJob(
            job_id=f"job_alarm_{uuid.uuid4().hex[:10]}",
            human_text="",
            status=JobStatus.ALARM_RUNNING,
            source="alarm",
            wakeup_id=event.wakeup_id,
            wakeup_event=event_dict,
            task_id=(task_ids[0] if task_ids else ""),
            conversation_id="",
            created_at=_now(),
            updated_at=_now(),
        )
        with self._lock:
            self._jobs[job.job_id] = job
            self._job_order.append(job.job_id)
        try:
            return self._run_front_wakeup(job)
        finally:
            self._write_job_log(job)
            self._notify()

    def _run_front_wakeup(self, job: WorkJob) -> WakeupResult:
        prompt_log.bind_job(job.job_id)
        try:
            front = self._front_runtime(
                "",
                self._front_checkpoint_id(job.job_id),
            )
            if front is None:
                self._fail(job, "Front Agent 没有可用的 Brain")
                return WakeupResult(
                    outcome="failed", summary="front_unavailable",
                    job_id=job.job_id,
                    detail={"error": "front_unavailable", "calls": []})
            active, completed = self._task_refs()
            with self._front_lock:
                started = time.perf_counter()
                self._front_stream_start(job.job_id)
                front_completed = False
                front_error = ""
                try:
                    try:
                        turn = self._front_turn(
                            front, job, active, completed,
                            wakeup=job.wakeup_event)
                    except FrontUnavailableError as exc:
                        front_error = str(exc)
                        job.front_ms = max(0, int(
                            (time.perf_counter() - started) * 1000))
                        self._fail(job, str(exc))
                        return WakeupResult(
                            outcome="failed", summary=str(exc),
                            job_id=job.job_id,
                            detail={"error": str(exc), "calls": []})
                    front_completed = True
                    job.front_ms = max(0, int(
                        (time.perf_counter() - started) * 1000))
                    job.front_thinking = self._thinking_for(
                        self.front_agent, "decision")
                finally:
                    self._front_stream_stop(
                        job.job_id, completed=front_completed,
                        error=front_error)
            calls = self._wakeup_calls(turn)
            decisions = list(turn.decisions or [])
            if not decisions:
                self._fail(job, "Front 闹钟唤醒没有给出任何决定")
                return WakeupResult(
                    outcome="failed", summary="no_decision",
                    job_id=job.job_id,
                    detail={"error": "no_decision", "calls": calls})
            job.front_decision = {
                "decisions": [item.to_dict() for item in decisions],
                "raw_output": str(getattr(turn, "raw_output", "") or ""),
                "attempts": list(getattr(turn, "attempts", []) or []),
                "truncated": bool(getattr(turn, "truncated", False)),
                "continuations": int(
                    getattr(turn, "continuations", 0) or 0),
            }
            job.front_actions = list(
                getattr(turn, "action_history", None) or [])
            work_intents = (
                FrontIntent.HANDOFF, FrontIntent.REWORK,
                FrontIntent.FOLLOW_UP)
            work = [item for item in decisions if item.intent in work_intents]
            control = [
                item for item in decisions if item.intent not in work_intents]
            allowed_control = {
                FrontIntent.DIRECT_REPLY, FrontIntent.NO_NOTIFY}
            rejected = [
                item for item in control
                if item.intent not in allowed_control]
            if rejected:
                names = ", ".join(item.intent for item in rejected)
                self._fail(
                    job, f"alarm_wakeup_cannot_do: {names}")
                return WakeupResult(
                    outcome="rejected",
                    summary=f"alarm_wakeup_cannot_do: {names}",
                    job_id=job.job_id,
                    detail={
                        "error": f"alarm_wakeup_cannot_do: {names}",
                        "calls": calls,
                    })
            replied = False
            for item in control:
                if item.intent == FrontIntent.DIRECT_REPLY:
                    self._message(
                        "front", item.reply,
                        job_id=job.job_id, task_id=job.task_id,
                        duration_ms=job.front_ms,
                        thinking=job.front_thinking)
                    job.status = JobStatus.DIRECT_REPLY
                    job.summary = item.reply
                    replied = True
                    if bool(getattr(turn, "truncated", False)):
                        self._message(
                            "system",
                            self._front_truncated_note(
                                getattr(turn, "continuations", 0)),
                            job_id=job.job_id, task_id=job.task_id)
                elif item.intent == FrontIntent.NO_NOTIFY:
                    job.status = JobStatus.NO_NOTIFY
                    job.summary = item.reason or "no_notify"
                self._touch(job)

            dispatched = 0
            dispatch_detail: Dict[str, Any] = {}
            if work:
                result = self._dispatch_alarm_work(job, work)
                dispatch_detail = dict(result)
                if not result.get("ok"):
                    if job.status != JobStatus.FAILED:
                        self._fail(
                            job,
                            str(result.get("error") or "派发失败"))
                    return WakeupResult(
                        outcome="failed",
                        summary=job.error or "dispatch_failed",
                        job_id=job.job_id,
                        detail={
                            "error": job.error or "dispatch_failed",
                            "calls": calls,
                            **dispatch_detail,
                        })
                dispatched = int(result.get("dispatched") or 0)
                if not replied:
                    self._message(
                        "system",
                        f"闹钟已派发 {dispatched} 个任务。",
                        job_id=job.job_id)
                self._touch(job)

            self._write_job_log(job)
            if dispatched:
                return WakeupResult(
                    outcome="dispatched",
                    summary=job.summary or f"已派发 {dispatched} 个任务",
                    job_id=job.job_id,
                    detail={"calls": calls, **dispatch_detail})
            return WakeupResult(
                outcome="replied" if replied else "no_notify",
                summary=job.summary,
                job_id=job.job_id,
                detail={"calls": calls})
        finally:
            prompt_log.clear_job()
            self._notify()

    def _configure_front_brain(self) -> None:
        """Front 的决策思考强度：Auto 默认 low，可在 Agent 卡片修改。"""
        agent = self._agent(self.front_agent)
        brain = getattr(agent, "brain", None)
        setter = getattr(brain, "set_thinking", None)
        if not callable(setter):
            return
        level = self._thinking_for_agent(self.front_agent)
        if not level or level == "auto":
            level = "low"
        try:
            if level == "off":
                setter(False, None, phase="decision")
            else:
                setter(True, level, phase="decision")
        except Exception:                                     # noqa: BLE001
            return

    def _thinking_for(
        self, aid: str, phase: str = "decision",
    ) -> Optional[Dict[str, Any]]:
        """读取某个 Agent 某一相当前请求的思考强度（观测用）。"""
        agent = self._agent(aid)
        brain = getattr(agent, "brain", None)
        getter = getattr(brain, "thinking_for", None)
        if not callable(getter):
            return {"enabled": None, "effort": None}
        try:
            policy = getter(phase)
        except Exception:                                     # noqa: BLE001
            policy = None
        if isinstance(policy, dict):
            return {
                "enabled": policy.get("enabled"),
                "effort": policy.get("effort"),
            }
        return {"enabled": None, "effort": None}

    def _agent(self, aid: str) -> Any:
        try:
            return self.rt.economy.agent(aid)
        except Exception:                                     # noqa: BLE001
            return None

    def _workspace_of_agent(self, aid: str) -> Any:
        agent = self._agent(aid)
        return getattr(agent, "workspace", None)

    def _front_artifact_read(
        self,
        task_id: str,
        path: str,
        *,
        start_line: Any = None,
        max_lines: Any = None,
        offset: Any = None,
        limit: Any = None,
    ) -> Dict[str, Any]:
        """Front 只读 Task 工作目录中的一个文件；不创建 Task。

        `start_line` / `max_lines` 的**单位是行**；`offset` / `limit`
        仅保留为旧别名，新 prompt 不再使用。
        """
        task_id = str(task_id or "").strip()
        path = str(path or "").strip()
        if not task_id or not path:
            return {"ok": False, "code": "bad_request",
                    "message": "artifact_read 需要 task_id 和 path"}
        if start_line is not None and offset is not None:
            try:
                if int(start_line) != int(offset):
                    return {"ok": False, "code": "bad_pagination",
                            "message": "不要同时使用 start_line 和 offset"}
            except (TypeError, ValueError):
                return {"ok": False, "code": "bad_pagination",
                        "message": "start_line / offset 必须是整数"}
        if max_lines is not None and limit is not None:
            try:
                if int(max_lines) != int(limit):
                    return {"ok": False, "code": "bad_pagination",
                            "message": "不要同时使用 max_lines 和 limit"}
            except (TypeError, ValueError):
                return {"ok": False, "code": "bad_pagination",
                        "message": "max_lines / limit 必须是整数"}
        if start_line is None:
            start_line = offset
        if max_lines is None:
            max_lines = limit
        try:
            task = self.rt.tasks.get(task_id)
        except Exception:                                     # noqa: BLE001
            task = None
        if task is None:
            return {"ok": False, "code": "not_found",
                    "message": f"找不到 Task：{task_id}"}
        try:
            task_dir = self._task_directory(task)
        except Exception:                                     # noqa: BLE001
            task_dir = None
        if task_dir is not None and task_dir.exists():
            try:
                full_content = task_dir.read_text(path)
            except FileNotFoundError:
                return {"ok": False, "code": "not_found",
                        "message": f"没有这个文件：{path}"}
            except Exception as exc:                          # noqa: BLE001
                return {"ok": False, "code": "read_failed",
                        "message": f"{type(exc).__name__}: {exc}"}
            lines = full_content.splitlines()
            total_lines = len(lines)
            try:
                page_start = int(start_line) if start_line is not None else 1
                applied_limit = int(max_lines) if max_lines is not None else 200
            except (TypeError, ValueError):
                return {"ok": False, "code": "bad_pagination",
                        "message": "start_line / max_lines 必须是整数"}
            if page_start < 1:
                page_start = 1
            if applied_limit < 1:
                return {"ok": False, "code": "bad_pagination",
                        "message": "max_lines 必须 >= 1"}
            applied_limit = min(applied_limit, MAX_READ_LINES)
            end_line = min(total_lines, page_start + applied_limit - 1)
            content = "\n".join(lines[page_start - 1:end_line])
            truncated = (page_start > 1) or (end_line < total_lines)
            return {
                "ok": True, "task_id": task_id, "path": path,
                "content": content, "chars": len(content),
                "total_chars": len(full_content),
                "total_lines": total_lines,
                "start_line": page_start, "max_lines": applied_limit,
                "end_line": end_line,
                "next_start_line": (
                    end_line + 1
                    if truncated and end_line < total_lines else None),
                "truncated": truncated,
                "read_as": "pi_task_directory",
            }
        workspace_id = str(getattr(task, "workspace_id", "") or "")
        if not workspace_id:
            return {"ok": False, "code": "no_workspace",
                    "message": f"Task {task_id} 没有 Workspace"}
        participants = list(getattr(task, "participants", None) or [])
        actor = str(
            getattr(task, "creator", "")
            or (participants[0] if participants else ""))
        if not actor:
            return {"ok": False, "code": "no_actor",
                    "message": f"Task {task_id} 没有可用的读取身份"}
        gateway = getattr(self.rt, "workspace_gateway", None)
        if gateway is None:
            return {"ok": False, "code": "no_gateway",
                    "message": "当前 Runtime 没有 Workspace Gateway"}
        # 默认只取 200 行，避免一次读入整份大文件；调用方可用 max_lines 覆盖。
        effective_max_lines = 200 if max_lines is None else max_lines
        try:
            effective_start_line = (
                int(start_line) if start_line is not None else None)
            effective_max_lines = int(effective_max_lines)
        except (TypeError, ValueError):
            return {"ok": False, "code": "bad_pagination",
                    "message": "start_line / max_lines 必须是整数"}
        if effective_start_line is not None and effective_start_line < 1:
            effective_start_line = 1
        try:
            raw = read_artifact(
                gateway, workspace_id, actor, path,
                start_line=effective_start_line,
                max_lines=effective_max_lines)
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "code": "read_failed",
                    "message": f"{type(exc).__name__}: {exc}"}
        if not isinstance(raw, dict):
            return {"ok": False, "code": "invalid_result",
                    "message": "read_artifact 返回的不是对象"}
        if raw.get("ok"):
            raw = dict(raw)
            raw["task_id"] = task_id
            raw["read_as"] = actor
        return raw

    def _front_drafts(self) -> TaskDraftStore:
        if self._front_drafts_store is None:
            # Front 没有 Task；用固定的 personal draft bucket。
            self._front_drafts_store = TaskDraftStore(
                task_id="front",
                workspace_of=self._workspace_of_agent,
            )
        return self._front_drafts_store

    def _agent_has_brain(self, aid: str) -> bool:
        agent = self._agent(aid)
        return bool(agent is not None and getattr(agent, "has_brain", False))

    def _notify(self) -> None:
        with self._condition:
            self._condition.notify_all()

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._expiry_stop.set()
        if self._life_wake is not None:
            self._life_wake.stop()
            self._life_wake = None
        if self.alarm_service is not None:
            self.alarm_service.stop()
            self.alarm_service = None
        if self._wake_pool is not None:
            self._wake_pool.shutdown(wait=False)
            self._wake_pool = None
        self._notify()
        self._executor.shutdown(wait=False, cancel_futures=True)
        prompt_log.clear_job()
        prompt_log.configure(False, None)


def _task_text_from_brief(brief: Any) -> str:
    """Worker 唯一看到的任务文本：Front 选择的 `task_text`。"""
    return str(
        getattr(brief, "task_text", "")
        or getattr(brief, "human_text", "")
        or getattr(brief, "goal", "")
    ).strip()


def _description_from_brief(brief: Any) -> str:
    """Task description 与 Worker prompt 都只使用 `task_text`。"""
    return _task_text_from_brief(brief)


def _summary_from_brief(brief: Any) -> str:
    """任务卡片摘要：一句话目标 + 交付物；不替代 Worker 的 task_text。"""
    summary = " ".join(str(
        getattr(brief, "summary", "")
        or getattr(brief, "goal", "")
        or getattr(brief, "task_text", "")
        or getattr(brief, "human_text", "")
        or ""
    ).split()).strip()
    return summary[:120]


def _task_summary(task: Any, acceptance: Any = None) -> str:
    """从 Task.acceptance 读取卡片摘要；旧任务回退 goal / description 首行。"""
    data = acceptance if isinstance(acceptance, Mapping) else (
        getattr(task, "acceptance", None) or {})
    if not isinstance(data, Mapping):
        data = {}
    brief = data.get("brief")
    brief = brief if isinstance(brief, Mapping) else {}
    summary = " ".join(str(
        data.get("summary") or brief.get("summary") or ""
    ).split()).strip()
    if summary:
        return summary[:120]
    goal = " ".join(str(brief.get("goal") or "").split()).strip()
    if goal:
        return goal[:120]
    raw = str(getattr(task, "description", "") or "").strip()
    first = (raw.splitlines() or [""])[0].strip()
    return first[:120]


def _duration_ms(start: Any, end: Any = "") -> int:
    """两个 ISO 时间点之间的毫秒数；解析失败返回 0（不猜）。"""
    try:
        start_dt = datetime.fromisoformat(str(start))
        end_dt = (
            datetime.fromisoformat(str(end)) if end
            else datetime.now(timezone.utc))
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        return max(0, int((end_dt - start_dt).total_seconds() * 1000))
    except (TypeError, ValueError):
        return 0


def _is_interruption(error: Any) -> bool:
    """LLM 超时/中断 ≠ 业务失败；Task 可以续跑。"""
    text = str(error or "").lower()
    return (
        "llmtimeouterror" in text
        or "超时" in text
        or "timeout" in text
        or "timed out" in text
        or "max_turns" in text
        or "run_interrupted" in text
    )


def _now() -> str:
    from core.identity import utc_now_iso
    return utc_now_iso()
