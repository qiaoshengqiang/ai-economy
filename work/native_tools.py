"""Builtin 原生 Tool Calling 工具集。

工具执行器直接作用于真实 workdir（`WorkEnvironment`），并复用现有
私有 workspace / memory / ToolRunner 服务。工具 schema 使用 OpenAI
function calling 形状；原生 Tool Loop 负责协议循环，本模块只负责
单次工具执行。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from services.private_workspace import (
    delete_private,
    list_private,
    read_private,
    write_private,
)
from work.work_environment import WorkEnvironment


def _tool_schema(
    name: str,
    description: str,
    properties: Dict[str, Any],
    required: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": list(required or []),
                "additionalProperties": False,
            },
        },
    }


def _mapping(value: Any) -> Dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


class NativeToolbox:
    """真实工作目录 + 私有空间 + 记忆 + ToolRunner 的原生工具集合。"""

    def __init__(
        self,
        env: WorkEnvironment,
        *,
        agent_id: str,
        task_id: str,
        task: Any = None,
        runtime: Any = None,
        complete_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        drafts: Any = None,
        message_send_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        role_id: str = "",
        role_ids: Optional[List[str]] = None,
        role_library: Any = None,
        discussion_service: Any = None,
        discussion_thread_id: str = "",
        discussion_agents: Any = (),
        discussion_roles: Any = (),
        dependency_service: Any = None,
    ) -> None:
        self.env = env
        self.agent_id = str(agent_id)
        self.task_id = str(task_id)
        self.task = task
        self.runtime = runtime
        self.complete_fn = complete_fn
        self.drafts = drafts
        self.message_send_fn = message_send_fn
        self.discussion_service = discussion_service
        self.discussion_thread_id = str(discussion_thread_id or "")
        self.discussion_agents = tuple(
            str(item) for item in (discussion_agents or ()) if str(item))
        self.discussion_roles = [
            dict(item) for item in (discussion_roles or ())
            if isinstance(item, Mapping)
        ]
        self.discussion_role_ids = {
            str(item.get("id") or "") for item in self.discussion_roles
            if str(item.get("id") or "")
        }
        self.discussion_wait_requested = False
        self.dependency_service = dependency_service
        self.approval_waiting: Optional[Dict[str, Any]] = None
        raw_role_ids: List[Any] = []
        if isinstance(role_ids, (list, tuple)):
            raw_role_ids = list(role_ids)
        elif role_ids:
            raw_role_ids = [role_ids]
        if not raw_role_ids and role_id:
            raw_role_ids = [role_id]
        clean_role_ids: List[str] = []
        for item in raw_role_ids:
            value = str(item or "").strip()
            if value and value not in clean_role_ids:
                clean_role_ids.append(value)
        self.role_ids = clean_role_ids
        self.role_id = clean_role_ids[0] if clean_role_ids else ""
        self.role_library = role_library
        self._schemas: List[Dict[str, Any]] = []
        self._build_schemas()

    # ------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------
    def _build_schemas(self) -> None:
        schemas: List[Dict[str, Any]] = [
            _tool_schema(
                "workspace_read",
                "读取工作目录中的文本文件（按行）",
                {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "max_lines": {"type": "integer", "minimum": 1},
                },
                ["path"],
            ),
            _tool_schema(
                "workspace_write",
                "在工作目录创建/覆盖/追加文件",
                {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "write_mode": {
                        "type": "string",
                        "enum": ["create", "replace", "append"],
                    },
                },
                ["path", "content"],
            ),
            _tool_schema(
                "workspace_edit",
                "替换工作目录文件中一个唯一片段",
                {
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                    "replace_all": {"type": "boolean"},
                },
                ["path", "old_string", "new_string"],
            ),
            _tool_schema(
                "workspace_search",
                "在工作目录中搜索文本",
                {
                    "query": {"type": "string"},
                    "path": {"type": "string"},
                    "glob": {"type": "string"},
                    "max_results": {"type": "integer", "minimum": 1},
                    "case_sensitive": {"type": "boolean"},
                    "context_lines": {"type": "integer", "minimum": 0},
                },
                ["query"],
            ),
            _tool_schema(
                "workspace_list",
                "列出工作目录文件与目录",
                {
                    "path": {"type": "string"},
                    "max_entries": {"type": "integer", "minimum": 1},
                },
            ),
            _tool_schema(
                "work_complete",
                "声明任务完成并提交结果引用与总结",
                {
                    "result_ref": {"type": "string"},
                    "summary": {"type": "string"},
                    "result_type": {"type": "string"},
                    "metadata": {"type": "object"},
                    "feedback": {"type": "string"},
                },
                ["result_ref", "summary"],
            ),
            _tool_schema(
                "private_read",
                "读取本 Agent 私有 workspace 中的文件",
                {"path": {"type": "string"}},
                ["path"],
            ),
            _tool_schema(
                "private_write",
                "写入本 Agent 私有 workspace 中的文件",
                {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                ["path", "content"],
            ),
            _tool_schema(
                "private_list",
                "列出本 Agent 私有 workspace 文件",
                {},
            ),
            _tool_schema(
                "private_delete",
                "删除本 Agent 私有 workspace 中的文件",
                {"path": {"type": "string"}},
                ["path"],
            ),
        ]
        if callable(self.message_send_fn):
            schemas.append(_tool_schema(
                "message_send",
                "给另一个 Agent 发一条普通文本消息（不影响 Task 状态）",
                {
                    "to": {"type": "string"},
                    "text": {"type": "string"},
                },
                ["to", "text"],
            ))
        if self.discussion_service is not None:
            role_ids = ", ".join(sorted(self.discussion_role_ids)) or "无"
            schemas.extend([
                _tool_schema(
                    "discussion_read",
                    "读取当前任务的工作讨论区（成员与帖子）；未发起时返回空状态",
                    {"limit": {"type": "integer", "minimum": 1}},
                ),
                _tool_schema(
                    "discussion_invite",
                    "邀请一个 Agent 参与当前任务讨论；首次调用会创建讨论区。"
                    f"可用角色 id：{role_ids}",
                    {
                        "agent_id": {"type": "string"},
                        "roles": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 3,
                        },
                    },
                    ["agent_id"],
                ),
                _tool_schema(
                    "discussion_post",
                    "在当前任务讨论区发帖；可 @ 成员（首次调用会创建讨论区）",
                    {
                        "content": {"type": "string"},
                        "mentions": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                    ["content"],
                ),
                _tool_schema(
                    "discussion_wait",
                    "发帖后等待讨论回复：本轮结束并暂停任务，有新回复时自动恢复",
                    {"reason": {"type": "string"}},
                ),
                _tool_schema(
                    "discussion_close",
                    "关闭当前任务讨论区；任务继续执行，不会完成任务",
                    {},
                ),
            ])
        if self.dependency_service is not None:
            policy = getattr(self.dependency_service, "policy", None)
            mode = str(getattr(policy, "mode", "ask") or "ask")
            schemas.extend([
                _tool_schema(
                    "dependency_install",
                    "安装当前 Task 的 Python pip / Node npm 依赖到任务级环境。"
                    f"当前策略：{mode}；ask 模式会暂停任务等待人类批准。"
                    "不接受全局安装 / 系统包 / 任意 URL 来源。",
                    {
                        "manager": {
                            "type": "string",
                            "enum": ["pip", "npm"],
                        },
                        "manifest": {"type": "string"},
                        "packages": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "reason": {"type": "string"},
                    },
                    ["manager", "reason"],
                ),
                _tool_schema(
                    "asset_fetch",
                    "从公开 https 地址下载资料/数据集到当前工作目录；"
                    f"当前策略：{mode}；ask 模式会等待人类批准。"
                    "拒绝内网/本地地址，不赋予执行权限。",
                    {
                        "url": {"type": "string"},
                        "path": {"type": "string"},
                        "sha256": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    ["url", "path", "reason"],
                ),
                _tool_schema(
                    "environment_request",
                    "记录对其他语言运行时 / 系统工具（如 Rust / Java / ffmpeg）的"
                    "环境需求，展示给人类处理；不会自动安装。",
                    {
                        "kind": {"type": "string"},
                        "name": {"type": "string"},
                        "reason": {"type": "string"},
                        "suggested_command": {"type": "string"},
                    },
                    ["name", "reason"],
                ),
            ])
        if self.drafts is not None:
            schemas.extend([
                _tool_schema(
                    "draft_write",
                    "在私有草稿区创建一份草稿（不写入项目目录）",
                    {
                        "content": {"type": "string"},
                        "label": {"type": "string"},
                    },
                    ["content"],
                ),
                _tool_schema(
                    "draft_append",
                    "向已有草稿追加内容",
                    {
                        "draft_id": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    ["draft_id", "content"],
                ),
                _tool_schema(
                    "draft_read",
                    "按字符范围读取草稿",
                    {
                        "draft_id": {"type": "string"},
                        "start_char": {"type": "integer", "minimum": 0},
                        "max_chars": {"type": "integer", "minimum": 1},
                    },
                    ["draft_id"],
                ),
                _tool_schema(
                    "draft_list",
                    "列出本任务已有的草稿",
                    {},
                ),
                _tool_schema(
                    "draft_delete",
                    "删除一份草稿",
                    {"draft_id": {"type": "string"}},
                    ["draft_id"],
                ),
                _tool_schema(
                    "workspace_promote_drafts",
                    "把草稿显式写入真实工作目录（支持批量）",
                    {
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "draft_id": {"type": "string"},
                                    "path": {"type": "string"},
                                    "write_mode": {
                                        "type": "string",
                                        "enum": [
                                            "create", "replace", "append",
                                        ],
                                    },
                                },
                                "required": [
                                    "draft_id", "path", "write_mode",
                                ],
                            },
                        },
                    },
                    ["items"],
                ),
            ])
        runner = getattr(self.runtime, "tool_runner", None)
        if callable(getattr(runner, "run_in_workdir", None)):
            schemas.append(_tool_schema(
                "run_tool",
                "在真实工作目录中运行公共工具库里的一个工具",
                {
                    "tool": {"type": "string"},
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "source": {
                        "type": "string",
                        "enum": ["task", "private"],
                    },
                    "path": {"type": "string"},
                    "timeout_seconds": {"type": "integer"},
                },
                ["tool"],
            ))
            schemas.append(_tool_schema(
                "tool_help",
                "读取公共工具库的工具文档",
                {"tool": {"type": "string"}},
            ))
        if self._library_role_ids():
            schemas.append(_tool_schema(
                "role_help",
                "按需查阅当前任务的只读角色资料库（背景知识，不是任务指令）",
                {
                    "role_id": {"type": "string"},
                    "doc": {"type": "string"},
                    "query": {"type": "string"},
                    "max_results": {"type": "integer", "minimum": 1},
                },
            ))
        if self.runtime is not None:
            if getattr(self.runtime, "public_working_memory", None) is not None:
                schemas.extend([
                    _tool_schema(
                        "public_working_memory_read",
                        "读取当前 Task 的公共工作记忆",
                        {},
                    ),
                    _tool_schema(
                        "public_working_memory_update",
                        "基于 revision 更新公共工作记忆条目",
                        {
                            "expected_revision": {"type": "integer"},
                            "items": {"type": "object"},
                            "remove_keys": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "content": {"type": "string"},
                        },
                        ["expected_revision"],
                    ),
                ])
            if getattr(self.runtime, "private_working_memory", None) is not None:
                schemas.extend([
                    _tool_schema(
                        "private_working_memory_read",
                        "读取本任务的私有工作记忆",
                        {},
                    ),
                    _tool_schema(
                        "private_working_memory_update",
                        "更新本任务的私有工作记忆节点（CAS revision）",
                        {
                            "expected_revision": {"type": "integer"},
                            "nodes": {"type": "object"},
                            "remove_nodes": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        ["expected_revision"],
                    ),
                ])
            if getattr(self.runtime, "private_short_term_memory", None) is not None:
                schemas.extend([
                    _tool_schema(
                        "short_term_memory_read",
                        "读取本 Agent 的短期记忆",
                        {},
                    ),
                    _tool_schema(
                        "short_term_memory_add",
                        "向本 Agent 的短期记忆追加一条记忆",
                        {
                            "summary": {"type": "string"},
                            "architecture": {"type": "string"},
                            "notable": {"type": "string"},
                            "importance": {"type": "integer"},
                        },
                        ["summary"],
                    ),
                    _tool_schema(
                        "short_term_memory_update",
                        "修正或删除一条短期记忆",
                        {
                            "expected_revision": {"type": "integer"},
                            "entry_id": {"type": "string"},
                            "summary": {"type": "string"},
                            "architecture": {"type": "string"},
                            "notable": {"type": "string"},
                            "importance": {"type": "integer"},
                            "remove": {"type": "boolean"},
                        },
                        ["expected_revision", "entry_id"],
                    ),
                    _tool_schema(
                        "short_term_memory_reinforce",
                        "强化一条被证明有用的短期记忆",
                        {
                            "expected_revision": {"type": "integer"},
                            "entry_id": {"type": "string"},
                            "reason": {"type": "string"},
                        },
                        ["expected_revision", "entry_id"],
                    ),
                ])
            if getattr(self.runtime, "private_long_term_memory", None) is not None:
                schemas.extend([
                    _tool_schema(
                        "long_term_memory_search",
                        "搜索本 Agent 的长期记忆",
                        {"query": {"type": "string"}},
                    ),
                    _tool_schema(
                        "long_term_memory_read",
                        "读取一条长期记忆",
                        {"entry_id": {"type": "string"}},
                        ["entry_id"],
                    ),
                    _tool_schema(
                        "long_term_memory_consolidate",
                        "把选中的短期记忆抽象成长期记忆并归档",
                        {
                            "expected_revision": {"type": "integer"},
                            "summary": {"type": "string"},
                            "tasks": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "events": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "short_term_entry_ids": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        ["expected_revision", "summary"],
                    ),
                ])
        self._schemas = schemas

    def schemas(self) -> List[Dict[str, Any]]:
        return [dict(item) for item in self._schemas]

    # ------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------
    def execute(self, name: str, arguments: Any) -> Dict[str, Any]:
        args = _mapping(arguments)
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return {
                "ok": False,
                "code": "unknown_tool",
                "message": f"未知工具：{name}",
            }
        try:
            return handler(args)
        except Exception as exc:                              # noqa: BLE001
            return {
                "ok": False,
                "code": "tool_error",
                "message": f"{type(exc).__name__}: {exc}",
            }

    # ------------------------------------------------------------
    # Workspace 工具
    # ------------------------------------------------------------
    def _tool_workspace_read(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return self.env.read_text(
            args.get("path"),
            start_line=int(args.get("start_line") or 1),
            max_lines=int(args.get("max_lines") or 200),
        )

    def _tool_workspace_write(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return self.env.write_text(
            args.get("path"),
            args.get("content"),
            mode=str(args.get("write_mode") or "create"),
        )

    def _tool_workspace_edit(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return self.env.edit_text(
            args.get("path"),
            args.get("old_string"),
            args.get("new_string"),
            replace_all=bool(args.get("replace_all", False)),
        )

    def _tool_workspace_search(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return self.env.search_text(
            args.get("query"),
            path=args.get("path") or "",
            glob=args.get("glob") or "",
            max_results=int(args.get("max_results") or 20),
            case_sensitive=bool(args.get("case_sensitive", True)),
            context_lines=int(args.get("context_lines") or 0),
        )

    def _tool_workspace_list(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return self.env.list_files(
            args.get("path") or "",
            max_entries=int(args.get("max_entries") or 200),
        )

    def _tool_work_complete(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if self.complete_fn is None:
            return {
                "ok": False,
                "code": "complete_unavailable",
                "message": "当前 Runtime 未接完成回调",
            }
        result_ref = str(args.get("result_ref") or "").strip()
        if not result_ref:
            return {
                "ok": False,
                "code": "missing_result_ref",
                "message": "work_complete 需要 result_ref",
            }
        raw = self.complete_fn(
            actor=self.agent_id,
            result_ref=result_ref,
            summary=str(args.get("summary") or ""),
            result_type=str(args.get("result_type") or "artifact"),
            metadata=args.get("metadata") or {},
            feedback=str(args.get("feedback") or ""),
        )
        return raw if isinstance(raw, dict) else {
            "ok": False,
            "code": "complete_failed",
            "message": "complete_fn 返回了非对象",
        }

    # ------------------------------------------------------------
    # 工作讨论区（懒创建）
    # ------------------------------------------------------------
    def _discussion_ensure_thread(self) -> Dict[str, Any]:
        service = self.discussion_service
        if service is None:
            raise ValueError("discussion_unavailable")
        if self.discussion_thread_id:
            thread = service.get_thread(self.discussion_thread_id)
            if thread is not None:
                return thread
        title = "任务讨论"
        if self.task is not None:
            raw = str(getattr(self.task, "description", "") or "").strip()
            first = (raw.splitlines() or [""])[0].strip()
            if first:
                title = first[:80]
        thread = service.ensure_task_thread(
            self.task_id, self.agent_id, title=title)
        self.discussion_thread_id = str(thread.get("thread_id") or "")
        return thread

    def _tool_discussion_read(self, args: Dict[str, Any]) -> Dict[str, Any]:
        service = self.discussion_service
        if service is None:
            return {"ok": False, "error": "discussion_unavailable"}
        if not self.discussion_thread_id:
            return {
                "ok": True, "thread": None, "members": [], "posts": [],
                "message": "尚未发起讨论；首次 discussion_invite / discussion_post 会创建",
            }
        thread = service.get_thread(self.discussion_thread_id)
        if thread is None:
            return {
                "ok": True, "thread": None, "members": [], "posts": [],
                "message": "尚未发起讨论",
            }
        limit = max(1, min(int(args.get("limit") or 30), 100))
        stats = service.post_stats(self.discussion_thread_id)
        return {
            "ok": True,
            "thread": {**thread, **stats},
            **stats,
            "members": service.list_members(self.discussion_thread_id),
            "posts": service.list_posts(
                self.discussion_thread_id, after_seq=0, limit=limit),
        }

    def _tool_discussion_invite(self, args: Dict[str, Any]) -> Dict[str, Any]:
        service = self.discussion_service
        if service is None:
            return {"ok": False, "error": "discussion_unavailable"}
        agent_id = str(args.get("agent_id") or "").strip()
        if not agent_id:
            return {
                "ok": False, "code": "missing_agent_id",
                "message": "discussion_invite 需要 agent_id",
            }
        if agent_id == self.agent_id:
            return {
                "ok": False, "code": "self_invite",
                "message": "不能邀请自己（Owner 已在讨论区）",
            }
        if agent_id not in self.discussion_agents:
            return {
                "ok": False, "code": "agent_unavailable",
                "message": f"Agent {agent_id} 不在可邀请列表中",
                "available": list(self.discussion_agents),
            }
        raw_roles = args.get("roles")
        if raw_roles is None:
            raw_roles = []
        if isinstance(raw_roles, str):
            raw_roles = [raw_roles]
        if not isinstance(raw_roles, list):
            return {
                "ok": False, "code": "bad_roles",
                "message": "roles 必须是角色 id 数组",
            }
        roles: List[str] = []
        for item in raw_roles:
            value = str(item or "").strip()
            if value and value not in roles:
                roles.append(value)
        if len(roles) > 3:
            return {
                "ok": False, "code": "too_many_roles",
                "message": "一次最多指定 3 个讨论角色",
            }
        unknown = [rid for rid in roles if rid not in self.discussion_role_ids]
        if unknown:
            return {
                "ok": False, "code": "unknown_roles",
                "message": f"未知或已归档的角色：{unknown}",
            }
        thread = self._discussion_ensure_thread()
        member = service.add_member(
            str(thread["thread_id"]), agent_id,
            actor=self.agent_id,
            role_id=roles[0] if roles else "",
            role_ids=roles,
        )
        return {
            "ok": True,
            "thread_id": str(thread["thread_id"]),
            "member": member,
        }

    def _tool_discussion_post(self, args: Dict[str, Any]) -> Dict[str, Any]:
        service = self.discussion_service
        if service is None:
            return {"ok": False, "error": "discussion_unavailable"}
        content = str(args.get("content") or "").strip()
        if not content:
            return {
                "ok": False, "code": "empty_content",
                "message": "discussion_post 需要 content",
            }
        raw_mentions = args.get("mentions")
        if raw_mentions is None:
            raw_mentions = []
        if not isinstance(raw_mentions, list):
            return {
                "ok": False, "code": "bad_mentions",
                "message": "mentions 必须是 agent_id 数组",
            }
        mentions: List[str] = []
        unavailable: List[str] = []
        for item in raw_mentions:
            value = str(item or "").strip()
            if not value or value == self.agent_id or value in mentions:
                continue
            if value not in self.discussion_agents:
                unavailable.append(value)
                continue
            mentions.append(value)
        if unavailable:
            return {
                "ok": False, "code": "agents_unavailable",
                "message": f"不可 @ 的 Agent：{unavailable}",
                "available": list(self.discussion_agents),
            }
        thread = self._discussion_ensure_thread()
        stats = service.post_stats(str(thread["thread_id"]))
        if stats["is_full"]:
            return {
                "ok": False, "code": "thread_posts_full",
                "message": (
                    f"讨论区帖子已满（{stats['post_count']}/"
                    f"{stats['max_posts']}），不能再发帖"),
                **stats,
            }
        post = service.post(
            str(thread["thread_id"]), self.agent_id, content,
            mentions=mentions)
        return {
            "ok": True,
            "thread_id": str(thread["thread_id"]),
            "post": post,
        }

    def _tool_discussion_wait(self, args: Dict[str, Any]) -> Dict[str, Any]:
        service = self.discussion_service
        if service is None:
            return {"ok": False, "error": "discussion_unavailable"}
        if not self.discussion_thread_id:
            return {
                "ok": False, "code": "no_discussion_thread",
                "message": "尚未发起讨论，不能等待讨论回复",
            }
        thread = service.get_thread(self.discussion_thread_id)
        if thread is None:
            return {
                "ok": False, "code": "thread_not_found",
                "message": "讨论区不存在",
            }
        if str(thread.get("status") or "") != "open":
            return {
                "ok": False, "code": "discussion_not_open",
                "message": f"讨论区当前状态：{thread.get('status')}",
            }
        others = [
            member for member in service.list_members(self.discussion_thread_id)
            if str(member.get("state") or "") == "active"
            and str(member.get("agent_id") or "") != self.agent_id
        ]
        if not others:
            return {
                "ok": False, "code": "no_other_members",
                "message": "还没有其他讨论成员；请先 discussion_invite 或发帖 @ 成员",
            }
        self.discussion_wait_requested = True
        return {
            "ok": True,
            "thread_id": self.discussion_thread_id,
            "message": str(args.get("reason") or "等待讨论回复"),
        }

    def _tool_discussion_close(self, args: Dict[str, Any]) -> Dict[str, Any]:
        service = self.discussion_service
        if service is None:
            return {"ok": False, "error": "discussion_unavailable"}
        if not self.discussion_thread_id:
            return {"ok": True, "closed": False, "message": "尚未发起讨论"}
        thread = service.get_thread(self.discussion_thread_id)
        if thread is None:
            return {"ok": True, "closed": False, "message": "讨论区不存在"}
        if str(thread.get("status") or "") == "closed":
            return {"ok": True, "closed": False, "message": "讨论区已关闭"}
        service.close_thread(
            self.discussion_thread_id, actor=self.agent_id)
        return {
            "ok": True,
            "closed": True,
            "thread_id": self.discussion_thread_id,
        }

    # ------------------------------------------------------------
    # 依赖 / 资料 / 环境请求
    # ------------------------------------------------------------
    def _task_aieos_dir(self) -> Optional[Path]:
        directory = getattr(self.env, "task_directory", None)
        aieos = getattr(directory, "aieos", None)
        return Path(aieos) if aieos is not None else None

    def _dependency_policy_mode(self) -> str:
        service = self.dependency_service
        policy = getattr(service, "policy", None)
        return str(getattr(policy, "mode", "ask") or "ask").lower()

    def _tool_dependency_install(self, args: Dict[str, Any]) -> Dict[str, Any]:
        service = self.dependency_service
        aieos = self._task_aieos_dir()
        if service is None or aieos is None:
            return {"ok": False, "code": "dependency_unavailable",
                    "message": "当前 Runtime 没有依赖服务"}
        mode = self._dependency_policy_mode()
        if mode == "deny":
            return {
                "ok": False,
                "code": "dependency_install_denied",
                "message": "当前策略禁止 Agent 安装依赖（mode=deny）",
            }
        plan_result = service.plan_install(
            manager=str(args.get("manager") or ""),
            manifest=str(args.get("manifest") or ""),
            packages=args.get("packages"),
            reason=str(args.get("reason") or ""),
            workdir=self.env.workdir,
        )
        if not plan_result.get("ok"):
            return plan_result
        plan = dict(plan_result["plan"])
        if mode == "allow":
            result = service.execute_direct(
                aieos_dir=aieos, task_id=self.task_id,
                agent_id=self.agent_id, kind="dependency_approval",
                plan=plan)
            return {**result, "stop_loop": False}
        record = service.create_pending(
            aieos_dir=aieos, task_id=self.task_id,
            agent_id=self.agent_id, kind="dependency_approval",
            plan=plan)
        self.approval_waiting = record
        return {
            "ok": True,
            "status": "waiting_human",
            "request_id": record["request_id"],
            "message": "已请求人类批准依赖安装；批准后继续。",
            "stop_loop": True,
        }

    def _tool_asset_fetch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        service = self.dependency_service
        aieos = self._task_aieos_dir()
        if service is None or aieos is None:
            return {"ok": False, "code": "dependency_unavailable",
                    "message": "当前 Runtime 没有依赖服务"}
        mode = self._dependency_policy_mode()
        if mode == "deny":
            return {
                "ok": False,
                "code": "asset_fetch_denied",
                "message": "当前策略禁止 Agent 下载资料（mode=deny）",
            }
        plan_result = service.plan_asset_fetch(
            url=str(args.get("url") or ""),
            path=str(args.get("path") or ""),
            sha256=str(args.get("sha256") or ""),
            reason=str(args.get("reason") or ""),
            workdir=self.env.workdir,
        )
        if not plan_result.get("ok"):
            return plan_result
        plan = dict(plan_result["plan"])
        if mode == "allow":
            result = service.execute_direct(
                aieos_dir=aieos, task_id=self.task_id,
                agent_id=self.agent_id, kind="asset_approval",
                plan=plan)
            return {**result, "stop_loop": False}
        record = service.create_pending(
            aieos_dir=aieos, task_id=self.task_id,
            agent_id=self.agent_id, kind="asset_approval",
            plan=plan)
        self.approval_waiting = record
        return {
            "ok": True,
            "status": "waiting_human",
            "request_id": record["request_id"],
            "message": "已请求人类批准资料下载；批准后继续。",
            "stop_loop": True,
        }

    def _tool_environment_request(self, args: Dict[str, Any]) -> Dict[str, Any]:
        service = self.dependency_service
        aieos = self._task_aieos_dir()
        if service is None or aieos is None:
            return {"ok": False, "code": "dependency_unavailable",
                    "message": "当前 Runtime 没有依赖服务"}
        return service.record_environment_request(
            aieos_dir=aieos,
            task_id=self.task_id,
            agent_id=self.agent_id,
            kind=str(args.get("kind") or "runtime"),
            name=str(args.get("name") or ""),
            reason=str(args.get("reason") or ""),
            suggested_command=str(args.get("suggested_command") or ""),
        )

    # ------------------------------------------------------------
    # Agent 通信
    # ------------------------------------------------------------
    def _tool_message_send(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if not callable(self.message_send_fn):
            return {
                "ok": False,
                "code": "message_unavailable",
                "message": "当前 Runtime 不支持 Agent 间消息",
            }
        to_agent = str(args.get("to") or "").strip()
        text = str(args.get("text") or "").strip()
        if not to_agent:
            return {
                "ok": False,
                "code": "missing_recipient",
                "message": "message_send 需要 to",
            }
        if to_agent == self.agent_id:
            return {
                "ok": False,
                "code": "self_recipient",
                "message": "不能发给自己",
            }
        if not text:
            return {
                "ok": False,
                "code": "empty_message",
                "message": "message_send 需要 text",
            }
        try:
            raw = self.message_send_fn(to_agent=to_agent, text=text)
        except Exception as exc:                              # noqa: BLE001
            return {
                "ok": False,
                "code": "send_failed",
                "message": f"{type(exc).__name__}: {exc}",
            }
        if not isinstance(raw, Mapping):
            return {
                "ok": False,
                "code": "send_failed",
                "message": "发送回调返回了非对象",
            }
        result = dict(raw)
        if not result.get("ok"):
            result.setdefault("code", "send_failed")
            result.setdefault("message", "发送失败")
            return result
        return {
            "ok": True,
            "message_id": str(result.get("message_id") or ""),
            "to": str(result.get("to") or to_agent),
            "message_type": str(result.get("message_type") or "TEXT"),
        }

    # ------------------------------------------------------------
    # 草稿
    # ------------------------------------------------------------
    def _drafts(self) -> Any:
        return self.drafts

    def _tool_draft_write(self, args: Dict[str, Any]) -> Dict[str, Any]:
        store = self._drafts()
        if store is None:
            return {"ok": False, "code": "drafts_unavailable",
                    "message": "当前 Runtime 没有草稿区"}
        content = args.get("content")
        if not isinstance(content, str):
            return {"ok": False, "code": "bad_content",
                    "message": "content 必须是字符串"}
        return store.write(
            self.agent_id, content,
            label=str(args.get("label") or ""))

    def _tool_draft_append(self, args: Dict[str, Any]) -> Dict[str, Any]:
        store = self._drafts()
        if store is None:
            return {"ok": False, "code": "drafts_unavailable",
                    "message": "当前 Runtime 没有草稿区"}
        draft_id = str(args.get("draft_id") or "").strip()
        if not draft_id:
            return {"ok": False, "code": "missing_draft_id",
                    "message": "draft_append 需要 draft_id"}
        content = args.get("content")
        if not isinstance(content, str):
            return {"ok": False, "code": "bad_content",
                    "message": "content 必须是字符串"}
        return store.append(self.agent_id, draft_id, content)

    def _tool_draft_read(self, args: Dict[str, Any]) -> Dict[str, Any]:
        store = self._drafts()
        if store is None:
            return {"ok": False, "code": "drafts_unavailable",
                    "message": "当前 Runtime 没有草稿区"}
        draft_id = str(args.get("draft_id") or "").strip()
        if not draft_id:
            return {"ok": False, "code": "missing_draft_id",
                    "message": "draft_read 需要 draft_id"}
        kwargs: Dict[str, Any] = {}
        if args.get("start_char") is not None:
            kwargs["start_char"] = int(args["start_char"])
        if args.get("max_chars") is not None:
            kwargs["max_chars"] = int(args["max_chars"])
        return store.read(self.agent_id, draft_id, **kwargs)

    def _tool_draft_list(self, _args: Dict[str, Any]) -> Dict[str, Any]:
        store = self._drafts()
        if store is None:
            return {"ok": False, "code": "drafts_unavailable",
                    "message": "当前 Runtime 没有草稿区"}
        return store.list(self.agent_id)

    def _tool_draft_delete(self, args: Dict[str, Any]) -> Dict[str, Any]:
        store = self._drafts()
        if store is None:
            return {"ok": False, "code": "drafts_unavailable",
                    "message": "当前 Runtime 没有草稿区"}
        return store.delete(self.agent_id, args.get("draft_id"))

    def _tool_workspace_promote_drafts(
        self, args: Dict[str, Any],
    ) -> Dict[str, Any]:
        store = self._drafts()
        if store is None:
            return {"ok": False, "code": "drafts_unavailable",
                    "message": "当前 Runtime 没有草稿区"}
        items = args.get("items")
        if not isinstance(items, list) or not items:
            return {"ok": False, "code": "empty_items",
                    "message": "workspace_promote_drafts 需要非空 items 列表"}
        results: List[Dict[str, Any]] = []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                results.append({
                    "index": index, "ok": False,
                    "code": "invalid_item",
                    "message": "item 必须是对象",
                })
                continue
            draft_id = str(item.get("draft_id") or "").strip()
            path = str(item.get("path") or "").strip()
            mode = str(item.get("write_mode") or "create").strip().lower()
            if not draft_id or not path:
                results.append({
                    "index": index, "draft_id": draft_id, "path": path,
                    "ok": False, "code": "invalid_item",
                    "message": "需要 draft_id 与 path",
                })
                continue
            draft = store.get(self.agent_id, draft_id)
            if draft is None:
                results.append({
                    "index": index, "draft_id": draft_id, "path": path,
                    "ok": False, "code": "draft_not_found",
                    "message": f"没有草稿 {draft_id!r}",
                })
                continue
            raw = self.env.write_text(path, draft.content, mode=mode)
            entry = {
                "index": index,
                "draft_id": draft_id,
                "path": path,
                "write_mode": mode,
                "ok": bool(raw.get("ok")),
                "code": raw.get("code"),
                "message": raw.get("message") or "",
            }
            for key in ("mode", "chars"):
                if key in raw:
                    entry[key] = raw[key]
            results.append(entry)
        ok_count = sum(1 for item in results if item.get("ok"))
        failures = [
            f"{item.get('path')}: {item.get('message') or item.get('code')}"
            for item in results if not item.get("ok")
        ]
        summary = f"{ok_count}/{len(results)} 个文件 promotion 成功"
        if failures:
            summary += "；失败：" + " | ".join(failures[:5])
        return {
            "ok": ok_count == len(results),
            "summary": summary,
            "results": results,
        }

    # ------------------------------------------------------------
    # 私有 workspace
    # ------------------------------------------------------------
    def _workspace(self) -> Any:
        runtime = self.runtime
        if runtime is None:
            return None
        economy = getattr(runtime, "economy", None)
        if economy is None:
            return None
        try:
            agent = economy.agent(self.agent_id)
        except Exception:                                     # noqa: BLE001
            return None
        return getattr(agent, "workspace", None)

    def _tool_private_read(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws = self._workspace()
        if ws is None:
            return {"ok": False, "code": "no_private_workspace",
                    "message": "这个 Agent 没有私有空间"}
        return read_private(ws, args.get("path"))

    def _tool_private_write(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws = self._workspace()
        if ws is None:
            return {"ok": False, "code": "no_private_workspace",
                    "message": "这个 Agent 没有私有空间"}
        return write_private(ws, args.get("path"), args.get("content"))

    def _tool_private_list(self, _args: Dict[str, Any]) -> Dict[str, Any]:
        ws = self._workspace()
        if ws is None:
            return {"ok": False, "code": "no_private_workspace",
                    "message": "这个 Agent 没有私有空间"}
        return list_private(ws)

    def _tool_private_delete(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws = self._workspace()
        if ws is None:
            return {"ok": False, "code": "no_private_workspace",
                    "message": "这个 Agent 没有私有空间"}
        return delete_private(ws, args.get("path"))

    # ------------------------------------------------------------
    # ToolRunner
    # ------------------------------------------------------------
    def _runner(self) -> Any:
        return getattr(self.runtime, "tool_runner", None)

    def _tool_run_tool(self, args: Dict[str, Any]) -> Dict[str, Any]:
        runner = self._runner()
        if runner is None:
            return {"ok": False, "code": "no_tool_runtime",
                    "message": "当前 Runtime 没有 Tool Runtime"}
        tool = str(args.get("tool") or "").strip()
        if not tool:
            return {"ok": False, "code": "bad_tool", "message": "tool 不能为空"}
        raw_args = args.get("args")
        if raw_args is not None and not isinstance(raw_args, (list, tuple)):
            return {"ok": False, "code": "bad_args",
                    "message": "args 必须是字符串列表"}
        clean_args = list(raw_args or [])
        source = str(args.get("source") or "task").strip().lower()
        timeout = args.get("timeout_seconds", 60)
        extra_env: Dict[str, str] = {}
        aieos = self._task_aieos_dir()
        service = self.dependency_service
        if service is not None and aieos is not None:
            try:
                extra_env = service.env_overrides(aieos)
            except Exception:                                 # noqa: BLE001
                extra_env = {}
        try:
            if source == "private":
                ws = self._workspace()
                if ws is None:
                    return {"ok": False, "code": "no_private_workspace",
                            "message": "这个 Agent 没有私有空间"}
                result = runner.run_from_private(
                    ws, tool=tool, args=clean_args,
                    source_path=str(args.get("path") or ""),
                    timeout_seconds=timeout, extra_env=extra_env)
            elif source == "task":
                result = runner.run_in_workdir(
                    self.env.workdir, tool=tool, args=clean_args,
                    timeout_seconds=timeout, extra_env=extra_env)
            else:
                return {"ok": False, "code": "bad_source",
                        "message": "source 只能是 task / private"}
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "code": "executor_error",
                    "message": f"{type(exc).__name__}: {exc}"}
        if hasattr(result, "to_agent_dict"):
            return result.to_agent_dict()
        if isinstance(result, dict):
            return result
        return {"ok": False, "code": "invalid_result",
                "message": "ToolRunner 返回了非对象"}

    def _tool_tool_help(self, args: Dict[str, Any]) -> Dict[str, Any]:
        runner = self._runner()
        guide = getattr(runner, "guide", None) if runner is not None else None
        if not callable(guide):
            return {"ok": False, "code": "no_tool_runtime",
                    "message": "当前 Runtime 没有 Tool Runtime"}
        return guide(str(args.get("tool") or ""))

    def _library_role_ids(self) -> List[str]:
        library = self.role_library
        if library is None or not callable(
                getattr(library, "has_role", None)):
            return []
        return [
            role_id for role_id in self.role_ids
            if library.has_role(role_id)
        ]

    def _tool_role_help(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if not self.role_ids:
            return {"ok": False, "code": "no_role",
                    "message": "当前任务没有设置 Worker 角色"}
        library = self.role_library
        if library is None or not callable(getattr(library, "has_role", None)):
            return {"ok": False, "code": "no_role_library",
                    "message": "当前 Runtime 没有角色资料库"}
        available = self._library_role_ids()
        if not available:
            return {"ok": False, "code": "no_role_library",
                    "message": "当前角色没有可用资料库",
                    "role_id": self.role_id,
                    "role_ids": list(self.role_ids)}
        requested = str(args.get("role_id") or "").strip()
        if requested:
            if requested not in self.role_ids:
                return {"ok": False, "code": "role_not_assigned",
                        "message": "只能查阅当前任务已分配角色的资料",
                        "role_id": requested,
                        "role_ids": list(self.role_ids)}
            if requested not in available:
                return {"ok": False, "code": "no_role_library",
                        "message": "当前角色没有可用资料库",
                        "role_id": requested}
            target_ids = [requested]
        else:
            target_ids = list(available)
        query = str(args.get("query") or "").strip()
        doc = str(args.get("doc") or "").strip()
        if query:
            try:
                limit = max(1, min(int(args.get("max_results") or 10), 20))
            except (TypeError, ValueError):
                limit = 10
            if len(target_ids) == 1:
                return library.search(
                    target_ids[0], query, max_results=limit)
            matches: List[Dict[str, Any]] = []
            for role_id in target_ids:
                remaining = limit - len(matches)
                if remaining <= 0:
                    break
                found = library.search(
                    role_id, query, max_results=max(1, remaining))
                for item in found.get("matches") or []:
                    if len(matches) >= limit:
                        break
                    entry = dict(item)
                    entry["role_id"] = role_id
                    matches.append(entry)
            return {
                "ok": True,
                "role_ids": target_ids,
                "query": query,
                "matches": matches,
                "count": len(matches),
                "truncated": len(matches) >= limit,
            }
        if doc:
            if requested or len(target_ids) == 1:
                return library.read_doc(target_ids[0], doc)
            last_error: Dict[str, Any] = {}
            for role_id in target_ids:
                got = library.read_doc(role_id, doc)
                if got.get("ok"):
                    return got
                if not last_error or got.get("code") == "not_found":
                    last_error = got
            return last_error
        if requested or len(target_ids) == 1:
            return library.list_docs(target_ids[0])
        roles = [library.list_docs(role_id) for role_id in target_ids]
        return {
            "ok": True,
            "role_id": target_ids[0],
            "role_ids": target_ids,
            "roles": roles,
            "count": sum(int(item.get("count") or 0) for item in roles),
        }

    # ------------------------------------------------------------
    # 记忆
    # ------------------------------------------------------------
    def _tool_public_working_memory_read(
        self, _args: Dict[str, Any],
    ) -> Dict[str, Any]:
        service = getattr(self.runtime, "public_working_memory", None)
        if service is None:
            return {"ok": False, "code": "memory_unavailable",
                    "message": "当前 Runtime 没有公共工作记忆"}
        memory = service.read(self.task_id, self.agent_id)
        return {"ok": True, "memory": memory.to_dict()}

    def _tool_public_working_memory_update(
        self, args: Dict[str, Any],
    ) -> Dict[str, Any]:
        service = getattr(self.runtime, "public_working_memory", None)
        if service is None:
            return {"ok": False, "code": "memory_unavailable",
                    "message": "当前 Runtime 没有公共工作记忆"}
        if args.get("expected_revision") is None:
            return {"ok": False, "code": "missing_expected_revision",
                    "message": "需要 expected_revision"}
        items = args.get("items")
        if items is not None and not isinstance(items, Mapping):
            return {"ok": False, "code": "invalid_items",
                    "message": "items 必须是对象"}
        remove = args.get("remove_keys")
        if remove is not None and not isinstance(remove, (list, tuple)):
            return {"ok": False, "code": "invalid_remove_keys",
                    "message": "remove_keys 必须是字符串列表"}
        content = args.get("content")
        if content is not None:
            if items is not None:
                return {"ok": False, "code": "content_and_items",
                        "message": "content 和 items 只能二选一"}
            if not isinstance(content, str):
                return {"ok": False, "code": "invalid_content",
                        "message": "content 必须是字符串"}
            items = {"note": {"kind": "note", "value": content}}
        clean_items = (
            {str(k): dict(v) for k, v in items.items()}
            if isinstance(items, Mapping) else None)
        clean_remove = (
            [str(item) for item in remove] if remove is not None else None)
        if not clean_items and not clean_remove:
            return {"ok": False, "code": "empty_update",
                    "message": "这次更新没有任何条目"}
        memory = service.update(
            self.task_id,
            self.agent_id,
            expected_revision=int(args["expected_revision"]),
            items=clean_items,
            remove_keys=clean_remove,
        )
        return {"ok": True, "memory": memory.to_dict()}

    def _tool_private_working_memory_read(
        self, _args: Dict[str, Any],
    ) -> Dict[str, Any]:
        service = getattr(self.runtime, "private_working_memory", None)
        if service is None:
            return {"ok": False, "code": "memory_unavailable",
                    "message": "当前 Runtime 没有私有工作记忆"}
        memory = service.read(self.agent_id, self.task_id)
        return {"ok": True, "memory": memory.to_dict()}

    def _tool_private_working_memory_update(
        self, args: Dict[str, Any],
    ) -> Dict[str, Any]:
        service = getattr(self.runtime, "private_working_memory", None)
        if service is None:
            return {"ok": False, "code": "memory_unavailable",
                    "message": "当前 Runtime 没有私有工作记忆"}
        if args.get("expected_revision") is None:
            return {"ok": False, "code": "missing_expected_revision",
                    "message": "需要 expected_revision"}
        memory = service.update(
            self.agent_id,
            self.task_id,
            expected_revision=int(args["expected_revision"]),
            nodes=args.get("nodes"),
            remove_nodes=[
                str(item) for item in (args.get("remove_nodes") or [])
            ],
        )
        return {"ok": True, "memory": memory.to_dict()}

    def _tool_short_term_memory_read(
        self, _args: Dict[str, Any],
    ) -> Dict[str, Any]:
        service = getattr(self.runtime, "private_short_term_memory", None)
        if service is None:
            return {"ok": False, "code": "memory_unavailable",
                    "message": "当前 Runtime 没有短期记忆"}
        memory = service.read(self.agent_id)
        return {"ok": True, "memory": memory.to_dict()}

    def _tool_short_term_memory_add(
        self, args: Dict[str, Any],
    ) -> Dict[str, Any]:
        service = getattr(self.runtime, "private_short_term_memory", None)
        if service is None:
            return {"ok": False, "code": "memory_unavailable",
                    "message": "当前 Runtime 没有短期记忆"}
        summary = str(args.get("summary") or "").strip()
        if not summary:
            return {"ok": False, "code": "missing_summary",
                    "message": "summary 不能为空"}
        entry = service.add(
            self.agent_id,
            summary=summary,
            architecture=str(args.get("architecture") or ""),
            notable=str(args.get("notable") or ""),
            importance=int(args.get("importance") or 3),
        )
        return {"ok": True, "entry": entry.to_dict()}

    def _tool_short_term_memory_update(
        self, args: Dict[str, Any],
    ) -> Dict[str, Any]:
        service = getattr(self.runtime, "private_short_term_memory", None)
        if service is None:
            return {"ok": False, "code": "memory_unavailable",
                    "message": "当前 Runtime 没有短期记忆"}
        if args.get("expected_revision") is None:
            return {"ok": False, "code": "missing_expected_revision",
                    "message": "需要 expected_revision"}
        entry_id = str(args.get("entry_id") or "").strip()
        if not entry_id:
            return {"ok": False, "code": "missing_entry_id",
                    "message": "需要 entry_id"}
        memory = service.update(
            self.agent_id,
            expected_revision=int(args["expected_revision"]),
            entry_id=entry_id,
            summary=args.get("summary"),
            architecture=args.get("architecture"),
            notable=args.get("notable"),
            importance=args.get("importance"),
            remove=bool(args.get("remove", False)),
        )
        return {"ok": True, "memory": memory.to_dict()}

    def _tool_short_term_memory_reinforce(
        self, args: Dict[str, Any],
    ) -> Dict[str, Any]:
        service = getattr(self.runtime, "private_short_term_memory", None)
        if service is None:
            return {"ok": False, "code": "memory_unavailable",
                    "message": "当前 Runtime 没有短期记忆"}
        if args.get("expected_revision") is None:
            return {"ok": False, "code": "missing_expected_revision",
                    "message": "需要 expected_revision"}
        entry_id = str(args.get("entry_id") or "").strip()
        if not entry_id:
            return {"ok": False, "code": "missing_entry_id",
                    "message": "需要 entry_id"}
        memory = service.reinforce(
            self.agent_id,
            expected_revision=int(args["expected_revision"]),
            entry_id=entry_id,
            reason=str(args.get("reason") or ""),
        )
        return {"ok": True, "memory": memory.to_dict()}

    def _tool_long_term_memory_search(
        self, args: Dict[str, Any],
    ) -> Dict[str, Any]:
        service = getattr(self.runtime, "private_long_term_memory", None)
        if service is None:
            return {"ok": False, "code": "memory_unavailable",
                    "message": "当前 Runtime 没有长期记忆"}
        entries = service.search(
            self.agent_id, str(args.get("query") or ""))
        return {
            "ok": True,
            "entries": [entry.to_dict() for entry in entries],
        }

    def _tool_long_term_memory_read(
        self, args: Dict[str, Any],
    ) -> Dict[str, Any]:
        service = getattr(self.runtime, "private_long_term_memory", None)
        if service is None:
            return {"ok": False, "code": "memory_unavailable",
                    "message": "当前 Runtime 没有长期记忆"}
        entry_id = str(args.get("entry_id") or "").strip()
        if not entry_id:
            return {"ok": False, "code": "missing_entry_id",
                    "message": "需要 entry_id"}
        try:
            result = service.read(
                self.agent_id, entry_id, task_id=self.task_id)
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "code": "not_found", "message": str(exc)}
        return {"ok": True, **result}

    def _tool_long_term_memory_consolidate(
        self, args: Dict[str, Any],
    ) -> Dict[str, Any]:
        service = getattr(self.runtime, "private_long_term_memory", None)
        if service is None:
            return {"ok": False, "code": "memory_unavailable",
                    "message": "当前 Runtime 没有长期记忆"}
        if args.get("expected_revision") is None:
            return {"ok": False, "code": "missing_expected_revision",
                    "message": "需要 expected_revision"}
        summary = str(args.get("summary") or "").strip()
        if not summary:
            return {"ok": False, "code": "missing_summary",
                    "message": "summary 不能为空"}
        entry, remaining = service.consolidate(
            self.agent_id,
            task_id=self.task_id,
            expected_revision=int(args["expected_revision"]),
            summary=summary,
            tasks=args.get("tasks"),
            events=args.get("events"),
            short_term_entry_ids=args.get("short_term_entry_ids"),
        )
        return {
            "ok": True,
            "entry": entry.to_dict(),
            "remaining": remaining.to_dict(),
        }


__all__ = ["NativeToolbox"]
