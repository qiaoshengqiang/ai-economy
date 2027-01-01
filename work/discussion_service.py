"""Discussion Mode / Agent Forum —— 任务讨论区与公共论坛的持久化服务。

边界：
    · Discussion 属于 Communication / Coordination，不是 Task Core 状态，
      也不是 Task Shared Context / Workspace；
    · 帖子只是 Agent 发言（Agent 观点），不是系统事实；
    · 只有 Owner 能邀请 / 关闭任务讨论区；开放讨论区任何 Agent 可查看/回帖；
    · 任何 Agent 回帖即自动成为参与者；@ 会使其成为参与者，并把提及
      作为消息投递到对方信箱；生活区只进信箱不唤醒，工作区任务讨论
      额外立即创建 discussion 唤醒；
    · 唤醒不轮询：通过绑定的 scheduler 写入统一 agent_alarms(kind='discussion')；
    · 任务中断时讨论区 paused（历史可读，禁止发帖/@/设置唤醒），完成时 closed。

数据表：
    discussion_threads / discussion_members / discussion_posts /
    discussion_wake_runs
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional

from storage.models import (
    TABLE_DISCUSSION_MEMBERS,
    TABLE_DISCUSSION_POSTS,
    TABLE_DISCUSSION_THREADS,
    TABLE_DISCUSSION_WAKE_RUNS,
)


MAX_POST_CHARS = 8000
MAX_MEMBERS_PER_THREAD = 16
MAX_MEMBER_TURNS_PER_THREAD = 6
MAX_POSTS_PER_THREAD = 200
MIN_DISCUSSION_WAKE_SECONDS = 5
MAX_DISCUSSION_WAKE_SECONDS = 3600
MAX_MEMBER_ROLES = 3


def normalize_member_roles(
    role_ids: Any = None, legacy_role_id: Any = "",
) -> List[str]:
    """规范化讨论成员的角色列表（第一个为主角色，去重保序，最多 3 个）。"""
    raw_items: List[Any] = []
    if isinstance(role_ids, str):
        value = role_ids.strip()
        if value:
            raw_items = [value]
    elif isinstance(role_ids, (list, tuple)):
        raw_items = list(role_ids)
    out: List[str] = []
    for item in raw_items:
        value = str(item or "").strip()
        if value and value not in out:
            out.append(value)
    legacy = str(legacy_role_id or "").strip()
    if not out and legacy:
        out = [legacy]
    return out[:MAX_MEMBER_ROLES]


def normalize_scope(scope: Any) -> str:
    """讨论区分区：life=生活区，task=工作区（兼容旧 public/work 值）。"""
    value = str(scope or "").strip().lower()
    if not value or value == "all":
        return ""
    if value in ("life", "public", "forum"):
        return "life"
    if value in ("task", "work"):
        return "task"
    return value


def board_of_thread(thread: Mapping[str, Any]) -> str:
    return "work" if normalize_scope(thread.get("scope")) == "task" else "life"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row(value: Any) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    if isinstance(value, dict):
        return dict(value)
    try:
        return dict(value)
    except Exception:                                         # noqa: BLE001
        return {key: value[key] for key in value.keys()}


def _load_mentions(raw: Any) -> List[str]:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = []
    elif isinstance(raw, (list, tuple)):
        parsed = list(raw)
    else:
        parsed = []
    out: List[str] = []
    if isinstance(parsed, list):
        for item in parsed:
            value = str(item or "").strip()
            if value and value not in out:
                out.append(value)
    return out


def _thread_dict(row: Any) -> Optional[Dict[str, Any]]:
    item = _row(row)
    if item is None:
        return None
    scope = normalize_scope(item.get("scope"))
    item["scope"] = scope or str(item.get("scope") or "")
    item["board"] = "work" if item["scope"] == "task" else "life"
    return item


def _post_dict(row: Any) -> Dict[str, Any]:
    data = _row(row) or {}
    data["mentions"] = _load_mentions(data.get("mentions_json"))
    data["seq"] = int(data.get("seq") or 0)
    return data


def _member_dict(row: Any) -> Optional[Dict[str, Any]]:
    data = _row(row)
    if data is None:
        return None
    stored = _load_mentions(data.get("role_ids_json"))
    roles = normalize_member_roles(stored, data.get("role_id"))
    data["role_ids"] = roles
    if not data.get("role_id") and roles:
        data["role_id"] = roles[0]
    return data


class DiscussionService:
    def __init__(
        self,
        db: Any,
        *,
        max_member_turns_per_thread: int = MAX_MEMBER_TURNS_PER_THREAD,
        max_members_per_thread: int = MAX_MEMBERS_PER_THREAD,
        max_posts_per_thread: int = MAX_POSTS_PER_THREAD,
    ) -> None:
        self.db = db
        self.max_member_turns_per_thread = max(
            1, int(max_member_turns_per_thread))
        self.max_members_per_thread = max(2, int(max_members_per_thread))
        self.max_posts_per_thread = max(10, int(max_posts_per_thread))
        # 由控制面绑定：把讨论事件落到统一 AlarmService 上。
        self._wake_scheduler: Optional[Any] = None
        self._cancel_thread_fn: Optional[Any] = None
        self._cancel_member_fn: Optional[Any] = None
        #: 把 @ 提及作为消息投递到被提及 Agent 的信箱（不直接唤醒）。
        self._mention_inbox_fn: Optional[Any] = None

    def bind_wake_hooks(
        self,
        *,
        scheduler: Optional[Any] = None,
        cancel_thread: Optional[Any] = None,
        cancel_member: Optional[Any] = None,
        mention_inbox: Optional[Any] = None,
    ) -> None:
        """绑定统一闹钟调度 / 信箱投递钩子；未绑定时只持久化讨论状态。"""
        if scheduler is not None:
            self._wake_scheduler = scheduler
        if cancel_thread is not None:
            self._cancel_thread_fn = cancel_thread
        if cancel_member is not None:
            self._cancel_member_fn = cancel_member
        if mention_inbox is not None:
            self._mention_inbox_fn = mention_inbox

    # ------------------------------------------------------------
    # threads
    # ------------------------------------------------------------
    def ensure_task_thread(
        self, task_id: str, owner_agent: str, title: str = "",
    ) -> Dict[str, Any]:
        task_id = str(task_id or "").strip()
        owner = str(owner_agent or "").strip()
        if not task_id or not owner:
            raise ValueError("任务讨论区需要 task_id 和 owner_agent")
        existing = self.db.fetchone(
            f"SELECT * FROM {TABLE_DISCUSSION_THREADS} "
            "WHERE scope = 'task' AND task_id = ? LIMIT 1",
            (task_id,),
        )
        if existing is not None:
            thread = _thread_dict(existing) or {}
            self._ensure_member(thread["thread_id"], owner, "owner", "")
            return self.get_thread(thread["thread_id"]) or thread
        thread_id = f"disc_{uuid.uuid4().hex[:12]}"
        now = _now()
        with self.db.transaction() as conn:
            conn.execute(
                f"""
                INSERT INTO {TABLE_DISCUSSION_THREADS}
                    (thread_id, scope, task_id, title, owner_agent,
                     status, created_at, updated_at, closed_at)
                VALUES (?, 'task', ?, ?, ?, 'open', ?, ?, NULL)
                """,
                (thread_id, task_id, str(title or f"任务 {task_id}")[:200],
                 owner, now, now),
            )
        self._ensure_member(thread_id, owner, "owner", owner)
        return self.get_thread(thread_id)  # type: ignore[return-value]

    def create_life_thread(
        self, owner_agent: str, title: str,
    ) -> Dict[str, Any]:
        """在生活区创建主题；任何 Agent 都可以发起自己的主题。"""
        owner = str(owner_agent or "").strip()
        title_text = str(title or "").strip()
        if not owner:
            raise ValueError("生活区主题需要 owner_agent")
        if not title_text:
            raise ValueError("生活区主题需要 title")
        thread_id = f"life_{uuid.uuid4().hex[:12]}"
        now = _now()
        with self.db.transaction() as conn:
            conn.execute(
                f"""
                INSERT INTO {TABLE_DISCUSSION_THREADS}
                    (thread_id, scope, task_id, title, owner_agent,
                     status, epoch, created_at, updated_at, closed_at)
                VALUES (?, 'life', NULL, ?, ?, 'open', 1, ?, ?, NULL)
                """,
                (thread_id, title_text[:200], owner, now, now),
            )
        self._ensure_member(thread_id, owner, "owner", owner)
        return self.get_thread(thread_id)  # type: ignore[return-value]

    # 旧名兼容：原公共论坛即如今的生活区。
    def create_public_thread(
        self, owner_agent: str, title: str,
    ) -> Dict[str, Any]:
        return self.create_life_thread(owner_agent, title)

    def get_thread(self, thread_id: str) -> Optional[Dict[str, Any]]:
        row = self.db.fetchone(
            f"SELECT * FROM {TABLE_DISCUSSION_THREADS} WHERE thread_id = ?",
            (str(thread_id or ""),),
        )
        return _thread_dict(row)

    def get_thread_for_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        row = self.db.fetchone(
            f"SELECT * FROM {TABLE_DISCUSSION_THREADS} "
            "WHERE scope = 'task' AND task_id = ? LIMIT 1",
            (str(task_id or ""),),
        )
        return _thread_dict(row)

    def list_threads(
        self, *, scope: str = "", status: str = "", limit: int = 50,
    ) -> List[Dict[str, Any]]:
        where: List[str] = []
        args: List[Any] = []
        normalized = normalize_scope(scope)
        if normalized:
            where.append("scope IN (?, ?)" if normalized == "life"
                         else "scope = ?")
            if normalized == "life":
                args.extend(["life", "public"])
            else:
                args.append(normalized)
        if status:
            where.append("status = ?")
            args.append(str(status))
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        args.append(max(1, min(int(limit or 50), 200)))
        rows = self.db.fetchall(
            f"SELECT * FROM {TABLE_DISCUSSION_THREADS}{clause} "
            "ORDER BY updated_at DESC LIMIT ?",
            tuple(args),
        )
        return [_thread_dict(row) or {} for row in rows]

    def close_thread(
        self, thread_id: str, *, actor: str = "", reason: str = "",
    ) -> bool:
        thread = self.get_thread(thread_id)
        if thread is None:
            return False
        if actor and actor != thread["owner_agent"]:
            raise ValueError("只有讨论区 Owner 可以关闭讨论区")
        now = _now()
        with self.db.transaction() as conn:
            cur = conn.execute(
                f"UPDATE {TABLE_DISCUSSION_THREADS} "
                "SET status = 'closed', updated_at = ?, closed_at = ? "
                "WHERE thread_id = ? AND status IN ('open', 'paused')",
                (now, now, str(thread_id)),
            )
            changed = cur.rowcount > 0
        if changed:
            self._cancel_thread_wakes(str(thread_id))
        return changed

    def close_task_thread(self, task_id: str, reason: str = "") -> bool:
        thread = self.get_thread_for_task(task_id)
        if thread is None:
            return False
        return self.close_thread(thread["thread_id"], reason=reason)

    def pause_task_thread(self, task_id: str) -> Optional[Dict[str, Any]]:
        """任务中断：讨论区暂停（历史可读，不能发帖/@/设置唤醒）。"""
        thread = self.get_thread_for_task(str(task_id or ""))
        if thread is None:
            return None
        if str(thread.get("status") or "") != "open":
            return thread
        thread_id = str(thread.get("thread_id") or "")
        now = _now()
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE {TABLE_DISCUSSION_THREADS} "
                "SET status = 'paused', updated_at = ? "
                "WHERE thread_id = ? AND status = 'open'",
                (now, thread_id),
            )
        self._cancel_thread_wakes(thread_id)
        return self.get_thread(thread_id)

    def reopen_task_thread(self, task_id: str) -> Optional[Dict[str, Any]]:
        """任务续跑 / 返工：重新打开讨论区并推进讨论轮次 epoch。

        保留旧帖子与成员；推进 epoch 让参与者在下一次唤醒得到续接上下文
        （历史回顾 + 本轮新要求）；重置成员自动回合计数；旧游标保留。
        """
        thread = self.get_thread_for_task(str(task_id or ""))
        if thread is None:
            return None
        if str(thread.get("status") or "") == "open":
            return thread
        thread_id = str(thread.get("thread_id") or "")
        now = _now()
        epoch = int(thread.get("epoch") or 1) + 1
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE {TABLE_DISCUSSION_THREADS} "
                "SET status = 'open', closed_at = NULL, updated_at = ?, "
                "epoch = ?, reopened_at = ? WHERE thread_id = ?",
                (now, epoch, now, thread_id),
            )
            conn.execute(
                f"UPDATE {TABLE_DISCUSSION_MEMBERS} SET turns = 0 "
                "WHERE thread_id = ? AND state = 'active'",
                (thread_id,),
            )
        self._cancel_thread_wakes(thread_id)
        return self.get_thread(thread_id)

    # ------------------------------------------------------------
    # 内部唤醒钩子
    # ------------------------------------------------------------
    def _cancel_thread_wakes(self, thread_id: str) -> None:
        fn = self._cancel_thread_fn
        if fn is None:
            return
        try:
            fn(str(thread_id))
        except Exception:                                     # noqa: BLE001
            pass

    def _cancel_member_wake(self, thread_id: str, agent_id: str) -> int:
        fn = self._cancel_member_fn
        if fn is None:
            return 0
        try:
            return int(fn(str(thread_id), str(agent_id)) or 0)
        except Exception:                                     # noqa: BLE001
            return 0

    def _emit_wake(
        self,
        agent_id: str,
        thread: Mapping[str, Any],
        *,
        trigger: str,
        actor: str,
        seq: int,
        reason: str = "",
        instruction: str = "",
        delay_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        cb = self._wake_scheduler
        if cb is None:
            return {"ok": False, "error": "wake_scheduler_unavailable"}
        payload = {
            "agent_id": str(agent_id),
            "thread_id": str(thread.get("thread_id") or ""),
            "task_id": str(thread.get("task_id") or ""),
            "scope": str(thread.get("scope") or ""),
            "trigger": str(trigger),
            "actor": str(actor or ""),
            "seq": int(seq or 0),
            "reason": str(reason or ""),
            "instruction": str(instruction or ""),
            "delay_seconds": delay_seconds,
        }
        try:
            result = cb(payload)
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return dict(result) if isinstance(result, Mapping) else {"ok": True}

    def _emit_mention_inbox(
        self,
        agent_id: str,
        thread: Mapping[str, Any],
        post: Mapping[str, Any],
        *,
        actor: str,
    ) -> Dict[str, Any]:
        """@ 提及 → 投递到对方信箱（被动消息，不直接唤醒）。"""
        cb = self._mention_inbox_fn
        if cb is None:
            return {"ok": False, "error": "mention_inbox_unavailable"}
        event = {
            "agent_id": str(agent_id),
            "thread_id": str(thread.get("thread_id") or ""),
            "post_id": str(post.get("post_id") or ""),
            "seq": int(post.get("seq") or 0),
            "scope": str(thread.get("scope") or ""),
            "task_id": str(thread.get("task_id") or ""),
            "title": str(thread.get("title") or thread.get("thread_id") or ""),
            "author_agent": str(actor or post.get("author_agent") or ""),
            "content": str(post.get("content") or ""),
        }
        try:
            result = cb(event)
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return dict(result) if isinstance(result, Mapping) else {"ok": True}

    # ------------------------------------------------------------
    # members
    # ------------------------------------------------------------
    def _thread_epoch(self, thread_id: str) -> int:
        thread = self.get_thread(thread_id) or {}
        try:
            return max(1, int(thread.get("epoch") or 1))
        except (TypeError, ValueError):
            return 1

    def _ensure_member(
        self, thread_id: str, agent_id: str, role_id: str, invited_by: str,
        *, recap_pending: bool = False,
        role_ids: Optional[Iterable[str]] = None,
    ) -> None:
        existing = self.db.fetchone(
            f"SELECT * FROM {TABLE_DISCUSSION_MEMBERS} "
            "WHERE thread_id = ? AND agent_id = ?",
            (thread_id, agent_id),
        )
        epoch = self._thread_epoch(thread_id)
        latest = self.latest_seq(thread_id)
        incoming_roles = normalize_member_roles(role_ids, role_id)
        incoming_primary = incoming_roles[0] if incoming_roles else ""
        incoming_json = json.dumps(incoming_roles, ensure_ascii=False)
        if existing is not None:
            row = _member_dict(existing) or {}
            existing_roles = list(row.get("role_ids") or [])
            final_roles = existing_roles or incoming_roles
            final_primary = (
                str(row.get("role_id") or "") or
                (final_roles[0] if final_roles else ""))
            final_json = json.dumps(final_roles, ensure_ascii=False)
            active = str(row.get("state") or "") == "active"
            if not active:
                with self.db.transaction() as conn:
                    conn.execute(
                        f"UPDATE {TABLE_DISCUSSION_MEMBERS} "
                        "SET state = 'active', "
                        "role_id = ?, role_ids_json = ?, "
                        "invited_by = CASE WHEN ? != '' THEN ? ELSE invited_by END, "
                        "seen_epoch = ?, recap_pending = ?, "
                        "last_seen_seq = ?, last_notified_seq = ? "
                        "WHERE thread_id = ? AND agent_id = ?",
                        (
                            final_primary, final_json,
                            str(invited_by or ""), str(invited_by or ""),
                            0 if recap_pending else epoch,
                            1 if recap_pending else 0,
                            latest, latest,
                            thread_id, agent_id,
                        ),
                    )
            else:
                assignments = []
                args = []
                # Owner 显式邀请并给出角色时，允许补充 / 更新讨论角色；
                # 仅 @ 提及（incoming_roles 为空）不会清除已有角色。
                if incoming_roles and incoming_roles != existing_roles:
                    final_roles = list(incoming_roles)
                    final_primary = final_roles[0] if final_roles else ""
                    final_json = json.dumps(final_roles, ensure_ascii=False)
                    assignments.extend(["role_id = ?", "role_ids_json = ?"])
                    args.extend([final_primary, final_json])
                if recap_pending:
                    assignments.extend([
                        "recap_pending = 1", "seen_epoch = 0",
                    ])
                if assignments:
                    args.extend([thread_id, agent_id])
                    with self.db.transaction() as conn:
                        conn.execute(
                            f"UPDATE {TABLE_DISCUSSION_MEMBERS} "
                            f"SET {', '.join(assignments)} "
                            "WHERE thread_id = ? AND agent_id = ?",
                            tuple(args),
                        )
            return
        now = _now()
        with self.db.transaction() as conn:
            conn.execute(
                f"""
                INSERT INTO {TABLE_DISCUSSION_MEMBERS}
                    (thread_id, agent_id, role_id, role_ids_json,
                     invited_by, joined_at,
                     last_seen_seq, last_notified_seq, turns, seen_epoch,
                     recap_pending, state)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'active')
                """,
                (thread_id, agent_id, incoming_primary, incoming_json,
                 str(invited_by or ""), now, latest, latest,
                 0 if recap_pending else epoch,
                 1 if recap_pending else 0),
            )

    def add_member(
        self, thread_id: str, agent_id: str, *, actor: str = "",
        role_id: str = "",
        role_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        thread = self.get_thread(thread_id)
        if thread is None:
            raise ValueError(f"讨论区不存在：{thread_id}")
        if thread.get("status") != "open":
            raise ValueError("讨论区已关闭，不能邀请")
        owner = str(thread.get("owner_agent") or "")
        target = str(agent_id or "").strip()
        if not target:
            raise ValueError("邀请需要 agent_id")
        if thread.get("scope") == "task" and actor and actor != owner:
            raise ValueError("只有任务 Owner 可以邀请讨论成员")
        if target == owner:
            self._ensure_member(
                thread_id, target, "owner", actor,
                role_ids=role_ids, role_id=role_id)
        else:
            members = [
                item for item in self.list_members(thread_id)
                if str(item.get("state") or "") == "active"
            ]
            if len(members) >= self.max_members_per_thread and not any(
                item.get("agent_id") == target for item in members
            ):
                raise ValueError("讨论区成员数已达上限")
            self._ensure_member(
                thread_id, target, str(role_id or ""),
                str(actor or owner), recap_pending=True,
                role_ids=role_ids)
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE {TABLE_DISCUSSION_THREADS} SET updated_at = ? "
                "WHERE thread_id = ?",
                (_now(), thread_id),
            )
        # 被拉入讨论 → 立即唤醒，并让他知道被拉入了哪个任务讨论。
        if target != str(actor or "").strip():
            self._emit_wake(
                target, thread, trigger="invite", actor=str(actor or owner),
                seq=self.latest_seq(thread_id),
                reason=f"你被 {actor or owner} 拉入了讨论区「{thread.get('title') or thread_id}」",
                instruction=(
                    "你已被拉入这个任务的讨论。查看你参与的讨论区、未读帖子与历史回顾，"
                    "按需要发帖/@其他 Agent，并决定是否设置下次讨论唤醒时间。"))
        return next(
            (item for item in self.list_members(thread_id)
             if item.get("agent_id") == target), {})

    def remove_member(self, thread_id: str, agent_id: str, *, actor: str = "") -> bool:
        thread = self.get_thread(thread_id)
        if thread is None:
            return False
        if actor and actor != thread.get("owner_agent"):
            raise ValueError("只有讨论区 Owner 可以移除成员")
        if str(agent_id) == str(thread.get("owner_agent")):
            raise ValueError("不能移除讨论区 Owner")
        with self.db.transaction() as conn:
            cur = conn.execute(
                f"UPDATE {TABLE_DISCUSSION_MEMBERS} SET state = 'removed' "
                "WHERE thread_id = ? AND agent_id = ?",
                (thread_id, str(agent_id)),
            )
            changed = cur.rowcount > 0
        if changed:
            self._cancel_member_wake(str(thread_id), str(agent_id))
        return changed

    def list_members(self, thread_id: str) -> List[Dict[str, Any]]:
        rows = self.db.fetchall(
            f"SELECT * FROM {TABLE_DISCUSSION_MEMBERS} "
            "WHERE thread_id = ? ORDER BY joined_at, agent_id",
            (str(thread_id),),
        )
        return [_member_dict(row) or {} for row in rows]

    def get_member(self, thread_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        row = self.db.fetchone(
            f"SELECT * FROM {TABLE_DISCUSSION_MEMBERS} "
            "WHERE thread_id = ? AND agent_id = ?",
            (str(thread_id), str(agent_id)),
        )
        return _member_dict(row)

    # ------------------------------------------------------------
    # posts
    # ------------------------------------------------------------
    def latest_seq(self, thread_id: str) -> int:
        row = self.db.fetchone(
            f"SELECT COALESCE(MAX(seq), 0) AS seq FROM {TABLE_DISCUSSION_POSTS} "
            "WHERE thread_id = ?",
            (str(thread_id),),
        )
        data = _row(row) or {}
        return int(data.get("seq") or 0)

    def post_stats(self, thread_id: str) -> Dict[str, Any]:
        """主题帖子配额：Agent 用来判断主题是否已满、避免继续回帖。"""
        used = self.latest_seq(thread_id)
        limit = int(self.max_posts_per_thread)
        remaining = max(0, limit - used)
        return {
            "post_count": used,
            "max_posts": limit,
            "posts_remaining": remaining,
            "is_full": used >= limit,
        }

    def thread_with_post_stats(self, thread: Mapping[str, Any]) -> Dict[str, Any]:
        """复制 thread 并附带帖子配额字段。"""
        item = dict(thread)
        thread_id = str(item.get("thread_id") or "").strip()
        if thread_id:
            item.update(self.post_stats(thread_id))
        return item

    def list_posts(
        self, thread_id: str, *, after_seq: int = 0, limit: int = 100,
    ) -> List[Dict[str, Any]]:
        rows = self.db.fetchall(
            f"SELECT * FROM {TABLE_DISCUSSION_POSTS} "
            "WHERE thread_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
            (str(thread_id), int(after_seq or 0),
             max(1, min(int(limit or 100), 300))),
        )
        return [_post_dict(row) for row in rows]

    def post(
        self, thread_id: str, author_agent: str, content: str,
        *, mentions: Optional[Iterable[str]] = None,
        reply_to: Optional[str] = None,
        post_id: str = "",
    ) -> Dict[str, Any]:
        thread = self.get_thread(thread_id)
        if thread is None:
            raise ValueError(f"讨论区不存在：{thread_id}")
        status = str(thread.get("status") or "")
        if status != "open":
            if status == "paused":
                raise ValueError("讨论区已暂停，不能发帖")
            raise ValueError("讨论区已关闭，不能发帖")
        author = str(author_agent or "").strip()
        text = str(content or "").strip()
        if not author:
            raise ValueError("发帖需要 author_agent")
        if not text:
            raise ValueError("帖子内容不能为空")
        if len(text) > MAX_POST_CHARS:
            text = text[:MAX_POST_CHARS]
        scope = str(thread.get("scope") or "task")
        owner = str(thread.get("owner_agent") or "")
        epoch = self._thread_epoch(thread_id)

        clean_mentions: List[str] = []
        for item in mentions or ():
            value = str(item or "").strip()
            if value and value != author and value not in clean_mentions:
                clean_mentions.append(value)

        # 任何 Agent 都可以在开放讨论区回帖；回帖即成为参与者。
        before = self.get_member(thread_id, author)
        author_was_active = bool(
            before is not None
            and str(before.get("state") or "") == "active")
        if not author_was_active:
            self._ensure_member(
                thread_id, author, "", "", recap_pending=False)

        # @ 任何人都会让其成为参与者，并在其第一次唤醒时带着讨论上下文。
        for item in clean_mentions:
            existing = self.get_member(thread_id, item)
            active = bool(
                existing is not None
                and str(existing.get("state") or "") == "active")
            if not active:
                self._ensure_member(
                    thread_id, item, "", owner, recap_pending=True)

        pid = str(post_id or "").strip() or f"post_{uuid.uuid4().hex[:12]}"
        now = _now()
        seq = 0
        try:
            with self.db.transaction() as conn:
                row = conn.execute(
                    f"SELECT COALESCE(MAX(seq), 0) AS seq "
                    f"FROM {TABLE_DISCUSSION_POSTS} WHERE thread_id = ?",
                    (str(thread_id),),
                ).fetchone()
                seq_before = int((_row(row) or {}).get("seq") or 0)
                if seq_before >= self.max_posts_per_thread:
                    raise ValueError(
                        f"讨论区帖子数量已达上限（{seq_before}/"
                        f"{self.max_posts_per_thread}），不能再回帖；"
                        "请用 discussion_create 开新主题，或停止讨论")
                seq = seq_before + 1
                conn.execute(
                    f"""
                    INSERT INTO {TABLE_DISCUSSION_POSTS}
                        (post_id, thread_id, seq, author_agent, content,
                         mentions_json, reply_to, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (pid, thread_id, seq, author, text,
                     json.dumps(clean_mentions, ensure_ascii=False),
                     reply_to, now),
                )
                conn.execute(
                    f"UPDATE {TABLE_DISCUSSION_THREADS} SET updated_at = ? "
                    "WHERE thread_id = ?",
                    (now, thread_id),
                )
        except Exception as exc:                              # noqa: BLE001
            # 幂等：同一 post_id 重试直接返回已有帖子
            existing = self.db.fetchone(
                f"SELECT * FROM {TABLE_DISCUSSION_POSTS} WHERE post_id = ?",
                (pid,),
            )
            if existing is not None:
                return _post_dict(existing)
            raise exc

        # 新加入的主动回帖者已经在现场：标记已看当前轮，不做整段回顾。
        if not author_was_active:
            self.advance_cursor(thread_id, author, seq)
            with self.db.transaction() as conn:
                conn.execute(
                    f"UPDATE {TABLE_DISCUSSION_MEMBERS} "
                    "SET seen_epoch = ?, recap_pending = 0 "
                    "WHERE thread_id = ? AND agent_id = ?",
                    (epoch, str(thread_id), author),
                )

        row = self.db.fetchone(
            f"SELECT * FROM {TABLE_DISCUSSION_POSTS} WHERE post_id = ?",
            (pid,),
        )
        post = _post_dict(row)

        # 显式 @：先作为消息进入对方信箱（不通过 message 路线重复唤醒）。
        # · 生活区：只进信箱，被动等待下次周期/其他唤醒时处理；
        # · 工作区（任务讨论）：额外立即创建 discussion 唤醒，保证协作效率；
        #   Owner 的立即通知统一走下面的 member_post 分支，避免重复唤醒。
        for item in clean_mentions:
            if item == author:
                continue
            self._emit_mention_inbox(item, thread, post, actor=author)
            if scope == "task" and item != owner:
                self._emit_wake(
                    item, thread, trigger="mention", actor=author, seq=seq,
                    reason=f"{author} 在任务讨论区 @ 了你",
                    instruction=(
                        "有人在工作区任务讨论区 @ 了你：查看未读讨论内容，"
                        "按需要回帖/@ 其他 Agent，或决定下次唤醒时间。"),
                )
        # 任务讨论区里，成员新帖仍通知 Owner（即使 Owner 被 @，也
        # 统一走这里，避免等待讨论的 Task 停住）。
        if scope == "task" and owner and owner != author:
            self._emit_wake(
                owner, thread, trigger="member_post", actor=author, seq=seq,
                reason=f"任务讨论区有新回复（{author}）",
                instruction=(
                    "讨论区有新回复：查看未读内容并决定是否继续讨论/恢复工作。"),
            )
        return post

    # ------------------------------------------------------------
    # 游标 / 唤醒扫描
    # ------------------------------------------------------------
    def mark_seen(self, thread_id: str, agent_id: str, seq: int) -> None:
        now_seq = max(0, int(seq or 0))
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE {TABLE_DISCUSSION_MEMBERS} "
                "SET last_seen_seq = MAX(last_seen_seq, ?) "
                "WHERE thread_id = ? AND agent_id = ?",
                (now_seq, str(thread_id), str(agent_id)),
            )

    def mark_notified(self, thread_id: str, agent_id: str, seq: int) -> None:
        now_seq = max(0, int(seq or 0))
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE {TABLE_DISCUSSION_MEMBERS} "
                "SET last_notified_seq = MAX(last_notified_seq, ?) "
                "WHERE thread_id = ? AND agent_id = ?",
                (now_seq, str(thread_id), str(agent_id)),
            )

    def advance_cursor(self, thread_id: str, agent_id: str, seq: int) -> None:
        now_seq = max(0, int(seq or 0))
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE {TABLE_DISCUSSION_MEMBERS} "
                "SET last_seen_seq = MAX(last_seen_seq, ?), "
                "last_notified_seq = MAX(last_notified_seq, ?) "
                "WHERE thread_id = ? AND agent_id = ?",
                (now_seq, now_seq, str(thread_id), str(agent_id)),
            )

    def ack_discussion_context(
        self, thread_id: str, agent_id: str, seq: int, epoch: int,
    ) -> None:
        """一次唤醒成功消费了讨论上下文：推进已见游标与讨论轮次。"""
        now_seq = max(0, int(seq or 0))
        seen_epoch = max(1, int(epoch or 1))
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE {TABLE_DISCUSSION_MEMBERS} "
                "SET last_seen_seq = MAX(last_seen_seq, ?), "
                "last_notified_seq = MAX(last_notified_seq, ?), "
                "seen_epoch = MAX(seen_epoch, ?), recap_pending = 0 "
                "WHERE thread_id = ? AND agent_id = ?",
                (now_seq, now_seq, seen_epoch,
                 str(thread_id), str(agent_id)),
            )

    def schedule_self_wake(
        self, thread_id: str, agent_id: str, delay_seconds: Any,
        *, reason: str = "",
    ) -> Dict[str, Any]:
        """参与者自行设置下一次讨论唤醒（复用统一闹钟系统）。"""
        thread = self.get_thread(str(thread_id or ""))
        if thread is None:
            return {"ok": False, "error": "thread_not_found",
                    "message": "讨论区不存在"}
        if str(thread.get("status") or "") != "open":
            return {"ok": False, "error": "discussion_not_open",
                    "message": "任务中断或完成、讨论区未开启，不能设置下次唤醒时间"}
        member = self.get_member(thread["thread_id"], str(agent_id or ""))
        if member is None or str(member.get("state") or "") != "active":
            return {"ok": False, "error": "not_participant",
                    "message": "只有当前参与讨论的 Agent 可以设置下次唤醒时间"}
        try:
            delay = int(delay_seconds)
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid_delay_seconds",
                    "message": "delay_seconds 必须是整数秒"}
        if delay < MIN_DISCUSSION_WAKE_SECONDS:
            return {"ok": False, "error": "delay_too_small",
                    "message": f"delay_seconds 不能小于 {MIN_DISCUSSION_WAKE_SECONDS}"}
        if delay > MAX_DISCUSSION_WAKE_SECONDS:
            return {"ok": False, "error": "delay_too_large",
                    "message": f"delay_seconds 不能大于 {MAX_DISCUSSION_WAKE_SECONDS}"}
        if self._wake_scheduler is None:
            return {"ok": False, "error": "alarm_unavailable",
                    "message": "当前没有可用闹钟服务"}
        payload = {
            "agent_id": str(agent_id),
            "thread_id": str(thread["thread_id"]),
            "task_id": str(thread.get("task_id") or ""),
            "scope": str(thread.get("scope") or ""),
            "trigger": "self",
            "actor": str(agent_id),
            "seq": self.latest_seq(thread["thread_id"]),
            "reason": str(reason or "讨论唤醒时间到"),
            "instruction": (
                "你按自己的讨论唤醒时间醒来：查看你参与的讨论区未读内容，"
                "按需要加入讨论，并再次决定是否设置下次唤醒时间。"),
            "delay_seconds": delay,
        }
        try:
            result = self._wake_scheduler(payload)
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        out = dict(result) if isinstance(result, Mapping) else {"ok": True}
        if out.get("ok", True):
            out.update({
                "ok": True, "thread_id": str(thread["thread_id"]),
                "delay_seconds": delay,
            })
        return out

    def cancel_self_wake(self, thread_id: str, agent_id: str) -> Dict[str, Any]:
        removed = self._cancel_member_wake(
            str(thread_id or ""), str(agent_id or ""))
        return {"ok": True, "thread_id": str(thread_id or ""),
                "cancelled": int(removed)}

    def count_turn(self, thread_id: str, agent_id: str) -> int:
        with self.db.transaction() as conn:
            cur = conn.execute(
                f"UPDATE {TABLE_DISCUSSION_MEMBERS} SET turns = turns + 1 "
                "WHERE thread_id = ? AND agent_id = ?",
                (str(thread_id), str(agent_id)),
            )
            return max(0, int(cur.rowcount or 0))

    def pending_owner_wakes(self) -> List[Dict[str, Any]]:
        """任务讨论区里，成员新帖 > Owner.last_notified_seq 的待处理项。"""
        out: List[Dict[str, Any]] = []
        threads = self.list_threads(scope="task", status="open", limit=200)
        for thread in threads:
            thread_id = str(thread.get("thread_id") or "")
            owner = str(thread.get("owner_agent") or "")
            member = self.get_member(thread_id, owner)
            if member is None:
                continue
            cursor = int(member.get("last_notified_seq") or 0)
            posts = [
                item for item in self.list_posts(
                    thread_id, after_seq=cursor, limit=50)
                if item.get("author_agent") != owner
            ]
            if not posts:
                continue
            out.append({
                "thread": thread,
                "thread_id": thread_id,
                "task_id": str(thread.get("task_id") or ""),
                "owner_agent": owner,
                "posts": posts,
                "max_seq": max(int(item["seq"]) for item in posts),
            })
        return out

    def pending_member_wakes(self) -> List[Dict[str, Any]]:
        """被显式 @ 的活跃成员，且帖子 seq > 该成员 last_notified_seq。"""
        out: List[Dict[str, Any]] = []
        threads = self.list_threads(status="open", limit=200)
        for thread in threads:
            thread_id = str(thread.get("thread_id") or "")
            scope = str(thread.get("scope") or "task")
            owner = str(thread.get("owner_agent") or "")
            members = [
                item for item in self.list_members(thread_id)
                if str(item.get("state") or "") == "active"
            ]
            by_agent = {str(item.get("agent_id")): item for item in members}
            cursor_by_agent = {
                aid: int(item.get("last_notified_seq") or 0)
                for aid, item in by_agent.items()
            }
            posts = self.list_posts(thread_id, after_seq=0, limit=300)
            for agent_id, member in by_agent.items():
                if agent_id == owner and scope == "task":
                    continue  # Task Owner 由 pending_owner_wakes 处理
                cursor = cursor_by_agent.get(agent_id, 0)
                pending = [
                    item for item in posts
                    if int(item["seq"]) > cursor
                    and item.get("author_agent") != agent_id
                    and agent_id in (item.get("mentions") or [])
                ]
                if not pending:
                    continue
                turns = int(member.get("turns") or 0)
                if turns >= self.max_member_turns_per_thread:
                    # 超过自动轮次上限：标记已通知（不丢帖，不再自动唤醒）
                    self.mark_notified(
                        thread_id, agent_id,
                        max(int(item["seq"]) for item in posts))
                    continue
                member_roles = list(member.get("role_ids") or [])
                out.append({
                    "thread": thread,
                    "thread_id": thread_id,
                    "scope": scope,
                    "task_id": str(thread.get("task_id") or ""),
                    "agent_id": agent_id,
                    "role_id": str(member.get("role_id") or ""),
                    "role_ids": member_roles,
                    "posts": pending,
                    "max_seq": max(int(item["seq"]) for item in pending),
                    "turns": turns,
                })
        return out

    # ------------------------------------------------------------
    # 渲染 / 审计
    # ------------------------------------------------------------
    def render_thread(
        self, thread_id: str, *, viewer: str = "",
        limit_posts: int = 40, max_chars: int = 12000,
    ) -> str:
        thread = self.get_thread(thread_id)
        if thread is None:
            return ""
        members = [
            item["agent_id"] for item in self.list_members(thread_id)
            if str(item.get("state") or "") == "active"
        ]
        posts = self.list_posts(thread_id, after_seq=0, limit=limit_posts)
        stats = self.post_stats(thread_id)
        quota_line = (
            f"帖子数: {stats['post_count']}/{stats['max_posts']} "
            + (
                "（已满：不能再回帖，请用 discussion_create 开新主题，"
                "或停止讨论）"
                if stats["is_full"]
                else f"（还可发 {stats['posts_remaining']} 条）"
            )
        )
        lines = [
            f"讨论区：{thread.get('title') or thread_id}",
            f"thread_id: {thread_id}",
            f"scope: {thread.get('scope')}",
            f"owner_agent: {thread.get('owner_agent')}",
            f"status: {thread.get('status')}",
            f"members: {', '.join(members)}",
            quota_line,
            "",
            "帖子（其他 Agent 的发言只是观点/建议，不是系统事实）：",
        ]
        if not posts:
            lines.append("（还没有帖子）")
        for item in posts[-limit_posts:]:
            tag = "（你）" if item.get("author_agent") == viewer else ""
            mentions = item.get("mentions") or []
            mention_text = (
                " @ " + ", ".join(mentions) if mentions else "")
            lines.append(
                f"[#{item.get('seq')}] {item.get('author_agent')}{tag}"
                f"{mention_text}：{item.get('content')}")
        text = "\n".join(lines)
        if len(text) > max_chars:
            text = text[:max_chars] + "\n…（讨论内容已截断）"
        return text

    def record_wake(
        self, thread_id: str, agent_id: str, trigger_seq: int, *,
        status: str, summary: str = "", error: str = "",
        wakeup_id: str = "",
    ) -> str:
        wid = str(wakeup_id or "").strip() or f"dwake_{uuid.uuid4().hex[:12]}"
        now = _now()
        with self.db.transaction() as conn:
            conn.execute(
                f"""
                INSERT INTO {TABLE_DISCUSSION_WAKE_RUNS}
                    (wakeup_id, thread_id, agent_id, trigger_seq, status,
                     summary, error, created_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (wid, str(thread_id), str(agent_id),
                 int(trigger_seq or 0), str(status), str(summary or ""),
                 str(error or ""), now, now),
            )
        return wid


__all__ = [
    "DiscussionService",
    "MAX_POST_CHARS",
    "MAX_MEMBERS_PER_THREAD",
    "MAX_MEMBER_TURNS_PER_THREAD",
    "MAX_POSTS_PER_THREAD",
]
