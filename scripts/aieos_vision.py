#!/usr/bin/env python3
"""Pi 的受控截图 CLI（AIEOS_VISION_CMD）。

用法：
    aieos_vision.py screenshot --url <url> [--out <png>] [--width 1280]
                     [--height 800] [--full-page] [--wait-ms 300]

边界：
    · 只允许本地 file://（在任务工作目录/私有 workspace 内）或
      localhost / 127.0.0.1 / ::1 的 http(s) 页面；
    · 输出图片必须落在任务工作目录、私有 workspace 或任务元数据目录内；
    · 只做截图，不执行任何用户脚本；Playwright/Chrome 来自公共工具库。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
RUNNER = Path(__file__).resolve().parent / "aieos_vision_runner.js"
NODE_MODULES = ROOT / "resources" / "public" / "tools" / "playwright" / "node_modules"
BROWSERS_PATH = ROOT / "resources" / "public" / "tools" / "playwright-browsers"


def _roots() -> list[Path]:
    roots = []
    for key in ("AIEOS_TASK_WORKSPACE", "AIEOS_PRIVATE_WORKSPACE",
                "AIEOS_TASK_META_DIR"):
        raw = os.environ.get(key, "").strip()
        if raw:
            try:
                roots.append(Path(raw).expanduser().resolve())
            except OSError:
                pass
    if not roots:
        roots.append(Path.cwd().resolve())
    return roots


def _inside(path: Path, roots: list[Path]) -> bool:
    for root in roots:
        if path == root or root in path.parents:
            return True
    return False


def _validate_out(raw: str) -> Path:
    roots = _roots()
    if raw:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = Path.cwd() / candidate
        target = candidate.resolve()
    else:
        meta = os.environ.get("AIEOS_TASK_META_DIR", "").strip()
        base = Path(meta).expanduser().resolve() if meta else roots[0]
        target = (base / "vision" / f"shot-{uuid.uuid4().hex[:8]}.png").resolve()
    if not _inside(target, roots):
        raise ValueError(
            "输出图片必须位于任务工作目录、私有 workspace 或任务元数据目录内")
    if target.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
        raise ValueError("输出路径必须是 .png / .jpg / .webp")
    return target


def _validate_url(raw: str) -> str:
    url = str(raw or "").strip()
    if not url:
        raise ValueError("需要 --url")
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme == "file":
        path = Path(unquote(parsed.path))
        if parsed.netloc and parsed.netloc not in ("", "localhost"):
            raise ValueError("file URL 不支持远程主机")
        target = path.expanduser().resolve()
        if not _inside(target, _roots()):
            raise ValueError("file:// 页面必须位于任务工作目录或私有 workspace 内")
        if not target.is_file():
            raise ValueError(f"页面文件不存在：{target}")
        return target.as_uri()
    if scheme in ("http", "https"):
        host = (parsed.hostname or "").lower()
        if host not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("截图 URL 只支持 localhost / 127.0.0.1 / ::1（或本地 file://）")
        return url
    raise ValueError("只支持 file:// 或 localhost / 127.0.0.1 / ::1 的 http(s) URL")


def screenshot(args: argparse.Namespace) -> dict:
    target = _validate_out(str(args.out or ""))
    target.parent.mkdir(parents=True, exist_ok=True)
    url = _validate_url(args.url)
    node = shutil.which("node")
    if not node:
        raise RuntimeError("找不到 node，无法截图")
    env = dict(os.environ)
    env["NODE_PATH"] = str(NODE_MODULES)
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(BROWSERS_PATH)
    payload = {
        "url": url, "out": str(target),
        "width": int(args.width), "height": int(args.height),
        "full_page": bool(args.full_page),
        "wait_ms": int(args.wait_ms),
    }
    proc = subprocess.run(
        [node, str(RUNNER), json.dumps(payload, ensure_ascii=False)],
        cwd=str(ROOT), env=env, shell=False,
        capture_output=True, text=True, timeout=75,
    )
    raw = (proc.stdout or "").strip()
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {"ok": False, "error": raw[-500:]}
    if not data.get("ok") or not target.is_file():
        raise RuntimeError(str(data.get("error") or "截图失败"))
    return {
        "ok": True,
        "path": str(target),
        "bytes": target.stat().st_size,
        "url": args.url,
        "width": int(args.width),
        "height": int(args.height),
        "full_page": bool(args.full_page),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="AIEOS Vision screenshot helper")
    sub = parser.add_subparsers(dest="command", required=True)
    shot = sub.add_parser("screenshot")
    shot.add_argument("--url", required=True)
    shot.add_argument("--out", default="")
    shot.add_argument("--width", type=int, default=1280)
    shot.add_argument("--height", type=int, default=800)
    shot.add_argument("--full-page", action="store_true")
    shot.add_argument("--wait-ms", type=int, default=300)
    args = parser.parse_args(argv)
    try:
        if args.command == "screenshot":
            data = screenshot(args)
            print(json.dumps(data, ensure_ascii=False))
            return 0
        raise ValueError(f"未知命令：{args.command}")
    except Exception as exc:                                  # noqa: BLE001
        print(f"vision failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
