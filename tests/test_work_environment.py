"""WorkEnvironment：真实工作目录的薄文件访问与路径边界。"""

from __future__ import annotations

import os
from pathlib import Path

from work.work_environment import WorkEnvironment


def _env(tmp_path: Path) -> WorkEnvironment:
    workdir = tmp_path / "project"
    workdir.mkdir()
    return WorkEnvironment(workdir)


def test_write_read_edit_search_list(tmp_path):
    env = _env(tmp_path)
    created = env.write_text("src/a.txt", "hello world\n", mode="create")
    assert created["ok"] is True
    assert (env.workdir / "src" / "a.txt").read_text("utf-8") == "hello world\n"

    assert env.write_text("src/a.txt", "x", mode="create")["code"] == "already_exists"
    assert env.write_text("src/a.txt", "HELLO\n", mode="replace")["ok"] is True
    assert env.write_text("src/a.txt", "world\n", mode="append")["ok"] is True

    read = env.read_text("src/a.txt", start_line=1, max_lines=10)
    assert read["ok"] is True
    assert "HELLO" in read["content"]
    assert "world" in read["content"]

    edited = env.edit_text("src/a.txt", "HELLO", "HELLO2")
    assert edited["ok"] is True
    assert env.read_text("src/a.txt")["content"].startswith("HELLO2")

    listed = env.list_files("")
    assert listed["ok"] is True
    paths = {item["path"] for item in listed["entries"]}
    assert "src/a.txt" in paths
    assert "src" in paths

    found = env.search_text("HELLO2", path="src")
    assert found["ok"] is True
    assert found["matches"][0]["path"] == "src/a.txt"
    assert found["matches"][0]["line"] == 1

    assert env.stat("src/a.txt")["ok"] is True
    assert env.delete("src/a.txt")["ok"] is True
    assert env.read_text("src/a.txt")["code"] == "not_found"


def test_edit_rejects_ambiguous_and_missing_old_string(tmp_path):
    env = _env(tmp_path)
    env.write_text("a.txt", "foo foo", mode="create")
    ambiguous = env.edit_text("a.txt", "foo", "bar")
    assert ambiguous["ok"] is False
    assert ambiguous["code"] == "old_not_unique"
    assert env.edit_text("a.txt", "zzz", "bar")["code"] == "old_not_found"
    assert env.edit_text("a.txt", "foo", "bar", replace_all=True)["ok"] is True
    assert env.read_text("a.txt")["content"] == "bar bar"


def test_path_escape_and_symlink_escape_rejected(tmp_path):
    env = _env(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    assert env.read_text("../outside.txt")["code"] == "bad_path"
    assert env.read_text(str(outside))["code"] == "bad_path"
    assert env.write_text("../x.txt", "x", mode="create")["code"] == "bad_path"

    link = env.workdir / "link"
    try:
        os.symlink(outside, link)
    except OSError:
        return
    assert env.read_text("link")["code"] == "bad_path"
    assert env.write_text("link", "x", mode="replace")["code"] == "bad_path"


def test_tree_is_bounded_and_skips_heavy_dirs(tmp_path):
    env = _env(tmp_path)
    env.write_text("a.txt", "a", mode="create")
    env.write_text("node_modules/x.js", "x", mode="create")
    env.write_text("src/b.py", "b", mode="create")
    tree = env.tree(max_lines=20, max_depth=3)
    assert "a.txt" in tree
    assert "src/b.py" in tree
    assert "node_modules" not in tree
