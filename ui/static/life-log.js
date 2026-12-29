(() => {
  "use strict";
  const root = document.getElementById("life-log-root");
  const dateEl = document.getElementById("life-log-date");
  const agentEl = document.getElementById("life-log-agent");
  const triggerEl = document.getElementById("life-log-trigger");
  const refreshBtn = document.getElementById("life-log-refresh");
  const viewer = document.getElementById("life-log-viewer");
  const viewerTitle = document.getElementById("life-log-viewer-title");
  const viewerTabs = document.getElementById("life-log-viewer-tabs");
  const viewerBody = document.getElementById("life-log-viewer-body");
  const viewerClose = document.getElementById("life-log-viewer-close");
  const TRIGGER_LABELS = {
    life_cycle: "周期唤醒",
    message: "收到消息",
    discussion: "讨论唤醒",
    alarm: "普通闹钟",
  };
  const OUTCOME_LABELS = {
    replied: "有动作/回复",
    no_notify: "无动作",
    notified: "已动作",
    dispatched: "已派发",
    skipped_busy: "忙碌跳过",
    cancelled: "已取消",
    interrupted: "已中断",
    rejected: "已拒绝",
    failed: "失败",
    no_op: "无动作",
  };
  let selectedRun = "";
  let currentDetail = null;
  let currentTab = "overview";
  let detailRequestSeq = 0;

  function block(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function sortRunsNewestFirst(runs) {
    return (runs || []).slice().sort((a, b) => {
      const aTime = new Date(a && a.started_at || 0).getTime();
      const bTime = new Date(b && b.started_at || 0).getTime();
      if (aTime !== bTime) return bTime - aTime;
      return String(b && b.run_id || "").localeCompare(
        String(a && a.run_id || ""));
    });
  }

  function timeText(value) {
    const text = String(value || "");
    if (!text) return "—";
    const parsed = new Date(text);
    if (Number.isNaN(parsed.getTime())) return text;
    const pad = (n) => String(n).padStart(2, "0");
    return `${pad(parsed.getHours())}:${pad(parsed.getMinutes())}:${pad(parsed.getSeconds())}`;
  }

  function fullTime(value) {
    const text = String(value || "");
    if (!text) return "—";
    const parsed = new Date(text);
    if (Number.isNaN(parsed.getTime())) return text;
    const pad = (n) => String(n).padStart(2, "0");
    return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())} `
      + `${pad(parsed.getHours())}:${pad(parsed.getMinutes())}:${pad(parsed.getSeconds())}`;
  }

  function durationText(startedAt, finishedAt) {
    if (!startedAt || !finishedAt) return "";
    const start = new Date(startedAt).getTime();
    const end = new Date(finishedAt).getTime();
    if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return "";
    const ms = end - start;
    if (ms < 1000) return `${ms}ms`;
    if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
    return `${Math.floor(ms / 60000)}m ${Math.round((ms % 60000) / 1000)}s`;
  }

  function summaryLine(summary) {
    const s = summary || {};
    return `唤醒 ${s.runs || 0} 次 · 回帖 ${s.posts || 0} · 新主题 ${s.threads_created || 0}`
      + ` · 消息 ${s.messages_sent || 0} · 设置唤醒 ${s.wake_set || 0}`
      + ` · tokens ${s.tokens || 0} · AIC ${Number(s.cost_ai || 0).toFixed(6)}`;
  }

  function deriveActionSummary(run) {
    if (run && run.action_summary) return String(run.action_summary);
    const actions = (run && run.actions) || [];
    const okParts = actions
      .filter((item) => item && item.ok)
      .map((item) => item.summary || item.type || "")
      .filter(Boolean);
    if (okParts.length) return okParts.join("；");
    if (actions.length) return "动作失败";
    const reads = (run && run.reads) || [];
    if (reads.length) return `读取 ${reads.length} 项`;
    if (run && (run.outcome === "no_notify" || run.outcome === "no_op")) {
      return "无动作";
    }
    return (run && run.stop_reason) || OUTCOME_LABELS[run && run.outcome]
      || (run && run.outcome) || "无动作";
  }

  async function copyText(text) {
    const value = String(text || "");
    if (!value) return false;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      try {
        await navigator.clipboard.writeText(value);
        return true;
      } catch (_error) { /* fallback */ }
    }
    try {
      const area = document.createElement("textarea");
      area.value = value;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.left = "-9999px";
      area.style.top = "0";
      document.body.appendChild(area);
      area.select();
      const ok = document.execCommand("copy");
      area.remove();
      return !!ok;
    } catch (_error) {
      return false;
    }
  }

  function copyButton(text, label = "复制") {
    const button = block("button", "life-log-copy-btn", label);
    button.type = "button";
    button.addEventListener("click", async (event) => {
      event.stopPropagation();
      const ok = await copyText(text);
      const old = button.textContent;
      button.textContent = ok ? "已复制" : "复制失败";
      window.setTimeout(() => { button.textContent = old; }, 1200);
    });
    return button;
  }

  function stringify(value) {
    try {
      return JSON.stringify(value, null, 2);
    } catch (_error) {
      return String(value);
    }
  }

  function prettyValue(value) {
    if (value == null) return "";
    if (typeof value === "string") return value;
    return stringify(value);
  }

  function eventTarget(event) {
    const params = (event && event.params) || {};
    const value = params.thread_id || params.path || params.query
      || params.url || params.to || params.task_id || params.entry_id
      || params.agent_id || "";
    return String(value || "");
  }

  function eventSummary(event) {
    const kind = String((event && event.kind) || "");
    const type = String((event && (event.type || event.phase)) || kind || "事件");
    const mark = event && event.ok === false ? "✗" : "✓";
    const target = eventTarget(event);
    const targetText = target ? ` · ${target}` : "";
    if (kind === "read") return `${mark} 读取 ${type}${targetText}`;
    if (kind === "action") return `${mark} 动作 ${type}${targetText}`;
    return `${mark} ${type}${targetText}`;
  }

  function normalizeTrace(detail, topLevelTrace) {
    const rawTrace = (Array.isArray(topLevelTrace) && topLevelTrace.length)
      ? topLevelTrace
      : detail.trace;
    if (Array.isArray(rawTrace) && rawTrace.length) {
      return rawTrace.map((event, index) => ({
        ...(event && typeof event === "object" ? event : { value: event }),
        seq: event && event.seq != null ? event.seq : index + 1,
      }));
    }
    // 旧记录兼容：把现有 raw_output / reads / actions 组装成伪 trace。
    const events = [];
    if (detail.raw_output || detail.reply) {
      events.push({
        seq: events.length + 1,
        kind: "llm",
        content: String(detail.raw_output || detail.reply || ""),
        reasoning: "",
        finish_reason: "",
        tokens: detail.tokens || 0,
        cost_ai: detail.cost_ai || 0,
        model: detail.model || "",
        provider: detail.provider || "",
        parsed: !!detail.parsed,
        error: (detail.errors || []).join("; "),
        legacy: true,
      });
    }
    (detail.reads || []).forEach((item) => {
      events.push({
        seq: events.length + 1,
        kind: "read",
        type: item && item.type,
        ok: item && item.ok,
        output: item && item.output,
        error: item && item.error,
        params: (item && item.parameters) || {},
        legacy: true,
      });
    });
    (detail.actions || []).forEach((item) => {
      events.push({
        seq: events.length + 1,
        kind: "action",
        type: item && item.type,
        ok: item && item.ok,
        output: item && item.output,
        error: item && item.error,
        params: (item && item.parameters) || {},
        legacy: true,
      });
    });
    return events;
  }

  function renderValueBlock(label, value, className = "") {
    if (value === undefined || value === null || value === "") return null;
    const wrap = block("div", "life-log-field");
    const head = block("div", "life-log-field-head");
    const text = prettyValue(value);
    head.appendChild(block("span", "life-log-field-label", label));
    head.appendChild(copyButton(text));
    wrap.appendChild(head);
    wrap.appendChild(block("pre", `life-log-json ${className}`.trim(), text));
    return wrap;
  }

  function renderTraceEvent(event) {
    const details = document.createElement("details");
    details.className = "life-log-event";
    const kind = String(event.kind || "event");
    if (kind === "llm") details.open = true;
    if (event.ok === false) details.open = true;
    const summary = document.createElement("summary");
    summary.className = "life-log-event-summary";
    if (kind === "llm") {
      const parts = [`#${event.seq || "?"} LLM`];
      if (event.model || event.provider) {
        parts.push([event.provider, event.model].filter(Boolean).join(" / "));
      }
      if (event.finish_reason) parts.push(`finish=${event.finish_reason}`);
      if (event.tokens != null) parts.push(`${event.tokens} tokens`);
      if (event.latency_ms != null) parts.push(`${event.latency_ms}ms`);
      if (event.parsed) parts.push("JSON");
      if (event.error) parts.push(`错误：${event.error}`);
      summary.textContent = parts.join(" · ");
    } else {
      summary.textContent = `#${event.seq || "?"} ${eventSummary(event)}`;
    }
    details.appendChild(summary);

    const body = block("div", "life-log-event-body");
    if (kind === "llm") {
      if (event.reasoning) {
        body.appendChild(renderValueBlock("reasoning / 思考", event.reasoning));
      }
      if (event.content !== undefined && event.content !== null) {
        body.appendChild(renderValueBlock(
          "content / 原始输出",
          String(event.content || "（空）"),
        ));
      }
      const meta = [
        event.call_id ? `call_id: ${event.call_id}` : "",
        event.input_tokens != null ? `input: ${event.input_tokens}` : "",
        event.output_tokens != null ? `output: ${event.output_tokens}` : "",
        event.cost_ai != null ? `AIC: ${Number(event.cost_ai).toFixed(6)}` : "",
        event.latency_ms != null ? `延迟: ${event.latency_ms}ms` : "",
        event.error ? `错误: ${event.error}` : "",
      ].filter(Boolean);
      if (meta.length) {
        body.appendChild(block("div", "life-log-detail-meta", meta.join(" · ")));
      }
    } else {
      if (event.params && Object.keys(event.params).length) {
        body.appendChild(renderValueBlock("参数", event.params));
      }
      if (event.output !== undefined && event.output !== null
          && event.output !== "") {
        body.appendChild(renderValueBlock("结果", event.output));
      }
      if (event.error) {
        body.appendChild(renderValueBlock("错误", String(event.error), "error-text"));
      }
      if (!body.childElementCount) {
        body.appendChild(block("div", "detail-empty", "（没有更多详情）"));
      }
    }
    details.appendChild(body);
    return details;
  }

  function renderOverview(activity, detail, trace) {
    const box = block("div", "life-log-overview");
    const llmCount = trace.filter((e) => e.kind === "llm").length;
    const readCount = trace.filter((e) => e.kind === "read").length;
    const actionCount = trace.filter((e) => e.kind === "action").length;
    const rows = [
      ["run_id", activity.run_id || "—"],
      ["agent", activity.agent_id || "—"],
      ["trigger", TRIGGER_LABELS[currentDetailTrigger()] || currentDetailTrigger() || "—"],
      ["outcome", OUTCOME_LABELS[activity.outcome] || activity.outcome || "—"],
      ["开始", fullTime(activity.started_at)],
      ["结束", fullTime(activity.finished_at)],
      ["耗时", durationText(activity.started_at, activity.finished_at) || "—"],
      ["alarm", detail.alarm_id || "—"],
      ["model", detail.model || "—"],
      ["provider", detail.provider || "—"],
      ["tokens", String(detail.tokens || 0)],
      ["AIC", Number(detail.cost_ai || 0).toFixed(6)],
      ["stop_reason", detail.stop_reason || "—"],
      ["trace", `LLM ${llmCount} · 读取 ${readCount} · 动作 ${actionCount}`],
    ];
    const meta = block("dl", "life-log-viewer-meta");
    rows.forEach(([key, value]) => {
      const wrap = block("div", "");
      wrap.appendChild(block("dt", "", key));
      wrap.appendChild(block("dd", "", value));
      meta.appendChild(wrap);
    });
    box.appendChild(meta);
    if (activity.task_ids && activity.task_ids.length) {
      box.appendChild(block("div", "life-log-detail-meta",
        `tasks: ${activity.task_ids.join(", ")}`));
    }
    if (detail.reply) {
      box.appendChild(renderValueBlock("reply / 模型回复文本", detail.reply));
    }
    if (detail.warnings && detail.warnings.length) {
      box.appendChild(renderValueBlock("warnings", detail.warnings));
    }
    if (detail.errors && detail.errors.length) {
      box.appendChild(renderValueBlock("errors", detail.errors, "error-text"));
    }
    return box;
  }

  function renderThinking(activity, detail, trace) {
    const box = block("div", "life-log-thinking");
    const llms = trace.filter((e) => e.kind === "llm");
    if (!llms.length) {
      box.appendChild(block("div", "detail-empty", "这次唤醒没有记录模型调用输出。"));
      return box;
    }
    llms.forEach((event) => box.appendChild(renderTraceEvent(event)));
    if (detail.reply) {
      box.appendChild(renderValueBlock("最终 reply 文本", detail.reply));
    }
    return box;
  }

  function renderBehavior(activity, detail, trace) {
    const box = block("div", "life-log-behavior");
    const events = trace.filter((e) => e.kind === "read" || e.kind === "action");
    if (!events.length) {
      const reads = detail.reads || [];
      const actions = detail.actions || [];
      if (!reads.length && !actions.length) {
        box.appendChild(block("div", "detail-empty", "这次唤醒没有读取或副作用动作。"));
        return box;
      }
    }
    events.forEach((event) => box.appendChild(renderTraceEvent(event)));
    return box;
  }

  function renderRaw(activity, detail, trace) {
    const box = block("div", "life-log-raw");
    const payload = {
      activity: activity,
      trace: trace,
    };
    const head = block("div", "life-log-field-head");
    head.appendChild(block("span", "life-log-field-label", "原始日志 JSON"));
    head.appendChild(copyButton(stringify(payload), "复制原始 JSON"));
    box.appendChild(head);
    box.appendChild(block("pre", "life-log-json life-log-raw-json",
      stringify(payload)));
    return box;
  }

  function currentDetailTrigger() {
    return currentDetail ? currentDetail.trigger_kind : selectedRun;
  }

  function renderViewerBody() {
    if (!viewerBody || !currentDetail) return;
    viewerBody.textContent = "";
    const activity = currentDetail.activity || {};
    const detail = activity.detail || {};
    const trace = normalizeTrace(detail, currentDetail.trace);
    if (currentTab === "thinking") {
      viewerBody.appendChild(renderThinking(activity, detail, trace));
    } else if (currentTab === "behavior") {
      viewerBody.appendChild(renderBehavior(activity, detail, trace));
    } else if (currentTab === "raw") {
      viewerBody.appendChild(renderRaw(activity, detail, trace));
    } else {
      viewerBody.appendChild(renderOverview(activity, detail, trace));
    }
  }

  function setViewerTab(tab) {
    currentTab = ["overview", "thinking", "behavior", "raw"].includes(tab)
      ? tab : "overview";
    if (viewerTabs) {
      viewerTabs.querySelectorAll("[data-log-tab]").forEach((node) => {
        node.classList.toggle(
          "active", node.dataset.logTab === currentTab);
      });
    }
    renderViewerBody();
  }

  function markSelectedRow(runId) {
    root.querySelectorAll(".life-log-run").forEach((node) => {
      node.classList.toggle("active", node.dataset.runId === runId);
    });
  }

  async function loadDetail(runId) {
    selectedRun = String(runId || "");
    const requestId = ++detailRequestSeq;
    if (!viewer) return;
    viewer.hidden = false;
    setViewerTab("overview");
    if (viewerTitle) viewerTitle.textContent = `运行日志 · ${selectedRun}`;
    if (viewerBody) {
      viewerBody.textContent = "";
      viewerBody.appendChild(block("div", "detail-empty", "正在读取日志…"));
    }
    try {
      const res = await fetch(`/api/life-log/run/${encodeURIComponent(selectedRun)}`);
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "读取失败");
      if (requestId !== detailRequestSeq || selectedRun !== runId) return;
      currentDetail = data;
      const activity = data.activity || {};
      if (viewerTitle) {
        viewerTitle.textContent = `运行日志 · ${activity.run_id || selectedRun}`
          + ` · ${TRIGGER_LABELS[data.trigger_kind] || data.trigger_kind || ""}`;
      }
      setViewerTab(currentTab);
    } catch (error) {
      if (requestId !== detailRequestSeq) return;
      if (viewerBody) {
        viewerBody.textContent = "";
        viewerBody.appendChild(block(
          "div", "detail-empty", `读取失败：${error.message}`));
      }
    }
  }

  function closeViewer() {
    selectedRun = "";
    currentDetail = null;
    detailRequestSeq += 1;
    if (viewer) viewer.hidden = true;
    markSelectedRow("");
  }

  async function loadAgents() {
    try {
      const res = await fetch("/api/state");
      const state = await res.json();
      (state.agents || []).forEach((agent) => {
        if (!agent.agent_id) return;
        const option = document.createElement("option");
        option.value = agent.agent_id;
        option.textContent = `${agent.name || agent.agent_id}（${agent.agent_id}）`;
        agentEl.appendChild(option);
      });
    } catch (_error) { /* ignore */ }
  }

  function renderData(data) {
    root.textContent = "";
    const totals = data.totals || {};
    const head = block("div", "life-log-head");
    head.appendChild(block("div", "section-title",
      `${data.date || ""}（${data.timezone || ""}） · 全部 Agent 汇总`));
    head.appendChild(block("div", "life-log-summary", summaryLine(totals)));
    root.appendChild(head);
    const agents = data.agents || [];
    if (!agents.length) {
      root.appendChild(block("div", "empty", "当天没有生活层唤醒记录"));
      return;
    }
    agents.forEach((agent) => {
      const section = block("section", "life-log-agent");
      section.appendChild(block("div", "section-title",
        `${agent.name || agent.agent_id}（${agent.agent_id}） · ${summaryLine(agent.summary)}`));
      sortRunsNewestFirst(agent.runs).forEach((run) => {
        const row = block("div", "life-log-run" + (selectedRun === run.run_id ? " active" : ""));
        row.tabIndex = 0;
        row.setAttribute("role", "button");
        row.dataset.runId = String(run.run_id || "");
        const top = block("div", "life-log-run-top");
        top.appendChild(block("span", "activity-time", timeText(run.started_at)));
        top.appendChild(block("span", "activity-kind",
          TRIGGER_LABELS[run.trigger_kind] || run.trigger_kind || "唤醒"));
        top.appendChild(block("span", "activity-outcome",
          OUTCOME_LABELS[run.outcome] || run.outcome || "—"));
        const duration = durationText(run.started_at, run.finished_at);
        const metrics = [];
        if (duration) metrics.push(duration);
        if (run.llm_calls) metrics.push(`${run.llm_calls} 次调用`);
        if (run.tokens) metrics.push(`${run.tokens} tokens`);
        if (metrics.length) {
          top.appendChild(block("span", "life-log-run-metrics", metrics.join(" · ")));
        }
        row.appendChild(top);
        const factual = deriveActionSummary(run);
        const counts = [];
        if ((run.reads || []).length) counts.push(`读取 ${run.reads.length}`);
        if ((run.actions || []).length) counts.push(`动作 ${run.actions.length}`);
        row.appendChild(block("div", "life-log-run-summary",
          factual + (counts.length ? ` · ${counts.join(" · ")}` : "")));
        if (run.warnings && run.warnings.length) {
          row.appendChild(block("div", "life-log-warning",
            "提示：" + run.warnings.slice(0, 3).join("; ")));
        }
        if (run.errors && run.errors.length) {
          row.appendChild(block("div", "life-log-error",
            "! " + run.errors.slice(0, 3).join("; ")));
        }
        const open = () => {
          markSelectedRow(run.run_id);
          loadDetail(run.run_id);
        };
        row.addEventListener("click", open);
        row.addEventListener("keydown", (event) => {
          if (event.key !== "Enter" && event.key !== " ") return;
          event.preventDefault();
          open();
        });
        section.appendChild(row);
      });
      root.appendChild(section);
    });
  }

  async function load() {
    const params = new URLSearchParams();
    if (dateEl.value) params.set("date", dateEl.value);
    if (agentEl.value && agentEl.value !== "all") params.set("agent_id", agentEl.value);
    if (triggerEl.value && triggerEl.value !== "all") params.set("trigger", triggerEl.value);
    root.textContent = "";
    root.appendChild(block("div", "detail-empty", "正在读取生活日志…"));
    try {
      const res = await fetch(`/api/life-log${params.toString() ? "?" + params.toString() : ""}`);
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "读取失败");
      if (!dateEl.value && data.date) dateEl.value = data.date;
      root.dataset.data = JSON.stringify(data);
      renderData(data);
    } catch (error) {
      root.textContent = "";
      root.appendChild(block("div", "empty", `读取失败：${error.message}`));
    }
  }

  if (viewerClose) {
    viewerClose.addEventListener("click", closeViewer);
  }
  if (viewerTabs) {
    viewerTabs.addEventListener("click", (event) => {
      const button = event.target.closest("[data-log-tab]");
      if (!button || !currentDetail) return;
      setViewerTab(button.dataset.logTab);
    });
  }
  refreshBtn.addEventListener("click", load);
  [dateEl, agentEl, triggerEl].forEach((node) => node.addEventListener("change", load));
  loadAgents().finally(load);
})();
