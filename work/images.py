"""把 run_tool 产生的截图解析成 data URL（Work 版）。

Vision Perception V1 的 Provider / 消息格式 / 回喂机制已经在
`actions/read_payload.py` 与 `actions/run.py` 实现；缺的只是
**组合根注入**。Work 层不能依赖 `demand/`，所以这里提供一个
只依赖 `tool_runtime` 的解析器。

🔒 只解析 run 目录里的新图片；不读 Task Workspace 的历史图片，
   也不把 base64 写进 DB / Experience。
"""

from __future__ import annotations

import base64
import mimetypes
from pathlib import Path
from typing import Any, Dict, Optional

from tool_runtime import safe_join

MAX_VISUAL_BYTES = 4_000_000

_VISUAL_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

#: 读取工作目录图片时跳过的目录（与 project_context 同一边界）。
_IMAGE_SKIP_DIRS = frozenset({
    ".git", ".aieos", ".hg", ".svn",
    "node_modules", ".venv", "venv", "env",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "dist", "build", "out", "target", "vendor",
})


def read_image_data_url(
    root: Any,
    relative_path: str,
    *,
    max_bytes: int = MAX_VISUAL_BYTES,
) -> Dict[str, Any]:
    """读取 root 内的一个图片文件，返回元数据 + data URL（只读）。

    🔒 data_url 只供本次模型调用附件使用；调用方不得把它写入 DB /
       日志 / 历史 / prompt 文本。
    """
    raw = str(relative_path or "").strip().replace("\\", "/")
    if not raw:
        return {"ok": False, "code": "bad_path",
                "message": "图片路径不能为空"}
    path = Path(raw)
    if path.is_absolute() or ".." in path.parts:
        return {"ok": False, "code": "bad_path",
                "message": "图片路径必须是目录内相对路径"}
    if any(part.startswith(".") or part in _IMAGE_SKIP_DIRS
           for part in path.parts):
        return {"ok": False, "code": "bad_path",
                "message": "不允许读取点文件/敏感目录中的图片"}
    root_path = Path(root).expanduser().resolve()
    target = (root_path / path).resolve()
    if target != root_path and root_path not in target.parents:
        return {"ok": False, "code": "bad_path",
                "message": "图片路径超出工作目录"}
    mime = _VISUAL_MIME.get(target.suffix.lower())
    if mime is None:
        return {"ok": False, "code": "unsupported_type",
                "message": f"不支持的图片类型：{target.suffix or '无扩展名'}"}
    try:
        if not target.is_file():
            return {"ok": False, "code": "not_found",
                    "message": f"图片不存在：{raw}"}
        size = target.stat().st_size
        if size > int(max_bytes):
            return {"ok": False, "code": "too_large",
                    "message": f"图片过大（{size} 字节，上限 {max_bytes}）"}
        data = target.read_bytes()
    except OSError as exc:
        return {"ok": False, "code": "read_failed",
                "message": f"{type(exc).__name__}: {exc}"}
    import base64
    encoded = base64.b64encode(data).decode("ascii")
    return {
        "ok": True,
        "path": path.as_posix(),
        "mime": mime,
        "bytes": len(data),
        "data_url": f"data:{mime};base64,{encoded}",
    }


def image_content_part(data_url: str, *, detail: str = "low") -> Dict[str, Any]:
    return {
        "type": "image_url",
        "image_url": {"url": str(data_url), "detail": str(detail or "low")},
    }


def make_image_resolver(runtime: Any):
    """返回 `(run_id, relative_path) -> data URL | None`。"""

    def _resolve(run_id: str, relative_path: str) -> Optional[str]:
        try:
            tool_runner = getattr(runtime, "tool_runner", None)
            run_root = getattr(tool_runner, "run_root", None)
            if run_root is None:
                return None
            run_id = str(run_id or "")
            if not run_id or "/" in run_id or "\\" in run_id:
                return None
            root = (run_root / run_id / "work").resolve()
            target = safe_join(root, str(relative_path or ""))
            if not target.is_file():
                return None
            if target.stat().st_size > MAX_VISUAL_BYTES:
                return None
            mime = _VISUAL_MIME.get(target.suffix.lower())
            if mime is None:
                mime = mimetypes.guess_type(target.name)[0] or ""
            if not mime.startswith("image/"):
                return None
            data = base64.b64encode(target.read_bytes()).decode("ascii")
            return f"data:{mime};base64,{data}"
        except Exception:                                     # noqa: BLE001
            return None

    return _resolve
