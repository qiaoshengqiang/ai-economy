"""
Front 私有空间 / 草稿动作
=========================

Front 可以连续调用 LLM，并通过动作准备自己的文件；这些文件不进入
Task Workspace，只有 handoff 的 `brief.files` 才会交给 Work Agent。
"""

from __future__ import annotations

from core.workspace import Workspace
from work.drafts import TaskDraftStore
from work.front_actions import (
    FRONT_ACTION_TYPES,
    build_front_dispatcher,
    execute_front_actions,
)


def _setup(
    tmp_path, artifact_read_fn=None, project_root="",
    message_send_fn=None, agent_busy_fn=None, front_agent="agent_a",
):
    workspace = Workspace(tmp_path / "agent_a", "agent_a")
    drafts = TaskDraftStore(
        task_id="front", workspace_of=lambda _aid: workspace)
    dispatcher = build_front_dispatcher(
        workspace_of=lambda _aid: workspace, drafts=drafts,
        artifact_read_fn=artifact_read_fn,
        message_send_fn=message_send_fn,
        agent_busy_fn=agent_busy_fn,
        front_agent=front_agent,
        project_root=project_root)
    return workspace, dispatcher


def test_front_can_write_and_read_private_files(tmp_path):
    workspace, dispatcher = _setup(tmp_path)

    receipt = execute_front_actions(
        dispatcher,
        [
            {"type": "private_write", "parameters": {
                "path": "src/app.js", "content": "const x = 1;"}},
            {"type": "private_read", "parameters": {"path": "src/app.js"}},
        ],
        agent_id="agent_a",
    )

    assert workspace.read_text("src/app.js") == "const x = 1;"
    assert "private_write" in receipt
    assert "const x = 1;" in receipt


def test_front_can_write_and_read_drafts(tmp_path):
    _workspace, dispatcher = _setup(tmp_path)

    receipt = execute_front_actions(
        dispatcher,
        [
            {"type": "draft_write", "parameters": {
                "content": "DRAFT-CONTENT", "label": "code"}},
            {"type": "draft_list", "parameters": {}},
        ],
        agent_id="agent_a",
    )

    assert "draft_write" in receipt
    assert "draft_list" in receipt
    assert "content_chars" in receipt


def test_front_action_set_is_scoped():
    assert "artifact_read" in FRONT_ACTION_TYPES
    assert "message_send" in FRONT_ACTION_TYPES
    assert {
        "discussion_list", "discussion_read",
        "discussion_create", "discussion_post",
        "life_log_list", "life_log_read",
    } <= FRONT_ACTION_TYPES
    assert {"project_list", "project_read"} <= FRONT_ACTION_TYPES
    assert {
        "private_read", "private_write", "private_list", "private_delete",
        "draft_read", "draft_write", "draft_append", "draft_list",
        "draft_delete",
    } <= FRONT_ACTION_TYPES
    assert "workspace_write" not in FRONT_ACTION_TYPES
    assert "project_write" not in FRONT_ACTION_TYPES
    assert "run_tool" not in FRONT_ACTION_TYPES


def test_front_can_read_task_artifact(tmp_path):
    calls = []

    def artifact_read(task_id, path, *, start_line=None, max_lines=None):
        calls.append((task_id, path, start_line, max_lines))
        return {
            "ok": True, "task_id": task_id, "path": path,
            "content": "line1\nline2", "chars": 11,
            "total_lines": 2, "start_line": 1, "max_lines": 2,
            "next_start_line": None,
        }

    _workspace, dispatcher = _setup(
        tmp_path, artifact_read_fn=artifact_read)
    receipt = execute_front_actions(
        dispatcher,
        [{"type": "artifact_read", "parameters": {
            "task_id": "task_x", "path": "index.html",
            "start_line": 1, "max_lines": 2}}],
        agent_id="agent_a",
    )

    assert calls == [("task_x", "index.html", 1, 2)]
    assert "line1" in receipt
    assert "artifact_read" in receipt


def test_front_can_message_idle_agent(tmp_path):
    calls = []

    def send(_comm, *, from_agent, to_agent, message_type, text, payload):
        calls.append({
            "from_agent": from_agent, "to_agent": to_agent,
            "message_type": message_type, "text": text,
            "payload": payload,
        })
        return {
            "ok": True, "message_id": "msg_1", "to": to_agent,
            "message_type": message_type,
        }

    _workspace, dispatcher = _setup(
        tmp_path, message_send_fn=send,
        agent_busy_fn=lambda _aid: False)
    receipt = execute_front_actions(
        dispatcher,
        [{"type": "message_send", "parameters": {
            "to": "agent_b", "text": "顺便看一下测试"}}],
        agent_id="agent_a",
    )

    assert calls == [{
        "from_agent": "agent_a", "to_agent": "agent_b",
        "message_type": "TEXT", "text": "顺便看一下测试",
        "payload": None,
    }]
    assert "msg_1" in receipt


def test_front_message_send_rejects_busy_and_lifecycle(tmp_path):
    calls = []

    def send(_comm, **kwargs):
        calls.append(kwargs)
        return {"ok": True, "to": kwargs.get("to_agent"),
                "message_type": kwargs.get("message_type")}

    _workspace, dispatcher = _setup(
        tmp_path, message_send_fn=send,
        agent_busy_fn=lambda aid: aid == "agent_b")

    busy = execute_front_actions(
        dispatcher,
        [{"type": "message_send", "parameters": {
            "to": "agent_b", "text": "hi"}}],
        agent_id="agent_a",
    )
    forbidden = execute_front_actions(
        dispatcher,
        [{"type": "message_send", "parameters": {
            "to": "agent_c", "message_type": "SUBMIT",
            "text": "提交"}}],
        agent_id="agent_a",
    )

    assert calls == []
    assert "agent_busy" in busy
    assert "follow_up" in busy
    assert "forbidden_message_type" in forbidden


def test_front_artifact_read_rejects_conflicting_paging_aliases(tmp_path):
    def artifact_read(task_id, path, *, start_line=None, max_lines=None):
        raise AssertionError("冲突参数不应该触发真实读取")

    _workspace, dispatcher = _setup(
        tmp_path, artifact_read_fn=artifact_read)
    receipt = execute_front_actions(
        dispatcher,
        [{"type": "artifact_read", "parameters": {
            "task_id": "task_x", "path": "index.html",
            "start_line": 1, "offset": 2}}],
        agent_id="agent_a",
    )

    assert "bad_pagination" in receipt
    assert "不要同时使用 start_line 和 offset" in receipt


def test_front_can_list_and_read_project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "index.html").write_text(
        "<html><head><title>Demo</title></head></html>", encoding="utf-8")

    _workspace, dispatcher = _setup(
        tmp_path, project_root=str(project))
    receipt = execute_front_actions(
        dispatcher,
        [
            {"type": "project_list", "parameters": {}},
            {"type": "project_read", "parameters": {
                "path": "index.html", "start_line": 1, "max_lines": 5}},
        ],
        agent_id="agent_a",
    )

    assert "project_list" in receipt
    assert "project_read" in receipt
    assert "index.html" in receipt
    assert "<title>Demo</title>" in receipt


def test_front_project_read_rejects_conflicting_paging_aliases(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "index.html").write_text("<html></html>", encoding="utf-8")

    _workspace, dispatcher = _setup(
        tmp_path, project_root=str(project))
    receipt = execute_front_actions(
        dispatcher,
        [{"type": "project_read", "parameters": {
            "path": "index.html", "start_line": 1, "offset": 2}}],
        agent_id="agent_a",
    )

    assert "bad_pagination" in receipt


def test_project_actions_are_unavailable_without_workdir(tmp_path):
    from front.parser import FRONT_ACTION_NAMES

    _workspace, dispatcher = _setup(tmp_path)
    assert "project_list" not in dispatcher.action_types
    assert "project_read" not in dispatcher.action_types
    # 动作名集合仍然完整；是否可用由 dispatcher 决定。
    assert "project_list" in FRONT_ACTION_NAMES


def test_front_action_names_match_executor():
    from front.parser import FRONT_ACTION_NAMES

    assert FRONT_ACTION_NAMES == FRONT_ACTION_TYPES


def _discussion_dispatcher(tmp_path, calls):
    workspace = Workspace(tmp_path / "agent_a", "agent_a")
    drafts = TaskDraftStore(
        task_id="front", workspace_of=lambda _aid: workspace)

    def discussion_list(agent_id, limit=20, scope="all"):
        calls.append(("list", agent_id, limit, scope))
        return {"ok": True, "threads": [], "scope": scope}

    def discussion_read(agent_id, thread_id, limit=30):
        calls.append(("read", agent_id, thread_id, limit))
        return {"ok": True, "thread": {"thread_id": thread_id}, "posts": []}

    def discussion_create(agent_id, title):
        calls.append(("create", agent_id, title))
        return {"ok": True, "thread": {
            "thread_id": "life_1", "title": title, "board": "life"}}

    def discussion_post(agent_id, thread_id, content, mentions):
        calls.append(("post", agent_id, thread_id, content, mentions))
        if thread_id == "task_1":
            return {"ok": False, "error": "front_post_life_only"}
        return {"ok": True, "post": {
            "post_id": "post_1", "thread_id": thread_id,
            "content": content, "mentions": mentions}}

    def life_log_list(*, date="", agent_id="all", trigger="all"):
        calls.append(("life_log_list", date, agent_id, trigger))
        return {"ok": True, "agents": [], "totals": {"runs": 0}}

    def life_log_read(*, run_id=""):
        calls.append(("life_log_read", run_id))
        if run_id == "missing":
            return {"ok": False, "error": "生活日志记录不存在"}
        return {"ok": True, "run": {"run_id": run_id}}

    return build_front_dispatcher(
        workspace_of=lambda _aid: workspace, drafts=drafts,
        discussion_list_fn=discussion_list,
        discussion_read_fn=discussion_read,
        discussion_create_fn=discussion_create,
        discussion_post_fn=discussion_post,
        life_log_list_fn=life_log_list,
        life_log_read_fn=life_log_read,
    )


def test_front_can_list_read_create_and_post_life_discussion(tmp_path):
    calls = []
    dispatcher = _discussion_dispatcher(tmp_path, calls)

    receipt = execute_front_actions(
        dispatcher,
        [
            {"type": "discussion_list", "parameters": {
                "scope": "life", "limit": 10}},
            {"type": "discussion_read", "parameters": {
                "thread_id": "life_1", "limit": 20}},
            {"type": "discussion_create", "parameters": {
                "title": "周末去哪儿"}},
            {"type": "discussion_post", "parameters": {
                "thread_id": "life_1", "content": "大家有什么推荐？",
                "mentions": ["agent_b", " agent_b "]}},
        ],
        agent_id="agent_a",
    )

    assert calls[0] == ("list", "agent_a", 10, "life")
    assert calls[1] == ("read", "agent_a", "life_1", 20)
    assert calls[2] == ("create", "agent_a", "周末去哪儿")
    assert calls[3] == (
        "post", "agent_a", "life_1", "大家有什么推荐？", ["agent_b"])
    assert "thread_id" in receipt
    assert "post_1" in receipt
    # discussion_post 回执不重复回显完整正文
    assert "content_chars" in receipt


def test_front_discussion_post_rejects_work_thread_and_bad_params(tmp_path):
    calls = []
    dispatcher = _discussion_dispatcher(tmp_path, calls)

    work = execute_front_actions(
        dispatcher,
        [{"type": "discussion_post", "parameters": {
            "thread_id": "task_1", "content": "试图回复任务讨论"}}],
        agent_id="agent_a",
    )
    assert "front_post_life_only" in work
    assert calls == [("post", "agent_a", "task_1", "试图回复任务讨论", [])]

    missing = execute_front_actions(
        dispatcher,
        [
            {"type": "discussion_read", "parameters": {}},
            {"type": "discussion_post", "parameters": {
                "thread_id": "life_1", "content": "x",
                "mentions": "agent_b"}},
            {"type": "discussion_list", "parameters": {"scope": "bad"}},
        ],
        agent_id="agent_a",
    )
    assert "missing_thread_id" in missing
    assert "bad_mentions" in missing
    assert "bad_scope" in missing


def test_front_can_view_life_log_and_read_detail(tmp_path):
    calls = []
    dispatcher = _discussion_dispatcher(tmp_path, calls)

    receipt = execute_front_actions(
        dispatcher,
        [
            {"type": "life_log_list", "parameters": {
                "date": "2026-12-27", "agent_id": "agent_b",
                "trigger": "discussion"}},
            {"type": "life_log_read", "parameters": {"run_id": "wake_1"}},
            {"type": "life_log_read", "parameters": {"run_id": "missing"}},
        ],
        agent_id="agent_a",
    )

    assert calls == [
        ("life_log_list", "2026-12-27", "agent_b", "discussion"),
        ("life_log_read", "wake_1"),
        ("life_log_read", "missing"),
    ]
    assert '"run_id": "wake_1"' in receipt
    assert "生活日志记录不存在" in receipt
    missing = execute_front_actions(
        dispatcher,
        [{"type": "life_log_read", "parameters": {}}],
        agent_id="agent_a",
    )
    assert "missing_run_id" in missing


def test_front_discussion_and_life_log_actions_need_callbacks(tmp_path):
    workspace = Workspace(tmp_path / "agent_a", "agent_a")
    drafts = TaskDraftStore(
        task_id="front", workspace_of=lambda _aid: workspace)
    dispatcher = build_front_dispatcher(
        workspace_of=lambda _aid: workspace, drafts=drafts)
    assert "discussion_list" not in dispatcher.action_types
    assert "discussion_post" not in dispatcher.action_types
    assert "life_log_list" not in dispatcher.action_types
    assert "life_log_read" not in dispatcher.action_types
