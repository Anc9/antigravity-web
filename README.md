# Antigravity Web

**English** | [简体中文](README.zh-CN.md)

Lightweight, zero-dependency local Web & mobile PWA remote console sidecar for **Google Antigravity 2.0**.

Built purely with the Python standard library and vanilla frontend assets (no external CDN), it runs natively as an Antigravity 2.0 sidecar. Access your desktop conversations instantly over localhost/LAN, or pair it with Cloudflare Tunnel / Tailscale for secure, mobile-first continuation from anywhere.

---

## Screenshots

![Desktop Dark Console](docs/screenshots/desktop-dark.png)

| Mobile PWA (Dark & Light) | Interactive `/` Slash Command Palette (Dark) |
| :---: | :---: |
| ![Mobile PWA Preview](docs/screenshots/mobile-pwa.png) | ![Slash Command Palette](docs/screenshots/desktop-slash.png) |

| Context & Local Quota Pools (Dark) | One-Time QR Pairing (Light) |
| :---: | :---: |
| ![Context and Quota Panel](docs/screenshots/desktop-usage.png) | ![QR Code Pairing Modal](docs/screenshots/desktop-light-qr.png) |

| Create New Project (Light) | Web Question Bridge Modes (Dark) |
| :---: | :---: |
| ![Create New Project Modal](docs/screenshots/desktop-new-project.png) | ![Web Question Bridge Modal](docs/screenshots/desktop-bridge.png) |

---

## Key Features

- **Ultra-Low Host Overhead, Event-Driven Streaming & Zero Dependencies**
  - Backend uses only the Python 3.10+ standard library; frontend has zero external CDN dependencies with a CommonMark line-by-line fenced code parser, offline syntax highlighting (including JSON/JSONC), and natural inline-wrapping file links with deduplicated line numbers.
  - **Native Windows Event-Driven Watcher + Shared Hub**: Pure stdlib `ctypes` `ReadDirectoryChangesW` (`BrainChangeHub`) wakes SSE streams and `PushManager` in **< 10 ms** on transcript writes with zero idle `stat()` polling (transparently falling back to adaptive polling on macOS/Linux).
  - **Sliding-Window SSE Delta Patches (`event: patch`)**: Streams only the 1–2 appended/changed tail messages (with sliding-window `drop_prefix` support and matching top-shift DOM pruning), shrinking long-session SSE payloads by **50×–700×**; paired with `requestAnimationFrame` render coalescing, sidebar HTML-signature diffing, 180ms search debounce, user-cancellable image-load bottom pinning, and `localStorage` instant shell hydration for silky mobile UX.
  - **End-to-End CPU, Memory & Disk Hygiene**: Incremental append-only `seek()` parsing for both `transcript_full.jsonl` and token analytics (with fast large-`GENERIC` skip and 260-message memory window trimming); IPv4-first HTTP/1.1 Keep-Alive connection pool to Language Server (eliminating the ~2s Windows `localhost` IPv6 fallback penalty); fast `pageSize=12` head probes + 45s full sync + `ETag/304` + persisted snapshot fallback (`ls_meta_cache.json`); adaptive `PushManager` idle backoff (`3s → 8s → 15s` with instant activity wakeup); in-memory pre-compressed static assets + SHA-256 fingerprinting (`?h=<8hex>`), `private` 24h image caching, rotating `web.log`, automatic 24h Sidecar `events/` cleanup, and default `GOMEMLIMIT=48MiB` + `GOGC=50` for managed `cloudflared`.
- **1:1 Desktop Sync, Project Management & Live Streaming**
  - Organizes conversations by **Projects** and **Standalone Sessions** (synced directly with `~/.gemini/config/projects/*.json` and Antigravity `ConversationService`), automatically filtering out internal subagents and preserving project groupings/titles during transient LS hiccups.
  - Supports **creating new projects** directly from the Web/PWA console (auto-create a folder under `~/.gemini/antigravity/scratch/` with optional `git init`, bind an existing authorized folder, or create a folder-less project group), and creating, **renaming**, pinning, archiving, and searching conversations, plus browsing generated **Artifacts**.
  - Live SSE streaming displays interleaved output, step durations, per-turn file diff counts with one-click ZIP download, interactive `ask_question` cards (single/multi-select and custom replies), natural-aspect image message cards with lightbox viewer, semantic toast pills, and a compact topbar pairing a live **Context & Local Usage** ring pill (context window usage, prompt cache hit rate, offline 5h / today / 7d token breakdown, optional local `agy-powertools` 5h/weekly quota pools with reset timers, and automatic-compaction reminders) with a clean `···` overflow menu.
- **Interactive Slash Command Palette (`/`)**
  - Typing **`/`** (or tapping the bottom-bar `/` button on mobile without pulling up the keyboard) opens a searchable command palette that auto-discovers built-in workflow commands (`/plan`, `/grill-me`, `/goal`, `/schedule`, `/browser`, `/learn`), project skills (`.agents/skills/`), user global skills (`~/.gemini/config/skills/` & `~/.agents/skills/`), Antigravity built-in skills (`/swarm`, `/run-workflow`, `/automation`, `/plugin`, etc.), and enabled plugin skills, while clearly flagging unsupported host-only commands (`/compact`, `/boost`, `/teamwork`, `/btw`) to prevent accidental sends.
- **Web Question Bridge (`ask_question` via Official `PreToolUse` Hook)**
  - Because Antigravity's public Sidecar API cannot submit native desktop `ask_question` modals directly, **Antigravity Web** ships an optional official `PreToolUse` hook (`ask_question_hook.py`) managed from **`···` → Web Question Bridge** with three live-switchable modes:
    - **`web_active` (Recommended — Per-Turn Auto-Detection)**: Inspects the latest real user turn in `transcript.jsonl` with zero delay — turns initiated from Web (`agentapi` message or Web-created Turn 0) are bridged to clickable Web cards, while replying back in Desktop App immediately restores native desktop popups in the exact same conversation.
    - **`always`**: Intercepts `ask_question` in all conversations (including long-running tasks started on desktop), preventing deadlocks when away from your desk.
    - **`off`**: Disables the hook and restores pure desktop popups.
- **Model Picker & Remote Workspace**
  - Live-syncs local `agy models` asynchronously with disk caching when Antigravity CLI (`agy`) is installed, and automatically falls back to a built-in official Antigravity 2.0 20-model catalog (`Gemini 4 Neon / Carbon / Hydrogen`, `Claude Opus / Sonnet 5.5`, `Orchestrator`) with clean display labels when `agy` CLI is absent.
  - Remembers your preferred model for new conversations and surfaces clear validation messages if your account plan does not include a chosen model.
  - Read-only remote file browser (sortable by modified time or name), syntax-highlighted file preview, per-file diff patch viewer, **direct single-file & batch `.zip` download of modified files** (from the per-turn "Files Changed" card, File Viewer, and Artifacts drawer), redesigned bottom-left `+` attach menu (Photos / Files / PC Browse), 64×64 image upload tiles with live progress, client-side image compression, Gzip text upload compression, and **80 MB chunked file uploads** with cancellation and per-chunk retries.
- **Mobile PWA, QR Pairing & Push Notifications**
  - Three-state theme toggle (**System / Light / Dark**) with edge-to-edge mobile drawer swipe gestures, keyboard-aware bottom anchoring, uncluttered mobile topbar (`Context %` + `Artifacts` + `···`), and iOS Home Screen full-screen PWA adaptation.
  - **One-Time QR Pairing**: Generate a 120-second single-use QR code offline (built-in SVG encoder) to sign in on mobile without typing long tokens.
  - **Zero-Dependency Web Push**: Built-in RFC 8291 (`aes128gcm`) & RFC 8292 (VAPID ES256) push engine delivers background/lock-screen notifications when a task completes or an `ask_question` prompt awaits your choice.
- **Security by Default**
  - Binds to `127.0.0.1` only by default.
  - Revocable server-side session tokens (30-day expiry, immediate invalidation on logout, automatic `Secure` cookie over HTTPS), strict `Origin` & `X-CSRF-Token` validation on writes, and atomic rate limiting.
  - File access and project folder creation/binding are strictly restricted to configured Antigravity workspace roots (`~/.gemini/antigravity/scratch/` and `WEB_EXTRA_SHORTCUTS`), blocking system/home/sensitive directories, symlink escapes, UNC paths, and same-origin XSS via sandboxed attachment downloads.

---

## Comparison: Antigravity Web vs. Official Remote Control

**Antigravity Web** is designed as a **self-hosted, proxy-free companion** to Google's official [Antigravity Remote Control](https://antigravity.google/docs/remote-control) (`https://antigravity.google.com`). Because Antigravity Web only uses Antigravity 2.0's public Sidecar APIs (`ConversationService`, `agentapi`, and official `hooks.json`), each has distinct strengths and boundaries:

| Capability | Antigravity Web (This Project) | Official Antigravity Remote Control |
| --- | --- | --- |
| **Network & Proxy** | ✅ **Self-hosted / proxy-free** over localhost, LAN, Tailscale, or your own Cloudflare Tunnel | ⚠️ Requires direct access to `antigravity.google.com` (Google cloud relay) |
| **Authentication & Privacy** | ✅ Local token + 120s one-time QR pairing + optional Cloudflare Access; transcripts never leave your tunnel | Google Account OAuth via Google's Remote Control relay |
| **Desktop Conversation Sync** | ✅ 1:1 live SSE sync with Desktop App (`brain/` + `ConversationService`) | ✅ Native real-time sync with Desktop App & CLI |
| **New Conversation Model Selection** | ✅ Full model picker (20 official models via `agy models` or built-in catalog) | ✅ Full model picker |
| **Mid-Conversation Model Switching** | ❌ Not exposed by public Sidecar API (selecting another model opens New Conversation pre-filled with current project & draft) | ✅ Supported natively inside an active conversation |
| **`ask_question` Interactive Selection** | ✅ **Supported via optional official `PreToolUse` Hook** (`always` / `web_active` / `off` modes convert prompts into non-blocking clickable Web cards; native desktop modals cannot be clicked directly via Sidecar API) | ✅ Native `Submit / Skip` directly on desktop modals |
| **Slash Commands & `/compact`** | ✅ **Interactive `/` palette** for all local/plugin/built-in skills + `/plan`, `/grill-me`, `/goal`, `/schedule`, `/browser`, `/learn`; ❌ host-only `/compact`, `/boost`, `/teamwork`, `/btw` not supported (automatic host compaction still triggers near context limits) | ✅ Native in-place `/compact` and all UI slash commands |
| **Tool Permission Approval / Stop** | ❌ No public Sidecar API for interactive Allow/Deny or Cancel (best paired with Desktop's Auto/Turbo permission preset) | ✅ Native Allow/Deny prompts and Stop button |
| **Voice Dictation** | ❌ Not built-in (use mobile OS keyboard dictation) | ✅ Built-in voice mode |
| **Remote PC File Browser & Large Uploads** | ✅ Read-only authorized directory browser, syntax preview, diff viewer, 80 MB chunked uploads & image compression | Basic file mentions / attachments |
| **Offline Context & Token Analytics** | ✅ Context % ring, 5h / today / 7d local token stats, offline `agy-powertools` quota pools | Basic usage view |
| **Mobile PWA & Push Notifications** | ✅ Lightweight zero-CDN PWA + self-hosted RFC 8291/8292 Web Push | ✅ Official web app + push notifications |

> **Recommended pairing**: Use **Antigravity Web** as your fast, proxy-free daily mobile console (with **Web Question Bridge** set to `web_active` or `always`), and fall back to Desktop App or official Remote Control only when you need mid-conversation model switching or manual `/compact`.

---

## Slash Commands Support (`/`)

Type **`/`** in the composer (or tap the bottom-bar **`/`** button on mobile) to open the searchable slash command palette. Because Antigravity Web communicates through the public Sidecar API, slash command support is split cleanly as follows:

### Supported in Antigravity Web

| Category | Commands | How It Works |
| --- | --- | --- |
| **Built-in Workflow Commands** | `/plan`, `/grill-me`, `/goal`, `/schedule`, `/browser`, `/learn` | Expanded server-side into structured workflow directives (rendered as a compact `/cmd` chip in chat) that drive Antigravity's built-in tools (`schedule`, `browser` subagent, artifacts, etc.). |
| **Project & User Custom Skills** | Any skill under `<project>/.agents/skills/*/SKILL.md`, `~/.gemini/config/skills/*/SKILL.md`, or `~/.agents/skills/*/SKILL.md` | Auto-discovered from YAML frontmatter (`name`, `description`; skips `disable-slash-command: true`). Server-side expansion directs the agent to read the `SKILL.md` and execute your task. |
| **Antigravity Built-in & Enabled Plugin Skills** | `/swarm`, `/run-workflow`, `/automation`, `/plugin`, `/antigravity-guide`, `/agy-customizations`, `/generative_ui`, `/mcp-app-development`, plus skills from enabled plugins under `~/.gemini/config/plugins/*/skills/` | Auto-discovered and expanded identically to custom skills; disabled plugins in `~/.gemini/config/config.json` are excluded automatically. |

### Not Supported in Antigravity Web (Desktop App / Official Remote Control Only)

| Command | Why It Is Unsupported | Workaround / Alternative |
| --- | --- | --- |
| **`/compact`** | In-place compaction rewrites internal conversation history into a `<CONTEXT_SUMMARY>` checkpoint via a private host RPC not exposed to Sidecars (`agentapi send-message` delivers queued messages and cannot trigger host compaction). | Keep chatting in the same conversation — Antigravity Desktop **auto-compacts** in-place near the context limit; or run `/compact` in Desktop App / official Remote Control. (The Web composer blocks accidental `/compact` sends.) |
| **`/boost`**, **`/teamwork`** | Require host-level multi-agent orchestrator routing, hidden internal prompts, and plan-gated execution engines. | Trigger from Desktop App or official Remote Control. |
| **`/btw`** | Requires a read-only side-fork invisible to the main conversation transcript. | Trigger from Desktop App or official Remote Control. |
| **CLI TUI Commands** (`/diff`, `/context`, `/resume`, `/model`, `/effort`, `/permissions`, `/clear`, `/voice`) | Terminal UI controls specific to `agy` CLI. | Use Antigravity Web's native UI panels (Files Changed diff viewer, topbar Context % ring, sidebar conversation switcher, and New Conversation model picker). |

---

## Dependencies, Official Integrations & Local Files

Antigravity Web installs **zero third-party Python packages** and **zero npm/CDN libraries**, but relies on the following host components and optional integrations:

| Component | Required? | Purpose | Behavior if Absent |
| --- | :---: | --- | --- |
| **Google Antigravity 2.0 Desktop App** | **Required** | Hosts the Sidecar process, provides `ConversationService` (`ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN`), `agentapi`, and local transcripts under `~/.gemini/antigravity/brain/`. | Cannot run as an integrated sidecar (read-only transcript browsing only if launched standalone). |
| **Python 3.10+** | **Required** | Runs `server.py`, `webpush.py`, and `ask_question_hook.py` using only the Python standard library. | Installer aborts if Python < 3.10. |
| **Official `PreToolUse` Hook (`ask_question_hook.py`)** | Optional (Recommended) | Enables clicking and submitting `ask_question` prompts from Web. When switched to `always` or `web_active`, Antigravity Web safely merges key `"antigravity-web-ask-question"` into **`~/.gemini/config/hooks.json`** (preserving all your other hooks) and stores mode/active timestamps in `~/.gemini/antigravity/sidecar_data/antigravity-web/data/question_bridge.json`. | When `off` (default on fresh install), `hooks.json` is disabled/untouched and `ask_question` prompts remain desktop-only modals. |
| **Antigravity CLI (`agy`)** | Optional | Periodically runs `agy models` in the background to live-sync the exact models enabled on your account plan (`models_cache.json`). | **Works out of the box without `agy`**: falls back to the built-in 20-model Antigravity 2.0 catalog and algorithmic label formatter. |
| **`cloudflared`** | Optional | Managed automatically when `WEB_ENABLE_TUNNEL=true` for public HTTPS remote access (Named Tunnel or Quick Tunnel). | Not needed for localhost, LAN, Tailscale, or your own reverse proxy. |
| **System `curl`** | Optional | Used by `webpush.py` as an HTTP/2 TLS fallback for Apple iOS Web Push endpoints when Python's bundled OpenSSL encounters TLS handshake issues. | Python `urllib` handles standard push endpoints; Web Push itself is optional. |
| **`git`** | Optional | Used only when the **"Initialize Git repository (`git init`)"** checkbox is enabled in the New Project modal. | Project creation still works without `git` (the `git init` option is skipped/hidden). |
| **`agy-powertools` Plugin** | Optional | Offline read of `~/.gemini/antigravity/plugin_data/agy-powertools/quota-samples.json` to display 5h/weekly quota bars and reset timers. | Quota section hides cleanly when not installed; local token usage stats still work independently. |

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

### Enable Web Question Bridge (`ask_question`)

1. Open **`···` → Web Question Bridge** in the top-right bar of Antigravity Web.
2. Choose your preferred mode (takes effect immediately without restarting the Sidecar or Desktop App):
   - **Smart Per-Turn Detection (`web_active`, Recommended)**: Detects which surface initiated the current turn with zero delay — turns sent from Web convert `ask_question` into clickable Web cards, and the moment you reply from Desktop App in the same conversation, native desktop popups immediately resume.
   - **Always On (`always`)**: Recommended before stepping away from your desk — even long-running tasks started on desktop will never stall on desktop-only popups.
   - **Off (`off`)**: Disables the hook entry in `~/.gemini/config/hooks.json`.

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
| `CLOUDFLARE_GOMEMLIMIT` | `48MiB` | Optional Go soft memory limit injected into managed `cloudflared` to curb long-running heap growth. |
| `CLOUDFLARE_GOGC` | `50` | Optional Go GC target percentage injected into managed `cloudflared`. |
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
├── ask_question_hook.py     # Official PreToolUse hook for non-blocking Web question cards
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
