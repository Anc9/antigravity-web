/* Antigravity Web 极简 Service Worker（仅负责 Web Push 后台通知与点击直达会话，绝不拦截或缓存任何网络请求） */
self.addEventListener("install", (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", (event) => {
  let data = {};
  if (event.data) {
    try {
      data = event.data.json();
    } catch (_) {
      try {
        data = { body: event.data.text() };
      } catch (__) {
        data = {};
      }
    }
  }
  const title = String(data.title || "Antigravity 提醒");
  const body = String(data.body || "桌面端会话有新进展，点击查看详情。");
  const convId = String(data.conv_id || "");
  const url = String(data.url || (convId ? `/?conv=${encodeURIComponent(convId)}` : "/"));
  const tag = String(data.tag || (convId ? `agy-${convId}` : "agy-notice"));

  event.waitUntil(
    self.registration.showNotification(title, {
      body,
      icon: "/static/apple-touch-icon.png?v=13",
      badge: "/static/icon.png?v=11",
      tag,
      renotify: true,
      data: { url, conv_id: convId },
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const info = (event.notification && event.notification.data) || {};
  const targetUrl = String(info.url || "/");
  const convId = String(info.conv_id || "");

  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clientList) => {
      for (const client of clientList) {
        if ("focus" in client) {
          if (convId) {
            try {
              client.postMessage({ type: "OPEN_CONV", conv_id: convId });
            } catch (_) {}
          }
          return client.focus();
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
      return undefined;
    })
  );
});
