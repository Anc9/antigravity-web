/* Antigravity 2.0 极速 Web 控制台前端 v2（零外网 CDN，内置离线语法高亮与分组） */
(function () {
  const state = {
    authenticated: false,
    csrfToken: "",
    sseSupported: true,
    sending: false,
    convReqSeq: 0,
    conversations: [],
    projects: [],
    hasProjectMeta: false,
    includeArchived: false,
    collapsedProjects: new Set(),
    expandedProjectAll: new Set(),
    activeId: localStorage.getItem("agy_last_conv") || "",
    activeVersion: "",
    activeRunState: "RUN_STATE_IDLE",
    activeModelId: "",
    activeModelLabel: "",
    preferredNewModel: localStorage.getItem("agy_pref_model") || "default",
    models: [],
    attachments: [], // 当前会话草稿附件 [{name, path, isImage, previewUrl, kind, uploading}]
    draftsByConv: new Map(), // convId -> { text, attachments }
    localPreviewMap: new Map(), // path -> 本地 Blob URL
    fsCurrentPath: "",
    fsParentPath: "",
    fsSort: localStorage.getItem("agy_fs_sort") || "mtime",
    agentapiReady: false,
    lsSynced: true,
    lsFromCache: false,
    optimisticMsgs: [],
    pollTimer: null,
    listTimer: null,
    toastTimer: null,
    elapsedTimer: null,
    sse: null,
    sseConnected: false,
    sseRetryTimer: null,
    sseRetries: 0,
    lastSentAt: 0,
    renderedConvId: "",
    renderedItems: [], // [{id, sig, el}]
    lastPayload: null,
    pendingRenderPayload: null,
    pendingRenderOpts: null,
    renderRafId: 0,
    pinBottomUntil: 0,
    pinBottomTimer: null,
    convListEtag: "",
    convListEtagUrl: "",
    lastConvListHtml: "",
    stepsCardEl: null,
    stepsCardSig: "",
    stepsCardOpen: false,
    waitingHintEl: null,
    waitingHintSig: "",
    loadEarlierEl: null,
    loadEarlierSig: "",
    convAbortCtrl: null,
    convCache: new Map(), // convId -> 最近拉取的 payload 快照（最多 16 个，切回 0ms 秒显）
    convTailMap: new Map(), // convId -> 当前展开条数（首屏默认 40，点“查看更早”升为 240）
    questionDrafts: new Map(), // msgId -> { selected: Map<qIdx, Set<optIdx>>, other: Map<qIdx, string> }
    openTraceIds: new Set(),
    openFilesChangedIds: new Set(),
  };

  const $ = (id) => document.getElementById(id);

  // --- 精准适配 iOS Standalone PWA 满屏高度与虚拟键盘（同时兼容新旧两种状态栏模式） ---
  const isIOS = /iPad|iPhone|iPod/.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const isStandalone = window.navigator.standalone === true ||
    window.matchMedia("(display-mode: standalone)").matches;
  let lastOrient = "";
  let baseViewportH = 0;

  // 实测当前页面真实 env(safe-area-inset-top) 像素值：
  // - 新版无 black-translucent PWA：系统独立渲染状态栏，safeTop === 0，visualViewport.height 天然准确，绝不拉伸；
  // - 旧版 black-translucent PWA：WebView 从 y=0 起绘，safeTop ≈ 47~59px，若 visualViewport 少了这段高度再精准补齐。
  const safeProbe = document.createElement("div");
  safeProbe.style.cssText =
    "position:fixed;top:0;left:0;width:0;height:0;padding-top:env(safe-area-inset-top,0px);padding-bottom:env(safe-area-inset-bottom,0px);visibility:hidden;pointer-events:none;";
  document.body.appendChild(safeProbe);

  function readSafeInsets() {
    const cs = getComputedStyle(safeProbe);
    return {
      top: Math.round(parseFloat(cs.paddingTop) || 0),
      bottom: Math.round(parseFloat(cs.paddingBottom) || 0),
    };
  }

  let kbPinBottomUntil = 0;

  function markKbPinIfNearBottom() {
    const box = $("messages");
    if (!box) return;
    const dist = box.scrollHeight - box.scrollTop - box.clientHeight;
    if (dist < 180) {
      kbPinBottomUntil = Date.now() + 750;
    }
  }

  function syncViewportHeight() {
    const vv = window.visualViewport;
    const rawVvH = vv ? Math.round(vv.height) : window.innerHeight;
    const innerH = window.innerHeight || rawVvH;
    const landscape = window.innerWidth > innerH;
    const orientKey = landscape ? "L" : "P";
    if (orientKey !== lastOrient) {
      lastOrient = orientKey;
      baseViewportH = Math.max(innerH, rawVvH);
    } else {
      baseViewportH = Math.max(baseViewportH, innerH, rawVvH);
    }

    // 在收缩 --vvh 前先捕获消息容器旧高度与位置，用于键盘弹起时的精确底锚补偿
    const box = $("messages");
    const prevClientH = box ? box.clientHeight : 0;
    const prevScrollTop = box ? box.scrollTop : 0;
    const prevScrollH = box ? box.scrollHeight : 0;
    const wasNearBottom = box ? (prevScrollH - prevScrollTop - prevClientH) < 160 : false;
    const pinnedToBottom = Date.now() < kbPinBottomUntil;

    // 键盘缩减 >110px 或移动端输入框聚焦时立即切换 kb-open，消除输入法与输入框之间的多余空隙
    const activeEl = document.activeElement;
    const mobileFocused = window.innerWidth <= 820 && activeEl && activeEl.id === "prompt-input";
    const kbOpen = (baseViewportH - rawVvH) > 110 || Boolean(mobileFocused);
    document.documentElement.classList.toggle("kb-open", kbOpen);

    const safe = readSafeInsets();
    const isTranslucentPwa = isIOS && isStandalone && safe.top > 16;
    document.documentElement.classList.toggle("ios-translucent-pwa", isTranslucentPwa);
    let targetH = rawVvH;
    let screenH = 0;
    let missingGap = 0;

    // 当处于 black-translucent 沉浸式 PWA（safe.top > 16）且视口缺失高度时做精准满屏高度补偿
    if (!kbOpen && isTranslucentPwa) {
      const sw = window.screen ? window.screen.width : 0;
      const sh = window.screen ? window.screen.height : 0;
      const screenW = landscape ? Math.max(sw, sh) : Math.min(sw, sh);
      screenH = landscape ? Math.min(sw, sh) : Math.max(sw, sh);
      if (screenW > 0 && Math.abs(window.innerWidth - screenW) <= 6) {
        missingGap = screenH - rawVvH;
        if (missingGap >= safe.top - 6 && missingGap <= safe.top + safe.bottom + 12) {
          targetH = screenH;
        }
      }
    }

    document.documentElement.style.setProperty("--vvh", `${targetH}px`);
    if (vv) window.scrollTo(0, 0);

    // 键盘弹起压缩消息视口时：原本在底部则牢牢贴底，原本在看历史则补偿压矮高度保持原底行不被遮挡
    if (box && prevClientH > 0) {
      const nextClientH = box.clientHeight;
      const deltaH = prevClientH - nextClientH;
      if (pinnedToBottom || (wasNearBottom && deltaH !== 0)) {
        box.scrollTop = box.scrollHeight;
      } else if (kbOpen && deltaH > 4) {
        box.scrollTop = prevScrollTop + deltaH;
      }
    }

    window.__agyViewportDebug = {
      isIOS, isStandalone, landscape, safe, screenH, innerH, rawVvH, baseViewportH, kbOpen, missingGap, targetH,
    };
  }

  syncViewportHeight();
  setTimeout(syncViewportHeight, 120);
  setTimeout(syncViewportHeight, 420);
  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", syncViewportHeight);
    window.visualViewport.addEventListener("scroll", syncViewportHeight);
  }
  window.addEventListener("resize", syncViewportHeight);
  window.addEventListener("orientationchange", () => setTimeout(syncViewportHeight, 180));
  window.addEventListener("pageshow", syncViewportHeight);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) setTimeout(syncViewportHeight, 80);
  });
  document.addEventListener("focusout", () => {
    kbPinBottomUntil = 0;
    setTimeout(syncViewportHeight, 80);
    setTimeout(syncViewportHeight, 320);
  });

  // --- Toast 轻提示（语义图标 + 紧凑元信息 + 平滑进出场 + 点击即关） ---
  const TOAST_ICONS = {
    success: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>',
    error: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 8v4"/><path d="M12 16h.01"/></svg>',
    warn: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>',
    info: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 16v-4"/><path d="M12 8h.01"/></svg>',
  };

  function inferToastType(msg) {
    const s = String(msg || "");
    if (/失败|错误|异常|超时|超过|无法|非法|拒绝|失效/.test(s)) return "error";
    if (/请先|稍候|正在|未检测到|尚未/.test(s)) return "warn";
    if (/已上传|已极速|已重命名|已创建|已置顶|已取消置顶|已归档|已恢复|已复制|已引用|已同步|已开启|已保存|成功/.test(s)) return "success";
    return "info";
  }

  let toastHideAnimTimer = null;
  function hideToastNow() {
    const el = $("toast");
    if (!el || el.classList.contains("hidden")) return;
    clearTimeout(state.toastTimer);
    clearTimeout(toastHideAnimTimer);
    el.classList.add("leaving");
    toastHideAnimTimer = setTimeout(() => {
      el.classList.add("hidden");
      el.classList.remove("leaving");
    }, 180);
  }

  function showToast(msg, duration = 2200, opts = null) {
    const el = $("toast");
    if (!el) return;
    const text = String(msg || "").trim();
    if (!text) return;
    const type = (opts && opts.type) || inferToastType(text);
    const meta = opts && opts.meta ? String(opts.meta).trim() : "";

    clearTimeout(state.toastTimer);
    clearTimeout(toastHideAnimTimer);
    el.classList.remove("hidden", "leaving", "toast-success", "toast-error", "toast-warn", "toast-info", "toast-pop");
    el.classList.add(`toast-${type}`);

    const icoEl = $("toast-icon");
    const msgEl = $("toast-msg");
    const metaEl = $("toast-meta");
    if (icoEl) icoEl.innerHTML = TOAST_ICONS[type] || TOAST_ICONS.info;
    if (msgEl) msgEl.textContent = text;
    else el.textContent = text;
    if (metaEl) {
      metaEl.textContent = meta;
      metaEl.classList.toggle("hidden", !meta);
    }

    // 强制重排使连续弹出的通知也能触发细腻脉冲进场
    void el.offsetWidth;
    el.classList.add("toast-pop");

    state.toastTimer = setTimeout(hideToastNow, Math.max(900, Number(duration) || 2200));
  }
  if ($("toast")) {
    $("toast").addEventListener("click", hideToastNow);
  }

  function cleanUploadName(rawName) {
    return String(rawName || "").replace(/^web_\d+_(?:[0-9a-f]{4,12}_)?/i, "");
  }

  function openImageLightbox(src, caption = "") {
    const box = $("img-lightbox");
    const img = $("lightbox-img");
    const cap = $("lightbox-cap");
    if (!box || !img || !src) return;
    img.src = src;
    const cleanCap = cleanUploadName(caption).trim();
    if (cap) {
      cap.textContent = cleanCap;
      cap.classList.toggle("hidden", !cleanCap);
    }
    box.classList.remove("hidden");
  }

  function closeImageLightbox() {
    const box = $("img-lightbox");
    const img = $("lightbox-img");
    const cap = $("lightbox-cap");
    if (!box) return;
    box.classList.add("hidden");
    if (img) img.src = "";
    if (cap) {
      cap.textContent = "";
      cap.classList.add("hidden");
    }
  }

  // --- 主题三态切换（跟随系统 auto ↔ 浅色 light ↔ 深色 dark）与双 media 状态栏同步 ---
  const THEME_ICONS = {
    auto: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor" stroke="none"/></svg>',
    light: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>',
    dark: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>',
  };
  const THEME_TITLES = {
    auto: "主题：跟随系统（点击切浅色）",
    light: "主题：浅色模式（点击切深色）",
    dark: "主题：深色模式（点击恢复跟随系统）",
  };
  const THEME_CYCLE = { auto: "light", light: "dark", dark: "auto" };
  const darkMql = window.matchMedia("(prefers-color-scheme: dark)");

  function getThemeMode() {
    const attr = document.documentElement.getAttribute("data-theme");
    return attr === "light" || attr === "dark" ? attr : "auto";
  }

  function hasStandardDualThemeMeta() {
    const metas = Array.from(document.querySelectorAll('meta[name="theme-color"]'));
    if (metas.length !== 2) return false;
    const hasLight = metas.some(
      (m) => m.getAttribute("media") === "(prefers-color-scheme: light)" && m.getAttribute("content") === "#ffffff"
    );
    const hasDark = metas.some(
      (m) => m.getAttribute("media") === "(prefers-color-scheme: dark)" && m.getAttribute("content") === "#0b0d12"
    );
    return hasLight && hasDark;
  }

  function syncThemeColor(forceMetaRebuild = true) {
    const mode = getThemeMode();
    const isDark = mode === "auto" ? darkMql.matches : mode === "dark";
    const color = isDark ? "#0b0d12" : "#ffffff";

    document.documentElement.style.colorScheme = mode === "auto" ? "light dark" : (isDark ? "dark" : "light");
    document.documentElement.style.backgroundColor = color;
    if (document.body) document.body.style.backgroundColor = color;

    const btn = $("theme-btn");
    if (btn) {
      btn.dataset.mode = mode;
      btn.innerHTML = THEME_ICONS[mode];
      btn.title = THEME_TITLES[mode];
      btn.setAttribute("aria-label", THEME_TITLES[mode]);
    }

    if (mode === "auto") {
      // 跟随系统态保留/恢复标准双 media 标签，确保 iOS Standalone PWA 顶栏与系统深浅色原生联动
      if (!hasStandardDualThemeMeta() || forceMetaRebuild) {
        document.querySelectorAll('meta[name="theme-color"]').forEach((node) => node.remove());
        const lightMeta = document.createElement("meta");
        lightMeta.name = "theme-color";
        lightMeta.media = "(prefers-color-scheme: light)";
        lightMeta.content = "#ffffff";
        const darkMeta = document.createElement("meta");
        darkMeta.name = "theme-color";
        darkMeta.media = "(prefers-color-scheme: dark)";
        darkMeta.content = "#0b0d12";
        document.head.appendChild(lightMeta);
        document.head.appendChild(darkMeta);
      }
      return;
    }

    // 手动固定主题时销毁重建单条实色 meta，兼顾 Safari 与桌面浏览器顶栏即时变色
    document.querySelectorAll('meta[name="theme-color"]').forEach((node) => node.remove());
    const nextMeta = document.createElement("meta");
    nextMeta.name = "theme-color";
    nextMeta.content = color;
    document.head.appendChild(nextMeta);
  }

  const savedTheme = localStorage.getItem("agy_theme");
  if (savedTheme === "light" || savedTheme === "dark") {
    document.documentElement.setAttribute("data-theme", savedTheme);
  } else {
    document.documentElement.removeAttribute("data-theme");
  }
  // 首次初始化不无谓破坏静态双 media meta
  syncThemeColor(false);
  if (darkMql.addEventListener) {
    darkMql.addEventListener("change", () => syncThemeColor(false));
  } else if (darkMql.addListener) {
    darkMql.addListener(() => syncThemeColor(false));
  }

  $("theme-btn").addEventListener("click", () => {
    const curMode = getThemeMode();
    const nextMode = THEME_CYCLE[curMode] || "auto";
    const legacyIosIcon = isIOS && isStandalone && readSafeInsets().top <= 16;
    if (nextMode === "auto") {
      document.documentElement.removeAttribute("data-theme");
      localStorage.removeItem("agy_theme");
      syncThemeColor(true);
      if (legacyIosIcon && darkMql.matches) {
        showToast("已跟随系统；若顶栏仍为白色，请删旧图标后从 Safari 重新添加到主屏幕", 4200);
      } else {
        showToast("已恢复跟随系统主题", 2200);
      }
      return;
    }
    document.documentElement.setAttribute("data-theme", nextMode);
    localStorage.setItem("agy_theme", nextMode);
    syncThemeColor(true);
    // 下一帧补一次轻触发，确保 Safari 标签页顶栏即时重绘
    requestAnimationFrame(() => syncThemeColor(true));
    if (legacyIosIcon && nextMode === "dark") {
      showToast("已切换深色；若顶栏仍为白色，请删旧图标后从 Safari 重新添加到主屏幕", 4200);
    } else {
      showToast(nextMode === "dark" ? "已切换深色主题" : "已切换浅色主题");
    }
  });

  // --- 侧边栏抽屉（支持点击 + 移动端原生跟手右滑拉出 / 左滑收起） ---
  const sidebarEl = $("sidebar");
  const backdropEl = $("drawer-backdrop");
  function setDrawer(open) {
    sidebarEl.classList.toggle("open", open);
    backdropEl.classList.toggle("open", open);
    sidebarEl.classList.remove("dragging");
    backdropEl.classList.remove("dragging");
    sidebarEl.style.transform = "";
    sidebarEl.style.boxShadow = "";
    backdropEl.style.opacity = "";
  }
  $("menu-btn").addEventListener("click", () => setDrawer(true));
  backdropEl.addEventListener("click", () => setDrawer(false));
  const wDrawer = $("welcome-drawer-btn");
  if (wDrawer) wDrawer.addEventListener("click", () => setDrawer(true));

  // 移动端手势：在会话主界面任意位置右滑切换项目/会话列表，打开后左滑关闭
  (function initDrawerSwipeGesture() {
    const MODAL_IDS = ["file-viewer-modal", "artifacts-modal", "fs-modal", "new-modal", "rename-modal", "new-project-modal", "pair-modal", "push-modal", "usage-modal", "img-lightbox", "login-view"];
    let tracking = false;
    let mode = ""; // "open" | "close" | ""
    let startX = 0;
    let startY = 0;
    let lastX = 0;
    let startTime = 0;
    let drawerW = 310;
    let touchTarget = null;

    function hasOpenModal() {
      return MODAL_IDS.some((id) => {
        const el = $(id);
        return el && !el.classList.contains("hidden");
      });
    }

    // 检查起点是否处于横向可滚动区域（如宽表格、代码块），横向容器始终保留手势所有权
    function canTargetScrollHorizontally(target) {
      let el = target;
      while (el && el !== document.body && el !== document.documentElement) {
        if (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT") {
          return true;
        }
        if (el.scrollWidth > el.clientWidth + 4) {
          const ox = getComputedStyle(el).overflowX;
          if (ox === "auto" || ox === "scroll") {
            return true;
          }
        }
        el = el.parentElement;
      }
      return false;
    }

    document.addEventListener("touchstart", (e) => {
      if (window.innerWidth > 820) return;
      if (e.touches.length !== 1 || hasOpenModal()) return;
      const t = e.touches[0];
      const isOpen = sidebarEl.classList.contains("open");
      // 普通 Safari 保留极左 18px 给系统返回手势；PWA 独立模式全屏支持
      const minEdge = isStandalone ? 4 : 18;
      if (!isOpen && t.clientX < minEdge) return;
      tracking = true;
      mode = "";
      startX = t.clientX;
      startY = t.clientY;
      lastX = startX;
      startTime = Date.now();
      drawerW = sidebarEl.getBoundingClientRect().width || Math.min(window.innerWidth * 0.85, 336);
      touchTarget = e.target;
    }, { passive: true });

    document.addEventListener("touchmove", (e) => {
      if (!tracking || e.touches.length !== 1) return;
      const t = e.touches[0];
      const dx = t.clientX - startX;
      const dy = t.clientY - startY;
      lastX = t.clientX;

      if (!mode) {
        if (Math.abs(dy) > 14 && Math.abs(dy) >= Math.abs(dx)) {
          tracking = false;
          return;
        }
        const isOpen = sidebarEl.classList.contains("open");
        if (!isOpen && dx > 12 && Math.abs(dx) > Math.abs(dy) * 1.4) {
          if (canTargetScrollHorizontally(touchTarget)) {
            tracking = false;
            return;
          }
          mode = "open";
          if (document.activeElement && typeof document.activeElement.blur === "function") {
            document.activeElement.blur();
          }
          backdropEl.style.opacity = "0";
          sidebarEl.classList.add("dragging");
          backdropEl.classList.add("dragging");
        } else if (isOpen && dx < -12 && Math.abs(dx) > Math.abs(dy) * 1.4) {
          mode = "close";
          sidebarEl.classList.add("dragging");
          backdropEl.classList.add("dragging");
        } else {
          return;
        }
      }

      if (e.cancelable) e.preventDefault();
      let progress = 0;
      if (mode === "open") {
        progress = Math.max(0, Math.min(1, dx / drawerW));
      } else {
        progress = Math.max(0, Math.min(1, 1 + dx / drawerW));
      }
      sidebarEl.style.transform = `translate3d(${(progress - 1) * 100}%, 0, 0)`;
      sidebarEl.style.boxShadow = progress > 0.02 ? "" : "none";
      backdropEl.style.opacity = String(progress);
    }, { passive: false });

    function finishGesture() {
      if (!tracking) return;
      tracking = false;
      if (!mode) return;
      const dx = lastX - startX;
      const dt = Math.max(1, Date.now() - startTime);
      const vx = dx / dt; // px / ms
      let shouldOpen = false;
      if (mode === "open") {
        const progress = Math.max(0, Math.min(1, dx / drawerW));
        shouldOpen = progress > 0.28 || (dx > 36 && vx > 0.32);
      } else {
        const progress = Math.max(0, Math.min(1, 1 + dx / drawerW));
        shouldOpen = !(progress < 0.72 || (dx < -36 && vx < -0.32));
      }
      mode = "";
      setDrawer(shouldOpen);
    }

    function cancelGesture() {
      if (!tracking) return;
      tracking = false;
      const wasOpen = mode === "close";
      if (!mode) return;
      mode = "";
      setDrawer(wasOpen);
    }

    document.addEventListener("touchend", finishGesture, { passive: true });
    document.addEventListener("touchcancel", cancelGesture, { passive: true });
  })();

  // --- 安全 HTML 转义 + 轻量离线语法高亮 ---
  function escHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function highlightCode(code, lang) {
    const l = (lang || "").toLowerCase();
    let s = escHtml(code);
    if (!s) return s;

    // Diff / Patch 专属单行着色（不再走通用关键字替换）
    if (l === "diff" || l === "patch") {
      return s
        .split("\n")
        .map((ln) => {
          if (/^(Index:|diff --git |===+|--- |\+\+\+ )/.test(ln)) return `<span class="tok-diff-file">${ln}</span>`;
          if (/^@@\s.*@@/.test(ln)) return `<span class="tok-diff-hunk">${ln}</span>`;
          if (ln.startsWith("+")) return `<span class="tok-diff-add">${ln}</span>`;
          if (ln.startsWith("-")) return `<span class="tok-diff-del">${ln}</span>`;
          return ln;
        })
        .join("\n");
    }

    // 所有高亮 Token 均通过唯一占位符 stash 保护，严防二次正则替换污染 HTML 属性（如 class="..."）
    const tokens = [];
    const stash = (cls, text) => {
      const id = tokens.length;
      tokens.push(`<span class="${cls}">${text}</span>`);
      return `\u0000T${id}\u0000`;
    };

    // JSON / JSONC 专属高亮：区分键名（tok-key）与字符串值（tok-str），正确处理转义引号与科学计数法
    if (l === "json" || l === "jsonc") {
      if (l === "jsonc") {
        s = s.replace(/(\/\*[\s\S]*?\*\/|\/\/[^\n]*)/g, (c) => stash("tok-com", c));
      }
      s = s.replace(/(&quot;(?:\\.|[^&\\]|&(?!quot;))*?&quot;)([ \t]*:)/g, (_, key, colon) => stash("tok-key", key) + colon);
      s = s.replace(/&quot;(?:\\.|[^&\\]|&(?!quot;))*?&quot;/g, (m) => stash("tok-str", m));
      s = s.replace(/(^|[^A-Za-z0-9_])(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)(?![A-Za-z0-9_])/g, (_, pre, num) => pre + stash("tok-num", num));
      s = s.replace(/\b(true|false|null)\b/g, (m) => stash("tok-kw", m));
      s = s.replace(/\u0000T(\d+)\u0000/g, (_, idx) => tokens[Number(idx)]);
      return s;
    }

    // 1. 注释
    if (["py", "python", "sh", "bash", "ps1", "powershell", "yaml", "yml", "toml", "ini"].includes(l)) {
      s = s.replace(/(^|\s)(#[^\n]*)/g, (_, pre, c) => pre + stash("tok-com", c));
    } else if (["js", "ts", "javascript", "typescript", "c", "h", "cpp", "hpp", "go", "rust", "java", "css", "jsonc"].includes(l)) {
      s = s.replace(/(\/\*[\s\S]*?\*\/|\/\/[^\n]*)/g, (c) => stash("tok-com", c));
    }
    // 2. 字符串
    s = s.replace(/(&quot;(?:\\.|[^&]|&(?!quot;))*?&quot;|'(?:\\.|[^'\n])*?')/g, (m) => stash("tok-str", m));
    // 3. 数字与十六进制（同样 stash 保护，绝不再被后续正则触碰）
    s = s.replace(/\b(0x[0-9a-fA-F]+[uUlL]*|\d+(?:\.\d+)?[uUlLfF]*)\b/g, (m) => stash("tok-num", m));
    // 4. 关键字
    const kwRe = /\b(def|class|return|import|from|as|if|elif|else|for|while|try|except|finally|with|async|await|yield|pass|break|continue|True|False|None|const|let|var|function|export|default|new|typeof|switch|case|struct|enum|typedef|static|void|int|uint8_t|uint16_t|uint32_t|float|double|bool|true|false|null|undefined|foreach|param|echo|cd|curl|git|python|#define|#include|#if|#ifdef|#ifndef|#endif|#else)\b/g;
    s = s.replace(kwRe, (m) => stash("tok-kw", m));
    // 5. 函数调用名
    s = s.replace(/\b([A-Za-z_][A-Za-z0-9_]*)(?=\s*\()/g, (m) => stash("tok-fn", m));
    // 6. 统一还原全部已保护的 HTML Token
    s = s.replace(/\u0000T(\d+)\u0000/g, (_, idx) => tokens[Number(idx)]);
    return s;
  }

  function safeDecodeFileUri(uri) {
    // 兼容 file:///C:/...（Windows）与 file:///Users/...（POSIX 保留根斜杠），避免非法 % 序列抛异常
    const stripped = String(uri || "").replace(/^file:\/\//i, "");
    let decoded = stripped;
    try {
      decoded = decodeURIComponent(stripped);
    } catch {
      decoded = stripped;
    }
    if (/^\/[a-zA-Z]:[\\/]/.test(decoded)) {
      return decoded.slice(1);
    }
    return decoded;
  }

  function renderInline(text) {
    let s = escHtml(text);
    // 先保护行内代码（支持多反引号如 ```json``` 或 `` `foo` ``，避免内部星号/链接被二次解析）
    const inlineCodes = [];
    const stashInline = (inner) => {
      let body = inner;
      if (body.length >= 2 && body.startsWith(" ") && body.endsWith(" ") && /[^ ]/.test(body)) {
        body = body.slice(1, -1);
      }
      const id = inlineCodes.length;
      inlineCodes.push(`<code class="inline">${body}</code>`);
      return `\u0002IC_${id}\u0002`;
    };
    s = s.replace(/(`+)([^\n]+?)\1/g, (m, ticks, inner) => {
      // 确保内容不含同长度反引号碰撞，且非空
      if (!inner) return m;
      return stashInline(inner);
    });
    // 行内文件链接（官方风格无框纯内联链接 + 按语言自动配彩色微标；用 inline span 保证长文件名在中文括弧内自然随文折行不居中）
    s = s.replace(/\[([^\]]+)\]\((file:\/\/\/[^\s)]+)\)/g, (_, label, uri) => {
      const cleanPath = safeDecodeFileUri(uri);
      const lineMatch = cleanPath.match(/#(L\d+(?:-L\d+)?)$/i);
      const hasLineInLabel = lineMatch
        ? new RegExp(`(?:#|:|\\()${lineMatch[1]}(?:\\)|$)`, "i").test(label)
        : false;
      const display = (lineMatch && !hasLineInLabel) ? `${label} (${lineMatch[1]})` : label;
      const baseOnly = cleanPath.replace(/#.*$/, "");
      const lower = baseOnly.toLowerCase();
      let icoHtml = '<span class="f-ico doc">▤</span>';
      if (/\.py$/.test(lower)) icoHtml = '<span class="f-ico py">Py</span>';
      else if (/\.(js|mjs|cjs|jsx)$/.test(lower)) icoHtml = '<span class="f-ico js">JS</span>';
      else if (/\.(ts|tsx)$/.test(lower)) icoHtml = '<span class="f-ico ts">TS</span>';
      else if (/\.(css|scss|less)$/.test(lower)) icoHtml = '<span class="f-ico css">#</span>';
      else if (/\.(html|htm|xml|svg)$/.test(lower)) icoHtml = '<span class="f-ico html">&lt;&gt;</span>';
      else if (/\.(json|jsonc|jsonl|yaml|yml)$/.test(lower)) icoHtml = '<span class="f-ico json">{}</span>';
      else if (/\.(c|h|cpp|hpp|go|rs|java|sh|ps1)$/.test(lower)) icoHtml = '<span class="f-ico code">&lt;/&gt;</span>';
      else if (!/\.[a-z0-9]{1,8}$/i.test(baseOnly)) icoHtml = '<span class="f-ico dir"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/></svg></span>';
      return `<span role="button" tabindex="0" class="file-chip" data-file-path="${escHtml(cleanPath)}" title="${escHtml(cleanPath)}">${icoHtml}${display}</span>`;
    });
    // 行内会话引用链接 conversation://<uuid>
    s = s.replace(/\[([^\]]+)\]\((conversation:\/\/[^\s)]+)\)/g, (_, label, uri) => {
      const cid = uri.replace(/^conversation:\/\//, "").trim();
      return `<span role="button" tabindex="0" class="file-chip conv-ref-chip" data-conv-id="${escHtml(cid)}" title="切换到会话：${escHtml(cid)}"><span class="f-ico conv">↗</span>${label}</span>`;
    });
    // 网页链接（仅放行 http/https）
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
    s = s.replace(/\u0002IC_(\d+)\u0002/g, (_, idx) => inlineCodes[Number(idx)]);
    return s;
  }

  function extractFencedCodeBlocks(src) {
    // 严格遵循 CommonMark 围栏规则：仅认行首 0-3 空格起头的 ```/~~~（支持 4+ 反引号嵌套），
    // 行内 ```json``` 绝不会误闭合外层围栏导致后续代码块全部错位
    const rawLines = src.split("\n");
    const codeBlocks = [];
    const outLines = [];
    let inFence = false;
    let fenceChar = "";
    let fenceLen = 0;
    let curLang = "text";
    let curBuf = [];

    for (let idx = 0; idx < rawLines.length; idx++) {
      const ln = rawLines[idx];
      if (!inFence) {
        const openM = ln.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
        if (openM) {
          const fence = openM[1];
          const info = openM[2] || "";
          // CommonMark §4.5：反引号围栏的 info 字符串不能包含反引号（行内 ```json``` 非围栏）
          if (!(fence[0] === "`" && info.includes("`"))) {
            inFence = true;
            fenceChar = fence[0];
            fenceLen = fence.length;
            const tok = info.trim().split(/\s+/)[0] || "";
            curLang = /^[a-zA-Z0-9_+#.-]+$/.test(tok) ? tok : "text";
            curBuf = [];
            continue;
          }
        }
        outLines.push(ln);
      } else {
        const closeM = ln.match(/^ {0,3}(`{3,}|~{3,})[ \t]*$/);
        if (closeM && closeM[1][0] === fenceChar && closeM[1].length >= fenceLen) {
          const cbIdx = codeBlocks.length;
          codeBlocks.push({ lang: curLang || "text", code: curBuf.join("\n") });
          outLines.push(`\u0001CB_${cbIdx}\u0001`);
          inFence = false;
          curBuf = [];
          continue;
        }
        curBuf.push(ln);
      }
    }

    // 兜底流式输出尚未闭合的代码块
    if (inFence) {
      const cbIdx = codeBlocks.length;
      codeBlocks.push({ lang: curLang || "text", code: curBuf.join("\n") });
      outLines.push(`\u0001CB_${cbIdx}\u0001`);
    }
    return { lines: outLines, codeBlocks };
  }

  function renderMarkdown(md) {
    const src = String(md || "").replace(/\r\n/g, "\n");
    const { lines, codeBlocks } = extractFencedCodeBlocks(src);
    const out = [];
    let i = 0;

    while (i < lines.length) {
      const startIdx = i;
      const line = lines[i];
      const trim = line.trim();

      const cbMatch = trim.match(/^\u0001CB_(\d+)\u0001$/);
      if (cbMatch) {
        const blk = codeBlocks[Number(cbMatch[1])];
        if (blk) {
          out.push(
            `<div class="code-block"><div class="code-head">` +
            `<span class="code-lang-wrap"><span class="mac-dots"><i></i><i></i><i></i></span><span>${escHtml(blk.lang)}</span></span>` +
            `<button type="button" class="copy-btn" data-copy-idx="${cbMatch[1]}">复制代码</button></div>` +
            `<pre><code>${highlightCode(blk.code, blk.lang)}</code></pre></div>`
          );
        }
        i++;
        continue;
      }

      if (!trim) { i++; continue; }

      const hm = line.match(/^(#{1,6})\s+(.+)$/);
      if (hm) {
        out.push(`<h${hm[1].length}>${renderInline(hm[2])}</h${hm[1].length}>`);
        i++;
        continue;
      }

      if (/^([-*_]){3,}$/.test(trim)) { out.push("<hr/>"); i++; continue; }

      if (trim.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
        const parseRow = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
        const head = parseRow(line);
        i += 2;
        const bodyRows = [];
        while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
          bodyRows.push(parseRow(lines[i]));
          i++;
        }
        const th = head.map((c) => `<th>${renderInline(c)}</th>`).join("");
        const tb = bodyRows.map((r) => `<tr>${r.map((c) => `<td>${renderInline(c)}</td>`).join("")}</tr>`).join("");
        out.push(`<div class="md-table-wrap"><table><thead><tr>${th}</tr></thead><tbody>${tb}</tbody></table></div>`);
        continue;
      }

      // 递归解析 blockquote（支持内部列表、段落、表格、代码块及 GitHub Alerts）
      if (trim.startsWith(">")) {
        const qLines = [];
        while (i < lines.length && lines[i].trim().startsWith(">")) {
          qLines.push(lines[i].replace(/^\s*>\s?/, ""));
          i++;
        }
        let alertType = "";
        let alertLabel = "";
        if (qLines.length) {
          const am = qLines[0].trim().match(/^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]$/i);
          if (am) {
            alertType = am[1].toLowerCase();
            alertLabel = am[1].toUpperCase();
            qLines.shift();
          }
        }
        const sub = renderMarkdown(qLines.join("\n"));
        const subOffset = codeBlocks.length;
        sub.codeBlocks.forEach((b) => codeBlocks.push(b));
        const subHtml = sub.html.replace(/data-copy-idx="(\d+)"/g, (_, idx) => `data-copy-idx="${Number(idx) + subOffset}"`);
        if (alertType) {
          out.push(`<div class="md-alert ${alertType}"><div class="md-alert-title">${alertLabel}</div>${subHtml}</div>`);
        } else {
          out.push(`<blockquote>${subHtml}</blockquote>`);
        }
        continue;
      }

      // 无序列表（支持缩进子项与 GFM 任务复选框 - [x] / - [ ] / - [/]）
      if (/^\s*[-*•]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*•]\s+/.test(lines[i])) {
          const rawLine = lines[i];
          const indent = rawLine.match(/^(\s*)/)[1].replace(/\t/g, "  ").length;
          const level = Math.min(3, Math.floor(indent / 2));
          const bodyTxt = rawLine.replace(/^\s*[-*•]\s+/, "");
          const taskM = bodyTxt.match(/^\[(x|X| |\/)\]\s+(.*)$/);
          const padStyle = level > 0 ? ` style="margin-left:${level * 18}px"` : "";
          if (taskM) {
            const flag = taskM[1];
            const cls = (flag === "x" || flag === "X") ? "done" : (flag === "/" ? "wip" : "");
            const sym = (flag === "x" || flag === "X") ? "✓" : (flag === "/" ? "·" : "");
            items.push(`<li class="task-item"${padStyle}><span class="task-box ${cls}">${sym}</span><span>${renderInline(taskM[2])}</span></li>`);
          } else {
            items.push(`<li${level > 0 ? ' class="sub-item"' : ""}${padStyle}>${renderInline(bodyTxt)}</li>`);
          }
          i++;
        }
        out.push(`<ul>${items.join("")}</ul>`);
        continue;
      }

      if (/^\s*\d+\.\s+/.test(line)) {
        const firstNum = Number(line.match(/^\s*(\d+)\./)[1]) || 1;
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          const rawLine = lines[i];
          const indent = rawLine.match(/^(\s*)/)[1].replace(/\t/g, "  ").length;
          const level = Math.min(3, Math.floor(indent / 2));
          const padStyle = level > 0 ? ` style="margin-left:${level * 18}px"` : "";
          items.push(`<li${padStyle}>${renderInline(rawLine.replace(/^\s*\d+\.\s+/, ""))}</li>`);
          i++;
        }
        const startAttr = firstNum > 1 ? ` start="${firstNum}"` : "";
        out.push(`<ol${startAttr}>${items.join("")}</ol>`);
        continue;
      }

      const pLines = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !/^(#{1,6}\s|\u0001CB_|>|\s*[-*•]\s|\s*\d+\.\s|[-*_]{3,}$)/.test(lines[i].trim())
      ) {
        pLines.push(renderInline(lines[i]));
        i++;
      }
      // 数学兜底推进：无论任何异常字符或残缺标记，确保单轮必然推进，永不死循环
      if (i === startIdx) {
        pLines.push(renderInline(lines[i]));
        i++;
      }
      if (pLines.length) {
        out.push(`<p>${pLines.join("<br/>")}</p>`);
      }
    }

    return { html: out.join(""), codeBlocks };
  }

  // --- 相对时间与分组（对齐桌面端侧边栏 now / N分钟前 / N小时前 / N天前） ---
  function formatRelativeTime(mtimeSec, fallback) {
    const diff = Math.max(0, Date.now() / 1000 - mtimeSec);
    if (diff < 60) return "now";
    if (diff < 3600) return `${Math.floor(diff / 60)}分钟前`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}小时前`;
    const days = Math.floor(diff / 86400);
    if (days <= 30) return `${days}天前`;
    return fallback || "";
  }

  function groupBucket(c) {
    if (c.pinned) return "置顶会话";
    const now = new Date();
    const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() / 1000;
    if (c.mtime >= todayStart) return "今天";
    if (c.mtime >= todayStart - 86400) return "昨天";
    if (c.mtime >= todayStart - 7 * 86400) return "近 7 天";
    return "更早";
  }

  // --- API 封装（自动注入会话 CSRF token；401 统一触发退出清理） ---
  async function api(url, opts = {}) {
    const method = String(opts.method || "GET").toUpperCase();
    const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
    if (method !== "GET" && method !== "HEAD" && state.csrfToken) {
      headers["X-CSRF-Token"] = state.csrfToken;
    }
    const res = await fetch(url, {
      credentials: "same-origin",
      ...opts,
      headers,
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 401) {
      resetAppOnLogout();
      throw new Error(data.error || "请先登录");
    }
    if (!res.ok) throw new Error(data.error || `请求失败 (${res.status})`);
    return data;
  }

  function revokeBlobUrl(url) {
    if (url && String(url).startsWith("blob:")) {
      try { URL.revokeObjectURL(url); } catch {}
    }
  }

  function resetAppOnLogout() {
    state.authenticated = false;
    state.csrfToken = "";
    state.sending = false;
    closeConversationStream();
    if (state.pollTimer) { clearTimeout(state.pollTimer); state.pollTimer = null; }
    if (state.listTimer) { clearTimeout(state.listTimer); state.listTimer = null; }
    if (state.elapsedTimer) { clearInterval(state.elapsedTimer); state.elapsedTimer = null; }
    state.localPreviewMap.forEach((u) => revokeBlobUrl(u));
    state.localPreviewMap.clear();
    state.draftsByConv.forEach((d) => (d.attachments || []).forEach((a) => revokeBlobUrl(a.previewUrl)));
    state.draftsByConv.clear();
    state.attachments.forEach((a) => revokeBlobUrl(a.previewUrl));
    state.attachments = [];
    state.conversations = [];
    state.optimisticMsgs = [];
    state.lastPayload = null;
    state.pendingRenderPayload = null;
    if (state.renderRafId) { cancelAnimationFrame(state.renderRafId); state.renderRafId = 0; }
    state.pinBottomUntil = 0;
    if (state.pinBottomTimer) { clearTimeout(state.pinBottomTimer); state.pinBottomTimer = null; }
    state.convListEtag = "";
    state.convListEtagUrl = "";
    state.lastConvListHtml = "";
    try { localStorage.removeItem("agy_shell_list_v1"); } catch {}
    state.activeVersion = "";
    if (state.convAbortCtrl) { try { state.convAbortCtrl.abort(); } catch {} state.convAbortCtrl = null; }
    state.convCache.clear();
    state.convTailMap.clear();
    state.questionDrafts.clear();
    clearMessageStage();
    renderAttachments();
    if ($("conv-list")) $("conv-list").innerHTML = "";
    if ($("artifacts-body")) $("artifacts-body").innerHTML = "";
    if ($("fv-body")) $("fv-body").innerHTML = "";
    if ($("artifacts-modal")) $("artifacts-modal").classList.add("hidden");
    if ($("file-viewer-modal")) $("file-viewer-modal").classList.add("hidden");
    if ($("fs-modal")) $("fs-modal").classList.add("hidden");
    if ($("rename-modal")) $("rename-modal").classList.add("hidden");
    if ($("new-project-modal")) $("new-project-modal").classList.add("hidden");
    if ($("rename-chat-btn")) $("rename-chat-btn").classList.add("hidden");
    showLogin();
  }

  function showLogin() {
    $("login-view").classList.remove("hidden");
    setTimeout(() => $("token-input").focus(), 50);
  }
  function hideLogin() {
    $("login-view").classList.add("hidden");
  }

  const FOLDER_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/></svg>';
  const PLUS_SM_SVG = '<svg width="13.5" height="13.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>';
  const RENAME_SM_SVG = '<svg width="12.5" height="12.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 1 1 3 3L7 19l-4 1 1-4Z"/></svg>';
  const PIN_SM_SVG = '<svg width="12.5" height="12.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/></svg>';
  const ARCHIVE_SM_SVG = '<svg width="12.5" height="12.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect width="20" height="5" x="2" y="3" rx="1"/><path d="M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8"/><path d="M10 12h4"/></svg>';

  function updateTopbarRenameBtn() {
    const btn = $("rename-chat-btn");
    if (!btn) return;
    btn.classList.toggle("hidden", !Boolean(state.activeId && state.hasProjectMeta));
  }

  function renderProjectOptions() {
    const sel = $("new-project");
    if (!sel) return;
    const prev = sel.value;
    const opts = ['<option value="">无项目（独立会话）</option>'];
    for (const p of state.projects) {
      opts.push(`<option value="${escHtml(p.id)}">${escHtml(p.name)}</option>`);
    }
    sel.innerHTML = opts.join("");
    if (prev && (prev === "" || state.projects.some((p) => p.id === prev))) {
      sel.value = prev;
    }
  }

  function renderSingleConvItem(c, inProject) {
    const active = c.id === state.activeId ? " active" : "";
    const archCls = c.archived ? " archived-item" : "";
    const projCls = inProject ? " in-proj" : "";
    const running = c.run_state === "RUN_STATE_RUNNING";
    const pinBadge = c.pinned ? `<span class="conv-pin-ico" title="已置顶">${PIN_SM_SVG}</span>` : "";
    const rightStatus = running
      ? '<span class="run-dots-grid" title="桌面端正在执行"><i></i><i></i><i></i><i></i></span>'
      : `<span class="conv-time">${escHtml(formatRelativeTime(c.mtime, c.updated_text))}</span>`;
    const actsHtml = state.hasProjectMeta
      ? (
        `<span class="conv-hover-acts">` +
        `<button type="button" class="conv-act-btn act-rename" data-id="${escHtml(c.id)}" data-title="${escHtml(c.title)}" title="重命名会话">${RENAME_SM_SVG}</button>` +
        `<button type="button" class="conv-act-btn act-arch" data-id="${escHtml(c.id)}" data-archived="${c.archived ? "1" : "0"}" title="${c.archived ? "取消归档" : "归档会话"}">${ARCHIVE_SM_SVG}</button>` +
        `<button type="button" class="conv-act-btn act-pin${c.pinned ? " pinned" : ""}" data-id="${escHtml(c.id)}" data-pinned="${c.pinned ? "1" : "0"}" title="${c.pinned ? "取消置顶" : "置顶会话"}">${PIN_SM_SVG}</button>` +
        `</span>`
      )
      : "";
    return (
      `<div class="conv-item${projCls}${active}${archCls}" data-id="${escHtml(c.id)}" title="${escHtml(c.title)}">` +
      `<div class="conv-main-line">${pinBadge}<div class="conv-title">${escHtml(c.title)}</div></div>` +
      `<div class="conv-right">${actsHtml}${rightStatus}</div>` +
      `</div>`
    );
  }

  // --- 渲染官方风格项目分类侧边栏 ---
  function renderConvList() {
    const box = $("conv-list");
    const hasSearch = Boolean($("search-input").value.trim());

    if (!state.conversations.length && !state.projects.length) {
      const emptyHtml = '<div class="empty-hint">未找到匹配的本地会话</div>';
      if (state.lastConvListHtml !== emptyHtml) {
        box.innerHTML = emptyHtml;
        state.lastConvListHtml = emptyHtml;
      }
      return;
    }

    const html = [];

    if (state.hasProjectMeta) {
      // 1. 按项目归类
      const projMap = new Map();
      for (const p of state.projects) {
        projMap.set(p.id, { ...p, items: [] });
      }
      const standalone = [];

      for (const c of state.conversations) {
        const pid = c.project_id || "";
        if (pid) {
          if (!projMap.has(pid)) {
            projMap.set(pid, { id: pid, name: c.project_name || pid.slice(0, 8), is_cli: pid === "default-cli-project", items: [] });
          }
          projMap.get(pid).items.push(c);
        } else {
          standalone.push(c);
        }
      }

      // 过滤空项目（搜索时只展示有命中项的项目；常规模式展示所有项目方便直接点 + 新建）
      const projList = Array.from(projMap.values()).filter((p) => !hasSearch || p.items.length > 0);

      if (projList.length || !hasSearch) {
        html.push(
          `<div class="sb-sec-head"><span>项目列表</span>` +
          `<div class="sb-sec-acts">` +
          `${state.includeArchived ? '<span style="font-size:11px;color:var(--accent);margin-right:4px">含归档</span>' : ""}` +
          `<button type="button" class="sb-tiny-btn proj-create-btn" data-new-project="1" title="新建项目" aria-label="新建项目">${PLUS_SM_SVG}</button>` +
          `</div></div>`
        );

        if (!projList.length) {
          html.push(`<div class="proj-empty-hint" style="padding-left:10px">暂无项目，点击右上角 + 新建</div>`);
        } else {
          const LIMIT = 5;
          for (const p of projList) {
            const isCollapsed = !hasSearch && state.collapsedProjects.has(p.id);
            const activeIndex = p.items.findIndex((x) => x.id === state.activeId);
            const showAll = hasSearch || state.expandedProjectAll.has(p.id) || activeIndex >= LIMIT;
            const visibleItems = isCollapsed ? [] : (showAll ? p.items : p.items.slice(0, LIMIT));

            html.push(`<div class="proj-group" data-proj-id="${escHtml(p.id)}">`);
            html.push(
              `<div class="proj-head" data-proj-toggle="${escHtml(p.id)}" title="${escHtml(p.folder || p.name)}">` +
              `<div class="proj-head-left"><span class="proj-ico">${FOLDER_SVG}</span><span class="proj-name">${escHtml(p.name)}</span></div>` +
              `<div class="proj-head-acts">` +
              `<button type="button" class="sb-tiny-btn proj-add-btn" data-proj-add="${escHtml(p.id)}" title="在「${escHtml(p.name)}」下新建会话">${PLUS_SM_SVG}</button>` +
              `</div></div>`
            );

            if (!isCollapsed) {
              html.push(`<div class="proj-children">`);
              if (!p.items.length) {
                html.push(`<div class="proj-empty-hint">暂无活跃会话</div>`);
              } else {
                for (const c of visibleItems) {
                  html.push(renderSingleConvItem(c, true));
                }
                if (!hasSearch && p.items.length > LIMIT) {
                  const label = showAll ? "收起" : `展开全部 (${p.items.length})`;
                  html.push(`<button type="button" class="proj-more-btn" data-proj-more="${escHtml(p.id)}">${label}</button>`);
                }
              }
              html.push(`</div>`);
            }
            html.push(`</div>`);
          }
        }
      }

      // 2. 独立会话列表（无归属项目的会话）
      if (standalone.length || !hasSearch) {
        html.push(
          `<div class="sb-sec-head"><span>会话列表</span>` +
          `<div class="sb-sec-acts"><button type="button" class="sb-tiny-btn proj-add-btn" data-proj-add="" title="新建独立会话">${PLUS_SM_SVG}</button></div>` +
          `</div>`
        );
        if (!standalone.length) {
          html.push(`<div class="proj-empty-hint" style="padding-left:10px">暂无独立会话</div>`);
        } else {
          for (const c of standalone) {
            html.push(renderSingleConvItem(c, false));
          }
        }
      }
    } else {
      // 兼容旧后端（尚未重启 Sidecar 时）
      const order = ["置顶会话", "今天", "昨天", "近 7 天", "更早"];
      const groups = new Map(order.map((k) => [k, []]));
      for (const c of state.conversations) {
        groups.get(groupBucket(c)).push(c);
      }
      for (const label of order) {
        const items = groups.get(label);
        if (!items.length) continue;
        html.push(`<div class="conv-group-label">${label}</div>`);
        for (const c of items) {
          html.push(renderSingleConvItem(c, false));
        }
      }
    }

    const nextHtml = html.join("");
    if (nextHtml === state.lastConvListHtml) {
      return;
    }
    state.lastConvListHtml = nextHtml;
    box.innerHTML = nextHtml;

    // 绑定项目折叠
    box.querySelectorAll("[data-proj-toggle]").forEach((el) => {
      el.addEventListener("click", (e) => {
        if (e.target.closest("button")) return;
        const pid = el.dataset.projToggle;
        if (state.collapsedProjects.has(pid)) state.collapsedProjects.delete(pid);
        else state.collapsedProjects.add(pid);
        renderConvList();
      });
    });

    // 绑定项目「展开更多 / 收起」
    box.querySelectorAll("[data-proj-more]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const pid = btn.dataset.projMore;
        if (state.expandedProjectAll.has(pid)) state.expandedProjectAll.delete(pid);
        else state.expandedProjectAll.add(pid);
        renderConvList();
      });
    });

    // 绑定「项目列表」右上角 + 新建项目
    box.querySelectorAll("[data-new-project]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        openProjectModal();
      });
    });

    // 绑定项目右侧「+」新建
    box.querySelectorAll("[data-proj-add]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        openModal(btn.dataset.projAdd || "");
      });
    });

    // 绑定会话重命名 / 置顶 / 归档
    box.querySelectorAll(".act-rename").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        openRenameModal(btn.dataset.id, btn.dataset.title || "");
      });
    });
    box.querySelectorAll(".act-pin").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const cid = btn.dataset.id;
        const nextPin = btn.dataset.pinned !== "1";
        try {
          await api(`/api/conversations/${encodeURIComponent(cid)}/update`, {
            method: "POST",
            body: JSON.stringify({ pinned: nextPin }),
          });
          showToast(nextPin ? "已置顶（同步至桌面端）" : "已取消置顶");
          loadConversations(true);
        } catch (err) {
          showToast("操作失败：" + err.message);
        }
      });
    });
    box.querySelectorAll(".act-arch").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const cid = btn.dataset.id;
        const nextArch = btn.dataset.archived !== "1";
        try {
          await api(`/api/conversations/${encodeURIComponent(cid)}/update`, {
            method: "POST",
            body: JSON.stringify({ archived: nextArch }),
          });
          showToast(nextArch ? "已归档（同步至桌面端）" : "已恢复会话");
          loadConversations(true);
        } catch (err) {
          showToast("操作失败：" + err.message);
        }
      });
    });

    // 绑定会话点选（先收起移动端抽屉释放动画帧，再触发秒切渲染）
    box.querySelectorAll(".conv-item").forEach((el) => {
      el.addEventListener("click", (e) => {
        if (e.target.closest("button")) return;
        const targetId = el.dataset.id;
        setDrawer(false);
        selectConversation(targetId);
      });
    });
  }

  function hydrateConvListFromShellCache() {
    try {
      const raw = localStorage.getItem("agy_shell_list_v1");
      if (!raw) return;
      const cached = JSON.parse(raw);
      if (!cached || !Array.isArray(cached.conversations)) return;
      if (Date.now() - Number(cached.ts || 0) > 24 * 3600 * 1000) return;
      state.conversations = cached.conversations;
      if (Array.isArray(cached.projects)) {
        state.projects = cached.projects;
        state.hasProjectMeta = true;
        renderProjectOptions();
      }
      renderConvList();
    } catch {}
  }

  function persistConvListShellCache() {
    try {
      if ($("search-input").value.trim() || state.includeArchived) return;
      const snap = {
        ts: Date.now(),
        projects: (state.projects || []).slice(0, 40),
        conversations: (state.conversations || []).slice(0, 60),
      };
      localStorage.setItem("agy_shell_list_v1", JSON.stringify(snap));
    } catch {}
  }

  async function loadConversations(quiet = false, opts = {}) {
    try {
      const q = $("search-input").value.trim();
      const arch = state.includeArchived ? "&include_archived=1" : "";
      const isForce = Boolean(opts && opts.force);
      const forceParam = isForce ? "&force=1" : "";
      const url = `/api/conversations?limit=100&q=${encodeURIComponent(q)}${arch}${forceParam}`;
      const headers = {};
      if (!isForce && state.convListEtag && state.convListEtagUrl === url) {
        headers["If-None-Match"] = state.convListEtag;
      }
      const res = await fetch(url, { credentials: "same-origin", headers });
      if (res.status === 304) {
        return;
      }
      const data = await res.json().catch(() => ({}));
      if (res.status === 401) {
        resetAppOnLogout();
        throw new Error(data.error || "请先登录");
      }
      if (!res.ok) throw new Error(data.error || `请求失败 (${res.status})`);
      const etag = res.headers.get("ETag") || "";
      if (etag) {
        state.convListEtag = etag;
        state.convListEtagUrl = `/api/conversations?limit=100&q=${encodeURIComponent(q)}${arch}`;
      }
      const incoming = Array.isArray(data.conversations) ? data.conversations : [];
      const lsSynced = data.ls_synced !== false;
      const lsFromCache = !!data.ls_from_cache;
      const hadProjectConvs = state.conversations.some((c) => !!c.project_id);
      const incomingHasProjectConvs = incoming.some((c) => !!c.project_id);

      // 防分组坍塌兜底：若本次后端 LS 同步异常且未命中元数据缓存、导致已有项目归属全部丢失，则保留上次正常分组
      const degradedWipeout = !lsSynced && !lsFromCache && !q && hadProjectConvs && !incomingHasProjectConvs;
      if (!degradedWipeout) {
        state.conversations = incoming;
      }
      state.lsSynced = lsSynced;
      state.lsFromCache = lsFromCache;
      if (Array.isArray(data.projects)) {
        state.projects = data.projects;
        state.hasProjectMeta = true;
        renderProjectOptions();
      }
      state.agentapiReady = !!data.agentapi_ready;
      updateStatusPill();
      updateTopbarRenameBtn();
      renderConvList();
      if (lsSynced && !degradedWipeout) {
        persistConvListShellCache();
      }

      if (!state.activeId && state.conversations.length) {
        selectConversation(state.conversations[0].id);
      } else if (state.activeId && !state.conversations.some((c) => c.id === state.activeId) && !q && state.conversations.length && lsSynced) {
        selectConversation(state.conversations[0].id);
      }
    } catch (err) {
      if (!quiet) {
        state.lastConvListHtml = "";
        $("conv-list").innerHTML = `<div class="empty-hint">${escHtml(err.message)}</div>`;
      }
    }
  }

  function updateStatusPill() {
    const pill = $("status-pill");
    const txt = pill.querySelector(".status-text");
    if (!state.agentapiReady) {
      txt.textContent = "只读模式（未经 Sidecar）";
      pill.className = "status-pill warn";
      return;
    }
    if (!state.lsSynced) {
      txt.textContent = state.lsFromCache ? "桌面端同步暂缓（缓存分组）" : "桌面端同步暂缓";
      pill.className = "status-pill warn";
      return;
    }
    txt.textContent = state.sseConnected ? "桌面端实时流已连" : "桌面端实时同步";
    pill.className = "status-pill ok";
  }

  // --- 滚动检测（控制回到底部按钮） ---
  const msgContainer = $("messages");
  const scrollBtn = $("scroll-bottom-btn");
  function updateScrollBtn() {
    const dist = msgContainer.scrollHeight - msgContainer.scrollTop - msgContainer.clientHeight;
    scrollBtn.classList.toggle("hidden", dist < 180);
  }
  function cancelPinBottom() {
    state.pinBottomUntil = 0;
    if (state.pinBottomTimer) {
      clearTimeout(state.pinBottomTimer);
      state.pinBottomTimer = null;
    }
  }
  msgContainer.addEventListener("scroll", updateScrollBtn, { passive: true });
  msgContainer.addEventListener("touchstart", cancelPinBottom, { passive: true });
  msgContainer.addEventListener("wheel", cancelPinBottom, { passive: true });
  msgContainer.addEventListener("pointerdown", cancelPinBottom, { passive: true });
  scrollBtn.addEventListener("click", () => {
    msgContainer.scrollTo({ top: msgContainer.scrollHeight, behavior: "smooth" });
  });

  // --- 清洗并结构化解析用户消息（剥离残留标签与附件路径协议头） ---
  function stripSystemTail(s) {
    return String(s || "").replace(/\s*<\/SYSTEM_MESSAGE>\s*$/i, "").trim();
  }

  function parseUserMessage(raw) {
    const cleaned = stripSystemTail(raw);
    const attMatch = cleaned.match(/^请结合以下本地文件\/附件处理我的请求：\s*\n((?:-\s+[^\n]+\n?)+)(?:\n+([\s\S]*))?$/);
    if (!attMatch) {
      return { attachments: [], text: cleaned };
    }
    const paths = attMatch[1]
      .split("\n")
      .map((l) => l.replace(/^-\s+/, "").trim())
      .filter(Boolean);
    const attachments = paths.map((p) => {
      const rawName = p.split(/[\\/]/).pop() || p;
      const displayName = cleanUploadName(rawName);
      const isImage = /\.(png|jpe?g|webp|gif|bmp)$/i.test(rawName);
      const upMatch = p.match(/[\\/]\.user_uploaded[\\/]([^\\/]+)$/);
      let previewUrl = state.localPreviewMap.get(p) || "";
      if (!previewUrl && isImage && upMatch && state.activeId) {
        previewUrl = `/api/conversations/${encodeURIComponent(state.activeId)}/uploads/${encodeURIComponent(upMatch[1])}`;
      }
      return { path: p, rawName, displayName, isImage, previewUrl };
    });
    return { attachments, text: (attMatch[2] || "").trim() };
  }

  // --- 相对时间格式化（如 刚刚 / 2m ago / 1h ago） ---
  function formatMsgTime(iso) {
    if (!iso) return "";
    const ts = Date.parse(iso);
    if (Number.isNaN(ts)) return "";
    const diff = Math.max(0, Math.floor((Date.now() - ts) / 1000));
    if (diff < 45) return "刚刚";
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return `${Math.floor(diff / 86400)}d ago`;
  }

  const COPY_ICON_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';
  const CHEVRON_RIGHT_SVG = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m9 18 6-6-6-6"/></svg>';

  // 按消息 ID 索引的代码块与原文存储（配合增量 DOM Diff + 一次性事件委托，零闪屏不串位）
  const codeBlockMap = new Map();
  const rawMsgMap = new Map();

  const SEND_ARROW_SVG =
    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14"/><path d="m12 5 7 7-7 7"/></svg>';
  const RUNNING_STOP_SVG =
    '<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2.6"/></svg>';

  function formatDurationSec(sec) {
    const n = Number(sec) || 0;
    if (n < 1) return "";
    if (n < 60) return `${n}s`;
    const m = Math.floor(n / 60);
    const s = n % 60;
    return s ? `${m}m ${s}s` : `${m}m`;
  }

  function formatElapsed(iso) {
    if (!iso) return "";
    const ts = Date.parse(iso);
    if (Number.isNaN(ts)) return "";
    const sec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
    if (sec < 60) return `${sec}s`;
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return `${m}m ${s}s`;
  }

  function refreshLiveElapsedLabels() {
    if (document.hidden) return;
    const nodes = msgContainer.querySelectorAll(".live-elapsed[data-started-at]");
    if (!nodes.length) return;
    nodes.forEach((el) => {
      const txt = formatElapsed(el.dataset.startedAt || "");
      if (txt) el.textContent = txt;
    });
  }

  // 消息容器一次性事件委托（复制代码、复制消息、提问选项交互、打开本地文件、改动文件查看、切换会话、图片灯箱）
  function getQuestionDraft(msgId) {
    let d = state.questionDrafts.get(msgId);
    if (!d) {
      d = { selected: new Map(), other: new Map() };
      state.questionDrafts.set(msgId, d);
    }
    return d;
  }

  function composeQuestionReply(msgId) {
    const m = (state.lastPayload && state.lastPayload.messages || []).find((x) => x.id === msgId);
    if (!m || !m.question_card) return "";
    const qs = m.question_card.questions || [];
    const draft = getQuestionDraft(msgId);
    const lines = [];
    qs.forEach((q, qIdx) => {
      const picks = [];
      const set = draft.selected.get(qIdx);
      if (set && set.size) {
        Array.from(set).sort((a, b) => a - b).forEach((oIdx) => {
          const txt = (q.options || [])[oIdx];
          if (txt) picks.push(txt);
        });
      }
      const otherTxt = String(draft.other.get(qIdx) || "").trim();
      if (otherTxt) picks.push(otherTxt);
      if (picks.length) {
        lines.push(qs.length > 1 ? `A${qIdx + 1}: ${picks.join("；")}` : picks.join("；"));
      }
    });
    return lines.join("\n");
  }

  function syncQuestionCardButtons(cardEl) {
    if (!cardEl) return;
    const mid = cardEl.dataset.qMsgId || "";
    const reply = composeQuestionReply(mid);
    const sendBtn = cardEl.querySelector(".q-send-btn");
    if (sendBtn) sendBtn.disabled = !reply || state.sending;
  }

  msgContainer.addEventListener("input", (e) => {
    const inp = e.target.closest(".q-other-input");
    if (!inp) return;
    const card = inp.closest(".question-card");
    const mid = card ? (card.dataset.qMsgId || "") : "";
    const qIdx = Number(inp.dataset.qIdx || "0");
    if (!mid) return;
    getQuestionDraft(mid).other.set(qIdx, inp.value);
    syncQuestionCardButtons(card);
  });

  msgContainer.addEventListener("click", async (e) => {
    const qOptBtn = e.target.closest(".q-opt-btn");
    if (qOptBtn) {
      const card = qOptBtn.closest(".question-card");
      const mid = card ? (card.dataset.qMsgId || "") : "";
      const qIdx = Number(qOptBtn.dataset.qIdx || "0");
      const oIdx = Number(qOptBtn.dataset.oIdx || "0");
      const isMulti = qOptBtn.dataset.multi === "1";
      if (!mid) return;
      const draft = getQuestionDraft(mid);
      let set = draft.selected.get(qIdx);
      if (!set) { set = new Set(); draft.selected.set(qIdx, set); }
      if (isMulti) {
        if (set.has(oIdx)) set.delete(oIdx);
        else set.add(oIdx);
      } else {
        if (set.has(oIdx)) set.clear();
        else { set.clear(); set.add(oIdx); }
      }
      const block = qOptBtn.closest(".q-block");
      if (block) {
        block.querySelectorAll(".q-opt-btn").forEach((b) => {
          const idx = Number(b.dataset.oIdx || "-1");
          b.classList.toggle("selected", set.has(idx));
        });
      }
      syncQuestionCardButtons(card);
      return;
    }

    const qCopyBtn = e.target.closest(".q-copy-btn");
    if (qCopyBtn) {
      const card = qCopyBtn.closest(".question-card");
      const mid = card ? (card.dataset.qMsgId || "") : "";
      const reply = composeQuestionReply(mid);
      if (!reply) { showToast("请先选择选项或填写补充说明"); return; }
      try {
        await navigator.clipboard.writeText(reply);
        showToast("已复制你的选择");
      } catch {
        showToast("复制失败");
      }
      return;
    }

    const qSendBtn = e.target.closest(".q-send-btn");
    if (qSendBtn) {
      const card = qSendBtn.closest(".question-card");
      const mid = card ? (card.dataset.qMsgId || "") : "";
      const isBridged = qSendBtn.classList.contains("is-bridged");
      const defaultLabel = isBridged ? "提交选择并继续" : "排队发为补充消息";
      const reply = composeQuestionReply(mid);
      if (!reply || !state.activeId || state.sending) return;
      const targetConvId = state.activeId;
      qSendBtn.disabled = true;
      qSendBtn.textContent = "提交中...";
      try {
        await api(`/api/conversations/${encodeURIComponent(targetConvId)}/messages`, {
          method: "POST",
          body: JSON.stringify({ prompt: reply }),
        });
        state.questionDrafts.delete(mid);
        if (isBridged) {
          showToast("已提交选择，Agent 正在继续执行", 2600, { type: "success" });
        } else {
          showToast("已排队发为补充消息（交互提问仍需在桌面端或官方远程控制确认）", 3000, { type: "info" });
        }
        setTimeout(() => loadActiveConversation(false), 260);
      } catch (err) {
        showToast("发送失败：" + err.message, 2800, { type: "error" });
      } finally {
        qSendBtn.textContent = defaultLabel;
        syncQuestionCardButtons(card);
      }
      return;
    }

    const fcDlAllBtn = e.target.closest(".fc-dl-all-btn");
    if (fcDlAllBtn) {
      e.preventDefault();
      e.stopPropagation();
      const fcid = fcDlAllBtn.dataset.fcId || "";
      const paths = filesChangedPathsMap.get(fcid) || [];
      if (!paths.length) {
        showToast("没有可下载的修改文件", 2200, { type: "warn" });
        return;
      }
      if (paths.length === 1) {
        await downloadLocalFile(paths[0]);
      } else {
        const titleSlug = (($("active-title") && $("active-title").textContent) || "modified-files")
          .replace(/[\\/:*?"<>|\s]+/g, "-")
          .replace(/^-+|-+$/g, "")
          .slice(0, 32) || "modified-files";
        await downloadModifiedFilesZip(paths, `${titleSlug}-${paths.length}files.zip`, fcDlAllBtn);
      }
      return;
    }

    const fcDlOneBtn = e.target.closest(".fc-dl-one-btn");
    if (fcDlOneBtn) {
      e.preventDefault();
      e.stopPropagation();
      const fp = fcDlOneBtn.dataset.filePath || "";
      const fname = fcDlOneBtn.dataset.fileName || "";
      if (fp) await downloadLocalFile(fp, fname, fcDlOneBtn);
      return;
    }

    const reviewBtn = e.target.closest(".fc-review-btn");
    if (reviewBtn) {
      e.preventDefault();
      e.stopPropagation();
      const card = reviewBtn.closest(".files-changed-card");
      const firstPath = reviewBtn.dataset.firstPath || "";
      const fileCount = Number(reviewBtn.dataset.fileCount || "0");
      if (fileCount <= 1 && firstPath) {
        openLocalFile(firstPath);
      } else if (card) {
        if (!card.open) {
          card.open = true;
          const fcid = card.dataset.fcId || "";
          if (fcid) state.openFilesChangedIds.add(fcid);
        } else if (firstPath) {
          openLocalFile(firstPath);
        }
      }
      return;
    }

    const copyBtn = e.target.closest(".copy-btn");
    if (copyBtn) {
      const code = codeBlockMap.get(copyBtn.dataset.copyKey || "") || "";
      try {
        await navigator.clipboard.writeText(code);
        copyBtn.textContent = "✓ 已复制";
        showToast("代码已复制到剪贴板");
        setTimeout(() => (copyBtn.textContent = "复制代码"), 1600);
      } catch {
        showToast("复制失败，请手动选择");
      }
      return;
    }

    const msgCopy = e.target.closest(".msg-copy-btn");
    if (msgCopy) {
      const txt = rawMsgMap.get(msgCopy.dataset.msgCopy || "") || "";
      try {
        await navigator.clipboard.writeText(txt);
        showToast("已复制到剪贴板");
      } catch {
        showToast("复制失败");
      }
      return;
    }

    const convChip = e.target.closest(".conv-ref-chip");
    if (convChip) {
      const cid = convChip.dataset.convId || "";
      if (cid && /^[0-9a-f-]{36}$/i.test(cid)) {
        selectConversation(cid);
        showToast(`已切换到会话 ${cid.slice(0, 8)}`);
      }
      return;
    }

    const fileTarget = e.target.closest(".file-chip:not(.conv-ref-chip), .user-file-pill, .trace-file-btn, .fc-file-row");
    if (fileTarget) {
      const fp = fileTarget.dataset.filePath || "";
      if (fp) openLocalFile(fp);
      return;
    }

    const imgCard = e.target.closest(".user-img-card");
    if (imgCard) {
      const src = imgCard.dataset.imgSrc || "";
      if (src) {
        openImageLightbox(src, imgCard.dataset.imgCap || imgCard.title || "");
      } else {
        const fp = imgCard.dataset.filePath || "";
        try {
          await navigator.clipboard.writeText(fp);
          showToast(`已复制路径：${imgCard.textContent.replace(/^🖼️\s*/, "")}`);
        } catch {
          showToast(fp);
        }
      }
    }
  });

  function clearMessageStage() {
    msgContainer.innerHTML = "";
    codeBlockMap.clear();
    rawMsgMap.clear();
    state.renderedItems = [];
    state.stepsCardEl = null;
    state.stepsCardSig = "";
    state.waitingHintEl = null;
    state.waitingHintSig = "";
    state.loadEarlierEl = null;
    state.loadEarlierSig = "";
  }

  function showSwitchSkeleton() {
    clearMessageStage();
    msgContainer.innerHTML =
      '<div class="conv-skeleton" aria-hidden="true">' +
      '<div class="sk-row sk-user"><div class="sk-bar w-45"></div></div>' +
      '<div class="sk-row"><div class="sk-bar w-28 sk-sm"></div><div class="sk-bar w-90"></div><div class="sk-bar w-72"></div></div>' +
      '<div class="sk-row"><div class="sk-bar w-84"></div><div class="sk-bar w-58"></div></div>' +
      "</div>";
  }

  function getConvTail(convId) {
    return state.convTailMap.get(convId) || 40;
  }

  function cacheConvPayload(convId, payload) {
    if (!convId || !payload) return;
    if (state.convCache.has(convId)) state.convCache.delete(convId);
    state.convCache.set(convId, payload);
    while (state.convCache.size > 16) {
      const oldestKey = state.convCache.keys().next().value;
      state.convCache.delete(oldestKey);
    }
  }

  function fnv1aHash(str) {
    let h = 2166136261;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0).toString(36);
  }

  function msgSignature(m, isRunning, isLastMsg) {
    const c = String(m.content || "");
    const tr = m.trace || [];
    const trDigest = tr.length
      ? fnv1aHash(tr.map((t) => `${t.label || ""}:${t.detail || ""}:${t.file || ""}`).join("\n"))
      : "0";
    const fc = m.files_changed;
    const fcDigest = fc && fc.count
      ? `${fc.count}:${fc.added || 0}:${fc.deleted || 0}:${fnv1aHash((fc.files || []).map((f) => `${f.path}:${f.added}:${f.deleted}`).join("|"))}`
      : "0";
    const qc = m.question_card;
    const qcDigest = qc && Array.isArray(qc.questions)
      ? `${qc.answered ? 1 : 0}:${qc.web_bridged ? 1 : 0}:${qc.questions.length}:${fnv1aHash(qc.questions.map((q) => `${q.question}|${q.answer || ""}`).join("\n"))}`
      : "0";
    const liveFlag = m.pending ? (isRunning ? "R" : "I") : "";
    const hideAct = m.intermediate || (isRunning && isLastMsg) ? 1 : 0;
    return `${m.id}|${m.role}|${m.source || ""}|${c.length}:${fnv1aHash(c)}|${m.intermediate ? 1 : 0}|${hideAct}|${liveFlag}|${m.live_phase || ""}|${m.trace_title || ""}|${m.trace_duration_sec || 0}|${m.started_at || ""}|${tr.length}:${trDigest}|${fcDigest}|${qcDigest}`;
  }

  function stripRecPrefix(optText) {
    const s = String(optText || "").trim();
    const m = s.match(/^\(\s*Recommended\s*\)\s*/i);
    if (m) return { rec: true, text: s.slice(m[0].length).trim() };
    return { rec: false, text: s };
  }

  function isOptionMatchedAnswer(optRaw, answerRaw) {
    const ans = String(answerRaw || "").trim();
    if (!ans) return false;
    const cleanOpt = stripRecPrefix(optRaw).text;
    if (ans === optRaw.trim() || ans === cleanOpt) return true;
    const parts = ans.split(/\n|,\s*(?=\(Recommended\)|[^\s])|[;；]\s*/).map((x) => x.trim()).filter(Boolean);
    return parts.some((p) => p === optRaw.trim() || p === cleanOpt || stripRecPrefix(p).text === cleanOpt);
  }

  function buildQuestionCardHtml(msgId, qc) {
    if (!qc || !Array.isArray(qc.questions) || !qc.questions.length) return "";
    const answered = Boolean(qc.answered);
    const webBridged = Boolean(qc.web_bridged);
    const qs = qc.questions;
    const draft = !answered ? state.questionDrafts.get(msgId) : null;

    const headHtml = answered
      ? `<div class="q-head"><span class="q-status"><span class="q-done-mark">✓</span><span>已确认选择</span></span><span class="q-badge">${qs.length} 项提问</span></div>`
      : webBridged
        ? `<div class="q-head"><span class="q-status"><span class="q-dot-ready"></span><span>可在 Web 直接选择</span></span><span class="q-badge">${qs.length} 项提问</span></div>`
        : `<div class="q-head"><span class="q-status"><span class="q-dot-wait"></span><span>等待桌面端确认</span></span><span class="q-badge">${qs.length} 项提问</span></div>`;

    const blocksHtml = qs.map((q, qIdx) => {
      const numPrefix = qs.length > 1 ? `${qIdx + 1}. ` : "";
      const multiTag = q.is_multi_select ? '<span class="q-multi-tag">可多选</span>' : "";
      const titleHtml = `<div class="q-title">${escHtml(numPrefix)}${renderInline(q.question || "请选择处理方式")}${multiTag}</div>`;

      let matchedAny = false;
      const draftSet = draft ? draft.selected.get(qIdx) : null;
      const optsHtml = (q.options || []).map((optRaw, oIdx) => {
        const parsed = stripRecPrefix(optRaw);
        const recHtml = parsed.rec ? '<span class="q-rec-tag">推荐</span>' : "";
        if (answered) {
          const hit = isOptionMatchedAnswer(optRaw, q.answer);
          if (hit) matchedAny = true;
          return (
            `<div class="q-opt${hit ? " answered-hit" : ""}">` +
            `<span class="q-opt-idx">${hit ? "✓" : oIdx + 1}</span>` +
            `<span class="q-opt-text">${recHtml}${renderInline(parsed.text)}</span>` +
            `</div>`
          );
        }
        const isSel = Boolean(draftSet && draftSet.has(oIdx));
        return (
          `<button type="button" class="q-opt q-opt-btn${isSel ? " selected" : ""}" data-q-idx="${qIdx}" data-o-idx="${oIdx}" data-multi="${q.is_multi_select ? "1" : "0"}">` +
          `<span class="q-opt-idx">${oIdx + 1}</span>` +
          `<span class="q-opt-text">${recHtml}${renderInline(parsed.text)}</span>` +
          `</button>`
        );
      }).join("");

      let extraHtml = "";
      if (answered && q.answer && !matchedAny) {
        extraHtml = `<div class="q-custom-ans"><strong>已回复：</strong>${escHtml(q.answer)}</div>`;
      } else if (!answered) {
        const otherVal = draft ? String(draft.other.get(qIdx) || "") : "";
        extraHtml = `<input type="text" class="q-other-input" data-q-idx="${qIdx}" placeholder="或填写其他自定义回复..." value="${escHtml(otherVal)}" />`;
      }
      return `<div class="q-block">${titleHtml}<div class="q-options">${optsHtml}</div>${extraHtml}</div>`;
    }).join("");

    let footHtml = "";
    if (!answered) {
      const hasDraft = Boolean(composeQuestionReply(msgId));
      if (webBridged) {
        footHtml =
          `<div class="q-foot">` +
          `<div class="q-foot-acts">` +
          `<button type="button" class="q-send-btn is-bridged"${hasDraft ? "" : " disabled"}>提交选择并继续</button>` +
          `<button type="button" class="q-copy-btn">复制选择</button>` +
          `</div>` +
          `<div class="q-hint">已通过官方 Hook 转为非阻塞交互：点击提交后会立即唤醒 Agent 继续执行。</div>` +
          `</div>`;
      } else {
        footHtml =
          `<div class="q-foot">` +
          `<div class="q-limit-note"><span class="q-limit-ico" aria-hidden="true">!</span><span>Sidecar 官方接口暂不支持直接提交原生弹窗，请在桌面端或官方 Remote Control 点击 <strong>Submit / Skip</strong>；可在右上角「··· → Web 提问桥接」开启自动转换。</span></div>` +
          `<div class="q-foot-acts">` +
          `<button type="button" class="q-send-btn"${hasDraft ? "" : " disabled"}>排队发为补充消息</button>` +
          `<button type="button" class="q-copy-btn">复制选择</button>` +
          `</div>` +
          `<div class="q-hint">提示：点击左侧按钮仅会将所选内容作为后续消息排队发送，无法直接解除当前桌面弹窗等待态。</div>` +
          `</div>`;
      }
    }

    const cardCls = answered ? " answered" : (webBridged ? " pending bridged" : " pending");
    return (
      `<div class="question-card${cardCls}" data-q-msg-id="${escHtml(msgId)}">` +
      `${headHtml}<div class="q-body">${blocksHtml}</div>${footHtml}` +
      `</div>`
    );
  }

  const DOWNLOAD_ICON_SVG = '<svg width="13.5" height="13.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>';
  const filesChangedPathsMap = new Map();

  function parseDispositionFilename(hdr, fallback) {
    const raw = String(hdr || "");
    const mStar = raw.match(/filename\*\s*=\s*UTF-8''([^;\r\n]+)/i);
    if (mStar) {
      try { return decodeURIComponent(mStar[1].trim()); } catch {}
    }
    const mPlain = raw.match(/filename\s*=\s*"?([^";\r\n]+)"?/i);
    if (mPlain && mPlain[1]) return mPlain[1].trim();
    return fallback || "download";
  }

  function triggerBlobDownload(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename || "download";
    a.rel = "noopener";
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    setTimeout(() => {
      try { a.remove(); } catch {}
      try { URL.revokeObjectURL(url); } catch {}
    }, 15000);
  }

  async function downloadLocalFile(filePath, fallbackName = "", btnEl = null) {
    const fp = String(filePath || "").trim();
    if (!fp) return;
    const baseName = fallbackName || fp.replace(/\\/g, "/").split("/").filter(Boolean).pop() || "file";
    if (btnEl) btnEl.disabled = true;
    try {
      const res = await fetch(`/api/fs/raw?path=${encodeURIComponent(fp)}&download=1`, {
        credentials: "same-origin",
      });
      if (res.status === 401) {
        resetAppOnLogout();
        return;
      }
      if (!res.ok) {
        const errObj = await res.json().catch(() => ({}));
        throw new Error(errObj.error || `下载失败 (${res.status})`);
      }
      const blob = await res.blob();
      const finalName = parseDispositionFilename(res.headers.get("Content-Disposition"), baseName);
      triggerBlobDownload(blob, finalName);
      showToast(`已开始下载：${finalName}`, 2200, { type: "success" });
    } catch (err) {
      showToast("下载失败：" + (err && err.message ? err.message : "未知错误"), 3000, { type: "error" });
    } finally {
      if (btnEl) btnEl.disabled = false;
    }
  }

  async function downloadModifiedFilesZip(paths, zipName = "modified-files.zip", btnEl = null) {
    const cleanPaths = (paths || []).map((p) => String(p || "").trim()).filter(Boolean);
    if (!cleanPaths.length) return;
    if (btnEl) btnEl.disabled = true;
    showToast(`正在打包 ${cleanPaths.length} 个修改文件...`, 8000, { type: "info" });
    try {
      const headers = { "Content-Type": "application/json" };
      if (state.csrfToken) headers["X-CSRF-Token"] = state.csrfToken;
      const res = await fetch("/api/fs/download-zip", {
        method: "POST",
        credentials: "same-origin",
        headers,
        body: JSON.stringify({ paths: cleanPaths, filename: zipName }),
      });
      if (res.status === 401) {
        resetAppOnLogout();
        return;
      }
      if (!res.ok) {
        const errObj = await res.json().catch(() => ({}));
        throw new Error(errObj.error || `打包下载失败 (${res.status})`);
      }
      const blob = await res.blob();
      const incCnt = Number(res.headers.get("X-Zip-File-Count") || cleanPaths.length);
      const skipCnt = Number(res.headers.get("X-Zip-Skipped-Count") || 0);
      const finalName = parseDispositionFilename(res.headers.get("Content-Disposition"), zipName);
      triggerBlobDownload(blob, finalName);
      const skipNote = skipCnt > 0 ? `（跳过 ${skipCnt} 个已删除或未授权文件）` : "";
      showToast(`已打包下载 ${incCnt} 个文件${skipNote}`, 2800, { type: "success" });
    } catch (err) {
      showToast("打包下载失败：" + (err && err.message ? err.message : "未知错误"), 3200, { type: "error" });
    } finally {
      if (btnEl) btnEl.disabled = false;
    }
  }

  function buildFilesChangedHtml(msgId, fc) {
    if (!fc || !fc.count || !Array.isArray(fc.files) || !fc.files.length) return "";
    const isOpen = state.openFilesChangedIds.has(msgId);
    const validPaths = fc.files.map((f) => String(f.path || "").trim()).filter(Boolean);
    filesChangedPathsMap.set(msgId, validPaths);
    const statsHtml =
      (fc.added ? `<span class="fc-add">+${fc.added}</span>` : "") +
      (fc.deleted ? `<span class="fc-del">-${fc.deleted}</span>` : "");
    const nameCounts = new Map();
    fc.files.forEach((f) => {
      const n = String(f.name || f.path || "文件");
      nameCounts.set(n, (nameCounts.get(n) || 0) + 1);
    });
    const rowsHtml = fc.files
      .map((f) => {
        const baseName = String(f.name || f.path || "文件");
        let dispName = baseName;
        if ((nameCounts.get(baseName) || 0) > 1 && f.path) {
          const parts = String(f.path).replace(/\\/g, "/").split("/").filter(Boolean);
          if (parts.length >= 2) dispName = `${parts[parts.length - 2]}/${parts[parts.length - 1]}`;
        }
        const fStats =
          (f.added ? `<span class="fc-add">+${f.added}</span>` : "") +
          (f.deleted ? `<span class="fc-del">-${f.deleted}</span>` : "");
        const dlBtn = f.path
          ? `<button type="button" class="fc-dl-one-btn" data-file-path="${escHtml(f.path)}" data-file-name="${escHtml(baseName)}" title="下载 ${escHtml(baseName)}" aria-label="下载 ${escHtml(baseName)}">${DOWNLOAD_ICON_SVG}</button>`
          : "";
        return (
          `<div class="fc-row-wrap">` +
          `<button type="button" class="fc-file-row" data-file-path="${escHtml(f.path || "")}" title="点击查看：${escHtml(f.path || baseName)}">` +
          `<span class="fc-file-name">${escHtml(dispName)}</span>` +
          `<span class="fc-file-stats">${fStats}</span>` +
          `</button>` +
          `${dlBtn}` +
          `</div>`
        );
      })
      .join("");
    const dlAllBtn = validPaths.length
      ? `<button type="button" class="fc-dl-all-btn" data-fc-id="${escHtml(msgId)}" title="${validPaths.length > 1 ? "将本轮所有修改文件打包为 ZIP 下载" : "下载该修改文件"}">${DOWNLOAD_ICON_SVG}<span>${validPaths.length > 1 ? "打包下载" : "下载"}</span></button>`
      : "";
    return (
      `<details class="files-changed-card" data-fc-id="${escHtml(msgId)}" ${isOpen ? "open" : ""}>` +
      `<summary class="fc-head">` +
      `<span class="fc-left">` +
      `<span class="fc-count">${fc.count} 个文件已修改</span>` +
      `${statsHtml}` +
      `</span>` +
      `<span class="fc-head-right">${dlAllBtn}<span class="fc-chevron">${CHEVRON_RIGHT_SVG}</span></span>` +
      `</summary>` +
      `<div class="fc-list">${rowsHtml}</div>` +
      `</details>`
    );
  }

  function renderUserBubbleHtml(text) {
    const raw = String(text || "").trim();
    if (!raw) return "";
    if (raw.startsWith("[AGY_WEB_SLASH")) {
      const mCmd = raw.match(/^\[AGY_WEB_SLASH\s+cmd="([^"]+)"\]/);
      const utIdx = raw.indexOf("[USER_TASK]");
      if (mCmd && utIdx >= 0) {
        const cmd = mCmd[1];
        const task = raw.slice(utIdx + "[USER_TASK]".length).trim();
        return `<div class="bubble"><span class="slash-cmd-chip">${escHtml(cmd)}</span>${task ? ` ${escHtml(task)}` : ""}</div>`;
      }
    }
    return `<div class="bubble">${escHtml(raw)}</div>`;
  }

  function buildMessageElement(m, isRunning, isFresh, isLastMsg) {
    const wrap = document.createElement("div");
    wrap.dataset.msgId = m.id;

    if (m.role === "user") {
      wrap.className = "msg user" + (isFresh ? " msg-fresh" : "");
      const parsed = parseUserMessage(m.content);
      const rel = m.source === "sending" ? "正在送达..." : formatMsgTime(m.created_at);
      rawMsgMap.set(m.id, parsed.text || m.content);

      let attHtml = "";
      if (parsed.attachments.length) {
        const imgCount = parsed.attachments.filter((a) => a.isImage && a.previewUrl).length;
        const isSingleImg = imgCount === 1 && parsed.attachments.length === 1;
        const cards = parsed.attachments.map((a) => {
          if (a.isImage && a.previewUrl) {
            return (
              `<button type="button" class="user-img-card${isSingleImg ? " single" : ""}" data-img-src="${escHtml(a.previewUrl)}" data-img-cap="${escHtml(a.displayName)}" data-file-path="${escHtml(a.path)}" title="点击放大查看：${escHtml(a.displayName)}">` +
              `<img src="${escHtml(a.previewUrl)}" alt="${escHtml(a.displayName)}" loading="lazy" decoding="async" />` +
              `<span class="user-img-cap">${escHtml(a.displayName)}</span>` +
              `</button>`
            );
          }
          const icon = a.isImage ? "🖼️" : "📎";
          return (
            `<button type="button" class="user-file-pill" data-file-path="${escHtml(a.path)}" title="点击查看：${escHtml(a.path)}">` +
            `<span>${icon}</span><span class="uatt-name">${escHtml(a.displayName)}</span>` +
            `</button>`
          );
        }).join("");
        attHtml = `<div class="user-att-list${isSingleImg ? " single-img" : (imgCount > 1 ? " multi-img" : "")}">${cards}</div>`;
      }
      const bubbleHtml = renderUserBubbleHtml(parsed.text);
      const copyBtn = parsed.text
        ? `<button type="button" class="ghost-act-btn msg-copy-btn" data-msg-copy="${escHtml(m.id)}" title="复制消息">${COPY_ICON_SVG}</button>`
        : "";
      wrap.innerHTML =
        `${attHtml}${bubbleHtml}` +
        `<div class="msg-actions-row">${rel ? `<span>${escHtml(rel)}</span>` : ""}${copyBtn}</div>`;

      wrap.querySelectorAll(".user-img-card img").forEach((img) => {
        if (img.complete && img.naturalWidth > 0) img.classList.add("loaded");
        img.addEventListener("load", () => {
          img.classList.add("loaded");
          if (Date.now() < state.pinBottomUntil) {
            msgContainer.scrollTop = msgContainer.scrollHeight;
            updateScrollBtn();
          }
        });
        img.addEventListener("error", () => {
          const card = img.closest(".user-img-card");
          img.remove();
          if (card) {
            card.classList.remove("user-img-card", "single");
            card.classList.add("user-file-pill");
            card.dataset.imgSrc = "";
          }
        });
      });
      return wrap;
    }

    const hasContent = Boolean(m.content);
    const hasQuestion = Boolean(m.question_card && Array.isArray(m.question_card.questions) && m.question_card.questions.length);
    const hasVisual = hasContent || hasQuestion;
    const livePending = Boolean(m.pending && isRunning);
    wrap.className =
      "msg assistant" +
      (m.intermediate ? " intermediate" : "") +
      (!hasVisual ? " trace-only" : "") +
      (isFresh && hasVisual ? " msg-fresh" : "");

    let traceHtml = "";
    if (m.trace && m.trace.length) {
      const isOpen = state.openTraceIds.has(m.id);
      const titleText = m.trace_title || (livePending ? "正在执行" : `执行了 ${m.trace.length} 步`);
      let timeHtml = "";
      if (livePending && m.started_at) {
        timeHtml = `<span class="live-elapsed" data-started-at="${escHtml(m.started_at)}">${escHtml(formatElapsed(m.started_at))}</span>`;
      } else if (!livePending && m.trace_duration_sec >= 1) {
        const durStr = formatDurationSec(m.trace_duration_sec);
        if (durStr && !titleText.includes(durStr)) {
          timeHtml = `<span class="trace-dur">${escHtml(durStr)}</span>`;
        }
      }
      const rows = m.trace
        .map((t) => {
          const labelNode = t.file
            ? `<button type="button" class="trace-file-btn" data-file-path="${escHtml(t.file)}" title="点击查看文件">${escHtml(t.label || "文件")}</button>`
            : `<strong>${escHtml(t.label || "步骤")}</strong>`;
          const detailNode = t.detail ? `<span class="trace-detail-sub">${escHtml(t.detail)}</span>` : "";
          return `<div class="trace-row">${labelNode}${detailNode}</div>`;
        })
        .join("");
      traceHtml =
        `<details class="trace-details${livePending ? " live" : ""}" data-trace-id="${escHtml(m.id)}" ${isOpen ? "open" : ""}>` +
        `<summary><span>${escHtml(titleText)}</span>${timeHtml}<span class="trace-chevron">${CHEVRON_RIGHT_SVG}</span></summary>` +
        `<div class="trace-list">${rows}</div></details>`;
    } else if (livePending) {
      // 无工具轨迹的纯思考等待行（官方极简无框纯文字 + 实时秒表）
      const thinkTitle = m.trace_title || "正在思考";
      const elapsedHtml = m.started_at
        ? `<span class="live-elapsed" data-started-at="${escHtml(m.started_at)}">${escHtml(formatElapsed(m.started_at))}</span>`
        : "";
      traceHtml =
        `<div class="live-thinking-row">` +
        `<span>${escHtml(thinkTitle)}</span>` +
        `${elapsedHtml}` +
        `</div>`;
    }

    let bodyHtml = "";
    let footHtml = "";
    if (hasContent) {
      const rendered = renderMarkdown(m.content);
      rendered.codeBlocks.forEach((b, idx) => codeBlockMap.set(`${m.id}:${idx}`, b.code));
      rawMsgMap.set(m.id, m.content);
      const htmlWithKeys = rendered.html.replace(
        /data-copy-idx="(\d+)"/g,
        (_, idx) => `data-copy-key="${escHtml(m.id)}:${idx}"`
      );
      bodyHtml = `<div class="md">${htmlWithKeys}</div>`;
      // 仅最终收口回复且非当前正在运行尾部时显示底部操作栏（镜像对称：复制在左 + 时间在右）
      if (!m.intermediate && !(isRunning && isLastMsg)) {
        const rel = formatMsgTime(m.created_at);
        footHtml =
          `<div class="msg-actions-row">` +
          `<button type="button" class="ghost-act-btn msg-copy-btn" data-msg-copy="${escHtml(m.id)}" title="复制全文">${COPY_ICON_SVG}</button>` +
          `${rel ? `<span>${escHtml(rel)}</span>` : ""}` +
          `</div>`;
      }
    }

    const questionCardHtml = hasQuestion ? buildQuestionCardHtml(m.id, m.question_card) : "";
    const filesChangedHtml = buildFilesChangedHtml(m.id, m.files_changed);

    wrap.innerHTML =
      `<div class="assistant-wrap">` +
      `<div class="assistant-body">${traceHtml}${bodyHtml}${questionCardHtml}</div>` +
      `${filesChangedHtml}` +
      `${footHtml}` +
      `</div>`;

    const det = wrap.querySelector(".trace-details");
    if (det) {
      det.addEventListener("toggle", () => {
        const tid = det.dataset.traceId;
        if (!tid) return;
        if (det.open) state.openTraceIds.add(tid);
        else state.openTraceIds.delete(tid);
      });
    }
    const fcDet = wrap.querySelector(".files-changed-card");
    if (fcDet) {
      fcDet.addEventListener("toggle", () => {
        const fcid = fcDet.dataset.fcId;
        if (!fcid) return;
        if (fcDet.open) state.openFilesChangedIds.add(fcid);
        else state.openFilesChangedIds.delete(fcid);
      });
    }
    return wrap;
  }

  function syncStepsCard(steps, isRunning) {
    const clean = Array.isArray(steps) ? steps : [];
    const sig = clean.map((s) => `${s.status}:${s.title}`).join("|") + `|${isRunning ? 1 : 0}`;
    // 任务空闲完成后自动收起底部独立步骤卡，避免在回复下方与输入框之间堆叠多层卡片
    if (!clean.length || !isRunning) {
      if (state.stepsCardEl) {
        state.stepsCardEl.remove();
        state.stepsCardEl = null;
        state.stepsCardSig = "";
      }
      return;
    }
    if (state.stepsCardEl && state.stepsCardSig === sig) {
      if (state.stepsCardEl.parentNode === msgContainer && msgContainer.lastElementChild !== state.stepsCardEl) {
        msgContainer.appendChild(state.stepsCardEl);
      }
      return;
    }

    const doneCnt = clean.filter((s) => s.status === "done").length;
    const activeStep = clean.find((s) => s.status === "in_progress");
    const allDone = doneCnt === clean.length;
    const summaryTitle = activeStep
      ? activeStep.title
      : (allDone ? "全部步骤已完成" : clean[0].title);

    const rowsHtml = clean.map((s) => {
      let ic = '<span class="step-ic pending">○</span>';
      if (s.status === "done") ic = '<span class="step-ic done">✓</span>';
      else if (s.status === "in_progress") ic = '<span class="step-ic"><span class="spinner"></span></span>';
      else if (s.status === "failed") ic = '<span class="step-ic failed">✕</span>';
      else if (s.status === "skipped") ic = '<span class="step-ic pending">–</span>';
      return `<div class="step-row ${escHtml(s.status)}">${ic}<span>${escHtml(s.title)}</span></div>`;
    }).join("");

    const cardWrap = document.createElement("div");
    cardWrap.className = "steps-card-wrap";
    cardWrap.innerHTML =
      `<details class="steps-card" ${state.stepsCardOpen ? "open" : ""}>` +
      `<summary>` +
      `${activeStep && isRunning ? '<span class="spinner"></span>' : ""}` +
      `<span class="steps-progress-pill${allDone ? " all-done" : ""}">${doneCnt}/${clean.length}</span>` +
      `<span class="steps-summary-title">${escHtml(summaryTitle)}</span>` +
      `<span class="trace-chevron">${CHEVRON_RIGHT_SVG}</span>` +
      `</summary>` +
      `<div class="steps-list">${rowsHtml}</div>` +
      `</details>`;

    const det = cardWrap.querySelector(".steps-card");
    if (det) {
      det.addEventListener("toggle", () => {
        state.stepsCardOpen = det.open;
      });
    }

    if (state.stepsCardEl) state.stepsCardEl.remove();
    state.stepsCardEl = cardWrap;
    state.stepsCardSig = sig;
    msgContainer.appendChild(cardWrap);
  }

  function syncWaitingHint(hintText) {
    const clean = String(hintText || "").trim();
    if (!clean) {
      if (state.waitingHintEl) {
        state.waitingHintEl.remove();
        state.waitingHintEl = null;
        state.waitingHintSig = "";
      }
      return;
    }
    if (state.waitingHintEl && state.waitingHintSig === clean) {
      if (state.waitingHintEl.parentNode === msgContainer) {
        if (state.stepsCardEl && state.stepsCardEl.parentNode === msgContainer) {
          if (state.waitingHintEl.nextElementSibling !== state.stepsCardEl) {
            msgContainer.insertBefore(state.waitingHintEl, state.stepsCardEl);
          }
        } else if (msgContainer.lastElementChild !== state.waitingHintEl) {
          msgContainer.appendChild(state.waitingHintEl);
        }
      }
      return;
    }
    const wrap = document.createElement("div");
    wrap.className = "waiting-hint-wrap";
    wrap.innerHTML = `<div class="waiting-hint-row" title="${escHtml(clean)}">${escHtml(clean)}</div>`;
    if (state.waitingHintEl) state.waitingHintEl.remove();
    state.waitingHintEl = wrap;
    state.waitingHintSig = clean;
    if (state.stepsCardEl && state.stepsCardEl.parentNode === msgContainer) {
      msgContainer.insertBefore(wrap, state.stepsCardEl);
    } else {
      msgContainer.appendChild(wrap);
    }
  }

  function syncLoadEarlierBar(hasMore, remainingCount) {
    if (!hasMore || !remainingCount) {
      if (state.loadEarlierEl) {
        state.loadEarlierEl.remove();
        state.loadEarlierEl = null;
        state.loadEarlierSig = "";
      }
      return;
    }
    const sig = `${state.activeId}:${remainingCount}`;
    if (state.loadEarlierEl && state.loadEarlierSig === sig) {
      if (state.loadEarlierEl.parentNode === msgContainer && msgContainer.firstElementChild !== state.loadEarlierEl) {
        msgContainer.insertBefore(state.loadEarlierEl, msgContainer.firstElementChild);
      }
      return;
    }
    const wrap = document.createElement("div");
    wrap.className = "load-earlier-wrap";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "load-earlier-btn";
    btn.textContent = `查看更早的 ${remainingCount} 条消息`;
    btn.addEventListener("click", async () => {
      if (!state.activeId || btn.disabled) return;
      btn.disabled = true;
      btn.textContent = "正在展开历史消息...";
      const cid = state.activeId;
      state.convTailMap.set(cid, 240);
      await loadActiveConversation(true, { preserveScroll: true });
      if (state.activeId === cid) connectConversationStream(cid);
    });
    wrap.appendChild(btn);
    if (state.loadEarlierEl) state.loadEarlierEl.remove();
    state.loadEarlierEl = wrap;
    state.loadEarlierSig = sig;
    msgContainer.insertBefore(wrap, msgContainer.firstElementChild);
  }

  function scrollToBottomNow(repin = false) {
    msgContainer.scrollTop = msgContainer.scrollHeight;
    updateScrollBtn();
    if (repin) {
      state.pinBottomUntil = Date.now() + 2000;
      if (state.pinBottomTimer) clearTimeout(state.pinBottomTimer);
      requestAnimationFrame(() => {
        if (Date.now() < state.pinBottomUntil) {
          msgContainer.scrollTop = msgContainer.scrollHeight;
          updateScrollBtn();
        }
      });
      state.pinBottomTimer = setTimeout(() => {
        state.pinBottomTimer = null;
        if (Date.now() < state.pinBottomUntil) {
          msgContainer.scrollTop = msgContainer.scrollHeight;
          updateScrollBtn();
        }
      }, 150);
    }
  }

  // --- 增量渲染对话流（对标官方 Web 端交替流 + 零闪屏局部 Diff + 按需首屏分片） ---
  function renderMessages(payload, opts = {}) {
    if (state.renderRafId) {
      cancelAnimationFrame(state.renderRafId);
      state.renderRafId = 0;
      state.pendingRenderPayload = null;
      state.pendingRenderOpts = null;
    }
    const preserveScroll = Boolean(opts && opts.preserveScroll);
    const prevScrollH = msgContainer.scrollHeight;
    const prevScrollTop = msgContainer.scrollTop;
    state.lastPayload = payload;
    if (payload && payload.id) cacheConvPayload(payload.id, payload);
    const nearBottom = !preserveScroll && (msgContainer.scrollHeight - msgContainer.scrollTop - msgContainer.clientHeight < 140);

    const prevRunState = state.activeRunState;
    const isRunning = payload.run_state === "RUN_STATE_RUNNING";
    state.activeRunState = payload.run_state || "RUN_STATE_IDLE";

    $("active-title").textContent = payload.title || state.activeId.slice(0, 8);
    $("active-run-dot").classList.toggle("hidden", !isRunning);
    updateTopbarRenameBtn();
    if (isRunning) {
      const focusTxt = payload.live_focus ? ` · ${payload.live_focus}` : " · 运行中";
      $("active-meta").textContent = `${state.activeId.slice(0, 8)}${focusTxt}`;
    } else {
      $("active-meta").textContent = `${state.activeId.slice(0, 8)} · ${payload.total_messages || 0} 条记录`;
    }

    state.activeModelId = payload.current_model || "";
    state.activeModelLabel = payload.current_model_label || payload.current_model || "";
    updateModelButton(isRunning);
    updateContextPill(payload.context_usage);
    syncSendReady();

    // 若刚从运行中切换为空闲，顺带刷新侧边栏与产物清单
    if (prevRunState === "RUN_STATE_RUNNING" && !isRunning) {
      loadConversations(true);
      loadArtifacts(state.activeId);
    }

    const msgs = [...(payload.messages || [])];
    let hasOptimistic = false;
    for (const om of state.optimisticMsgs) {
      if (om.convId === state.activeId && Date.now() - om.ts < 25000) {
        const alreadyIn = msgs.some(
          (m) => m.role === "user" && stripSystemTail(m.content) === stripSystemTail(om.content)
        );
        if (!alreadyIn) {
          hasOptimistic = true;
          msgs.push({ id: om.id, role: "user", content: om.content, source: "sending", created_at: new Date(om.ts).toISOString() });
        }
      }
    }
    if (hasOptimistic) {
      msgs.push({
        id: "opt-live-wait",
        role: "assistant",
        content: "",
        intermediate: true,
        pending: true,
        live_phase: "thinking",
        trace: [],
        trace_title: "正在思考",
        started_at: new Date(state.lastSentAt || Date.now()).toISOString(),
      });
    }

    const switchingConv = state.renderedConvId !== state.activeId;
    if (switchingConv) {
      clearMessageStage();
      state.renderedConvId = state.activeId;
    }

    if (!msgs.length) {
      clearMessageStage();
      msgContainer.innerHTML = '<div class="empty-hint">该会话暂无消息记录，在下方输入即可直接发送到桌面端。</div>';
      return;
    }

    // 静默吸收兼容旧格式 role="error" 与 warning，消除主对话刺眼红框
    const normalizedMsgs = [];
    let pendingErrTraces = [];
    for (const rawM of msgs) {
      if (rawM.role === "error") {
        if (rawM.content) {
          pendingErrTraces.push({ kind: "retry", label: "网络重试记录", detail: String(rawM.content).slice(0, 300) });
        }
        continue;
      }
      if (rawM.role === "assistant") {
        const mergedTrace = [...pendingErrTraces, ...(rawM.trace || [])];
        if (rawM.warning) {
          mergedTrace.push({ kind: "retry", label: "执行提示", detail: String(rawM.warning).slice(0, 240) });
        }
        pendingErrTraces = [];
        normalizedMsgs.push({ ...rawM, trace: mergedTrace, warning: "" });
      } else {
        pendingErrTraces = [];
        normalizedMsgs.push(rawM);
      }
    }
    if (pendingErrTraces.length) {
      normalizedMsgs.push({ id: "err-tail", role: "assistant", content: "", intermediate: true, trace: pendingErrTraces });
    }

    // 如果之前显示的是空态提示或骨架屏，先清掉
    if (!state.renderedItems.length && msgContainer.querySelector(".empty-hint, .conv-skeleton")) {
      msgContainer.innerHTML = "";
    }

    const isIncremental = !switchingConv && state.renderedItems.length > 0;
    const totalNorm = normalizedMsgs.length;
    const nextSigs = normalizedMsgs.map((m, idx) => msgSignature(m, isRunning, idx === totalNorm - 1));

    // 满 tail 窗口左移优化：若仅滑出顶部 1–12 条早年消息，只摘除顶部旧 DOM，完整复用其余 39–239 个已渲染节点
    if (
      state.renderedItems.length > 1 &&
      totalNorm > 0 &&
      state.renderedItems[0].id !== normalizedMsgs[0].id
    ) {
      let dropTop = 0;
      const maxTopShift = Math.min(12, state.renderedItems.length - 1);
      for (let sh = 1; sh <= maxTopShift; sh++) {
        if (state.renderedItems[sh].id === normalizedMsgs[0].id && state.renderedItems[sh].sig === nextSigs[0]) {
          dropTop = sh;
          break;
        }
      }
      for (let k = 0; k < dropTop; k++) {
        const shifted = state.renderedItems.shift();
        if (shifted) {
          if (shifted.el) shifted.el.remove();
          rawMsgMap.delete(shifted.id);
          const prefix = `${shifted.id}:`;
          for (const ck of Array.from(codeBlockMap.keys())) {
            if (ck.startsWith(prefix)) codeBlockMap.delete(ck);
          }
        }
      }
    }

    // 计算稳定公共前缀：完全未变化的历史消息节点原封不动保留，0 闪屏不打断选中
    let commonLen = 0;
    const minLen = Math.min(state.renderedItems.length, totalNorm);
    while (
      commonLen < minLen &&
      state.renderedItems[commonLen].id === normalizedMsgs[commonLen].id &&
      state.renderedItems[commonLen].sig === nextSigs[commonLen]
    ) {
      commonLen++;
    }

    // 移除尾部变更/多余的旧节点并回收其复制缓存，避免长会话内存累积
    while (state.renderedItems.length > commonLen) {
      const popped = state.renderedItems.pop();
      if (popped) {
        if (popped.el) popped.el.remove();
        rawMsgMap.delete(popped.id);
        const prefix = `${popped.id}:`;
        for (const k of Array.from(codeBlockMap.keys())) {
          if (k.startsWith(prefix)) codeBlockMap.delete(k);
        }
      }
    }

    // 追加新的或变更的节点
    const frag = document.createDocumentFragment();
    for (let i = commonLen; i < totalNorm; i++) {
      const m = normalizedMsgs[i];
      const el = buildMessageElement(
        m,
        isRunning || m.id === "opt-live-wait",
        isIncremental && !preserveScroll,
        i === totalNorm - 1
      );
      state.renderedItems.push({ id: m.id, sig: nextSigs[i], el });
      frag.appendChild(el);
    }
    if (frag.childNodes.length) {
      const anchor =
        (state.waitingHintEl && state.waitingHintEl.parentNode === msgContainer && state.waitingHintEl) ||
        (state.stepsCardEl && state.stepsCardEl.parentNode === msgContainer && state.stepsCardEl) ||
        null;
      if (anchor) msgContainer.insertBefore(frag, anchor);
      else msgContainer.appendChild(frag);
    }

    // 同步顶部「查看更早消息」按钮、后台异步等待提示与步骤清单
    syncLoadEarlierBar(Boolean(payload.has_more), Number(payload.remaining_count || 0));
    syncWaitingHint(payload.waiting_hint || "");
    syncStepsCard(payload.active_steps || [], isRunning);

    if (preserveScroll) {
      const deltaH = msgContainer.scrollHeight - prevScrollH;
      if (deltaH > 0) msgContainer.scrollTop = prevScrollTop + deltaH;
      updateScrollBtn();
    } else if (nearBottom || switchingConv) {
      scrollToBottomNow(switchingConv);
    } else {
      updateScrollBtn();
    }
  }

  function closeConversationStream() {
    if (state.sseRetryTimer) {
      clearTimeout(state.sseRetryTimer);
      state.sseRetryTimer = null;
    }
    if (state.sse) {
      try { state.sse.close(); } catch {}
      state.sse = null;
    }
    state.sseConnected = false;
    updateStatusPill();
  }

  function scheduleRenderMessages(payload, opts = {}) {
    state.pendingRenderPayload = payload;
    state.pendingRenderOpts = opts;
    if (state.renderRafId) return;
    state.renderRafId = requestAnimationFrame(() => {
      state.renderRafId = 0;
      const p = state.pendingRenderPayload;
      const o = state.pendingRenderOpts || {};
      state.pendingRenderPayload = null;
      state.pendingRenderOpts = null;
      if (p && p.id === state.activeId) {
        renderMessages(p, o);
      }
    });
  }

  function connectConversationStream(convId) {
    closeConversationStream();
    if (!state.authenticated || !state.sseSupported || !convId || document.hidden || typeof EventSource === "undefined") return;
    const targetId = convId;
    const reqSeq = state.convReqSeq;
    const params = new URLSearchParams();
    if (state.activeVersion) params.set("version", state.activeVersion);
    params.set("tail", String(getConvTail(targetId)));
    const es = new EventSource(`/api/conversations/${encodeURIComponent(targetId)}/stream?${params.toString()}`);
    state.sse = es;

    es.onopen = () => {
      if (state.sse !== es || state.convReqSeq !== reqSeq) return;
      state.sseConnected = true;
      state.sseRetries = 0;
      updateStatusPill();
    };

    es.addEventListener("update", (ev) => {
      if (state.sse !== es || state.activeId !== targetId || state.convReqSeq !== reqSeq) return;
      try {
        const data = JSON.parse(ev.data);
        if (!data || data.id !== state.activeId) return;
        if (data.version) state.activeVersion = data.version;
        scheduleRenderMessages(data);
      } catch {}
    });

    es.addEventListener("patch", (ev) => {
      if (state.sse !== es || state.activeId !== targetId || state.convReqSeq !== reqSeq) return;
      try {
        const patch = JSON.parse(ev.data);
        if (!patch || patch.id !== state.activeId) return;
        const basePayload = state.pendingRenderPayload && state.pendingRenderPayload.id === targetId
          ? state.pendingRenderPayload
          : state.lastPayload;
        const baseVer = basePayload ? String(basePayload.version || "") : "";
        const baseMsgs = basePayload && Array.isArray(basePayload.messages) ? basePayload.messages : null;
        const dropPrefix = Number(patch.drop_prefix || 0);
        const keepPrefix = Number(patch.keep_prefix);
        const verMatched = !patch.base_version || patch.base_version === baseVer || patch.base_version === state.activeVersion;
        if (
          !basePayload || !baseMsgs || !verMatched
          || !Number.isInteger(dropPrefix) || dropPrefix < 0
          || !Number.isInteger(keepPrefix) || keepPrefix < 0
          || (dropPrefix + keepPrefix) > baseMsgs.length
        ) {
          loadActiveConversation(true);
          return;
        }
        const merged = {
          ...basePayload,
          title: patch.title !== undefined ? patch.title : basePayload.title,
          run_state: patch.run_state !== undefined ? patch.run_state : basePayload.run_state,
          current_model: patch.current_model !== undefined ? patch.current_model : basePayload.current_model,
          current_model_label: patch.current_model_label !== undefined ? patch.current_model_label : basePayload.current_model_label,
          active_steps: patch.active_steps !== undefined ? patch.active_steps : basePayload.active_steps,
          live_focus: patch.live_focus !== undefined ? patch.live_focus : basePayload.live_focus,
          waiting_hint: patch.waiting_hint !== undefined ? patch.waiting_hint : basePayload.waiting_hint,
          total_messages: patch.total_messages !== undefined ? patch.total_messages : basePayload.total_messages,
          has_more: patch.has_more !== undefined ? patch.has_more : basePayload.has_more,
          remaining_count: patch.remaining_count !== undefined ? patch.remaining_count : basePayload.remaining_count,
          tail: patch.tail !== undefined ? patch.tail : basePayload.tail,
          context_usage: patch.context_usage !== undefined ? patch.context_usage : basePayload.context_usage,
          version: patch.version || basePayload.version,
          messages: baseMsgs.slice(dropPrefix, dropPrefix + keepPrefix).concat(Array.isArray(patch.replace_tail) ? patch.replace_tail : []),
        };
        if (merged.version) state.activeVersion = merged.version;
        scheduleRenderMessages(merged);
      } catch {
        loadActiveConversation(true);
      }
    });

    es.onerror = () => {
      if (state.sse !== es) return;
      try { es.close(); } catch {}
      state.sse = null;
      state.sseConnected = false;
      updateStatusPill();
      if (!state.authenticated || !state.sseSupported) return;
      const baseDelay = Math.min(15000, 1800 * Math.pow(1.6, Math.min(state.sseRetries, 5)));
      const jitter = Math.floor(Math.random() * 600);
      state.sseRetries += 1;
      state.sseRetryTimer = setTimeout(() => {
        if (!document.hidden && state.authenticated && state.activeId === targetId && state.convReqSeq === reqSeq) {
          connectConversationStream(targetId);
        }
      }, baseDelay + jitter);
    };
  }

  async function loadActiveConversation(force = false, opts = {}) {
    if (!state.authenticated || !state.activeId) return;
    const targetId = state.activeId;
    const reqSeq = state.convReqSeq;
    const reqVer = force ? "" : (state.activeVersion || "");
    const tailN = getConvTail(targetId);
    $("prompt-input").disabled = false;
    $("send-btn").disabled = state.sending;

    // 强制切换或加载时中断旧的在途会话请求，防止浏览器连接池排队阻塞
    let signal;
    if (force && typeof AbortController !== "undefined") {
      if (state.convAbortCtrl) {
        try { state.convAbortCtrl.abort(); } catch {}
      }
      state.convAbortCtrl = new AbortController();
      signal = state.convAbortCtrl.signal;
    }

    try {
      const params = new URLSearchParams();
      params.set("tail", String(tailN));
      if (reqVer) params.set("version", reqVer);
      const data = await api(`/api/conversations/${encodeURIComponent(targetId)}?${params.toString()}`, signal ? { signal } : {});
      if (state.activeId !== targetId || state.convReqSeq !== reqSeq) return;
      if (data.unchanged) return;
      if (!force && reqVer && state.activeVersion && state.activeVersion !== reqVer) return;
      renderMessages(data, { preserveScroll: Boolean(opts && opts.preserveScroll) });
      state.activeVersion = data.version || "";
      if (force && !(opts && opts.preserveScroll)) {
        scrollToBottomNow(true);
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (force && state.activeId === targetId && state.convReqSeq === reqSeq && !state.renderedItems.length) {
        clearMessageStage();
        msgContainer.innerHTML = `<div class="empty-hint">加载失败：${escHtml(err.message)}</div>`;
      }
    }
  }

  let currentArtifacts = [];
  let currentArtifactsFullConv = "";
  async function loadArtifacts(convId, needContent = false) {
    const btn = $("artifacts-btn");
    if (!btn) return;
    const reqSeq = state.convReqSeq;
    try {
      const qs = needContent ? "" : "?meta_only=1";
      const res = await fetch(`/api/conversations/${encodeURIComponent(convId)}/artifacts${qs}`, { credentials: "same-origin" });
      if (state.activeId !== convId || state.convReqSeq !== reqSeq) return;
      if (!res.ok) { btn.classList.add("hidden"); return; }
      const data = await res.json();
      if (state.activeId !== convId || state.convReqSeq !== reqSeq) return;
      currentArtifacts = data.artifacts || [];
      if (needContent) currentArtifactsFullConv = convId;
      else if (currentArtifactsFullConv === convId && !currentArtifacts.length) currentArtifactsFullConv = "";
      $("artifacts-count").textContent = String(currentArtifacts.length);
      btn.classList.toggle("hidden", currentArtifacts.length === 0);
    } catch {
      if (state.activeId === convId && state.convReqSeq === reqSeq) {
        btn.classList.add("hidden");
      }
    }
  }

  let currentArtifactIdx = 0;

  function renderArtifactView(idx) {
    currentArtifactIdx = idx;
    const tabs = $("artifacts-tabs");
    const body = $("artifacts-body");
    tabs.innerHTML = currentArtifacts
      .map((a, i) => `<button type="button" class="art-tab ${i === idx ? "active" : ""}" data-idx="${i}">${escHtml(a.name)}</button>`)
      .join("");
    tabs.querySelectorAll(".art-tab").forEach((b) => {
      b.addEventListener("click", () => renderArtifactView(Number(b.dataset.idx)));
    });
    const art = currentArtifacts[idx];
    if (!art) {
      body.innerHTML = '<div class="empty-hint">暂无产物</div>';
      return;
    }
    const rendered = renderMarkdown(art.content || "");
    body.innerHTML = rendered.html;
    body.scrollTop = 0;

    // 绑定产物正文内的代码块复制、文件芯片复制与会话跳转
    body.querySelectorAll(".copy-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const blk = rendered.codeBlocks[Number(btn.dataset.copyIdx)];
        try {
          await navigator.clipboard.writeText(blk ? blk.code : "");
          btn.textContent = "✓ 已复制";
          showToast("代码已复制到剪贴板");
          setTimeout(() => (btn.textContent = "复制代码"), 1600);
        } catch {
          showToast("复制失败");
        }
      });
    });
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
          $("artifacts-modal").classList.add("hidden");
          selectConversation(cid);
          showToast(`已切换到会话 ${cid.slice(0, 8)}`);
        }
      });
    });
  }

  if ($("download-artifact-btn")) {
    $("download-artifact-btn").addEventListener("click", () => {
      const art = currentArtifacts[currentArtifactIdx];
      if (!art) return;
      const blob = new Blob([art.content || ""], { type: "text/markdown;charset=utf-8" });
      triggerBlobDownload(blob, art.name || "artifact.md");
      showToast(`已开始下载：${art.name || "artifact.md"}`, 2200, { type: "success" });
    });
  }

  if ($("copy-artifact-btn")) {
    $("copy-artifact-btn").addEventListener("click", async () => {
      const art = currentArtifacts[currentArtifactIdx];
      if (!art) return;
      try {
        await navigator.clipboard.writeText(art.content || "");
        showToast(`已复制 ${art.name}`);
      } catch {
        showToast("复制失败");
      }
    });
  }

  if ($("artifacts-btn")) {
    $("artifacts-btn").addEventListener("click", async () => {
      if (!currentArtifacts.length || !state.activeId) return;
      const cid = state.activeId;
      $("artifacts-modal").classList.remove("hidden");
      if (currentArtifactsFullConv !== cid || typeof currentArtifacts[0].content !== "string") {
        $("artifacts-body").innerHTML = '<div class="empty-hint">正在加载产物内容...</div>';
        await loadArtifacts(cid, true);
        if (state.activeId !== cid) return;
      }
      renderArtifactView(0);
    });
  }
  if ($("close-artifacts-btn")) {
    $("close-artifacts-btn").addEventListener("click", () => $("artifacts-modal").classList.add("hidden"));
  }
  if ($("artifacts-modal")) {
    $("artifacts-modal").addEventListener("click", (e) => {
      if (e.target === $("artifacts-modal")) $("artifacts-modal").classList.add("hidden");
    });
  }

  function getConvDraft(convId) {
    if (!convId) return { text: "", attachments: [] };
    let d = state.draftsByConv.get(convId);
    if (!d) {
      d = { text: "", attachments: [] };
      state.draftsByConv.set(convId, d);
    }
    return d;
  }

  function selectConversation(convId) {
    if (!convId) return;
    // 保存当前会话的输入与附件草稿，防止跨会话串用附件路径
    if (state.activeId) {
      const prevDraft = getConvDraft(state.activeId);
      prevDraft.text = $("prompt-input").value;
      prevDraft.attachments = state.attachments;
    }
    closeConversationStream();
    if (state.convAbortCtrl) {
      try { state.convAbortCtrl.abort(); } catch {}
      state.convAbortCtrl = null;
    }
    state.convReqSeq += 1;
    const reqSeq = state.convReqSeq;
    state.activeId = convId;
    state.activeVersion = "";
    state.activeRunState = "RUN_STATE_IDLE";
    state.openTraceIds.clear();
    state.openFilesChangedIds.clear();
    filesChangedPathsMap.clear();
    state.stepsCardOpen = false;
    currentArtifactsFullConv = "";
    localStorage.setItem("agy_last_conv", convId);

    // 恢复目标会话专属草稿
    const nextDraft = getConvDraft(convId);
    $("prompt-input").value = nextDraft.text || "";
    $("prompt-input").style.height = "auto";
    state.attachments = nextDraft.attachments || [];
    renderAttachments();

    $("prompt-input").disabled = false;
    $("send-btn").disabled = state.sending;
    updateTopbarRenameBtn();
    renderConvList();

    // 若命中前端内存缓存：0ms 瞬间上屏，后台静默带版本号检查增量更新；未命中则立刻切标题+骨架屏零白屏等待
    const cachedPayload = state.convCache.get(convId);
    if (cachedPayload) {
      state.activeVersion = cachedPayload.version || "";
      renderMessages(cachedPayload);
      scrollToBottomNow(true);
      loadActiveConversation(false).then(() => {
        if (state.activeId === convId && state.convReqSeq === reqSeq) {
          connectConversationStream(convId);
        }
      });
    } else {
      const known = state.conversations.find((c) => c.id === convId);
      if (known) {
        $("active-title").textContent = known.title || convId.slice(0, 8);
        $("active-meta").textContent = `${convId.slice(0, 8)} · 加载中...`;
        $("active-run-dot").classList.toggle("hidden", known.run_state !== "RUN_STATE_RUNNING");
      }
      state.renderedConvId = "";
      showSwitchSkeleton();
      loadActiveConversation(true).then(() => {
        if (state.activeId === convId && state.convReqSeq === reqSeq) {
          connectConversationStream(convId);
        }
      });
    }
    loadArtifacts(convId, false);
    const curC = state.conversations.find((c) => c.id === convId);
    loadSlashCommands(curC ? (curC.project_id || "") : "");
  }

  // --- 模型加载与官方家族+档位胶囊选择器 ---
  function canonicalModelId(id) {
    return String(id || "").trim().toLowerCase().replace(/-tiered-/g, "-");
  }

  function parseModelFamilyTier(m) {
    const raw = String(m.label || m.id || "").trim();
    if (m.family) {
      let t = String(m.tier || "").trim();
      if (/^xhigh$/i.test(t)) t = "Extra High";
      return { family: String(m.family).trim(), tier: t, group: m.group || "main" };
    }
    const match = raw.match(/^(.*?)\s*\(([^)]+)\)\s*$/);
    if (match) {
      let t = match[2].trim();
      if (/^xhigh$/i.test(t)) t = "Extra High";
      const fam = match[1].trim();
      return { family: fam, tier: t, group: /orchestrator/i.test(fam) ? "orchestrator" : "main" };
    }
    return { family: raw, tier: "", group: "main" };
  }

  function groupModelsByFamily(models) {
    const groups = [];
    const byKey = new Map();
    (models || []).forEach((m) => {
      if (!m || !m.id || m.id === "default") return;
      const info = parseModelFamilyTier(m);
      const key = `${info.group}::${info.family}`;
      let g = byKey.get(key);
      if (!g) {
        g = { family: info.family, group: info.group, items: [] };
        byKey.set(key, g);
        groups.push(g);
      }
      g.items.push({ ...m, family: info.family, tier: info.tier || m.label });
    });
    return groups;
  }

  function renderModelLabelHtml(fullLabel) {
    const raw = String(fullLabel || "默认模型").trim();
    const m = raw.match(/^(.*?)\s*\(([^)]+)\)\s*$/);
    if (!m) return `<span class="m-main">${escHtml(raw)}</span>`;
    const main = m[1].trim();
    let tier = m[2].trim();
    if (/^xhigh$/i.test(tier)) tier = "Extra High";
    return `<span class="m-main">${escHtml(main)}</span><span class="m-tier">${escHtml(tier)}</span>`;
  }

  function updateModelButton(isRunning = state.activeRunState === "RUN_STATE_RUNNING") {
    const dot = $("model-status-dot");
    const lbl = $("composer-model-label");
    if (dot) dot.className = "model-dot " + (isRunning ? "running" : "idle");
    if (lbl) {
      if (state.activeModelLabel) {
        lbl.innerHTML = renderModelLabelHtml(state.activeModelLabel);
      } else {
        const pref = state.models.find((m) => m.id === state.preferredNewModel);
        lbl.innerHTML = renderModelLabelHtml(pref ? pref.label : "默认模型");
      }
    }
  }

  let modelsRetryTimer = null;
  async function loadModels(retryCount = 0) {
    let isLoading = false;
    try {
      const data = await api("/api/models");
      state.models = data.models || [];
      isLoading = Boolean(data.loading);
    } catch {
      if (!state.models.length) {
        state.models = [
          { id: "pro", label: "Pro", family: "默认档位", tier: "Pro", group: "main" },
          { id: "flash", label: "Flash", family: "默认档位", tier: "Flash", group: "main" },
        ];
      }
    }
    const sel = $("new-model");
    if (sel) {
      const groups = groupModelsByFamily(state.models);
      const optGroupsHtml = groups.map((g) => {
        const opts = g.items
          .map((m) => `<option value="${escHtml(m.id)}">${escHtml(m.label)}</option>`)
          .join("");
        return `<optgroup label="${escHtml(g.family)}">${opts}</optgroup>`;
      }).join("");
      sel.innerHTML = `<option value="default">跟随默认模型（服务端默认）</option>${optGroupsHtml}`;
      syncNewModelSelect();
    }
    updateModelButton();
    renderModelMenu();

    // 若服务端刚重启仍在后台同步 agy models，2.5s 后静默拉取真实完整列表
    if (modelsRetryTimer) { clearTimeout(modelsRetryTimer); modelsRetryTimer = null; }
    if (isLoading && retryCount < 4) {
      modelsRetryTimer = setTimeout(() => loadModels(retryCount + 1), 2500);
    }
  }

  function syncNewModelSelect(preferredId) {
    const sel = $("new-model");
    if (!sel) return;
    const want = String(preferredId !== undefined ? preferredId : (state.preferredNewModel || "default")).trim() || "default";
    if (want === "default") {
      sel.value = "default";
      return;
    }
    const wantCanon = canonicalModelId(want);
    const matched = state.models.find((m) => m.id === want || canonicalModelId(m.id) === wantCanon);
    sel.value = matched ? matched.id : "default";
  }

  function renderModelMenu() {
    const list = $("model-list");
    if (!list) return;
    const activeCanon = canonicalModelId(state.activeModelId);
    const prefCanon = canonicalModelId(state.preferredNewModel);
    const groups = groupModelsByFamily(state.models);
    if (!groups.length) {
      list.innerHTML = '<div class="empty-hint" style="padding:14px 8px;">正在加载本机模型...</div>';
      return;
    }

    let renderedOrchDivider = false;
    const htmlParts = [];
    groups.forEach((g) => {
      if (g.group === "orchestrator" && !renderedOrchDivider) {
        renderedOrchDivider = true;
        htmlParts.push('<div class="model-sec-divider">编排模型</div>');
      }
      const hasCurrent = Boolean(activeCanon && g.items.some((m) => canonicalModelId(m.id) === activeCanon));
      const pills = g.items.map((m) => {
        const cId = canonicalModelId(m.id);
        const isCurrent = Boolean(activeCanon && cId === activeCanon);
        const isPref = Boolean(prefCanon && cId === prefCanon);
        const cls = isCurrent ? " active" : (isPref ? " pref" : "");
        return `<button type="button" class="model-tier-pill${cls}" data-model-id="${escHtml(m.id)}" title="${escHtml(m.label)}">${escHtml(m.tier || m.label)}</button>`;
      }).join("");
      htmlParts.push(
        `<div class="model-group-card${hasCurrent ? " is-current" : ""}">` +
        `<div class="model-group-head"><span class="model-group-name">${escHtml(g.family)}</span>${hasCurrent ? '<span class="model-group-badge">当前</span>' : ""}</div>` +
        `<div class="model-tier-row">${pills}</div>` +
        `</div>`
      );
    });
    list.innerHTML = htmlParts.join("");

    list.querySelectorAll(".model-tier-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const chosen = btn.dataset.modelId;
        state.preferredNewModel = chosen;
        localStorage.setItem("agy_pref_model", chosen);
        syncNewModelSelect(chosen);
        $("model-menu").classList.add("hidden");
        const mObj = state.models.find((x) => x.id === chosen);
        const label = mObj ? mObj.label : chosen;

        if (state.activeId && canonicalModelId(chosen) !== canonicalModelId(state.activeModelId)) {
          const draft = $("prompt-input").value.trim();
          if (draft && !$("new-prompt").value.trim()) $("new-prompt").value = draft;
          const activeConv = state.conversations.find((c) => c.id === state.activeId);
          const activeProjId = activeConv && activeConv.project_id ? String(activeConv.project_id) : "";
          showToast(`已选 ${label}（暂不支持中途切换，已打开新建会话）`, 2600, { type: "info" });
          openModal(activeProjId);
        } else {
          showToast(`已设为新建会话默认模型：${label}`, 2200, { type: "success" });
        }
        updateModelButton();
        renderModelMenu();
      });
    });
  }

  // --- 附件管理（上传本机/手机文件 + 浏览电脑本地文件） ---
  function syncSendReady() {
    const btn = $("send-btn");
    const inp = $("prompt-input");
    if (!btn || !inp) return;
    const has = Boolean(inp.value.trim() || state.attachments.length);
    const showRunning = state.activeRunState === "RUN_STATE_RUNNING" && !has && !state.sending;
    btn.classList.toggle("ready", has);
    btn.classList.toggle("running-stop", showRunning);
    const nextMode = showRunning ? "running" : "send";
    if (btn.dataset.btnMode !== nextMode) {
      btn.dataset.btnMode = nextMode;
      btn.innerHTML = showRunning ? RUNNING_STOP_SVG : SEND_ARROW_SVG;
      btn.title = showRunning ? "桌面端正在执行中（可直接输入随时插话）" : "发送消息";
      btn.setAttribute("aria-label", showRunning ? "正在执行中" : "发送");
    }
  }

  const ATT_CHECK_SVG = '<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>';

  function renderAttachments() {
    const bar = $("attachments-bar");
    syncSendReady();
    if (!bar) return;
    if (!state.attachments.length) {
      bar.classList.add("hidden");
      bar.innerHTML = "";
      return;
    }
    bar.classList.remove("hidden");
    bar.innerHTML = state.attachments
      .map((a, idx) => {
        const dispName = cleanUploadName(a.name || "");
        const pct = Math.max(0, Math.min(100, Number(a.progress || 0)));
        if (a.isImage && (a.previewUrl || a.serverPreviewUrl)) {
          const imgSrc = a.previewUrl || a.serverPreviewUrl;
          const overlayHtml = a.uploading
            ? (
              `<span class="att-img-overlay">` +
              `<span class="spinner"></span>` +
              `<span class="att-img-status">${escHtml(a.statusText || "上传中")}</span>` +
              `</span>` +
              `<span class="att-progress-track"><span class="att-progress-bar" style="width:${pct}%"></span></span>`
            )
            : `<span class="att-done-badge" title="上传完成">${ATT_CHECK_SVG}</span>`;
          return (
            `<div class="att-img-card${a.uploading ? " uploading" : " ready"}" data-att-preview="${idx}" title="${escHtml(dispName)}${a.size ? ` (${fmtBytes(a.size)})` : ""} · 点击预览">` +
            `<img class="att-img-preview" src="${escHtml(imgSrc)}" alt="${escHtml(dispName)}" loading="lazy" decoding="async" />` +
            `${overlayHtml}` +
            `<button type="button" class="att-img-del" data-att-idx="${idx}" aria-label="移除" title="移除">✕</button>` +
            `</div>`
          );
        }
        const icon = `<span>${a.kind === "dir" ? "📁" : (a.isImage ? "🖼️" : "📄")}</span>`;
        const statusHtml = a.uploading
          ? `<span class="spinner"></span><span class="att-status">${escHtml(a.statusText || "上传中")}</span>`
          : (a.size ? `<span class="att-size">${escHtml(fmtBytes(a.size))}</span>` : "");
        const progHtml = a.uploading && pct > 0
          ? `<span class="att-chip-prog" style="width:${pct}%"></span>`
          : "";
        return (
          `<span class="att-chip${a.uploading ? " uploading" : ""}" title="${escHtml(a.path || dispName)}">${progHtml}${icon}` +
          `<span class="att-name">${escHtml(dispName)}</span>${statusHtml}` +
          `<button type="button" class="att-del" data-att-idx="${idx}" aria-label="移除">✕</button></span>`
        );
      })
      .join("");

    bar.querySelectorAll(".att-img-card[data-att-preview]").forEach((card) => {
      card.addEventListener("click", (e) => {
        if (e.target.closest(".att-img-del")) return;
        const a = state.attachments[Number(card.dataset.attPreview)];
        if (!a) return;
        const src = a.previewUrl || a.serverPreviewUrl;
        if (src) openImageLightbox(src, cleanUploadName(a.name));
      });
    });

    bar.querySelectorAll(".att-del, .att-img-del").forEach((b) => {
      b.addEventListener("click", (e) => {
        e.stopPropagation();
        const idx = Number(b.dataset.attIdx);
        const [removed] = state.attachments.splice(idx, 1);
        if (removed) {
          removed.cancelled = true;
          if (typeof removed.abortFn === "function") {
            try { removed.abortFn(); } catch {}
          }
          revokeBlobUrl(removed.previewUrl);
        }
        renderAttachments();
      });
    });
  }

  function canvasToBlob(canvas, mime, quality) {
    return new Promise((resolve) => {
      try {
        canvas.toBlob((blob) => resolve(blob || null), mime, quality);
      } catch {
        resolve(null);
      }
    });
  }

  function decodeImageSource(file) {
    if (typeof createImageBitmap === "function") {
      return createImageBitmap(file).then((bmp) => ({
        src: bmp,
        width: bmp.width,
        height: bmp.height,
        cleanup: () => { try { bmp.close(); } catch {} },
      }));
    }
    return new Promise((resolve, reject) => {
      const url = URL.createObjectURL(file);
      const img = new Image();
      img.onload = () => {
        resolve({
          src: img,
          width: img.naturalWidth || img.width,
          height: img.naturalHeight || img.height,
          cleanup: () => URL.revokeObjectURL(url),
        });
      };
      img.onerror = () => {
        URL.revokeObjectURL(url);
        reject(new Error("图片解码失败"));
      };
      img.src = url;
    });
  }

  // 前端智能极速压缩：将手机 1~8MB Retina 截屏/照片等比压缩至 <=1440px 高清 JPEG/WebP（通常缩小 6~10 倍）
  async function compressImageForUpload(file) {
    const isCompressible =
      /^image\/(png|jpe?g|webp|bmp|heic|heif)$/i.test(file.type || "") ||
      /\.(png|jpe?g|webp|bmp|heic|heif)$/i.test(file.name || "");
    if (!isCompressible) {
      return { blob: file, filename: file.name, compressed: false };
    }
    // 已经很小（< 220 KB）直接跳过重编码，毫秒直传
    if (file.size < 220 * 1024) {
      return { blob: file, filename: file.name, compressed: false };
    }
    let decoded = null;
    try {
      decoded = await decodeImageSource(file);
      const maxEdge = 1440;
      const scale = Math.min(1, maxEdge / Math.max(decoded.width || 1, decoded.height || 1));
      const dstW = Math.max(1, Math.round(decoded.width * scale));
      const dstH = Math.max(1, Math.round(decoded.height * scale));
      if (scale === 1 && file.size < 320 * 1024) {
        return { blob: file, filename: file.name, compressed: false };
      }
      const canvas = document.createElement("canvas");
      canvas.width = dstW;
      canvas.height = dstH;
      const ctx = canvas.getContext("2d", { alpha: false });
      if (!ctx) return { blob: file, filename: file.name, compressed: false };
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, dstW, dstH);
      ctx.imageSmoothingEnabled = true;
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(decoded.src, 0, 0, dstW, dstH);

      // 同时尝试 JPEG 0.84 与 WebP 0.82，严格挑选真实目标格式且体积更小的产物（规避部分 Safari 静默回退 PNG）
      const [jpgBlob, webpBlob] = await Promise.all([
        canvasToBlob(canvas, "image/jpeg", 0.84),
        canvasToBlob(canvas, "image/webp", 0.82),
      ]);
      let best = null;
      let ext = "";
      if (webpBlob && webpBlob.type === "image/webp") {
        best = webpBlob;
        ext = ".webp";
      }
      if (jpgBlob && jpgBlob.type === "image/jpeg" && (!best || jpgBlob.size < best.size * 1.05)) {
        best = jpgBlob;
        ext = ".jpg";
      }
      if (!best || best.size >= file.size * 0.92) {
        return { blob: file, filename: file.name, compressed: false };
      }
      const base = (file.name || "image").replace(/\.[^.]+$/, "");
      return { blob: best, filename: `${base}${ext}`, compressed: true };
    } catch {
      return { blob: file, filename: file.name, compressed: false };
    } finally {
      if (decoded && decoded.cleanup) decoded.cleanup();
    }
  }

  // 前端大文本原生 Gzip 极速预压缩（如 8.8MB HTML/JSON/日志可压缩 85%~93%，显著缩短跨境隧道上传耗时）
  const TEXT_COMPRESS_EXT_RE = /\.(html?|css|m?js|cjs|tsx?|jsx|jsonc?|xml|svg|md|markdown|txt|csv|tsv|log|ya?ml|py|c|h|cpp|hpp|cc|go|rs|java|kt|sql|sh|bash|ps1|ini|toml|cfg|conf|diff|patch)$/i;
  const TEXT_COMPRESS_MIME_RE = /^(text\/|application\/(json|xml|javascript|x-javascript|xhtml\+xml|sql|yaml|x-yaml))/i;

  const MAX_UPLOAD_BYTES = 80 * 1024 * 1024;
  const CHUNKED_THRESHOLD_BYTES = 1536 * 1024; // >1.5MB 自动分片（512KB/片），彻底突破公网隧道超时限制

  async function compressTextForUpload(file) {
    if (typeof CompressionStream !== "function" || !file || typeof file.stream !== "function") {
      return { blob: file, filename: file.name, compressed: false, encoding: "" };
    }
    if (file.size < 64 * 1024 || file.size > MAX_UPLOAD_BYTES) {
      return { blob: file, filename: file.name, compressed: false, encoding: "" };
    }
    const isText = TEXT_COMPRESS_MIME_RE.test(file.type || "") || TEXT_COMPRESS_EXT_RE.test(file.name || "");
    if (!isText) {
      return { blob: file, filename: file.name, compressed: false, encoding: "" };
    }
    try {
      const gzStream = file.stream().pipeThrough(new CompressionStream("gzip"));
      const gzBlob = await new Response(gzStream).blob();
      if (gzBlob && gzBlob.size > 0 && gzBlob.size < file.size * 0.85) {
        return { blob: gzBlob, filename: file.name, compressed: true, encoding: "gzip" };
      }
    } catch {}
    return { blob: file, filename: file.name, compressed: false, encoding: "" };
  }

  function xhrUploadBlob(url, blob, headers, onProgress, bindAbort) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", url, true);
      xhr.withCredentials = true;
      xhr.timeout = 150000;
      Object.entries(headers || {}).forEach(([k, v]) => {
        if (v) xhr.setRequestHeader(k, v);
      });
      if (typeof bindAbort === "function") {
        bindAbort(() => {
          try { xhr.abort(); } catch {}
        });
      }
      if (xhr.upload && typeof onProgress === "function") {
        xhr.upload.onprogress = (ev) => {
          if (ev.lengthComputable && ev.total > 0) {
            onProgress(ev.loaded, ev.total);
          }
        };
      }
      xhr.onload = () => {
        let data = {};
        try { data = JSON.parse(xhr.responseText || "{}"); } catch {}
        resolve({ status: xhr.status, ok: xhr.status >= 200 && xhr.status < 300, data });
      };
      xhr.onerror = () => reject(new Error("网络连接中断，请重试"));
      xhr.ontimeout = () => reject(new Error("上传超时，请检查网络后重试"));
      xhr.onabort = () => {
        const err = new Error("已取消上传");
        err.aborted = true;
        reject(err);
      };
      xhr.send(blob);
    });
  }

  async function uploadBlobChunked(targetConvId, prepared, item) {
    const totalSize = prepared.blob.size;
    const initRes = await api(`/api/conversations/${encodeURIComponent(targetConvId)}/upload-init`, {
      method: "POST",
      body: JSON.stringify({
        filename: prepared.filename,
        size: totalSize,
        encoding: prepared.encoding || "",
      }),
    });
    const uploadId = initRes.upload_id;
    const chunkSize = Math.max(256 * 1024, Math.min(Number(initRes.chunk_size || 512 * 1024), 2 * 1024 * 1024));
    const totalChunks = Math.ceil(totalSize / chunkSize);
    let activeAbort = null;
    const notifyAbort = () => {
      if (activeAbort) {
        try { activeAbort(); } catch {}
      }
      const headers = { "Content-Type": "application/json" };
      if (state.csrfToken) headers["X-CSRF-Token"] = state.csrfToken;
      fetch(`/api/conversations/${encodeURIComponent(targetConvId)}/upload-abort`, {
        method: "POST",
        credentials: "same-origin",
        headers,
        body: JSON.stringify({ upload_id: uploadId }),
      }).catch(() => {});
    };
    item.abortFn = notifyAbort;

    let lastPctRender = 0;
    try {
      for (let idx = 0; idx < totalChunks; idx++) {
        if (item.cancelled) {
          const e = new Error("已取消上传");
          e.aborted = true;
          throw e;
        }
        const offset = idx * chunkSize;
        const slice = prepared.blob.slice(offset, Math.min(totalSize, offset + chunkSize));
        const chunkUrl = `/api/conversations/${encodeURIComponent(targetConvId)}/upload-chunk?upload_id=${encodeURIComponent(uploadId)}&offset=${offset}`;
        const headers = { "Content-Type": "application/octet-stream" };
        if (state.csrfToken) headers["X-CSRF-Token"] = state.csrfToken;

        let lastErr = null;
        for (let attempt = 1; attempt <= 3; attempt++) {
          if (item.cancelled) {
            const e = new Error("已取消上传");
            e.aborted = true;
            throw e;
          }
          try {
            const res = await xhrUploadBlob(
              chunkUrl,
              slice,
              headers,
              (loaded) => {
                const now = Date.now();
                const overall = Math.min(99, Math.round(((offset + loaded) * 100) / totalSize));
                if (now - lastPctRender < 120) return;
                lastPctRender = now;
                item.progress = overall;
                item.statusText = `${overall}%`;
                if (state.activeId === targetConvId) renderAttachments();
              },
              (fn) => { activeAbort = fn; }
            );
            activeAbort = null;
            if (res.status === 401) {
              resetAppOnLogout();
              throw new Error((res.data && res.data.error) || "请先登录");
            }
            if (!res.ok) {
              const msg = (res.data && res.data.error) || `HTTP ${res.status}`;
              if (res.status >= 400 && res.status < 500 && res.status !== 408 && res.status !== 429) {
                throw new Error(msg);
              }
              throw new Error(msg);
            }
            lastErr = null;
            break;
          } catch (err) {
            activeAbort = null;
            if (err.aborted || item.cancelled) throw err;
            lastErr = err;
            if (attempt < 3) {
              item.statusText = `重试中 (${idx + 1}/${totalChunks})`;
              if (state.activeId === targetConvId) renderAttachments();
              await new Promise((r) => setTimeout(r, attempt * 800));
            }
          }
        }
        if (lastErr) throw lastErr;
      }

      item.progress = 99;
      item.statusText = "保存中";
      if (state.activeId === targetConvId) renderAttachments();
      const fin = await api(`/api/conversations/${encodeURIComponent(targetConvId)}/upload-finish`, {
        method: "POST",
        body: JSON.stringify({ upload_id: uploadId }),
      });
      item.abortFn = null;
      return fin.file;
    } catch (err) {
      item.abortFn = null;
      notifyAbort();
      throw err;
    }
  }

  async function uploadSingleAttachment(file, targetConvId) {
    const isImg = /^image\//i.test(file.type || "") || /\.(png|jpe?g|webp|gif|bmp|heic|heif)$/i.test(file.name || "");
    const isLargeText = !isImg && file.size >= 64 * 1024 && (TEXT_COMPRESS_MIME_RE.test(file.type || "") || TEXT_COMPRESS_EXT_RE.test(file.name || ""));
    const localPreview = isImg ? URL.createObjectURL(file) : "";
    const targetDraft = getConvDraft(targetConvId);
    const targetList = targetConvId === state.activeId ? state.attachments : targetDraft.attachments;
    if (targetConvId === state.activeId) targetDraft.attachments = state.attachments;

    // 0ms 瞬间挂上缩略图占位与状态，严格绑定到目标会话草稿，切会话绝不串附件
    const item = {
      name: cleanUploadName(file.name),
      path: "",
      size: file.size || 0,
      isImage: isImg,
      previewUrl: localPreview,
      serverPreviewUrl: "",
      kind: "uploaded",
      uploading: true,
      progress: 4,
      statusText: (isImg && file.size >= 220 * 1024) || isLargeText ? "压缩中" : "上传中",
      cancelled: false,
      abortFn: null,
    };
    targetList.push(item);
    if (state.activeId === targetConvId) renderAttachments();

    try {
      const origSize = file.size;
      if (!isImg && origSize > MAX_UPLOAD_BYTES) {
        throw new Error("单个文件不能超过 80MB 限制");
      }
      const prepared = isImg
        ? Object.assign({ encoding: "" }, await compressImageForUpload(file))
        : await compressTextForUpload(file);
      if (item.cancelled) {
        revokeBlobUrl(localPreview);
        return;
      }
      if (prepared.blob.size > MAX_UPLOAD_BYTES) {
        throw new Error("单个文件不能超过 80MB 限制");
      }
      item.name = cleanUploadName(prepared.filename);
      item.size = prepared.blob.size;
      item.progress = 10;
      item.statusText = "上传中";
      if (state.activeId === targetConvId) renderAttachments();

      let f = null;
      if (prepared.blob.size > CHUNKED_THRESHOLD_BYTES) {
        f = await uploadBlobChunked(targetConvId, prepared, item);
      } else {
        const uploadUrl = `/api/conversations/${encodeURIComponent(targetConvId)}/upload-raw?filename=${encodeURIComponent(prepared.filename)}`;
        const headers = { "Content-Type": "application/octet-stream" };
        if (prepared.encoding) headers["X-Upload-Encoding"] = prepared.encoding;
        if (state.csrfToken) headers["X-CSRF-Token"] = state.csrfToken;

        let lastPctRender = 0;
        const res = await xhrUploadBlob(
          uploadUrl,
          prepared.blob,
          headers,
          (loaded, total) => {
            const now = Date.now();
            const pct = Math.min(100, Math.round((loaded * 100) / total));
            if (pct < 100 && now - lastPctRender < 120) return;
            lastPctRender = now;
            item.progress = pct;
            item.statusText = pct >= 100 ? "保存中" : `${pct}%`;
            if (state.activeId === targetConvId) renderAttachments();
          },
          (fn) => { item.abortFn = fn; }
        );
        item.abortFn = null;
        const data = res.data || {};
        if (res.status === 401) {
          resetAppOnLogout();
          throw new Error(data.error || "请先登录");
        }
        if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
        f = data.file;
      }

      if (item.cancelled) {
        revokeBlobUrl(localPreview);
        return;
      }

      const cleanName = cleanUploadName(f.name || item.name);
      item.name = cleanName;
      item.path = f.path;
      item.size = Number(f.size || prepared.blob.size || 0);
      item.isImage = !!f.is_image;
      if (item.isImage && f.stored_name) {
        item.serverPreviewUrl = `/api/conversations/${encodeURIComponent(targetConvId)}/uploads/${encodeURIComponent(f.stored_name)}`;
        if (!item.previewUrl) item.previewUrl = item.serverPreviewUrl;
      }
      item.uploading = false;
      item.progress = 100;
      item.statusText = "";
      if (state.activeId === targetConvId) renderAttachments();

      const metaTag = prepared.compressed && origSize > prepared.blob.size
        ? `${fmtBytes(origSize)} → ${fmtBytes(prepared.blob.size)}`
        : (item.size ? fmtBytes(item.size) : "");
      showToast(`已上传 ${cleanName}`, 2300, { type: "success", meta: metaTag });
    } catch (err) {
      item.abortFn = null;
      const idx = targetList.indexOf(item);
      if (idx >= 0) targetList.splice(idx, 1);
      revokeBlobUrl(localPreview);
      if (state.activeId === targetConvId) renderAttachments();
      if (!err.aborted && !item.cancelled) {
        showToast(`上传失败：${err.message}`, 3500);
      }
    }
  }

  async function uploadBrowserFiles(fileList) {
    if (!fileList || !fileList.length) return;
    if (!state.activeId) {
      showToast("请先选择一个会话再上传附件");
      return;
    }
    const targetConvId = state.activeId;
    const files = Array.from(fileList).filter((file) => {
      if (file.size > MAX_UPLOAD_BYTES) {
        showToast(`${file.name} 超过 80MB 上限`);
        return false;
      }
      return true;
    });
    // 限制最大 2 并发解码与压缩上传，控制移动端高像素照片内存峰值
    const queue = files.slice();
    const workers = Array.from({ length: Math.min(2, queue.length) }, async () => {
      while (queue.length) {
        const nextFile = queue.shift();
        if (nextFile) await uploadSingleAttachment(nextFile, targetConvId);
      }
    });
    await Promise.all(workers);
  }

  function fmtBytes(n) {
    if (!n) return "";
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  }

  const FS_SVG = {
    dir: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/></svg>',
    drive: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><line x1="22" x2="2" y1="12" y2="12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/><line x1="6" x2="6.01" y1="16" y2="16"/><line x1="10" x2="10.01" y1="16" y2="16"/></svg>',
    code: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg>',
    doc: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z"/><polyline points="14 2 14 8 20 8"/><line x1="16" x2="8" y1="13" y2="13"/><line x1="16" x2="8" y1="17" y2="17"/></svg>',
    diff: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14"/><path d="M5 12h14"/></svg>',
    img: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><rect width="18" height="18" x="3" y="3" rx="2"/><circle cx="9" cy="9" r="2"/><path d="m21 15-3.086-3.086a2 2 0 0 0-2.828 0L6 21"/></svg>',
    file: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z"/><polyline points="14 2 14 8 20 8"/></svg>',
  };

  function formatFsTime(mtimeSec) {
    const sec = Number(mtimeSec || 0);
    if (!sec || sec <= 0) return "";
    const d = new Date(sec * 1000);
    if (Number.isNaN(d.getTime())) return "";
    const now = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    const today0 = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    const yest0 = today0 - 86400000;
    const t = d.getTime();
    if (t >= today0) return `今天 ${hm}`;
    if (t >= yest0) return `昨天 ${hm}`;
    if (d.getFullYear() === now.getFullYear()) return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`;
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  }

  function updateFsSortBtn() {
    const btn = $("fs-sort-btn");
    if (!btn) return;
    const isTime = state.fsSort !== "name";
    btn.textContent = isTime ? "按时间 ↓" : "按名称 A-Z";
    btn.classList.toggle("active", isTime);
  }

  function classifyFsEntry(entry) {
    const tStr = formatFsTime(entry.mtime);
    if (entry.kind === "drive") return { cls: "drive", ico: FS_SVG.drive, meta: entry.path || "本地磁盘" };
    if (entry.is_dir) {
      const base = entry.kind === "shortcut" ? entry.path : "文件夹";
      const meta = entry.kind === "shortcut" ? base : [base, tStr].filter(Boolean).join(" · ");
      return { cls: "dir", ico: FS_SVG.dir, meta };
    }
    const name = String(entry.name || "");
    const ext = (name.includes(".") ? name.split(".").pop() : "").toLowerCase();
    const sz = fmtBytes(entry.size);
    const meta = [ext ? ext.toUpperCase() : "文件", sz, tStr].filter(Boolean).join(" · ");
    if (["patch", "diff"].includes(ext)) return { cls: "diff", ico: FS_SVG.diff, meta };
    if (["png", "jpg", "jpeg", "webp", "gif", "bmp", "svg", "ico"].includes(ext)) return { cls: "img", ico: FS_SVG.img, meta };
    if (["md", "markdown", "txt", "pdf", "doc", "docx", "xls", "xlsx", "csv", "log"].includes(ext)) return { cls: "doc", ico: FS_SVG.doc, meta };
    if (["py", "js", "ts", "tsx", "jsx", "c", "h", "cpp", "hpp", "json", "jsonc", "html", "css", "sh", "ps1", "yaml", "yml", "toml", "go", "rs", "java", "sql", "dbc"].includes(ext)) {
      return { cls: "code", ico: FS_SVG.code, meta };
    }
    return { cls: "file", ico: FS_SVG.file, meta };
  }

  function renderFsBreadcrumbs(curPath) {
    const box = $("fs-breadcrumbs");
    if (!box) return;
    if (!curPath) {
      box.innerHTML = '<span class="fs-crumb cur">常用工作区与磁盘</span>';
      return;
    }
    const isWin = /^[a-zA-Z]:[\\/]/.test(curPath);
    const parts = curPath.replace(/\\/g, "/").split("/").filter(Boolean);
    const crumbs = ['<button type="button" class="fs-crumb" data-crumb-path="">常用</button>'];
    let acc = isWin ? "" : "/";
    parts.forEach((seg, idx) => {
      if (isWin) {
        acc = idx === 0 ? `${seg}\\` : `${acc}${acc.endsWith("\\") ? "" : "\\"}${seg}`;
      } else {
        acc = idx === 0 ? `/${seg}` : `${acc}/${seg}`;
      }
      const isLast = idx === parts.length - 1;
      crumbs.push('<span class="fs-crumb-sep">›</span>');
      crumbs.push(
        `<button type="button" class="fs-crumb${isLast ? " cur" : ""}" data-crumb-path="${escHtml(acc)}">${escHtml(seg)}</button>`
      );
    });
    box.innerHTML = crumbs.join("");
    box.scrollLeft = box.scrollWidth;
    box.querySelectorAll("[data-crumb-path]").forEach((btn) => {
      btn.addEventListener("click", () => browsePcDir(btn.dataset.crumbPath || ""));
    });
  }

  async function browsePcDir(targetPath = "") {
    const list = $("fs-list");
    updateFsSortBtn();
    list.innerHTML = '<div class="empty-hint">读取电脑目录中...</div>';
    try {
      const sortParam = state.fsSort === "name" ? "name" : "mtime";
      const data = await api(`/api/fs/list?path=${encodeURIComponent(targetPath)}&sort=${sortParam}`);
      state.fsCurrentPath = data.path || "";
      state.fsParentPath = data.parent || "";
      renderFsBreadcrumbs(state.fsCurrentPath);
      $("fs-up-btn").disabled = !state.fsCurrentPath;
      $("fs-select-cur-btn").disabled = !state.fsCurrentPath;
      if ($("fs-sort-btn")) $("fs-sort-btn").disabled = !state.fsCurrentPath;

      const entries = data.entries || [];
      if (!entries.length) {
        list.innerHTML = '<div class="empty-hint">该目录为空</div>';
        return;
      }

      const buildRows = (arr) => arr.map(({ entry, idx }) => {
        const info = classifyFsEntry(entry);
        const chev = entry.is_dir ? `<span class="fs-chevron">${CHEVRON_RIGHT_SVG}</span>` : "";
        return (
          `<div class="fs-row" data-idx="${idx}">` +
          `<div class="fs-main">` +
          `<span class="fs-ico-box ${info.cls}">${info.ico}</span>` +
          `<div class="fs-text-col"><span class="fs-name">${escHtml(entry.name)}</span>` +
          `<span class="fs-meta">${escHtml(info.meta)}</span></div></div>` +
          `<div class="fs-right"><button type="button" class="fs-pick-btn" data-pick-idx="${idx}">引用</button>${chev}</div>` +
          `</div>`
        );
      }).join("");

      if (!state.fsCurrentPath) {
        // 根目录分「快捷工作区」和「本地磁盘」两张分组卡片
        const shortcuts = [];
        const drives = [];
        entries.forEach((entry, idx) => {
          if (entry.kind === "drive") drives.push({ entry, idx });
          else shortcuts.push({ entry, idx });
        });
        const blocks = [];
        if (shortcuts.length) blocks.push(`<div class="fs-sec-label">项目与常用目录</div><div class="fs-card">${buildRows(shortcuts)}</div>`);
        if (drives.length) blocks.push(`<div class="fs-sec-label">本地磁盘</div><div class="fs-card">${buildRows(drives)}</div>`);
        list.innerHTML = blocks.join("");
      } else {
        const indexed = entries.map((entry, idx) => ({ entry, idx }));
        list.innerHTML = `<div class="fs-card">${buildRows(indexed)}</div>`;
      }
      list.scrollTop = 0;

      list.querySelectorAll(".fs-row").forEach((row) => {
        const entry = entries[Number(row.dataset.idx)];
        row.querySelector(".fs-main").addEventListener("click", () => {
          if (entry.is_dir) browsePcDir(entry.path);
          else {
            $("fs-modal").classList.add("hidden");
            openLocalFile(entry.path);
          }
        });
        row.querySelector(".fs-pick-btn").addEventListener("click", (ev) => {
          ev.stopPropagation();
          state.attachments.push({
            name: entry.name,
            path: entry.path.replace(/\\/g, "/"),
            isImage: false,
            kind: entry.is_dir ? "dir" : "file",
          });
          renderAttachments();
          $("fs-modal").classList.add("hidden");
          showToast(`已引用：${entry.name}`);
        });
      });
    } catch (err) {
      list.innerHTML = `<div class="empty-hint">${escHtml(err.message)}</div>`;
    }
  }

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

  async function openLocalFile(rawPathWithLine) {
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
    modal.classList.remove("hidden");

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
    closeSlashMenu();
  }
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".popover-anchor, #slash-menu, #slash-trigger-btn, #prompt-input")) closePopovers();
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

  // --- 发送消息（支持粘贴图片与附带文件引用） ---
  const promptInput = $("prompt-input");
  promptInput.addEventListener("paste", (e) => {
    const items = e.clipboardData && e.clipboardData.files;
    if (items && items.length) {
      e.preventDefault();
      uploadBrowserFiles(items);
    }
  });
  // 用户手指主动触摸滚动消息列表时立刻释放键盘锁底，绝不与手势抢滚动权
  msgContainer.addEventListener("touchstart", () => { kbPinBottomUntil = 0; }, { passive: true });
  promptInput.addEventListener("focus", () => {
    markKbPinIfNearBottom();
    syncViewportHeight();
    setTimeout(() => { syncViewportHeight(); updateScrollBtn(); }, 80);
    setTimeout(() => { syncViewportHeight(); updateScrollBtn(); }, 220);
    setTimeout(() => { syncViewportHeight(); updateScrollBtn(); }, 380);
  });
  // --- 斜杠命令弹出菜单（内置工作流 + 本机全部 Skill） ---
  const slashState = {
    commands: [],
    filtered: [],
    activeIdx: 0,
    open: false,
    viaButton: false,
    loadedProj: null,
  };

  async function loadSlashCommands(projectId) {
    const pid = String(projectId || "").trim();
    if (slashState.loadedProj === pid && slashState.commands.length) return;
    try {
      const qs = pid ? `?project_id=${encodeURIComponent(pid)}` : "";
      const data = await api(`/api/slash-commands${qs}`);
      if (data && Array.isArray(data.commands)) {
        slashState.commands = data.commands;
        slashState.loadedProj = pid;
        if (slashState.open) updateSlashMenuFromInput();
      }
    } catch {}
  }

  function closeSlashMenu() {
    slashState.open = false;
    slashState.viaButton = false;
    const menu = $("slash-menu");
    if (menu) menu.classList.add("hidden");
    if ($("slash-trigger-btn")) $("slash-trigger-btn").classList.remove("open");
  }

  function renderSlashMenu(query) {
    const menu = $("slash-menu");
    const list = $("slash-menu-list");
    const meta = $("slash-menu-meta");
    if (!menu || !list) return;
    const q = String(query || "").trim().toLowerCase();
    const all = slashState.commands || [];
    const matched = q
      ? all.filter((c) => {
          const hay = `${c.name || ""} ${c.badge || ""} ${c.description || ""}`.toLowerCase();
          return hay.includes(q);
        })
      : all;
    // 精确前缀匹配排前面
    if (q) {
      matched.sort((a, b) => {
        const ap = String(a.name || "").toLowerCase().startsWith(q) ? 0 : 1;
        const bp = String(b.name || "").toLowerCase().startsWith(q) ? 0 : 1;
        return ap - bp;
      });
    }
    slashState.filtered = matched;
    if (slashState.activeIdx >= matched.length) slashState.activeIdx = 0;
    if (meta) meta.textContent = matched.length ? `共 ${matched.length} 项` : "无匹配命令";

    if (!matched.length) {
      list.innerHTML = '<div class="slash-empty">未匹配到对应斜杠命令或技能</div>';
    } else {
      list.innerHTML = matched
        .map((c, idx) => {
          const isAct = idx === slashState.activeIdx;
          const cls = `slash-item${isAct ? " active" : ""}${c.desktop_only ? " desktop-only" : ""}`;
          const hint = c.arg_hint ? `<span class="slash-arg">${escHtml(c.arg_hint)}</span>` : "";
          const badge = c.badge ? `<span class="slash-badge">${escHtml(c.badge)}</span>` : "";
          return (
            `<button type="button" class="${cls}" role="option" aria-selected="${isAct ? "true" : "false"}" data-slash-idx="${idx}">` +
            `<div class="slash-item-top">` +
            `<span class="slash-name">/${escHtml(c.name)}${hint}</span>` +
            `${badge}` +
            `</div>` +
            `<div class="slash-desc">${escHtml(c.description || "")}</div>` +
            `</button>`
          );
        })
        .join("");
    }
    slashState.open = true;
    menu.classList.remove("hidden");
  }

  function applySlashSelection(idx) {
    const cmd = slashState.filtered[idx];
    if (!cmd) return;
    const openedViaBtn = slashState.viaButton;
    closeSlashMenu();
    if (cmd.desktop_only) {
      const tip = cmd.name === "compact"
        ? "/compact 原地压缩需在桌面端或官方 Remote Control 触发（接近上下文上限时桌面端会自动压缩）"
        : `/${cmd.name} 需要桌面端底层宿主引擎支持，请在桌面端或官方 Remote Control 使用`;
      showToast(tip, 3400, { type: "info" });
      return;
    }
    const curVal = promptInput.value || "";
    const hasSlashPrefix = /^\/[A-Za-z0-9_.:-]*$/.test(curVal);
    const nextVal = hasSlashPrefix || !curVal.trim() ? `/${cmd.name} ` : `/${cmd.name} ${curVal.trim()}`;
    promptInput.value = nextVal;
    promptInput.style.height = "auto";
    promptInput.style.height = Math.min(promptInput.scrollHeight, 132) + "px";
    // 通过底部 / 按钮打开时，移动端不强行拉起输入法（用户可直接点发送，或按需再点输入框补充参数）
    if (!openedViaBtn || window.innerWidth > 820) {
      promptInput.focus();
      try { promptInput.setSelectionRange(nextVal.length, nextVal.length); } catch {}
    }
    syncSendReady();
  }

  function updateSlashMenuFromInput() {
    const val = promptInput.value || "";
    const m = val.match(/^\/([A-Za-z0-9_.:-]*)$/);
    if (!m) {
      closeSlashMenu();
      return;
    }
    slashState.viaButton = false;
    if (!slashState.commands.length) {
      const curConv = state.conversations.find((c) => c.id === state.activeId);
      loadSlashCommands(curConv ? (curConv.project_id || "") : "");
    }
    renderSlashMenu(m[1] || "");
  }

  if ($("slash-menu-list")) {
    $("slash-menu-list").addEventListener("mousedown", (e) => {
      // 仅在桌面端或输入框已聚焦时阻止失焦，避免移动端误触拉起输入法
      if (document.activeElement === promptInput) e.preventDefault();
    });
    $("slash-menu-list").addEventListener("click", (e) => {
      const item = e.target.closest(".slash-item");
      if (!item) return;
      applySlashSelection(Number(item.dataset.slashIdx || "0"));
    });
  }

  if ($("slash-trigger-btn")) {
    $("slash-trigger-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      if (document.activeElement === promptInput) promptInput.blur();
      if (slashState.open) {
        closeSlashMenu();
        return;
      }
      closePopovers();
      const curConv = state.conversations.find((c) => c.id === state.activeId);
      loadSlashCommands(curConv ? (curConv.project_id || "") : "");
      slashState.viaButton = true;
      slashState.activeIdx = 0;
      $("slash-trigger-btn").classList.add("open");
      const val = (promptInput.value || "").trim();
      const q = /^\/[A-Za-z0-9_.:-]*$/.test(val) ? val.slice(1) : "";
      renderSlashMenu(q);
    });
  }

  promptInput.addEventListener("input", () => {
    promptInput.style.height = "auto";
    promptInput.style.height = Math.min(promptInput.scrollHeight, 132) + "px";
    syncSendReady();
    updateSlashMenuFromInput();
  });
  // 仅点击输入卡片顶部空白处聚焦拉起键盘（严格排除工具栏、按钮、文件输入与浮层）
  $("composer").addEventListener("click", (e) => {
    if (!e.target.closest("button, input, .composer-bar, .popover-anchor, .popover-menu, .attachments-bar, textarea")) {
      promptInput.focus();
    }
  });
  promptInput.addEventListener("keydown", (e) => {
    if (slashState.open && slashState.filtered.length) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        slashState.activeIdx = (slashState.activeIdx + 1) % slashState.filtered.length;
        renderSlashMenu((promptInput.value || "").replace(/^\//, ""));
        const actEl = $("slash-menu-list") && $("slash-menu-list").querySelector(".slash-item.active");
        if (actEl) actEl.scrollIntoView({ block: "nearest" });
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        slashState.activeIdx = (slashState.activeIdx - 1 + slashState.filtered.length) % slashState.filtered.length;
        renderSlashMenu((promptInput.value || "").replace(/^\//, ""));
        const actEl = $("slash-menu-list") && $("slash-menu-list").querySelector(".slash-item.active");
        if (actEl) actEl.scrollIntoView({ block: "nearest" });
        return;
      }
      if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey)) {
        e.preventDefault();
        applySlashSelection(slashState.activeIdx);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        closeSlashMenu();
        return;
      }
    }
    if (e.key === "Enter" && !e.shiftKey && window.innerWidth > 820) {
      e.preventDefault();
      $("composer").requestSubmit();
    }
  });

  $("composer").addEventListener("submit", async (e) => {
    e.preventDefault();
    closeSlashMenu();
    const rawText = promptInput.value.trim();
    if (!rawText && !state.attachments.length) {
      if (state.activeRunState === "RUN_STATE_RUNNING") {
        showToast("桌面端正在执行中，可直接输入消息随时插话");
        promptInput.focus();
      }
      return;
    }
    if (state.sending || !state.activeId) return;
    if (!state.attachments.length && /^\/(compact|boost|teamwork|btw)(?:\s|$)/i.test(rawText)) {
      const hitCmd = rawText.match(/^\/([a-z]+)/i)[1].toLowerCase();
      const warnMsg = hitCmd === "compact"
        ? "Web 端无法触发原地 /compact，请到桌面端或官方 Remote Control 发送（接近上限会自动压缩）"
        : `/${hitCmd} 需在电脑桌面端或官方 Remote Control 触发`;
      showToast(warnMsg, 3600, { type: "warn" });
      return;
    }
    if (state.attachments.some((a) => a.uploading)) {
      showToast("附件正在极速上传中，请稍候 1 秒...");
      return;
    }

    const targetConvId = state.activeId;
    const savedAttachments = state.attachments.slice();
    let finalPrompt = rawText;
    if (savedAttachments.length) {
      savedAttachments.forEach((a) => {
        if (a.path && a.previewUrl) state.localPreviewMap.set(a.path, a.previewUrl);
      });
      const attLines = savedAttachments.map((a) => `- ${a.path}`).join("\n");
      const header = `请结合以下本地文件/附件处理我的请求：\n${attLines}`;
      finalPrompt = rawText ? `${header}\n\n${rawText}` : header;
    }

    const banner = $("send-banner");
    banner.classList.add("hidden");
    promptInput.value = "";
    promptInput.style.height = "auto";
    state.attachments = [];
    const curDraft = getConvDraft(targetConvId);
    curDraft.text = "";
    curDraft.attachments = [];
    renderAttachments();

    state.sending = true;
    $("send-btn").disabled = true;
    state.lastSentAt = Date.now();
    const optId = "opt-" + state.lastSentAt;
    state.optimisticMsgs.push({ id: optId, convId: targetConvId, content: finalPrompt, ts: state.lastSentAt });
    if (state.lastPayload && state.lastPayload.id === targetConvId) {
      renderMessages(state.lastPayload);
    }
    try {
      await api(`/api/conversations/${encodeURIComponent(targetConvId)}/messages`, {
        method: "POST",
        body: JSON.stringify({ prompt: finalPrompt }),
      });
      showToast("已发送到桌面端");
      setTimeout(() => loadActiveConversation(false), 260);
      setTimeout(() => loadConversations(true), 1000);
    } catch (err) {
      // 发送失败：撤回乐观气泡并完整恢复草稿，避免丢失用户输入与附件
      state.optimisticMsgs = state.optimisticMsgs.filter((x) => x.id !== optId);
      curDraft.text = rawText;
      curDraft.attachments = savedAttachments;
      if (state.activeId === targetConvId) {
        promptInput.value = rawText;
        state.attachments = savedAttachments;
        renderAttachments();
        if (state.lastPayload && state.lastPayload.id === targetConvId) renderMessages(state.lastPayload);
      }
      banner.textContent = "发送失败：" + err.message;
      banner.classList.remove("hidden");
    } finally {
      state.sending = false;
      $("send-btn").disabled = false;
    }
  });

  // --- 新建会话弹窗（支持自动预选所属项目与模型档位） ---
  function openModal(presetProjectId) {
    $("new-error").classList.add("hidden");
    renderProjectOptions();
    syncNewModelSelect();
    const projSel = $("new-project");
    if (projSel && typeof presetProjectId === "string") {
      projSel.value = presetProjectId;
    }
    $("new-modal").classList.remove("hidden");
    setTimeout(() => $("new-prompt").focus(), 50);
  }
  function closeModal() {
    $("new-modal").classList.add("hidden");
  }
  $("new-chat-btn").addEventListener("click", () => openModal(""));
  const wNew = $("welcome-new-btn");
  if (wNew) wNew.addEventListener("click", () => openModal(""));
  $("close-modal-btn").addEventListener("click", closeModal);
  $("cancel-modal-btn").addEventListener("click", closeModal);
  $("new-modal").addEventListener("click", (e) => { if (e.target === $("new-modal")) closeModal(); });
  $("img-lightbox").addEventListener("click", (e) => {
    if (e.target === $("img-lightbox") || e.target === $("lightbox-img") || e.target.closest("#lightbox-close-btn")) {
      closeImageLightbox();
    }
  });

  $("new-conv-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const prompt = $("new-prompt").value.trim();
    const model = $("new-model").value || "default";
    const title = $("new-title").value.trim();
    const project_id = $("new-project") ? $("new-project").value : "";
    if (!prompt) return;
    state.preferredNewModel = model;
    localStorage.setItem("agy_pref_model", model);
    $("create-submit-btn").disabled = true;
    $("new-error").classList.add("hidden");
    try {
      const res = await api("/api/conversations", {
        method: "POST",
        body: JSON.stringify({ prompt, model, title, project_id }),
      });
      $("new-prompt").value = "";
      $("new-title").value = "";
      closeModal();
      setDrawer(false);
      const chosenObj = state.models.find((m) => m.id === model);
      showToast(chosenObj ? `已创建新会话（${chosenObj.label}）` : "已在桌面端创建新会话", 2200, { type: "success" });
      renderModelMenu();
      await loadConversations(true);
      if (res.conversation_id) selectConversation(res.conversation_id);
    } catch (err) {
      $("new-error").textContent = err.message;
      $("new-error").classList.remove("hidden");
    } finally {
      $("create-submit-btn").disabled = false;
    }
  });

  // --- 重命名会话弹窗 ---
  let renameTargetId = "";

  function openRenameModal(convId, currentTitle) {
    if (!convId) return;
    renameTargetId = convId;
    const inp = $("rename-title-input");
    const err = $("rename-error");
    if (err) err.classList.add("hidden");
    if (inp) inp.value = String(currentTitle || "").trim();
    $("rename-modal").classList.remove("hidden");
    setTimeout(() => {
      if (inp) {
        inp.focus();
        inp.select();
      }
    }, 50);
  }

  function closeRenameModal() {
    renameTargetId = "";
    $("rename-modal").classList.add("hidden");
  }

  if ($("rename-chat-btn")) {
    $("rename-chat-btn").addEventListener("click", () => {
      closePopovers();
      if (!state.activeId) return;
      const curTitle = ($("active-title") && $("active-title").textContent) || "";
      openRenameModal(state.activeId, curTitle);
    });
  }
  if ($("active-title")) {
    $("active-title").addEventListener("dblclick", () => {
      if (!state.activeId || !state.hasProjectMeta) return;
      openRenameModal(state.activeId, $("active-title").textContent || "");
    });
  }
  if ($("close-rename-btn")) $("close-rename-btn").addEventListener("click", closeRenameModal);
  if ($("cancel-rename-btn")) $("cancel-rename-btn").addEventListener("click", closeRenameModal);
  if ($("rename-modal")) {
    $("rename-modal").addEventListener("click", (e) => {
      if (e.target === $("rename-modal")) closeRenameModal();
    });
  }
  if ($("rename-conv-form")) {
    $("rename-conv-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const cid = renameTargetId;
      const nextTitle = ($("rename-title-input").value || "").replace(/[\r\n\t]+/g, " ").trim();
      const errEl = $("rename-error");
      if (!cid || !nextTitle) {
        errEl.textContent = "请输入有效的会话名称";
        errEl.classList.remove("hidden");
        return;
      }
      $("rename-submit-btn").disabled = true;
      errEl.classList.add("hidden");
      try {
        await api(`/api/conversations/${encodeURIComponent(cid)}/update`, {
          method: "POST",
          body: JSON.stringify({ title: nextTitle }),
        });
        const item = state.conversations.find((c) => c.id === cid);
        if (item) item.title = nextTitle;
        const cached = state.convCache.get(cid);
        if (cached) cached.title = nextTitle;
        if (state.lastPayload && state.lastPayload.id === cid) state.lastPayload.title = nextTitle;
        if (state.activeId === cid && $("active-title")) {
          $("active-title").textContent = nextTitle;
        }
        renderConvList();
        closeRenameModal();
        showToast("已重命名（同步至桌面端）");
        loadConversations(true);
      } catch (err) {
        errEl.textContent = err.message || "重命名失败";
        errEl.classList.remove("hidden");
      } finally {
        $("rename-submit-btn").disabled = false;
      }
    });
  }

  // --- 新建项目弹窗 ---
  const projModalState = {
    mode: "scratch",
    folderEdited: false,
    scratchDir: "~/.gemini/antigravity/scratch",
    gitAvailable: true,
    candidates: [],
    returnToNewConv: false,
  };

  function suggestProjectFolderName(rawName) {
    return String(rawName || "")
      .trim()
      .replace(/[\\/:*?"<>|\x00-\x1f]+/g, "-")
      .replace(/\s+/g, "-")
      .replace(/^[.\s-]+|[.\s-]+$/g, "")
      .slice(0, 64);
  }

  function updateProjPathPreview() {
    const el = $("proj-path-preview");
    if (!el) return;
    const fname = ($("proj-folder-name").value || "").trim() || suggestProjectFolderName($("proj-name-input").value) || "<目录名>";
    const sep = projModalState.scratchDir.includes("\\") ? "\\" : "/";
    const base = projModalState.scratchDir.replace(/[\\/]+$/, "");
    el.textContent = `将创建/绑定：${base}${sep}${fname}`;
  }

  function setProjMode(mode) {
    const m = (mode === "existing" || mode === "none") ? mode : "scratch";
    projModalState.mode = m;
    document.querySelectorAll(".proj-mode-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.projMode === m);
    });
    if ($("proj-panel-scratch")) $("proj-panel-scratch").classList.toggle("hidden", m !== "scratch");
    if ($("proj-panel-existing")) $("proj-panel-existing").classList.toggle("hidden", m !== "existing");
    if ($("proj-panel-none")) $("proj-panel-none").classList.toggle("hidden", m !== "none");
    if (m === "scratch") updateProjPathPreview();
  }

  function renderProjCandidates() {
    const list = $("proj-candidates-list");
    if (!list) return;
    const cands = projModalState.candidates || [];
    if (!cands.length) {
      list.innerHTML = '<div class="empty-hint" style="padding:14px 10px;">暂未发现可选目录，可切换到「新建目录」直接创建</div>';
      return;
    }
    const curPath = ($("proj-existing-path").value || "").trim().toLowerCase();
    list.innerHTML = cands.map((c, idx) => {
      const sel = curPath && c.path.toLowerCase() === curPath ? " selected" : "";
      const badges = [];
      if (c.is_git) badges.push('<span class="proj-cand-badge git">Git</span>');
      if (c.already_bound) badges.push(`<span class="proj-cand-badge bound" title="已绑定到项目：${escHtml(c.bound_project_name || "")}">已绑定</span>`);
      return (
        `<button type="button" class="proj-cand-item${sel}" data-cand-idx="${idx}">` +
        `<div class="proj-cand-top"><span class="proj-cand-name">${escHtml(c.name)}</span>` +
        `<span class="proj-cand-badges">${badges.join("")}</span></div>` +
        `<div class="proj-cand-path">${escHtml(c.path)}</div>` +
        `</button>`
      );
    }).join("");

    list.querySelectorAll(".proj-cand-item").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = cands[Number(btn.dataset.candIdx)];
        if (!item) return;
        $("proj-existing-path").value = item.path;
        if (!$("proj-name-input").value.trim()) {
          $("proj-name-input").value = item.name;
        }
        renderProjCandidates();
      });
    });
  }

  async function loadProjectCandidates() {
    const list = $("proj-candidates-list");
    if (list) list.innerHTML = '<div class="empty-hint" style="padding:14px 10px;">正在扫描可用工作目录...</div>';
    try {
      const data = await api("/api/projects/candidates");
      if (data.scratch_dir) projModalState.scratchDir = data.scratch_dir;
      projModalState.gitAvailable = data.git_available !== false;
      projModalState.candidates = Array.isArray(data.candidates) ? data.candidates : [];
      if ($("proj-git-wrap")) $("proj-git-wrap").classList.toggle("hidden", !projModalState.gitAvailable);
      updateProjPathPreview();
      renderProjCandidates();
    } catch (err) {
      if (list) list.innerHTML = `<div class="empty-hint" style="padding:14px 10px;">${escHtml(err.message || "目录扫描失败")}</div>`;
    }
  }

  function openProjectModal(opts = {}) {
    projModalState.returnToNewConv = Boolean(opts && opts.fromNewConvModal);
    projModalState.folderEdited = false;
    $("proj-error").classList.add("hidden");
    $("proj-name-input").value = "";
    $("proj-folder-name").value = "";
    $("proj-existing-path").value = "";
    if ($("proj-init-git")) $("proj-init-git").checked = true;
    if ($("proj-open-chat")) {
      $("proj-open-chat").checked = false;
      const openRow = $("proj-open-chat").closest(".proj-open-chat-row");
      if (openRow) openRow.classList.toggle("hidden", projModalState.returnToNewConv);
    }
    setProjMode("scratch");
    if (projModalState.returnToNewConv) closeModal();
    $("new-project-modal").classList.remove("hidden");
    loadProjectCandidates();
    setTimeout(() => $("proj-name-input").focus(), 50);
  }

  function closeProjectModal() {
    const back = projModalState.returnToNewConv;
    projModalState.returnToNewConv = false;
    $("new-project-modal").classList.add("hidden");
    if (back) openModal();
  }

  document.querySelectorAll(".proj-mode-tab").forEach((btn) => {
    btn.addEventListener("click", () => setProjMode(btn.dataset.projMode || "scratch"));
  });
  if ($("proj-name-input")) {
    $("proj-name-input").addEventListener("input", () => {
      if (!projModalState.folderEdited && $("proj-folder-name")) {
        $("proj-folder-name").value = suggestProjectFolderName($("proj-name-input").value);
      }
      updateProjPathPreview();
    });
  }
  if ($("proj-folder-name")) {
    $("proj-folder-name").addEventListener("input", () => {
      projModalState.folderEdited = Boolean($("proj-folder-name").value.trim());
      updateProjPathPreview();
    });
  }
  if ($("proj-existing-path")) {
    $("proj-existing-path").addEventListener("input", () => renderProjCandidates());
  }
  if ($("new-conv-create-proj-btn")) {
    $("new-conv-create-proj-btn").addEventListener("click", () => openProjectModal({ fromNewConvModal: true }));
  }
  if ($("close-proj-modal-btn")) $("close-proj-modal-btn").addEventListener("click", closeProjectModal);
  if ($("cancel-proj-modal-btn")) $("cancel-proj-modal-btn").addEventListener("click", closeProjectModal);
  if ($("new-project-modal")) {
    $("new-project-modal").addEventListener("click", (e) => {
      if (e.target === $("new-project-modal")) closeProjectModal();
    });
  }
  if ($("new-project-form")) {
    $("new-project-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = ($("proj-name-input").value || "").replace(/[\r\n\t]+/g, " ").trim();
      const errEl = $("proj-error");
      if (!name) {
        errEl.textContent = "请输入项目名称";
        errEl.classList.remove("hidden");
        return;
      }
      const mode = projModalState.mode;
      const folder_name = ($("proj-folder-name").value || "").trim();
      const folder_path = ($("proj-existing-path").value || "").trim();
      if (mode === "existing" && !folder_path) {
        errEl.textContent = "请选择或输入要绑定的本地目录";
        errEl.classList.remove("hidden");
        return;
      }
      const init_git = Boolean($("proj-init-git") && $("proj-init-git").checked);
      const shouldOpenChat = projModalState.returnToNewConv || Boolean($("proj-open-chat") && $("proj-open-chat").checked);

      $("proj-submit-btn").disabled = true;
      errEl.classList.add("hidden");
      try {
        const res = await api("/api/projects", {
          method: "POST",
          body: JSON.stringify({ name, folder_mode: mode, folder_name, folder_path, init_git }),
        });
        if (Array.isArray(res.projects)) {
          state.projects = res.projects;
          state.hasProjectMeta = true;
          renderProjectOptions();
        }
        const created = res.project || null;
        if (created && created.id) {
          state.collapsedProjects.delete(created.id);
        }
        projModalState.returnToNewConv = false;
        $("new-project-modal").classList.add("hidden");
        renderConvList();
        showToast(`已创建项目「${created ? created.name : name}」（同步至桌面端）`);
        await loadConversations(true);
        if (shouldOpenChat && created && created.id) {
          openModal(created.id);
        }
      } catch (err) {
        errEl.textContent = err.message || "创建项目失败";
        errEl.classList.remove("hidden");
      } finally {
        $("proj-submit-btn").disabled = false;
      }
    });
  }

  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    closePopovers();
    if ($("img-lightbox") && !$("img-lightbox").classList.contains("hidden")) {
      closeImageLightbox();
    } else if ($("rename-modal") && !$("rename-modal").classList.contains("hidden")) {
      closeRenameModal();
    } else if ($("new-project-modal") && !$("new-project-modal").classList.contains("hidden")) {
      closeProjectModal();
    }
  });

  // --- 登录与退出 ---
  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("login-error").classList.add("hidden");
    try {
      const loginRes = await api("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ token: $("token-input").value.trim() }),
      });
      $("token-input").value = "";
      state.csrfToken = loginRes.csrf_token || "";
      state.authenticated = true;
      hideLogin();
      showToast("登录成功");
      // 登录后拉取一次状态以获取主机名与 SSE 能力声明
      const st = await fetch("/api/auth/status", { credentials: "same-origin" }).then((r) => r.json()).catch(() => ({}));
      if (st.hostname) {
        $("host-badge").textContent = st.hostname;
        $("login-host").textContent = `直连设备：${st.hostname}`;
      }
      if (st.csrf_token) state.csrfToken = st.csrf_token;
      state.agentapiReady = !!st.agentapi_ready;
      state.sseSupported = st.sse_supported !== false;
      updateStatusPill();
      await bootAuthenticated();
    } catch (err) {
      $("login-error").textContent = err.message;
      $("login-error").classList.remove("hidden");
    }
  });

  $("logout-btn").addEventListener("click", async () => {
    const headers = {};
    if (state.csrfToken) headers["X-CSRF-Token"] = state.csrfToken;
    try {
      await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin", headers });
    } catch {}
    closePairModal();
    closePushModal();
    closeUsageModal();
    updateContextPill(null);
    resetAppOnLogout();
  });

  // --- 功能③：手机扫码一次性配对登录（离线 SVG 二维码 + 120s 倒计时） ---
  const pairState = {
    code: "",
    expiresAt: 0,
    timer: null,
  };

  function isLoopbackOrigin(originStr) {
    try {
      const h = new URL(originStr).hostname.toLowerCase();
      return h === "127.0.0.1" || h === "localhost" || h === "::1";
    } catch {
      return false;
    }
  }

  function normalizeBaseOrigin(raw) {
    const s = String(raw || "").trim().replace(/\/+$/, "");
    if (!s) return window.location.origin;
    try {
      const u = new URL(/^https?:\/\//i.test(s) ? s : `https://${s}`);
      return u.origin;
    } catch {
      return "";
    }
  }

  function currentPairUrl() {
    if (!pairState.code) return "";
    const inp = $("pair-origin-input");
    const base = normalizeBaseOrigin(inp ? inp.value : window.location.origin);
    if (!base) return "";
    return `${base}/?pair=${encodeURIComponent(pairState.code)}`;
  }

  function renderPairQr() {
    const box = $("pair-qr-box");
    const tip = $("pair-origin-tip");
    if (!box) return;
    const url = currentPairUrl();
    if (!url) {
      box.innerHTML = '<div class="empty-hint">请输入合法访问地址（如 https://...）</div>';
      if (tip) {
        tip.textContent = "地址格式无效，请以 http:// 或 https:// 开头";
        tip.classList.remove("hidden");
      }
      return;
    }
    const originOnly = normalizeBaseOrigin($("pair-origin-input")?.value || "");
    if (tip) {
      if (isLoopbackOrigin(originOnly)) {
        tip.textContent = "当前为本机 127.0.0.1，手机无法直连；请改为你的公网域名或局域网地址";
        tip.classList.remove("hidden");
      } else {
        tip.classList.add("hidden");
      }
    }
    try {
      if (window.AgyQR && typeof window.AgyQR.renderSvg === "function") {
        box.innerHTML = window.AgyQR.renderSvg(url);
      } else {
        box.innerHTML = '<div class="empty-hint">二维码模块未加载</div>';
      }
    } catch (err) {
      box.innerHTML = `<div class="empty-hint">${escHtml(err.message || "生成失败")}</div>`;
    }
  }

  function updatePairCountdown() {
    const meta = $("pair-countdown");
    const box = $("pair-qr-box");
    if (!meta || !pairState.expiresAt) return;
    const left = Math.max(0, Math.ceil(pairState.expiresAt - Date.now() / 1000));
    if (left <= 0) {
      meta.textContent = "配对码已过期，请点击“刷新二维码”重新生成";
      meta.classList.add("warn");
      if (box) box.classList.add("expired");
      clearInterval(pairState.timer);
      pairState.timer = null;
      return;
    }
    meta.textContent = `有效倒计时 ${left} 秒 · 扫码一次即自动销毁`;
    meta.classList.toggle("warn", left <= 20);
    if (box) box.classList.remove("expired");
  }

  async function requestPairCode() {
    const box = $("pair-qr-box");
    const meta = $("pair-countdown");
    if (box) {
      box.classList.remove("expired");
      box.innerHTML = '<div class="empty-hint">正在生成一次性二维码...</div>';
    }
    if (meta) {
      meta.textContent = "正在请求一次性配对码...";
      meta.classList.remove("warn");
    }
    try {
      const res = await api("/api/pair/create", { method: "POST", body: "{}" });
      pairState.code = res.code || "";
      pairState.expiresAt = Number(res.expires_at || (Date.now() / 1000 + 120));
      renderPairQr();
      clearInterval(pairState.timer);
      updatePairCountdown();
      pairState.timer = setInterval(updatePairCountdown, 1000);
    } catch (err) {
      if (box) box.innerHTML = `<div class="empty-hint">${escHtml(err.message || "生成失败")}</div>`;
      if (meta) meta.textContent = "生成配对码失败";
    }
  }

  function openPairModal() {
    const modal = $("pair-modal");
    if (!modal) return;
    const inp = $("pair-origin-input");
    if (inp) {
      const curOrigin = window.location.origin;
      const saved = localStorage.getItem("agy_pair_origin") || "";
      inp.value = isLoopbackOrigin(curOrigin) && saved ? saved : curOrigin;
    }
    modal.classList.remove("hidden");
    requestPairCode();
  }

  function closePairModal() {
    const modal = $("pair-modal");
    if (modal) modal.classList.add("hidden");
    clearInterval(pairState.timer);
    pairState.timer = null;
  }

  if ($("pair-btn")) $("pair-btn").addEventListener("click", openPairModal);
  if ($("close-pair-btn")) $("close-pair-btn").addEventListener("click", closePairModal);
  if ($("pair-modal")) $("pair-modal").addEventListener("click", (e) => { if (e.target === $("pair-modal")) closePairModal(); });
  if ($("refresh-pair-btn")) $("refresh-pair-btn").addEventListener("click", requestPairCode);
  if ($("pair-origin-input")) {
    $("pair-origin-input").addEventListener("input", () => {
      const norm = normalizeBaseOrigin($("pair-origin-input").value);
      if (norm && !isLoopbackOrigin(norm)) {
        try { localStorage.setItem("agy_pair_origin", norm); } catch {}
      }
      renderPairQr();
    });
  }
  if ($("copy-pair-url-btn")) {
    $("copy-pair-url-btn").addEventListener("click", async () => {
      const url = currentPairUrl();
      if (!url) { showToast("请先填写合法的访问地址"); return; }
      try {
        await navigator.clipboard.writeText(url);
        showToast("已复制一次性登录链接");
      } catch {
        showToast("复制失败，请直接扫码");
      }
    });
  }

  // --- 功能②：Web Push 后台/锁屏推送提醒（零第三方依赖 RFC 8291 + 极简 /sw.js） ---
  const pushState = {
    supportedServer: false,
    vapidPublicKey: "",
    subscribedCount: 0,
    engine: "",
    subscription: null,
    busy: false,
  };

  function urlBase64ToUint8Array(base64String) {
    const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
    const rawData = atob(base64);
    const outputArray = new Uint8Array(rawData.length);
    for (let i = 0; i < rawData.length; ++i) outputArray[i] = rawData.charCodeAt(i);
    return outputArray;
  }

  function browserPushSupportCheck() {
    const isSecure = window.isSecureContext ||
      window.location.hostname === "localhost" ||
      window.location.hostname === "127.0.0.1";
    if (!isSecure) {
      return { ok: false, reason: "Web Push 仅在 HTTPS 环境下可用（请通过 Cloudflare Tunnel / Tailscale HTTPS 访问）。" };
    }
    if (isIOS && !isStandalone) {
      return { ok: false, reason: "iPhone 需先在 Safari 点击底部「分享 → 添加到主屏幕」，再从主屏幕图标打开后开启后台推送。" };
    }
    if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) {
      return { ok: false, reason: "当前浏览器不支持标准 Web Push 推送接口。" };
    }
    return { ok: true, reason: "" };
  }

  function updatePushBadge() {
    const btn = $("push-btn");
    if (!btn) return;
    const active = Boolean(pushState.subscription);
    btn.classList.toggle("subscribed", active);
    btn.title = active ? "后台推送提醒（本机已开启）" : "后台推送提醒（未开启）";
  }

  async function syncPushStatusQuiet() {
    try {
      const cfg = await api("/api/push/config");
      pushState.supportedServer = Boolean(cfg.supported);
      pushState.vapidPublicKey = String(cfg.vapid_public_key || "");
      pushState.subscribedCount = Number(cfg.subscribed_count || 0);
      pushState.engine = String(cfg.engine || "");
    } catch {
      pushState.supportedServer = false;
    }
    pushState.subscription = null;
    if ("serviceWorker" in navigator && "PushManager" in window) {
      try {
        const reg = await navigator.serviceWorker.getRegistration("/");
        if (reg && reg.pushManager) {
          pushState.subscription = await reg.pushManager.getSubscription();
        }
      } catch {}
    }
    updatePushBadge();
  }

  function renderPushModal() {
    const card = $("push-status-card");
    const titleEl = $("push-status-title");
    const descEl = $("push-status-desc");
    const toggleBtn = $("push-toggle-btn");
    const testBtn = $("push-test-btn");
    if (!card || !titleEl || !descEl || !toggleBtn || !testBtn) return;

    card.classList.remove("ok", "warn");
    const envCheck = browserPushSupportCheck();

    if (!pushState.supportedServer) {
      card.classList.add("warn");
      titleEl.textContent = "后端尚未启用推送引擎";
      descEl.textContent = "请确保 webpush.py 已同步至 Sidecar 目录并重启 Antigravity Web。";
      toggleBtn.disabled = true;
      toggleBtn.textContent = "暂不可用";
      testBtn.classList.add("hidden");
      return;
    }
    if (!envCheck.ok) {
      card.classList.add("warn");
      titleEl.textContent = "当前环境无法开启本机推送";
      descEl.textContent = envCheck.reason;
      toggleBtn.disabled = true;
      toggleBtn.textContent = "暂不支持";
      testBtn.classList.add("hidden");
      return;
    }
    if (Notification.permission === "denied") {
      card.classList.add("warn");
      titleEl.textContent = "系统通知权限已被拒绝";
      descEl.textContent = "请在系统设置或浏览器站点权限中重新允许通知后再试。";
      toggleBtn.disabled = true;
      toggleBtn.textContent = "已被拦截";
      testBtn.classList.add("hidden");
      return;
    }

    toggleBtn.disabled = pushState.busy;
    testBtn.disabled = pushState.busy;
    if (pushState.subscription) {
      card.classList.add("ok");
      titleEl.textContent = "本机已开启后台推送";
      descEl.textContent = `当前已订阅设备：${Math.max(1, pushState.subscribedCount)} 台 · 加密引擎：${pushState.engine || "ready"}`;
      toggleBtn.textContent = pushState.busy ? "处理中..." : "关闭本机通知";
      toggleBtn.classList.remove("btn-primary");
      toggleBtn.classList.add("btn-ghost");
      testBtn.classList.remove("hidden");
    } else {
      titleEl.textContent = "本机尚未开启推送";
      descEl.textContent = `服务端推送引擎已就绪（当前已订阅 ${pushState.subscribedCount} 台设备）。点击下方按钮即可订阅。`;
      toggleBtn.textContent = pushState.busy ? "正在订阅..." : "开启本机推送";
      toggleBtn.classList.remove("btn-ghost");
      toggleBtn.classList.add("btn-primary");
      testBtn.classList.add("hidden");
    }
  }

  async function openPushModal() {
    const modal = $("push-modal");
    if (!modal) return;
    modal.classList.remove("hidden");
    await syncPushStatusQuiet();
    renderPushModal();
  }

  function closePushModal() {
    const modal = $("push-modal");
    if (modal) modal.classList.add("hidden");
  }

  async function togglePushSubscription() {
    if (pushState.busy) return;
    pushState.busy = true;
    renderPushModal();
    try {
      if (pushState.subscription) {
        const ep = pushState.subscription.endpoint || "";
        try { await pushState.subscription.unsubscribe(); } catch {}
        const res = await api("/api/push/unsubscribe", {
          method: "POST",
          body: JSON.stringify({ endpoint: ep }),
        });
        pushState.subscription = null;
        pushState.subscribedCount = Number(res.subscribed_count || 0);
        updatePushBadge();
        showToast("已关闭本机后台推送");
      } else {
        const perm = await Notification.requestPermission();
        if (perm !== "granted") {
          showToast("未授予通知权限");
          return;
        }
        const reg = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
        await navigator.serviceWorker.ready;
        let sub = await reg.pushManager.getSubscription();
        if (!sub) {
          sub = await reg.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey: urlBase64ToUint8Array(pushState.vapidPublicKey),
          });
        }
        const subJson = sub.toJSON ? sub.toJSON() : JSON.parse(JSON.stringify(sub));
        const res = await api("/api/push/subscribe", {
          method: "POST",
          body: JSON.stringify({
            subscription: subJson,
            label: isIOS ? "iOS PWA" : (navigator.platform || "Web"),
          }),
        });
        pushState.subscription = sub;
        pushState.subscribedCount = Number(res.subscribed_count || 1);
        updatePushBadge();
        showToast("已开启后台推送提醒");
      }
    } catch (err) {
      showToast("操作失败：" + (err.message || err));
    } finally {
      pushState.busy = false;
      renderPushModal();
    }
  }

  async function sendPushTest() {
    if (pushState.busy || !pushState.subscription) return;
    pushState.busy = true;
    renderPushModal();
    try {
      const res = await api("/api/push/test", {
        method: "POST",
        body: JSON.stringify({ endpoint: pushState.subscription.endpoint || "" }),
      });
      if (res.ok) {
        showToast("测试推送已发出，请留意系统通知弹窗", 3000);
      } else {
        showToast("推送失败：" + (res.error || "未知错误"), 3500);
      }
    } catch (err) {
      showToast("推送失败：" + (err.message || err), 3500);
    } finally {
      pushState.busy = false;
      renderPushModal();
    }
  }

  if ($("push-btn")) $("push-btn").addEventListener("click", openPushModal);
  if ($("close-push-btn")) $("close-push-btn").addEventListener("click", closePushModal);
  if ($("push-modal")) $("push-modal").addEventListener("click", (e) => { if (e.target === $("push-modal")) closePushModal(); });
  if ($("push-toggle-btn")) $("push-toggle-btn").addEventListener("click", togglePushSubscription);
  if ($("push-test-btn")) $("push-test-btn").addEventListener("click", sendPushTest);

  // 点击后台推送通知时，若 App 已打开则直接切到对应会话
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.addEventListener("message", (event) => {
      const data = event && event.data;
      if (data && data.type === "OPEN_CONV" && data.conv_id && state.authenticated) {
        selectConversation(data.conv_id);
        setDrawer(false);
      }
    });
  }

  // --- 上下文窗口与本机离线用量统计面板 ---
  const usageState = {
    windowKey: "5h",
    summary: null,
  };

  function fmtTokens(n) {
    const num = Number(n || 0);
    if (!num || num <= 0) return "0";
    if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2).replace(/\.00$/, "")}M`;
    if (num >= 1_000) return `${(num / 1_000).toFixed(num >= 100_000 ? 0 : 1).replace(/\.0$/, "")}K`;
    return String(Math.round(num));
  }

  function updateContextPill(ctx) {
    const btn = $("context-pill-btn");
    const fg = $("ctx-ring-fg");
    const txt = $("ctx-pill-text");
    if (!btn || !fg || !txt) return;
    const circ = 47.12;
    btn.classList.remove("warn", "danger");
    if (!ctx || !ctx.context_tokens) {
      fg.style.strokeDashoffset = String(circ);
      txt.textContent = "用量";
      btn.title = "查看上下文占用与本地用量统计";
      return;
    }
    const pct = Math.max(0, Math.min(100, Number(ctx.context_pct || 0)));
    fg.style.strokeDashoffset = String((circ * (1 - pct / 100)).toFixed(2));
    txt.textContent = `${Math.round(pct)}%`;
    if (pct >= 80) btn.classList.add("danger");
    else if (pct >= 60) btn.classList.add("warn");
    btn.title = `上下文 ${fmtTokens(ctx.context_tokens)} / ${fmtTokens(ctx.context_window)} (${pct}%) | 缓存命中 ${ctx.cache_hit_rate || 0}%`;
  }

  function renderUsageContextSection() {
    const ctx = state.lastPayload && state.lastPayload.context_usage;
    const modelEl = $("usage-ctx-model");
    const barEl = $("usage-ctx-bar");
    const pctEl = $("usage-ctx-pct");
    const detailEl = $("usage-ctx-detail");
    const compactBtn = $("usage-compact-btn");
    const compactTip = $("usage-compact-tip");
    if (!barEl || !pctEl || !detailEl) return;

    barEl.classList.remove("warn", "danger");
    if (!state.activeId || !ctx || !ctx.context_tokens) {
      if (modelEl) modelEl.textContent = state.activeId ? (state.activeModelLabel || "") : "未选择会话";
      barEl.style.width = "0%";
      pctEl.textContent = "0%";
      detailEl.textContent = state.activeId ? "当前会话暂无 Token 统计记录" : "请先选择一个会话查看上下文窗口占用";
      if (compactBtn) compactBtn.classList.add("hidden");
      if (compactTip) compactTip.classList.add("hidden");
      $("usage-kpi-hit").textContent = "-";
      $("usage-kpi-calls").textContent = "0";
      $("usage-kpi-in").textContent = "0";
      $("usage-kpi-out").textContent = "0";
      return;
    }

    const pct = Math.max(0, Math.min(100, Number(ctx.context_pct || 0)));
    if (modelEl) modelEl.textContent = ctx.model_label || state.activeModelLabel || "";
    barEl.style.width = `${pct}%`;
    if (pct >= 80) barEl.classList.add("danger");
    else if (pct >= 60) barEl.classList.add("warn");
    pctEl.textContent = `${pct.toFixed(1)}%`;
    detailEl.textContent = `${fmtTokens(ctx.context_tokens)} / ${fmtTokens(ctx.context_window)} tokens`;
    if (compactBtn) compactBtn.classList.toggle("hidden", !ctx.suggest_compact);
    if (compactTip) compactTip.classList.toggle("hidden", !ctx.suggest_compact);
    $("usage-kpi-hit").textContent = `${ctx.cache_hit_rate || 0}%`;
    $("usage-kpi-calls").textContent = String(ctx.total_calls || 0);
    $("usage-kpi-in").textContent = fmtTokens(ctx.total_input);
    $("usage-kpi-out").textContent = fmtTokens(ctx.total_output);
  }

  function renderUsageWindowSection() {
    const listEl = $("usage-model-list");
    if (!listEl) return;
    const summary = usageState.summary;
    const win = summary && summary.windows ? summary.windows[usageState.windowKey] : null;
    document.querySelectorAll(".usage-tab").forEach((b) => {
      b.classList.toggle("active", b.dataset.usageWin === usageState.windowKey);
    });
    if (!win) {
      $("usage-win-calls").textContent = "-";
      $("usage-win-convs").textContent = "-";
      $("usage-win-hit").textContent = "-";
      $("usage-win-out").textContent = "-";
      listEl.innerHTML = '<div class="empty-hint">正在汇总本地日志...</div>';
      return;
    }
    $("usage-win-calls").textContent = String(win.calls || 0);
    $("usage-win-convs").textContent = String(win.active_convs || 0);
    $("usage-win-hit").textContent = `${win.cache_hit_rate || 0}%`;
    $("usage-win-out").textContent = fmtTokens(win.output_tokens);

    const models = win.by_model || [];
    if (!models.length) {
      listEl.innerHTML = '<div class="empty-hint">该时间窗口内暂无本地调用记录</div>';
      return;
    }
    const maxCalls = Math.max(1, ...models.map((m) => Number(m.calls || 0)));
    listEl.innerHTML = models
      .map((m) => {
        const w = Math.max(6, Math.round((Number(m.calls || 0) * 100) / maxCalls));
        return (
          `<div class="usage-model-item">` +
          `<div class="usage-model-row">` +
          `<span class="usage-model-name">${escHtml(m.label || m.model)}</span>` +
          `<span class="usage-model-nums">${m.calls} 步 | 输出 ${fmtTokens(m.output_tokens)} | 缓存 ${m.cache_hit_rate || 0}%</span>` +
          `</div>` +
          `<div class="usage-model-bar"><i style="width:${w}%"></i></div>` +
          `</div>`
        );
      })
      .join("");
  }

  function renderUsageQuotaSection() {
    const sec = $("usage-quota-section");
    const box = $("usage-quota-groups");
    const updEl = $("usage-quota-updated");
    if (!sec || !box) return;
    const q = usageState.summary && usageState.summary.quota;
    if (!q || !q.available || !Array.isArray(q.groups) || !q.groups.length) {
      sec.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    sec.classList.remove("hidden");
    if (updEl && q.updated_at) {
      const diffSec = Math.max(0, Math.floor(Date.now() / 1000 - Number(q.updated_at)));
      if (diffSec < 60) updEl.textContent = "本地缓存刚刚同步";
      else if (diffSec < 3600) updEl.textContent = `${Math.floor(diffSec / 60)} 分钟前同步`;
      else updEl.textContent = `${Math.floor(diffSec / 3600)} 小时前同步`;
    }
    const circ = 47.12;
    box.innerHTML = q.groups
      .map((g) => {
        const rows = (g.items || [])
          .map((it) => {
            const pct = Math.max(0, Math.min(100, Number(it.remaining_pct || 0)));
            const offset = (circ * (1 - pct / 100)).toFixed(2);
            const lvlCls = pct < 15 ? " danger" : (pct < 40 ? " warn" : "");
            const resetHtml = it.reset_text
              ? `<span class="quota-reset">${escHtml(it.reset_text)}</span>`
              : "";
            return (
              `<div class="quota-row">` +
              `<div class="quota-left"><span class="quota-label">${escHtml(it.label)}</span>${resetHtml}</div>` +
              `<div class="quota-right">` +
              `<span class="quota-pct-text">${pct}% left</span>` +
              `<svg width="17" height="17" viewBox="0 0 20 20" aria-hidden="true">` +
              `<circle class="quota-ring-bg" cx="10" cy="10" r="7.5" fill="none" stroke-width="2.2" />` +
              `<circle class="quota-ring-fg${lvlCls}" cx="10" cy="10" r="7.5" fill="none" stroke-width="2.2" stroke-linecap="round" stroke-dasharray="${circ}" stroke-dashoffset="${offset}" transform="rotate(-90 10 10)" />` +
              `</svg>` +
              `</div>` +
              `</div>`
            );
          })
          .join("");
        return (
          `<div class="quota-group">` +
          `<div class="quota-group-title">${escHtml(g.title)}</div>` +
          `${rows}` +
          `</div>`
        );
      })
      .join("");
  }

  async function openUsageModal() {
    const modal = $("usage-modal");
    if (!modal) return;
    modal.classList.remove("hidden");
    renderUsageQuotaSection();
    renderUsageContextSection();
    renderUsageWindowSection();
    try {
      usageState.summary = await api("/api/usage/summary");
      renderUsageQuotaSection();
      renderUsageWindowSection();
    } catch (err) {
      const listEl = $("usage-model-list");
      if (listEl) listEl.innerHTML = `<div class="empty-hint">加载失败：${escHtml(err.message || err)}</div>`;
    }
  }

  function closeUsageModal() {
    const modal = $("usage-modal");
    if (modal) modal.classList.add("hidden");
  }

  if ($("context-pill-btn")) $("context-pill-btn").addEventListener("click", openUsageModal);
  if ($("model-menu-usage-btn")) {
    $("model-menu-usage-btn").addEventListener("click", () => {
      const mm = $("model-menu");
      if (mm) mm.classList.add("hidden");
      openUsageModal();
    });
  }
  if ($("close-usage-btn")) $("close-usage-btn").addEventListener("click", closeUsageModal);
  if ($("usage-modal")) $("usage-modal").addEventListener("click", (e) => { if (e.target === $("usage-modal")) closeUsageModal(); });
  document.querySelectorAll(".usage-tab").forEach((b) => {
    b.addEventListener("click", () => {
      usageState.windowKey = b.dataset.usageWin || "5h";
      renderUsageWindowSection();
    });
  });
  let searchDebounceTimer = null;
  $("search-input").addEventListener("input", () => {
    if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
    searchDebounceTimer = setTimeout(() => {
      searchDebounceTimer = null;
      loadConversations(true);
    }, 180);
  });
  if ($("toggle-archived-btn")) {
    $("toggle-archived-btn").addEventListener("click", () => {
      state.includeArchived = !state.includeArchived;
      $("toggle-archived-btn").classList.toggle("active", state.includeArchived);
      showToast(state.includeArchived ? "已显示归档会话" : "已隐藏归档会话");
      loadConversations(false);
    });
  }
  $("refresh-list-btn").addEventListener("click", () => { loadConversations(false, { force: true }); showToast("会话列表已刷新"); });
  $("refresh-chat-btn").addEventListener("click", () => {
    closePopovers();
    loadActiveConversation(true).then(() => {
      if (state.activeId && state.sseSupported && !state.sseConnected) connectConversationStream(state.activeId);
    });
    showToast("对话已同步");
  });

  // 切后台释放 SSE 省电，回前台瞬间重连与补帧
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      closeConversationStream();
    } else if (state.authenticated && state.activeId) {
      loadActiveConversation(false).then(() => {
        if (!document.hidden && state.authenticated && state.activeId) connectConversationStream(state.activeId);
      });
      loadConversations(true);
      scheduleNextPoll();
      scheduleNextListPoll();
    }
  });

  // --- 自适应兜底轮询调度（SSE 在线时低频对账；离线/Quick Tunnel 时运行态 450ms 极速轮询） ---
  function scheduleNextPoll() {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    if (!state.authenticated) return;
    const activeHot = state.activeRunState === "RUN_STATE_RUNNING" || (Date.now() - state.lastSentAt < 20000);
    let delay = 3000;
    if (document.hidden) {
      delay = 30000;
    } else if (state.sseConnected) {
      delay = activeHot ? 10000 : 25000;
    } else if (activeHot) {
      delay = 450;
    }
    state.pollTimer = setTimeout(async () => {
      if (state.authenticated && !document.hidden && state.activeId) {
        await loadActiveConversation(false);
      }
      if (state.authenticated) scheduleNextPoll();
    }, delay);
  }

  // --- 自适应侧边栏列表轮询（运行态 8s 刷新状态徽标；纯空闲降至 20s 减轻电脑端负载） ---
  function scheduleNextListPoll() {
    if (state.listTimer) clearTimeout(state.listTimer);
    if (!state.authenticated) return;
    const anyRunning = state.activeRunState === "RUN_STATE_RUNNING"
      || (Date.now() - state.lastSentAt < 20000)
      || state.conversations.some((c) => c.run_state === "RUN_STATE_RUNNING");
    const delay = document.hidden ? 30000 : (anyRunning ? 8000 : 20000);
    state.listTimer = setTimeout(async () => {
      if (state.authenticated && !document.hidden) {
        await loadConversations(true);
      }
      if (state.authenticated) scheduleNextListPoll();
    }, delay);
  }

  // --- Web 提问桥接设置（官方 PreToolUse Hook） ---
  let questionBridgeMode = "off";
  const QB_LABELS = {
    always: "始终开启",
    web_active: "智能识别",
    off: "已关闭",
  };

  function renderQuestionBridgeUI() {
    const badge = $("qbridge-menu-badge");
    if (badge) {
      badge.textContent = QB_LABELS[questionBridgeMode] || "已关闭";
      badge.classList.toggle("on", questionBridgeMode !== "off");
    }
    const list = $("qbridge-options");
    if (list) {
      list.querySelectorAll(".qb-opt").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.qbMode === questionBridgeMode);
      });
    }
  }

  async function loadQuestionBridgeState() {
    try {
      const data = await api("/api/settings/question-bridge");
      if (data && data.mode) {
        questionBridgeMode = String(data.mode);
      }
    } catch {}
    renderQuestionBridgeUI();
  }

  if ($("qbridge-menu-btn")) {
    $("qbridge-menu-btn").addEventListener("click", () => {
      closePopovers();
      renderQuestionBridgeUI();
      if ($("qbridge-modal")) $("qbridge-modal").classList.remove("hidden");
      loadQuestionBridgeState();
    });
  }
  if ($("close-qbridge-btn")) {
    $("close-qbridge-btn").addEventListener("click", () => $("qbridge-modal").classList.add("hidden"));
  }
  if ($("qbridge-modal")) {
    $("qbridge-modal").addEventListener("click", (e) => {
      if (e.target === $("qbridge-modal")) $("qbridge-modal").classList.add("hidden");
    });
  }
  if ($("qbridge-options")) {
    $("qbridge-options").querySelectorAll(".qb-opt").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const targetMode = btn.dataset.qbMode || "off";
        btn.disabled = true;
        try {
          const res = await api("/api/settings/question-bridge", {
            method: "POST",
            body: JSON.stringify({ mode: targetMode }),
          });
          questionBridgeMode = String(res.mode || targetMode);
          renderQuestionBridgeUI();
          const msgMap = {
            always: "已开启「Web 提问桥接」（始终生效，提问可在 Web 直接提交）",
            web_active: "已切换为「智能按端识别」（Web 发言自动桥接，回桌面续聊立刻恢复原生弹窗）",
            off: "已关闭 Web 提问桥接（恢复桌面端原生弹窗）",
          };
          showToast(msgMap[questionBridgeMode] || "设置已更新", 2800, { type: "success" });
          if ($("qbridge-modal")) $("qbridge-modal").classList.add("hidden");
        } catch (err) {
          showToast("保存失败：" + err.message, 2800, { type: "error" });
        } finally {
          btn.disabled = false;
        }
      });
    });
  }

  // --- 启动与轮询 ---
  async function bootAuthenticated() {
    state.authenticated = true;
    hydrateConvListFromShellCache();
    const initialActiveId = state.activeId;
    if (initialActiveId) {
      $("prompt-input").disabled = false;
      $("send-btn").disabled = state.sending;
      await Promise.all([
        loadModels(),
        loadConversations(false),
        loadActiveConversation(true),
      ]);
      if (state.activeId) {
        connectConversationStream(state.activeId);
        loadArtifacts(state.activeId);
      }
    } else {
      await Promise.all([loadModels(), loadConversations(false)]);
      if (state.activeId) {
        $("prompt-input").disabled = false;
        $("send-btn").disabled = state.sending;
        await loadActiveConversation(true);
        connectConversationStream(state.activeId);
        loadArtifacts(state.activeId);
      }
    }
    scheduleNextPoll();
    if (!state.elapsedTimer) {
      state.elapsedTimer = setInterval(refreshLiveElapsedLabels, 1000);
    }
    scheduleNextListPoll();
    syncPushStatusQuiet();
    loadQuestionBridgeState();
    const activeConv0 = state.conversations.find((c) => c.id === state.activeId);
    loadSlashCommands(activeConv0 ? (activeConv0.project_id || "") : "");
  }

  async function init() {
    // 优先处理 URL 中的一次性扫码配对码 ?pair=... 与推送跳转 ?conv=...，第一时间抹除地址栏参数防泄露
    const params = new URLSearchParams(window.location.search);
    const pairCode = (params.get("pair") || "").trim();
    const jumpConv = (params.get("conv") || "").trim();
    if (pairCode || jumpConv) {
      params.delete("pair");
      params.delete("conv");
      const cleanQs = params.toString();
      const cleanUrl = window.location.pathname + (cleanQs ? `?${cleanQs}` : "") + window.location.hash;
      try { window.history.replaceState(null, "", cleanUrl); } catch {}
    }
    if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(jumpConv)) {
      state.activeId = jumpConv;
      try { localStorage.setItem("agy_last_conv", jumpConv); } catch {}
    }

    let pairErrMsg = "";
    if (pairCode) {
      try {
        const claimRes = await fetch("/api/pair/claim", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ code: pairCode }),
        }).then(async (r) => {
          const d = await r.json().catch(() => ({}));
          if (!r.ok) throw new Error(d.error || "扫码登录失败");
          return d;
        });
        if (claimRes && claimRes.ok) {
          showToast("扫码登录成功", 2600);
        }
      } catch (err) {
        pairErrMsg = err.message || "二维码已失效或已被使用，请重新生成";
      }
    }

    try {
      const st = await fetch("/api/auth/status", { credentials: "same-origin" }).then((r) => r.json());
      if (st.authenticated) {
        state.authenticated = true;
        state.csrfToken = st.csrf_token || "";
        state.agentapiReady = !!st.agentapi_ready;
        state.sseSupported = st.sse_supported !== false;
        if (st.hostname) {
          $("host-badge").textContent = st.hostname;
          $("login-host").textContent = `直连设备：${st.hostname}`;
        }
        updateStatusPill();
        hideLogin();
        await bootAuthenticated();
      } else {
        showLogin();
        if (pairErrMsg) {
          $("login-error").textContent = pairErrMsg;
          $("login-error").classList.remove("hidden");
        }
      }
    } catch {
      showLogin();
    }
  }

  init();
})();
