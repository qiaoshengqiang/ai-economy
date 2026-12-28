"""WorkEnvironment —— 真实工作目录的薄访问层。

职责：
    · 把真实 workdir 的相对路径安全解析到目录内部；
    · 提供真实文件系统读写 / 编辑 / 列表 / 搜索；
    · 给 Builtin 原生工具提供统一入口。

🔒 边界：
    · 不替代 Workspace Core（逻辑 Workspace 仍保留给 Team / 旧路径）；
    · 不替代 TaskDirectory（继续负责 tasks/<id>/.aieos 元数据）；
    · 不把 Pi 的原生 read/write/edit/bash 改到本层；
    · 不是 OS 级沙箱，只保证路径不逃出 workdir。
"""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

MAX_READ_FILE_BYTES = 1_000_000
MAX_READ_LINES = 400
MAX_READ_CHARS = 20_000
MAX_LIST_ENTRIES = 300
MAX_SEARCH_RESULTS = 20
MAX_SEARCH_FILES = 1_000
MAX_SEARCH_CHARS_PER_FILE = 200_000

_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".tox", "dist", "build", "coverage", ".next", ".nuxt",
})
_SKIP_FILES = frozenset({".DS_Store", "Thumbs.db"})


class WorkEnvironmentError(Exception):
    """工作目录访问错误。"""


class WorkEnvironment:
    """真实 workdir 的文件访问与路径边界。"""

    def __init__(self, workdir: Path, *, task_directory: Any = None) -> None:
        self.workdir = Path(workdir).expanduser().resolve()
        self.task_directory = task_directory
        if not self.workdir.is_dir():
            raise WorkEnvironmentError(
                f"工作目录不存在或不是目录：{self.workdir}")

    # ------------------------------------------------------------
    # 路径安全
    # ------------------------------------------------------------
    def resolve(
        self, relative_path: Any, *, allow_root: bool = False,
    ) -> Path:
        raw = str(relative_path or "").strip().replace("\\", "/")
        if not raw or raw == ".":
            if allow_root:
                return self.workdir
            raise WorkEnvironmentError("path 不能为空")
        candidate_path = Path(raw)
        if candidate_path.is_absolute() or raw.startswith("~"):
            raise WorkEnvironmentError("path 必须是相对工作目录的路径")
        if ".." in candidate_path.parts:
            raise WorkEnvironmentError("path 不能包含 ..")
        candidate = (self.workdir / candidate_path).resolve()
        if candidate != self.workdir and self.workdir not in candidate.parents:
            raise WorkEnvironmentError("path 超出工作目录")
        return candidate

    def relative(self, path: Path) -> str:
        resolved = Path(path).resolve()
        if resolved == self.workdir:
            return "."
        if self.workdir not in resolved.parents:
            raise WorkEnvironmentError("path 超出工作目录")
        return resolved.relative_to(self.workdir).as_posix()

    # ------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------
    def stat(self, relative_path: Any) -> Dict[str, Any]:
        raw = str(relative_path or "").strip()
        try:
            target = self.resolve(relative_path)
        except WorkEnvironmentError as exc:
            return {"ok": False, "path": raw, "code": "bad_path",
                    "message": str(exc)}
        if not target.exists():
            return {"ok": False, "path": raw, "code": "not_found",
                    "message": "文件或目录不存在"}
        try:
            info = target.stat()
        except OSError as exc:
            return {"ok": False, "path": raw, "code": "stat_failed",
                    "message": f"{type(exc).__name__}: {exc}"}
        return {
            "ok": True,
            "path": self.relative(target),
            "type": "directory" if target.is_dir() else "file",
            "bytes": int(info.st_size),
        }

    def read_text(
        self,
        relative_path: Any,
        *,
        start_line: int = 1,
        max_lines: int = 200,
    ) -> Dict[str, Any]:
        raw = str(relative_path or "").strip()
        try:
            target = self.resolve(relative_path)
        except WorkEnvironmentError as exc:
            return {"ok": False, "path": raw, "code": "bad_path",
                    "message": str(exc)}
        if not target.is_file():
            return {"ok": False, "path": raw, "code": "not_found",
                    "message": "没有这个文件"}
        try:
            size = target.stat().st_size
        except OSError as exc:
            return {"ok": False, "path": raw, "code": "stat_failed",
                    "message": f"{type(exc).__name__}: {exc}"}
        if size > MAX_READ_FILE_BYTES:
            return {
                "ok": False, "path": raw, "code": "file_too_large",
                "message": (
                    f"文件 {size} bytes 超过上限 {MAX_READ_FILE_BYTES} bytes"),
            }
        try:
            with target.open("r", encoding="utf-8") as handle:
                lines = handle.readlines()
        except UnicodeDecodeError:
            return {"ok": False, "path": raw, "code": "binary_file",
                    "message": "不是 UTF-8 文本文件"}
        except OSError as exc:
            return {"ok": False, "path": raw, "code": "read_failed",
                    "message": f"{type(exc).__name__}: {exc}"}
        start = max(1, int(start_line or 1))
        limit = max(1, min(int(max_lines or 200), MAX_READ_LINES))
        total_lines = len(lines)
        selected = lines[start - 1:start - 1 + limit]
        content = "".join(selected)
        truncated = False
        if len(content) > MAX_READ_CHARS:
            content = content[:MAX_READ_CHARS] + "\n…（字符数已截断）"
            truncated = True
        if start - 1 + len(selected) < total_lines:
            truncated = True
        end_line = start + len(content.splitlines()) - 1 if content else start - 1
        next_start = (
            start + len(selected)
            if start - 1 + len(selected) < total_lines else None)
        out = {
            "ok": True,
            "path": self.relative(target),
            "start_line": start,
            "end_line": max(start, end_line),
            "total_lines": total_lines,
            "content": content,
            "truncated": truncated,
        }
        if next_start is not None:
            out["next_start_line"] = next_start
        return out

    # ------------------------------------------------------------
    # 写入 / 编辑 / 删除
    # ------------------------------------------------------------
    def write_text(
        self,
        relative_path: Any,
        content: Any,
        *,
        mode: str = "create",
    ) -> Dict[str, Any]:
        raw = str(relative_path or "").strip()
        write_mode = str(mode or "create").strip().lower()
        if write_mode in ("overwrite",):
            write_mode = "replace"
        if write_mode not in ("create", "replace", "append"):
            return {"ok": False, "path": raw, "code": "bad_mode",
                    "message": "write_mode 只能是 create / replace / append"}
        try:
            target = self.resolve(relative_path)
        except WorkEnvironmentError as exc:
            return {"ok": False, "path": raw, "code": "bad_path",
                    "message": str(exc)}
        if target == self.workdir or target.is_dir():
            return {"ok": False, "path": raw, "code": "bad_path",
                    "message": "path 指向目录，不能当文件写"}
        body = content if isinstance(content, str) else str(content or "")
        try:
            if write_mode == "create":
                if target.exists():
                    return {"ok": False, "path": raw, "code": "already_exists",
                            "message": "文件已存在；覆盖请用 replace"}
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(body, encoding="utf-8")
            elif write_mode == "replace":
                if not target.is_file():
                    return {"ok": False, "path": raw, "code": "not_found",
                            "message": "文件不存在；创建请用 create"}
                target.write_text(body, encoding="utf-8")
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("a", encoding="utf-8") as handle:
                    handle.write(body)
        except OSError as exc:
            return {"ok": False, "path": raw, "code": "write_failed",
                    "message": f"{type(exc).__name__}: {exc}"}
        return {
            "ok": True,
            "path": self.relative(target),
            "mode": write_mode,
            "chars": len(body),
        }

    def edit_text(
        self,
        relative_path: Any,
        old_string: Any,
        new_string: Any,
        *,
        replace_all: bool = False,
    ) -> Dict[str, Any]:
        raw = str(relative_path or "").strip()
        old = old_string if isinstance(old_string, str) else str(old_string or "")
        new = new_string if isinstance(new_string, str) else str(new_string or "")
        if not old:
            return {"ok": False, "path": raw, "code": "empty_old_string",
                    "message": "old_string 不能为空"}
        try:
            target = self.resolve(relative_path)
        except WorkEnvironmentError as exc:
            return {"ok": False, "path": raw, "code": "bad_path",
                    "message": str(exc)}
        if not target.is_file():
            return {"ok": False, "path": raw, "code": "not_found",
                    "message": "没有这个文件"}
        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return {"ok": False, "path": raw, "code": "binary_file",
                    "message": "不是 UTF-8 文本文件"}
        except OSError as exc:
            return {"ok": False, "path": raw, "code": "read_failed",
                    "message": f"{type(exc).__name__}: {exc}"}
        count = text.count(old)
        if count == 0:
            return {"ok": False, "path": raw, "code": "old_not_found",
                    "message": "没有找到 old_string"}
        if count > 1 and not replace_all:
            return {
                "ok": False, "path": raw, "code": "old_not_unique",
                "message": f"old_string 出现 {count} 次；请提供更长的唯一片段",
            }
        updated = (
            text.replace(old, new) if replace_all
            else text.replace(old, new, 1))
        try:
            target.write_text(updated, encoding="utf-8")
        except OSError as exc:
            return {"ok": False, "path": raw, "code": "write_failed",
                    "message": f"{type(exc).__name__}: {exc}"}
        return {
            "ok": True,
            "path": self.relative(target),
            "replacements": count if replace_all else 1,
            "chars": len(updated),
        }

    def delete(self, relative_path: Any) -> Dict[str, Any]:
        raw = str(relative_path or "").strip()
        try:
            target = self.resolve(relative_path)
        except WorkEnvironmentError as exc:
            return {"ok": False, "path": raw, "code": "bad_path",
                    "message": str(exc)}
        if not target.exists():
            return {"ok": False, "path": raw, "code": "not_found",
                    "message": "没有这个文件"}
        if target.is_dir():
            return {"ok": False, "path": raw, "code": "is_directory",
                    "message": "只能删除文件"}
        try:
            target.unlink()
        except OSError as exc:
            return {"ok": False, "path": raw, "code": "delete_failed",
                    "message": f"{type(exc).__name__}: {exc}"}
        return {"ok": True, "path": self.relative(target), "deleted": True}

    # ------------------------------------------------------------
    # 列表 / 搜索 / 树
    # ------------------------------------------------------------
    def list_files(
        self,
        path: Any = "",
        *,
        max_entries: int = 200,
    ) -> Dict[str, Any]:
        raw = str(path or "").strip()
        try:
            target = self.resolve(path, allow_root=True)
        except WorkEnvironmentError as exc:
            return {"ok": False, "path": raw, "code": "bad_path",
                    "message": str(exc)}
        if not target.exists():
            return {"ok": False, "path": raw, "code": "not_found",
                    "message": "目录不存在"}
        if target.is_file():
            return {
                "ok": True, "path": self.relative(target), "entries": [{
                    "path": self.relative(target), "type": "file",
                    "bytes": target.stat().st_size,
                }], "truncated": False,
            }
        limit = max(1, min(int(max_entries or 200), MAX_LIST_ENTRIES))
        entries: List[Dict[str, Any]] = []
        base = self.relative(target)
        base_part = "" if base == "." else base
        for dirpath, dirnames, filenames in os.walk(target):
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in _SKIP_DIRS and not d.startswith("."))
            current = Path(dirpath)
            for name in sorted(dirnames):
                rel = self.relative(current / name)
                entries.append({"path": rel, "type": "directory"})
                if len(entries) >= limit:
                    break
            if len(entries) >= limit:
                break
            for name in sorted(filenames):
                if name in _SKIP_FILES or name.startswith("."):
                    continue
                child = current / name
                try:
                    size = child.stat().st_size
                except OSError:
                    size = 0
                entries.append({
                    "path": self.relative(child), "type": "file",
                    "bytes": int(size),
                })
                if len(entries) >= limit:
                    break
            if len(entries) >= limit:
                break
        return {
            "ok": True,
            "path": base_part or ".",
            "entries": entries,
            "truncated": len(entries) >= limit,
        }

    def search_text(
        self,
        query: Any,
        *,
        path: Any = "",
        glob: Any = "",
        max_results: int = MAX_SEARCH_RESULTS,
        case_sensitive: bool = True,
        context_lines: int = 0,
    ) -> Dict[str, Any]:
        needle = str(query or "")
        if not needle:
            return {"ok": False, "code": "bad_query",
                    "message": "query 不能为空"}
        raw_path = str(path or "").strip()
        try:
            root = self.resolve(path, allow_root=True)
        except WorkEnvironmentError as exc:
            return {"ok": False, "path": raw_path, "code": "bad_path",
                    "message": str(exc)}
        if not root.exists():
            return {"ok": False, "path": raw_path, "code": "not_found",
                    "message": "搜索路径不存在"}
        pattern = str(glob or "").strip()
        limit = max(1, min(int(max_results or MAX_SEARCH_RESULTS),
                           MAX_SEARCH_RESULTS))
        context = max(0, min(int(context_lines or 0), 10))
        try:
            haystack = needle if case_sensitive else needle.lower()
        except Exception:                                     # noqa: BLE001
            haystack = needle
        matches: List[Dict[str, Any]] = []
        files_scanned = 0
        truncated = False
        candidates: List[Path]
        if root.is_file():
            candidates = [root]
        else:
            candidates = []
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(
                    d for d in dirnames
                    if d not in _SKIP_DIRS and not d.startswith("."))
                for name in sorted(filenames):
                    if name in _SKIP_FILES or name.startswith("."):
                        continue
                    candidate = Path(dirpath) / name
                    rel = self.relative(candidate)
                    if pattern and not (
                            fnmatch.fnmatch(rel, pattern)
                            or fnmatch.fnmatch(candidate.name, pattern)):
                        continue
                    candidates.append(candidate)
                    if len(candidates) >= MAX_SEARCH_FILES:
                        truncated = True
                        break
                if len(candidates) >= MAX_SEARCH_FILES:
                    break
        for candidate in candidates:
            if len(matches) >= limit:
                break
            try:
                if candidate.stat().st_size > MAX_READ_FILE_BYTES:
                    continue
                text = candidate.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            files_scanned += 1
            if len(text) > MAX_SEARCH_CHARS_PER_FILE:
                text = text[:MAX_SEARCH_CHARS_PER_FILE]
                truncated = True
            lines = text.splitlines()
            for line_index, line in enumerate(lines):
                target_line = line if case_sensitive else line.lower()
                if haystack not in target_line:
                    continue
                match: Dict[str, Any] = {
                    "path": self.relative(candidate),
                    "line": line_index + 1,
                    "snippet": line.strip()[:500],
                }
                if context:
                    start = max(0, line_index - context)
                    end = min(len(lines), line_index + context + 1)
                    match["context"] = [
                        {"line": idx + 1, "text": lines[idx][:500]}
                        for idx in range(start, end)
                    ]
                matches.append(match)
                if len(matches) >= limit:
                    truncated = True
                    break
        return {
            "ok": True,
            "query": needle,
            "path": raw_path or ".",
            "matches": matches,
            "total_matches": len(matches),
            "files_scanned": files_scanned,
            "truncated": truncated,
        }

    def tree(self, *, max_lines: int = 80, max_depth: int = 3) -> str:
        """渲染有界的相对文件树，用于 prompt 环境事实。"""
        lines: List[str] = []

        def walk(path: Path, depth: int) -> None:
            if len(lines) >= max_lines:
                return
            try:
                entries = sorted(
                    path.iterdir(),
                    key=lambda item: (not item.is_dir(), item.name))
            except OSError:
                return
            for item in entries:
                if len(lines) >= max_lines:
                    return
                if item.name.startswith(".") or item.name in _SKIP_DIRS:
                    continue
                rel = self.relative(item)
                if item.is_dir():
                    lines.append(f"- {rel}/")
                    if depth < max_depth:
                        walk(item, depth + 1)
                else:
                    lines.append(f"- {rel}")

        walk(self.workdir, 0)
        if not lines:
            return "（工作目录为空）"
        if len(lines) >= max_lines:
            lines.append("…（文件树已截断）")
        return "\n".join(lines)


__all__ = [
    "WorkEnvironment",
    "WorkEnvironmentError",
    "MAX_READ_FILE_BYTES",
    "MAX_READ_LINES",
    "MAX_READ_CHARS",
    "MAX_LIST_ENTRIES",
    "MAX_SEARCH_RESULTS",
]
