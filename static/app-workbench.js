/* Antigravity Web V3 工作台模块（Git Diff / 子代理 / Extensions & Sidecar / 生命周期 / 搜索筛选 / 语音） */
(function () {
  window.AgyModules = window.AgyModules || {};
  window.AgyModules.initWorkbench = function (ctx) {
    const {
      $, state, api, showToast, fmtBytes, escHtml, renderMarkdown,
      formatMsgTime, formatRelativeTime, parseDispositionFilename, triggerBlobDownload,
      msgContainer, promptInput, rawMsgMap,
      applyHostAuthMeta, closeUsageModal, enterDraftMode,
      loadActiveConversation, loadConversations, renderConvList,
      renderDraftProjectMenu, renderProjectOptions, selectConversation,
      syncSendReady, updateTopbarRenameBtn, uploadBrowserFiles,
      closeInspector, closePopovers, dockFvCard, getAllReviewEntries,
      openInspector, openLocalFile, openReviewInspector,
      renderReviewInspectorList, syncInspectorBadges,
    } = ctx;
  // =========================================================================
  // V3 全功能工作台模块：确认弹窗 / Git Diff / 子代理透视 / Extensions(MCP+Sidecar)
  //                     会话生命周期(星标/标签/删除/压缩/导出) / 项目编辑删除
  //                     权限预设切换 / 会话内搜索与目录 / 拖拽上传 / 语音输入
  // =========================================================================

  // 1. 统一高颜值二次确认弹窗
  let confirmResolver = null;
  function showConfirmDialog(title, desc, okText = "确认") {
    return new Promise((resolve) => {
      confirmResolver = resolve;
      if ($("confirm-title")) $("confirm-title").textContent = title || "确认操作";
      if ($("confirm-desc")) $("confirm-desc").textContent = desc || "";
      if ($("confirm-ok-btn")) $("confirm-ok-btn").textContent = okText;
      if ($("confirm-modal")) $("confirm-modal").classList.remove("hidden");
    });
  }
  function closeConfirmModal(accepted) {
    if ($("confirm-modal")) $("confirm-modal").classList.add("hidden");
    if (confirmResolver) {
      const r = confirmResolver;
      confirmResolver = null;
      r(Boolean(accepted));
    }
  }
  if ($("confirm-ok-btn")) $("confirm-ok-btn").addEventListener("click", () => closeConfirmModal(true));
  if ($("confirm-cancel-btn")) $("confirm-cancel-btn").addEventListener("click", () => closeConfirmModal(false));
  if ($("close-confirm-btn")) $("close-confirm-btn").addEventListener("click", () => closeConfirmModal(false));
  if ($("confirm-modal")) {
    $("confirm-modal").addEventListener("click", (e) => {
      if (e.target === $("confirm-modal")) closeConfirmModal(false);
    });
  }

  // 2. 侧栏筛选浮层（星标 / 归档 / 标签）
  function renderSidebarFilterMenu() {
    if ($("sbf-starred-check")) $("sbf-starred-check").textContent = state.onlyStarred ? "✓" : "";
    if ($("sbf-archived-check")) $("sbf-archived-check").textContent = state.includeArchived ? "✓" : "";
    const tagSet = new Set();
    for (const c of state.conversations) {
      if (Array.isArray(c.tags)) c.tags.forEach((t) => { if (t) tagSet.add(t); });
    }
    const tags = Array.from(tagSet).sort((a, b) => a.localeCompare(b));
    const wrap = $("sbf-tags-wrap");
    const list = $("sbf-tags-list");
    if (wrap && list) {
      wrap.classList.toggle("hidden", tags.length === 0);
      list.innerHTML = tags
        .map((t) => `<button type="button" class="sbf-tag-chip${state.filterTag.toLowerCase() === t.toLowerCase() ? " active" : ""}" data-ftag="${escHtml(t)}">#${escHtml(t)}</button>`)
        .join("");
      list.querySelectorAll("[data-ftag]").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          const tg = btn.dataset.ftag || "";
          state.filterTag = state.filterTag.toLowerCase() === tg.toLowerCase() ? "" : tg;
          state.lastConvListHtml = "";
          renderSidebarFilterMenu();
          renderConvList();
        });
      });
    }
  }
  function toggleSidebarFilterMenu(anchorBtn) {
    const menu = $("sb-filter-menu");
    if (!menu) return;
    const willOpen = menu.classList.contains("hidden");
    closePopovers();
    if (!willOpen) return;
    renderSidebarFilterMenu();
    if (anchorBtn && $("sidebar")) {
      const sbRect = $("sidebar").getBoundingClientRect();
      const bRect = anchorBtn.getBoundingClientRect();
      menu.style.top = `${Math.max(100, Math.round(bRect.bottom - sbRect.top + 6))}px`;
    }
    menu.classList.remove("hidden");
  }
  if ($("sbf-starred-btn")) {
    $("sbf-starred-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      state.onlyStarred = !state.onlyStarred;
      state.lastConvListHtml = "";
      renderSidebarFilterMenu();
      renderConvList();
    });
  }
  if ($("sbf-archived-btn")) {
    $("sbf-archived-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      if ($("toggle-archived-btn")) $("toggle-archived-btn").click();
      setTimeout(renderSidebarFilterMenu, 50);
    });
  }
  if ($("sb-filter-reset")) {
    $("sb-filter-reset").addEventListener("click", (e) => {
      e.stopPropagation();
      const needReloadArch = state.includeArchived;
      state.onlyStarred = false;
      state.filterTag = "";
      state.lastConvListHtml = "";
      if (needReloadArch && $("toggle-archived-btn")) $("toggle-archived-btn").click();
      renderSidebarFilterMenu();
      renderConvList();
    });
  }

  // 3. 项目编辑 / 删除分组弹窗
  let editingProjId = "";
  function openEditProjectModal(pid) {
    const p = state.projects.find((x) => x.id === pid);
    if (!p || p.is_cli || p.is_sidecar) return;
    editingProjId = pid;
    if ($("eproj-name")) $("eproj-name").value = p.name || "";
    if ($("eproj-folder")) $("eproj-folder").value = p.folder || "";
    if ($("eproj-error")) $("eproj-error").classList.add("hidden");
    if ($("edit-project-modal")) $("edit-project-modal").classList.remove("hidden");
    setTimeout(() => { if ($("eproj-name")) $("eproj-name").focus(); }, 30);
  }
  if ($("close-eproj-btn")) $("close-eproj-btn").addEventListener("click", () => $("edit-project-modal").classList.add("hidden"));
  if ($("cancel-eproj-btn")) $("cancel-eproj-btn").addEventListener("click", () => $("edit-project-modal").classList.add("hidden"));
  if ($("edit-project-modal")) {
    $("edit-project-modal").addEventListener("click", (e) => {
      if (e.target === $("edit-project-modal")) $("edit-project-modal").classList.add("hidden");
    });
  }
  if ($("edit-project-form")) {
    $("edit-project-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!editingProjId) return;
      const errEl = $("eproj-error");
      if (errEl) errEl.classList.add("hidden");
      $("eproj-save-btn").disabled = true;
      try {
        const res = await api(`/api/projects/${encodeURIComponent(editingProjId)}/update`, {
          method: "POST",
          body: JSON.stringify({
            name: $("eproj-name").value.trim(),
            folder_path: $("eproj-folder").value.trim(),
          }),
        });
        if (Array.isArray(res.projects)) state.projects = res.projects;
        $("edit-project-modal").classList.add("hidden");
        state.lastConvListHtml = "";
        renderProjectOptions();
        renderDraftProjectMenu();
        renderConvList();
        showToast("项目配置已更新", 2000, { type: "success" });
      } catch (err) {
        if (errEl) { errEl.textContent = err.message; errEl.classList.remove("hidden"); }
      } finally {
        $("eproj-save-btn").disabled = false;
      }
    });
  }
  if ($("eproj-delete-btn")) {
    $("eproj-delete-btn").addEventListener("click", async () => {
      if (!editingProjId) return;
      const p = state.projects.find((x) => x.id === editingProjId);
      const ok = await showConfirmDialog(
        `删除项目分组「${p ? p.name : editingProjId}」？`,
        "仅删除 ~/.gemini/config/projects/ 下的分组配置文件，绝不会删除你电脑上的代码目录或历史对话。",
        "删除分组"
      );
      if (!ok) return;
      try {
        const res = await api(`/api/projects/${encodeURIComponent(editingProjId)}/delete`, { method: "POST", body: "{}" });
        if (Array.isArray(res.projects)) state.projects = res.projects;
        if (state.draftProjectId === editingProjId) state.draftProjectId = "";
        $("edit-project-modal").classList.add("hidden");
        state.lastConvListHtml = "";
        renderProjectOptions();
        renderDraftProjectMenu();
        renderConvList();
        showToast("已删除项目分组配置", 2200, { type: "success" });
      } catch (err) {
        showToast("删除失败：" + err.message, 3000, { type: "error" });
      }
    });
  }

  // 4. 会话全生命周期（星标 / 标签 / 导出 Markdown / 压缩 & 撤销 / 永久删除）
  if ($("star-chat-btn")) {
    $("star-chat-btn").addEventListener("click", async () => {
      closePopovers();
      if (!state.activeId) return;
      const c = state.conversations.find((x) => x.id === state.activeId);
      const nextStar = !(c && c.starred);
      try {
        await api(`/api/conversations/${encodeURIComponent(state.activeId)}/update`, {
          method: "POST",
          body: JSON.stringify({ starred: nextStar }),
        });
        if (c) c.starred = nextStar;
        state.lastConvListHtml = "";
        updateTopbarRenameBtn();
        renderConvList();
        showToast(nextStar ? "已加星标收藏" : "已取消星标", 1800, { type: "success" });
        loadConversations(true);
      } catch (err) {
        showToast("操作失败：" + err.message, 2800, { type: "error" });
      }
    });
  }

  let editingTagsList = [];
  function renderEditingTags() {
    const box = $("tags-chips-box");
    if (!box) return;
    if (!editingTagsList.length) {
      box.innerHTML = '<span style="font-size:12px;color:var(--muted);padding:2px 4px;">暂无标签</span>';
      return;
    }
    box.innerHTML = editingTagsList
      .map((t, i) => `<span class="tag-chip-edit">#${escHtml(t)}<button type="button" data-rm-tag="${i}" aria-label="移除">✕</button></span>`)
      .join("");
    box.querySelectorAll("[data-rm-tag]").forEach((b) => {
      b.addEventListener("click", () => {
        editingTagsList.splice(Number(b.dataset.rmTag), 1);
        renderEditingTags();
      });
    });
  }
  if ($("tags-chat-btn")) {
    $("tags-chat-btn").addEventListener("click", () => {
      closePopovers();
      if (!state.activeId) return;
      const c = state.conversations.find((x) => x.id === state.activeId);
      editingTagsList = Array.isArray(c && c.tags) ? c.tags.slice() : [];
      renderEditingTags();
      if ($("tags-input")) $("tags-input").value = "";
      if ($("tags-modal")) $("tags-modal").classList.remove("hidden");
      setTimeout(() => { if ($("tags-input")) $("tags-input").focus(); }, 30);
    });
  }
  if ($("tags-form")) {
    $("tags-form").addEventListener("submit", (e) => {
      e.preventDefault();
      const raw = ($("tags-input").value || "").trim();
      if (!raw) return;
      raw.split(/[,，\s]+/).forEach((part) => {
        const clean = part.replace(/^#+/, "").trim().slice(0, 32);
        if (clean && editingTagsList.length < 12 && !editingTagsList.some((x) => x.toLowerCase() === clean.toLowerCase())) {
          editingTagsList.push(clean);
        }
      });
      $("tags-input").value = "";
      renderEditingTags();
    });
  }
  if ($("close-tags-btn")) $("close-tags-btn").addEventListener("click", () => $("tags-modal").classList.add("hidden"));
  if ($("cancel-tags-btn")) $("cancel-tags-btn").addEventListener("click", () => $("tags-modal").classList.add("hidden"));
  if ($("tags-modal")) {
    $("tags-modal").addEventListener("click", (e) => { if (e.target === $("tags-modal")) $("tags-modal").classList.add("hidden"); });
  }
  if ($("save-tags-btn")) {
    $("save-tags-btn").addEventListener("click", async () => {
      if (!state.activeId) return;
      const pending = ($("tags-input").value || "").trim().replace(/^#+/, "").slice(0, 32);
      if (pending && editingTagsList.length < 12 && !editingTagsList.some((x) => x.toLowerCase() === pending.toLowerCase())) {
        editingTagsList.push(pending);
      }
      $("save-tags-btn").disabled = true;
      try {
        await api(`/api/conversations/${encodeURIComponent(state.activeId)}/update`, {
          method: "POST",
          body: JSON.stringify({ tags: editingTagsList }),
        });
        const c = state.conversations.find((x) => x.id === state.activeId);
        if (c) c.tags = editingTagsList.slice();
        $("tags-modal").classList.add("hidden");
        updateTopbarRenameBtn();
        state.lastConvListHtml = "";
        renderConvList();
        showToast("标签已保存（同步至桌面端）", 2000, { type: "success" });
        loadConversations(true);
      } catch (err) {
        showToast("保存标签失败：" + err.message, 2800, { type: "error" });
      } finally {
        $("save-tags-btn").disabled = false;
      }
    });
  }

  if ($("export-chat-btn")) {
    $("export-chat-btn").addEventListener("click", async () => {
      closePopovers();
      if (!state.activeId) return;
      try {
        const res = await fetch(`/api/conversations/${encodeURIComponent(state.activeId)}/export`, { credentials: "same-origin" });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const blob = await res.blob();
        const fn = parseDispositionFilename(res.headers.get("Content-Disposition"), `conversation-${state.activeId.slice(0, 8)}.md`);
        triggerBlobDownload(blob, fn);
        showToast(`已导出 ${fn}`, 2200, { type: "success" });
      } catch (err) {
        showToast("导出失败：" + err.message, 2800, { type: "error" });
      }
    });
  }

  async function runCompactForConv(cid, undo = false) {
    if (!cid) return;
    const msg = undo
      ? "将从压缩前自动保存的备份恢复该会话原始日志。"
      : "调用官方 agy conversations compact 压缩当前空闲会话（会自动保留原日志备份，随时可撤销）。";
    const ok = await showConfirmDialog(undo ? "撤销会话压缩？" : "压缩空闲会话？", msg, undo ? "恢复备份" : "开始压缩");
    if (!ok) return;
    showToast(undo ? "正在恢复备份..." : "正在压缩会话，请稍候...", 4000);
    try {
      const res = await api(`/api/conversations/${encodeURIComponent(cid)}/compact`, {
        method: "POST",
        body: JSON.stringify({ undo }),
      });
      showToast(res.output || (undo ? "已恢复备份" : "压缩完成"), 3500, { type: "success" });
      if (state.activeId === cid) loadActiveConversation(true);
    } catch (err) {
      showToast((undo ? "恢复失败：" : "压缩失败：") + err.message, 3600, { type: "error" });
    }
  }
  if ($("compact-chat-btn")) $("compact-chat-btn").addEventListener("click", () => { closePopovers(); runCompactForConv(state.activeId, false); });
  if ($("uncompact-chat-btn")) $("uncompact-chat-btn").addEventListener("click", () => { closePopovers(); runCompactForConv(state.activeId, true); });

  if ($("delete-chat-btn")) {
    $("delete-chat-btn").addEventListener("click", async () => {
      closePopovers();
      if (!state.activeId) return;
      const cid = state.activeId;
      const c = state.conversations.find((x) => x.id === cid);
      const ok = await showConfirmDialog(
        `永久删除「${(c && c.title) || cid.slice(0, 8)}」？`,
        "此操作将通过桌面端 DeleteConversation 永久清除该会话及其日志，无法撤销。若只想隐藏请使用「归档会话」。",
        "永久删除"
      );
      if (!ok) return;
      try {
        await api(`/api/conversations/${encodeURIComponent(cid)}/delete`, { method: "POST", body: "{}" });
        state.convCache.delete(cid);
        state.conversations = state.conversations.filter((x) => x.id !== cid);
        state.lastConvListHtml = "";
        showToast("会话已永久删除", 2200, { type: "success" });
        if (state.conversations.length) selectConversation(state.conversations[0].id, { replaceUrl: true });
        else enterDraftMode(state.draftProjectId || "", { replaceUrl: true });
        loadConversations(true);
      } catch (err) {
        showToast("删除失败：" + err.message, 3200, { type: "error" });
      }
    });
  }

  // 5. Git Diff 实时审阅工作台（右侧分栏 Review Tab）
  function getActiveGitQueryParams() {
    const c = state.activeId ? state.conversations.find((x) => x.id === state.activeId) : null;
    const pid = state.draftMode ? (state.draftProjectId || "") : ((c && c.project_id) || "");
    const entries = getAllReviewEntries();
    let hintPath = "";
    if (entries.length) {
      const lastFiles = entries[entries.length - 1].fc.files || [];
      const firstValid = lastFiles.find((f) => f && f.path);
      if (firstValid) hintPath = String(firstValid.path);
    }
    return { pid, hintPath };
  }

  function syncReviewModeUi() {
    document.querySelectorAll(".rev-seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.revMode === state.reviewMode);
    });
    if ($("insp-dl-all-btn")) {
      $("insp-dl-all-btn").classList.toggle("hidden", !(state.inspectorTab === "review" && state.reviewMode === "turn"));
    }
    if ($("git-commits-details")) {
      const hasCommits = state.reviewMode === "git" && state.gitStatus && state.gitStatus.is_git && (state.gitStatus.commits || []).length > 0;
      $("git-commits-details").classList.toggle("hidden", !hasCommits);
    }
  }

  function renderUnifiedDiffHtml(diffText) {
    const raw = String(diffText || "");
    if (!raw.trim()) return '<div class="empty-hint">该文件暂无未提交的文本差异</div>';
    const lines = raw.split(/\r?\n/);
    const html = lines.map((ln) => {
      let cls = "gd-line";
      if (ln.startsWith("+++") || ln.startsWith("---") || ln.startsWith("diff --git") || ln.startsWith("index ")) cls += " meta";
      else if (ln.startsWith("@@")) cls += " hunk";
      else if (ln.startsWith("+")) cls += " add";
      else if (ln.startsWith("-")) cls += " del";
      return `<div class="${cls}">${escHtml(ln || " ")}</div>`;
    }).join("");
    return `<div class="git-diff-code">${html}</div>`;
  }

  async function loadGitFileDiff(relOrAbs, absPath = "", isUntracked = false) {
    const viewer = $("insp-review-viewer");
    if (!viewer) return;
    dockFvCard(null);
    state.gitSelectedFile = relOrAbs;
    viewer.innerHTML = '<div class="empty-hint">正在读取 Unified Diff...</div>';
    const { pid, hintPath } = getActiveGitQueryParams();
    try {
      const qs = `project_id=${encodeURIComponent(pid)}&path=${encodeURIComponent(hintPath || absPath)}&file=${encodeURIComponent(relOrAbs)}`;
      const data = await api(`/api/git/diff?${qs}`);
      const dispFile = data.file || relOrAbs;
      const openFullPath = data.abs_path || absPath || "";
      const revBtn = (!data.untracked && !isUntracked && data.file)
        ? `<button type="button" class="fv-tbtn" id="gd-revert-cur" title="撤销该文件未提交修改">撤销</button>`
        : "";
      const openSrcBtn = openFullPath
        ? `<button type="button" class="fv-tbtn" id="gd-open-src" title="打开完整源码预览">源码</button>`
        : "";
      viewer.innerHTML =
        `<div class="git-diff-wrap">` +
        `<div class="git-diff-head"><span title="${escHtml(dispFile)}">${escHtml(dispFile)}</span><div class="git-diff-head-acts">${openSrcBtn}${revBtn}</div></div>` +
        `${renderUnifiedDiffHtml(data.diff)}` +
        `</div>`;
      if ($("gd-open-src") && openFullPath) {
        $("gd-open-src").addEventListener("click", () => openLocalFile(openFullPath));
      }
      if ($("gd-revert-cur") && data.file) {
        $("gd-revert-cur").addEventListener("click", () => confirmAndRevertGitFile(data.file, openFullPath));
      }
    } catch (err) {
      if (absPath) {
        openLocalFile(absPath, { dockMode: "review" });
      } else {
        viewer.innerHTML = `<div class="empty-hint">读取 Diff 失败：${escHtml(err.message)}</div>`;
      }
    }
  }

  async function loadInlineDiffOrFile(absPath) {
    const { pid } = getActiveGitQueryParams();
    try {
      const qs = `project_id=${encodeURIComponent(pid)}&path=${encodeURIComponent(absPath)}&file=${encodeURIComponent(absPath)}`;
      const data = await api(`/api/git/diff?${qs}`);
      if (data && data.diff && data.diff.trim()) {
        const viewer = $("insp-review-viewer");
        if (!viewer) return;
        dockFvCard(null);
        viewer.innerHTML =
          `<div class="git-diff-wrap">` +
          `<div class="git-diff-head"><span title="${escHtml(data.file || absPath)}">${escHtml(data.file || absPath)}</span><div class="git-diff-head-acts"><button type="button" class="fv-tbtn" id="gd-open-src">完整源码</button></div></div>` +
          `${renderUnifiedDiffHtml(data.diff)}` +
          `</div>`;
        if ($("gd-open-src")) $("gd-open-src").addEventListener("click", () => openLocalFile(absPath, { dockMode: "review" }));
        return;
      }
    } catch {}
    openLocalFile(absPath, { dockMode: "review" });
  }

  async function confirmAndRevertGitFile(relFile, hintAbs = "") {
    const ok = await showConfirmDialog(
      `撤销「${relFile}」的未提交改动？`,
      "将执行 git reset HEAD + git checkout -- 该文件，本地未提交修改将被覆盖且无法恢复。",
      "确认撤销"
    );
    if (!ok) return;
    const { pid, hintPath } = getActiveGitQueryParams();
    try {
      await api("/api/git/revert", {
        method: "POST",
        body: JSON.stringify({ project_id: pid, path: hintPath || hintAbs, file: relFile }),
      });
      showToast(`已撤销 ${relFile}`, 2200, { type: "success" });
      state.gitSelectedFile = "";
      await loadGitStatusForActive(true);
    } catch (err) {
      showToast("撤销失败：" + err.message, 3200, { type: "error" });
    }
  }

  function renderGitStatusList() {
    const listEl = $("insp-review-list");
    const branchEl = $("git-branch-pill");
    const commitsBox = $("git-commits-details");
    const commitsList = $("git-commits-list");
    if (!listEl) return;
    const gs = state.gitStatus;
    if (!gs || !gs.is_git) {
      if (branchEl) branchEl.classList.add("hidden");
      if (commitsBox) commitsBox.classList.add("hidden");
      listEl.innerHTML = `<div class="empty-hint" style="padding:14px 8px;">${escHtml((gs && gs.error) || "当前项目未关联 Git 仓库（可切至「本轮改动」）")}</div>`;
      if ($("insp-review-viewer") && !$("insp-review-viewer").querySelector("#fv-card")) {
        $("insp-review-viewer").innerHTML = '<div class="empty-hint">无 Git 变更可展示</div>';
      }
      return;
    }
    if (branchEl) {
      let bTxt = gs.branch || "HEAD";
      if (gs.ahead) bTxt += ` ↑${gs.ahead}`;
      if (gs.behind) bTxt += ` ↓${gs.behind}`;
      branchEl.textContent = bTxt;
      branchEl.title = `${gs.repo_root} (+${gs.total_added || 0} -${gs.total_deleted || 0})`;
      branchEl.classList.remove("hidden");
    }
    const files = gs.files || [];
    if (!files.length) {
      listEl.innerHTML = '<div class="empty-hint" style="padding:12px 8px;">工作区干净，暂无未提交改动</div>';
      if ($("insp-review-viewer")) $("insp-review-viewer").innerHTML = '<div class="empty-hint">Working tree clean ✓</div>';
    } else {
      listEl.innerHTML = files.map((f) => {
        const isAct = f.path === state.gitSelectedFile;
        const stCls = f.untracked ? "st-U" : `st-${f.status || "M"}`;
        const stLbl = f.untracked ? "U" : (f.status || "M");
        const addH = f.added ? `<span class="fc-add">+${f.added}</span>` : "";
        const delH = f.deleted ? `<span class="fc-del">-${f.deleted}</span>` : "";
        const revIco = f.untracked
          ? ""
          : `<button type="button" class="git-revert-ico" data-grev="${escHtml(f.path)}" data-gabs="${escHtml(f.abs_path)}" title="撤销此文件修改" aria-label="撤销">↩</button>`;
        return (
          `<div class="insp-rev-row">` +
          `<button type="button" class="insp-rev-item${isAct ? " active" : ""}" data-gpath="${escHtml(f.path)}" data-gabs="${escHtml(f.abs_path)}" data-gun="${f.untracked ? "1" : "0"}" title="${escHtml(f.path)}">` +
          `<span class="git-st-tag ${stCls}">${escHtml(stLbl)}</span>` +
          `<span class="insp-rev-name">${escHtml(f.path)}</span>` +
          `<span class="insp-rev-stats">${addH}${delH}</span>` +
          `</button>${revIco}</div>`
        );
      }).join("");
      listEl.querySelectorAll("[data-gpath]").forEach((btn) => {
        btn.addEventListener("click", () => {
          listEl.querySelectorAll("[data-gpath]").forEach((b) => b.classList.toggle("active", b === btn));
          loadGitFileDiff(btn.dataset.gpath, btn.dataset.gabs || "", btn.dataset.gun === "1");
        });
      });
      listEl.querySelectorAll("[data-grev]").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          confirmAndRevertGitFile(btn.dataset.grev, btn.dataset.gabs || "");
        });
      });
    }
    const commits = gs.commits || [];
    if (commitsBox && commitsList) {
      commitsBox.classList.toggle("hidden", commits.length === 0 || state.reviewMode !== "git");
      if ($("git-commits-cnt")) $("git-commits-cnt").textContent = String(commits.length);
      commitsList.innerHTML = commits.map((cm) => (
        `<div class="gc-item" title="${escHtml(`${cm.short} · ${cm.author} · ${cm.subject}`)}">` +
        `<span class="gc-hash">${escHtml(cm.short)}</span>` +
        `<span class="gc-subj">${escHtml(cm.subject)}</span>` +
        `<span class="gc-time">${escHtml(cm.rel_time)}</span>` +
        `</div>`
      )).join("");
    }
    syncInspectorBadges();
  }

  async function loadGitStatusForActive(autoOpenFirst = false) {
    const listEl = $("insp-review-list");
    if (listEl && state.reviewMode === "git" && !state.gitStatus) {
      listEl.innerHTML = '<div class="empty-hint" style="padding:12px 8px;">正在读取 Git 状态...</div>';
    }
    const { pid, hintPath } = getActiveGitQueryParams();
    try {
      const qs = `project_id=${encodeURIComponent(pid)}&path=${encodeURIComponent(hintPath)}`;
      state.gitStatus = await api(`/api/git/status?${qs}`);
    } catch (err) {
      state.gitStatus = { is_git: false, error: err.message };
    }
    if (state.inspectorOpen && state.inspectorTab === "review" && state.reviewMode === "git") {
      renderGitStatusList();
      const files = (state.gitStatus && state.gitStatus.files) || [];
      if (files.length && (autoOpenFirst || !state.gitSelectedFile || !files.some((f) => f.path === state.gitSelectedFile))) {
        const first = files[0];
        state.gitSelectedFile = first.path;
        renderGitStatusList();
        loadGitFileDiff(first.path, first.abs_path, first.untracked);
      }
    } else {
      syncInspectorBadges();
    }
  }

  document.querySelectorAll(".rev-seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.reviewMode = btn.dataset.revMode === "turn" ? "turn" : "git";
      syncReviewModeUi();
      if (state.reviewMode === "git") {
        loadGitStatusForActive(true);
      } else {
        if ($("git-branch-pill")) $("git-branch-pill").classList.add("hidden");
        renderReviewInspectorList();
      }
    });
  });
  if ($("git-refresh-btn")) {
    $("git-refresh-btn").addEventListener("click", () => {
      state.reviewMode = "git";
      syncReviewModeUi();
      loadGitStatusForActive(false);
    });
  }
  if ($("git-menu-btn")) {
    $("git-menu-btn").addEventListener("click", () => {
      closePopovers();
      openReviewInspector("", "git");
    });
  }

  // 6. 子代理 (Subagents) 实时透视
  function renderSubagentsList() {
    const listEl = $("insp-sub-list");
    if (!listEl) return;
    if (!state.subagents.length) {
      listEl.innerHTML = '<div class="empty-hint" style="padding:14px 8px;">当前会话暂无派生子代理</div>';
      if ($("insp-sub-viewer")) $("insp-sub-viewer").innerHTML = '<div class="empty-hint">当主会话调用 browser / research / self 或 /swarm 子代理时会在此实时显示</div>';
      if ($("sub-open-main-btn")) $("sub-open-main-btn").classList.add("hidden");
      return;
    }
    listEl.innerHTML = state.subagents.map((s) => {
      const isAct = s.id === state.activeSubagentId;
      const runDot = s.run_state === "RUN_STATE_RUNNING"
        ? '<span class="run-dots-grid" title="运行中"><i></i><i></i><i></i><i></i></span>'
        : `<span class="conv-time">${escHtml(formatRelativeTime(s.mtime || 0, s.updated_text))}</span>`;
      return (
        `<button type="button" class="insp-rev-item${isAct ? " active" : ""}" data-sub-id="${escHtml(s.id)}" title="${escHtml(s.preview || s.id)}">` +
        `<span class="insp-rev-name">${escHtml(s.title)} <small style="color:var(--muted)">(${s.msg_count})</small></span>` +
        `${runDot}</button>`
      );
    }).join("");
    listEl.querySelectorAll("[data-sub-id]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sid = btn.dataset.subId || "";
        if (!sid) return;
        listEl.querySelectorAll("[data-sub-id]").forEach((b) => b.classList.toggle("active", b === btn));
        inspectSubagentDetail(sid);
      });
    });
  }

  async function inspectSubagentDetail(subId) {
    state.activeSubagentId = subId;
    const viewer = $("insp-sub-viewer");
    if ($("sub-open-main-btn")) $("sub-open-main-btn").classList.toggle("hidden", !subId);
    if (!viewer) return;
    viewer.innerHTML = '<div class="empty-hint">正在读取子代理对话日志...</div>';
    try {
      const data = await api(`/api/conversations/${encodeURIComponent(subId)}?tail=60`);
      const msgs = data.messages || [];
      if (!msgs.length) {
        viewer.innerHTML = '<div class="empty-hint">子代理尚无输出记录</div>';
        return;
      }
      viewer.innerHTML = msgs.map((m) => {
        const roleCls = m.role === "user" ? "user" : "assistant";
        const roleLbl = m.role === "user" ? "Task / Message" : "Subagent";
        const traceInfo = Array.isArray(m.trace) && m.trace.length
          ? `<div class="sub-trace-chips">步骤 (${m.trace.length})：${escHtml(m.trace.slice(-4).map((t) => t.label || "step").join(" → "))}</div>`
          : "";
        const body = m.content ? `<div class="md">${renderMarkdown(String(m.content).slice(0, 6000)).html}</div>` : "";
        if (!traceInfo && !body) return "";
        return (
          `<div class="sub-msg-card ${roleCls}">` +
          `<div class="sub-msg-role"><span>${roleLbl}</span><span>${escHtml(formatMsgTime(m.created_at))}</span></div>` +
          `${traceInfo}${body}</div>`
        );
      }).filter(Boolean).join("") || '<div class="empty-hint">子代理尚无文本输出</div>';
      viewer.scrollTop = viewer.scrollHeight;
    } catch (err) {
      viewer.innerHTML = `<div class="empty-hint">加载失败：${escHtml(err.message)}</div>`;
    }
  }

  async function loadSubagentsForActive(autoSelect = false) {
    if (!state.activeId || state.draftMode) {
      state.subagents = [];
      syncInspectorBadges();
      return;
    }
    const cid = state.activeId;
    try {
      const data = await api(`/api/conversations/${encodeURIComponent(cid)}/subagents`);
      if (state.activeId !== cid) return;
      state.subagents = Array.isArray(data.subagents) ? data.subagents : [];
    } catch {
      if (state.activeId !== cid) return;
      state.subagents = [];
    }
    syncInspectorBadges();
    if (state.inspectorOpen && state.inspectorTab === "subagents") {
      renderSubagentsList();
      if (autoSelect && state.subagents.length && (!state.activeSubagentId || !state.subagents.some((s) => s.id === state.activeSubagentId))) {
        inspectSubagentDetail(state.subagents[0].id);
        renderSubagentsList();
      }
    }
  }

  if ($("subagents-menu-btn")) {
    $("subagents-menu-btn").addEventListener("click", () => {
      closePopovers();
      openInspector("subagents");
    });
  }
  if ($("sub-refresh-btn")) $("sub-refresh-btn").addEventListener("click", () => loadSubagentsForActive(true));
  if ($("sub-open-main-btn")) {
    $("sub-open-main-btn").addEventListener("click", () => {
      if (!state.activeSubagentId || !state.activeId) return;
      state.parentConvReturnId = state.activeId;
      const subObj = state.subagents.find((s) => s.id === state.activeSubagentId);
      const targetSub = state.activeSubagentId;
      closeInspector();
      selectConversation(targetSub);
      if ($("subagent-banner")) {
        $("subagent-banner-text").textContent = `正在查看子代理：${(subObj && subObj.title) || targetSub.slice(0, 8)}`;
        $("subagent-banner").classList.remove("hidden");
      }
    });
  }
  if ($("subagent-back-btn")) {
    $("subagent-back-btn").addEventListener("click", () => {
      const ret = state.parentConvReturnId;
      state.parentConvReturnId = "";
      if ($("subagent-banner")) $("subagent-banner").classList.add("hidden");
      if (ret) selectConversation(ret);
    });
  }

  // 7. Extensions 扩展中心（MCP + Sidecars & Hooks Tabs）
  function renderMcpList() {
    const box = $("mcp-list");
    if (!box) return;
    const list = state.mcpServers || [];
    if ($("ext-cnt-mcp")) $("ext-cnt-mcp").textContent = String(list.length);
    if (!list.length) {
      box.innerHTML = '<div class="empty-hint">暂未配置 MCP 服务器（可通过 <code>agy mcp add</code> 或启用带 MCP 的插件添加）</div>';
      return;
    }
    box.innerHTML = list.map((s) => {
      const rightCtrl = s.editable
        ? `<label class="ios-switch" title="${s.enabled ? "禁用 MCP" : "启用 MCP"}"><input type="checkbox" class="mcp-toggle-chk" data-mcp-name="${escHtml(s.name)}" ${s.enabled ? "checked" : ""} /><span class="ios-switch-track"></span></label>`
        : `<span class="plugin-status-pill${s.enabled ? "" : " off"}">${s.enabled ? "跟随插件启用" : "随插件禁用"}</span>`;
      const envTags = (s.env_keys || []).map((k) => `<span class="plugin-cap-tag">env:${escHtml(k)}</span>`).join("");
      const srcTag = s.source === "plugin" ? `插件: ${s.plugin_id}` : "全局 mcp_config.json";
      return (
        `<div class="plugin-card${s.enabled ? "" : " disabled"}">` +
        `<div class="plugin-card-head">` +
        `<div class="plugin-card-title"><strong>${escHtml(s.name)}</strong><span class="plugin-ver">${escHtml(s.transport)}</span></div>` +
        `${rightCtrl}</div>` +
        `${s.target ? `<p class="plugin-desc" style="font-family:ui-monospace,monospace;font-size:11.3px;">${escHtml(s.target)}</p>` : ""}` +
        `<div class="plugin-caps"><span class="plugin-cap-tag">${escHtml(srcTag)}</span>${envTags}</div>` +
        `</div>`
      );
    }).join("");
    box.querySelectorAll(".mcp-toggle-chk").forEach((chk) => {
      chk.addEventListener("change", async () => {
        const sname = chk.dataset.mcpName || "";
        const want = chk.checked;
        chk.disabled = true;
        try {
          const res = await api("/api/mcp/toggle", { method: "POST", body: JSON.stringify({ name: sname, enabled: want }) });
          if (Array.isArray(res.servers)) state.mcpServers = res.servers;
          renderMcpList();
          showToast(`MCP ${sname} 已${want ? "启用" : "禁用"}`, 2200, { type: "success" });
        } catch (err) {
          chk.checked = !want;
          showToast("切换 MCP 失败：" + err.message, 3000, { type: "error" });
        } finally {
          chk.disabled = false;
        }
      });
    });
  }

  const openSidecarLogs = new Set();
  const sidecarBusySet = new Set();
  let sidecarLogQuery = "";
  let sidecarAutoTimer = 0;

  function setSidecarAutoRefresh(on) {
    const enabled = Boolean(on);
    if (sidecarAutoTimer) {
      clearInterval(sidecarAutoTimer);
      sidecarAutoTimer = 0;
    }
    const btn = $("sc-autorefresh-btn");
    if (btn) {
      btn.classList.toggle("active", enabled);
      btn.setAttribute("aria-pressed", enabled ? "true" : "false");
      btn.textContent = enabled ? "自动刷新中 (5s)" : "自动刷新";
    }
    if (enabled) {
      sidecarAutoTimer = setInterval(() => {
        const modalOpen = $("plugins-modal") && !$("plugins-modal").classList.contains("hidden");
        if (!modalOpen || state.extTab !== "sidecars" || document.hidden) return;
        loadSidecarsAndHooks();
      }, 5000);
    }
  }

  function renderSidecarsAndHooks() {
    const box = $("sidecars-list");
    if (!box) return;
    const d = state.sidecarsData || { sidecars: [], hooks: [] };
    const scs = d.sidecars || [];
    const hks = d.hooks || [];
    const kw = sidecarLogQuery.trim().toLowerCase();
    if ($("ext-cnt-sidecars")) $("ext-cnt-sidecars").textContent = String(scs.length + hks.length);
    const parts = [];
    parts.push(`<div class="ext-sec-title">Sidecars &amp; 定时自动化 (${scs.length})</div>`);
    if (!scs.length) {
      parts.push('<div class="empty-hint" style="padding:10px;">暂无已注册 Sidecar</div>');
    } else {
      for (const s of scs) {
        const isBusy = sidecarBusySet.has(s.id);
        const stPill = s.alive === true
          ? `<span class="plugin-status-pill">运行中${s.pid ? ` · ${s.pid}` : ""}</span>`
          : (s.enabled
            ? `<span class="plugin-status-pill">${s.kind === "schedule" ? "定时已启用" : "已启用"}</span>`
            : '<span class="plugin-status-pill off">已禁用</span>');
        const ctrlParts = [stPill];
        if (s.can_restart) {
          ctrlParts.push(`<button type="button" class="fv-tbtn sc-restart-btn" data-sc-id="${escHtml(s.id)}" data-sc-name="${escHtml(s.display_name)}"${isBusy ? " disabled" : ""}>重启</button>`);
        }
        if (s.can_toggle) {
          ctrlParts.push(
            `<label class="ios-switch" title="${s.enabled ? "禁用 Sidecar" : "启用 Sidecar"}">` +
            `<input type="checkbox" class="sc-toggle-chk" data-sc-id="${escHtml(s.id)}" data-sc-name="${escHtml(s.display_name)}"${s.enabled ? " checked" : ""}${isBusy ? " disabled" : ""} />` +
            `<span class="ios-switch-track"></span></label>`
          );
        } else if (s.is_self) {
          ctrlParts.push('<span class="plugin-ver" title="防止断开当前远程会话连接">受保护</span>');
        }
        const caps = [`restart: ${s.restart_policy}`];
        if (s.command) caps.push(s.command);
        if (s.schedule) caps.push(`cron: ${s.schedule}`);
        const rawLines = Array.isArray(s.log_tail) ? s.log_tail : [];
        const shownLines = kw ? rawLines.filter((ln) => String(ln).toLowerCase().includes(kw)) : rawLines;
        const isLogOpen = openSidecarLogs.has(s.id) || (Boolean(kw) && shownLines.length > 0);
        const logSummary = kw
          ? `查看日志（匹配 ${shownLines.length} / ${rawLines.length} 行，已脱敏）`
          : `查看最近日志（${rawLines.length} 行，已脱敏）`;
        const logBody = shownLines.length
          ? escHtml(shownLines.join("\n"))
          : (kw ? `未匹配关键字 “${escHtml(sidecarLogQuery.trim())}”` : "暂无日志输出");
        const logHtml = rawLines.length || s.log_mtime
          ? `<details class="sc-log-details" data-sc-log="${escHtml(s.id)}"${isLogOpen ? " open" : ""}>` +
            `<summary><span>${logSummary}</span><button type="button" class="fv-tbtn sc-log-refresh-btn" data-sc-id="${escHtml(s.id)}">刷新日志</button></summary>` +
            `<pre class="sc-log-pre">${logBody}</pre></details>`
          : "";
        parts.push(
          `<div class="plugin-card${s.enabled || s.alive === true ? "" : " disabled"}">` +
          `<div class="plugin-card-head"><div class="plugin-card-title"><strong>${escHtml(s.display_name)}</strong><span class="plugin-ver">${escHtml(s.id)}</span></div><div class="sc-card-acts">${ctrlParts.join("")}</div></div>` +
          `${s.description ? `<p class="plugin-desc">${escHtml(s.description)}</p>` : ""}` +
          `<div class="plugin-caps">${caps.map((c) => `<span class="plugin-cap-tag">${escHtml(c)}</span>`).join("")}</div>` +
          `${logHtml}</div>`
        );
      }
    }
    parts.push(`<div class="ext-sec-title" style="margin-top:8px;">Hooks (${hks.length})</div>`);
    if (!hks.length) {
      parts.push('<div class="empty-hint" style="padding:10px;">暂无已配置 Hook</div>');
    } else {
      for (const h of hks) {
        const evHtml = (h.events || []).map((ev) => `<span class="plugin-cap-tag">${escHtml(ev.event)}: ${escHtml(ev.matcher)}</span>`).join("");
        parts.push(
          `<div class="plugin-card${h.enabled ? "" : " disabled"}">` +
          `<div class="plugin-card-head"><div class="plugin-card-title"><strong>${escHtml(h.name)}</strong></div>` +
          `<span class="plugin-status-pill${h.enabled ? "" : " off"}">${h.enabled ? "已启用" : "已禁用"}</span></div>` +
          `${evHtml ? `<div class="plugin-caps">${evHtml}</div>` : ""}</div>`
        );
      }
    }
    box.innerHTML = parts.join("");

    box.querySelectorAll("details.sc-log-details").forEach((det) => {
      det.addEventListener("toggle", () => {
        const sid = det.dataset.scLog || "";
        if (!sid) return;
        if (det.open) openSidecarLogs.add(sid);
        else openSidecarLogs.delete(sid);
      });
    });

    box.querySelectorAll(".sc-log-refresh-btn").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.preventDefault();
        e.stopPropagation();
        const sid = btn.dataset.scId || "";
        if (!sid) return;
        openSidecarLogs.add(sid);
        btn.disabled = true;
        try {
          const qs = new URLSearchParams({ id: sid, lines: "120" });
          const res = await api(`/api/system/sidecars/logs?${qs.toString()}`);
          const target = (state.sidecarsData && state.sidecarsData.sidecars || []).find((x) => x.id === sid);
          if (target && Array.isArray(res.lines)) {
            target.log_tail = res.lines;
            target.log_mtime = res.mtime || target.log_mtime;
          }
          renderSidecarsAndHooks();
          showToast("日志已刷新", 1500);
        } catch (err) {
          showToast("刷新日志失败：" + (err.message || err), 2600, { type: "error" });
          btn.disabled = false;
        }
      });
    });

    box.querySelectorAll(".sc-toggle-chk").forEach((chk) => {
      chk.addEventListener("change", async () => {
        const sid = chk.dataset.scId || "";
        const sname = chk.dataset.scName || sid;
        const wantEnable = Boolean(chk.checked);
        if (!wantEnable) {
          const ok = await showConfirmDialog(
            `禁用 ${sname}？`,
            `将在 config.json 中禁用 Sidecar「${sid}」；若存在运行中的托管进程将发送停止信号。`,
            "确认禁用"
          );
          if (!ok) {
            chk.checked = true;
            return;
          }
        }
        sidecarBusySet.add(sid);
        renderSidecarsAndHooks();
        try {
          const res = await api("/api/system/sidecars/control", {
            method: "POST",
            body: JSON.stringify({ id: sid, action: wantEnable ? "enable" : "disable" }),
          });
          showToast(res.message || (wantEnable ? "已启用" : "已禁用"), 3200, { type: "success" });
        } catch (err) {
          showToast("操作失败：" + (err.message || err), 3400, { type: "error" });
        } finally {
          sidecarBusySet.delete(sid);
          await loadSidecarsAndHooks();
        }
      });
    });

    box.querySelectorAll(".sc-restart-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const sid = btn.dataset.scId || "";
        const sname = btn.dataset.scName || sid;
        const ok = await showConfirmDialog(
          `重启 ${sname}？`,
          `将向 Sidecar「${sid}」发送退出信号，由桌面端按 restart_policy 自动重新拉起。`,
          "确认重启"
        );
        if (!ok) return;
        sidecarBusySet.add(sid);
        renderSidecarsAndHooks();
        try {
          const res = await api("/api/system/sidecars/control", {
            method: "POST",
            body: JSON.stringify({ id: sid, action: "restart" }),
          });
          showToast(res.message || "已触发重启", 3200, { type: "success" });
          setTimeout(() => {
            const modalOpen = $("plugins-modal") && !$("plugins-modal").classList.contains("hidden");
            if (modalOpen && state.extTab === "sidecars") loadSidecarsAndHooks();
          }, 1600);
        } catch (err) {
          showToast("重启失败：" + (err.message || err), 3400, { type: "error" });
        } finally {
          sidecarBusySet.delete(sid);
          await loadSidecarsAndHooks();
        }
      });
    });
  }
  if ($("sc-log-filter")) {
    $("sc-log-filter").addEventListener("input", (e) => {
      sidecarLogQuery = String(e.target.value || "");
      renderSidecarsAndHooks();
    });
  }
  if ($("sc-autorefresh-btn")) {
    $("sc-autorefresh-btn").addEventListener("click", () => setSidecarAutoRefresh(!sidecarAutoTimer));
  }

  async function loadMcpServers() {
    try {
      const res = await api("/api/mcp");
      state.mcpServers = Array.isArray(res.servers) ? res.servers : [];
    } catch { state.mcpServers = []; }
    renderMcpList();
  }
  async function loadSidecarsAndHooks() {
    try {
      state.sidecarsData = await api("/api/system/sidecars");
    } catch { state.sidecarsData = { sidecars: [], hooks: [] }; }
    renderSidecarsAndHooks();
  }

  function switchExtTab(tab) {
    state.extTab = tab;
    document.querySelectorAll(".ext-tab").forEach((b) => b.classList.toggle("active", b.dataset.extTab === tab));
    if ($("ext-panel-plugins")) $("ext-panel-plugins").classList.toggle("hidden", tab !== "plugins");
    if ($("ext-panel-mcp")) $("ext-panel-mcp").classList.toggle("hidden", tab !== "mcp");
    if ($("ext-panel-sidecars")) $("ext-panel-sidecars").classList.toggle("hidden", tab !== "sidecars");
    if (tab === "mcp") loadMcpServers();
    else if (tab === "sidecars") loadSidecarsAndHooks();
    if (tab !== "sidecars") setSidecarAutoRefresh(false);
  }
  document.querySelectorAll(".ext-tab").forEach((b) => {
    b.addEventListener("click", () => switchExtTab(b.dataset.extTab || "plugins"));
  });
  if ($("plugins-nav-btn")) {
    $("plugins-nav-btn").addEventListener("click", () => {
      loadMcpServers();
      loadSidecarsAndHooks();
    });
  }
  if ($("plugins-refresh-btn")) {
    $("plugins-refresh-btn").addEventListener("click", () => {
      loadMcpServers();
      loadSidecarsAndHooks();
    });
  }

  // 8. 权限预设下拉切换 & 终端沙盒开关
  if ($("perm-badge")) {
    $("perm-badge").addEventListener("click", (e) => {
      e.stopPropagation();
      const menu = $("perm-menu");
      if (!menu) return;
      const willOpen = menu.classList.contains("hidden");
      closePopovers();
      if (willOpen) {
        menu.classList.remove("hidden");
        $("perm-badge").classList.add("open");
      }
    });
  }
  document.querySelectorAll("#perm-menu .perm-opt").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const preset = btn.dataset.preset || "";
      if (!preset) return;
      closePopovers();
      try {
        const res = await api("/api/settings/permissions", {
          method: "POST",
          body: JSON.stringify({ preset }),
        });
        applyHostAuthMeta(res);
        showToast(`权限预设已切换为 ${res.permission_label}（已写入 config.json，新建/后续调用生效）`, 3000, { type: "success" });
      } catch (err) {
        showToast("更新权限失败：" + err.message, 3000, { type: "error" });
      }
    });
  });
  if ($("perm-sandbox-chk")) {
    $("perm-sandbox-chk").addEventListener("change", async (e) => {
      e.stopPropagation();
      const want = $("perm-sandbox-chk").checked;
      try {
        const res = await api("/api/settings/permissions", {
          method: "POST",
          body: JSON.stringify({ terminal_sandbox: want }),
        });
        applyHostAuthMeta(res);
        showToast(`终端沙盒已${want ? "开启" : "关闭"}（已写入 config.json）`, 2400, { type: "success" });
      } catch (err) {
        $("perm-sandbox-chk").checked = !want;
        showToast("更新失败：" + err.message, 2800, { type: "error" });
      }
    });
  }

  // 9. 会话内全文搜索 & 轮次目录跳转 (Ctrl+F)
  let inConvHits = [];
  let inConvIdx = -1;
  function clearInConvHighlights() {
    msgContainer.querySelectorAll(".msg.inconv-hit, .msg.inconv-hit-cur").forEach((el) => {
      el.classList.remove("inconv-hit", "inconv-hit-cur");
    });
    inConvHits = [];
    inConvIdx = -1;
    if ($("inconv-count")) $("inconv-count").textContent = "0/0";
  }
  function populateInConvToc() {
    const sel = $("inconv-toc");
    if (!sel) return;
    const users = Array.from(msgContainer.querySelectorAll(".msg.user"));
    const opts = ['<option value="">轮次目录 (' + users.length + ')…</option>'];
    users.forEach((el, i) => {
      const b = el.querySelector(".bubble");
      const raw = (b ? b.textContent : el.textContent || "").replace(/\s+/g, " ").trim();
      const label = `#${i + 1} ${raw.slice(0, 26)}${raw.length > 26 ? "…" : ""}`;
      opts.push(`<option value="${escHtml(el.dataset.msgId || String(i))}">${escHtml(label)}</option>`);
    });
    sel.innerHTML = opts.join("");
  }
  function runInConvSearch(kw) {
    clearInConvHighlights();
    const q = String(kw || "").trim().toLowerCase();
    if (!q) return;
    const nodes = Array.from(msgContainer.querySelectorAll(".msg:not(.filter-hidden)"));
    nodes.forEach((el) => {
      if ((el.textContent || "").toLowerCase().includes(q)) {
        el.classList.add("inconv-hit");
        inConvHits.push(el);
      }
    });
    if (inConvHits.length) jumpInConvHit(inConvHits.length - 1);
  }
  function jumpInConvHit(idx) {
    if (!inConvHits.length) return;
    inConvHits.forEach((el) => el.classList.remove("inconv-hit-cur"));
    inConvIdx = ((idx % inConvHits.length) + inConvHits.length) % inConvHits.length;
    const target = inConvHits[inConvIdx];
    target.classList.add("inconv-hit-cur");
    target.scrollIntoView({ behavior: "smooth", block: "center" });
    if ($("inconv-count")) $("inconv-count").textContent = `${inConvIdx + 1}/${inConvHits.length}`;
  }
  function openInConvSearch() {
    if (!$("inconv-bar")) return;
    populateInConvToc();
    $("inconv-bar").classList.remove("hidden");
    applyMsgStreamFilter();
    setTimeout(() => { if ($("inconv-input")) { $("inconv-input").focus(); $("inconv-input").select(); } }, 20);
  }
  function closeInConvSearch() {
    clearInConvHighlights();
    if ($("inconv-input")) $("inconv-input").value = "";
    if ($("inconv-bar")) $("inconv-bar").classList.add("hidden");
    applyMsgStreamFilter();
  }
  if ($("inconv-search-btn")) $("inconv-search-btn").addEventListener("click", () => { closePopovers(); openInConvSearch(); });
  if ($("inconv-close")) $("inconv-close").addEventListener("click", closeInConvSearch);
  if ($("inconv-input")) {
    $("inconv-input").addEventListener("input", (e) => runInConvSearch(e.target.value));
    $("inconv-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        if (inConvHits.length) jumpInConvHit(inConvIdx + (e.shiftKey ? -1 : 1));
      } else if (e.key === "Escape") {
        e.preventDefault();
        closeInConvSearch();
      }
    });
  }
  if ($("inconv-prev")) $("inconv-prev").addEventListener("click", () => jumpInConvHit(inConvIdx - 1));
  if ($("inconv-next")) $("inconv-next").addEventListener("click", () => jumpInConvHit(inConvIdx + 1));
  if ($("inconv-toc")) {
    $("inconv-toc").addEventListener("change", () => {
      const mid = $("inconv-toc").value;
      if (!mid) return;
      const target = msgContainer.querySelector(`.msg.user[data-msg-id="${CSS.escape(mid)}"]`);
      if (target) {
        if (target.classList.contains("filter-hidden")) setMsgStreamFilter("all", true);
        target.scrollIntoView({ behavior: "smooth", block: "start" });
      }
      $("inconv-toc").value = "";
    });
  }

  // 消息流轻量体验：引用复用 / 一键复制最新回复(MD) / 类型筛选胶囊 / 触屏长按操作表
  function quoteMessageText(rawText) {
    const raw = String(rawText || "").trim();
    if (!raw) return;
    const snippet = raw.split(/\r?\n/).slice(0, 6).join("\n").slice(0, 320);
    const quoted = snippet.split("\n").map((line) => `> ${line}`).join("\n") + "\n\n";
    const curVal = promptInput.value || "";
    promptInput.value = curVal ? `${curVal.replace(/\s*$/, "")}\n\n${quoted}` : quoted;
    promptInput.style.height = "auto";
    promptInput.style.height = Math.min(promptInput.scrollHeight, 132) + "px";
    syncSendReady();
    promptInput.focus();
    showToast("已引用到输入框", 1600);
  }

  function getMsgElementCopyText(msgEl) {
    if (!msgEl) return "";
    const mid = msgEl.dataset.msgId || "";
    if (mid && rawMsgMap.has(mid)) return String(rawMsgMap.get(mid) || "").trim();
    const contentEl = msgEl.querySelector(".md") || msgEl.querySelector(".bubble");
    return contentEl ? String(contentEl.innerText || "").trim() : "";
  }

  const MSG_FILTER_LABELS = { all: "全部", user: "提问", files: "含改动", error: "报错" };
  let activeMsgFilter = "all";

  function msgMatchesFilter(el, mode) {
    if (mode === "all") return true;
    if (mode === "user") return el.classList.contains("user") || Boolean(el.querySelector(".question-card"));
    if (mode === "files") return Boolean(el.querySelector(".files-changed-card"));
    if (mode === "error") return el.classList.contains("error");
    return true;
  }

  function applyMsgStreamFilter() {
    const allMsgs = Array.from(msgContainer.querySelectorAll(".msg"));
    const counts = { user: 0, files: 0, error: 0 };
    let shown = 0;
    for (const el of allMsgs) {
      if (msgMatchesFilter(el, "user")) counts.user += 1;
      if (msgMatchesFilter(el, "files")) counts.files += 1;
      if (msgMatchesFilter(el, "error")) counts.error += 1;
      const keep = msgMatchesFilter(el, activeMsgFilter);
      el.classList.toggle("filter-hidden", !keep);
      if (keep) shown += 1;
    }
    ["user", "files", "error"].forEach((k) => {
      const node = document.querySelector(`.mf-cnt[data-mfcnt="${k}"]`);
      if (node) node.textContent = String(counts[k]);
    });
    document.querySelectorAll("#msg-filter-row .mf-chip").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mfilter === activeMsgFilter);
    });
    const banner = $("msg-filter-banner");
    const barOpen = $("inconv-bar") && !$("inconv-bar").classList.contains("hidden");
    if (banner) {
      const showBanner = activeMsgFilter !== "all" && !barOpen && Boolean(state.activeId);
      banner.classList.toggle("hidden", !showBanner);
      if (showBanner && $("msg-filter-banner-text")) {
        $("msg-filter-banner-text").textContent = `筛选：${MSG_FILTER_LABELS[activeMsgFilter] || activeMsgFilter}（${shown} / ${allMsgs.length} 条）`;
      }
    }
  }

  function setMsgStreamFilter(mode, silent = false) {
    activeMsgFilter = MSG_FILTER_LABELS[mode] ? mode : "all";
    applyMsgStreamFilter();
    const kw = $("inconv-input") ? $("inconv-input").value : "";
    if (kw) runInConvSearch(kw);
    if (!silent && activeMsgFilter !== "all") {
      const visible = msgContainer.querySelectorAll(".msg:not(.filter-hidden)");
      if (!visible.length) showToast(`当前已加载消息中没有“${MSG_FILTER_LABELS[activeMsgFilter]}”记录`, 2000);
    }
  }

  document.querySelectorAll("#msg-filter-row .mf-chip").forEach((btn) => {
    btn.addEventListener("click", () => setMsgStreamFilter(btn.dataset.mfilter || "all"));
  });
  if ($("msg-filter-clear-btn")) {
    $("msg-filter-clear-btn").addEventListener("click", () => setMsgStreamFilter("all", true));
  }

  if ($("copy-latest-btn")) {
    $("copy-latest-btn").addEventListener("click", async () => {
      closePopovers();
      const msgs = (state.lastPayload && Array.isArray(state.lastPayload.messages)) ? state.lastPayload.messages : [];
      let latest = "";
      for (let i = msgs.length - 1; i >= 0; i -= 1) {
        const m = msgs[i];
        if (m && m.role === "assistant" && !m.intermediate && String(m.content || "").trim()) {
          latest = String(m.content).trim();
          break;
        }
      }
      if (!latest) {
        for (let i = msgs.length - 1; i >= 0; i -= 1) {
          const m = msgs[i];
          if (m && m.role === "assistant" && String(m.content || "").trim()) {
            latest = String(m.content).trim();
            break;
          }
        }
      }
      if (!latest) {
        showToast("当前会话暂无可复制的回复", 2000);
        return;
      }
      try {
        await navigator.clipboard.writeText(latest);
        showToast(`已复制最新回复（${latest.length} 字）`, 2000, { type: "success" });
      } catch {
        showToast("复制失败，请检查剪贴板权限", 2400, { type: "error" });
      }
    });
  }

  // 触屏长按消息底栏操作表
  let sheetTargetMsgId = "";
  let sheetTargetText = "";
  let lpTimer = 0;
  let lpStartX = 0;
  let lpStartY = 0;
  let lpLastFiredAt = 0;

  function ensureMsgActionSheet() {
    let sheet = $("msg-sheet");
    if (sheet) return sheet;
    sheet = document.createElement("div");
    sheet.id = "msg-sheet";
    sheet.className = "msg-sheet-backdrop hidden";
    sheet.setAttribute("role", "dialog");
    sheet.setAttribute("aria-modal", "true");
    sheet.setAttribute("aria-label", "消息操作");
    sheet.innerHTML =
      '<div class="msg-sheet-card">' +
      '<div id="msg-sheet-preview" class="msg-sheet-preview"></div>' +
      '<button type="button" id="msg-sheet-copy" class="msg-sheet-btn">复制全文 / Markdown</button>' +
      '<button type="button" id="msg-sheet-quote" class="msg-sheet-btn">引用并继续提问</button>' +
      '<button type="button" id="msg-sheet-review" class="msg-sheet-btn hidden">查看本轮改动文件</button>' +
      '<div class="msg-sheet-gap"></div>' +
      '<button type="button" id="msg-sheet-cancel" class="msg-sheet-btn cancel">取消</button>' +
      '</div>';
    document.body.appendChild(sheet);
    sheet.addEventListener("click", (e) => { if (e.target === sheet) closeMsgActionSheet(); });
    $("msg-sheet-cancel").addEventListener("click", closeMsgActionSheet);
    $("msg-sheet-copy").addEventListener("click", async () => {
      const txt = sheetTargetText;
      closeMsgActionSheet();
      if (!txt) return;
      try {
        await navigator.clipboard.writeText(txt);
        showToast("已复制到剪贴板", 1800, { type: "success" });
      } catch {
        showToast("复制失败", 2200, { type: "error" });
      }
    });
    $("msg-sheet-quote").addEventListener("click", () => {
      const txt = sheetTargetText;
      closeMsgActionSheet();
      quoteMessageText(txt);
    });
    $("msg-sheet-review").addEventListener("click", () => {
      const mid = sheetTargetMsgId;
      closeMsgActionSheet();
      if (!mid) return;
      const el = msgContainer.querySelector(`.msg[data-msg-id="${CSS.escape(mid)}"] .fc-review-btn`);
      if (el) el.click();
    });
    return sheet;
  }

  function openMsgActionSheet(msgEl) {
    const txt = getMsgElementCopyText(msgEl);
    const hasReview = Boolean(msgEl.querySelector(".fc-review-btn"));
    if (!txt && !hasReview) return;
    const sheet = ensureMsgActionSheet();
    sheetTargetMsgId = msgEl.dataset.msgId || "";
    sheetTargetText = txt;
    const roleLabel = msgEl.classList.contains("user") ? "我的消息" : (msgEl.classList.contains("error") ? "错误提示" : "AI 回复");
    const oneLine = txt.replace(/\s+/g, " ").slice(0, 56);
    $("msg-sheet-preview").textContent = oneLine ? `${roleLabel} · ${oneLine}${txt.length > 56 ? "…" : ""}` : roleLabel;
    $("msg-sheet-copy").textContent = msgEl.classList.contains("assistant") ? "复制回复 (Markdown)" : "复制消息全文";
    $("msg-sheet-copy").classList.toggle("hidden", !txt);
    $("msg-sheet-quote").classList.toggle("hidden", !txt);
    $("msg-sheet-review").classList.toggle("hidden", !hasReview);
    sheet.classList.remove("hidden");
  }

  function closeMsgActionSheet() {
    const sheet = $("msg-sheet");
    if (sheet) sheet.classList.add("hidden");
  }

  function cancelMsgLongPress() {
    if (lpTimer) {
      clearTimeout(lpTimer);
      lpTimer = 0;
    }
  }

  msgContainer.addEventListener("touchstart", (e) => {
    cancelMsgLongPress();
    if (!e.touches || e.touches.length !== 1) return;
    if (e.target.closest("button, a, input, textarea, select, summary, pre, code.inline")) return;
    const msgEl = e.target.closest(".msg");
    if (!msgEl || msgEl.classList.contains("trace-only")) return;
    const t = e.touches[0];
    lpStartX = t.clientX;
    lpStartY = t.clientY;
    lpTimer = setTimeout(() => {
      lpTimer = 0;
      const sel = window.getSelection ? String(window.getSelection() || "") : "";
      if (sel.trim()) return;
      lpLastFiredAt = Date.now();
      if (navigator.vibrate) {
        try { navigator.vibrate(12); } catch {}
      }
      openMsgActionSheet(msgEl);
    }, 460);
  }, { passive: true });
  msgContainer.addEventListener("touchmove", (e) => {
    if (!lpTimer || !e.touches || !e.touches.length) return;
    const t = e.touches[0];
    if (Math.hypot(t.clientX - lpStartX, t.clientY - lpStartY) > 10) cancelMsgLongPress();
  }, { passive: true });
  msgContainer.addEventListener("touchend", cancelMsgLongPress, { passive: true });
  msgContainer.addEventListener("touchcancel", cancelMsgLongPress, { passive: true });
  msgContainer.addEventListener("click", (e) => {
    if (Date.now() - lpLastFiredAt < 380) {
      e.preventDefault();
      e.stopPropagation();
    }
  }, true);

  // 10. 拖拽文件/图片到主画布上传
  (function initDragDropUpload() {
    const pane = $("main-pane");
    const overlay = $("drop-overlay");
    if (!pane || !overlay) return;
    let dragDepth = 0;
    const hasFiles = (e) => e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files");
    pane.addEventListener("dragenter", (e) => {
      if (!state.authenticated || !hasFiles(e)) return;
      e.preventDefault();
      dragDepth += 1;
      overlay.classList.remove("hidden");
    });
    pane.addEventListener("dragover", (e) => {
      if (!state.authenticated || !hasFiles(e)) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
    });
    pane.addEventListener("dragleave", (e) => {
      if (!hasFiles(e)) return;
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) overlay.classList.add("hidden");
    });
    pane.addEventListener("drop", (e) => {
      if (!state.authenticated || !hasFiles(e)) return;
      e.preventDefault();
      dragDepth = 0;
      overlay.classList.add("hidden");
      if (e.dataTransfer.files && e.dataTransfer.files.length) {
        uploadBrowserFiles(e.dataTransfer.files);
      }
    });
  })();

  // 11. 浏览器原生语音输入 (Web Speech API)
  (function initVoiceInput() {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    const btn = $("voice-btn");
    if (!SR || !btn) return;
    btn.classList.remove("hidden");
    let rec = null;
    let active = false;
    btn.addEventListener("click", () => {
      if (active && rec) {
        try { rec.stop(); } catch {}
        return;
      }
      try {
        rec = new SR();
        rec.lang = navigator.language || "zh-CN";
        rec.interimResults = false;
        rec.continuous = false;
        rec.onstart = () => {
          active = true;
          btn.classList.add("recording");
          showToast("正在听写，请说话...", 1800);
        };
        rec.onresult = (ev) => {
          const text = Array.from(ev.results || []).map((r) => (r[0] && r[0].transcript) || "").join("").trim();
          if (text) {
            const cur = promptInput.value || "";
            promptInput.value = cur ? `${cur.replace(/\s*$/, "")} ${text}` : text;
            promptInput.style.height = "auto";
            promptInput.style.height = Math.min(promptInput.scrollHeight, 132) + "px";
            syncSendReady();
            promptInput.focus();
          }
        };
        rec.onerror = (ev) => {
          if (ev.error && ev.error !== "no-speech" && ev.error !== "aborted") {
            showToast(`语音输入失败：${ev.error}`, 2600, { type: "warn" });
          }
        };
        rec.onend = () => {
          active = false;
          btn.classList.remove("recording");
        };
        rec.start();
      } catch (err) {
        active = false;
        btn.classList.remove("recording");
        showToast("无法启动语音输入：" + err.message, 2600, { type: "warn" });
      }
    });
  })();

  // 12. 官方实时额度 (agy usage --json) + 会话磁盘占用
  let officialUsagePoll = null;
  function formatResetEta(iso) {
    if (!iso) return "";
    const ts = Date.parse(iso);
    if (Number.isNaN(ts)) return "";
    const diff = Math.max(0, Math.floor((ts - Date.now()) / 1000));
    if (diff < 60) return "即将重置";
    if (diff < 3600) return `${Math.ceil(diff / 60)}m 后重置`;
    const h = Math.floor(diff / 3600);
    if (h < 24) return `${h}h ${Math.floor((diff % 3600) / 60)}m 后重置`;
    return `${Math.floor(h / 24)}d ${h % 24}h 后重置`;
  }
  async function loadOfficialUsageQuota(forceRefresh = false, attempt = 0) {
    const sec = $("usage-official-section");
    const box = $("usage-off-groups");
    const upd = $("usage-off-updated");
    if (!sec || !box) return;
    if (officialUsagePoll) { clearTimeout(officialUsagePoll); officialUsagePoll = null; }
    try {
      const data = await api(`/api/usage/official${forceRefresh ? "?refresh=1" : ""}`);
      if (!data.available) {
        sec.classList.add("hidden");
        return;
      }
      sec.classList.remove("hidden");
      const groups = data.groups || [];
      if (upd) {
        if (data.loading) upd.textContent = "同步中…";
        else if (data.updated_at) upd.textContent = `${formatRelativeTime(data.updated_at)} 更新`;
        else upd.textContent = "";
      }
      if (groups.length) {
        box.innerHTML = groups.map((g) => {
          const bHtml = (g.buckets || []).map((b) => {
            const pct = b.remaining_pct !== null && b.remaining_pct !== undefined ? Math.round(b.remaining_pct) : 0;
            const winLbl = b.window === "5h" ? "5 小时" : (b.window === "weekly" ? "每周" : b.name);
            const cls = pct <= 15 ? "danger" : (pct <= 35 ? "warn" : "");
            const eta = formatResetEta(b.reset_time);
            return (
              `<div class="quota-bucket ${cls}" title="${escHtml(b.description || b.name)}">` +
              `<div class="qb-top"><span>${escHtml(winLbl)}</span><strong>${pct}%</strong></div>` +
              `<div class="usage-bar-track"><div class="usage-bar-fill" style="width:${pct}%"></div></div>` +
              `${eta ? `<div class="qb-eta">${escHtml(eta)}</div>` : ""}` +
              `</div>`
            );
          }).join("");
          return `<div class="quota-group"><div class="qg-name" title="${escHtml(g.description || "")}">${escHtml(g.name)}</div><div class="qg-buckets">${bHtml}</div></div>`;
        }).join("");
      } else if (data.loading) {
        box.innerHTML = '<div class="empty-hint" style="padding:10px 0;">正在后台调用 agy usage --json（约 5–15 秒）...</div>';
      } else if (data.error) {
        box.innerHTML = `<div class="empty-hint" style="padding:10px 0;">获取失败：${escHtml(data.error)}</div>`;
      } else {
        box.innerHTML = '<div class="empty-hint" style="padding:10px 0;">暂无配额数据，点右上角刷新</div>';
      }
      if (data.loading && attempt < 10 && $("usage-modal") && !$("usage-modal").classList.contains("hidden")) {
        officialUsagePoll = setTimeout(() => loadOfficialUsageQuota(false, attempt + 1), 2200);
      }
    } catch {
      sec.classList.add("hidden");
    }
  }
  async function loadConversationsDiskUsage() {
    const listEl = $("usage-disk-list");
    const totEl = $("usage-disk-total");
    if (!listEl) return;
    try {
      const data = await api("/api/conversations/disk-usage");
      if (totEl) totEl.textContent = `${data.total_conversations || 0} 会话 · ${fmtBytes(data.total_bytes || 0)}`;
      const top = data.top || [];
      if (!top.length) {
        listEl.innerHTML = '<div class="empty-hint" style="padding:8px 0;">暂无会话数据</div>';
        return;
      }
      listEl.innerHTML = top.slice(0, 12).map((r) => (
        `<div class="ud-row">` +
        `<span class="ud-title" data-jump-cid="${escHtml(r.id)}" title="${escHtml(r.title)} (${escHtml(r.id)})">${escHtml(r.title)}</span>` +
        `<span class="ud-size">${escHtml(fmtBytes(r.bytes || 0))}</span>` +
        `<button type="button" class="fv-tbtn" data-cmp-cid="${escHtml(r.id)}" title="原地压缩该空闲会话">压缩</button>` +
        `</div>`
      )).join("");
      listEl.querySelectorAll("[data-jump-cid]").forEach((el) => {
        el.addEventListener("click", () => {
          closeUsageModal();
          selectConversation(el.dataset.jumpCid);
        });
      });
      listEl.querySelectorAll("[data-cmp-cid]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          await runCompactForConv(btn.dataset.cmpCid, false);
          loadConversationsDiskUsage();
        });
      });
    } catch (err) {
      listEl.innerHTML = `<div class="empty-hint" style="padding:8px 0;">统计失败：${escHtml(err.message)}</div>`;
    }
  }
  if ($("usage-off-refresh")) {
    $("usage-off-refresh").addEventListener("click", () => loadOfficialUsageQuota(true, 0));
  }

    return {
      applyMsgStreamFilter,
      closeConfirmModal,
      closeInConvSearch,
      closeMsgActionSheet,
      loadConversationsDiskUsage,
      loadGitStatusForActive,
      loadInlineDiffOrFile,
      loadOfficialUsageQuota,
      loadSubagentsForActive,
      openEditProjectModal,
      openInConvSearch,
      quoteMessageText,
      setMsgStreamFilter,
      setSidecarAutoRefresh,
      syncReviewModeUi,
      toggleSidebarFilterMenu,
    };
  };
})();
