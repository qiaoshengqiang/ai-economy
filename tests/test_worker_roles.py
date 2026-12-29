"""Worker Role 注册表测试。"""

from work.worker_roles import (
    DEFAULT_ROLE, ROLES, render_role_prompt, resolve_role, role_catalog,
)


def test_role_catalog_lists_front_visible_fields():
    catalog = role_catalog()

    assert len(catalog) == len(ROLES)
    assert {item["id"] for item in catalog} == set(ROLES)
    for item in catalog:
        assert item["id"]
        assert item["name"]
        assert item["description"]


def test_unknown_role_is_not_silently_downgraded():
    assert resolve_role("not_a_real_role") is None


def test_empty_role_defaults_to_generalist():
    assert resolve_role("").role_id == DEFAULT_ROLE
    assert resolve_role(None).role_id == DEFAULT_ROLE
    assert resolve_role("   ").role_id == DEFAULT_ROLE


def test_role_prompt_includes_identity_and_system_prompt_only():
    role = ROLES["game_developer"]
    prompt = render_role_prompt(role)

    assert "role_id: game_developer" in prompt
    assert "role_name: 游戏开发者" in prompt
    assert "通用专业要求：" in prompt
    assert "以游戏开发者的方式工作" in prompt
    assert "角色额外总结项" not in prompt
    assert "本阶段的专业要求" not in prompt
    assert "prototype 阶段" not in prompt
    # phase 参数仅为兼容，不再影响角色内容。
    assert render_role_prompt(role, phase="prototype") == prompt


def test_role_model_no_longer_has_phase_or_summary_fields():
    import dataclasses

    from work.worker_roles import WorkerRole

    names = {item.name for item in dataclasses.fields(WorkerRole)}
    assert "phase_requirements" not in names
    assert "summary_sections" not in names
    for role in ROLES.values():
        assert not hasattr(role, "phase_requirements")
        assert not hasattr(role, "summary_sections")


def test_role_store_round_trips_system_prompt(tmp_path):
    from work.worker_roles import WorkerRoleStore

    path = tmp_path / "worker_roles.yaml"
    store = WorkerRoleStore(path)
    store.upsert({
        "role_id": "custom_role",
        "name": "自定义角色",
        "description": "test",
        "system_prompt": "按自定义方式工作。",
    })
    reloaded = WorkerRoleStore(path)
    role = reloaded.resolve("custom_role")
    assert role is not None
    assert role.system_prompt == "按自定义方式工作。"
    dumped = reloaded.to_dict()["roles"][-1]
    assert "phase_requirements" not in dumped
    assert "summary_sections" not in dumped


def test_old_yaml_phase_and_summary_fields_are_ignored(tmp_path):
    from work.worker_roles import WorkerRoleStore

    path = tmp_path / "worker_roles.yaml"
    legacy_yaml = (
        "version: 1\n"
        "roles:\n"
        "  legacy_role:\n"
        "    name: 旧角色\n"
        "    description: legacy\n"
        "    system_prompt: 只保留这段角色提示词。\n"
        "    phase_requirements:\n"
        "      prototype:\n"
        "      - 旧的阶段要求\n"
        "    summary_sections:\n"
        "    - 旧的总结项\n"
        "    builtin: false\n"
        "    archived: false\n"
    )
    path.write_text(legacy_yaml, encoding="utf-8")
    store = WorkerRoleStore(path)
    role = store.resolve("legacy_role")
    assert role is not None
    assert role.system_prompt == "只保留这段角色提示词。"
    prompt = render_role_prompt(role)
    assert "只保留这段角色提示词" in prompt
    assert "旧的阶段要求" not in prompt
    assert "旧的总结项" not in prompt
    dumped = next(
        item for item in store.to_dict()["roles"]
        if item["role_id"] == "legacy_role")
    assert "phase_requirements" not in dumped
    assert "summary_sections" not in dumped
