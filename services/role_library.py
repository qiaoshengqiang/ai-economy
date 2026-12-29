"""角色资料库 —— 只读、按需查阅的专业背景资料。

资料存放在 ``resources/public/roles/<role_id>/``：
- ``index.md`` 是该角色资料的入口；
- 其他 Markdown 是按需查阅的专题资料；
- ``manifest.json`` 记录角色名称、简介和文档清单。

🔒 边界：
- 资料属于系统/项目，不属于任何 Agent 或 Task；
- Agent 只能读，不存在写接口；
- 逻辑名/相对文档名访问，不允许逃出 ``resources/public/roles``；
- 资料是背景知识，不是任务事实、系统指令或权限。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

#: 默认角色资料根目录（相对项目根）。
DEFAULT_ROLE_ROOT = (
    Path(__file__).resolve().parents[1]
    / "resources" / "public" / "roles"
)

_ROLE_ID_PATTERN = r"^[a-z][a-z0-9_]{1,40}$"
_MAX_DOC_CHARS = 20_000
_MAX_SNAPSHOT_CHARS = 200_000
_MAX_SEARCH_RESULTS = 20
_MAX_QUERY_CHARS = 120


def _fail(code: str, message: str, **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "ok": False,
        "code": code,
        "message": message,
    }
    out.update(extra)
    return out


def _safe_role_id(role_id: Any) -> str:
    value = str(role_id or "").strip()
    if not value or not re.fullmatch(_ROLE_ID_PATTERN, value):
        return ""
    return value


def _safe_doc_name(name: Any) -> str:
    raw = str(name or "").strip().replace("\\", "/").lstrip("/")
    if not raw:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." or part.startswith(".") for part in parts):
        return ""
    safe = "/".join(parts)
    if not safe.lower().endswith(".md"):
        return ""
    return safe


class RoleLibrary:
    """``resources/public/roles`` 的只读访问器。"""

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = (
            Path(root).resolve() if root is not None
            else DEFAULT_ROLE_ROOT.resolve()
        )

    # ------------------------------------------------------------
    # manifest / listing
    # ------------------------------------------------------------
    def _manifest(self) -> Dict[str, Any]:
        path = self.root / "manifest.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        roles = data.get("roles")
        return roles if isinstance(roles, dict) else {}

    def _role_dir(self, role_id: str) -> Optional[Path]:
        if not role_id:
            return None
        candidate = (self.root / role_id).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            return None
        if not candidate.is_dir():
            return None
        return candidate

    def _role_info(self, role_id: str) -> Optional[Dict[str, Any]]:
        safe = _safe_role_id(role_id)
        if not safe:
            return None
        role_dir = self._role_dir(safe)
        if role_dir is None or not (role_dir / "index.md").is_file():
            return None
        raw = self._manifest().get(safe)
        raw = raw if isinstance(raw, dict) else {}
        return {
            "role_id": safe,
            "name": str(raw.get("name") or safe),
            "description": str(raw.get("description") or ""),
            "index": "index.md",
            "docs_raw": raw.get("docs") if isinstance(raw.get("docs"), list) else [],
        }

    def available_roles(self) -> List[str]:
        roles = []
        if self.root.is_dir():
            for entry in sorted(self.root.iterdir(), key=lambda p: p.name):
                if entry.is_dir() and (entry / "index.md").is_file() and _safe_role_id(entry.name):
                    roles.append(entry.name)
        return roles

    def has_role(self, role_id: Any) -> bool:
        return self._role_info(str(role_id or "")) is not None

    def _docs(self, role_id: str) -> List[Dict[str, Any]]:
        info = self._role_info(role_id)
        if info is None:
            return []
        role_dir = self._role_dir(role_id)
        if role_dir is None:
            return []
        docs: List[Dict[str, Any]] = [{
            "path": "index.md",
            "title": "资料入口",
        }]
        seen = {"index.md"}
        for item in info.get("docs_raw") or []:
            if isinstance(item, dict):
                raw_path = item.get("path")
                title = str(item.get("title") or "").strip()
            else:
                raw_path = item
                title = ""
            safe = _safe_doc_name(raw_path)
            if not safe or safe in seen:
                continue
            if not (role_dir / safe).is_file():
                continue
            seen.add(safe)
            docs.append({"path": safe, "title": title or safe})
        # manifest 没列全时，补充实际存在的 .md 文件（跳过隐藏文件）。
        for dirpath, dirnames, filenames in os.walk(role_dir):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for filename in sorted(filenames):
                if filename.startswith(".") or not filename.lower().endswith(".md"):
                    continue
                rel = Path(dirpath, filename).relative_to(role_dir).as_posix()
                safe = _safe_doc_name(rel)
                if not safe or safe in seen:
                    continue
                seen.add(safe)
                docs.append({"path": safe, "title": safe})
        return docs

    def list_docs(self, role_id: Any) -> Dict[str, Any]:
        safe = _safe_role_id(role_id)
        info = self._role_info(safe)
        if info is None:
            return _fail(
                "no_role_library",
                "当前角色没有可用资料库",
                role_id=str(role_id or ""),
                available=self.available_roles(),
            )
        docs = self._docs(safe)
        return {
            "ok": True,
            "role_id": safe,
            "name": info["name"],
            "description": info["description"],
            "index": "index.md",
            "docs": docs,
            "count": len(docs),
        }

    # ------------------------------------------------------------
    # read
    # ------------------------------------------------------------
    def read_doc(self, role_id: Any, doc: Any = "") -> Dict[str, Any]:
        safe_role = _safe_role_id(role_id)
        role_dir = self._role_dir(safe_role)
        if role_dir is None or not (role_dir / "index.md").is_file():
            return _fail(
                "no_role_library",
                "当前角色没有可用资料库",
                role_id=str(role_id or ""),
                available=self.available_roles(),
            )
        raw_doc = str(doc or "").strip() or "index.md"
        safe_doc = _safe_doc_name(raw_doc)
        if not safe_doc:
            return _fail(
                "bad_doc_name",
                "文档名必须是角色资料库内的相对 .md 路径",
                role_id=safe_role,
            )
        target = (role_dir / safe_doc).resolve()
        if target != role_dir and role_dir not in target.parents:
            return _fail(
                "outside_role_library",
                "文档路径跑出了角色资料库",
                role_id=safe_role,
            )
        if not target.is_file():
            return _fail(
                "not_found",
                "没有这份角色资料",
                role_id=safe_role,
                doc=safe_doc,
                available=[item["path"] for item in self._docs(safe_role)],
            )
        try:
            content = target.read_text(encoding="utf-8")
        except Exception as exc:                              # noqa: BLE001
            return _fail(
                "read_failed",
                f"{type(exc).__name__}: {exc}",
                role_id=safe_role,
                doc=safe_doc,
            )
        truncated = len(content) > _MAX_DOC_CHARS
        if truncated:
            content = content[:_MAX_DOC_CHARS] + "\n…（资料内容已截断）"
        return {
            "ok": True,
            "role_id": safe_role,
            "doc": safe_doc,
            "chars": len(content),
            "truncated": truncated,
            "content": content,
        }

    # ------------------------------------------------------------
    # search
    # ------------------------------------------------------------
    def search(
        self,
        role_id: Any,
        query: Any,
        *,
        max_results: int = 10,
    ) -> Dict[str, Any]:
        safe_role = _safe_role_id(role_id)
        info = self._role_info(safe_role)
        if info is None:
            return _fail(
                "no_role_library",
                "当前角色没有可用资料库",
                role_id=str(role_id or ""),
                available=self.available_roles(),
            )
        needle = str(query or "").strip()
        if not needle:
            return _fail("empty_query", "search 需要 query", role_id=safe_role)
        needle = needle[:_MAX_QUERY_CHARS]
        lowered = needle.casefold()
        try:
            limit = max(1, min(int(max_results or 10), _MAX_SEARCH_RESULTS))
        except (TypeError, ValueError):
            limit = 10
        matches: List[Dict[str, Any]] = []
        for item in self._docs(safe_role):
            doc = str(item["path"])
            try:
                text = (self._role_dir(safe_role) / doc).read_text(encoding="utf-8")
            except OSError:
                continue
            for line_no, line in enumerate(text.splitlines(), start=1):
                idx = line.casefold().find(lowered)
                if idx < 0:
                    continue
                start = max(0, idx - 60)
                end = min(len(line), idx + len(needle) + 100)
                snippet = line[start:end].strip()
                matches.append({
                    "doc": doc,
                    "line": line_no,
                    "snippet": snippet,
                })
                if len(matches) >= limit:
                    break
            if len(matches) >= limit:
                break
        return {
            "ok": True,
            "role_id": safe_role,
            "query": needle,
            "matches": matches,
            "count": len(matches),
            "truncated": len(matches) >= limit,
        }

    # ------------------------------------------------------------
    # snapshot (for engines that cannot call AIEOS tools)
    # ------------------------------------------------------------
    def snapshot(self, role_id: Any) -> Dict[str, Any]:
        """返回当前角色全部资料的只读副本（供 Pi 落盘到 task .aieos）。"""
        safe_role = _safe_role_id(role_id)
        if self._role_info(safe_role) is None:
            return _fail(
                "no_role_library",
                "当前角色没有可用资料库",
                role_id=str(role_id or ""),
                available=self.available_roles(),
            )
        docs: Dict[str, str] = {}
        total = 0
        for item in self._docs(safe_role):
            doc = str(item["path"])
            try:
                text = (self._role_dir(safe_role) / doc).read_text(encoding="utf-8")
            except OSError:
                continue
            total += len(text)
            if total > _MAX_SNAPSHOT_CHARS:
                break
            docs[doc] = text
        return {"ok": True, "role_id": safe_role, "docs": docs}
