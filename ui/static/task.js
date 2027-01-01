/* AIEOS Task 详情页：轮次 / 思考 / 输出 / 动作 / 结果。
 *
 * 刷新策略：首屏构建骨架后只做按 key 的增量更新；新轮次默认折叠追加，
 * 不重建旧节点，不清空滚动容器，保留用户展开状态与滚动位置。
 */
(() => {
  "use strict";

  const taskId = new URLSearchParams(location.search).get("task_id") || "";
  const els = {
    status: document.getElementById("status"),
    meta: document.getElementById("task-meta"),
    live: document.getElementById("task-live"),
    prompt: document.getElementById("task-prompt"),
    timeline: document.getElementById("timeline"),
    discussion: document.getElementById("discussion"),
    memory: document.getElementById("public-memory"),
    llm: document.getElementById("llm"),
    environmentRequests: document.getElementById("environment-requests"),
    executions: document.getElementById("executions"),
    newContent: document.getElementById("new-content"),
  };
  let timer = 0;
  let eventTimer = 0;
  let lastSignature = "";
  let pointerSelecting = false;

  const TERMINAL = new Set(["COMPLETED", "CANCELLED", "FAILED", "INTERRUPTED"]);
  const roundNodeState = new WeakMap();

  const view = {
    hasRendered: false,
    newRounds: 0,
    pendingNewRounds: 0,
    liveStream: null,
    live: { built: false, node: null },
    meta: {
      built: false,
      eyebrow: null,
      title: null,
      pill: null,
      facts: null,
      factNodes: new Map(),
      techDetails: null,
      techGrid: null,
      techNodes: new Map(),
    },
    prompt: { built: false, pre: null },
    timeline: {
      built: false,
      nodes: new Map(),
    },
    discussion: {
      built: false,
      title: null,
      members: null,
      posts: null,
      postNodes: new Map(),
    },
    memory: { built: false, pre: null },
    llm: { built: false, line1: null, line2: null },
    environmentRequests: { built: false, list: null, nodes: new Map() },
    executions: {
      built: false,
      list: null,
      nodes: new Map(),
    },
  };

  [
    ["meta", els.meta],
    ["prompt", els.prompt],
    ["timeline", els.timeline],
    ["discussion", els.discussion],
    ["memory", els.memory],
    ["llm", els.llm],
    ["executions", els.executions],
  ].forEach(([name, node]) => {
    if (node) node.dataset.viewAnchor = `section:${name}`;
  });

  document.addEventListener("selectstart", () => {
    pointerSelecting = true;
  });
  document.addEventListener("pointerup", () => {
    pointerSelecting = false;
  });
  document.addEventListener("pointercancel", () => {
    pointerSelecting = false;
  });
  window.addEventListener("blur", () => {
    pointerSelecting = false;
  });

  function hasActiveTextSelection() {
    if (pointerSelecting) return true;
    const selection = window.getSelection();
    return !!(
      selection &&
      !selection.isCollapsed &&
      String(selection).length > 0
    );
  }

  // 与 app.js 保持同一套显示规则：<1s 用 ms，<60s 用秒，再长用分秒。
  function formatDuration(ms) {
    const value = Number(ms);
    if (!Number.isFinite(value) || value <= 0) return "";
    if (value < 1000) return `${Math.round(value)}ms`;
    if (value < 60000) {
      const seconds = value / 1000;
      return `${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)}s`;
    }
    const minutes = Math.floor(value / 60000);
    const seconds = Math.round((value % 60000) / 1000);
    return `${minutes}m ${seconds}s`;
  }

  function formatThinking(thinking) {
    // null = 新日志里明确的「没有设置，用 provider 默认」；
    // 旧日志没有这个键，调用方不会调用本函数。
    if (!thinking || typeof thinking !== "object") return "thinking default";
    if (thinking.enabled === false) return "thinking off";
    if (thinking.enabled === true) {
      return `thinking ${thinking.effort || "on"}`;
    }
    return "thinking default";
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = String(text);
    return node;
  }

  function setText(node, value) {
    if (!node) return;
    const text = value == null ? "" : String(value);
    if (node.textContent !== text) node.textContent = text;
  }

  function clip(text, limit = 60000) {
    const value = String(text == null ? "" : text);
    if (value.length <= limit) return value;
    return value.slice(0, limit) + `\n…（截断，共 ${value.length} 字符）`;
  }

  function pre(text, className = "", scrollKey = "") {
    const node = document.createElement("pre");
    if (className) node.className = className;
    if (scrollKey) node.dataset.scrollKey = scrollKey;
    node.textContent = clip(text);
    return node;
  }

  function preservePreScroll(node, apply) {
    if (!node) {
      apply();
      return;
    }
    const top = node.scrollTop;
    const left = node.scrollLeft;
    apply();
    if (top || left) {
      node.scrollTop = top;
      node.scrollLeft = left;
    }
  }

  function snapshotInteractiveState(root) {
    const details = [];
    const pres = [];
    if (!root) return { details, pres };
    root.querySelectorAll("details[data-state-key]").forEach((node) => {
      details.push([node.dataset.stateKey, node.open]);
    });
    root.querySelectorAll("pre[data-scroll-key]").forEach((node) => {
      pres.push([
        node.dataset.scrollKey,
        node.scrollTop,
        node.scrollLeft,
      ]);
    });
    return { details, pres };
  }

  function restoreInteractiveState(root, snapshot) {
    if (!root || !snapshot) return;
    snapshot.details.forEach(([key, open]) => {
      const node = root.querySelector(
        `details[data-state-key="${cssEscape(key)}"]`);
      if (node) node.open = open;
    });
    snapshot.pres.forEach(([key, top, left]) => {
      const node = root.querySelector(
        `pre[data-scroll-key="${cssEscape(key)}"]`);
      if (!node) return;
      node.scrollTop = top;
      node.scrollLeft = left;
    });
  }

  function cssEscape(value) {
    const text = String(value || "");
    if (window.CSS && typeof window.CSS.escape === "function") {
      return window.CSS.escape(text);
    }
    return text.replace(/["\\]/g, "\\$&");
  }

  function orderChildren(container, desired) {
    let cursor = container.firstChild;
    desired.forEach((node) => {
      if (node === cursor) {
        cursor = cursor.nextSibling;
      } else {
        container.insertBefore(node, cursor);
      }
    });
    while (cursor) {
      const next = cursor.nextSibling;
      container.removeChild(cursor);
      cursor = next;
    }
  }

  function syncKeyedChildren(
    container, nodeMap, items, createFn, updateFn,
  ) {
    const desiredKeys = new Set(items.map((item) => item.key));
    for (const [key, node] of Array.from(nodeMap.entries())) {
      if (desiredKeys.has(key)) continue;
      if (node.parentNode === container) container.removeChild(node);
      nodeMap.delete(key);
    }
    const desiredNodes = [];
    items.forEach((item) => {
      let node = nodeMap.get(item.key);
      if (!node) {
        node = createFn(item);
        nodeMap.set(item.key, node);
      }
      if (updateFn) updateFn(node, item);
      desiredNodes.push(node);
    });
    orderChildren(container, desiredNodes);
  }

  function json(value) {
    try {
      return JSON.stringify(value, null, 2);
    } catch (_error) {
      return String(value);
    }
  }

  function statusTone(status) {
    if (status === "COMPLETED") return "good";
    if (["FAILED", "INTERRUPTED", "CANCELLED"].includes(status)) return "bad";
    if (status === "IN_PROGRESS") return "warn";
    return "";
  }

  function badge(text, tone = "") {
    return el("span", `badge ${tone}`.trim(), text);
  }

  function targetOf(action) {
    const params = (action && action.parameters) || {};
    return params.path || params.query || params.tool || params.item_id || "";
  }

  function isNearBottom() {
    const root = document.scrollingElement || document.documentElement;
    return root.scrollHeight - window.scrollY - window.innerHeight <= 80;
  }

  function scrollToLatest() {
    const root = document.scrollingElement || document.documentElement;
    window.scrollTo(0, root.scrollHeight);
  }

  function showNewContentPill(count) {
    view.pendingNewRounds += count;
    if (!els.newContent) return;
    els.newContent.textContent = `有新内容 ${view.pendingNewRounds} 条 ↓`;
    els.newContent.hidden = false;
  }

  function hideNewContentPill() {
    view.pendingNewRounds = 0;
    if (!els.newContent) return;
    els.newContent.hidden = true;
  }

  function captureViewportSnapshot() {
    let best = null;
    document.querySelectorAll("[data-view-anchor]").forEach((node) => {
      const rect = node.getBoundingClientRect();
      if (rect.bottom <= 0 || rect.top >= window.innerHeight) return;
      const score = rect.top >= 0
        ? rect.top
        : 100000 + Math.abs(rect.top);
      if (!best || score < best.score) {
        best = {
          key: node.dataset.viewAnchor,
          top: rect.top,
          score,
        };
      }
    });
    return {
      y: window.scrollY,
      anchorKey: best ? best.key : "",
      anchorTop: best ? best.top : 0,
    };
  }

  function restoreViewportSnapshot(snapshot) {
    if (!snapshot) return;
    if (snapshot.anchorKey) {
      let target = null;
      document.querySelectorAll("[data-view-anchor]").forEach((node) => {
        if (!target && node.dataset.viewAnchor === snapshot.anchorKey) {
          target = node;
        }
      });
      if (target) {
        const delta = target.getBoundingClientRect().top - snapshot.anchorTop;
        if (Math.abs(delta) >= 0.5) window.scrollBy(0, delta);
        return;
      }
    }
    if (Math.abs(window.scrollY - snapshot.y) > 0.5) {
      window.scrollTo(0, snapshot.y);
    }
  }

  function renderMeta(data) {
    const task = data.task || {};
    const job = data.job;
    const meta = view.meta;
    if (!meta.built) {
      const top = el("div", "hero-top");
      const main = el("div", "hero-main");
      meta.eyebrow = el("div", "hero-eyebrow", "");
      meta.title = el("h1", "hero-title", task.task_id || taskId);
      main.appendChild(meta.eyebrow);
      main.appendChild(meta.title);
      top.appendChild(main);
      meta.pill = el("span", "hero-status");
      meta.pill.appendChild(el("span", "dot", "●"));
      meta.pillText = document.createTextNode("");
      meta.pill.appendChild(meta.pillText);
      top.appendChild(meta.pill);
      els.meta.appendChild(top);

      meta.facts = el("div", "facts");
      els.meta.appendChild(meta.facts);
      meta.techDetails = document.createElement("details");
      meta.techDetails.className = "tech-info";
      meta.techDetails.dataset.stateKey = "meta:tech";
      meta.techDetails.appendChild(el("summary", "", "技术信息"));
      meta.techGrid = el("div", "tech-grid");
      meta.techDetails.appendChild(meta.techGrid);
      els.meta.appendChild(meta.techDetails);
      meta.built = true;
    }

    const eyebrow = [
      task.mode || "SOLO",
      `iteration ${task.iteration || 1}`,
      task.work_profile || "",
    ].filter(Boolean).join(" · ");
    setText(meta.eyebrow, eyebrow);
    setText(meta.title, task.task_id || taskId);

    const status = task.status || "—";
    setText(meta.pillText, status);
    meta.pill.className = `hero-status ${statusTone(status)}`.trim();

    const facts = [];
    const addFact = (key, label, value, title = "") => {
      if (value == null || value === "") return;
      facts.push({
        key,
        label,
        value: String(value),
        title: title || "",
      });
    };
    addFact("agent", "Agent", task.creator || "");
    const roleText = (Array.isArray(task.roles) && task.roles.length
      ? task.roles.join(" / ")
      : (task.role || ""));
    addFact("role", "Role", roleText);
    if (task.workdir) {
      addFact("workdir", "工作目录", task.workdir, task.workdir);
    }
    if (task.budget != null && Number.isFinite(Number(task.budget))) {
      addFact("budget", "预算",
        `${Number(task.budget)} ${task.currency || "AIC"}`);
    }
    if (task.agreed_price != null
        && Number.isFinite(Number(task.agreed_price))) {
      addFact("agreed-price", "成交价",
        `${Number(task.agreed_price)} ${task.currency || "AIC"}`);
    }
    if (task.expires_at) {
      addFact("expires-at", "过期", task.expires_at);
    }
    addFact("iteration", "轮次", task.iteration || 1);
    if (job) {
      const jobText = job.status || "";
      const jobError = job.error ? ` · ${job.error}` : "";
      addFact("job", "Job", `${jobText}${jobError}`);
      const jobDuration = formatDuration(job.duration_ms);
      if (jobDuration) addFact("job-duration", "耗时", jobDuration);
      const frontDuration = formatDuration(job.front_ms);
      if (frontDuration) addFact("front-duration", "Front", frontDuration);
    }
    meta.facts.hidden = !facts.length;
    syncKeyedChildren(
      meta.facts,
      meta.factNodes,
      facts,
      () => {
        const node = el("span", "fact");
        node.appendChild(el("b", ""));
        node.appendChild(document.createTextNode(""));
        return node;
      },
      (node, item) => {
        setText(node.children[0], item.label);
        if (node.lastChild) node.lastChild.nodeValue = item.value;
        if (item.title) node.title = item.title;
        else node.removeAttribute("title");
      },
    );

    const tech = [
      ["creator", "creator", task.creator],
      ["contractor", "contractor", task.contractor],
      ["participants", "participants", (task.participants || []).join(", ")],
      ["workspace_id", "workspace_id", task.workspace_id],
      ["workdir", "workdir", task.workdir],
      ["created", "created", task.created_at],
      ["updated", "updated", task.updated_at],
    ];
    if (job) {
      tech.push(["job", "job", job.job_id]);
      if (job.front_thinking && typeof job.front_thinking === "object") {
        tech.push([
          "front_thinking",
          "Front 思考",
          formatThinking(job.front_thinking),
        ]);
      }
    }
    syncKeyedChildren(
      meta.techGrid,
      meta.techNodes,
      tech.map(([key, label, value]) => ({
        key,
        label,
        value: value == null || value === "" ? "—" : String(value),
      })),
      () => {
        const node = el("div", "tech-item");
        node.appendChild(el("b", ""));
        node.appendChild(document.createTextNode(""));
        return node;
      },
      (node, item) => {
        setText(node.children[0], item.label);
        if (node.lastChild) node.lastChild.nodeValue = item.value;
      },
    );
  }

  function renderPrompt(data) {
    const task = data.task || {};
    if (!view.prompt.built) {
      els.prompt.replaceChildren();
      els.prompt.appendChild(el("div", "section-title", "交给 Work 的任务"));
      els.prompt.appendChild(
        el("div", "prompt-label", "Front → Work · task_text"));
      view.prompt.pre = pre("", "", "prompt");
      els.prompt.appendChild(view.prompt.pre);
      view.prompt.built = true;
    }
    preservePreScroll(view.prompt.pre, () => {
      setText(view.prompt.pre, clip(task.description || "（无）"));
    });
  }

  function renderAction(action, result, keyBase = "") {
    const box = el("div", "action");
    const head = el("div", "action-head");
    head.appendChild(el("span", "action-type",
      action.action_type || action.type || "?"));
    const target = targetOf(action);
    if (target) head.appendChild(el("span", "action-target", target));
    const toolDuration = result && result.output
      ? formatDuration(result.output.duration_ms) : "";
    if (toolDuration) head.appendChild(badge(toolDuration));
    if (!result) {
      head.appendChild(badge("未执行", "warn"));
    } else if (result.success) {
      head.appendChild(badge("ok", "ok"));
    } else {
      head.appendChild(badge("failed", "bad"));
    }
    box.appendChild(head);

    const params = action.parameters || {};
    if (Object.keys(params).length) {
      const d = document.createElement("details");
      if (keyBase) d.dataset.stateKey = `${keyBase}|parameters`;
      d.appendChild(el("summary", "", "parameters"));
      d.appendChild(pre(json(params), "", keyBase ? `${keyBase}|parameters` : ""));
      box.appendChild(d);
    }
    if (result) {
      const d = document.createElement("details");
      if (keyBase) d.dataset.stateKey = `${keyBase}|result`;
      d.appendChild(el("summary", "", "result"));
      const payload = {
        success: result.success,
        error: result.error,
        metadata: result.metadata,
        output: result.output,
      };
      d.appendChild(pre(json(payload), "", keyBase ? `${keyBase}|result` : ""));
      box.appendChild(d);
    }
    return box;
  }

  function renderSegment(seg, keyBase = "") {
    const phase = el("div", `phase ${seg.phase || ""}`.trim());
    if (keyBase) phase.dataset.viewAnchor = `phase:${keyBase}`;
    const head = el("div", "phase-head");
    head.appendChild(el("span", "phase-name", seg.phase || "phase"));
    if (seg.thinking !== undefined) {
      head.appendChild(badge(formatThinking(seg.thinking)));
    }
    if (seg.tokens != null) head.appendChild(badge(`${seg.tokens} tokens`));
    const latency = formatDuration(seg.latency_ms);
    if (latency) head.appendChild(badge(latency));
    if (seg.finish_reason) head.appendChild(badge(seg.finish_reason));
    if (seg.status === "streaming") {
      head.appendChild(badge("streaming", "warn"));
    } else if (seg.status === "error" && !seg.error) {
      head.appendChild(badge("error", "bad"));
    }
    if (seg.error) head.appendChild(badge("error", "bad"));
    if (seg.truncated) head.appendChild(badge("truncated", "warn"));
    phase.appendChild(head);

    const content = String(seg.content || "");
    const decision = seg.decision || {};
    const modelReasoning = String(seg.model_reasoning || "");
    const decisionReasoning = String(decision.reasoning || "");

    if (seg.error) {
      phase.appendChild(el("div", "thinking-label", "error"));
      phase.appendChild(pre(
        seg.error, "error", keyBase ? `${keyBase}|error` : ""));
    }

    // thinking = provider 的隐藏推理。没有就只显示 output / reasoning，
    // 绝不再把整段回复原文同时当成 thinking 和 output。
    if (modelReasoning.trim()) {
      phase.appendChild(el("div", "thinking-label", "thinking"));
      phase.appendChild(pre(
        modelReasoning, "thinking",
        keyBase ? `${keyBase}|thinking` : ""));
    } else if (
      decisionReasoning.trim() &&
      decisionReasoning.trim() !== content.trim() &&
      decision.kind !== "reply"
    ) {
      phase.appendChild(el("div", "thinking-label", "reasoning"));
      phase.appendChild(pre(
        decisionReasoning, "thinking",
        keyBase ? `${keyBase}|thinking` : ""));
    }
    if (content) {
      phase.appendChild(el("div", "thinking-label", "output"));
      phase.appendChild(pre(
        content, "", keyBase ? `${keyBase}|output` : ""));
    }

    const actions = seg.actions || [];
    const results = seg.results || [];
    if (actions.length) {
      phase.appendChild(el("div", "thinking-label", "actions"));
      const list = el("div", "action-list");
      actions.forEach((action, index) => {
        const actionKey = keyBase
          ? `${keyBase}|action:${index}` : "";
        list.appendChild(renderAction(action, results[index], actionKey));
      });
      phase.appendChild(list);
    }
    return phase;
  }

  function roundSummaryText(round) {
    const roundLatency = round.latency_ms != null
      ? round.latency_ms
      : (round.segments || []).reduce(
        (sum, seg) => sum + (Number(seg.latency_ms) || 0), 0);
    const roundTime = formatDuration(roundLatency);
    const timeSuffix = roundTime ? ` · ${roundTime}` : "";
    return round.cognition
      ? `任务认知 · ${round.tokens || 0} tokens${timeSuffix}`
      : `Round ${round.round || "?"} · ` +
        `${round.status_before || "?"} → ${round.status_after || "?"} · ` +
        `${round.tokens || 0} tokens${timeSuffix}`;
  }

  function roundKeyFor(round, occurrence) {
    const runId = String(round.run_id || "");
    const iteration = round.iteration == null ? "" : round.iteration;
    const roundNumber = round.round == null ? "" : round.round;
    const phase = round.phase || (round.cognition ? "cognition" : "work");
    const key = [
      runId || "run",
      iteration,
      roundNumber,
      phase,
    ].join("|");
    return occurrence ? `${key}#${occurrence}` : key;
  }

  function createRoundNode(round, roundKey, previousOpen) {
    const block = document.createElement("details");
    block.className = `round${round.cognition ? " cognition" : ""}`;
    block.dataset.roundKey = roundKey;
    block.dataset.stateKey = `round:${roundKey}`;
    block.dataset.viewAnchor = `round:${roundKey}`;
    // 新轮次默认收起；用户手动展开 / 收起后，后续更新保持该状态。
    block.open = previousOpen.has(roundKey)
      ? previousOpen.get(roundKey)
      : false;
    const summary = document.createElement("summary");
    summary.textContent = roundSummaryText(round);
    block.appendChild(summary);
    const body = el("div", "round-body");
    block.appendChild(body);
    roundNodeState.set(block, {
      summary,
      body,
      signature: "",
      segmentNodes: new Map(),
      segmentSignatures: new Map(),
    });
    return block;
  }

  function updateRoundNode(block, round, roundKey) {
    const state = roundNodeState.get(block);
    if (!state) return;
    const signature = JSON.stringify(round);
    if (state.signature === signature) return;
    state.signature = signature;
    setText(state.summary, roundSummaryText(round));

    const blocks = [];
    (round.segments || []).forEach((seg, index) => {
      const rawId = seg && (seg.segment_id != null
        ? seg.segment_id : seg.id);
      const idPart = rawId !== undefined && rawId !== null &&
        String(rawId) !== "" ? String(rawId) : String(index);
      const key = `seg:${idPart}`;
      blocks.push({
        key,
        signature: JSON.stringify(seg),
        build: () => renderSegment(seg, `${roundKey}|${key}`),
      });
    });

    const desiredKeys = new Set(blocks.map((item) => item.key));
    for (const [key, node] of Array.from(state.segmentNodes.entries())) {
      if (desiredKeys.has(key)) continue;
      if (node.parentNode === state.body) state.body.removeChild(node);
      state.segmentNodes.delete(key);
      state.segmentSignatures.delete(key);
    }

    const desiredNodes = [];
    blocks.forEach((item) => {
      let node = state.segmentNodes.get(item.key);
      if (!node || state.segmentSignatures.get(item.key) !== item.signature) {
        const old = node || null;
        const snapshot = old ? snapshotInteractiveState(old) : null;
        node = item.build();
        if (old && old.parentNode === state.body) {
          state.body.replaceChild(node, old);
        }
        if (snapshot) restoreInteractiveState(node, snapshot);
        state.segmentNodes.set(item.key, node);
        state.segmentSignatures.set(item.key, item.signature);
      }
      desiredNodes.push(node);
    });
    orderChildren(state.body, desiredNodes);
  }

  function renderTimeline(data) {
    const rounds = Array.isArray(data.rounds) ? data.rounds : [];
    const trackNew = view.timeline.built;
    if (!view.timeline.built) view.timeline.built = true;

    // 旧节点不销毁；重建 summary 前先记录用户手动展开/收起的状态，
    // 供首次创建节点时使用。
    const previousOpen = new Map();
    els.timeline.querySelectorAll("details.round[data-round-key]")
      .forEach((node) => {
        previousOpen.set(node.dataset.roundKey, node.open);
      });

    const descriptors = [];
    const seenRoundKeys = new Map();
    let lastRunId = null;
    rounds.forEach((round) => {
      const runId = String(round.run_id || "");
      if (runId && runId !== lastRunId) {
        const iteration = round.iteration == null
          ? "" : ` · iteration ${round.iteration}`;
        descriptors.push({
          kind: "divider",
          key: `divider:${runId}|${round.iteration == null ? "" : round.iteration}`,
          text: `Run ${runId}${iteration}`,
        });
        lastRunId = runId;
      }
      const baseKey = roundKeyFor(round, 0);
      const occurrence = seenRoundKeys.get(baseKey) || 0;
      seenRoundKeys.set(baseKey, occurrence + 1);
      const roundKey = roundKeyFor(round, occurrence);
      descriptors.push({
        kind: "round",
        key: `round:${roundKey}`,
        round,
        roundKey,
      });
    });
    if (!rounds.length) {
      descriptors.push({
        kind: "empty",
        key: "empty",
        text: "还没有轮次记录。旧任务可能没有落盘 phase 明细。",
      });
    }

    const desiredKeys = new Set(descriptors.map((item) => item.key));
    for (const [key, node] of Array.from(view.timeline.nodes.entries())) {
      if (desiredKeys.has(key)) continue;
      if (node.parentNode === els.timeline) els.timeline.removeChild(node);
      view.timeline.nodes.delete(key);
    }

    const desiredNodes = [];
    descriptors.forEach((item) => {
      let node = view.timeline.nodes.get(item.key);
      if (!node) {
        if (item.kind === "divider") {
          node = el("div", "run-divider", item.text);
        } else if (item.kind === "empty") {
          node = el("div", "empty", item.text);
        } else {
          node = createRoundNode(item.round, item.roundKey, previousOpen);
          if (trackNew) view.newRounds += 1;
        }
        view.timeline.nodes.set(item.key, node);
      }
      if (item.kind === "divider" || item.kind === "empty") {
        setText(node, item.text);
      } else {
        updateRoundNode(node, item.round, item.roundKey);
      }
      desiredNodes.push(node);
    });
    orderChildren(els.timeline, desiredNodes);
  }

  function renderDiscussion(data) {
    if (!els.discussion) return;
    const discussion = data.discussion;
    if (!discussion || !discussion.thread) {
      els.discussion.hidden = true;
      return;
    }
    els.discussion.hidden = false;
    if (!view.discussion.built) {
      els.discussion.replaceChildren();
      view.discussion.title = el("div", "section-title", "");
      view.discussion.members = el("div", "file-row", "");
      view.discussion.posts = el("div", "discussion-posts");
      els.discussion.append(
        view.discussion.title,
        view.discussion.members,
        view.discussion.posts,
      );
      view.discussion.built = true;
    }
    const thread = discussion.thread || {};
    setText(view.discussion.title, `讨论区 · ${thread.status || ""}`);
    const members = (discussion.members || [])
      .filter((item) => item.state === "active")
      .map((item) => {
        const roleIds = (Array.isArray(item.role_ids) && item.role_ids.length)
          ? item.role_ids
          : (item.role_id ? [item.role_id] : []);
        return item.agent_id + (
          roleIds.length ? `(${roleIds.join(",")})` : "");
      });
    setText(view.discussion.members,
      `成员：${members.join("、") || "（无）"}`);

    const posts = (discussion.posts || []).map((post, index) => {
      const mentions = (post.mentions || []).length
        ? ` @ ${post.mentions.join(", ")}` : "";
      return {
        key: `post:${post.post_id || post.seq || index}`,
        text: `#${post.seq} ${post.author_agent}${mentions}\n${post.content}`,
      };
    });
    syncKeyedChildren(
      view.discussion.posts,
      view.discussion.postNodes,
      posts,
      () => el("div", "file-row", ""),
      (node, item) => setText(node, item.text),
    );
  }

  function renderMemory(data) {
    if (!data.public_memory) {
      els.memory.hidden = true;
      return;
    }
    els.memory.hidden = false;
    if (!view.memory.built) {
      els.memory.replaceChildren();
      els.memory.appendChild(el("div", "section-title", "公共工作记忆"));
      view.memory.pre = pre("", "", "memory");
      els.memory.appendChild(view.memory.pre);
      view.memory.built = true;
    }
    preservePreScroll(view.memory.pre, () => {
      setText(view.memory.pre, clip(data.public_memory));
    });
  }

  function llmLines(data) {
    const llm = data.llm || {};
    let line =
      `${llm.calls || 0} calls · ${llm.input_tokens || 0} in · ` +
      `${llm.output_tokens || 0} out · ${llm.cost_ai || 0} AIC`;
    const totalTime = formatDuration(llm.latency_ms);
    const avgTime = formatDuration(llm.avg_latency_ms);
    if (totalTime) line += ` · 总耗时 ${totalTime}`;
    if (avgTime) line += ` · 平均 ${avgTime}/call`;

    let cacheLine = "";
    if (Number(llm.calls || 0) > 0) {
      const cacheRead = Number(llm.cache_read_tokens || 0);
      const cacheWrite = Number(llm.cache_write_tokens || 0);
      const hitRate = Number(llm.cache_hit_rate || 0) * 100;
      cacheLine =
        `缓存命中 ${hitRate.toFixed(1)}% · ` +
        `读 ${cacheRead} · 写 ${cacheWrite}`;
      const allowance = Number(llm.allowance_usd || 0);
      if (allowance > 0) {
        cacheLine += ` · Go allowance $${allowance.toFixed(6)}`;
      }
    }
    return { line, cacheLine };
  }

  function renderLLM(data) {
    if (!view.llm.built) {
      els.llm.replaceChildren();
      els.llm.appendChild(el("div", "section-title", "LLM"));
      view.llm.line1 = el("div", "file-row", "");
      view.llm.line2 = el("div", "file-row", "");
      els.llm.append(view.llm.line1, view.llm.line2);
      view.llm.built = true;
    }
    const { line, cacheLine } = llmLines(data);
    setText(view.llm.line1, line);
    view.llm.line2.hidden = !cacheLine;
    setText(view.llm.line2, cacheLine);
  }

  function environmentRequestRows(items) {
    return (items || []).map((item) => {
      const key = String(item.request_id || item.name || "");
      const kind = String(item.kind || "runtime");
      const command = item.suggested_command
        ? ` · 建议：${item.suggested_command}` : "";
      return {
        key,
        text: `${kind} · ${item.name || ""} · ${item.reason || ""}` +
          ` · ${item.status || "requested"}${command}`,
      };
    });
  }

  function renderEnvironmentRequests(data) {
    const section = els.environmentRequests;
    if (!section) return;
    const items = data.environment_requests || [];
    section.hidden = !items.length;
    if (!items.length) return;
    if (!view.environmentRequests.built) {
      section.replaceChildren();
      section.appendChild(
        el("div", "section-title", "环境需求（等待人类处理）"));
      view.environmentRequests.list = el("div", "execution-list");
      section.appendChild(view.environmentRequests.list);
      view.environmentRequests.built = true;
    }
    syncKeyedChildren(
      view.environmentRequests.list,
      view.environmentRequests.nodes,
      environmentRequestRows(items),
      () => el("div", "file-row", ""),
      (node, item) => setText(node, item.text),
    );
  }

  function executionRows(items) {
    if (!items.length) {
      return [{
        key: "__empty__",
        text: "（没有执行事件）",
        empty: true,
      }];
    }
    const seen = new Map();
    return items.map((item) => {
      let text =
        `${item.created_at || ""} ${item.event_type || ""} by ` +
        `${item.from_agent || "?"} → ${item.status_after || "?"}`;
      if (item.verification) {
        text += item.verification.passed ? " · 验收通过" : " · 验收不通过";
      }
      if (item.result && item.result.summary) {
        text += ` · ${item.result.summary}`;
      }
      const base = [
        item.created_at || "",
        item.event_type || "",
        item.from_agent || "",
        item.status_after || "",
      ].join("|");
      const occurrence = seen.get(base) || 0;
      seen.set(base, occurrence + 1);
      return {
        key: `exec:${base}:${occurrence}`,
        text,
        empty: false,
      };
    });
  }

  function renderExecutions(data) {
    const items = data.executions || [];
    if (!view.executions.built) {
      els.executions.replaceChildren();
      els.executions.appendChild(el("div", "section-title", "执行历史"));
      view.executions.list = el("div", "execution-list");
      els.executions.appendChild(view.executions.list);
      view.executions.built = true;
    }
    syncKeyedChildren(
      view.executions.list,
      view.executions.nodes,
      executionRows(items),
      (item) => el("div", item.empty ? "empty" : "file-row", ""),
      (node, item) => setText(node, item.text),
    );
  }

  function buildLiveNode() {
    if (!els.live) return null;
    els.live.replaceChildren();
    const title = el("div", "section-title", "实时输出");
    const head = el("div", "live-head");
    const who = el("span", "live-who", "");
    const status = el("span", "badge", "");
    head.append(who, status);
    const makeSection = (labelText, preClass) => {
      const wrap = el("div", "live-section");
      wrap.appendChild(el("div", "thinking-label", labelText));
      const pre = el("pre", preClass, "");
      wrap.appendChild(pre);
      return { wrap, pre };
    };
    const reasoning = makeSection(
      "思考（模型推理）", "thinking live-pre");
    const content = makeSection("输出（生成中）", "live-pre");
    const toolsWrap = el("div", "live-section");
    toolsWrap.appendChild(el("div", "thinking-label", "工具调用"));
    const toolsList = el("div", "live-tools");
    toolsWrap.appendChild(toolsList);
    els.live.append(
      title, head,
      reasoning.wrap, content.wrap, toolsWrap);
    return {
      who, status,
      reasoningWrap: reasoning.wrap,
      reasoningPre: reasoning.pre,
      contentWrap: content.wrap,
      contentPre: content.pre,
      toolsWrap, toolsList, toolsSig: "",
    };
  }

  function renderLiveStream(stream) {
    if (!els.live) return;
    if (!view.live.built) {
      view.live.node = buildLiveNode();
      view.live.built = true;
    }
    const node = view.live.node;
    if (!node) return;
    if (!stream || typeof stream !== "object") {
      els.live.hidden = true;
      return;
    }
    els.live.hidden = false;
    const agent = stream.agent_name
      ? `${stream.agent_name}（${stream.agent_id || "?"}）`
      : (stream.agent_id || "Agent");
    setText(node.who, [agent, stream.title || ""].filter(Boolean).join(" · "));
    const parts = [];
    if (stream.status === "continuing") {
      parts.push("截断续写中");
    } else if (stream.status === "tool") {
      parts.push("调用工具中");
    } else {
      parts.push("生成中");
    }
    if (Number(stream.continuation) > 0) {
      parts.push(`续写 ${stream.continuation}`);
    }
    if (stream.reasoning_truncated) {
      const total = Number(stream.reasoning_chars || 0)
        || String(stream.reasoning || "").length;
      parts.push(`思考仅显示最近内容（共 ${total} 字符）`);
    }
    if (stream.content_truncated) {
      const total = Number(stream.content_chars || 0)
        || String(stream.content || "").length;
      parts.push(`输出仅显示最近内容（共 ${total} 字符）`);
    }
    setText(node.status, parts.join(" · "));
    const reasoning = String(stream.reasoning || "");
    if (node.reasoningPre.textContent !== reasoning) {
      node.reasoningPre.textContent = clip(reasoning);
      node.reasoningPre.scrollTop = node.reasoningPre.scrollHeight;
    }
    node.reasoningWrap.hidden = !reasoning;
    const content = String(stream.content || "");
    if (node.contentPre.textContent !== content) {
      node.contentPre.textContent = clip(content);
      node.contentPre.scrollTop = node.contentPre.scrollHeight;
    }
    node.contentWrap.hidden = !content;
    const tools = Array.isArray(stream.tool_calls)
      ? stream.tool_calls : [];
    const sig = JSON.stringify(tools);
    if (node.toolsSig !== sig) {
      node.toolsSig = sig;
      node.toolsList.replaceChildren();
      tools.forEach((tool) => {
        const status = tool.status === "done"
          ? (tool.ok === false ? "失败" : "完成")
          : (tool.status === "error" ? "失败"
            : (tool.status === "running" ? "执行中" : "生成中"));
        const args = String(tool.arguments || "");
        node.toolsList.appendChild(el(
          "div", "live-tool",
          `${tool.name || "tool"} · ${status}` +
            (args ? ` · ${args.slice(0, 300)}` : "")));
      });
    }
    node.toolsWrap.hidden = !tools.length;
  }

  function handleAgentStreamsEvent(payload) {
    const streams = (
      payload && Array.isArray(payload.streams) ? payload.streams : []);
    const mine = streams.find(
      (item) => String(item.task_id || "") === taskId) || null;
    const wasActive = !!view.liveStream;
    view.liveStream = mine;
    renderLiveStream(mine);
    if (wasActive && !mine) scheduleLoad();
  }

  function render(data) {
    const task = data.task || {};
    document.title = `AIEOS · ${task.task_id || taskId}`;
    const previousViewport = captureViewportSnapshot();
    const wasAtBottom = view.hasRendered && isNearBottom();
    view.newRounds = 0;

    const taskStatus = task.status || "?";
    const jobStatus = data.job ? data.job.status : "";
    setText(els.status, (
      jobStatus && jobStatus !== taskStatus
        ? `${taskStatus} · ${jobStatus}`
        : taskStatus
    ));
    renderMeta(data);
    const streams = Array.isArray(data.streams) ? data.streams : [];
    view.liveStream = streams[0] || null;
    renderLiveStream(view.liveStream);
    renderPrompt(data);
    renderTimeline(data);
    renderDiscussion(data);
    renderMemory(data);
    renderLLM(data);
    renderEnvironmentRequests(data);
    renderExecutions(data);

    if (view.hasRendered) {
      const added = view.newRounds;
      if (added > 0 && wasAtBottom) {
        hideNewContentPill();
        scrollToLatest();
      } else {
        restoreViewportSnapshot(previousViewport);
        if (added > 0) showNewContentPill(added);
      }
    } else {
      view.hasRendered = true;
    }
  }

  async function load() {
    if (!taskId) {
      setText(els.status, "缺少 task_id");
      if (!els.timeline.childElementCount) {
        els.timeline.appendChild(el("div", "empty", "URL 里没有 task_id。"));
      }
      return;
    }
    try {
      const response = await fetch(
        `/api/task/${encodeURIComponent(taskId)}`,
        { cache: "no-store" },
      );
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }
      const data = await response.json();
      const signature = JSON.stringify(data);
      // 有选区时不要把整页 DOM 换掉；选区清掉后下一次轮询再补渲染。
      const selecting = hasActiveTextSelection();
      if (signature !== lastSignature && !selecting) {
        lastSignature = signature;
        render(data);
      }
      const status = data.task && data.task.status;
      const jobStatus = data.job && data.job.status;
      const jobRunning = jobStatus && !TERMINAL.has(jobStatus) &&
        !["DIRECT_REPLY", "CLARIFY"].includes(jobStatus);
      const jobEnded = jobStatus && TERMINAL.has(jobStatus);
      if (!selecting && (jobEnded || (TERMINAL.has(status) && !jobRunning))) {
        if (!els.status.textContent.endsWith(" · 已结束")) {
          els.status.textContent += " · 已结束";
        }
        clearInterval(timer);
        timer = 0;
      }
    } catch (error) {
      setText(els.status, `读取失败：${error.message}`);
    }
  }

  function scheduleLoad() {
    if (eventTimer) return;
    eventTimer = window.setTimeout(() => {
      eventTimer = 0;
      load();
    }, 80);
  }

  function setupTaskEvents() {
    const desktop = window.aieosDesktop;
    if (desktop && typeof desktop.onEngineEvent === "function") {
      try {
        desktop.onEngineEvent((payload) => {
          const eventName = payload && payload.event;
          if (eventName === "agent_streams") {
            handleAgentStreamsEvent(payload.data || {});
            return;
          }
          if (eventName !== "snapshot" && eventName !== "change") return;
          scheduleLoad();
        });
        return true;
      } catch (_error) { /* fall through */ }
    }
    if (typeof window.EventSource === "function") {
      try {
        const source = new EventSource("/api/events");
        const handler = () => scheduleLoad();
        source.addEventListener("snapshot", handler);
        source.addEventListener("change", handler);
        source.addEventListener("agent_streams", (event) => {
          let payload = null;
          try {
            payload = JSON.parse(event.data || "{}");
          } catch (_error) {
            payload = null;
          }
          handleAgentStreamsEvent(payload || {});
        });
        window.addEventListener("beforeunload", () => {
          try { source.close(); } catch (_error) { /* ignore */ }
        });
        return true;
      } catch (_error) { /* fall through */ }
    }
    return false;
  }

  if (els.newContent) {
    els.newContent.addEventListener("click", () => {
      scrollToLatest();
      hideNewContentPill();
    });
  }
  window.addEventListener("scroll", () => {
    if (view.pendingNewRounds && isNearBottom()) hideNewContentPill();
  }, { passive: true });

  if (!taskId) {
    setText(els.status, "缺少 task_id");
    els.timeline.appendChild(el("div", "empty", "URL 里没有 task_id。"));
    return;
  }
  const eventDriven = setupTaskEvents();
  timer = setInterval(load, eventDriven ? 5000 : 2000);
  load();
})();
