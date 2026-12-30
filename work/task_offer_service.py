"""开放任务（OFFERED Task）的发布、领取、取消与过期处理。

边界：
    · Task Core 仍然唯一持有 Task 状态机；
    · 本服务只编排：TaskStore 保存 + TaskAgreement + Economy 托管；
    · 不选择 Worker —— 领取者自己决定，原子先到先得；
    · 不创建 Work runtime / 不执行任务（那是 controller 的职责）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from core.identity import new_message_id
from core.money import Money
from core.task import OfferType, Task, TaskMode, TaskStatus
from core.task_agreement import TaskAgreementRecord


def escrow_id_for_task(task_id: str) -> str:
    return f"escrow_{task_id}"


def _parse_iso(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def is_expired(task: Any, now: Optional[datetime] = None) -> bool:
    expires = _parse_iso(getattr(task, "expires_at", ""))
    if expires is None:
        return False
    current = now or datetime.now(timezone.utc)
    return current >= expires


class TaskOfferService:
    def __init__(
        self, store: Any, economy: Any = None, alignment: Any = None,
    ) -> None:
        self.store = store
        self.economy = economy
        self.alignment = alignment

    @property
    def _db(self) -> Any:
        return getattr(self.store, "db", None)

    def _escrow(self) -> bool:
        return self.economy is not None and callable(
            getattr(self.economy, "lock_escrow", None))

    def _currency(self) -> str:
        value = getattr(self.economy, "currency", "") if self.economy else ""
        return str(value or "AIC")

    def publish(
        self,
        *,
        creator: str,
        description: str,
        budget_aic: float,
        acceptance: Optional[Dict[str, Any]] = None,
        expires_at: Optional[str] = None,
        note: str = "",
        task_id: str = "",
    ) -> Dict[str, Any]:
        """创建一个 OFFERED Task，并由 creator 钱包冻结预算。"""
        try:
            budget = float(budget_aic)
        except (TypeError, ValueError):
            return {"ok": False, "code": "invalid_budget",
                    "message": "任务预算必须是数字"}
        if (budget != budget or budget in (float("inf"), float("-inf"))
                or budget <= 0):
            return {"ok": False, "code": "invalid_budget",
                    "message": "任务预算必须大于 0"}
        expires_text = str(expires_at or "").strip()
        if expires_text:
            parsed = _parse_iso(expires_text)
            if parsed is None:
                return {"ok": False, "code": "invalid_expires_at",
                        "message": "expires_at 必须是 ISO 8601 时间"}
            if parsed <= datetime.now(timezone.utc):
                return {"ok": False, "code": "invalid_expires_at",
                        "message": "expires_at 必须晚于当前时间"}
        if not callable(getattr(self.store, "save", None)):
            return {"ok": False, "code": "task_store_unavailable",
                    "message": "任务存储不可用"}
        task_id = str(task_id or new_message_id("task"))
        escrow_id = escrow_id_for_task(task_id)
        money = Money(round(budget, 8), self._currency())
        task = Task.create(
            task_id=task_id,
            creator=str(creator),
            description=str(description or ""),
            budget=money,
            acceptance=dict(acceptance or {}),
            expires_at=expires_text or None,
            note=str(note or ""),
            mode=TaskMode.SOLO,
            participants=[],
        )
        task.offer()
        if self._db is None:
            self.store.save(task)
            if (self.alignment is not None
                    and self.alignment.current(task.task_id) is None):
                self.alignment.create_context(
                    task.task_id, by=task.creator,
                    objective=task.description,
                    acceptance_criteria=list(
                        (task.acceptance or {}).get("criteria") or []))
            self.store.record_offer(
                task_id, OfferType.TASK_OFFER, money,
                from_agent=str(creator), note="open_task_offer")
            return {"ok": True, "task": task, "escrow_id": escrow_id}
        if self._escrow():
            try:
                self.economy.lock_escrow(
                    escrow_id=escrow_id,
                    task_id=task_id,
                    from_agent_id=str(creator),
                    amount=budget,
                    reason="task_offer_budget",
                )
            except Exception as exc:                      # noqa: BLE001
                return {
                    "ok": False,
                    "code": "escrow_lock_failed",
                    "message": str(exc),
                }
        try:
            with self._db.transaction():
                self.store.save(task)
                if (self.alignment is not None
                        and self.alignment.current(task.task_id) is None):
                    self.alignment.create_context(
                        task.task_id, by=task.creator,
                        objective=task.description,
                        acceptance_criteria=list(
                            (task.acceptance or {}).get("criteria") or []))
                self.store.record_offer(
                    task_id, OfferType.TASK_OFFER, money,
                    from_agent=str(creator), note="open_task_offer")
        except Exception as exc:                              # noqa: BLE001
            if self._escrow():
                try:
                    self.economy.refund_escrow(
                        escrow_id, task_id=task_id,
                        reason="publish_rollback")
                except Exception:                             # noqa: BLE001
                    pass
            return {"ok": False, "code": "task_create_failed",
                    "message": str(exc)}
        return {"ok": True, "task": task, "escrow_id": escrow_id}

    def claim(self, task_id: str, worker: str) -> Dict[str, Any]:
        """原子领取：先到先得；成功后 Task ACCEPTED 并释放托管。"""
        task_id = str(task_id or "").strip()
        worker = str(worker or "").strip()
        if not task_id or not worker:
            return {"ok": False, "code": "missing_claim_fields",
                    "message": "task_id 与 worker 不能为空"}
        db = self._db
        if db is None:
            try:
                return self._claim_body(task_id, worker)
            except Exception as exc:                          # noqa: BLE001
                return {"ok": False, "code": type(exc).__name__,
                        "message": str(exc)}
        try:
            with db.transaction():
                return self._claim_body(task_id, worker)
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "code": type(exc).__name__,
                    "message": str(exc)}

    def _claim_body(self, task_id: str, worker: str) -> Dict[str, Any]:
        task = self.store.get(task_id)
        if task is None:
            return {"ok": False, "code": "task_not_found",
                    "message": f"找不到任务 {task_id}"}
        if task.status != TaskStatus.OFFERED:
            code = ("already_claimed"
                    if task.status in (TaskStatus.ACCEPTED,
                                       TaskStatus.IN_PROGRESS,
                                       TaskStatus.SUBMITTED,
                                       TaskStatus.VERIFIED,
                                       TaskStatus.COMPLETED)
                    else "not_offered")
            return {"ok": False, "code": code,
                    "message": f"任务当前状态是 {task.status}，不能领取"}
        if is_expired(task):
            task.expire()
            self.store.save(task)
            if self._escrow():
                try:
                    self.economy.refund_escrow(
                        escrow_id_for_task(task.task_id),
                        task_id=task.task_id,
                        reason="task_expired",
                    )
                except Exception:                             # noqa: BLE001
                    pass
            return {"ok": False, "code": "task_expired",
                    "message": "任务已过期"}
        if task.budget is None or task.budget.amount <= 0:
            return {"ok": False, "code": "invalid_budget",
                    "message": "任务没有有效预算"}
        price = task.budget
        task.accept(price, contractor=worker)
        self.store.save(task)
        self.store.record_offer(
            task.task_id, OfferType.ACCEPT, price,
            from_agent=worker, note="open_task_first_claim")
        agreement = TaskAgreementRecord(
            task_id=task.task_id,
            initiator=task.creator,
            contractor=worker,
            agreed_price=price,
            trace_id=str(task.current_trace_id or ""),
            conversation_id="",
            accepted_offer_message_id=None,
        )
        self.store.record_agreement(agreement)
        if self._escrow():
            self.economy.release_escrow(
                escrow_id_for_task(task.task_id),
                worker,
                amount=price.amount,
                task_id=task.task_id,
                reason="task_reward",
            )
        return {"ok": True, "task": task, "agreement_id": agreement.agreement_id,
                "escrow_id": escrow_id_for_task(task.task_id)}

    def cancel_open(self, task_id: str, *, reason: str = "front_cancel") -> Dict[str, Any]:
        """取消一个尚未被领取的 OFFERED 任务并退款。"""
        task_id = str(task_id or "").strip()
        db = self._db
        if db is None:
            try:
                return self._cancel_body(task_id, reason)
            except Exception as exc:                          # noqa: BLE001
                return {"ok": False, "code": type(exc).__name__,
                        "message": str(exc)}
        try:
            with db.transaction():
                return self._cancel_body(task_id, reason)
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "code": type(exc).__name__,
                    "message": str(exc)}

    def _cancel_body(self, task_id: str, reason: str) -> Dict[str, Any]:
        task = self.store.get(task_id)
        if task is None:
            return {"ok": False, "code": "task_not_found",
                    "message": "找不到任务"}
        if task.status != TaskStatus.OFFERED:
            return {
                "ok": False, "code": "not_offered",
                "message": f"任务当前状态是 {task.status}，不是未领取状态",
            }
        task.cancel(reason)
        self.store.save(task)
        if self._escrow():
            self.economy.refund_escrow(
                escrow_id_for_task(task.task_id),
                task_id=task.task_id,
                reason=str(reason or "front_cancel"),
            )
        return {"ok": True, "task": task,
                "escrow_id": escrow_id_for_task(task.task_id)}

    def expire_due(self, *, now: Optional[datetime] = None) -> List[str]:
        """把到期的 OFFERED 任务置为 EXPIRED 并退款；返回 task_id 列表。"""
        expired: List[str] = []
        try:
            tasks = self.store.list_tasks(status=TaskStatus.OFFERED, limit=500)
        except Exception:                                     # noqa: BLE001
            return expired
        current = now or datetime.now(timezone.utc)
        for item in tasks:
            if not is_expired(item, current):
                continue
            task_id = str(item.task_id)
            db = self._db
            try:
                if db is None:
                    result = self._expire_body(task_id, current)
                else:
                    with db.transaction():
                        result = self._expire_body(task_id, current)
            except Exception:                                 # noqa: BLE001
                result = False
            if result:
                expired.append(task_id)
        return expired

    def _expire_body(self, task_id: str, now: datetime) -> bool:
        task = self.store.get(task_id)
        if task is None or task.status != TaskStatus.OFFERED:
            return False
        if not is_expired(task, now):
            return False
        task.expire()
        self.store.save(task)
        if self._escrow():
            self.economy.refund_escrow(
                escrow_id_for_task(task.task_id),
                task_id=task.task_id,
                reason="task_expired",
            )
        return True

    def list_open(self, limit: int = 20) -> List[Task]:
        try:
            tasks = self.store.list_tasks(status=TaskStatus.OFFERED, limit=200)
        except Exception:                                     # noqa: BLE001
            return []
        now = datetime.now(timezone.utc)
        out = [task for task in tasks if not is_expired(task, now)]
        out.sort(key=lambda t: str(getattr(t, "created_at", "") or ""))
        return out[:max(1, min(int(limit or 20), 100))]
