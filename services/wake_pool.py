"""WakePool —— Agent 唤醒并发调度器。

职责（以及边界）：

    · 不同 Agent 的唤醒可以并发执行（受全局 max_concurrency 限制）；
    · 同一个 Agent 的唤醒严格串行（single-flight），按 FIFO 顺序排队；
    · 只提供调度与生命周期管理，不调用 LLM、不读写数据库、不定义业务语义；
    · 使用 daemon worker 线程：关闭时不阻塞进程退出，等待超时由调用方决定。

调度器线程（AlarmService / LifeWakeService）只提交任务，不执行 LLM。
任务真正的执行发生在 WakePool 的 worker 线程中。
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from concurrent.futures import Future
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)


class WakePool:
    """有界并发的 per-agent 单飞唤醒调度器。"""

    def __init__(
        self,
        *,
        max_concurrency: int = 4,
        thread_name_prefix: str = "aieos-wake",
    ) -> None:
        self.max_concurrency = max(1, int(max_concurrency))
        self._thread_name_prefix = str(thread_name_prefix)
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._closed = False

        # 每个 Agent 的等待队列：agent_id -> deque[(future, fn, args, kwargs)]
        self._pending: Dict[str, Deque[Tuple[Future, Callable[..., Any],
                                             tuple, dict]]] = {}
        # 当前可被调度（有 pending 且未 active）的 Agent 队列
        self._ready: Deque[str] = deque()
        self._ready_set: Set[str] = set()
        # 已经占用槽位的 Agent（任务已派发给 worker 或正在 worker 中）
        self._active: Set[str] = set()
        self._active_count = 0
        # 已派发、等待 worker 线程取走的任务
        self._dispatch_queue: Deque[Tuple[str, Future, Callable[..., Any],
                                         tuple, dict]] = deque()

        self._workers: List[threading.Thread] = []
        for index in range(self.max_concurrency):
            worker = threading.Thread(
                target=self._worker_loop,
                name=f"{self._thread_name_prefix}-{index + 1}",
                daemon=True,
            )
            worker.start()
            self._workers.append(worker)

    # ------------------------------------------------------------
    # 提交 / 关闭
    # ------------------------------------------------------------
    def submit(
        self,
        agent_id: str,
        fn: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Optional[Future]:
        """提交一个唤醒任务。

        返回 Future；同一个 agent 的后续任务会排队等待前一个完成。
        WakePool 已关闭或提交失败时返回 None。
        """
        key = str(agent_id or "").strip() or "__default__"
        with self._condition:
            if self._closed:
                return None
            future: Future = Future()
            queue = self._pending.get(key)
            if queue is None:
                queue = deque()
                self._pending[key] = queue
            queue.append((future, fn, args, kwargs))
            if key not in self._active and key not in self._ready_set:
                self._ready.append(key)
                self._ready_set.add(key)
            self._schedule_locked()
            return future

    def shutdown(
        self,
        *,
        wait: bool = False,
        timeout: float = 5.0,
    ) -> None:
        """停止接收新任务，取消未开始任务；可选等待在途任务完成。"""
        with self._condition:
            if self._closed:
                return
            self._closed = True
            for queue in self._pending.values():
                for future, _fn, _args, _kwargs in queue:
                    future.cancel()
            self._pending.clear()
            self._ready.clear()
            self._ready_set.clear()
            # 已派发给 worker 队列但尚未被取走的任务：取消并释放槽位。
            while self._dispatch_queue:
                agent_id, future, _fn, _args, _kwargs = (
                    self._dispatch_queue.popleft())
                future.cancel()
                if agent_id in self._active:
                    self._active.discard(agent_id)
                    self._active_count = max(0, self._active_count - 1)
            self._condition.notify_all()
        if wait:
            self.wait_idle(timeout=timeout)

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        """等待所有已提交任务完成；返回是否在超时前空闲。"""
        deadline = (time.monotonic() + timeout) if timeout is not None else None

        def is_idle() -> bool:
            return (
                self._active_count == 0
                and not self._pending
                and not self._ready
                and not self._dispatch_queue
            )

        with self._condition:
            while not is_idle():
                if deadline is None:
                    self._condition.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(timeout=remaining)
            return True

    def snapshot(self) -> Dict[str, Any]:
        with self._condition:
            return {
                "max_concurrency": self.max_concurrency,
                "active_count": self._active_count,
                "active_agents": sorted(self._active),
                "pending_agents": sorted(self._pending),
                "pending_tasks": sum(len(q) for q in self._pending.values()),
                "ready_agents": list(self._ready),
                "closed": self._closed,
            }

    # ------------------------------------------------------------
    # 内部调度
    # ------------------------------------------------------------
    def _schedule_locked(self) -> None:
        """在持锁状态下，把 ready Agent 的任务派发给 worker。"""
        while (
            not self._closed
            and self._active_count < self.max_concurrency
            and self._ready
        ):
            agent_id = self._ready.popleft()
            self._ready_set.discard(agent_id)
            queue = self._pending.get(agent_id)
            if not queue:
                self._pending.pop(agent_id, None)
                continue
            future, fn, args, kwargs = queue.popleft()
            if not queue:
                self._pending.pop(agent_id, None)
            if future.cancelled():
                # future 在排队期间被取消；如果该 Agent 还有后续任务，
                # 重新放回 ready 队列尾部，避免被吞掉。
                if queue:
                    self._enqueue_ready_locked(agent_id)
                continue
            self._active.add(agent_id)
            self._active_count += 1
            self._dispatch_queue.append(
                (agent_id, future, fn, args, kwargs))
        self._condition.notify_all()

    def _enqueue_ready_locked(self, agent_id: str) -> None:
        if agent_id in self._ready_set or agent_id in self._active:
            return
        if agent_id not in self._pending:
            return
        self._ready.append(agent_id)
        self._ready_set.add(agent_id)

    def _worker_loop(self) -> None:
        while True:
            with self._condition:
                while not self._dispatch_queue and not self._closed:
                    self._condition.wait()
                if not self._dispatch_queue:
                    if self._closed:
                        return
                    continue
                agent_id, future, fn, args, kwargs = (
                    self._dispatch_queue.popleft())
            self._run_task(agent_id, future, fn, args, kwargs)

    def _run_task(
        self,
        agent_id: str,
        future: Future,
        fn: Callable[..., Any],
        args: tuple,
        kwargs: dict,
    ) -> None:
        started = False
        try:
            started = future.set_running_or_notify_cancel()
            if started:
                result = fn(*args, **kwargs)
                try:
                    future.set_result(result)
                except Exception:                             # noqa: BLE001
                    pass
        except BaseException as exc:                           # noqa: BLE001
            logger.debug(
                "WakePool task failed: agent=%s error=%s",
                agent_id, exc, exc_info=True)
            if started:
                try:
                    future.set_exception(exc)
                except Exception:                             # noqa: BLE001
                    pass
        finally:
            with self._condition:
                self._active.discard(agent_id)
                self._active_count = max(0, self._active_count - 1)
                if self._closed:
                    self._pending.pop(agent_id, None)
                else:
                    self._enqueue_ready_locked(agent_id)
                self._schedule_locked()
                self._condition.notify_all()


__all__ = ["WakePool"]
