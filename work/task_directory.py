"""
Task 目录 —— Pi Work 的真实工作目录与元数据边界
=================================================

    tasks/<task_id>/
      .aieos/           ← AIEOS 元数据（TASK.md / work_state.json / pi-session 等）

    <workdir>/          ← Pi 的 cwd；用户选择的目录，或系统默认 workspace/

🔒 只有一个真实工作目录概念：
    · 用户没有选择目录时，使用系统默认工作目录 <项目根>/workspace/；
    · 不再有 Task Workspace / Project 两种模式；
    · 不做快照、不做变更文件清单、不记录 manifest。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Optional


_SAFE_TASK = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")


def _safe_task_id(task_id: str) -> str:
    value = str(task_id or "").strip()
    if not value:
        raise ValueError("task_id 不能为空")
    if not _SAFE_TASK.fullmatch(value):
        raise ValueError(f"非法 task_id：{task_id!r}")
    return value


class TaskDirectory:
    def __init__(
        self,
        root: Path,
        task_id: str,
        *,
        workdir: Optional[Path] = None,
        default_workdir: Optional[Path] = None,
    ) -> None:
        self.task_id = _safe_task_id(task_id)
        root_path = Path(root).expanduser().resolve()
        self.root = root_path / self.task_id
        default = (
            Path(default_workdir).expanduser().resolve()
            if default_workdir is not None
            else (root_path.parent / "workspace")
        )
        self.workdir = (
            Path(workdir).expanduser().resolve() if workdir else default)
        self.aieos = self.root / ".aieos"
        self.session_dir = self.aieos / "pi-session"

    # ------------------------------------------------------------
    def ensure(self) -> "TaskDirectory":
        self.aieos.mkdir(parents=True, exist_ok=True)
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.workdir.mkdir(parents=True, exist_ok=True)
        if not self.workdir.is_dir():
            raise ValueError(f"工作目录不存在：{self.workdir}")
        return self

    def exists(self) -> bool:
        return self.workdir.is_dir()

    # ------------------------------------------------------------
    def resolve(self, relative_path: str) -> Path:
        """把工作目录内的相对路径解析成真实路径，拒绝逃逸。"""
        raw = str(relative_path or "").strip().lstrip("/")
        candidate = (self.workdir / raw).resolve()
        if candidate != self.workdir and self.workdir not in candidate.parents:
            raise ValueError(f"路径超出工作目录：{relative_path!r}")
        return candidate

    def write_text(self, relative_path: str, content: str) -> Path:
        target = self.resolve(relative_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content), encoding="utf-8")
        return target

    def read_text(self, relative_path: str) -> str:
        return self.resolve(relative_path).read_text(encoding="utf-8")

    def write_meta(self, name: str, content: str) -> Path:
        target = self.aieos / Path(name).name
        target.write_text(str(content), encoding="utf-8")
        return target

    def write_json(self, name: str, payload: Any) -> Path:
        return self.write_meta(
            name, json.dumps(payload, ensure_ascii=False, indent=2))


class TaskDirectoryManager:
    def __init__(self, root: Optional[Path] = None) -> None:
        self.root = Path(root or Path(__file__).resolve().parent.parent / "tasks")
        self.root = self.root.expanduser().resolve()
        #: 系统默认工作目录：用户没有选择其他目录时 Agent 在这里工作。
        self.default_workdir = self.root.parent / "workspace"

    def for_task(
        self, task_id: str, *, workdir: Optional[Path] = None,
    ) -> TaskDirectory:
        return TaskDirectory(
            self.root, task_id, workdir=workdir,
            default_workdir=self.default_workdir)

    def exists(self, task_id: str) -> bool:
        try:
            return self.for_task(task_id).exists()
        except ValueError:
            return False


__all__ = ["TaskDirectory", "TaskDirectoryManager"]
