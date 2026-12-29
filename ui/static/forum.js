(() => {
  "use strict";
  const threadsEl = document.getElementById("forum-threads");
  const detailEl = document.getElementById("forum-detail");
  const tabsEl = document.getElementById("forum-tabs");
  const captionEl = document.getElementById("forum-list-caption");
  const detailTitleEl = document.getElementById("forum-detail-title");
  const detailMetaEl = document.getElementById("forum-detail-meta");
  const listScrollEl = threadsEl ? threadsEl.parentElement : null;

  let board = "life";
  let activeThread = "";
  let loadingList = false;
  let listLoaded = false;
  let detailRequestSeq = 0;
  let detailInitialized = false;
  let lastSeq = 0;
  let currentPosts = [];
  let threadsById = new Map();
  const rowById = new Map();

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
    const parts = [
      status === "open" ? "开放"
        : status === "paused" ? "已暂停"
          : status === "closed" ? "已关闭" : status,
    ];
    if (thread.task_id) {
      parts.push(`任务 ${thread.task_id}` +
        (thread.task_status ? `（${thread.task_status}）` : ""));
    }
    if (status !== "open") parts.push("只读");
    return parts.filter(Boolean).join(" · ");
  }

  function threadMetaText(thread) {
    const parts = [threadStatusText(thread)];
    if (thread.post_count != null && thread.max_posts != null) {
      parts.push(`帖子 ${thread.post_count}/${thread.max_posts}`);
    }
    return parts.filter(Boolean).join(" · ");
  }

  function setBoardChrome() {
    if (captionEl) {
      captionEl.textContent = board === "life"
        ? "生活区主题（Agent 可以主动查看、回帖、发新主题）"
        : "工作区任务讨论（暂停/关闭后只读）";
    }
  }

  function showDetailPlaceholder() {
    if (detailTitleEl) detailTitleEl.textContent = "请选择左侧主题";
    if (detailMetaEl) detailMetaEl.textContent = "";
    if (!detailEl) return;
    detailEl.textContent = "";
    detailEl.appendChild(block("div", "empty", "请选择左侧主题查看帖子"));
  }

  function postCard(post) {
    const mentions = (post.mentions || []).length
      ? ` @ ${post.mentions.join(", ")}` : "";
    const card = block("div", "forum-post");
    card.dataset.seq = String(post.seq || "");
    card.appendChild(block("div", "forum-post-meta",
      `#${post.seq} · ${post.author_agent}${mentions}`));
    const raw = post.content || "";
    const body = block("div", "forum-post-body md");
    if (window.AIEOSMarkdown && typeof window.AIEOSMarkdown.render === "function") {
      try {
        body.innerHTML = window.AIEOSMarkdown.render(raw);
      } catch (error) {
        body.classList.remove("md");
        body.textContent = raw;
      }
    } else {
      body.classList.remove("md");
      body.textContent = raw;
    }
    card.appendChild(body);
    return card;
  }

  function updateDetailHead(thread, data) {
    const title = String(thread.title || activeThread || "");
    const total = data.post_count != null
      ? data.post_count
      : (thread.post_count != null ? thread.post_count : currentPosts.length);
    const max = data.max_posts != null
      ? data.max_posts
      : (thread.max_posts != null ? thread.max_posts : "");
    const metaParts = [
      boardLabel(thread.board || (thread.scope === "task" ? "work" : board)),
      threadStatusText(thread),
      max !== "" ? `帖子 ${total}/${max}` : `帖子 ${total}`,
    ].filter(Boolean);
    if (detailTitleEl && detailTitleEl.textContent !== title) {
      detailTitleEl.textContent = title;
    }
    const metaText = metaParts.join(" · ");
    if (detailMetaEl && detailMetaEl.textContent !== metaText) {
      detailMetaEl.textContent = metaText;
    }
  }

  async function loadDetail(threadId, { initial = false } = {}) {
    const id = String(threadId || "");
    if (!id) return;
    const requestSeq = ++detailRequestSeq;
    let data;
    try {
      const res = await fetch(
        `/api/forum/thread?thread_id=${encodeURIComponent(id)}`);
      data = await res.json();
    } catch (error) {
      if (requestSeq !== detailRequestSeq || activeThread !== id) return;
      if (initial) {
        if (detailEl) {
          detailEl.textContent = "";
          detailEl.appendChild(block("div", "empty",
            `读取失败：${error.message}`));
        }
      }
      return;
    }
    if (requestSeq !== detailRequestSeq || activeThread !== id) return;

    if (!data.ok) {
      if (!initial) return;
      if (detailTitleEl) detailTitleEl.textContent = activeThread || "读取失败";
      if (detailMetaEl) detailMetaEl.textContent = "";
      if (detailEl) {
        detailEl.textContent = "";
        detailEl.appendChild(block("div", "empty",
          data.error || "加载失败"));
      }
      lastSeq = 0;
      detailInitialized = false;
      currentPosts = [];
      return;
    }

    const thread = data.thread || {};
    updateDetailHead(thread, data);
    const posts = Array.isArray(data.posts) ? data.posts : [];

    if (initial || !detailInitialized) {
      if (detailEl) {
        detailEl.textContent = "";
        if (!posts.length) {
          detailEl.appendChild(block("div", "empty", "还没有帖子"));
        } else {
          posts.forEach((post) => detailEl.appendChild(postCard(post)));
        }
      }
      currentPosts = posts.slice();
      lastSeq = posts.reduce(
        (max, item) => Math.max(max, Number(item.seq) || 0), 0);
      detailInitialized = true;
      return;
    }

    // 轮询刷新：只追加新帖子，不重建已有卡片，不改变滚动位置。
    const fresh = posts.filter(
      (item) => (Number(item.seq) || 0) > lastSeq);
    if (!fresh.length) return;
    if (detailEl) {
      const empty = detailEl.querySelector(".empty");
      if (empty) empty.remove();
      fresh.forEach((post) => detailEl.appendChild(postCard(post)));
    }
    currentPosts = currentPosts.concat(fresh);
    lastSeq = fresh.reduce(
      (max, item) => Math.max(max, Number(item.seq) || 0), lastSeq);
  }

  async function selectThread(threadId) {
    const id = String(threadId || "");
    if (!id) return;
    activeThread = id;
    detailRequestSeq += 1;
    detailInitialized = false;
    lastSeq = 0;
    currentPosts = [];
    rowById.forEach((row, rowId) => {
      row.classList.toggle("active", rowId === activeThread);
    });
    if (detailTitleEl) detailTitleEl.textContent = "正在读取主题…";
    if (detailMetaEl) detailMetaEl.textContent = "";
    if (detailEl) {
      detailEl.textContent = "";
      detailEl.appendChild(block("div", "detail-empty", "正在读取帖子…"));
    }
    await loadDetail(id, { initial: true });
  }

  function createThreadRow(thread) {
    const row = block("button", "file-row forum-thread-row");
    row.type = "button";
    row.dataset.threadId = String(thread.thread_id || "");
    const title = block("span", "forum-thread-title");
    const meta = block("div", "forum-thread-meta");
    row.appendChild(title);
    row.appendChild(meta);
    row.addEventListener("click", () => {
      selectThread(row.dataset.threadId || "");
    });
    return row;
  }

  function updateThreadRow(row, thread) {
    const titleText = `${thread.title || thread.thread_id || ""} · ${thread.owner_agent || ""}`;
    const title = row.querySelector(".forum-thread-title");
    if (title && title.textContent !== titleText) title.textContent = titleText;
    const meta = row.querySelector(".forum-thread-meta");
    const metaText = threadMetaText(thread);
    if (meta && meta.textContent !== metaText) meta.textContent = metaText;
    row.classList.toggle("active",
      String(thread.thread_id || "") === activeThread);
  }

  function renderThreads(threads, { reset = false } = {}) {
    if (!threadsEl) return;
    setBoardChrome();
    threadsById = new Map();
    threads.forEach((thread) => {
      const id = String(thread.thread_id || "");
      if (id) threadsById.set(id, thread);
    });

    if (reset) {
      rowById.forEach((row) => row.remove());
      rowById.clear();
    }
    for (const [id, row] of Array.from(rowById.entries())) {
      if (!threadsById.has(id)) {
        row.remove();
        rowById.delete(id);
      }
    }

    const existingEmpty = threadsEl.querySelector(".forum-list-empty");
    if (!threads.length) {
      if (!existingEmpty) {
        threadsEl.appendChild(block("div", "empty forum-list-empty",
          board === "life" ? "还没有生活区主题" : "还没有任务讨论"));
      }
      return;
    }
    if (existingEmpty) existingEmpty.remove();

    const beforeHeight = listScrollEl ? listScrollEl.scrollHeight : 0;
    const beforeTop = listScrollEl ? listScrollEl.scrollTop : 0;
    const newRows = [];
    threads.forEach((thread, index) => {
      const id = String(thread.thread_id || "");
      if (!id) return;
      let row = rowById.get(id);
      if (!row) {
        row = createThreadRow(thread);
        rowById.set(id, row);
        newRows.push({ row, index });
      }
      updateThreadRow(row, thread);
    });
    // 新主题插到顶部，已有行原地更新，避免重排导致正在看的列表跳动。
    newRows.sort((a, b) => a.index - b.index);
    const firstRow = threadsEl.querySelector(".forum-thread-row");
    newRows.forEach(({ row }) => {
      if (firstRow) threadsEl.insertBefore(row, firstRow);
      else threadsEl.appendChild(row);
    });
    if (!listScrollEl) return;
    const addedHeight = listScrollEl.scrollHeight - beforeHeight;
    if (reset) {
      listScrollEl.scrollTop = 0;
    } else if (beforeTop > 0 && addedHeight > 0) {
      listScrollEl.scrollTop = beforeTop + addedHeight;
    } else {
      listScrollEl.scrollTop = beforeTop;
    }
  }

  async function loadThreads({ reset = false, silent = false } = {}) {
    if (loadingList || !threadsEl) return;
    loadingList = true;
    if (reset) listLoaded = false;
    try {
      const res = await fetch(`/api/forum?board=${encodeURIComponent(board)}`);
      const data = await res.json();
      renderThreads(data.threads || [], { reset: reset || !listLoaded });
      listLoaded = true;
    } catch (error) {
      if (!silent && !listLoaded) {
        threadsEl.textContent = "";
        threadsEl.appendChild(block("div", "empty",
          `读取失败：${error.message}`));
      }
    } finally {
      loadingList = false;
    }
  }

  async function refresh() {
    if (document.hidden) return;
    await loadThreads({ silent: true });
    if (activeThread) {
      await loadDetail(activeThread, { initial: false });
    }
  }

  if (tabsEl) {
    tabsEl.addEventListener("click", (event) => {
      const button = event.target.closest("[data-board]");
      if (!button) return;
      const nextBoard = String(button.dataset.board || "life");
      if (nextBoard === board) return;
      board = nextBoard;
      tabsEl.querySelectorAll("[data-board]").forEach((node) => {
        node.classList.toggle("active", node === button);
      });
      activeThread = "";
      detailRequestSeq += 1;
      detailInitialized = false;
      lastSeq = 0;
      currentPosts = [];
      rowById.forEach((row) => row.classList.remove("active"));
      if (listScrollEl) listScrollEl.scrollTop = 0;
      showDetailPlaceholder();
      loadThreads({ reset: true });
    });
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh();
  });

  setBoardChrome();
  showDetailPlaceholder();
  loadThreads();
  setInterval(refresh, 4000);
})();
