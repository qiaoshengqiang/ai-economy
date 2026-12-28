(() => {
  "use strict";
  const threadsEl = document.getElementById("forum-threads");
  const detailEl = document.getElementById("forum-detail");
  const tabsEl = document.getElementById("forum-tabs");
  let board = "life";
  let activeThread = "";
  let loading = false;

  function block(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function boardLabel(value) {
    return value === "work" ? "工作区" : "生活区";
  }

  function threadStatusText(thread) {
    const status = String(thread.status || "");
    const parts = [status === "open" ? "开放" : status === "paused" ? "已暂停" : status === "closed" ? "已关闭" : status];
    if (thread.task_id) {
      parts.push(`任务 ${thread.task_id}` + (thread.task_status ? `（${thread.task_status}）` : ""));
    }
    if (status !== "open") parts.push("只读");
    return parts.filter(Boolean).join(" · ");
  }

  async function loadThread(id) {
    activeThread = String(id || "");
    const res = await fetch(`/api/forum/thread?thread_id=${encodeURIComponent(activeThread)}`);
    const data = await res.json();
    detailEl.textContent = "";
    if (!data.ok) {
      detailEl.appendChild(block("div", "empty", data.error || "加载失败"));
      return;
    }
    const thread = data.thread || {};
    detailEl.appendChild(block("div", "section-title",
      `${thread.title || activeThread} · ${boardLabel(thread.board)} · ${threadStatusText(thread)}`));
    if (!data.posts || !data.posts.length) {
      detailEl.appendChild(block("div", "empty", "还没有帖子"));
      return;
    }
    (data.posts || []).forEach((post) => {
      const mentions = (post.mentions || []).length
        ? ` @ ${post.mentions.join(", ")}` : "";
      const card = block("div", "forum-post");
      card.appendChild(block("div", "forum-post-meta",
        `#${post.seq} · ${post.author_agent}${mentions}`));
      card.appendChild(block("div", "forum-post-body", post.content || ""));
      detailEl.appendChild(card);
    });
  }

  function renderThreads(threads) {
    threadsEl.textContent = "";
    threadsEl.appendChild(block("div", "section-title",
      board === "life" ? "生活区主题（Agent 可以主动查看、回帖、发新主题）"
        : "工作区任务讨论（暂停/关闭后只读）"));
    if (!threads.length) {
      threadsEl.appendChild(block("div", "empty",
        board === "life" ? "还没有生活区主题" : "还没有任务讨论"));
      return;
    }
    threads.forEach((thread) => {
      const row = block("button", "file-row forum-thread-row" +
        (thread.thread_id === activeThread ? " active" : ""),
        `${thread.title || thread.thread_id} · ${thread.owner_agent || ""}`);
      row.type = "button";
      const meta = block("div", "forum-thread-meta", threadStatusText(thread));
      row.appendChild(meta);
      row.addEventListener("click", () => {
        loadThread(thread.thread_id);
        renderThreads(threads);
      });
      threadsEl.appendChild(row);
    });
  }

  async function load() {
    if (loading) return;
    loading = true;
    try {
      const res = await fetch(`/api/forum?board=${encodeURIComponent(board)}`);
      const data = await res.json();
      renderThreads(data.threads || []);
    } catch (error) {
      threadsEl.textContent = "";
      threadsEl.appendChild(block("div", "empty", `读取失败：${error.message}`));
    } finally {
      loading = false;
    }
  }

  if (tabsEl) {
    tabsEl.addEventListener("click", (event) => {
      const button = event.target.closest("[data-board]");
      if (!button) return;
      board = String(button.dataset.board || "life");
      tabsEl.querySelectorAll("[data-board]").forEach((node) => {
        node.classList.toggle("active", node === button);
      });
      activeThread = "";
      detailEl.textContent = "";
      load();
    });
  }
  load();
  setInterval(load, 4000);
})();
