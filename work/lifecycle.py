"""
Work Task Lifecycle —— Task 执行生命周期
========================================

Phase 3：注入 `CommunicationManager` + `TaskService` 时，
生命周期消息走：

    START / SUBMIT / VERIFY / COMPLETE
      → Message（进入 communication_messages）
      → TaskService handler
      → Task Core

没有注入两者时（旧测试 / CLI 降级路径），直接调用 Task Core。
两种路径都只改 Task Core；`task_executions` 仍然是 append-only。

    Work 层动作          Task Core          执行记录
    ------------         ------------       ------------
    start                CREATED → IN_PROGRESS       START
    submit               IN_PROGRESS → SUBMITTED     SUBMIT
    verify               SUBMITTED → VERIFIED       VERIFY
    complete             VERIFIED → COMPLETED        COMPLETE
    complete_solo        以上四步（Solo）             三条记录
    reopen               COMPLETED → IN_PROGRESS      —

🔒 边界：

    · `task_executions.message_id` 是合成键（`work_<uuid>`），
      不依赖 Communication 层，也不代表真的发过消息；
    · Task Core 仍是唯一生命周期权威；
    · 不碰 Wallet / Ledger / Workspace。
"""

from __future__ import annotations

import uuid
from typing import Any, Dict, Optional

from core.task import Task, TaskMode, TaskStatus
from core.task_execution import (
    ExecutionEvent,
    TaskExecutionRecord,
    TaskResultRef,
    TaskVerification,
)
from core.task_store import TaskStore
from work.task_lifecycle_client import TaskLifecycleClient


class WorkLifecycleError(Exception):
    """Work 层生命周期动作被拒绝。"""


class WorkLifecycle:
    """Work 层的 Task 生命周期操作（无消息）。"""

    def __init__(
        self,
        store: TaskStore,
        *,
        communication: Any = None,
        task_service: Any = None,
    ):
        self.store = store
        self.client = (
            TaskLifecycleClient(communication, task_service)
            if communication is not None and task_service is not None
            else None
        )

    # ------------------------------------------------------------
    # 基本动作
    # ------------------------------------------------------------
    def start(self, task: Task, *, actor: str) -> Task:
        """CREATED / ACCEPTED → IN_PROGRESS。"""
        if task.status == TaskStatus.IN_PROGRESS:
            return task
        if task.status not in (TaskStatus.CREATED, TaskStatus.ACCEPTED):
            raise WorkLifecycleError(
                f"任务 {task.task_id} 当前是 {task.status}，不能 START。")

        if self.client is not None:
            try:
                self.client.start(task.task_id, actor)
            except Exception as exc:                          # noqa: BLE001
                raise WorkLifecycleError(str(exc)) from exc
            return self.store.get(task.task_id)

        if task.status == TaskStatus.CREATED:
            if not task.is_participant(actor):
                raise WorkLifecycleError(
                    f"{actor} 不是任务 {task.task_id} 的参与方。")
            task.claim_producer(actor)

        task.start()
        self.store.save(task)
        self._record(task, ExecutionEvent.START, actor=actor)
        return task

    def submit(
        self,
        task: Task,
        *,
        actor: str,
        result: TaskResultRef,
    ) -> Task:
        """IN_PROGRESS → SUBMITTED。"""
        self._require_status(task, TaskStatus.IN_PROGRESS, "SUBMIT")
        self._require_contractor(task, actor, "SUBMIT")
        if self.client is not None:
            try:
                self.client.submit(task.task_id, actor, result)
            except Exception as exc:                          # noqa: BLE001
                raise WorkLifecycleError(str(exc)) from exc
            return self.store.get(task.task_id)
        task.submit()
        self.store.save(task)
        self._record(task, ExecutionEvent.SUBMIT, actor=actor, result=result)
        return task

    def verify(
        self,
        task: Task,
        *,
        actor: str,
        passed: bool = True,
        feedback: str = "",
    ) -> Task:
        """
        SUBMITTED → VERIFIED / IN_PROGRESS。

        只用于 Solo Task：承接方自己 VERIFY。
        """
        if task.mode != TaskMode.SOLO:
            raise WorkLifecycleError(
                "WorkLifecycle.verify 只用于 Solo Task；"
                "旧 Team 模式已移除。")
        self._require_status(task, TaskStatus.SUBMITTED, "VERIFY")
        self._require_contractor(task, actor, "VERIFY")
        # Commercial Solo（creator=Front, contractor=Worker）：验收仍是
        # Solo 例外，由承接方自己确认；不能要求 Front 代替验收。
        self_verify = (
            task.creator != task.contractor and actor == task.contractor)
        if self.client is not None and not self_verify:
            try:
                self.client.verify(
                    task.task_id, actor,
                    passed=passed, feedback=feedback)
            except Exception as exc:                          # noqa: BLE001
                raise WorkLifecycleError(str(exc)) from exc
            return self.store.get(task.task_id)

        verification = TaskVerification(passed=passed, feedback=feedback)
        task.verify(passed=passed)
        self.store.save(task)
        self._record(
            task, ExecutionEvent.VERIFY, actor=actor,
            verification=verification)
        return task

    def complete(self, task: Task, *, actor: str) -> Task:
        """VERIFIED → COMPLETED。"""
        self._require_status(task, TaskStatus.VERIFIED, "COMPLETE")
        self._require_contractor(task, actor, "COMPLETE")
        self_complete = (
            task.mode == TaskMode.SOLO
            and task.creator != task.contractor
            and actor == task.contractor)
        if self.client is not None and not self_complete:
            try:
                self.client.complete(task.task_id, actor)
            except Exception as exc:                          # noqa: BLE001
                raise WorkLifecycleError(str(exc)) from exc
            return self.store.get(task.task_id)
        task.complete()
        self.store.save(task)
        self._record(task, ExecutionEvent.COMPLETE, actor=actor)
        return task

    # ------------------------------------------------------------
    # Solo 一键完成
    # ------------------------------------------------------------
    def complete_solo(
        self,
        task: Task,
        *,
        actor: str,
        result: TaskResultRef,
        feedback: str = "",
    ) -> Dict[str, Any]:
        """
        把一个 Solo Task 推进到 COMPLETED。

        按当前状态补齐剩余步骤：

            IN_PROGRESS → SUBMIT → VERIFY → COMPLETE
            SUBMITTED   →          VERIFY → COMPLETE
            VERIFIED    →                   COMPLETE
            COMPLETED   → 幂等返回

        🔒 每一步仍然走 Task Core 的状态机；不存在跳步。
        """
        if task.mode != TaskMode.SOLO:
            raise WorkLifecycleError(
                f"任务 {task.task_id} 是 {task.mode}，"
                f"不能用 Solo 自完成路径。")
        self._require_contractor(task, actor, "COMPLETE")

        if task.status == TaskStatus.COMPLETED:
            return {
                "ok": True,
                "already_completed": True,
                "status": task.status,
                "iteration": task.iteration,
            }

        if task.status not in (
            TaskStatus.IN_PROGRESS,
            TaskStatus.SUBMITTED,
            TaskStatus.VERIFIED,
        ):
            raise WorkLifecycleError(
                f"任务 {task.task_id} 当前是 {task.status}，不能完成。")

        if task.status == TaskStatus.IN_PROGRESS:
            task = self.submit(task, actor=actor, result=result)
        if task.status == TaskStatus.SUBMITTED:
            task = self.verify(
                task, actor=actor, passed=True,
                feedback=feedback or "Solo 自验收：按 DoD 完成")
        if task.status == TaskStatus.VERIFIED:
            task = self.complete(task, actor=actor)

        return {
            "ok": True,
            "already_completed": False,
            "status": task.status,
            "iteration": task.iteration,
            "summary": result.summary,
        }

    # ------------------------------------------------------------
    # Reopen
    # ------------------------------------------------------------
    def reopen(self, task: Task, *, actor: str, reason: str = "") -> Task:
        """COMPLETED → IN_PROGRESS（Iteration +1）。"""
        if task.status != TaskStatus.COMPLETED:
            raise WorkLifecycleError(
                f"只有 COMPLETED 的任务可以 Reopen；"
                f"任务 {task.task_id} 当前是 {task.status}。")
        if actor != task.creator:
            raise WorkLifecycleError(
                f"{actor} 不能 Reopen 任务 {task.task_id}；"
                f"只有 Task Creator（{task.creator}）可以。")
        task.reopen(reason=reason or None)
        self.store.save(task)
        return task

    # ------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------
    @staticmethod
    def _require_status(task: Task, expected: str, action: str) -> None:
        if task.status != expected:
            raise WorkLifecycleError(
                f"{action} 需要任务处于 {expected}，"
                f"但 {task.task_id} 当前是 {task.status}。")

    @staticmethod
    def _require_contractor(task: Task, actor: str, action: str) -> None:
        if not task.contractor:
            raise WorkLifecycleError(
                f"任务 {task.task_id} 还没有承接方，不能 {action}。")
        if actor != task.contractor:
            raise WorkLifecycleError(
                f"{action} 只能由承接方 {task.contractor} 发送，"
                f"收到 {actor}。")

    def _record(
        self,
        task: Task,
        event_type: str,
        *,
        actor: str,
        result: Optional[TaskResultRef] = None,
        verification: Optional[TaskVerification] = None,
    ) -> TaskExecutionRecord:
        record = TaskExecutionRecord(
            # 合成键：Work 层没有消息，但执行历史仍然要 append-only。
            message_id=f"work_{uuid.uuid4().hex}",
            task_id=task.task_id,
            event_type=event_type,
            result=result,
            verification=verification,
            from_agent=actor,
            trace_id=task.current_trace_id,
            conversation_id=f"work:{task.task_id}:{task.iteration}",
            status_after=task.status,
        )
        return self.store.record_execution(record)
