"""
ProjectLock —— 同一项目目录同时只允许一个 Task 修改
=====================================================

    Project A ──► task_1（持有锁）
                task_2（拒绝：项目忙）

🔒 直接修改用户项目时，两个 Agent 同时写同一目录会产生不可预期的覆盖。
   这不是 Workspace 的逻辑锁，而是**进程/宿主机级**的目录互斥。

实现：`PlatformAdapter.file_lock`（POSIX 上是 `fcntl.flock`；
Windows 适配见 `core/platform_support/windows.py`），锁文件放在 AIEOS
运行目录，不写用户项目。
"""

from __future__ import annotations

import hashlib
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional

from core.platform_support import PlatformAdapter, default_platform


class ProjectBusyError(RuntimeError):
    """项目目录正在被另一个 Task 使用。"""


def paths_overlap(first: object, second: object) -> bool:
    """两个目录相同，或其中一个是另一个的父目录 / 子目录。"""
    left = Path(first).expanduser().resolve()
    right = Path(second).expanduser().resolve()
    return left == right or left in right.parents or right in left.parents


class ProjectLock:
    def __init__(
        self,
        path: Path,
        handle,
        *,
        platform: Optional[PlatformAdapter] = None,
        on_release: Optional[Callable[[], None]] = None,
    ) -> None:
        self.path = path
        self.handle = handle
        self.platform = platform or default_platform()
        self._on_release = on_release

    def release(self) -> None:
        if self.handle is None:
            return
        handle = self.handle
        self.handle = None
        try:
            self.platform.file_unlock(handle)
        finally:
            handle.close()
            if self._on_release is not None:
                callback = self._on_release
                self._on_release = None
                callback()


class ProjectLockManager:
    def __init__(
        self,
        root: Optional[Path] = None,
        *,
        platform: Optional[PlatformAdapter] = None,
    ) -> None:
        self.root = Path(
            root or Path(__file__).resolve().parent.parent
            / "runs" / "project_locks"
        ).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.platform = platform or default_platform()
        self._registry_lock = threading.RLock()
        self._active_paths: set[Path] = set()

    def _lock_path(self, project_path: Path) -> Path:
        digest = hashlib.sha256(
            str(Path(project_path).expanduser().resolve()).encode("utf-8")
        ).hexdigest()[:24]
        return self.root / f"{digest}.lock"

    def acquire(self, project_path: Path) -> ProjectLock:
        resolved = Path(project_path).expanduser().resolve()
        with self._registry_lock:
            for active in self._active_paths:
                if paths_overlap(active, resolved):
                    raise ProjectBusyError(
                        f"项目目录正在被另一个 Task 使用：{project_path}")
            path = self._lock_path(resolved)
            handle = open(path, "a+")
            try:
                self.platform.file_lock(handle, blocking=False)
            except BlockingIOError as exc:
                handle.close()
                raise ProjectBusyError(
                    f"项目目录正在被另一个 Task 使用：{project_path}"
                ) from exc
            except Exception:
                handle.close()
                raise
            self._active_paths.add(resolved)

        def _release() -> None:
            with self._registry_lock:
                self._active_paths.discard(resolved)

        return ProjectLock(
            path, handle, platform=self.platform, on_release=_release)

    @contextmanager
    def hold(self, project_path: Path) -> Iterator[ProjectLock]:
        lock = self.acquire(project_path)
        try:
            yield lock
        finally:
            lock.release()


__all__ = [
    "ProjectBusyError", "ProjectLock", "ProjectLockManager",
    "paths_overlap",
]
