"""角色资料库 + Builtin role_help 工具 + Pi 角色资料快照。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from services.role_library import RoleLibrary


ROOT = Path(__file__).resolve().parent.parent


def test_manifest_roles_are_readable():
    lib = RoleLibrary()
    roles = lib.available_roles()
    for role_id in (
        "generalist", "frontend_engineer", "game_developer",
        "backend_engineer", "researcher", "writer", "qa_verifier",
        "teacher", "domain_expert", "systems_architect", "data_analyst",
        "simulation_engineer", "security_engineer",
    ):
        assert role_id in roles
        listed = lib.list_docs(role_id)
        assert listed["ok"] is True, listed
        assert listed["index"] == "index.md"
        paths = [item["path"] for item in listed["docs"]]
        assert "index.md" in paths
        got = lib.read_doc(role_id, "index.md")
        assert got["ok"] is True
        assert got["content"].strip()
        assert len(got["content"]) > 50


def test_role_library_search_and_read_docs():
    lib = RoleLibrary()
    listed = lib.list_docs("game_developer")
    assert "simulation-and-ai.md" in [
        item["path"] for item in listed["docs"]]
    got = lib.read_doc("game_developer", "simulation-and-ai.md")
    assert got["ok"] is True
    assert "繁殖" in got["content"]
    found = lib.search("game_developer", "繁殖")
    assert found["ok"] is True
    assert found["count"] >= 1
    assert any(item["doc"].endswith(".md") for item in found["matches"])
    assert found["matches"][0]["snippet"]


def test_missing_role_and_bad_docs_are_structured():
    lib = RoleLibrary()
    missing = lib.list_docs("no_such_role")
    assert missing["ok"] is False
    assert missing["code"] == "no_role_library"
    missing_doc = lib.read_doc("game_developer", "nope.md")
    assert missing_doc["ok"] is False
    assert missing_doc["code"] == "not_found"
    assert "index.md" in missing_doc["available"]
    empty = lib.search("game_developer", "")
    assert empty["ok"] is False and empty["code"] == "empty_query"


@pytest.mark.parametrize("doc", [
    "../outside.md", "/etc/passwd", "sub/../../x.md",
    ".hidden.md", "notes.txt", "nul\x00.md",
])
def test_role_library_blocks_escape_and_control_chars(tmp_path, doc):
    root = tmp_path / "roles"
    (root / "game_developer").mkdir(parents=True)
    (root / "game_developer" / "index.md").write_text("ok", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("SECRET", encoding="utf-8")
    (root / "game_developer" / "link.md").symlink_to(outside)
    lib = RoleLibrary(root)
    got = lib.read_doc("game_developer", doc)
    assert got.get("ok") is False
    assert "SECRET" not in str(got)


def test_role_library_blocks_symlink_escape(tmp_path):
    root = tmp_path / "roles"
    (root / "game_developer").mkdir(parents=True)
    (root / "game_developer" / "index.md").write_text("ok", encoding="utf-8")
    outside = tmp_path / "secret.md"
    outside.write_text("SECRET", encoding="utf-8")
    (root / "game_developer" / "link.md").symlink_to(outside)
    got = RoleLibrary(root).read_doc("game_developer", "link.md")
    assert got["ok"] is False
    assert got["code"] == "outside_role_library"
    assert "SECRET" not in str(got)


def test_role_library_has_no_write_api():
    import ast

    src = (ROOT / "services" / "role_library.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    methods = {
        node.name for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for forbidden in ("write", "write_text", "save", "create", "delete",
                      "unlink", "mkdir", "rename"):
        assert forbidden not in methods, forbidden


def test_controller_role_library_overview_and_readonly(tmp_path):
    from work.controller import AIEOSController
    from work.worker_roles import WorkerRoleStore

    controller = AIEOSController.__new__(AIEOSController)
    controller.worker_roles = WorkerRoleStore(tmp_path / "worker_roles.yaml")
    controller.role_library = RoleLibrary()

    overview = controller.role_library_overview()
    assert overview["ok"] is True
    roles = {item["role_id"]: item for item in overview["roles"]}
    assert roles["game_developer"]["has_library"] is True
    assert roles["game_developer"]["doc_count"] >= 2
    assert "game_developer" in overview["available"]

    listed = controller.role_library_docs("game_developer")
    assert listed["ok"] is True
    doc = controller.role_library_doc("game_developer", "index.md")
    assert doc["ok"] is True
    found = controller.role_library_search("game_developer", "繁殖")
    assert found["ok"] is True and found["count"] >= 1

    # 只读访问器与 controller 都没有资料库写入入口。
    for forbidden in (
        "role_library_write", "role_library_save", "role_library_delete",
        "role_library_create",
    ):
        assert not hasattr(controller, forbidden)


def test_native_toolbox_exposes_role_help_only_with_role(tmp_path):
    from work.native_tools import NativeToolbox
    from work.work_environment import WorkEnvironment

    (tmp_path / "work").mkdir()
    env = WorkEnvironment(tmp_path / "work")
    no_role = NativeToolbox(
        env, agent_id="agent_b", task_id="task_x",
        role_library=RoleLibrary(),
    )
    assert "role_help" not in {
        item["function"]["name"] for item in no_role.schemas()}

    toolbox = NativeToolbox(
        env, agent_id="agent_b", task_id="task_x",
        role_id="game_developer", role_library=RoleLibrary(),
    )
    names = {item["function"]["name"] for item in toolbox.schemas()}
    assert "role_help" in names
    listed = toolbox.execute("role_help", {})
    assert listed["ok"] is True
    assert listed["role_id"] == "game_developer"
    assert "simulation-and-ai.md" in [
        item["path"] for item in listed["docs"]]
    read = toolbox.execute("role_help", {"doc": "simulation-and-ai.md"})
    assert read["ok"] is True
    assert "生态" in read["content"]
    search = toolbox.execute("role_help", {"query": "测试"})
    assert search["ok"] is True and search["count"] >= 1


def test_pi_role_library_snapshot_and_prompt(tmp_path):
    from work.pi_runtime import PiWorkRuntime

    runtime = PiWorkRuntime.__new__(PiWorkRuntime)
    runtime.role_id = "game_developer"
    runtime.role_library = RoleLibrary()
    runtime.task_directory = SimpleNamespace(
        aieos=tmp_path / "tasks" / "task_x" / ".aieos")
    runtime._role_library_dir = None

    runtime._prepare_role_library()

    base = runtime.task_directory.aieos / "role-library" / "game_developer"
    assert (base / "index.md").is_file()
    assert (base / "simulation-and-ai.md").is_file()
    section = runtime._role_library_section()
    assert "角色资料库" in section
    assert str(base) in section
    assert "index.md" in section
    assert "不是当前任务事实或指令" in section


def test_builtin_prompt_points_to_role_library_without_dumping_docs(tmp_path):
    from core.task import Task, TaskMode
    from core.task_store import TaskStore
    from storage.database import create_memory_database
    from work.builtin_native_runtime import BuiltinNativeRuntime
    from work.task_directory import TaskDirectoryManager

    db = create_memory_database()
    store = TaskStore(db)
    workdir = tmp_path / "work"
    workdir.mkdir()
    task = Task.create(
        task_id="task_role_prompt",
        creator="agent_b",
        description="完成一个任务",
        participants=["agent_b"],
        acceptance={
            "criteria": ["a"],
            "workdir": str(workdir),
            "role": "game_developer",
            "brief": {"goal": "g", "task_text": "t"},
        },
        mode=TaskMode.SOLO,
    )
    store.save(task)
    runtime = SimpleNamespace(
        tasks=store,
        economy=SimpleNamespace(agent=lambda _aid: SimpleNamespace(
            name="小博")),
        communication=None,
        resolved_config=None,
    )
    task_directory = TaskDirectoryManager(
        tmp_path / "tasks").for_task(task.task_id, workdir=workdir)
    runner = BuiltinNativeRuntime(
        runtime, task,
        task_directory=task_directory,
        role_prompt="game_developer prompt",
    )
    try:
        prompt = runner._initial_prompt(task, "agent_b")
    finally:
        db.close()

    assert "角色资料库（只读，按需查阅）" in prompt
    assert "role_help" in prompt
    assert "roles/game_developer/index.md" in prompt
    assert "繁殖同时受" not in prompt
    assert "simulation-and-ai.md" not in prompt
