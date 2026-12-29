"""
Work run checkpoint：跨 run 的事实快照
======================================

验证：

    · 失败扫描跨轮，不只看最后一轮；
    · `run_tool` 的 ActionResult.success=True 但工具非零退出也算失败；
    · 总结取最后一条有文本的 segment 内容；
    · round 本身不再保存重复的 summary 字段；
    · render 把失败轮次和原因写给下一次 resume。
"""

from __future__ import annotations

from work.checkpoint import checkpoint_from_rounds


def _round(number, *, content="", actions=(), results=()):
    segment = {
        "actions": list(actions),
        "results": list(results),
    }
    if content:
        segment["content"] = content
    return {
        "round": number,
        "run_id": "run_before",
        "segments": [segment],
    }


def test_failures_are_collected_across_rounds():
    rounds = [
        _round(
            1,
            actions=[{
                "action_type": "run_tool",
                "parameters": {
                    "tool": "playwright",
                    "args": ["tests/app.spec.js"],
                },
            }],
            results=[{
                "success": True,
                "output": {
                    "ran": True,
                    "ok": False,
                    "exit_code": 1,
                    "stdout": (
                        "\nRunning 2 tests using 1 worker\n"
                        'Error: expect(received).toBe(expected)\n'
                        'Expected: "running"\n'
                        'Received: "no-context"'),
                },
            }],
        ),
        _round(
            2,
            content="继续读文件，没有执行工具。",
            actions=[{
                "action_type": "workspace_read",
                "parameters": {"path": "src/app.js"},
            }],
            results=[{"success": True, "output": {"content": "x"}}],
        ),
    ]

    checkpoint = checkpoint_from_rounds("task_x", rounds)

    assert checkpoint.summary == "继续读文件，没有执行工具。"
    assert len(checkpoint.action_failures) == 1
    failure = checkpoint.action_failures[0]
    assert failure["round"] == 1
    assert failure["action"] == "run_tool"
    assert failure["target"] == "playwright tests/app.spec.js"
    assert 'Expected: "running"' in failure["error"]
    assert 'Received: "no-context"' in failure["error"]

    rendered = checkpoint.render()
    assert "round 1: run_tool playwright tests/app.spec.js" in rendered
    assert 'Expected: "running"' in rendered


def test_summary_skips_empty_last_round():
    rounds = [
        _round(1, content="真正的总结"),
        _round(2),
    ]

    checkpoint = checkpoint_from_rounds("task_x", rounds)

    assert checkpoint.summary == "真正的总结"
    assert "summary" not in rounds[0]


def test_summary_uses_last_text_segment_in_round():
    rounds = [{
        "round": 1,
        "run_id": "run_before",
        "segments": [
            {"content": "先读代码", "actions": [], "results": []},
            {"content": "最后给出结论", "actions": [], "results": []},
            {"content": "", "actions": [], "results": []},
        ],
    }]

    checkpoint = checkpoint_from_rounds("task_x", rounds)

    assert checkpoint.summary == "最后给出结论"


def test_direct_action_failure_is_kept():
    rounds = [_round(
        1,
        actions=[{
            "action_type": "workspace_write",
            "parameters": {"path": "README.md"},
        }],
        results=[{
            "success": False,
            "error": "路径不存在：README.md",
            "metadata": {"code": "not_found"},
        }],
    )]

    checkpoint = checkpoint_from_rounds("task_x", rounds)

    assert checkpoint.action_failures[0]["action"] == "workspace_write"
    assert checkpoint.action_failures[0]["target"] == "README.md"
    assert "路径不存在" in checkpoint.action_failures[0]["error"]


def test_only_latest_run_failures_are_kept():
    old = _round(
        1,
        actions=[{
            "action_type": "run_tool",
            "parameters": {"tool": "node", "args": ["check.js"]},
        }],
        results=[{
            "success": True,
            "output": {"ran": True, "ok": False, "exit_code": 1,
                       "stderr": "old failure"},
        }],
    )
    old["run_id"] = "run_old"
    new = _round(1, content="new run")
    new["run_id"] = "run_new"

    checkpoint = checkpoint_from_rounds("task_x", [old, new])

    assert checkpoint.run_id == "run_new"
    assert checkpoint.action_failures == []
