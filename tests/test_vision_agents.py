"""Agent 视觉能力：Pi 模型输入声明、Front/Discussion 只读读图、截图 helper 边界。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from front import FrontAgentRuntime
from work.images import read_image_data_url


PNG_DATA_URL = "data:image/png;base64,AAAA"


def _png(path: Path) -> Path:
    # minimal PNG-like bytes; helpers only inspect extension/size and base64.
    path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    return path


def test_front_project_read_image_attaches_to_next_think_without_logging_base64(tmp_path):
    _png(tmp_path / "shot.png")
    thinks = []
    image_thinks = []

    def think(prompt):
        thinks.append(prompt)
        if len(thinks) == 1:
            return json.dumps({"actions": [{
                "type": "project_read_image",
                "parameters": {"path": "shot.png"},
            }]})
        return json.dumps({"intent": "direct_reply", "reply": "看到了"})

    def image_think(prompt, images):
        image_thinks.append((prompt, images))
        return json.dumps({"intent": "direct_reply", "reply": "看到了截图"})

    runtime = FrontAgentRuntime(
        "front", think,
        action_types=("project_read_image",),
        read_image_fn=lambda path: read_image_data_url(tmp_path, path),
        image_think=image_think,
        execute_actions=lambda actions: "ok",
    )
    decision = runtime.decide("看看截图")
    assert decision.intent == "direct_reply"
    assert decision.reply == "看到了截图"
    assert len(image_thinks) == 1
    assert image_thinks[0][1][0]["type"] == "image_url"
    assert image_thinks[0][1][0]["image_url"]["detail"] == "low"
    assert image_thinks[0][1][0]["image_url"]["url"].startswith(
        "data:image/png;base64,")
    # action history metadata must not contain base64/data URL
    dumped = json.dumps(runtime.last_action_history, ensure_ascii=False)
    assert "data:image" not in dumped
    assert runtime.last_action_history[0]["images"][0]["path"] == "shot.png"


def test_front_read_image_reports_unsupported_model():
    runtime = FrontAgentRuntime(
        "front", lambda p: json.dumps({"intent": "direct_reply", "reply": "x"}),
        action_types=("project_read_image",),
        read_image_fn=lambda path: {
            "ok": False, "code": "model_no_image_input",
            "message": "当前 Front 模型未开启图片输入",
        },
    )
    actions, error = __import__("front").parse_front_actions(json.dumps({
        "actions": [{"type": "project_read_image",
                     "parameters": {"path": "a.png"}}],
    }))
    assert error == "" and actions
    runtime2 = FrontAgentRuntime(
        "front", lambda p: "{}",
        action_types=("project_read_image",),
        read_image_fn=runtime._read_image_fn,
        execute_actions=lambda _a: "",
    )
    # reading path via callback yields explicit error metadata; no image attached
    result = runtime2._read_image_fn("a.png")
    assert result["ok"] is False
    assert result["code"] == "model_no_image_input"


def test_discussion_turn_reads_image_into_next_model_call(tmp_path, db):
    from core.task import Task, TaskMode
    from core.task_store import TaskStore
    from work.discussion_service import DiscussionService
    from work.discussion_turn import DiscussionTurnRuntime

    workdir = tmp_path / "work"
    workdir.mkdir()
    _png(workdir / "shot.png")
    task = Task.create(
        task_id="task_vis", creator="agent_b", description="看图",
        workspace_id="", participants=["agent_b"],
        acceptance={"work_mode": "discussion", "workdir": str(workdir)},
        mode=TaskMode.SOLO)
    task.claim_producer("agent_b")
    TaskStore(db).save(task)
    service = DiscussionService(db)
    thread = service.ensure_task_thread(task.task_id, "agent_b", "看图")
    service.add_member(thread["thread_id"], "agent_c", actor="agent_b")
    service.post(thread["thread_id"], "agent_b", "@agent_c 看截图",
                 mentions=["agent_c"])

    calls = []

    class _Agent:
        name = "小希"
        brain = SimpleNamespace(
            settings=SimpleNamespace(supports_image_input=True))

        def think(self, prompt, **kwargs):
            calls.append((prompt, kwargs))
            if len(calls) == 1:
                return json.dumps({"actions": [{
                    "type": "project_read_image",
                    "parameters": {"path": "shot.png"},
                }]})
            return json.dumps({"post": "看到了截图", "mentions": ["agent_b"]})

    runtime = SimpleNamespace(
        economy=SimpleNamespace(agent=lambda _aid: _Agent()),
        tasks=TaskStore(db),
    )
    turn = DiscussionTurnRuntime(
        runtime, service, thread_id=thread["thread_id"],
        agent_id="agent_c", max_tokens=1024)
    result = turn.run()
    assert result.ok is True, result.error
    assert result.post == "看到了截图"
    assert len(calls) == 2
    # first call is pure text prompt; second call has image content part
    assert isinstance(calls[1][0], list)
    content = calls[1][0][0]["content"]
    assert any(part.get("type") == "image_url" for part in content)
    assert isinstance(calls[0][1]["max_tokens"], int)
    # read output in result should not expose data URL
    assert "data:image" not in json.dumps(result.reads, ensure_ascii=False)
    db.close()


def test_read_image_data_url_boundaries(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    _png(work / "ok.png")
    (work / "sub").mkdir()
    _png(work / "sub" / "a.png")
    (work / ".hidden").mkdir()
    _png(work / ".hidden" / "b.png")
    outside = _png(tmp_path / "outside.png")

    ok = read_image_data_url(work, "ok.png")
    assert ok["ok"] and ok["mime"] == "image/png"
    assert ok["data_url"].startswith("data:image/png;base64,")
    assert read_image_data_url(work, "sub/a.png")["ok"] is True
    assert read_image_data_url(work, ".hidden/b.png")["ok"] is False
    assert read_image_data_url(work, "../outside.png")["ok"] is False
    assert read_image_data_url(work, str(outside))["ok"] is False
    assert read_image_data_url(work, "missing.png")["ok"] is False
    (work / "note.txt").write_text("x", encoding="utf-8")
    assert read_image_data_url(work, "note.txt")["ok"] is False


def test_pi_models_declare_image_input_only_when_supported(tmp_path):
    from core.task import Task, TaskMode
    from work.pi_runtime import PiWorkRuntime
    from work.task_directory import TaskDirectoryManager

    task = Task.create(
        task_id="task_pi_img", creator="agent_c", description="看图",
        workspace_id="", participants=["agent_c"], mode=TaskMode.SOLO)
    directory = TaskDirectoryManager(tmp_path / "tasks").for_task(task.task_id)
    directory.ensure()

    def _runner(image_supported: bool):
        agent = SimpleNamespace(
            name="小希", has_brain=True,
            brain=SimpleNamespace(settings=SimpleNamespace(
                supports_image_input=image_supported,
                context_window=600000, max_output_tokens=32768,
                supports_reasoning=True,
                thinking_levels=("off", "high"),
            )),
        )
        runtime = SimpleNamespace(
            economy=SimpleNamespace(agent=lambda _aid: agent),
            tasks=SimpleNamespace(),
        )
        return PiWorkRuntime(
            runtime, task, task_directory=directory,
            use_llm_proxy=False,
        )

    d1 = _runner(True)._write_pi_models("http://127.0.0.1:1", "m")
    payload = json.loads((d1 / "models.json").read_text("utf-8"))
    assert payload["providers"]["aieos-proxy"]["models"][0]["input"] == [
        "text", "image"]
    d2 = _runner(False)._write_pi_models("http://127.0.0.1:1", "m")
    payload2 = json.loads((d2 / "models.json").read_text("utf-8"))
    assert payload2["providers"]["aieos-proxy"]["models"][0]["input"] == [
        "text"]
    # prompt: vision helper appears only when env is set; model-support wording
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setenv("AIEOS_VISION_CMD", "/opt/aieos/aieos_vision.py")
        runner = _runner(True)
        prompt = runner._autonomous_system_prompt()
        assert "/opt/aieos/aieos_vision.py screenshot" in prompt
        assert "read 读取输出 PNG" in prompt
        assert "vision_screenshot 工具一步截图" in prompt
        assert "当前模型支持图片输入" in prompt
        assert "当前模型未开启图片输入" in _runner(False)._autonomous_system_prompt()
        ext = runner._vision_extension_path()
        assert ext.is_file()
        assert ext.name == "vision.ts"
    finally:
        monkeypatch.undo()


def test_vision_helper_cli_validates_paths_and_urls(tmp_path):
    import subprocess, sys

    root = Path(__file__).resolve().parent.parent
    work = tmp_path / "work"
    work.mkdir()
    page = work / "index.html"
    page.write_text("<html><body>hi</body></html>", encoding="utf-8")
    env = dict(os.environ)
    env["AIEOS_TASK_WORKSPACE"] = str(work)
    env["AIEOS_TASK_META_DIR"] = str(tmp_path / "meta")
    script = root / "scripts" / "aieos_vision.py"
    # invalid output outside roots
    proc = subprocess.run(
        [sys.executable, str(script), "screenshot",
         "--url", page.as_uri(), "--out", str(tmp_path / "evil.png")],
        env=env, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 1
    assert "输出图片必须位于" in (proc.stderr or "")
    # invalid external URL
    proc = subprocess.run(
        [sys.executable, str(script), "screenshot",
         "--url", "https://example.com/", "--out", str(work / "x.png")],
        env=env, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 1
    assert "只支持" in (proc.stderr or "")
    # file outside roots
    outside = tmp_path / "outside.html"
    outside.write_text("<html>out</html>", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(script), "screenshot",
         "--url", outside.as_uri(), "--out", str(work / "x.png")],
        env=env, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 1
    assert "file:// 页面必须位于" in (proc.stderr or "")
