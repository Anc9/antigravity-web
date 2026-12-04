# Antigravity Web

[English](README.md) | **简体中文**

轻量、极速、零第三方依赖的 **Google Antigravity 2.0** 本地 Web / 手机 PWA 远程控制台 Sidecar。

完全基于 Python 标准库与原生前端实现（无任何外部 CDN），直接挂载为 Antigravity 2.0 原生 Sidecar：本机与局域网即开即用，亦可配合 Cloudflare Tunnel 或 Tailscale，在手机端随时随地无缝续聊电脑上的桌面端会话。

---

## 界面预览

![桌面端深色主界面](docs/screenshots/desktop-dark.png)

| 移动端 PWA（深色对话 / 浅色项目抽屉） | `/` 斜杠命令面板与实时状态（深色） |
| :---: | :---: |
| ![移动端 PWA 预览](docs/screenshots/mobile-pwa.png) | ![斜杠命令弹出菜单](docs/screenshots/desktop-slash.png) |

| 上下文与本地额度面板（深色） | 浅色主题与手机扫码登录 |
| :---: | :---: |
| ![上下文与额度面板](docs/screenshots/desktop-usage.png) | ![手机扫码登录弹窗](docs/screenshots/desktop-light-qr.png) |

| 新建项目弹窗（浅色） | Web 提问桥接模式切换（深色） |
| :---: | :---: |
| ![新建项目弹窗](docs/screenshots/desktop-new-project.png) | ![Web 提问桥接设置](docs/screenshots/desktop-bridge.png) |

---

## 核心特性

- **极低电脑端占用、事件驱动实时流与零第三方依赖**
  - 后端 100% 使用 Python 3.10+ 标准库，前端零外部 CDN，内置基于 CommonMark 逐行解析的围栏代码块渲染、离线语法高亮（支持 JSON / JSONC）与随正文自然折行的行内文件链接（自动行号去重）。
  - **Windows 原生文件监听 + 共享通知总线**：基于纯标准库 `ctypes` 接入 `ReadDirectoryChangesW`（`BrainChangeHub`），本地日志落盘 **< 10 ms** 毫秒级唤醒 SSE 与后台推送，空闲时零高频 `stat()` 轮询（macOS / Linux 自动无缝回退自适应轮询）。
  - **滑动窗口 SSE 增量补丁（`event: patch`）**：流式更新仅推送末尾变更的 1–2 条消息（完整支持满 `tail=40/240` 窗口左移与顶部平滑 DOM 摘除），长会话单帧体积缩小 **50× – 700×**；前端配合 `requestAnimationFrame` 帧合并、侧边栏 HTML 签名防重绘、搜索 180ms 防抖、切会话图片解码自动置底锁与 `localStorage` 瞬时冷启动水合，移动端加载更快、滚动更跟手。
  - **全链路 CPU / 内存 / 磁盘减负**：`transcript_full.jsonl` 与 Token 统计均采用 `seek` 增量追加解析并跳过非提问态大块 `GENERIC` 正文反序列化，自动裁剪超出 260 条的早年消息内存驻留；本地 Language Server 读接口采用 **IPv4 优先 + HTTP/1.1 Keep-Alive 连接池**（消除 Windows `localhost` IPv6 2 秒回退与 `TIME_WAIT` 抖动），列表轮询走轻量 `pageSize=12` 头部早停探测 + 45 秒周期全量校准 + `ETag / 304`，LS 波动时自动复用内存与磁盘快照（`ls_meta_cache.json`）绝不丢失项目分组；静态资源内存预压缩 + SHA-256 指纹（`?h=<8hex>`）与 `304`、安全图片 `private` 24 小时缓存、`web.log` 滚动轮转、Sidecar `events/` 目录 24 小时自动保洁，以及托管 `cloudflared` 默认注入 `GOMEMLIMIT=48MiB` + `GOGC=50`。
- **与桌面端 1:1 同步、项目管理与实时流**
  - 直接对接 `~/.gemini/config/projects/*.json` 与 `ConversationService`，按 **项目列表 + 独立会话** 紧凑分组，自动过滤内部子代理；LS 短暂超时或高负载时自动兜底复用健康快照，防止项目分组坍塌与标题回退。
  - 支持在 Web / 手机端直接 **新建项目**（默认工作区 `scratch` 自动建目录并可选 `git init`、绑定已有授权目录或创建纯会话分组），支持新建、**重命名**、置顶、归档、搜索会话以及在线预览会话产物文档（Artifacts）。
  - 通过 SSE 实时呈现交错输出、步骤耗时、本轮改动文件增删行统计与一键打包下载、自然比例图片消息卡片与大图灯箱、语义化 Toast 提示条；顶栏精简为 **上下文占用圆环**（缓存命中率、近 5 小时 / 今日 / 近 7 天消耗统计、离线读取 `agy-powertools` 剩余额度与重置倒计时，以及接近上限自动压缩提示）与 **`···` 更多菜单**。
- **`/` 斜杠命令弹出菜单**
  - 输入框敲 **`/`**（或手机端直接点底栏 `/` 按钮，**不会误拉起输入法**）即可弹出可筛选的斜杠命令菜单：自动发现内置工作流（`/plan`、`/grill-me`、`/goal`、`/schedule`、`/browser`、`/learn`）、当前项目技能（`.agents/skills/`）、用户自定义技能（`~/.gemini/config/skills/` 与 `~/.agents/skills/`）、官方内置技能（`/swarm`、`/run-workflow`、`/automation`、`/plugin` 等）与已启用插件技能；同时明确灰显标注并拦截仅桌面端宿主命令（`/compact`、`/boost`、`/teamwork`、`/btw`），防止误发浪费轮次。
- **Web 提问桥接（基于官方 `PreToolUse` Hook）**
  - 由于 Antigravity 官方 Sidecar 接口无法直接点击提交桌面端原生的 `ask_question` 弹窗，本项目内置官方 `PreToolUse` Hook（`ask_question_hook.py`），在右上角 **`···` → Web 提问桥接** 提供三档实时切换模式：
    - **智能按端识别（`web_active`，推荐）**：实时检测当前会话 `transcript.jsonl` 中本轮最新一条真实用户消息的来源——手机 Web 端发出的消息（含 Web 新建首轮）自动桥接为 Web 可直接点选提交的卡片；回到电脑桌面端在同一会话继续发消息时，**0 延迟立刻恢复桌面原生按钮弹窗**。
    - **始终开启（`always`）**：所有会话（含电脑桌面端发起的长任务）的 `ask_question` 均自动拦截并转为 Web 可提交卡片，适合出门挂机。
    - **关闭（`off`）**：禁用桥接 Hook，完全恢复桌面端原生弹窗。
- **模型选择与远程文件工作台**
  - 本机装有 `agy` CLI 时异步执行 `agy models` 实时同步账号模型并持久化缓存；**未安装 `agy` CLI 时自动回退内置的官方 Antigravity 2.0 完整 20 模型目录**（`Gemini 4 Neon / Carbon / Hydrogen`、`Claude Opus / Sonnet 5.5`、`Orchestrator`）及模型名自动美化，新建对话可记忆上次所选模型并清晰透传套餐不支持报错。
  - 支持受限授权目录的远程文件浏览（按修改时间 / 名称排序）、语法高亮只读预览、Diff 补丁按文件查看、**已修改文件单文件直接下载与整轮 `.zip` 一键打包下载**（支持在「文件已修改」卡片、文件预览抽屉与产物抽屉直接下载），重构底部 `+` 附件菜单（添加图片 / 上传文件 / 引用电脑文件）、64×64 图片上传进度卡片、客户端图片压缩、文本 Gzip 压缩上传与 **80 MB 分片断点重试上传**。
- **类原生移动端 PWA、扫码登录与后台推送提醒**
  - 支持 **跟随系统 / 浅色 / 深色** 三态循环切换，适配全手势右滑/左滑抽屉、虚拟键盘弹起底锚跟随、清爽不拥挤的移动端顶栏（`上下文 %` + `产物` + `···`）以及 iOS 主屏幕沉浸式全屏 PWA 模式。
  - **一次性扫码配对**：内置零外网依赖 SVG 二维码生成器，120 秒一次性临时配对码，手机扫码免输长口令登录并立即销毁。
  - **零依赖 Web Push 后台提醒**：内置 RFC 8291（`aes128gcm`）+ RFC 8292（VAPID ES256）推送引擎，任务跑完或遇到 `ask_question` 等待选择时自动推送锁屏/桌面通知，点击直达对应会话。
- **默认安全边界**
  - 默认仅绑定 `127.0.0.1` 回环地址。
  - 服务端可撤销随机会话表（30 天过期、退出即刻吊销、HTTPS 下自动 `Secure` Cookie）、写操作严格校验 `Origin` 与 `X-CSRF-Token` 及原子防爆破限流。
  - 远程文件访问与新建项目绑定目录均严格限定在 Antigravity 默认工作区（`~/.gemini/antigravity/scratch/`）与 `WEB_EXTRA_SHORTCUTS` 显式授权范围内，阻断系统/主目录/敏感目录越权、符号链接逃逸、UNC 路径及非图像文件同源 XSS。

---

## 与官方 Remote Control 的功能对比

**Antigravity Web** 定位为官方 [Antigravity Remote Control](https://antigravity.google/docs/remote-control)（`https://antigravity.google.com`）的 **自托管、国内免代理、极速移动端补充控制台**。由于本项目严格遵守官方公开 Sidecar 协议（`ConversationService`、`agentapi` 与官方 `hooks.json`），不侵入内部私有接口，两者各有优势与边界：

| 对比维度 | Antigravity Web（本项目） | 官方 Antigravity Remote Control |
| --- | --- | --- |
| **网络与代理要求** | ✅ **自托管免代理**：局域网、Tailscale 或自家 Cloudflare 隧道直连，国内手机秒开 | ⚠️ 需稳定访问 `antigravity.google.com`（Google 官方中继服务） |
| **认证与数据隐私** | ✅ 本地高熵口令 + 120 秒一次性扫码配对 + 可叠加 Cloudflare Access；流量只走自有隧道 | Google 账号 OAuth，经 Google Remote Control 中继 |
| **桌面端会话同步** | ✅ 1:1 实时 SSE 同步桌面端会话（`brain/` + `ConversationService`） | ✅ 原生实时同步桌面端与 CLI |
| **新建会话选择模型** | ✅ 完整 20 个官方模型可选（支持 `agy models` 同步或内置目录兜底） | ✅ 完整模型选择 |
| **已有会话中途切模型** | ❌ 官方 Sidecar 接口暂未开放（底栏点选其他模型会自动带入当前项目与草稿打开「新建会话」） | ✅ 支持在已有会话中随时切换 |
| **`ask_question` 交互提问** | ✅ **通过官方 `PreToolUse` Hook 桥接解决**：支持 `智能按端识别 / 始终开启 / 关闭` 三档，按当前发言端 0 延迟切换为 Web 可直接点选提交的非阻塞卡片或桌面原生弹窗 | ✅ 直接点击原生弹窗的 `Submit / Skip` |
| **斜杠命令与 `/compact`** | ✅ **内置 `/` 弹出命令菜单**（全部自定义/插件/内置 Skill + `/plan`、`/grill-me`、`/goal`、`/schedule`、`/browser`、`/learn`）；❌ 宿主底层命令 `/compact`、`/boost`、`/teamwork`、`/btw` 暂不支持（上下文接近上限时桌面端会自动原地压缩） | ✅ 原生原地 `/compact` 及全部 UI 斜杠命令 |
| **工具权限审批 / 中止任务** | ❌ 官方 Sidecar 接口未暴露交互审批与取消（建议配合桌面端 Auto / Turbo 权限策略） | ✅ 原生支持 Allow / Deny 审批与 Stop 中止 |
| **语音输入** | ❌ 无内置语音（可直接使用手机系统输入法语音听写） | ✅ 内置语音模式 |
| **电脑文件浏览与大文件上传** | ✅ 授权目录浏览、代码语法高亮预览、按文件看 Diff、80 MB 分片断点上传与图片压缩 | 基础文件引用与附件上传 |
| **离线上下文与用量面板** | ✅ 上下文占比圆环、近 5 小时 / 今日 / 近 7 天离线 Token 统计、可选读取本地 `agy-powertools` 额度池 | 基础额度查看 |
| **移动端 PWA 与推送** | ✅ 零 CDN 轻量 PWA + 自托管 RFC 8291/8292 Web Push 锁屏通知 | ✅ 官方 Web 应用与推送通知 |

> **推荐搭配用法**：日常手机随时续聊、看进度、传图与看文件首选 **Antigravity Web**（将「Web 提问桥接」设为 **智能按端识别** 或出门时切 **始终开启**）；仅在需要“已有会话中途换模型”或“手动执行原地 `/compact`”时切回桌面端或官方 Remote Control。

---

## `/` 斜杠命令支持清单

在输入框输入 **`/`**（或手机端直接点击底栏 **`/`** 按钮，不拉起键盘）可唤出斜杠命令联想菜单。受限于 Antigravity 公开 Sidecar 协议边界，当前支持与不支持的命令明确划分如下：

### ✅ 当前支持（Web 端可直接使用）

| 分类 | 支持的命令 | 实现机制说明 |
| --- | --- | --- |
| **内置工作流命令** | `/plan`、`/grill-me`、`/goal`、`/schedule`、`/browser`、`/learn` | 服务端自动展开为对应的结构化工作流指令（气泡中仅显示简洁 `/命令` 标签），直接驱动 Antigravity 内置工具（`schedule`、`browser` 子代理、产物文档等）。 |
| **项目与用户自定义 Skill** | 自动扫描 `<项目目录>/.agents/skills/*/SKILL.md`、`~/.gemini/config/skills/*/SKILL.md`、`~/.agents/skills/*/SKILL.md` | 解析 `SKILL.md` 的 YAML frontmatter（自动跳过 `disable-slash-command: true`），服务端展开引导 Agent 读取对应 `SKILL.md` 并严格按流程执行。 |
| **官方内置与已启用插件 Skill** | `/swarm`、`/run-workflow`、`/automation`、`/plugin`、`/antigravity-guide`、`/agy-customizations`、`/generative_ui`、`/mcp-app-development`，以及 `~/.gemini/config/plugins/*/skills/` 下所有已启用插件技能 | 与自定义 Skill 一致自动发现与展开；在 `~/.gemini/config/config.json` 中被禁用的插件会自动排除。 |

### ❌ 当前不支持（需使用桌面端或官方 Remote Control）

| 命令 | 不支持原因 | 替代建议 |
| --- | --- | --- |
| **`/compact`** | 原地压缩依赖桌面端私有接口改写底层历史为 `<CONTEXT_SUMMARY>`，官方 Sidecar 的 `agentapi send-message` 仅投递队列消息，无法触发宿主原地压缩。 | 留在原会话继续聊即可——接近上下文上限时桌面端会**自动原地压缩**；如需提前手动压缩，请切回桌面端或官方 Remote Control（Web 端已自动拦截 `/compact` 防止误发）。 |
| **`/boost`**、**`/teamwork`** | 需要桌面端宿主在调用前切入内部专有多代理编排器与付费配额路由。 | 请在桌面端或官方 Remote Control 触发。 |
| **`/btw`** | 需要宿主开启不写入主对话历史的隐藏只读旁路分支。 | 请在桌面端或官方 Remote Control 触发。 |
| **CLI 终端界面命令**（`/diff`、`/context`、`/resume`、`/model`、`/effort`、`/permissions`、`/clear`、`/voice`） | 属于 `agy` 命令行 TUI 专属界面指令。 | 直接使用 Antigravity Web 原生界面功能（改动文件 Diff 查看器、顶栏上下文占用圆环、侧边栏会话列表、新建对话模型选择器）。 |

---

## 依赖说明与本机集成清单

本项目**不需要执行 `pip install` 或 `npm install`**（纯 Python 标准库 + 原生前端），但依赖以下运行环境与可选组件；所有可选依赖在缺失时都会优雅降级，不影响主功能运行：

| 组件 / 集成项 | 是否必需 | 作用与写入位置说明 | 未安装 / 关闭时的表现 |
| --- | :---: | --- | --- |
| **Google Antigravity 2.0 桌面端** | **必需** | 托管 Sidecar 进程，注入 `ConversationService`（`ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN`）与 `agentapi`，并在 `~/.gemini/antigravity/brain/` 生成会话日志。 | 无法作为 Sidecar 双向发送消息（单独运行仅能只读浏览历史日志）。 |
| **Python 3.10+** | **必需** | 运行 `server.py`、`webpush.py` 与 `ask_question_hook.py`（零第三方库）。 | 安装脚本检测到版本低于 3.10 会中止安装。 |
| **官方 `PreToolUse` Hook（`ask_question_hook.py`）** | 可选（强烈推荐） | 解决 Web 端无法提交 `ask_question` 弹窗的卡点。在 Web 端开启 `智能按端识别` 或 `始终开启` 时，后端会自动安全合并写入 **`~/.gemini/config/hooks.json`** 中的 `"antigravity-web-ask-question"` 键（**保留你已有的其他 Hook**），并将模式与近期 Web 新建/活跃会话记录保存在 `~/.gemini/antigravity/sidecar_data/antigravity-web/data/question_bridge.json`。 | 默认安装时为 `关闭`，不启用拦截；提问保持原版桌面弹窗，需在桌面端或官方 Remote Control 确认。 |
| **Antigravity CLI（`agy`）** | 可选 | 后台异步调用 `agy models` 实时同步当前账号套餐可用模型，并持久化缓存至 `data/models_cache.json`。 | **不装 `agy` 也可正常选模型**：自动使用内置的官方 Antigravity 2.0 完整 20 模型目录并美化模型名称。 |
| **`cloudflared`** | 可选 | 当 `.env` 开启 `WEB_ENABLE_TUNNEL=true` 时由 Sidecar 自动托管隧道，提供公网 HTTPS 远程访问（支持 Named Tunnel 与 Quick Tunnel）。 | 仅本机 / 局域网 / Tailscale / 自建反代访问时无需安装。 |
| **系统 `curl`** | 可选 | 供 `webpush.py` 在向 Apple iOS Web Push 网关推送时作为 HTTP/2 TLS 兜底通道（规避部分 Python OpenSSL 环境握手差异）。 | 标准浏览器推送优先走 Python `urllib`；Web Push 本身亦为可选功能。 |
| **`git`** | 可选 | 仅在「新建项目」弹窗勾选 **「同时初始化 Git 仓库（`git init`）」** 时调用。 | 未安装 `git` 时仍可正常新建项目目录与项目配置，仅跳过 `git init`。 |
| **`agy-powertools` 插件** | 可选 | 纯离线读取 `~/.gemini/antigravity/plugin_data/agy-powertools/quota-samples.json`，在用量面板展示 5 小时 / 周剩余额度与重置倒计时。 | 未安装时自动隐藏额度区块，本地 Token 消耗与上下文占比统计完全不受影响。 |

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

### 开启 Web 提问桥接（`ask_question` 手机端直接提交）

1. 在 Web 端右上角点击 **`···` → Web 提问桥接**；
2. 按使用场景选择模式（实时生效，无需重启 Sidecar 或桌面端）：
   - **智能按端识别（`web_active`，推荐）**：实时判断当前这一轮由哪端发起——手机 Web 端发出的消息自动转为 Web 可提交卡片；回到电脑桌面端在同一会话继续发言时，下一秒立刻恢复桌面原生弹窗，无需等待超时。
   - **始终开启（`always`）**：适合出门前或挂机场景——即使是电脑上发起的长任务，中途弹出提问也能在手机 Web 端直接点选继续，彻底告别卡死。
   - **关闭（`off`）**：在 `~/.gemini/config/hooks.json` 中禁用桥接 Hook，恢复纯桌面原生弹窗。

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
| `CLOUDFLARE_GOMEMLIMIT` | `48MiB` | 可选：注入托管 `cloudflared` 进程的 Go 内存软上限，抑制长期转发流量时的堆膨胀 |
| `CLOUDFLARE_GOGC` | `50` | 可选：注入托管 `cloudflared` 进程的 Go GC 触发比例 |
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
├── ask_question_hook.py     # 官方 PreToolUse Hook：将 ask_question 桥接为 Web 非阻塞卡片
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
