"""Agent 每日生活层唤醒日志：触发归类、时区、动作聚合、详情与入口。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.task_store import TaskStore
from storage.database import create_memory_database
from work.controller import AIEOSController


class _Directory:
    def __init__(self, ids):
        self.entries = [
            SimpleNamespace(agent_id=aid, available=True) for aid in ids
        ]

    def all(self):
        return list(self.entries)


def _controller(tmp_path):
    db = create_memory_database()
    agents = {
        aid: SimpleNamespace(name=name, has_brain=True)
        for aid, name in (
            ("agent_a", "小艾"), ("agent_b", "小博"), ("agent_c", "小希"))
    }
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b", "agent_c"]),
        economy=SimpleNamespace(agent=lambda aid: agents.get(aid), db=db),
        tasks=TaskStore(db),
        communication=None,
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a", pi_work_agents=[],
        task_root=tmp_path / "tasks", alarms_enabled=True,
    )
    # 测试只读写 store；停后台线程避免内存库并发
    if controller._life_wake is not None:
        controller._life_wake.stop()
    controller.alarm_service.stop()
    controller.timezone = "Asia/Shanghai"
    return db, controller


def _seed_run(
    db, controller, *, agent_id, kind, started_at, outcome="replied",
    summary="", detail=None,
):
    store = controller.alarm_service.store
    run_id = store.begin_run(
        wakeup_id=f"alarm_{agent_id}_{started_at}",
        agent_id=agent_id,
        scheduled_for=started_at,
        kind=kind,
    )
    assert run_id
    store.finish_run(
        run_id, outcome=outcome, summary=summary,
        detail=dict(detail or {}))
    with db.transaction() as conn:
        conn.execute(
            "UPDATE agent_wakeup_runs SET started_at = ?, finished_at = ? "
            "WHERE run_id = ?",
            (started_at, started_at, run_id),
        )
    return run_id


def _detail_bundle():
    return {
        "actions": [
            {"type": "discussion_post", "ok": True, "output": {"post": {
                "post_id": "post_1", "thread_id": "life_1", "seq": 2,
                "content": "生活区的新想法"}}},
            {"type": "discussion_create", "ok": True, "output": {"thread": {
                "thread_id": "life_2", "title": "周末聊什么",
                "board": "life"}}},
            {"type": "discussion_wake_set", "ok": True, "output": {
                "thread_id": "life_1", "delay_seconds": 120,
                "alarm_id": "alarm_next"}},
            {"type": "private_write", "ok": True, "output": {
                "path": "notes/a.md"}},
            {"type": "message_send", "ok": True, "to": "agent_c",
             "message_id": "msg_1"},
        ],
        "reads": [{
            "type": "discussion_list", "ok": True,
            "output": {"threads": []},
        }],
        "errors": [],
        "warnings": ["reply_not_sent:multiple_senders"],
        "reply": "",
        "raw_output": '{"actions":[]}',
        "trace": [
            {"seq": 1, "kind": "llm", "content": "{\"actions\":[]}",
             "reasoning": "", "tokens": 42, "cost_ai": 0.01,
             "model": "hy4-flash", "provider": "opencode",
             "parsed": True, "error": ""},
            {"seq": 2, "kind": "read", "type": "discussion_list",
             "ok": True, "output": {"threads": []}, "params": {}},
            {"seq": 3, "kind": "action", "type": "discussion_post",
             "ok": True, "output": {"post": {"seq": 2}},
             "params": {"thread_id": "life_1"}},
        ],
        "llm_calls": 3,
        "tokens": 123,
        "cost_ai": 0.045,
        "model": "hy4-flash",
        "provider": "opencode",
        "task_ids": [],
        "alarm_id": "alarm_life_1",
        "alarm_kind": "life_cycle",
        "context": {"trigger": "life_cycle"},
    }


def test_life_log_groups_by_local_day_agent_and_actions(tmp_path):
    db, controller = _controller(tmp_path)
    try:
        life_run = _seed_run(
            db, controller, agent_id="agent_b", kind="life_cycle",
            started_at="2026-12-26T16:30:00+00:00",
            outcome="replied", summary="生活层做了一些事",
            detail=_detail_bundle())
        _seed_run(
            db, controller, agent_id="agent_b", kind="message",
            started_at="2026-12-26T17:00:00+00:00",
            outcome="no_notify", summary="收到消息，no_op",
            detail={"reply": "", "tokens": 10, "cost_ai": 0.01,
                    "llm_calls": 1})
        _seed_run(
            db, controller, agent_id="agent_b", kind="discussion",
            started_at="2026-12-27T02:00:00+00:00",
            outcome="cancelled", summary="cancelled:discussion_paused",
            detail={"actions": [], "errors": ["cancelled:discussion_paused"],
                    "tokens": 5, "cost_ai": 0.005, "llm_calls": 1,
                    "stop_reason": "cancelled"})
        # 旧 kind='alarm' 记录 → 按 detail.alarm_kind 归到 life_cycle
        _seed_run(
            db, controller, agent_id="agent_c", kind="alarm",
            started_at="2026-12-27T03:00:00+00:00",
            outcome="skipped_busy", summary="agent_working",
            detail={"alarm_kind": "life_cycle"})
        # 时区边界之外（上海 12-28 00:30）不应出现在 12-27
        _seed_run(
            db, controller, agent_id="agent_b", kind="life_cycle",
            started_at="2026-12-27T16:30:00+00:00",
            outcome="replied", summary="次日记录",
            detail={"tokens": 999})

        data = controller.life_log(date="2026-12-27")
        assert data["ok"] is True
        assert data["date"] == "2026-12-27"
        assert data["timezone"] == "Asia/Shanghai"
        assert data["since"] == "2026-12-26T16:00:00+00:00"
        assert data["until"] == "2026-12-27T16:00:00+00:00"
        assert [item["agent_id"] for item in data["agents"]] == [
            "agent_b", "agent_c"]
        totals = data["totals"]
        assert totals["runs"] == 4
        assert totals["posts"] == 1
        assert totals["threads_created"] == 1
        assert totals["messages_sent"] == 1
        assert totals["wake_set"] == 1
        assert totals["private_writes"] == 1
        assert totals["tokens"] == 123 + 10 + 5
        assert abs(totals["cost_ai"] - 0.06) < 1e-9

        agent_b = data["agents"][0]
        assert agent_b["name"] == "小博"
        assert [run["trigger_kind"] for run in agent_b["runs"]] == [
            "life_cycle", "message", "discussion"]
        assert [run["outcome"] for run in agent_b["runs"]] == [
            "replied", "no_notify", "cancelled"]
        # 列表摘要由系统事实生成，不展示模型叙事 summary。
        first = agent_b["runs"][0]
        assert first["run_id"] == life_run
        assert first["action_summary"].startswith("讨论区回帖")
        assert "生活层做了一些事" not in first["action_summary"]
        assert first["trace_steps"] == 3
        assert first["actions"][0]["summary"].startswith("讨论区回帖")
        assert first["actions"][1]["summary"].startswith("在生活区创建主题")
        assert "周末聊什么" in first["actions"][1]["summary"]
        assert first["actions"][2]["summary"] == "设置下次讨论唤醒：+120s"
        assert first["actions"][4]["summary"] == "给 agent_c 发消息"
        assert first["reads"][0]["type"] == "discussion_list"
        assert first["warnings"] == ["reply_not_sent:multiple_senders"]
        assert first["errors"] == []
        assert "raw_output" not in first
        assert agent_b["summary"]["actions"]["discussion_post"] == 1
        assert agent_b["summary"]["triggers"] == {
            "life_cycle": 1, "message": 1, "discussion": 1}

        agent_c = data["agents"][1]
        assert agent_c["runs"][0]["trigger_kind"] == "life_cycle"
        assert agent_c["runs"][0]["outcome"] == "skipped_busy"

        # 过滤：Agent / 触发类别
        only_b = controller.life_log(
            date="2026-12-27", agent_id="agent_b")
        assert [item["agent_id"] for item in only_b["agents"]] == ["agent_b"]
        assert len(only_b["agents"][0]["runs"]) == 3
        only_discussion = controller.life_log(
            date="2026-12-27", trigger="discussion")
        assert only_discussion["totals"]["runs"] == 1
        assert only_discussion["agents"][0]["runs"][0]["outcome"] == "cancelled"
        only_cycle = controller.life_log(
            date="2026-12-27", trigger="life_cycle")
        assert only_cycle["totals"]["runs"] == 2

        # 所选 Agent 当天没有记录：保留空汇总
        empty = controller.life_log(date="2026-12-27", agent_id="agent_a")
        assert len(empty["agents"]) == 1
        assert empty["agents"][0]["summary"]["runs"] == 0
        assert empty["agents"][0]["runs"] == []

        detail = controller.life_log_detail(life_run)
        assert detail["trigger_kind"] == "life_cycle"
        assert detail["activity"]["detail"]["raw_output"] == '{"actions":[]}'
        assert detail["activity"]["detail"]["tokens"] == 123
        assert detail["trace"][0]["kind"] == "llm"
        assert detail["trace"][2]["type"] == "discussion_post"
        assert detail["activity"]["detail"]["trace"] == detail["trace"]

        with pytest.raises(ValueError):
            controller.life_log(date="2026/12/27")
        with pytest.raises(ValueError):
            controller.life_log(date="2026-12-27", trigger="bad")
        with pytest.raises(ValueError):
            controller.life_log(date="2026-12-27", agent_id="agent_x")
        with pytest.raises(ValueError):
            controller.life_log_detail("wake_missing")
    finally:
        controller.close()
        db.close()


def test_life_log_cli_formatter_and_parser():
    from aieos_cli import _build_parser, _format_life_log

    args = _build_parser().parse_args([
        "life-log", "--date", "2026-12-27", "--agent", "agent_b",
        "--trigger", "discussion", "--json",
    ])
    assert args.command == "life-log"
    assert args.date == "2026-12-27"
    assert args.agent == "agent_b"
    assert args.trigger == "discussion"
    assert args.json is True

    text = _format_life_log({
        "date": "2026-12-27", "timezone": "Asia/Shanghai",
        "agent_id": "agent_b", "trigger": "all",
        "totals": {"runs": 1, "posts": 1, "tokens": 20, "cost_ai": 0.01},
        "agents": [{
            "agent_id": "agent_b", "name": "小博",
            "summary": {"runs": 1, "posts": 1, "tokens": 20,
                        "cost_ai": 0.01},
            "runs": [{
                "run_id": "wake_1", "trigger_kind": "life_cycle",
                "outcome": "replied", "started_at":
                    "2026-12-26T16:30:00+00:00",
                "summary": "生活层做了一些事",
                "actions": [{
                    "type": "discussion_post", "ok": True,
                    "summary": "讨论区回帖 #2：生活区的新想法",
                }],
                "reads": [{"type": "discussion_list", "ok": True}],
                "warnings": ["reply_not_sent:multiple_senders"],
            }],
        }],
    })
    assert "AIEOS 生活日志 · 2026-12-27" in text
    assert "小博 (agent_b)" in text
    assert "周期唤醒" in text
    assert "00:30:00" in text
    assert "讨论区回帖 #2" in text
    assert "查看 discussion_list" in text
    assert "提示：reply_not_sent:multiple_senders" in text


def test_life_log_ui_and_forum_entries_are_linked():
    static = Path(__file__).resolve().parent.parent / "ui" / "static"
    index = (static / "index.html").read_text(encoding="utf-8")
    forum = (static / "forum.html").read_text(encoding="utf-8")
    forum_js = (static / "forum.js").read_text(encoding="utf-8")
    log_html = (static / "life-log.html").read_text(encoding="utf-8")
    log_js = (static / "life-log.js").read_text(encoding="utf-8")

    assert "/static/life-log.html" in index
    assert "/static/forum.html" in index
    assert "生活区" in forum and "工作区" in forum
    assert "api/forum?board=" in forum_js
    assert "life-log-date" in log_html
    assert "life-log-agent" in log_html
    assert "life-log-trigger" in log_html
    assert "/api/life-log" in log_js
    assert "/api/life-log/run/" in log_js
    assert "interrupted" in log_js and "已中断" in log_js
    assert "life-log-warning" in log_js
    # 运行日志查看器：点击条目打开日志面板，而不是把模型叙事当摘要。
    assert "life-log-viewer" in log_html
    assert "data-log-tab=\"thinking\"" in log_html
    assert "思考输出" in log_html
    assert "原始日志" in log_html
    assert "action_summary" in log_js
    assert "normalizeTrace" in log_js
    assert "reasoning" in log_js
    assert "renderRaw" in log_js
    assert "copyText" in log_js

    # 回归：生活日志列表必须作为独立的纵向滚动容器，而不是把内容撑出
    # 视口后被 body overflow:hidden 裁掉，且 overscroll-behavior:contain
    # 不能阻止滚动（列表自身可滚动）。
    css = (static / "style.css").read_text(encoding="utf-8")
    assert ".life-log-layout {" in css
    assert ".life-log-warning" in css
    assert ".life-log-panel > .messages {" in css
    assert ".life-log-viewer {" in css
    assert ".life-log-viewer-body {" in css
    layout_block = css.split(".life-log-layout {", 1)[1].split("}", 1)[0]
    assert "flex: 1 1 auto" in layout_block
    assert "min-height: 0" in layout_block
    assert "display: flex" in layout_block
    assert "flex-direction: column" in layout_block
    panel_block = css.split(".life-log-panel {", 1)[1].split("}", 1)[0]
    assert "display: flex" in panel_block
    assert "flex-direction: column" in panel_block
    messages_block = css.split(".life-log-panel > .messages {", 1)[1].split("}", 1)[0]
    assert "flex: 1 1 auto" in messages_block
    assert "min-height: 0" in messages_block
    assert "overflow-y: auto" in messages_block

    # 回归：讨论区主题行是 <button>，必须显式暗色背景与正文色，
    # 否则会落回浏览器默认浅色背景 + 浅色字。
    row_block = css.split(".forum-thread-row {", 1)[1].split("}", 1)[0]
    assert "background: var(--panel-2)" in row_block
    assert "color: var(--text)" in row_block
    post_block = css.split(".forum-post {", 1)[1].split("}", 1)[0]
    assert "color: var(--text)" in post_block
    assert ".forum-post-body { white-space: pre-wrap; color: var(--text); }" in css

    # 回归：生活日志按 started_at 倒序显示，最新在最上面。
    assert "function sortRunsNewestFirst(runs)" in log_js
    assert "sortRunsNewestFirst(agent.runs)" in log_js
    assert "bTime - aTime" in log_js

    # 讨论区两栏布局：左侧主题列表、右侧详情；新帖增量追加不打断查看。
    assert "forum-layout" in forum and "forum-body" in forum
    assert "forum-detail-head" in forum
    assert 'class="panel forum-list-panel"' in forum
    assert 'class="panel forum-detail-panel"' in forum
    body_block = css.split(".forum-body {", 1)[1].split("}", 1)[0]
    assert "display: flex" in body_block
    assert "overflow: hidden" in body_block
    assert ".forum-list-scroll {" in css
    assert ".forum-detail {" in css
    detail_block = css.split(".forum-detail {", 1)[1].split("}", 1)[0]
    assert "overflow-y: auto" in detail_block
    assert ".forum-body { flex-direction: column; }" in css
    assert "lastSeq" in forum_js
    assert "scrollTop" in forum_js
    assert "fresh.forEach" in forum_js
    assert "document.hidden" in forum_js

    # 讨论区帖子安全渲染：Markdown + 白名单颜色/动效，禁用原始 HTML/CSS/JS。
    assert "/static/markdown.js" in forum
    assert forum.index("/static/markdown.js") < forum.index("/static/forum.js")
    assert "AIEOSMarkdown.render" in forum_js
    assert "forum-post-body md" in forum_js
    assert ".forum-post-body.md" in css
    assert ".fx-color-cyan" in css
    assert ".fx-rainbow" in css
    assert "@keyframes fx-glow" in css
    assert "@media (prefers-reduced-motion: reduce)" in css


def test_front_can_view_life_log_and_read_detail_via_actions(tmp_path):
    db, controller = _controller(tmp_path)
    try:
        life_run = _seed_run(
            db, controller, agent_id="agent_b", kind="life_cycle",
            started_at="2026-12-26T16:30:00+00:00",
            outcome="replied", summary="生活层做了一些事",
            detail=_detail_bundle())
        _seed_run(
            db, controller, agent_id="agent_b", kind="message",
            started_at="2026-12-26T17:00:00+00:00",
            outcome="no_notify", summary="收到消息",
            detail={"reply": "", "tokens": 10, "cost_ai": 0.01,
                    "llm_calls": 1})

        agent = controller.rt.economy.agent("agent_a")
        prompts = []

        def think(prompt, **kwargs):
            prompts.append(prompt)
            if len(prompts) == 1:
                return json.dumps({"actions": [{
                    "type": "life_log_list",
                    "parameters": {
                        "date": "2026-12-27",
                        "agent_id": "agent_b",
                    }}]})
            return json.dumps({
                "intent": "direct_reply", "reply": "已查看生活日志"})

        agent.think = think
        front = controller._front_runtime()
        assert front is not None
        assert {"life_log_list", "life_log_read"} <= set(front.action_types)
        turn = front.decide_turn("看看小博今天的生活日志")
        assert turn.decisions[0].intent == "direct_reply"
        assert "run_id" in prompts[1]
        assert "收到消息" in prompts[1]
        assert life_run in prompts[1]

        listed = controller._front_life_log_list(
            date="2026-12-27", agent_id="agent_b")
        assert listed["ok"] is True
        agent_item = listed["agents"][0]
        assert agent_item["agent_id"] == "agent_b"
        assert agent_item["runs_total"] == 2
        # 最新在前，且列表只带摘要字段，不塞原始 detail
        assert [run["outcome"] for run in agent_item["runs"]] == [
            "no_notify", "replied"]
        assert "raw_output" not in agent_item["runs"][1]
        assert "actions" not in agent_item["runs"][1]

        detail = controller._front_life_log_read(life_run)
        assert detail["ok"] is True
        assert detail["run"]["run_id"] == life_run
        assert detail["run"]["actions"][0]["type"] == "discussion_post"
        assert detail["trace_total"] == 3
        assert detail["trace"][0]["kind"] == "llm"
        assert detail["trace"][0]["content"] == '{"actions":[]}'
        assert "output" not in detail["trace"][1]

        bad_date = controller._front_life_log_list(date="2026/12/27")
        assert bad_date["ok"] is False
        missing = controller._front_life_log_read("wake_missing")
        assert missing["ok"] is False
    finally:
        controller.close()
        db.close()
