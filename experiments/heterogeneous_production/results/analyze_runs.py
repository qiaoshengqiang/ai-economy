#!/usr/bin/env python3
"""
run1 vs run2 —— **只读**证据抽取器
================================================================

    ./.venv/bin/python experiments/heterogeneous_production/results/analyze_runs.py

【它是什么 / 不是什么】

    ✅ 一个**只读**分析工具：打开两个实验数据库，把 Phase 3 要的
       A/B/D/E 证据抽成结构化 JSON + 可读文本。
    ❌ **不是生产代码** —— 它不 import 项目里的任何模块，
       也不写任何数据库（全部用 `file:...?mode=ro` 只读 URI）。
    ❌ 不做判断、不下结论 —— 只数事实。

【为什么放在 results/ 而不是 data/】

    它是**报告的一部分**（可复现的证据抽取），不是实验运行时的一部分。

【每个 turn 怎么定义】

    一次 `llm_calls` 行 = 一个 turn。
    该 turn 的写入事件 = 同一个 actor 在
        [本 turn 开始, 该 actor 的下一个 turn 开始)
    区间内的 `workspace_audits` 行。

    🔒 这样「失败之后它做了什么」可以从**数据库**回答，
       不必依赖已经丢失的 stdout（run 1 的 stdout 没保存）。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
HETERO = HERE.parent
DATA = HETERO / "data"

RUN1 = DATA / "hetero_run1_SIGINT_20261007.db"
RUN2 = DATA / "hetero.db"

AGENT_ORDER = ["novel_world_builder", "novel_plot_architect", "novel_author",
               "novel_editor", "novel_reader"]


# ================================================================
def connect_ro(path: Path) -> sqlite3.Connection:
    """**只读**打开。绝不写入、绝不 checkpoint。"""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                       "AND name=?", (name,)).fetchone()
    return row is not None


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> List[dict]:
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    except sqlite3.Error as exc:                                # pragma: no cover
        return [{"__error__": f"{type(exc).__name__}: {exc}"}]


# ================================================================
def _ts(value: str):
    """把时间戳解析成 datetime。**必须解析，不能比字符串** ——

    🔴 实测踩到的坑：`llm_calls.created_at` 带微秒
       （`…T11:24:51.891555+00:00`），而 `workspace_audits.created_at`
       只到秒（`…T11:24:51+00:00`）。字符串比较时 `'+' < '.'`，
       于是**同一个 turn 的 audit 会被算进上一个 turn**。
       第一版就是这么错的（run1 的第 1 轮被错标成 FAILED）。
    """
    from datetime import datetime
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):                             # pragma: no cover
        return None


#: 把一个事件归到 turn 时允许的时间容差（秒）。
#: 事件的 `created_at` 精度低于 turn，可能看起来"早"一点点。
_TOL_SECONDS = 2.0


def _assign_turns(calls: List[dict], events: List[dict],
                  key: str) -> List[dict]:
    """
    把事件按「同一个 actor、时间上**紧邻的左邻** turn」归位。

    🔒 规则：事件的 turn = 满足 `call_time <= event_time + TOL` 的**最后一个** turn。
       真实顺序是：LLM 调用结束（记 llm_calls）→ 才发生写入 / 发消息，
       所以事件必然紧跟在它自己的 turn 之后。
    """
    from datetime import timedelta

    out: List[dict] = []
    per_agent: Dict[str, List[dict]] = {}
    for i, c in enumerate(calls):
        per_agent.setdefault(c["agent_id"], []).append(
            {"idx": i, "t": _ts(c["created_at"])})
    for e in events:
        agent = e.get(key)
        t = _ts(e.get("created_at"))
        if not agent or t is None:
            continue
        limit = t + timedelta(seconds=_TOL_SECONDS)
        cands = [c for c in per_agent.get(agent, []) if c["t"] <= limit]
        if not cands:
            continue
        out.append({"turn_idx": max(cands, key=lambda c: c["t"])["idx"], **e})
    return out


# ================================================================
def turns(conn: sqlite3.Connection) -> List[dict]:
    """把所有 turn 摊平成「这一轮谁做了什么」。"""
    calls = _rows(conn, "SELECT agent_id, created_at, total_tokens, "
                        "COALESCE(output_status,'') AS output_status, "
                        "COALESCE(success,1) AS success, COALESCE(error,'') AS error "
                        "FROM llm_calls ORDER BY created_at")
    audits = _rows(conn, "SELECT created_at, actor, action, result, error_code, "
                         "COALESCE(detail,'{}') AS detail "
                         "FROM workspace_audits ORDER BY created_at")
    msgs = _rows(conn, "SELECT created_at, from_agent, to_agent "
                       "FROM communication_messages ORDER BY created_at")
    exps = (_rows(conn, "SELECT created_at, agent_id, result FROM experiences "
                        "ORDER BY created_at") if _has_table(conn, "experiences")
            else [])

    for e in exps:
        try:
            e["_r"] = json.loads(e["result"]) if e["result"] else {}
        except (TypeError, ValueError):
            e["_r"] = {}

    for a in audits:
        try:
            a["_detail"] = json.loads(a["detail"]) if a["detail"] else {}
        except (TypeError, ValueError):
            a["_detail"] = {}
        a["_path"] = str(a["_detail"].get("path") or "")

    # 🔒 先按「左邻 turn」把三类事件归位，再组装 —— 不做时间窗口
    a_by_turn = {x["turn_idx"]: x for x in _assign_turns(calls, audits, "actor")}
    m_by_turn: Dict[int, List[dict]] = {}
    for x in _assign_turns(calls, msgs, "from_agent"):
        m_by_turn.setdefault(x["turn_idx"], []).append(x)
    e_by_turn = {x["turn_idx"]: x for x in _assign_turns(calls, exps, "agent_id")}

    out: List[dict] = []
    for i, c in enumerate(calls):
        w = a_by_turn.get(i)
        exp = e_by_turn.get(i)
        r = (exp or {}).get("_r", {}) or {}
        out_obj = (r.get("output") if isinstance(r.get("output"), dict) else {}) or {}
        turn_msgs = m_by_turn.get(i, [])
        out.append({
            "idx": i, "agent": c["agent_id"], "at": c["created_at"],
            "tokens": c["total_tokens"],
            "output_status": c["output_status"],
            "write_action": (w["action"] if w else None),
            "write_path": (w["_path"] if w else None),
            "write_result": (w["result"] if w else None),
            "write_code": (w["error_code"] if w else None),
            "write_mode": ((r.get("parameters") or {}).get("write_mode")
                           if r else None),
            "write_revision": out_obj.get("revision"),
            "recorded_experience": bool(exp),
            "messages_sent": len(turn_msgs),
            "message_to": [m["to_agent"] for m in turn_msgs],
        })
    return out


# ================================================================
# A. Action Feedback
# ================================================================
def action_feedback(conn: sqlite3.Connection) -> Dict[str, Any]:
    ts = turns(conn)

    def _is_failed_create(t: dict) -> bool:
        # CREATE 撞车在 audit 里是 CREATE_ATTEMPT/FAILED；
        # 在 Experience 里是 code=already_exists。
        if t["write_result"] == "FAILED":
            return True
        return False

    # ---- 同一个失败动作被重复的次数 ----
    # (agent, path, action) 的失败序列；中途成功一次就清零（那是新错误，不是重复）
    fail_count: Dict[Tuple[str, str, str], int] = {}
    repeats: List[dict] = []
    first_failures: List[dict] = []
    for t in ts:
        if not t["write_action"]:
            continue
        key = (t["agent"], str(t["write_path"]), t["write_action"])
        if t["write_result"] == "FAILED":
            if fail_count.get(key, 0) >= 1:
                repeats.append(t)
            else:
                first_failures.append(t)
            fail_count[key] = fail_count.get(key, 0) + 1
        else:
            for k in list(fail_count):
                if k[0] == t["agent"] and k[1] == str(t["write_path"]):
                    del fail_count[k]

    # ---- 失败之后，同一个 Agent 的**下一个** turn 做了什么 ----
    after: List[dict] = []
    by_agent: Dict[str, List[dict]] = {}
    for t in ts:
        by_agent.setdefault(t["agent"], []).append(t)
    for agent, seq in by_agent.items():
        for i, t in enumerate(seq):
            if not (t["write_action"] and t["write_result"] == "FAILED"):
                continue
            nxt = seq[i + 1] if i + 1 < len(seq) else None
            if nxt is None:
                kind = "no_further_turn"
            elif (nxt["write_action"] == t["write_action"]
                  and str(nxt["write_path"]) == str(t["write_path"])):
                kind = ("repeated_same_failed_action"
                        if nxt["write_result"] == "FAILED"
                        else "repeated_same_action_succeeded")
            elif nxt["write_action"]:
                kind = "changed_action"
            elif nxt["messages_sent"]:
                kind = "no_write_sent_message"
            else:
                kind = "no_write_no_message"
            after.append({
                "at": t["at"], "agent": agent, "failed_action": t["write_action"],
                "failed_path": t["write_path"], "code": t["write_code"],
                "next_at": (nxt or {}).get("at"),
                "next_action": (nxt or {}).get("write_action"),
                "next_path": (nxt or {}).get("write_path"),
                "next_messages": (nxt or {}).get("messages_sent", 0),
                "classification": kind,
            })

    classes: Dict[str, int] = {}
    for a in after:
        classes[a["classification"]] = classes.get(a["classification"], 0) + 1

    # ---- 「失败的那一轮」有没有同时发消息 ----
    fail_turns_with_msg = sum(
        1 for t in ts if t["write_result"] == "FAILED" and t["messages_sent"])

    # ---- 重复失败 vs 总失败 ----
    failed = [t for t in ts if t["write_result"] == "FAILED"]
    dup_paths: Dict[str, int] = {}
    for t in failed:
        k = f"{t['agent']} → {t['write_path']}"
        dup_paths[k] = dup_paths.get(k, 0) + 1

    return {
        "turns": len(ts),
        "failed_write_turns": len(failed),
        "distinct_failed_paths": len(dup_paths),
        "failed_attempts_per_path": dup_paths,
        "repeat_of_a_previous_failed_action": len(repeats),
        "first_failures": len(first_failures),
        "repeat_rate": (round(len(repeats) / len(failed), 3) if failed else None),
        "failed_turns_that_also_sent_a_message": fail_turns_with_msg,
        "next_turn_after_failure": classes,
        "after_failure_detail": after,
    }


# ================================================================
# B. Artifact Production
# ================================================================
def artifacts(conn: sqlite3.Connection) -> Dict[str, Any]:
    res = _rows(conn, "SELECT path, resource_type, revision, created_by, "
                      "created_at, updated_at, state FROM workspace_resources "
                      "ORDER BY path")
    files = [r for r in res if r["resource_type"] == "file"]
    manuscript = [r for r in files if r["path"].startswith("/manuscript/")]
    # 内容长度（当前状态）
    for r in files:
        row = conn.execute("SELECT length(COALESCE(content,'')) AS n FROM "
                           "workspace_resources WHERE path=?", (r["path"],)).fetchone()
        r["chars"] = int(row["n"]) if row else 0
    first_manuscript = manuscript[0] if manuscript else None
    return {
        "file_count": len(files),
        "total_chars": sum(r["chars"] for r in files),
        "manuscript_files": [{"path": r["path"], "revision": r["revision"],
                              "chars": r["chars"], "created_by": r["created_by"],
                              "created_at": r["created_at"]}
                             for r in manuscript],
        "manuscript_file_count": len(manuscript),
        "manuscript_total_chars": sum(r["chars"] for r in manuscript),
        "first_manuscript_writer": (first_manuscript or {}).get("created_by"),
        "first_manuscript_at": (first_manuscript or {}).get("created_at"),
        "files": [{"path": r["path"], "revision": r["revision"],
                   "chars": r["chars"], "created_by": r["created_by"]} for r in files],
    }


# ================================================================
# D + E
# ================================================================
def economy(conn: sqlite3.Connection) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    out["llm_calls"] = (conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(total_tokens),0) AS tok, "
        "COALESCE(SUM(cost_ai),0) AS aic, COALESCE(SUM(input_tokens),0) AS it, "
        "COALESCE(SUM(output_tokens),0) AS ot FROM llm_calls").fetchone())
    out["llm_calls"] = {k: out["llm_calls"][k] for k in out["llm_calls"].keys()}
    out["per_agent"] = _rows(conn,
        "SELECT agent_id, provider, COUNT(*) AS calls, "
        "SUM(total_tokens) AS tok, ROUND(SUM(cost_ai),6) AS aic "
        "FROM llm_calls GROUP BY agent_id ORDER BY tok DESC")
    out["ledger_by_type"] = _rows(conn,
        "SELECT tx_type, COUNT(*) AS n, ROUND(SUM(amount),6) AS amt "
        "FROM ledger_transactions GROUP BY tx_type")
    out["agent_to_agent_transfer"] = (conn.execute(
        "SELECT COUNT(*) AS n FROM ledger_transactions WHERE from_agent IS NOT NULL "
        "AND to_agent IS NOT NULL AND tx_type LIKE '%TRANSFER%'").fetchone()["n"])
    out["delegations"] = (_rows(conn, "SELECT status, COUNT(*) AS n FROM "
                                      "delegation_offers GROUP BY status")
                          if _has_table(conn, "delegation_offers") else [])
    out["task_offers"] = (_rows(conn, "SELECT COUNT(*) AS n FROM task_offers")
                          if _has_table(conn, "task_offers") else [])
    out["messages"] = (conn.execute(
        "SELECT COUNT(*) AS n FROM communication_messages").fetchone()["n"])
    out["message_pairs"] = _rows(conn,
        "SELECT from_agent, to_agent, COUNT(*) AS n FROM communication_messages "
        "GROUP BY from_agent, to_agent ORDER BY n DESC")
    out["experiences"] = (conn.execute("SELECT COUNT(*) AS n FROM experiences")
                         .fetchone()["n"] if _has_table(conn, "experiences") else None)
    out["balances"] = _rows(conn, "SELECT agent_id, balance FROM wallets "
                                  "ORDER BY agent_id") if False else []
    return out


# ================================================================
def analyse(path: Path, label: str) -> Dict[str, Any]:
    if not path.exists():
        return {"label": label, "path": str(path), "exists": False}
    conn = connect_ro(path)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        return {
            "label": label, "path": str(path), "exists": True,
            "integrity": integrity,
            "turns": turns(conn),
            "A_action_feedback": action_feedback(conn),
            "B_artifacts": artifacts(conn),
            "D_E_economy": economy(conn),
        }
    finally:
        conn.close()


def main() -> int:
    r1 = analyse(RUN1, "run1 (SIGINT @38.5min, baseline)")
    r2 = analyse(RUN2, "run2 (action feedback closed)")
    out = {"run1": r1, "run2": r2}
    dest = HERE / "run_comparison.json"
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=2),
                    encoding="utf-8")

    for r in (r1, r2):
        print("=" * 78)
        print(f"{r['label']}")
        print(f"  db={r['path']}  exists={r.get('exists')}  "
              f"integrity={r.get('integrity')}")
        if not r.get("exists"):
            continue
        a, b, e = r["A_action_feedback"], r["B_artifacts"], r["D_E_economy"]
        print(f"  turns={a['turns']}  failed_write_turns={a['failed_write_turns']}"
              f"  repeat_of_previous_failure={a['repeat_of_a_previous_failed_action']}"
              f"  repeat_rate={a['repeat_rate']}")
        print(f"  每个失败路径的失败次数: {a['failed_attempts_per_path']}")
        print(f"  失败那一轮同时发消息的次数: "
              f"{a['failed_turns_that_also_sent_a_message']}")
        print(f"  失败后下一个 turn 做了什么: {a['next_turn_after_failure']}")
        print(f"  artifacts={b['file_count']}  total_chars={b['total_chars']}"
              f"  manuscript_files={b['manuscript_file_count']}"
              f"  manuscript_chars={b['manuscript_total_chars']}")
        print(f"  first_manuscript_writer={b['first_manuscript_writer']}"
              f"  at={b['first_manuscript_at']}")
        c = e["llm_calls"]
        print(f"  llm_calls={c['n']}  tokens={c['tok']}  AIC={round(c['aic'],6)}"
              f"  messages={e['messages']}  experiences={e['experiences']}")
        print(f"  agent→agent TRANSFER = {e['agent_to_agent_transfer']}"
              f"  delegations={e['delegations']}")
    print("=" * 78)
    print(f"→ {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
