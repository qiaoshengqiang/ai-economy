"""Front 提问窗口 + handoff 任务摘要。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from core.task_store import TaskStore
from front import (
    FrontBrief, FrontDecision, FrontIntent, parse_front_decision,
)
from storage.database import create_memory_database
from work.controller import AIEOSController, JobStatus, WorkJob


class _Directory:
    def __init__(self, ids):
        self.entries = [
            SimpleNamespace(agent_id=aid, available=True) for aid in ids
        ]

    def all(self):
        return list(self.entries)


class _Executor:
    def __init__(self):
        self.jobs = []

    def submit(self, fn, job):
        self.jobs.append((fn, job))

    def shutdown(self, *args, **kwargs):
        return None


def _controller(tmp_path):
    db = create_memory_database()
    store = TaskStore(db)
    runtime = SimpleNamespace(
        directory=_Directory(["agent_a", "agent_b"]),
        economy=SimpleNamespace(
            agent=lambda aid: SimpleNamespace(has_brain=True, brain=None)),
        tasks=store,
    )
    controller = AIEOSController(
        runtime,
        front_agent="agent_a",
        task_root=tmp_path / "tasks",
        settings_path=tmp_path / "ui_settings.json",
    )
    executor = _Executor()
    controller._executor = executor
    controller._test_db = db
    return controller, executor


def test_clarify_parses_options_and_allows_free_text():
    decision, error = parse_front_decision(json.dumps({
        "intent": "clarify",
        "question": "这个项目需要支持移动端吗？",
        "options": ["桌面优先", "移动端优先", "桌面优先", ""],
        "allow_free_text": False,
        "reason": "影响布局方案",
    }, ensure_ascii=False))
    assert error == ""
    assert decision.intent == FrontIntent.CLARIFY
    assert decision.options == ["桌面优先", "移动端优先"]
    assert decision.allow_free_text is False
    assert decision.to_dict()["options"] == ["桌面优先", "移动端优先"]

    fallback, _ = parse_front_decision(json.dumps({
        "intent": "clarify", "question": "随便说说？",
    }))
    assert fallback.options == []
    assert fallback.allow_free_text is True


def test_front_clarify_question_can_be_answered_and_continues(tmp_path):
    controller, executor = _controller(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    job = WorkJob(
        job_id="job_question",
        human_text="帮我做一个页面",
        workdir=str(project),
    )
    decision = FrontDecision(
        intent=FrontIntent.CLARIFY,
        question="这个页面需要支持移动端吗？",
        options=["桌面优先", "移动端优先"],
        allow_free_text=True,
        reply="",
    )
    try:
        controller._jobs[job.job_id] = job
        controller._apply_control_decision(job, decision)
        assert job.status == JobStatus.CLARIFY
        questions = controller.state()["front_questions"]
        assert len(questions) == 1
        q = questions[0]
        assert q["question"] == "这个页面需要支持移动端吗？"
        assert q["options"] == ["桌面优先", "移动端优先"]

        snapshot = controller.event_snapshot()
        front_pending = [
            item for item in snapshot["pending_questions"]
            if item.get("question_id") == q["question_id"]
        ]
        assert front_pending and front_pending[0]["source"] == "front"

        answer_job_id = controller.answer_front_question(
            q["question_id"], "再加一个小屏适配",
            option_id="移动端优先")
        assert answer_job_id
        assert controller.state()["front_questions"] == []
        assert len(executor.jobs) == 1
        answer_job = executor.jobs[0][1]
        assert answer_job.workdir == str(project)
        assert answer_job.answer_context["question"] == (
            "这个页面需要支持移动端吗？")
        assert answer_job.answer_context["answer"] == (
            "移动端优先\n再加一个小屏适配")

        # 同一问题不能重复回答
        try:
            controller.answer_front_question(q["question_id"], "重复")
        except ValueError as exc:
            assert "不存在或已回答" in str(exc)
        else:
            raise AssertionError("重复回答应被拒绝")
    finally:
        controller.close()


def test_front_question_option_only_rejects_missing_choice(tmp_path):
    controller, _executor = _controller(tmp_path)
    job = WorkJob(job_id="job_option", human_text="选一个")
    decision = FrontDecision(
        intent=FrontIntent.CLARIFY,
        question="选哪个？",
        options=["A", "B"],
        allow_free_text=False,
    )
    try:
        controller._apply_control_decision(job, decision)
        q = controller.state()["front_questions"][0]
        try:
            controller.answer_front_question(q["question_id"], "自由文本")
        except ValueError as exc:
            assert "从选项中选择" in str(exc)
        else:
            raise AssertionError("必须选择选项")
        # 失败后问题仍然存在，可选答案继续回答
        assert len(controller.state()["front_questions"]) == 1
        controller.answer_front_question(
            q["question_id"], "", option_id="A")
        assert controller.state()["front_questions"] == []
    finally:
        controller.close()


def test_handoff_summary_is_stored_and_exposed_on_task_card(tmp_path):
    decision, error = parse_front_decision(json.dumps({
        "intent": "handoff",
        "summary": "做一个贪吃蛇网页游戏",
        "task_text": "在 index.html 中实现一个贪吃蛇网页游戏，包含计分和重开。",
        "preferred_agent": "agent_b",
        "budget": 10,
        "reply": "已安排。",
    }, ensure_ascii=False), human_text="做个贪吃蛇")
    assert error == ""
    assert decision.brief.summary == "做一个贪吃蛇网页游戏"

    controller, _executor = _controller(tmp_path)
    project = tmp_path / "snake"
    project.mkdir()
    job = WorkJob(job_id="job_handoff", human_text="做个贪吃蛇",
                  workdir=str(project))
    try:
        created = controller._create_solo_task(job, "agent_b", decision)
        assert created["ok"] is True, created
        task = controller.rt.tasks.get(created["task_id"])
        assert task.acceptance["summary"] == "做一个贪吃蛇网页游戏"
        assert task.acceptance["brief"]["summary"] == "做一个贪吃蛇网页游戏"
        cards = controller._task_cards()
        card = next(item for item in cards
                    if item["task_id"] == created["task_id"])
        assert card["summary"] == "做一个贪吃蛇网页游戏"
        # 卡片 description 仍是完整 task_text
        assert "计分和重开" in card["description"]
    finally:
        controller.close()


def test_front_prompt_mentions_summary_and_allows_reply_questions():
    from front.runtime import FrontAgentRuntime

    prompts = []
    runtime = FrontAgentRuntime(
        "front", lambda prompt: prompts.append(prompt) or json.dumps(
            {"intent": "direct_reply", "reply": "好"}, ensure_ascii=False))
    runtime.decide("帮我做个任务")
    assert '"summary"' in prompts[0]
    assert "reply 中直接用自然语言向人类提问" in prompts[0]
    assert "不被禁止" in prompts[0]
    assert "allow_free_text" in prompts[0]
