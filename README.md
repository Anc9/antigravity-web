# Antigravity Web

**English** | [简体中文](README.zh-CN.md)

Lightweight, zero-dependency local Web & mobile PWA remote console sidecar for **Google Antigravity 2.0**.

Built purely with the Python standard library and vanilla frontend assets (no external CDN), it runs natively as an Antigravity 2.0 sidecar. Access your desktop conversations instantly over localhost/LAN, or pair it with Cloudflare Tunnel / Tailscale for secure, mobile-first continuation from anywhere.

---

## Screenshots

![Desktop Dark Console](docs/screenshots/desktop-dark.png)

| Mobile PWA (Dark & Light) | One-Time QR Pairing (Light) |
| :---: | :---: |
| ![Mobile PWA Preview](docs/screenshots/mobile-pwa.png) | ![QR Code Pairing Modal](docs/screenshots/desktop-light-qr.png) |

| Context & Local Quota Pools (Dark) | Create New Project (Light) |
| :---: | :---: |
| ![Context and Quota Panel](docs/screenshots/desktop-usage.png) | ![Create New Project Modal](docs/screenshots/desktop-new-project.png) |

---

## Key Features

- **Zero Dependencies & Fast Switching**
  - Backend uses only the Python 3.10+ standard library; frontend has zero external CDN dependencies with built-in Markdown rendering and offline syntax highlighting.
  - LRU transcript parsing cache, automatic Gzip compression, tail slicing (`?tail=40`) for initial load, and in-memory frontend caching deliver instant conversation switching.
- **1:1 Desktop Sync, Project Management & Live Streaming**
  - Organizes conversations by **Projects** and **Standalone Sessions** (synced directly with `~/.gemini/config/projects/*.json` and Antigravity `ConversationService`), automatically filtering out internal subagents.
  - Supports **creating new projects** directly from the Web/PWA console (auto-create a folder under `~/.gemini/antigravity/scratch/` with optional `git init`, bind an existing authorized folder, or create a folder-less project group), and creating, **renaming**, pinning, archiving, and searching conversations, plus browsing generated **Artifacts**.
  - Live SSE streaming displays interleaved output, step durations, per-turn file diff counts, interactive `ask_question` cards (single/multi-select and custom replies), and a compact topbar pairing a live **Context & Local Usage** ring pill (context window usage, prompt cache hit rate, offline 5h / today / 7d token breakdown, optional local `agy-powertools` 5h/weekly quota pools with reset timers, and one-click `/compact` fill) with a clean `···` overflow menu.
- **Model Picker & Remote Workspace**
  - Discovers local `agy` models asynchronously with disk caching, grouped cleanly by model family and reasoning tier.
  - Read-only remote file browser (sortable by modified time or name), syntax-highlighted file preview, per-file diff patch viewer, client-side image compression, Gzip text upload compression, and **80 MB chunked file uploads** with XHR progress, cancellation, and per-chunk retries.
- **Mobile PWA, QR Pairing & Push Notifications**
  - Three-state theme toggle (**System / Light / Dark**) with edge-to-edge mobile drawer swipe gestures, keyboard-aware bottom anchoring, uncluttered mobile topbar (`Context %` + `Artifacts` + `···`), and iOS Home Screen full-screen PWA adaptation.
  - **One-Time QR Pairing**: Generate a 120-second single-use QR code offline (built-in SVG encoder) to sign in on mobile without typing long tokens.
  - **Zero-Dependency Web Push**: Built-in RFC 8291 (`aes128gcm`) & RFC 8292 (VAPID ES256) push engine delivers background/lock-screen notifications when a task completes or an `ask_question` prompt awaits approval.
- **Security by Default**
  - Binds to `127.0.0.1` only by default.
  - Revocable server-side session tokens (30-day expiry, immediate invalidation on logout, automatic `Secure` cookie over HTTPS), strict `Origin` & `X-CSRF-Token` validation on writes, and atomic rate limiting.
  - File access and project folder creation/binding are strictly restricted to configured Antigravity workspace roots (`~/.gemini/antigravity/scratch/` and `WEB_EXTRA_SHORTCUTS`), blocking system/home/sensitive directories, symlink escapes, UNC paths, and same-origin XSS via sandboxed attachment downloads.

---

## Requirements

- **Google Antigravity 2.0** desktop app
- **Python 3.10+** (no `pip install` required)

---

## Quick Start

### 1. Install as an Antigravity 2.0 Sidecar

**Windows (PowerShell):**

```powershell
git clone https://github.com/Anc9/antigravity-web.git
cd antigravity-web
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

**macOS / Linux:**

```bash
git clone https://github.com/Anc9/antigravity-web.git
cd antigravity-web
chmod +x install.sh && ./install.sh
```

The installer deploys files to `~/.gemini/config/sidecars/antigravity-web/`, generates `sidecar.json` pointing to your local Python executable, and creates an initial `.env` with a high-entropy random token (existing `.env` and `sidecar.json` files are preserved on upgrades).

### 2. Enable in Desktop App

1. Open **Google Antigravity 2.0** desktop app.
2. Navigate to `sidecar://dashboard`.
3. Enable **`Antigravity Web`**.
4. Open `http://127.0.0.1:18788` in your browser and sign in with `WEB_ACCESS_TOKEN` from `.env`.

---

## Usage Workflows

### Sign In on Mobile via One-Time QR Code

1. In an authenticated desktop browser, click the **QR icon** in the bottom-right of the sidebar.
2. If you opened the console via `http://127.0.0.1:18788`, enter your mobile-reachable HTTPS or LAN URL in the address field (saved automatically for next time).
3. Scan the QR code with your phone camera — the single-use code expires in 120 seconds and is burned immediately after signing you in.

### Enable Background Push Notifications

1. **iPhone (iOS 16.4+)**: Open your **HTTPS** URL in Safari, tap **Share → Add to Home Screen**, then launch from the Home Screen icon (required by Apple for Web Push).
2. Click the **Bell icon** in the sidebar footer, tap **Enable Push**, and grant notification permission.
3. Click **Send Test Push** to verify immediately. You will automatically receive notifications when a desktop run completes or an `ask_question` card awaits your confirmation — tapping jumps straight to that conversation.

### Create Projects & Rename Conversations

- **New Project**: Click **`+`** next to **Projects** in the sidebar (or **`+ New Project`** inside the New Conversation modal) to create a new project folder under `~/.gemini/antigravity/scratch/` (with optional `git init`), bind an existing authorized folder, or create a folder-less project group. The project config is written atomically to `~/.gemini/config/projects/<uuid>.json` and syncs directly with Antigravity desktop.
- **Rename Conversation**: Click the pencil icon on any sidebar conversation row, open **`···` → Rename Conversation** in the top bar, or double-click the conversation title on desktop.

### Updating & Restarting the Sidecar

1. Pull the latest changes and re-run the installer (`.\install.ps1` on Windows or `./install.sh` on macOS/Linux). Existing `.env` and `sidecar.json` files are preserved.
2. Open `sidecar://dashboard` in Google Antigravity and restart **`Antigravity Web`** to activate backend updates (static-only frontend updates take effect on page reload).

---

## Configuration (`.env`)

See [.env.example](.env.example) for the full template:

| Variable | Default | Description |
| --- | --- | --- |
| `WEB_HOST` | `127.0.0.1` | Bind address. Keep loopback-only and use an HTTPS tunnel/reverse proxy for remote access. |
| `WEB_PORT` | `18788` | Local HTTP listening port. |
| `WEB_ACCESS_TOKEN` | Auto-generated | Login token (min. 10 characters). If unset, a random token is written to `data/generated_token.txt`. |
| `WEB_EXTRA_SHORTCUTS` | *(empty)* | Extra read-only directories authorized for the remote file browser, separated by `;`. |
| `WEB_ENABLE_TUNNEL` | `false` | Let the sidecar manage a local `cloudflared` process (auto-cleaned on exit). |
| `CLOUDFLARE_TUNNEL_TOKEN` | *(empty)* | Cloudflare Named Tunnel token (passed via env, full SSE support). When empty with tunnel enabled, falls back to Quick Tunnel + adaptive polling. |
| `WEB_PUSH_SUBJECT` | `mailto:antigravity-web@...` | Optional VAPID contact URI (`mailto:` or `https:`) for Web Push notifications. |
| `WEB_LOG_LEVEL` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |

---

## Remote Mobile Access (Optional)

This repository includes no bundled domains, tunnel tokens, or binaries. Point your preferred HTTPS tunnel or reverse proxy to `http://127.0.0.1:18788`.

### Option A: Cloudflare Named Tunnel (Recommended)

1. In Cloudflare Zero Trust, go to **Networks → Tunnels → Create a tunnel (Cloudflared)**.
2. Under **Published application routes**, map your subdomain (e.g., `antigravity.example.com`) to `http://127.0.0.1:18788`.
3. Install `cloudflared` on your `PATH` (or place the binary in `<sidecar-dir>/bin/cloudflared[.exe]`).
4. Update your local `.env`:
   ```dotenv
   WEB_ENABLE_TUNNEL=true
   CLOUDFLARE_TUNNEL_TOKEN=<your_tunnel_token>
   ```
5. Restart `Antigravity Web` in `sidecar://dashboard`.
6. Open the URL in mobile Safari / Chrome, log in, and use **Add to Home Screen** for a full-screen PWA experience.

### Option B: Tailscale / LAN HTTPS Reverse Proxy

Use `tailscale serve` or any HTTPS reverse proxy forwarding to `http://127.0.0.1:18788`. Avoid exposing plain HTTP on `0.0.0.0` over untrusted networks.

---

## Project Structure

```text
antigravity-web/
├── server.py                # Standard-library HTTP/SSE server & Antigravity bridge
├── webpush.py               # Zero-dependency RFC 8291/8292 Web Push engine
├── static/
│   ├── index.html           # PWA entry point
│   ├── style.css            # Dual-theme UI & mobile safe-area layout
│   ├── app.js               # SPA logic, live streaming, offline highlighter, file viewer
│   ├── qr.js                # Offline ISO/IEC 18004 SVG QR generator for pairing
│   ├── sw.js                # Minimal Service Worker for Web Push & notification clicks
│   ├── manifest.json        # Web App Manifest
│   ├── icon.png             # Favicon / browser icon
│   ├── apple-touch-icon.png # iOS Home Screen icon
│   └── icon.svg             # Fallback vector icon
├── .env.example             # Configuration template (no secrets)
├── sidecar.example.json     # Sidecar manifest template
├── install.ps1              # Windows installer
├── install.sh               # macOS / Linux installer
├── docs/screenshots/        # Desensitized UI preview screenshots
├── README.md                # English documentation
├── README.zh-CN.md          # Chinese documentation
└── LICENSE                  # MIT License
```

---

## Security Notes

- Always use a strong `WEB_ACCESS_TOKEN` and never commit `.env`, `sidecar.json`, or `data/` to version control.
- When exposing the service over the public internet via Cloudflare Tunnel, layering **Cloudflare Access** provides an extra authentication perimeter.

## License

[MIT](LICENSE)
