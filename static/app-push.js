/* Antigravity Web 推送通知订阅与精细化免打扰设置模块 */
(function () {
  window.AgyModules = window.AgyModules || {};
  window.AgyModules.initPush = function (ctx) {
    const {
      $, state, api, showToast, isIOS, isStandalone,
      refreshSettingsModalView, selectConversation, setDrawer,
    } = ctx;
  // --- 功能②：Web Push 后台/锁屏推送提醒（零第三方依赖 RFC 8291 + 极简 /sw.js） ---
  const pushState = {
    supportedServer: false,
    vapidPublicKey: "",
    subscribedCount: 0,
    engine: "",
    subscription: null,
    busy: false,
    prefs: {
      on_done: true,
      on_question: true,
      on_error: true,
      dnd_enabled: false,
      dnd_start: "23:00",
      dnd_end: "08:00",
      dnd_allow_question: false,
    },
    dndActive: false,
    serverTime: "",
    prefsBusy: false,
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
      if (cfg.prefs && typeof cfg.prefs === "object") {
        pushState.prefs = Object.assign({}, pushState.prefs, cfg.prefs);
      }
      pushState.dndActive = Boolean(cfg.dnd_active);
      pushState.serverTime = String(cfg.server_time || "");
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

  function renderPushPrefsUi() {
    const p = pushState.prefs || {};
    if ($("push-pref-done")) { $("push-pref-done").checked = p.on_done !== false; $("push-pref-done").disabled = pushState.prefsBusy; }
    if ($("push-pref-question")) { $("push-pref-question").checked = p.on_question !== false; $("push-pref-question").disabled = pushState.prefsBusy; }
    if ($("push-pref-error")) { $("push-pref-error").checked = p.on_error !== false; $("push-pref-error").disabled = pushState.prefsBusy; }
    const dndOn = Boolean(p.dnd_enabled);
    if ($("push-pref-dnd")) { $("push-pref-dnd").checked = dndOn; $("push-pref-dnd").disabled = pushState.prefsBusy; }
    if ($("push-dnd-range")) $("push-dnd-range").classList.toggle("hidden", !dndOn);
    if ($("push-dnd-start") && p.dnd_start) { $("push-dnd-start").value = p.dnd_start; $("push-dnd-start").disabled = pushState.prefsBusy; }
    if ($("push-dnd-end") && p.dnd_end) { $("push-dnd-end").value = p.dnd_end; $("push-dnd-end").disabled = pushState.prefsBusy; }
    if ($("push-dnd-allow-q")) { $("push-dnd-allow-q").checked = Boolean(p.dnd_allow_question); $("push-dnd-allow-q").disabled = pushState.prefsBusy; }
    if ($("push-dnd-badge")) $("push-dnd-badge").classList.toggle("hidden", !pushState.dndActive);
    if ($("push-server-time-hint")) {
      $("push-server-time-hint").textContent = pushState.serverTime
        ? `按主机时间静音（当前 ${pushState.serverTime}；测试推送不受限）`
        : "按主机本地时间静音（测试推送不受限制）";
    }
  }

  async function savePushPrefsPatch(patch) {
    if (pushState.prefsBusy) return;
    const prev = Object.assign({}, pushState.prefs);
    pushState.prefs = Object.assign({}, pushState.prefs, patch);
    pushState.prefsBusy = true;
    renderPushPrefsUi();
    try {
      const res = await api("/api/push/prefs", {
        method: "POST",
        body: JSON.stringify(patch),
      });
      if (res.prefs && typeof res.prefs === "object") {
        pushState.prefs = Object.assign({}, pushState.prefs, res.prefs);
      }
      pushState.dndActive = Boolean(res.dnd_active);
      pushState.serverTime = String(res.server_time || pushState.serverTime);
      if (typeof refreshSettingsModalView === "function") refreshSettingsModalView();
      showToast("推送规则已保存", 1500, { type: "success" });
    } catch (err) {
      pushState.prefs = prev;
      showToast("保存失败：" + (err.message || err), 2600, { type: "error" });
    } finally {
      pushState.prefsBusy = false;
      renderPushPrefsUi();
    }
  }

  function renderPushModal() {
    renderPushPrefsUi();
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
  if ($("push-pref-done")) $("push-pref-done").addEventListener("change", (e) => savePushPrefsPatch({ on_done: Boolean(e.target.checked) }));
  if ($("push-pref-question")) $("push-pref-question").addEventListener("change", (e) => savePushPrefsPatch({ on_question: Boolean(e.target.checked) }));
  if ($("push-pref-error")) $("push-pref-error").addEventListener("change", (e) => savePushPrefsPatch({ on_error: Boolean(e.target.checked) }));
  if ($("push-pref-dnd")) $("push-pref-dnd").addEventListener("change", (e) => savePushPrefsPatch({ dnd_enabled: Boolean(e.target.checked) }));
  if ($("push-dnd-start")) $("push-dnd-start").addEventListener("change", (e) => { if (e.target.value) savePushPrefsPatch({ dnd_start: e.target.value }); });
  if ($("push-dnd-end")) $("push-dnd-end").addEventListener("change", (e) => { if (e.target.value) savePushPrefsPatch({ dnd_end: e.target.value }); });
  if ($("push-dnd-allow-q")) $("push-dnd-allow-q").addEventListener("change", (e) => savePushPrefsPatch({ dnd_allow_question: Boolean(e.target.checked) }));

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

    return {
      closePushModal,
      pushState,
      syncPushStatusQuiet,
    };
  };
})();
