"""
AIEOS UI Server —— 人类与 Front Agent 的唯一入口
==================================================

    Human
      ↕ 浏览器
    AIEOS UI（本文件）
      ↕
    AIEOSController
      ↕
    Front / Worker Agent / Task / Workspace

🔒 只用标准库 `http.server`，不引入新依赖。
🔒 绑定 127.0.0.1；不暴露到公网。
"""

from __future__ import annotations

import argparse
import hmac
import json
import mimetypes
import os
import re
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).resolve().parent / "static"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class SSEChange:
    """SSE 增量事件计算（纯函数，便于单测）。"""

    @staticmethod
    def between(previous, current):
        return _sse_change(previous, current)


def _sse_change(previous, current):
    """返回 change 事件 payload；无变化返回 None。"""
    if not isinstance(previous, dict) or not isinstance(current, dict):
        return None
    if previous == current:
        return None
    prev_keys = {
        str(item.get("key") or "")
        for item in (previous.get("pending_questions") or [])
        if isinstance(item, dict)
    }
    new_questions = [
        item
        for item in (current.get("pending_questions") or [])
        if isinstance(item, dict) and str(item.get("key") or "") not in prev_keys
    ]
    try:
        prev_unread = int(previous.get("activity_unread") or 0)
        curr_unread = int(current.get("activity_unread") or 0)
    except (TypeError, ValueError):
        prev_unread = curr_unread = 0
    payload = dict(current)
    payload["new_questions"] = new_questions
    payload["activity_increased"] = max(0, curr_unread - prev_unread)
    return payload


class Handler(BaseHTTPRequestHandler):
    controller = None
    web_search_token = ""
    server_version = "AIEOSUI/1.0"

    # ------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------
    def _send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path):
        if not path.is_file():
            self.send_error(404)
            return
        data = path.read_bytes()
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 1_000_000))
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _list_dirs(self, raw: str) -> dict:
        if raw:
            if not Path(raw).is_absolute():
                raise ValueError("目录浏览需要绝对路径")
            base = Path(raw).expanduser().resolve()
        else:
            base = Path.home().resolve()
        if not base.exists():
            raise ValueError("目录不存在")
        if not base.is_dir():
            raise ValueError("不是目录")
        entries = []
        for child in sorted(base.iterdir(), key=lambda p: p.name.casefold()):
            try:
                if not child.is_dir() or child.name == ".git":
                    continue
            except OSError:
                continue
            entries.append({
                "name": child.name,
                "path": str(child),
            })
        return {
            "ok": True,
            "path": str(base),
            "parent": str(base.parent) if base.parent != base else "",
            "home": str(Path.home().resolve()),
            "entries": entries,
        }

    def _write_sse(self, event: str, payload) -> bool:
        body = (
            f"event: {event}\n"
            f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        ).encode("utf-8")
        try:
            self.wfile.write(body)
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _stream_events(self) -> None:
        """SSE：状态变化推送。浏览器/桌面端断线后自动重连。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        previous = None
        last_poll = 0.0
        last_stream = object()
        last_agent_streams = object()
        last_ping = time.monotonic()
        while True:
            now = time.monotonic()
            if previous is None or now - last_poll >= 1.0:
                try:
                    current = self.controller.event_snapshot()
                except Exception as exc:                      # noqa: BLE001
                    if not self._write_sse("error", {"error": str(exc)}):
                        return
                    time.sleep(1.0)
                    continue
                if previous is None:
                    if not self._write_sse("snapshot", current):
                        return
                elif current != previous:
                    payload = _sse_change(previous, current)
                    if payload is not None and not self._write_sse(
                            "change", payload):
                        return
                previous = current
                last_poll = now
            # Front 思考流：轻量快照，约 10Hz 检查；有变化才推送。
            try:
                getter = getattr(
                    self.controller, "front_stream_snapshot", None)
                stream = getter() if callable(getter) else None
            except Exception:                                 # noqa: BLE001
                stream = None
            if stream != last_stream:
                last_stream = stream
                if not self._write_sse(
                        "front_stream", {"stream": stream}):
                    return
            try:
                getter = getattr(
                    self.controller, "agent_streams_snapshot", None)
                streams = getter() if callable(getter) else []
            except Exception:                                 # noqa: BLE001
                streams = []
            if streams != last_agent_streams:
                last_agent_streams = streams
                if not self._write_sse(
                        "agent_streams", {"streams": streams}):
                    return
            now = time.monotonic()
            if now - last_ping >= 15.0:
                try:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                last_ping = now
            time.sleep(0.1)

    # ------------------------------------------------------------
    # 短生命周期请求：结束后释放当前线程的数据库连接
    # ------------------------------------------------------------
    def _release_db_session(self) -> None:
        controller = getattr(self, "controller", None)
        runtime = getattr(controller, "rt", None)
        economy = getattr(runtime, "economy", None)
        db = getattr(economy, "db", None)
        release = getattr(db, "close_thread_session", None)
        if callable(release):
            try:
                release()
            except Exception:                                 # noqa: BLE001
                pass

    def do_GET(self):
        try:
            self._do_get()
        finally:
            self._release_db_session()

    def do_POST(self):
        try:
            self._do_post()
        finally:
            self._release_db_session()

    # ------------------------------------------------------------
    # GET
    # ------------------------------------------------------------
    def _do_get(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path in ("/", "/index.html"):
            self._send_file(STATIC / "index.html")
            return
        if path in ("/task", "/task.html"):
            self._send_file(STATIC / "task.html")
            return
        if path.startswith("/static/"):
            relative = path[len("/static/"):]
            target = (STATIC / relative).resolve()
            if STATIC.resolve() not in target.parents and target != STATIC.resolve():
                self.send_error(403)
                return
            self._send_file(target)
            return
        if path == "/api/state":
            self._send_json(self.controller.state())
            return
        if path.startswith("/api/stream-checkpoint/"):
            call_id = path[len("/api/stream-checkpoint/"):].strip()
            if not call_id or not re.fullmatch(r"[A-Za-z0-9_.:-]+", call_id):
                self.send_error(400)
                return
            checkpoint = self.controller.stream_checkpoint_for_call(call_id)
            if checkpoint is None:
                self._send_json(
                    {"ok": False, "error": "checkpoint not found"},
                    status=404)
                return
            self._send_json({"ok": True, "checkpoint": checkpoint})
            return
        if path == "/api/events":
            self._stream_events()
            return
        if path == "/api/settings":
            self._send_json(self.controller.settings_snapshot())
            return
        if path == "/api/role-library":
            self._send_json(self.controller.role_library_overview())
            return
        if path.startswith("/api/role-library/"):
            rest = path[len("/api/role-library/"):].split("/")
            role_id = rest[0].strip() if rest else ""
            if not re.fullmatch(r"[a-z][a-z0-9_]{1,40}", role_id):
                self._send_json(
                    {"ok": False, "code": "invalid_role_id",
                     "error": "invalid role_id"},
                    status=400)
                return
            if len(rest) == 2 and rest[1] == "docs":
                payload = self.controller.role_library_docs(role_id)
                self._send_json(
                    payload,
                    status=self._role_library_status(payload))
                return
            if len(rest) == 2 and rest[1] == "doc":
                query = parse_qs(parsed.query)
                doc = str((query.get("path") or [""])[0] or "").strip()
                payload = self.controller.role_library_doc(role_id, doc)
                self._send_json(
                    payload,
                    status=self._role_library_status(payload))
                return
            if len(rest) == 2 and rest[1] == "search":
                query = parse_qs(parsed.query)
                needle = str((query.get("q") or [""])[0] or "").strip()
                try:
                    limit = int(
                        str((query.get("limit") or ["10"])[0]) or "10")
                except (TypeError, ValueError):
                    limit = 10
                payload = self.controller.role_library_search(
                    role_id, needle, max_results=limit)
                self._send_json(
                    payload,
                    status=self._role_library_status(payload))
                return
            self.send_error(404)
            return
        if path == "/api/economy/balances":
            self._send_json(self.controller.economy_balances())
            return
        if path == "/api/workdir":
            query = parse_qs(parsed.query)
            requested = str((query.get("path") or [""])[0] or "").strip()
            self._send_json(self.controller.workdir_info(requested))
            return
        if path == "/api/fs/dirs":
            query = parse_qs(parsed.query)
            raw = str((query.get("path") or [""])[0] or "").strip()
            try:
                self._send_json(self._list_dirs(raw))
            except (OSError, ValueError) as exc:
                self._send_json(
                    {"ok": False, "error": str(exc)}, status=400)
            return
        if path == "/api/inbox/stats":
            self._send_json(self.controller.inbox_stats())
            return
        if path.startswith("/api/inbox/"):
            agent_id = path[len("/api/inbox/"):].strip()
            if not agent_id or not re.fullmatch(
                    r"[A-Za-z0-9_]+", agent_id):
                self.send_error(400)
                return
            query = parse_qs(parsed.query)
            try:
                limit = int(
                    str((query.get("limit") or ["50"])[0]) or "50")
            except (TypeError, ValueError):
                limit = 50
            try:
                self._send_json(self.controller.inbox_pending(
                    agent_id, limit=limit))
            except ValueError as exc:
                self._send_json(
                    {"ok": False, "error": str(exc)}, status=404)
            return
        if path == "/api/life-log":
            query = parse_qs(parsed.query)
            date = str((query.get("date") or [""])[0] or "").strip()
            agent_id = str((query.get("agent_id") or ["all"])[0]
                           or "all").strip()
            trigger = str((query.get("trigger") or ["all"])[0]
                          or "all").strip()
            try:
                payload = self.controller.life_log(
                    date=date, agent_id=agent_id, trigger=trigger)
                self._send_json(payload)
            except ValueError as exc:
                self._send_json(
                    {"ok": False, "error": str(exc)}, status=400)
            except Exception as exc:                          # noqa: BLE001
                self._send_json(
                    {"ok": False, "error": str(exc)}, status=500)
            return
        if path.startswith("/api/life-log/run/"):
            run_id = path[len("/api/life-log/run/"):].strip()
            if not run_id or not re.fullmatch(r"[A-Za-z0-9_]+", run_id):
                self._send_json(
                    {"ok": False, "error": "invalid_run_id"}, status=400)
                return
            try:
                self._send_json(self.controller.life_log_detail(run_id))
            except ValueError as exc:
                self._send_json(
                    {"ok": False, "error": str(exc)}, status=404)
            except Exception as exc:                          # noqa: BLE001
                self._send_json(
                    {"ok": False, "error": str(exc)}, status=500)
            return
        if path == "/api/activities":
            query = parse_qs(parsed.query)
            agent_id = str(
                (query.get("agent_id") or [self.controller.front_agent])[0]
                or self.controller.front_agent).strip()
            try:
                limit = int(
                    str((query.get("limit") or ["50"])[0]) or "50")
            except (TypeError, ValueError):
                limit = 50
            try:
                self._send_json(self.controller.activities(
                    agent_id, limit=limit))
            except ValueError as exc:
                self._send_json(
                    {"ok": False, "error": str(exc)}, status=404)
            return
        if path == "/api/memory":
            query = parse_qs(parsed.query)
            agent_id = str(
                (query.get("agent_id") or [self.controller.front_agent])[0]
                or self.controller.front_agent).strip()
            try:
                self._send_json(self.controller.agent_memory(agent_id))
            except ValueError as exc:
                self._send_json(
                    {"ok": False, "error": str(exc)}, status=404)
            return
        if path.startswith("/api/activities/"):
            run_id = path[len("/api/activities/"):].strip()
            if not run_id or not re.fullmatch(r"[A-Za-z0-9_]+", run_id):
                self.send_error(400)
                return
            try:
                self._send_json(self.controller.activity_detail(run_id))
            except ValueError as exc:
                self._send_json(
                    {"ok": False, "error": str(exc)}, status=404)
            return
        if path.startswith("/api/task/"):
            task_id = path[len("/api/task/"):].strip()
            if not task_id or not re.fullmatch(r"[A-Za-z0-9_.:-]+", task_id):
                self.send_error(400)
                return
            try:
                self._send_json(self.controller.task_detail(task_id))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=404)
            return
        if path == "/api/forum":
            query = parse_qs(parsed.query)
            board = str((query.get("board") or ["all"])[0] or "all").strip()
            try:
                self._send_json(self.controller.forum_list(board))
            except Exception as exc:                          # noqa: BLE001
                self._send_json({"ok": False, "error": str(exc)}, status=500)
            return
        if path == "/api/forum/thread":
            query = parse_qs(parsed.query)
            thread_id = str((query.get("thread_id") or [""])[0] or "").strip()
            if not thread_id:
                self._send_json({"ok": False, "error": "missing thread_id"},
                                status=400)
                return
            try:
                result = self.controller.forum_detail(thread_id)
                status = 200 if result.get("ok") else 404
                self._send_json(result, status=status)
            except Exception as exc:                          # noqa: BLE001
                self._send_json({"ok": False, "error": str(exc)}, status=500)
            return
        if path == "/api/health":
            self._send_json({"ok": True})
            return
        self.send_error(404)

    @staticmethod
    def _role_library_status(payload):
        if not isinstance(payload, dict) or payload.get("ok"):
            return 200
        code = str(payload.get("code") or "")
        if code in ("no_role_library", "not_found"):
            return 404
        if code == "read_failed":
            return 500
        return 400

    # ------------------------------------------------------------
    # POST
    # ------------------------------------------------------------
    def _do_post(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        payload = self._read_json()
        try:
            if path in ("/internal/web-search", "/internal/web-fetch"):
                supplied = str(
                    self.headers.get("X-AIEOS-Search-Token") or "")
                if not self.web_search_token or not hmac.compare_digest(
                        supplied, self.web_search_token):
                    self._send_json(
                        {"ok": False, "error": "forbidden"}, status=403)
                    return
                agent_id = str(
                    payload.get("agent_id") or self.controller.front_agent)
                if path == "/internal/web-search":
                    result = self.controller.web_search(
                        agent_id,
                        str(payload.get("query") or ""),
                        count=int(payload.get("count") or 5),
                        need_content=bool(payload.get("need_content", False)),
                        ori_question=str(payload.get("ori_question") or ""),
                    )
                else:
                    result = self.controller.web_fetch(
                        agent_id, str(payload.get("url") or ""))
                self._send_json({"ok": True, **result})
                return
            if path == "/api/submit":
                text = str(payload.get("text") or "").strip()
                workdir = str(payload.get("workdir") or "").strip()
                client_message_id = str(
                    payload.get("client_message_id") or "").strip()
                job_id = self.controller.submit(
                    text,
                    workdir=workdir,
                    client_message_id=client_message_id,
                )
                self._send_json({"ok": True, "job_id": job_id})
                return
            if path == "/api/retry":
                job_id = str(payload.get("job_id") or "").strip()
                new_job_id = self.controller.retry(job_id)
                self._send_json({"ok": True, "job_id": new_job_id})
                return
            if path in (
                "/api/task/archive",
                "/api/task/unarchive",
                "/api/task/delete",
            ):
                task_id = str(payload.get("task_id") or "").strip()
                try:
                    if path == "/api/task/archive":
                        result = self.controller.archive_task(task_id)
                    elif path == "/api/task/unarchive":
                        result = self.controller.unarchive_task(task_id)
                    else:
                        result = self.controller.delete_task(task_id)
                except ValueError as exc:
                    self._send_json(
                        {"ok": False, "error": str(exc)}, status=400)
                    return
                self._send_json(result)
                return
            if path == "/api/answer":
                question_id = str(
                    payload.get("question_id") or "").strip()
                task_id = str(payload.get("task_id") or "").strip()
                answer = str(payload.get("answer") or "").strip()
                option_id = str(payload.get("option_id") or "").strip()
                if question_id:
                    job_id = self.controller.answer_front_question(
                        question_id, answer, option_id=option_id)
                else:
                    job_id = self.controller.answer_question(
                        task_id, answer, option_id=option_id)
                self._send_json({"ok": True, "job_id": job_id})
                return
            if path == "/api/memory/delete":
                agent_id = str(
                    payload.get("agent_id")
                    or self.controller.front_agent).strip()
                try:
                    result = self.controller.delete_agent_memory(
                        agent_id,
                        kind=str(payload.get("kind") or "").strip(),
                        entry_id=str(payload.get("entry_id") or "").strip(),
                        expected_revision=payload.get("expected_revision"),
                    )
                except ValueError as exc:
                    self._send_json(
                        {"ok": False, "error": str(exc)}, status=400)
                    return
                self._send_json({"ok": True, **result})
                return
            if path == "/api/memory/clear":
                agent_id = str(
                    payload.get("agent_id")
                    or self.controller.front_agent).strip()
                try:
                    result = self.controller.clear_agent_memory(agent_id)
                except ValueError as exc:
                    self._send_json(
                        {"ok": False, "error": str(exc)}, status=400)
                    return
                self._send_json({"ok": True, **result})
                return
            if path == "/api/activities/seen":
                agent_id = str(
                    payload.get("agent_id")
                    or self.controller.front_agent).strip()
                run_id = str(payload.get("run_id") or "").strip()
                try:
                    result = self.controller.mark_activities_seen(
                        agent_id, run_id=run_id)
                except ValueError as exc:
                    self._send_json(
                        {"ok": False, "error": str(exc)}, status=404)
                    return
                self._send_json({"ok": True, **result})
                return
            if path == "/api/economy/topup":
                try:
                    result = self.controller.top_up_agent(
                        str(payload.get("agent_id") or "").strip(),
                        payload.get("amount"),
                    )
                except ValueError as exc:
                    self._send_json(
                        {"ok": False, "error": str(exc)}, status=400)
                    return
                self._send_json(result)
                return
            if path == "/api/settings":
                settings = self.controller.update_settings(
                    front_agent=payload.get("front_agent"),
                    max_parallel_teams=payload.get("max_parallel_teams"),
                    max_builtin_turns=(
                        payload.get("max_builtin_turns")
                        if payload.get("max_builtin_turns") is not None
                        else payload.get("max_solo_turns")),
                    max_read_only_turns=payload.get(
                        "max_read_only_turns"),
                    front_max_inspect=payload.get("front_max_inspect"),
                    builtin_compact_remaining_percent=payload.get(
                        "builtin_compact_remaining_percent"),
                    pi_work_agents=payload.get("pi_work_agents"),
                    disabled_agents=payload.get("disabled_agents"),
                    archived_agents=payload.get("archived_agents"),
                    prompt_log_enabled=payload.get("prompt_log_enabled"),
                    agent_thinking=payload.get("agent_thinking"),
                    pi_timeout_enabled=payload.get("pi_timeout_enabled"),
                    pi_timeout_seconds=payload.get("pi_timeout_seconds"),
                    work_mode=payload.get("work_mode"),
                    front_mode=payload.get("front_mode"),
                    timezone=payload.get("timezone"),
                )
                self._send_json({"ok": True, "settings": settings})
                return
            if path == "/api/settings/system":
                data = payload.get("data")
                if not isinstance(data, dict):
                    data = {}
                result = self.controller.apply_system_settings(
                    str(payload.get("action") or ""), data)
                self._send_json({"ok": True, "system": result})
                return
            if path == "/api/settings/roles":
                data = payload.get("data")
                if not isinstance(data, dict):
                    data = {}
                result = self.controller.apply_worker_roles(
                    str(payload.get("action") or ""), data)
                self._send_json({"ok": True, "roles": result})
                return
        except Exception as exc:                              # noqa: BLE001
            self._send_json(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                status=400)
            return
        self.send_error(404)

    def log_message(self, fmt, *args):
        # 保留在 stderr，但不写 HTTP 访问日志到前端。
        sys.stderr.write(
            "%s - %s\n" % (self.address_string(), fmt % args))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="aieos-ui",
        description="AIEOS 人类交互界面（Front Agent + Worker）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--db", default=None,
                    help="Runtime 数据库；默认 runs/ui/aieos.db")
    ap.add_argument("--export-dir", default=None,
                    help="Front 导出产物的宿主机目录；默认 runs/exports")
    ap.add_argument("--front-agent", default="agent_a")
    ap.add_argument("--max-teams", type=int, default=3,
                    help="最大并行任务数（历史参数名；兼容旧启动脚本）")
    ap.add_argument(
        "--builtin-turns", type=int, default=None,
        help="内置 Work 引擎的最大外层 turn；默认 24")
    #: @deprecated 旧名；保留一个版本，内部使用 --builtin-turns。
    ap.add_argument("--solo-turns", type=int, default=None,
                    help=argparse.SUPPRESS)
    ap.add_argument("--cognitive-budget", type=int, default=65536)
    ap.add_argument(
        "--pi-agents", default="agent_b,agent_c,agent_d,agent_e",
        help="逗号分隔：这些 Agent 的 Work 使用 Pi 引擎")
    ap.add_argument(
        "--pi-cli",
        default=str(ROOT / "experiments" / "pi_compare" / "pi_node"
                    / "node_modules" / ".bin" / "pi"),
        help="Pi CLI 路径")
    ap.add_argument("--pi-provider", default="",
                    help="覆盖 Pi provider；空 = 用 Agent Brain 的 provider")
    ap.add_argument("--pi-model", default="",
                    help="覆盖 Pi model；空 = 用 Agent Brain 的 model")
    ap.add_argument("--pi-agent-dir", default=None,
                    help="PI_CODING_AGENT_DIR（Pi 配置目录）")
    ap.add_argument("--pi-timeout", type=float, default=7200.0)
    ap.add_argument("--task-root", default=None,
                    help="真实 Task 目录根；默认 <repo>/tasks")

    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    from main import build_runtime
    from core.logging_setup import setup_logging
    from core.paths import (
        ENV_FILE, GLOBAL_CONFIG_FILE, GLOBAL_LLM_CONFIG_FILE,
        GLOBAL_WORKER_ROLES_FILE,
    )
    from ui.rounds import TaskRoundLog
    from work.controller import AIEOSController
    from work.human_gateway import HumanGateway
    from work.settings_admin import SystemConfigAdmin

    setup_logging(level=os.environ.get("AI_ECONOMY_LOG_LEVEL", "INFO"))

    # Pi 的 web_search CLI 桥；provider key 不进入 Pi。
    search_token = secrets.token_urlsafe(32)
    Handler.web_search_token = search_token
    search_url = f"http://127.0.0.1:{int(args.port)}"
    os.environ["AIEOS_WEB_SEARCH_URL"] = search_url
    os.environ["AIEOS_WEB_SEARCH_TOKEN"] = search_token
    os.environ["AIEOS_WEB_SEARCH_CMD"] = (
        f"{sys.executable} {ROOT / 'scripts' / 'aieos_web_search.py'}")
    os.environ["AIEOS_WEB_SEARCH_BASE_URL"] = "https://api.deepseek.com"
    os.environ["AIEOS_VISION_CMD"] = (
        f"{sys.executable} {ROOT / 'scripts' / 'aieos_vision.py'}")
    os.environ["AIEOS_VISION_PYTHON"] = sys.executable
    os.environ["AIEOS_VISION_SCRIPT"] = str(ROOT / "scripts" / "aieos_vision.py")

    if args.db:
        db_path = Path(args.db).expanduser().resolve()
    else:
        db_path = (ROOT / "runs" / "ui" / "aieos.db").resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    runtime = build_runtime(db_path=str(db_path))

    # 每天的首次启动清理 `data/tool_runs/run_*`（一次性沙箱副本）。
    # 🔒 同一天最多一次；失败不阻止启动。
    try:
        cleanup = runtime.tool_runner.cleanup_runs_once_per_day()
        print(f"Tool run 清理：{cleanup}", flush=True)
    except Exception as exc:                                  # noqa: BLE001
        print(f"Tool run 清理失败（已忽略）：{exc}", flush=True)

    human_gateway = None
    try:
        human_gateway = HumanGateway(runtime.communication)
        human_gateway.ensure_registered()
    except Exception as exc:                                  # noqa: BLE001
        print(f"Human Gateway 未启用：{exc}", flush=True)

    system_admin = SystemConfigAdmin(
        config_path=GLOBAL_CONFIG_FILE,
        llm_path=GLOBAL_LLM_CONFIG_FILE,
        env_path=ENV_FILE,
        backup_dir=db_path.parent / "config_backups",
    )
    controller = AIEOSController(
        runtime,
        front_agent=str(args.front_agent),
        max_parallel_teams=max(1, int(args.max_teams)),
        max_builtin_turns=max(1, int(
            args.builtin_turns
            if args.builtin_turns is not None
            else (args.solo_turns if args.solo_turns is not None else 24))),
        cognitive_budget=max(1, int(args.cognitive_budget)),
        pi_work_agents=[
            item.strip() for item in str(args.pi_agents or "").split(",")
            if item.strip()
        ],
        pi_cli_path=args.pi_cli,
        pi_provider=args.pi_provider,
        pi_model=args.pi_model,
        pi_agent_dir=(
            Path(args.pi_agent_dir).expanduser().resolve()
            if args.pi_agent_dir else None
        ),
        pi_timeout_seconds=max(1.0, float(args.pi_timeout)),
        task_root=(
            Path(args.task_root).expanduser().resolve()
            if args.task_root else (ROOT / "tasks").resolve()
        ),
        settings_path=db_path.parent / "ui_settings.json",
        log_dir=db_path.parent / "jobs",
        round_log=TaskRoundLog(db_path.parent / "rounds"),
        export_root=(
            Path(args.export_dir).expanduser().resolve()
            if args.export_dir else (ROOT / "runs" / "exports").resolve()
        ),
        worker_roles_path=GLOBAL_WORKER_ROLES_FILE,
        worker_roles_backup_dir=db_path.parent / "config_backups",
        prompt_log_path=db_path.parent / "prompts",
        system_settings=system_admin,
        human_gateway=human_gateway,
        alarms_enabled=True,
    )
    Handler.controller = controller
    httpd = ThreadingHTTPServer((args.host, int(args.port)), Handler)
    print(
        f"AIEOS UI 已启动：http://{args.host}:{args.port}/\n"
        f"Front Agent：{controller.front_agent}\n"
        f"DB：{db_path}",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭 AIEOS UI…", flush=True)
    finally:
        controller.close()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
