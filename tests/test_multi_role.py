"""专家角色多角色分配：任务级（Front→Worker）与讨论成员级（Owner→成员）。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from front import FrontDecision, FrontIntent
from front.parser import parse_front_decision
from services.role_library import RoleLibrary
from work.worker_roles import (
    MAX_ROLES_PER_ASSIGNMENT, ROLES, WorkerRoleStore, normalize_role_ids,
    render_discussion_roles_prompt, render_roles_prompt,
)


def test_new_roles_have_responsibilities_boundaries_and_references():
    for role_id in (
        "domain_expert", "systems_architect", "data_analyst",
        "simulation_engineer", "security_engineer",
    ):
        role = ROLES[role_id]
        assert role.name and role.description
        for keyword in ("工作职责", "核心能力", "能力边界", "参考资料方向"):
            assert keyword in role.system_prompt, (role_id, keyword)
        assert not hasattr(role, "phase_requirements")
        assert not hasattr(role, "summary_sections")

    root = Path(__file__).resolve().parent.parent
    store = WorkerRoleStore(root / "config" / "worker_roles.yaml")
    configured = store.all()
    for role_id in (
        "generalist", "frontend_engineer", "game_developer",
        "backend_engineer", "researcher", "writer", "qa_verifier",
        "teacher", "domain_expert", "systems_architect", "data_analyst",
        "simulation_engineer", "security_engineer",
    ):
        assert role_id in configured, role_id
    assert configured["domain_expert"].builtin is True
    for role in configured.values():
        assert not hasattr(role, "phase_requirements")
        assert not hasattr(role, "summary_sections")
    for item in store.to_dict()["roles"]:
        assert "phase_requirements" not in item
        assert "summary_sections" not in item

    lib = RoleLibrary()
    for role_id in (
        "domain_expert", "systems_architect", "data_analyst",
        "simulation_engineer", "security_engineer",
    ):
        listed = lib.list_docs(role_id)
        assert listed["ok"] is True
        paths = [item["path"] for item in listed["docs"]]
        assert "index.md" in paths
        assert "references.md" in paths
        assert len(paths) >= 3


def test_worker_role_store_resolves_multiple_roles(tmp_path):
    store = WorkerRoleStore(tmp_path / "worker_roles.yaml")
    roles, missing = store.resolve_many(
        ["game_developer", "simulation_engineer"])
    assert missing == []
    assert [role.role_id for role in roles] == [
        "game_developer", "simulation_engineer"]
    roles, missing = store.resolve_many(
        ["game_developer", "no_such_role"])
    assert [role.role_id for role in roles] == ["game_developer"]
    assert missing == ["no_such_role"]
    assert normalize_role_ids(
        ["a", "b", "a", "", "c"]) == ["a", "b", "c"]
    assert MAX_ROLES_PER_ASSIGNMENT == 3


def test_render_roles_prompt_keeps_single_output_and_marks_primary():
    single = render_roles_prompt([ROLES["game_developer"]])
    assert single.startswith("========== Worker 角色 ==========")
    assert "多角色" not in single

    multi = render_roles_prompt([
        ROLES["game_developer"], ROLES["simulation_engineer"]])
    assert "多角色" in multi
    assert "primary_role_id: game_developer" in multi
    assert "role_ids: game_developer, simulation_engineer" in multi
    assert "主角色 · 游戏开发者" in multi
    assert "协作角色 · 仿真工程师" in multi
    assert "不要重复完成同一项工作" in multi
    assert "角色额外总结项" not in multi
    assert "本阶段的专业要求" not in multi
    assert "prototype 阶段" not in multi


def test_parse_front_decision_roles_list_and_legacy_role():
    payload = {
        "intent": "handoff",
        "task_text": "做一个生态模拟",
        "roles": ["game_developer", "simulation_engineer", "game_developer"],
    }
    decision, error = parse_front_decision(json.dumps(payload))
    assert error == ""
    assert decision.role == "game_developer"
    assert decision.roles == ["game_developer", "simulation_engineer"]
    assert decision.to_dict()["role"] == "game_developer"
    assert decision.to_dict()["roles"] == [
        "game_developer", "simulation_engineer"]

    legacy, error = parse_front_decision(json.dumps({
        "intent": "handoff", "task_text": "画个页面",
        "role": "frontend_engineer"}))
    assert error == ""
    assert legacy.role == "frontend_engineer"
    assert legacy.roles == ["frontend_engineer"]


def test_controller_resolves_and_persists_multiple_task_roles(tmp_path, monkeypatch):
    import work.controller as controller_module
    from core.task_store import TaskStore
    from storage.database import create_memory_database
    from work.controller import AIEOSController, WorkJob

    db = create_memory_database()
    store = TaskStore(db)
    workdir = tmp_path / "work"
    workdir.mkdir()

    class _Runner:
        captured = {}

        def __init__(self, *_args, **kwargs):
            type(self).captured.update(kwargs)
            self.role_prompt = kwargs.get("role_prompt", "")

        def run(self):
            return SimpleNamespace(
                ok=True, tokens=1, turns=1, status="COMPLETED",
                summary="done", error="")

    class _Directory:
        def all(self):
            return [
                SimpleNamespace(agent_id="agent_a", available=True),
                SimpleNamespace(agent_id="agent_b", available=True),
            ]

    monkeypatch.setattr(controller_module, "BuiltinWorkRuntime", _Runner)

    task = SimpleNamespace(
        task_id="task_multi", status="IN_PROGRESS", mode="SOLO",
        is_open=True, creator="agent_b", contractor="agent_b",
        participants=["agent_b"], workspace_id="WS", iteration=1,
        description="d",
        acceptance={
            "role": "game_developer",
            "roles": ["game_developer", "simulation_engineer"],
            "work_profile": "standard",
        })
    runtime = SimpleNamespace(
        directory=_Directory(),
        economy=SimpleNamespace(
            agent=lambda _aid: SimpleNamespace(has_brain=True, brain=None)),
        tasks=store,
        resolved_config=None,
    )
    # 直接保存 task 到 TaskStore 以便 _resume_or_rework 使用 get
    from core.task import Task, TaskMode
    real_task = Task.create(
        task_id="task_multi",
        creator="agent_b",
        description="d",
        participants=["agent_b"],
        acceptance=dict(task.acceptance),
        mode=TaskMode.SOLO,
    )
    real_task.claim_producer("agent_b")
    store.save(real_task)
    runtime.tasks = store

    controller = AIEOSController(
        runtime, front_agent="agent_a",
        worker_roles_path=tmp_path / "worker_roles.yaml")
    job = WorkJob(job_id="job_multi", human_text="继续")

    class _Front:
        def result_from_work(self, _result):
            return SimpleNamespace(summary="done", status="COMPLETED")

        def format_result(self, _result):
            return "result"

    decision = FrontDecision(
        intent=FrontIntent.FOLLOW_UP,
        task_id="task_multi",
        roles=["game_developer", "simulation_engineer"],
        reply="继续。",
    )
    try:
        controller._resume_or_rework(job, decision, _Front())
        detail = controller.task_detail("task_multi")
        saved = store.get("task_multi")
    finally:
        controller.close()
        db.close()

    assert saved.acceptance["role"] == "game_developer"
    assert saved.acceptance["roles"] == [
        "game_developer", "simulation_engineer"]
    assert detail["task"]["role"] == "game_developer"
    assert detail["task"]["roles"] == [
        "game_developer", "simulation_engineer"]
    assert "Worker 角色（多角色）" in _Runner.captured["role_prompt"]
    assert _Runner.captured["role_ids"] == [
        "game_developer", "simulation_engineer"]


def test_controller_rejects_too_many_or_unknown_roles(tmp_path):
    from work.controller import AIEOSController

    runtime = SimpleNamespace(
        directory=SimpleNamespace(all=lambda: [
            SimpleNamespace(agent_id="agent_a", available=True),
        ]),
        economy=SimpleNamespace(
            agent=lambda _aid: SimpleNamespace(has_brain=True, brain=None)),
    )
    controller = AIEOSController(
        runtime, front_agent="agent_a",
        worker_roles_path=tmp_path / "worker_roles.yaml")
    try:
        roles, error = controller._resolve_assignment_roles(
            ["game_developer", "simulation_engineer", "data_analyst",
             "security_engineer"])
        assert roles == []
        assert "最多" in error
        roles, error = controller._resolve_assignment_roles(
            ["game_developer", "no_such_role"])
        assert roles == []
        assert "no_such_role" in error
    finally:
        controller.close()


def test_native_role_help_supports_multiple_roles(tmp_path):
    from work.native_tools import NativeToolbox
    from work.work_environment import WorkEnvironment

    (tmp_path / "work").mkdir()
    env = WorkEnvironment(tmp_path / "work")
    toolbox = NativeToolbox(
        env, agent_id="agent_b", task_id="task_x",
        role_ids=["game_developer", "simulation_engineer"],
        role_library=RoleLibrary(),
    )
    names = {item["function"]["name"] for item in toolbox.schemas()}
    assert "role_help" in names

    listed = toolbox.execute("role_help", {})
    assert listed["ok"] is True
    assert listed["role_ids"] == ["game_developer", "simulation_engineer"]
    assert {item["role_id"] for item in listed["roles"]} == {
        "game_developer", "simulation_engineer"}

    doc = toolbox.execute("role_help", {"doc": "simulation-and-ai.md"})
    assert doc["ok"] is True
    assert doc["role_id"] == "game_developer" or "role_id" in doc

    explicit = toolbox.execute("role_help", {
        "role_id": "simulation_engineer", "doc": "modeling.md"})
    assert explicit["ok"] is True
    assert "仿真" in explicit["content"] or "模拟" in explicit["content"]

    denied = toolbox.execute("role_help", {
        "role_id": "security_engineer", "doc": "index.md"})
    assert denied["ok"] is False
    assert denied["code"] == "role_not_assigned"

    found = toolbox.execute("role_help", {"query": "测试"})
    assert found["ok"] is True
    assert found["count"] >= 1
    assert all(item.get("role_id") in {
        "game_developer", "simulation_engineer"} for item in found["matches"])


def test_pi_snapshots_multiple_role_libraries(tmp_path):
    from work.pi_runtime import PiWorkRuntime

    runtime = PiWorkRuntime.__new__(PiWorkRuntime)
    runtime.role_id = "game_developer"
    runtime.role_ids = ["game_developer", "simulation_engineer"]
    runtime.role_library = RoleLibrary()
    runtime.task_directory = SimpleNamespace(
        aieos=tmp_path / "tasks" / "task_x" / ".aieos")
    runtime._role_library_dir = None
    runtime._role_library_dirs = {}

    runtime._prepare_role_library()
    root = runtime.task_directory.aieos / "role-library"
    assert (root / "game_developer" / "index.md").is_file()
    assert (root / "simulation_engineer" / "index.md").is_file()
    section = runtime._role_library_section()
    assert "role_ids: game_developer, simulation_engineer" in section
    assert str(root / "game_developer" / "index.md") in section
    assert str(root / "simulation_engineer" / "index.md") in section


def test_discussion_service_and_outbox_multi_role_invites(tmp_path):
    from storage.database import create_memory_database
    from work.discussion_service import DiscussionService
    from work.discussion_turn import PiDiscussionOutbox

    db = create_memory_database()
    service = DiscussionService(db)
    thread = service.ensure_task_thread("task_1", "agent_b", "讨论")
    tid = thread["thread_id"]
    member = service.add_member(
        tid, "agent_c", actor="agent_b",
        role_ids=["frontend_engineer", "qa_verifier"])
    assert member["role_id"] == "frontend_engineer"
    assert member["role_ids"] == ["frontend_engineer", "qa_verifier"]
    legacy = service.add_member(
        tid, "agent_e", actor="agent_b", role_id="writer")
    assert legacy["role_ids"] == ["writer"]

    # 旧记录只有 role_id：读取时自动按单角色兼容
    with db.transaction() as conn:
        conn.execute(
            "UPDATE discussion_members SET role_ids_json = '[]' "
            "WHERE thread_id = ? AND agent_id = ?", (tid, "agent_e"))
    old = service.get_member(tid, "agent_e")
    assert old["role_ids"] == ["writer"]

    outbox = PiDiscussionOutbox(tmp_path / ".aieos")
    outbox.pending.mkdir(parents=True)
    (outbox.pending / "01-invite.json").write_text(json.dumps({
        "action": "invite", "agent_id": "agent_d",
        "roles": ["game_developer", "simulation_engineer"],
    }), encoding="utf-8")
    (outbox.pending / "02-bad.json").write_text(json.dumps({
        "action": "invite", "agent_id": "agent_e",
        "roles": ["game_developer", "no_such_role"],
    }), encoding="utf-8")
    outcome = outbox.drain(
        service, thread_id=tid, actor="agent_b",
        valid_agents=["agent_c", "agent_d", "agent_e"],
        valid_roles=["game_developer", "simulation_engineer",
                     "frontend_engineer", "qa_verifier"],
    )
    assert any(item.get("agent_id") == "agent_d" and item.get("ok")
               for item in outcome["results"])
    assert service.get_member(tid, "agent_d")["role_ids"] == [
        "game_developer", "simulation_engineer"]
    assert any(item.get("error") == "role_unavailable"
               for item in outcome["warnings"])
    assert service.get_member(tid, "agent_e")["role_ids"] == ["writer"]
    db.close()


def test_discussion_context_injects_multiple_member_roles(tmp_path):
    from core.task_store import TaskStore
    from storage.database import create_memory_database
    from work.controller import AIEOSController
    from core.task import Task, TaskMode

    db = create_memory_database()
    store = TaskStore(db)
    task = Task.create(
        task_id="task_d", creator="agent_b", description="讨论任务",
        participants=["agent_b"], acceptance={"role": "generalist"},
        mode=TaskMode.SOLO)
    store.save(task)
    runtime = SimpleNamespace(
        directory=SimpleNamespace(all=lambda: [
            SimpleNamespace(agent_id="agent_a", available=True),
            SimpleNamespace(agent_id="agent_b", available=True),
            SimpleNamespace(agent_id="agent_c", available=True),
        ]),
        economy=SimpleNamespace(
            db=db,
            agent=lambda _aid: SimpleNamespace(has_brain=True, brain=None)),
        tasks=store,
    )
    controller = AIEOSController(runtime, front_agent="agent_a")
    try:
        service = controller.discussion_service
        assert service is not None
        thread = service.ensure_task_thread("task_d", "agent_b", "讨论")
        service.add_member(
            thread["thread_id"], "agent_c", actor="agent_b",
            role_ids=["game_developer", "simulation_engineer"])
        service.post(thread["thread_id"], "agent_b", "@agent_c 请看",
                     mentions=["agent_c"])
        context = controller._discussion_context_for_agent("agent_c")
    finally:
        controller.close()
        db.close()
    text = context["text"]
    assert "讨论角色（多角色）" in text
    assert "primary_role_id: game_developer" in text
    assert "simulation_engineer" in text
