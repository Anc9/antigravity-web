/* Antigravity Web 远程文件在线阅读器与右侧审阅分栏模块 */
(function () {
  window.AgyModules = window.AgyModules || {};
  window.AgyModules.initViewer = function (ctx) {
    const {
      $, state, api, showToast, fmtBytes, escHtml, renderMarkdown,
      filesChangedDataMap, promptInput,
      getCurrentArtifacts, getCurrentArtifactIdx, renderArtifactView,
      browsePcDir, downloadLocalFile, updateFsSortBtn, uploadBrowserFiles,
      renderAttachments, renderModelMenu, openImageLightbox,
      closeMentionMenu, closeSlashMenu, resetAppOnLogout, selectConversation,
      loadGitStatusForActive, loadInlineDiffOrFile, loadSubagentsForActive, syncReviewModeUi,
    } = ctx;
  // --- 远程电脑文件在线阅读器（代码高亮 + 专业 Diff 按文件导航 + 无限分页续载 + 自动换行 + 行号定位） ---
  let fvState = { data: null, mdAsSource: false, wrap: window.innerWidth <= 820, activeDiffIdx: -1, loadingMore: false, reqSeq: 0, abortCtrl: null };

  function classifyDiffLine(lnText) {
    if (/^(Index:|diff --git |--- |\+\+\+ )/.test(lnText)) return "diff-file";
    if (/^={10,}$/.test(lnText.trim())) return "diff-meta";
    if (/^@@\s.*@@/.test(lnText)) return "diff-hunk";
    if (lnText.startsWith("+")) return "diff-add";
    if (lnText.startsWith("-")) return "diff-del";
    return "";
  }

  function buildCodeRowsHtml(text, vStart, lang, isDiff, hs, he) {
    const lines = String(text || "").split("\n");
    return lines.map((lnText, idx) => {
      const ln = vStart + idx;
      const isHl = hs > 0 && ln >= hs && ln <= he;
      if (isDiff) {
        const dCls = classifyDiffLine(lnText);
        return `<tr class="fv-line${dCls ? " " + dCls : ""}${isHl ? " hl" : ""}" data-ln="${ln}"><td class="fv-ln">${ln}</td><td class="fv-src">${escHtml(lnText) || " "}</td></tr>`;
      }
      const hlHtml = highlightCode(lnText, lang || "text");
      return `<tr class="fv-line${isHl ? " hl" : ""}" data-ln="${ln}"><td class="fv-ln">${ln}</td><td class="fv-src">${hlHtml || " "}</td></tr>`;
    }).join("");
  }

  async function fetchFileSlice(pathStr, offset, limit) {
    const qs = `path=${encodeURIComponent(pathStr)}&offset=${offset}&limit=${limit}`;
    const res = await fetch(`/api/fs/read?${qs}`, { credentials: "same-origin" });
    const d = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(d.error || `加载失败 (${res.status})`);
    return d;
  }

  async function loadMoreFileLines(direction, loadAll = false) {
    const data = fvState.data;
    if (!data || fvState.loadingMore) return;
    fvState.loadingMore = true;
    try {
      const wrapEl = $("fv-body").querySelector(".fv-code-wrap");
      const prevScrollTop = wrapEl ? wrapEl.scrollTop : 0;

      if (direction === "after") {
        const nextOff = (data.view_end || 0) + 1;
        const remain = Math.max(1, (data.total_lines || nextOff) - nextOff + 1);
        const reqLim = loadAll ? Math.min(remain, 8000) : 1500;
        const chunk = await fetchFileSlice(data.path, nextOff, reqLim);
        data.content = data.content ? `${data.content}\n${chunk.content}` : chunk.content;
        data.view_end = chunk.view_end;
        data.has_more_after = chunk.view_end < (data.total_lines || chunk.total_lines);
        data.truncated = data.view_start > 1 || data.has_more_after;
        renderFileViewerBody(true, prevScrollTop);
        showToast(`已加载至第 ${data.view_end} / ${data.total_lines} 行`);
      } else if (direction === "before") {
        const reqLim = loadAll ? Math.min(data.view_start - 1, 8000) : 1500;
        const nextOff = Math.max(1, data.view_start - reqLim);
        const actualLim = data.view_start - nextOff;
        const chunk = await fetchFileSlice(data.path, nextOff, actualLim);
        data.content = chunk.content ? `${chunk.content}\n${data.content}` : data.content;
        data.view_start = chunk.view_start;
        data.has_more_before = chunk.view_start > 1;
        data.truncated = data.has_more_before || data.has_more_after;
        renderFileViewerBody(true, prevScrollTop);
        showToast(`已向上加载至第 ${data.view_start} 行`);
      }
    } catch (err) {
      showToast("加载失败：" + err.message);
    } finally {
      fvState.loadingMore = false;
    }
  }

  async function selectDiffFileTab(tabIdx) {
    const data = fvState.data;
    if (!data || fvState.loadingMore) return;
    fvState.loadingMore = true;
    try {
      fvState.activeDiffIdx = tabIdx;
      const diffFiles = data.diff_files || [];
      if (tabIdx < 0) {
        // 切回全部文件视图
        const fresh = await fetchFileSlice(data.path, 1, Math.min(data.total_lines || 2500, 2500));
        fvState.data = fresh;
        renderFileViewerBody();
      } else {
        const f = diffFiles[tabIdx];
        if (!f) return;
        const span = Math.max(1, (f.end_line || f.start_line) - f.start_line + 1);
        const slice = await fetchFileSlice(data.path, f.start_line, Math.min(span, 8000));
        slice.diff_files = diffFiles;
        fvState.data = slice;
        renderFileViewerBody();
      }
    } catch (err) {
      showToast("切换文件失败：" + err.message);
    } finally {
      fvState.loadingMore = false;
    }
  }

  function renderFileViewerBody(preserveScroll = false, savedScrollTop = 0) {
    const data = fvState.data;
    const body = $("fv-body");
    const modeBtn = $("fv-mode-btn");
    const wrapBtn = $("fv-wrap-btn");
    const copyCodeBtn = $("fv-copy-code-btn");
    if (!data || !body) return;

    if (data.kind === "image") {
      modeBtn.classList.add("hidden");
      if (wrapBtn) wrapBtn.classList.add("hidden");
      copyCodeBtn.classList.add("hidden");
      body.innerHTML =
        `<div class="fv-img-stage">` +
        `<img id="fv-preview-img" src="${escHtml(data.raw_url)}" alt="${escHtml(data.name)}" decoding="async" />` +
        `<div class="msg-meta">${escHtml(data.name)} · ${fmtBytes(data.size)} · 点击图片放大</div>` +
        `</div>`;
      const pImg = $("fv-preview-img");
      if (pImg) {
        pImg.addEventListener("click", () => {
          openImageLightbox(data.raw_url, data.name || "");
        });
      }
      return;
    }

    if (data.kind === "binary") {
      modeBtn.classList.add("hidden");
      if (wrapBtn) wrapBtn.classList.add("hidden");
      copyCodeBtn.classList.add("hidden");
      body.innerHTML =
        `<div class="fv-binary-box">` +
        `<strong>📦 ${escHtml(data.name)}</strong>` +
        `<p>二进制 / 非纯文本文件（${fmtBytes(data.size)} · ${escHtml(data.mime || "binary")}）</p>` +
        `<div class="fv-binary-acts">` +
        `<a class="btn-primary sm" href="${escHtml(data.raw_url)}&download=1">安全下载到本机</a>` +
        `</div></div>`;
      return;
    }

    copyCodeBtn.classList.remove("hidden");
    const isMd = data.kind === "markdown";
    modeBtn.classList.toggle("hidden", !isMd);
    if (isMd) modeBtn.textContent = fvState.mdAsSource ? "渲染预览" : "看源码";

    const showCode = !isMd || fvState.mdAsSource;
    if (wrapBtn) {
      wrapBtn.classList.toggle("hidden", !showCode);
      wrapBtn.classList.toggle("active", fvState.wrap);
      wrapBtn.textContent = fvState.wrap ? "✓ 自动换行" : "自动换行";
    }

    const diffFiles = data.diff_files || [];
    const isDiff = data.lang === "diff" || /\.(patch|diff)$/i.test(data.name || "");
    const inSingleDiffFile = isDiff && fvState.activeDiffIdx >= 0 && diffFiles[fvState.activeDiffIdx];

    // Patch 文件目录导航条（单行横向滚动，按文件切换秒看完整改动）
    let diffNavHtml = "";
    if (isDiff && diffFiles.length > 1) {
      const allBtn = `<button type="button" class="fv-diff-tab${fvState.activeDiffIdx < 0 ? " active" : ""}" data-diff-idx="-1">全部 (${diffFiles.length} 文件 · ${data.total_lines}行)</button>`;
      const fileBtns = diffFiles.map((f, i) =>
        `<button type="button" class="fv-diff-tab${fvState.activeDiffIdx === i ? " active" : ""}" data-diff-idx="${i}" title="${escHtml(f.path)}">` +
        `<span>${escHtml(f.name)}</span>` +
        `${f.added ? `<span class="fv-diff-stat-add">+${f.added}</span>` : ""}` +
        `${f.deleted ? `<span class="fv-diff-stat-del">-${f.deleted}</span>` : ""}` +
        `</button>`
      ).join("");
      diffNavHtml = `<div class="fv-diff-nav">${allBtn}${fileBtns}</div>`;
    }

    const hasBefore = !inSingleDiffFile && (data.view_start || 1) > 1;
    const hasAfter = !inSingleDiffFile && (data.view_end || 0) < (data.total_lines || 0);

    let topNoticeHtml = "";
    if (hasBefore) {
      topNoticeHtml =
        `<div class="fv-notice"><span>当前从第 ${data.view_start} 行开始（共 ${data.total_lines} 行）</span>` +
        `<button type="button" id="fv-load-prev" class="fv-tbtn">↑ 加载上方 1500 行</button></div>`;
    } else if (inSingleDiffFile) {
      const f = diffFiles[fvState.activeDiffIdx];
      topNoticeHtml =
        `<div class="fv-notice"><span>${escHtml(f.path)}（第 ${f.start_line}–${f.end_line} 行，+${f.added} / -${f.deleted}）</span>` +
        `<button type="button" id="fv-back-all-diff" class="fv-tbtn">查看全部</button></div>`;
    }

    if (!showCode) {
      const rendered = renderMarkdown(data.content || "");
      body.innerHTML = `${topNoticeHtml}<div class="md">${rendered.html}</div>`;
      body.scrollTop = 0;
      body.querySelectorAll(".file-chip:not(.conv-ref-chip)").forEach((chip) => {
        chip.addEventListener("click", () => {
          const fp = chip.dataset.filePath || "";
          if (fp) openLocalFile(fp);
        });
      });
      body.querySelectorAll(".conv-ref-chip").forEach((chip) => {
        chip.addEventListener("click", () => {
          const cid = chip.dataset.convId || "";
          if (cid && /^[0-9a-f-]{36}$/i.test(cid)) {
            $("file-viewer-modal").classList.add("hidden");
            selectConversation(cid);
          }
        });
      });
      return;
    }

    const vStart = data.view_start || 1;
    const hs = data.highlight_start || 0;
    const he = data.highlight_end || hs;
    const rowsHtml = buildCodeRowsHtml(data.content || "", vStart, data.lang || "text", isDiff, hs, he);

    let bottomPagerHtml = "";
    if (hasAfter) {
      const remain = (data.total_lines || 0) - (data.view_end || 0);
      bottomPagerHtml =
        `<div class="fv-pager">` +
        `<span>已显示第 ${vStart}–${data.view_end} 行 / 共 ${data.total_lines} 行（剩余 ${remain} 行）</span>` +
        `<div class="fv-pager-acts">` +
        `<button type="button" id="fv-load-next" class="fv-tbtn">加载下 1500 行</button>` +
        `${remain <= 8000 ? `<button type="button" id="fv-load-all" class="fv-tbtn primary">加载全部</button>` : ""}` +
        `</div></div>`;
    }

    body.innerHTML =
      `${diffNavHtml}${topNoticeHtml}` +
      `<div class="fv-code-wrap${fvState.wrap ? " wrap" : ""}"><table class="fv-code-table"><tbody>${rowsHtml}</tbody></table></div>` +
      `${bottomPagerHtml}`;

    body.querySelectorAll("[data-diff-idx]").forEach((btn) => {
      btn.addEventListener("click", () => selectDiffFileTab(Number(btn.dataset.diffIdx)));
    });
    const backAll = $("fv-back-all-diff");
    if (backAll) backAll.addEventListener("click", () => selectDiffFileTab(-1));
    const prevBtn = $("fv-load-prev");
    if (prevBtn) prevBtn.addEventListener("click", () => loadMoreFileLines("before", false));
    const nextBtn = $("fv-load-next");
    if (nextBtn) nextBtn.addEventListener("click", () => loadMoreFileLines("after", false));
    const allBtnEl = $("fv-load-all");
    if (allBtnEl) allBtnEl.addEventListener("click", () => loadMoreFileLines("after", true));

    const wrapEl = body.querySelector(".fv-code-wrap");
    if (preserveScroll && wrapEl) {
      wrapEl.scrollTop = savedScrollTop;
    } else if (hs > 0) {
      requestAnimationFrame(() => {
        const targetRow = body.querySelector(`tr[data-ln="${hs}"]`);
        if (targetRow) targetRow.scrollIntoView({ block: "center", behavior: "instant" });
      });
    } else if (wrapEl) {
      wrapEl.scrollTop = 0;
    }
  }

  function isWideDesktop() {
    return window.innerWidth >= 1100;
  }

  function dockFvCard(targetHost) {
    const card = $("fv-card");
    const modal = $("file-viewer-modal");
    if (!card || !modal) return;
    if (targetHost) {
      modal.classList.add("hidden");
      card.classList.add("insp-docked-fv");
      if (card.parentElement !== targetHost) {
        targetHost.innerHTML = "";
        targetHost.appendChild(card);
      }
    } else {
      card.classList.remove("insp-docked-fv");
      if (card.parentElement !== modal) {
        modal.appendChild(card);
      }
    }
  }

  function restoreEmptyInspectorSlots() {
    const fileSlot = $("insp-file-slot");
    if (fileSlot && !fileSlot.querySelector("#fv-card")) {
      fileSlot.innerHTML = '<div class="empty-hint">点击对话中的文件链接即可在此并排预览</div>';
    }
    const revSlot = $("insp-review-viewer");
    if (revSlot && !revSlot.querySelector("#fv-card")) {
      revSlot.innerHTML = '<div class="empty-hint">点击上方改动文件即可并排审阅 Diff 与源码</div>';
    }
  }

  function getAllReviewEntries() {
    const list = [];
    for (const [mid, fc] of filesChangedDataMap.entries()) {
      if (fc && Array.isArray(fc.files) && fc.files.length) {
        list.push({ msgId: mid, fc });
      }
    }
    return list;
  }

  function syncInspectorBadges() {
    const entries = getAllReviewEntries();
    const totalFiles = entries.reduce((sum, x) => sum + (x.fc.files ? x.fc.files.length : 0), 0);
    const hasArt = getCurrentArtifacts().length > 0;
    const toggleBtn = $("inspector-toggle-btn");
    if (toggleBtn) {
      const showBtn = Boolean(state.activeId && !state.draftMode);
      toggleBtn.classList.toggle("hidden", !showBtn);
      toggleBtn.classList.toggle("active", Boolean(state.inspectorOpen));
      const gitCnt = state.gitStatus && state.gitStatus.is_git ? (state.gitStatus.files || []).length : 0;
      const tipParts = [];
      if (gitCnt > 0) tipParts.push(`Git ${gitCnt} 项变更`);
      if (totalFiles > 0) tipParts.push(`本轮 ${totalFiles} 文件`);
      if (state.subagents.length > 0) tipParts.push(`${state.subagents.length} 个子代理`);
      toggleBtn.title = tipParts.length
        ? `展开/收起右侧工作台（${tipParts.join(" · ")}）`
        : "展开/收起右侧 Review / Git / 子代理分栏";
    }
    const revBadge = $("review-count-badge");
    if (revBadge) {
      revBadge.textContent = String(totalFiles);
      revBadge.classList.add("hidden");
    }
    if ($("insp-review-cnt")) {
      const shownCnt = state.reviewMode === "git" && state.gitStatus && state.gitStatus.is_git
        ? (state.gitStatus.files || []).length
        : totalFiles;
      $("insp-review-cnt").textContent = String(shownCnt);
      $("insp-review-cnt").classList.toggle("hidden", shownCnt === 0);
    }
    if ($("insp-sub-cnt")) {
      $("insp-sub-cnt").textContent = String(state.subagents.length);
      $("insp-sub-cnt").classList.toggle("hidden", state.subagents.length === 0);
    }
    if ($("subagents-menu-badge")) {
      $("subagents-menu-badge").textContent = String(state.subagents.length);
      $("subagents-menu-badge").classList.toggle("hidden", state.subagents.length === 0);
    }
    if ($("insp-art-cnt")) {
      $("insp-art-cnt").textContent = String(getCurrentArtifacts().length);
      $("insp-art-cnt").classList.toggle("hidden", !hasArt);
    }
    if (state.inspectorOpen && state.inspectorTab === "review" && state.reviewMode === "turn") {
      renderReviewInspectorList();
    }
  }

  function renderReviewInspectorList() {
    const listEl = $("insp-review-list");
    const dlBtn = $("insp-dl-all-btn");
    if (!listEl) return;
    const entries = getAllReviewEntries();
    if (!entries.length) {
      listEl.innerHTML = '<div class="empty-hint" style="padding:14px 8px;">当前会话暂无文件修改记录</div>';
      if (dlBtn) dlBtn.classList.add("hidden");
      restoreEmptyInspectorSlots();
      return;
    }
    let chosen = entries.find((x) => x.msgId === state.activeReviewMsgId) || entries[entries.length - 1];
    state.activeReviewMsgId = chosen.msgId;
    const files = chosen.fc.files || [];
    if (dlBtn) {
      const validP = files.map((f) => String(f.path || "").trim()).filter(Boolean);
      dlBtn.classList.toggle("hidden", validP.length === 0);
      dlBtn.dataset.fcId = chosen.msgId;
      dlBtn.textContent = validP.length > 1 ? `ZIP (${validP.length})` : "下载";
    }
    listEl.innerHTML = files
      .map((f) => {
        const fp = String(f.path || "").trim();
        const name = String(f.name || fp.split(/[\\/]/).pop() || "文件");
        const isAct = fp && fp === state.activeReviewPath;
        const addHtml = f.added ? `<span class="fc-add">+${f.added}</span>` : "";
        const delHtml = f.deleted ? `<span class="fc-del">-${f.deleted}</span>` : "";
        return (
          `<button type="button" class="insp-rev-item${isAct ? " active" : ""}" data-rev-path="${escHtml(fp)}" title="${escHtml(fp || name)}">` +
          `<span class="insp-rev-name">${escHtml(name)}</span>` +
          `<span class="insp-rev-stats">${addHtml}${delHtml}</span>` +
          `</button>`
        );
      })
      .join("");
    listEl.querySelectorAll(".insp-rev-item").forEach((btn) => {
      btn.addEventListener("click", () => {
        const fp = btn.dataset.revPath || "";
        if (!fp) return;
        state.activeReviewPath = fp;
        listEl.querySelectorAll(".insp-rev-item").forEach((b) => b.classList.toggle("active", b === btn));
        loadInlineDiffOrFile(fp);
      });
    });
  }

  function openInspector(tabName) {
    const pane = $("inspector-pane");
    const resizer = $("split-resizer");
    if (!pane) return;
    const wide = isWideDesktop();
    const nextTab = tabName || state.inspectorTab || "review";
    state.inspectorOpen = true;
    state.inspectorTab = nextTab;
    pane.classList.remove("hidden");
    pane.classList.toggle("sheet-open", !wide);
    if (resizer) resizer.classList.toggle("hidden", !wide);
    pane.querySelectorAll(".insp-tab").forEach((t) => {
      t.classList.toggle("active", t.dataset.inspTab === nextTab);
    });
    if ($("insp-panel-review")) $("insp-panel-review").classList.toggle("hidden", nextTab !== "review");
    if ($("insp-panel-artifacts")) $("insp-panel-artifacts").classList.toggle("hidden", nextTab !== "artifacts");
    if ($("insp-panel-subagents")) $("insp-panel-subagents").classList.toggle("hidden", nextTab !== "subagents");
    if ($("insp-panel-file")) $("insp-panel-file").classList.toggle("hidden", nextTab !== "file");
    if ($("insp-dl-all-btn")) $("insp-dl-all-btn").classList.toggle("hidden", !(nextTab === "review" && state.reviewMode === "turn"));
    if (nextTab === "review") {
      syncReviewModeUi();
      if (state.reviewMode === "git") {
        loadGitStatusForActive(false);
      } else {
        renderReviewInspectorList();
        if (state.activeReviewPath && $("fv-card") && fvState.data && fvState.data.path === state.activeReviewPath) {
          dockFvCard($("insp-review-viewer"));
        }
      }
    } else if (nextTab === "subagents") {
      loadSubagentsForActive(true);
    } else if (nextTab === "file") {
      if ($("fv-card") && fvState.data) dockFvCard($("insp-file-slot"));
    } else if (nextTab === "artifacts") {
      if (getCurrentArtifacts().length) renderArtifactView(Math.min(getCurrentArtifactIdx(), getCurrentArtifacts().length - 1));
      else if ($("insp-art-body")) $("insp-art-body").innerHTML = '<div class="empty-hint">当前会话暂无产物文档</div>';
    }
    restoreEmptyInspectorSlots();
    syncInspectorBadges();
  }

  function closeInspector() {
    state.inspectorOpen = false;
    if ($("inspector-pane")) {
      $("inspector-pane").classList.add("hidden");
      $("inspector-pane").classList.remove("sheet-open");
    }
    if ($("split-resizer")) $("split-resizer").classList.add("hidden");
    dockFvCard(null);
    restoreEmptyInspectorSlots();
    if ($("inspector-toggle-btn")) $("inspector-toggle-btn").classList.remove("active");
  }

  function openReviewInspector(msgId, mode = "turn") {
    state.reviewMode = mode;
    if (msgId) state.activeReviewMsgId = msgId;
    if (mode === "turn") {
      const fc = filesChangedDataMap.get(state.activeReviewMsgId);
      const firstFile = fc && Array.isArray(fc.files) ? fc.files.find((f) => f && f.path) : null;
      if (firstFile && firstFile.path) {
        state.activeReviewPath = String(firstFile.path).trim();
      }
      openInspector("review");
      if (state.activeReviewPath) {
        loadInlineDiffOrFile(state.activeReviewPath);
      }
    } else {
      openInspector("review");
      loadGitStatusForActive(true);
    }
  }

  async function openLocalFile(rawPathWithLine, opts = {}) {
    const cleanInput = String(rawPathWithLine || "").trim();
    if (!cleanInput) return;
    const lm = cleanInput.match(/#L(\d+)(?:-L?(\d+))?$/i);
    const startLn = lm ? Number(lm[1]) : 0;
    const endLn = lm ? Number(lm[2] || lm[1]) : 0;
    const cleanPath = lm ? cleanInput.slice(0, lm.index) : cleanInput;

    // 维护文件预览请求代次与中断控制，加载中清空旧数据并禁用“引用”按钮，杜绝错引旧文件
    if (fvState.abortCtrl) {
      try { fvState.abortCtrl.abort(); } catch {}
    }
    const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    fvState.abortCtrl = ctrl;
    fvState.reqSeq += 1;
    const mySeq = fvState.reqSeq;
    fvState.data = null;
    fvState.activeDiffIdx = -1;
    if ($("fv-attach-btn")) $("fv-attach-btn").disabled = true;
    if ($("fv-download-btn")) $("fv-download-btn").disabled = true;

    const modal = $("file-viewer-modal");
    const body = $("fv-body");
    $("fv-title").textContent = cleanPath.split(/[\\/]/).pop() || cleanPath;
    $("fv-path").textContent = cleanPath;
    const badge = $("fv-line-badge");
    if (startLn > 0) {
      badge.textContent = endLn > startLn ? `L${startLn}–L${endLn}` : `L${startLn}`;
      badge.classList.remove("hidden");
    } else {
      badge.classList.add("hidden");
    }
    body.innerHTML = '<div class="empty-hint">正在从电脑读取文件内容...</div>';

    // 宽屏并排挂载至右侧 Split Pane；窄屏/移动端走原生底部 sheet 弹窗
    if (isWideDesktop() && opts.forceModal !== true) {
      const dockTab = opts.dockMode === "review" ? "review" : "file";
      openInspector(dockTab);
      dockFvCard(dockTab === "review" ? $("insp-review-viewer") : $("insp-file-slot"));
    } else {
      dockFvCard(null);
      modal.classList.remove("hidden");
    }

    try {
      const qs = `path=${encodeURIComponent(cleanPath)}${startLn ? `&start=${startLn}&end=${endLn || startLn}` : ""}`;
      const res = await fetch(`/api/fs/read?${qs}`, {
        credentials: "same-origin",
        signal: ctrl ? ctrl.signal : undefined,
      });
      if (fvState.reqSeq !== mySeq) return;
      if (res.status === 401) {
        resetAppOnLogout();
        return;
      }
      if (res.status === 404) {
        const errData = await res.json().catch(() => ({}));
        if ((errData.error || "").includes("接口不存在")) {
          modal.classList.add("hidden");
          try { await navigator.clipboard.writeText(cleanPath); } catch {}
          showToast("请先重启一次 Antigravity Web 以启用文件预览（已复制路径）");
          return;
        }
        throw new Error(errData.error || "文件不存在");
      }
      const data = await res.json().catch(() => ({}));
      if (fvState.reqSeq !== mySeq) return;
      if (!res.ok) throw new Error(data.error || `读取失败 (${res.status})`);

      if (data.kind === "dir") {
        modal.classList.add("hidden");
        $("fs-modal").classList.remove("hidden");
        browsePcDir(data.path);
        return;
      }

      fvState.data = data;
      fvState.activeDiffIdx = -1;
      fvState.mdAsSource = Boolean(data.kind === "markdown" && startLn > 0);
      if ($("fv-attach-btn")) $("fv-attach-btn").disabled = false;
      if ($("fv-download-btn")) $("fv-download-btn").disabled = false;
      $("fv-title").textContent = data.name || $("fv-title").textContent;
      $("fv-path").textContent = data.path || cleanPath;
      renderFileViewerBody();
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (fvState.reqSeq === mySeq) {
        body.innerHTML = `<div class="empty-hint">读取失败：${escHtml(err.message)}</div>`;
      }
    }
  }

  if ($("close-fv-btn")) $("close-fv-btn").addEventListener("click", () => $("file-viewer-modal").classList.add("hidden"));
  if ($("file-viewer-modal")) {
    $("file-viewer-modal").addEventListener("click", (e) => {
      if (e.target === $("file-viewer-modal")) $("file-viewer-modal").classList.add("hidden");
    });
  }
  if ($("fv-mode-btn")) {
    $("fv-mode-btn").addEventListener("click", () => {
      fvState.mdAsSource = !fvState.mdAsSource;
      renderFileViewerBody();
    });
  }
  if ($("fv-wrap-btn")) {
    $("fv-wrap-btn").addEventListener("click", () => {
      fvState.wrap = !fvState.wrap;
      renderFileViewerBody();
    });
  }
  if ($("fv-open-dir-btn")) {
    $("fv-open-dir-btn").addEventListener("click", () => {
      const parentDir = fvState.data && fvState.data.parent;
      $("file-viewer-modal").classList.add("hidden");
      $("fs-modal").classList.remove("hidden");
      browsePcDir(parentDir || "");
    });
  }
  if ($("fv-copy-path-btn")) {
    $("fv-copy-path-btn").addEventListener("click", async () => {
      const p = (fvState.data && fvState.data.path) || $("fv-path").textContent || "";
      try {
        await navigator.clipboard.writeText(p);
        showToast("已复制文件完整路径");
      } catch {
        showToast(p);
      }
    });
  }
  if ($("fv-copy-code-btn")) {
    $("fv-copy-code-btn").addEventListener("click", async () => {
      const txt = (fvState.data && fvState.data.content) || "";
      try {
        await navigator.clipboard.writeText(txt);
        showToast("已复制文件内容");
      } catch {
        showToast("复制失败");
      }
    });
  }
  if ($("fv-download-btn")) {
    $("fv-download-btn").addEventListener("click", async () => {
      const d = fvState.data;
      const p = (d && d.path) || $("fv-path").textContent || "";
      if (!p) return;
      await downloadLocalFile(p, d && d.name ? d.name : "", $("fv-download-btn"));
    });
  }
  if ($("fv-attach-btn")) {
    $("fv-attach-btn").addEventListener("click", () => {
      const d = fvState.data;
      if (!d || !d.path) return;
      state.attachments.push({ name: d.name, path: d.path.replace(/\\/g, "/"), isImage: d.kind === "image", kind: "file" });
      renderAttachments();
      $("file-viewer-modal").classList.add("hidden");
      showToast(`已引用到对话：${d.name}`);
    });
  }

  function closePopovers() {
    if ($("attach-menu")) $("attach-menu").classList.add("hidden");
    if ($("attach-btn")) $("attach-btn").classList.remove("open");
    if ($("model-menu")) $("model-menu").classList.add("hidden");
    if ($("topbar-more-menu")) $("topbar-more-menu").classList.add("hidden");
    if ($("draft-proj-menu")) $("draft-proj-menu").classList.add("hidden");
    if ($("draft-proj-btn")) $("draft-proj-btn").classList.remove("open");
    if ($("perm-menu")) $("perm-menu").classList.add("hidden");
    if ($("perm-badge")) $("perm-badge").classList.remove("open");
    if ($("sb-filter-menu")) $("sb-filter-menu").classList.add("hidden");
    closeSlashMenu();
    closeMentionMenu();
  }
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".popover-anchor, #slash-menu, #mention-menu, #sb-filter-menu, [data-open-filter], #slash-trigger-btn, #prompt-input")) closePopovers();
  });
  if ($("topbar-more-btn")) {
    $("topbar-more-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      if (document.activeElement === promptInput) promptInput.blur();
      const menu = $("topbar-more-menu");
      if (!menu) return;
      const willOpen = menu.classList.contains("hidden");
      closePopovers();
      if (willOpen) menu.classList.remove("hidden");
    });
  }

  if ($("attach-btn")) {
    $("attach-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      if (document.activeElement === promptInput) promptInput.blur();
      const willOpen = $("attach-menu").classList.contains("hidden");
      closePopovers();
      if (willOpen) {
        $("attach-menu").classList.remove("hidden");
        $("attach-btn").classList.add("open");
      }
    });
  }
  if ($("act-upload-image")) {
    $("act-upload-image").addEventListener("click", (e) => {
      e.stopPropagation();
      if (document.activeElement === promptInput) promptInput.blur();
      closePopovers();
      if ($("image-upload-input")) $("image-upload-input").click();
      else if ($("file-upload-input")) $("file-upload-input").click();
    });
  }
  if ($("image-upload-input")) {
    $("image-upload-input").addEventListener("click", (e) => e.stopPropagation());
    $("image-upload-input").addEventListener("change", (e) => {
      uploadBrowserFiles(e.target.files);
      e.target.value = "";
    });
  }
  if ($("act-upload-file")) {
    $("act-upload-file").addEventListener("click", (e) => {
      e.stopPropagation();
      if (document.activeElement === promptInput) promptInput.blur();
      closePopovers();
      $("file-upload-input").click();
    });
  }
  if ($("file-upload-input")) {
    $("file-upload-input").addEventListener("click", (e) => e.stopPropagation());
    $("file-upload-input").addEventListener("change", (e) => {
      uploadBrowserFiles(e.target.files);
      e.target.value = "";
    });
  }
  if ($("act-browse-pc")) {
    $("act-browse-pc").addEventListener("click", (e) => {
      e.stopPropagation();
      if (document.activeElement === promptInput) promptInput.blur();
      closePopovers();
      $("fs-modal").classList.remove("hidden");
      browsePcDir(state.fsCurrentPath || "");
    });
  }
  if ($("top-fs-btn")) {
    $("top-fs-btn").addEventListener("click", () => {
      closePopovers();
      $("fs-modal").classList.remove("hidden");
      browsePcDir(state.fsCurrentPath || "");
    });
  }
  if ($("close-fs-btn")) $("close-fs-btn").addEventListener("click", () => $("fs-modal").classList.add("hidden"));
  if ($("fs-modal")) $("fs-modal").addEventListener("click", (e) => { if (e.target === $("fs-modal")) $("fs-modal").classList.add("hidden"); });
  if ($("fs-root-btn")) $("fs-root-btn").addEventListener("click", () => browsePcDir(""));
  if ($("fs-up-btn")) $("fs-up-btn").addEventListener("click", () => browsePcDir(state.fsParentPath));
  if ($("fs-sort-btn")) {
    $("fs-sort-btn").addEventListener("click", () => {
      state.fsSort = state.fsSort === "name" ? "mtime" : "name";
      localStorage.setItem("agy_fs_sort", state.fsSort);
      updateFsSortBtn();
      if (state.fsCurrentPath) browsePcDir(state.fsCurrentPath);
    });
    updateFsSortBtn();
  }
  if ($("fs-select-cur-btn")) {
    $("fs-select-cur-btn").addEventListener("click", () => {
      if (!state.fsCurrentPath) return;
      const p = state.fsCurrentPath.replace(/\\/g, "/");
      const name = p.split("/").filter(Boolean).pop() || p;
      state.attachments.push({ name, path: p, isImage: false, kind: "dir" });
      renderAttachments();
      $("fs-modal").classList.add("hidden");
      showToast(`已引用目录：${name}`);
    });
  }

  if ($("model-picker-btn")) {
    $("model-picker-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      if (document.activeElement === promptInput) promptInput.blur();
      const willOpen = $("model-menu").classList.contains("hidden");
      closePopovers();
      if (willOpen) {
        renderModelMenu();
        $("model-menu").classList.remove("hidden");
      }
    });
  }

    return {
      closeInspector,
      closePopovers,
      dockFvCard,
      getAllReviewEntries,
      isWideDesktop,
      openInspector,
      openLocalFile,
      openReviewInspector,
      renderReviewInspectorList,
      syncInspectorBadges,
    };
  };
})();
