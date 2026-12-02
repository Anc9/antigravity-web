# Antigravity Web

[English](README.md) | **简体中文**

轻量、极速、零第三方依赖的 **Google Antigravity 2.0** 本地 Web / 手机 PWA 远程控制台 Sidecar。

完全基于 Python 标准库与原生前端实现（无任何外部 CDN），直接挂载为 Antigravity 2.0 原生 Sidecar：本机与局域网即开即用，亦可配合 Cloudflare Tunnel 或 Tailscale，在手机端随时随地无缝续聊电脑上的桌面端会话。

---

## 界面预览

![桌面端深色主界面](docs/screenshots/desktop-dark.png)

| 移动端 PWA（深色对话 / 浅色项目抽屉） | 浅色主题与手机扫码登录 |
| :---: | :---: |
| ![移动端 PWA 预览](docs/screenshots/mobile-pwa.png) | ![手机扫码登录弹窗](docs/screenshots/desktop-light-qr.png) |

| 上下文与本地额度面板（深色） | 新建项目弹窗（浅色） |
| :---: | :---: |
| ![上下文与额度面板](docs/screenshots/desktop-usage.png) | ![新建项目弹窗](docs/screenshots/desktop-new-project.png) |

---

## 核心特性

- **零依赖与毫秒级切会话**
  - 后端 100% 使用 Python 3.10+ 标准库，前端零外部 CDN，内置 Markdown 渲染与离线语法高亮。
  - 后端内置会话 LRU 解析缓存、自动 Gzip 压缩与首屏尾部切片（`?tail=40`），配合前端内存缓存，超大历史会话亦可瞬间切换。
- **与桌面端 1:1 同步、项目管理与实时流**
  - 直接对接 `~/.gemini/config/projects/*.json` 与 `ConversationService`，按 **项目列表 + 独立会话** 紧凑分组，自动过滤内部子代理。
  - 支持在 Web / 手机端直接 **新建项目**（默认工作区 `scratch` 自动建目录并可选 `git init`、绑定已有授权目录或创建纯会话分组），支持新建、**重命名**、置顶、归档、搜索会话以及在线预览会话产物文档（Artifacts）。
  - 通过 SSE 实时呈现交错输出、步骤耗时、本轮改动文件增删行统计，完整支持交互式提问卡片（`ask_question` 单选/多选与自定义回复）；顶栏精简为 **上下文占用圆环**（支持查看缓存命中率、近 5 小时 / 今日 / 近 7 天消耗统计、一键填入 `/compact`，并自动离线识别本机 `agy-powertools` 的 5 小时 / 周剩余额度与重置倒计时，未安装插件时无痕隐藏）与 **`···` 更多菜单**。
- **模型档位选择与远程文件工作台**
  - 异步发现并持久化缓存本地 `agy` 可用模型，按模型家族与思考档位紧凑分组切换。
  - 支持受限授权目录的远程文件浏览（按修改时间 / 名称排序）、语法高亮只读预览、Diff 补丁按文件查看，以及客户端图片压缩、文本 Gzip 压缩上传与 **80 MB 分片断点重试上传**（带进度条与中断取消）。
- **类原生移动端 PWA、扫码登录与后台推送提醒**
  - 支持 **跟随系统 / 浅色 / 深色** 三态循环切换，适配全手势右滑/左滑抽屉、虚拟键盘弹起底锚跟随、清爽不拥挤的移动端顶栏（`上下文 %` + `产物` + `···`）以及 iOS 主屏幕沉浸式全屏 PWA 模式。
  - **一次性扫码配对**：内置零外网依赖 SVG 二维码生成器，120 秒一次性临时配对码，手机扫码免输长口令登录并立即销毁。
  - **零依赖 Web Push 后台提醒**：内置 RFC 8291（`aes128gcm`）+ RFC 8292（VAPID ES256）推送引擎，任务跑完或遇到 `ask_question` 等待确认时自动推送锁屏/桌面通知，点击直达对应会话。
- **默认安全边界**
  - 默认仅绑定 `127.0.0.1` 回环地址。
  - 服务端可撤销随机会话表（30 天过期、退出即刻吊销、HTTPS 下自动 `Secure` Cookie）、写操作严格校验 `Origin` 与 `X-CSRF-Token` 及原子防爆破限流。
  - 远程文件访问与新建项目绑定目录均严格限定在 Antigravity 默认工作区（`~/.gemini/antigravity/scratch/`）与 `WEB_EXTRA_SHORTCUTS` 显式授权范围内，阻断系统/主目录/敏感目录越权、符号链接逃逸、UNC 路径及非图像文件同源 XSS。

---

## 环境要求

- **Google Antigravity 2.0** 桌面端
- **Python 3.10+**（无需安装任何第三方依赖包）

---

## 快速开始

### 1. 安装为 Antigravity 2.0 Sidecar

**Windows（PowerShell）：**

```powershell
git clone https://github.com/Anc9/antigravity-web.git
cd antigravity-web
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

**macOS / Linux：**

```bash
git clone https://github.com/Anc9/antigravity-web.git
cd antigravity-web
chmod +x install.sh && ./install.sh
```

安装脚本会将程序部署至 `~/.gemini/config/sidecars/antigravity-web/`，自动生成适配本机 Python 路径的 `sidecar.json`，并在首次安装时生成包含高熵随机口令的 `.env`（重复运行升级时不会覆盖已有 `.env` 与 `sidecar.json`）。

### 2. 在桌面端启用

1. 打开 **Google Antigravity 2.0** 桌面端；
2. 访问 `sidecar://dashboard`；
3. 开启 **`Antigravity Web`**；
4. 浏览器打开 `http://127.0.0.1:18788`，输入 `.env` 中的 `WEB_ACCESS_TOKEN` 即可登录。

---

## 日常操作流程

### 手机扫码快速登录

1. 在已登录的电脑 Web 端点击侧边栏底部的 **二维码图标**；
2. 若当前通过 `http://127.0.0.1:18788` 打开，在弹窗顶部「手机访问地址」填入你的公网 HTTPS 域名或局域网地址（会自动记忆）；
3. 用手机相机扫码打开即可自动完成登录——一次性配对码 120 秒有效，使用一次后立刻销毁，无需手输长口令。

### 开启后台 / 锁屏推送提醒

1. **iPhone（iOS 16.4+）**：需通过 **HTTPS** 域名在 Safari 打开，点底部 **分享 → 添加到主屏幕**，再从主屏幕图标启动（Apple 仅允许主屏幕独立 PWA 接收 Web Push）；
2. 点击侧边栏底部的 **铃铛图标** → 点击 **开启本机推送** 并允许系统通知权限；
3. 点击 **发送测试推送** 即可当场验证系统通知。后续桌面端任务执行完毕或出现 `ask_question` 待确认提问时自动推送，点击通知直达对应会话。

### 新建项目与重命名会话

- **新建项目**：点击左侧「项目列表」右上角 **`+`**（或在「新建会话」弹窗中点击所属项目旁的 **`+ 新建项目`**），可在 `~/.gemini/antigravity/scratch/` 下自动建目录（可选 `git init`）、绑定已有授权目录，或创建纯会话分组项目，原子写入 `~/.gemini/config/projects/<uuid>.json` 与桌面端实时同步。
- **重命名会话**：点击侧边栏会话项的铅笔图标、顶栏 **`···` → 重命名会话**，或在桌面端直接双击顶栏标题即可修改并同步至桌面端。

### 日常升级与重启

1. 在本地仓库执行 `git pull` 后重新运行 `.\install.ps1`（Windows）或 `./install.sh`（macOS / Linux），脚本会自动校验语法并保留已有 `.env` 与 `sidecar.json`；
2. 在 Google Antigravity 桌面端打开 `sidecar://dashboard`，重启一次 **`Antigravity Web`** 即可加载新版后端（仅更新静态前端时直接刷新网页即可）。

---

## 配置说明（`.env`）

完整模板见 [.env.example](.env.example)：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `WEB_HOST` | `127.0.0.1` | 监听地址；建议保持本机回环，远程访问通过 HTTPS 隧道或反代接入 |
| `WEB_PORT` | `18788` | 本地 HTTP 服务端口 |
| `WEB_ACCESS_TOKEN` | 自动随机生成 | 登录口令（至少 10 位）；留空时自动生成并写入受限文件 `data/generated_token.txt` |
| `WEB_EXTRA_SHORTCUTS` | *（空）* | 显式授权给远程文件浏览器的额外只读目录，多个路径用英文分号 `;` 分隔 |
| `WEB_ENABLE_TUNNEL` | `false` | 是否由 Sidecar 自动托管本机 `cloudflared` 进程（退出时自动回收） |
| `CLOUDFLARE_TUNNEL_TOKEN` | *（空）* | Cloudflare Named Tunnel Token（经环境变量传入，完整支持 SSE）；留空走 Quick Tunnel 时前端自动降级为自适应轮询 |
| `WEB_PUSH_SUBJECT` | `mailto:antigravity-web@...` | 可选：Web Push VAPID 联系标识（需合法 `mailto:` 或 `https:` URI） |
| `WEB_LOG_LEVEL` | `INFO` | 日志级别（`DEBUG`、`INFO`、`WARNING`、`ERROR`） |

---

## 移动端远程访问（可选）

本仓库不包含任何预置域名、隧道 Token 或二进制程序，可按需通过任意 HTTPS 隧道或反代指向 `http://127.0.0.1:18788`。

### 方案 A：Cloudflare Named Tunnel（推荐）

1. 在 Cloudflare Zero Trust 控制台进入 **Networks → Tunnels → Create a tunnel (Cloudflared)**；
2. 在 **Published application routes** 中将自定义子域名（如 `antigravity.example.com`）指向 `http://127.0.0.1:18788`；
3. 将对应平台的 `cloudflared` 放入系统 `PATH`（或放置于 `<sidecar目录>/bin/cloudflared[.exe]`）；
4. 在本地 `.env` 中填入：
   ```dotenv
   WEB_ENABLE_TUNNEL=true
   CLOUDFLARE_TUNNEL_TOKEN=<你的_Tunnel_Token>
   ```
5. 在 `sidecar://dashboard` 重启 `Antigravity Web` 即可常驻托管；
6. 手机 Safari / Chrome 打开你的域名登录后，点击分享菜单选择 **「添加到主屏幕」**，即可获得类原生全屏 PWA 体验。

### 方案 B：Tailscale / 内网 HTTPS 反代

无需公网域名时，推荐使用 `tailscale serve` 或内网 HTTPS 反向代理转发至 `http://127.0.0.1:18788`，不建议在不可信局域网以明文 HTTP 直接绑定 `0.0.0.0`。

---

## 目录结构

```text
antigravity-web/
├── server.py                # 纯标准库 HTTP/SSE 后端与 Antigravity 桥接
├── webpush.py               # 零依赖 RFC 8291/8292 Web Push 加密与推送引擎
├── static/
│   ├── index.html           # PWA 单页入口
│   ├── style.css            # 双主题 UI 与移动端安全区样式
│   ├── app.js               # 前端交互、实时流、离线高亮与文件预览
│   ├── qr.js                # 零依赖 ISO/IEC 18004 SVG 二维码生成器
│   ├── sw.js                # 极简 Service Worker（仅处理推送与点击跳转）
│   ├── manifest.json        # PWA 清单
│   ├── icon.png             # 浏览器标签页图标
│   ├── apple-touch-icon.png # iOS 主屏幕图标
│   └── icon.svg             # 兜底矢量图标
├── .env.example             # 配置模板（不含敏感信息）
├── sidecar.example.json     # Sidecar 配置模板
├── install.ps1              # Windows 一键安装脚本
├── install.sh               # macOS / Linux 一键安装脚本
├── docs/screenshots/        # 脱敏界面预览截图
├── README.md                # 英文说明文档
├── README.zh-CN.md          # 中文说明文档
└── LICENSE                  # MIT 开源协议
```

---

## 安全建议

- 请在 `.env` 中配置足够复杂的 `WEB_ACCESS_TOKEN`，切勿将 `.env`、`sidecar.json` 或 `data/` 提交至任何代码仓库。
- 若通过 Cloudflare Tunnel 暴露至公网，建议在 Cloudflare Zero Trust 中叠加 **Cloudflare Access** 认证策略提供双重保护。

## 开源协议

[MIT](LICENSE)
