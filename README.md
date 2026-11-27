# Antigravity Web

轻量、极速、零第三方依赖的 **Google Antigravity 2.0** 桌面端 Web / 手机 PWA 远程控制台 Sidecar。

无需外部 CDN，使用纯 Python 标准库与原生前端实现，直接挂载为 Antigravity 2.0 原生 Sidecar：局域网秒开，亦可配合你自己的 Tailscale 或 Cloudflare Tunnel 在手机端免代理随时随地无缝续聊电脑上的桌面端会话。

## 核心特性

- **零依赖极速架构**：后端 100% Python 标准库，前端零外网 CDN（内置离线语法高亮与 Markdown 渲染），手机端毫秒级加载。
- **与桌面端 1:1 同步**：
  - 侧边栏直接读取 `~/.gemini/config/projects/*.json` 与官方 `ConversationService`，按**项目列表 + 独立会话列表**紧凑单行分组，自动过滤子代理，仅留主会话。
  - 支持在指定项目下直接 `+` 新建会话，支持置顶、归档与归档筛选，实时同步电脑桌面端。
  - 支持在顶部直接预览当前会话生成的产物文档（Artifacts）。
- **Cool Obsidian 质感双主题 UI**：
  - 对齐官方暗夜黑曜石视觉体系（同时提供浅色主题一键切换）：同心圆角双层嵌套悬浮输入槽框、冰雾蓝行内代码、无底框文件链接芯片、纯文字折叠思考与工具执行步骤、顶栏滚动羽化渐隐遮罩。
  - 深度适配 iPhone 主屏幕 PWA 全屏模式（无黑边纯白满幅主屏幕图标、安全区与虚拟键盘精准贴底）。
- **附件上传与电脑本地目录引用**：
  - 左下角 `+` 支持从手机/浏览器上传图片与文件至当前会话 `.user_uploaded/` 目录（支持图片缩略图与点击全屏灯箱预览），也可远程只读浏览电脑本地项目目录与磁盘路径直接引用。
  - 左下角实时展示当前会话模型，并提供本机全部可用模型下拉选择。
- **安全防护**：
  - 口令认证 + 30 天 `HttpOnly` Cookie 免登录 + IP 失败限流防爆破（5 次错误自动锁定 5 分钟）+ 路径穿越防护。

## 快速部署

### 1. 安装为 Antigravity 2.0 Sidecar

**Windows（PowerShell）**：

```powershell
git clone https://github.com/Anc9/antigravity-web.git
cd antigravity-web
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

**macOS / Linux**：

```bash
git clone https://github.com/Anc9/antigravity-web.git
cd antigravity-web
chmod +x install.sh && ./install.sh
```

脚本会自动将程序部署到 `~/.gemini/config/sidecars/antigravity-web/`，生成适配本机 Python 路径的 `sidecar.json`，并在首次安装时自动生成包含随机强口令的 `.env`。

### 2. 在桌面端启用 Sidecar

1. 打开 **Google Antigravity 2.0** 桌面端；
2. 访问 `sidecar://dashboard`；
3. 找到 **`Antigravity Web`** 并开启开关；
4. 浏览器打开 `http://127.0.0.1:18788`，输入 `.env` 中的 `WEB_ACCESS_TOKEN` 即可使用。

## 配置说明（`.env`）

完整模板见 [.env.example](.env.example)，主要字段如下：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `WEB_HOST` | `0.0.0.0` | 监听地址（仅本机使用可改为 `127.0.0.1`） |
| `WEB_PORT` | `18788` | 本地 HTTP 服务端口 |
| `WEB_ACCESS_TOKEN` | 自动随机生成 | 登录口令，建议设置为自己的强口令 |
| `WEB_EXTRA_SHORTCUTS` | 空 | 本地文件浏览器额外快捷目录，多个路径用 `;` 分隔 |
| `WEB_ENABLE_TUNNEL` | `false` | 是否由 Sidecar 自动托管 `cloudflared` 隧道 |
| `CLOUDFLARE_TUNNEL_TOKEN` | 空 | 填入你自己的 Cloudflare Named Tunnel Token 后自动绑定固定域名 |
| `WEB_LOG_LEVEL` | `INFO` | 日志级别 |

## 手机端外网访问（可选）

本仓库不包含任何预置域名、隧道 Token 或二进制程序，你可以按需选用任意内网穿透方式指向 `http://127.0.0.1:18788`：

### 方案 A：Cloudflare Tunnel 免费固定域名（推荐，手机免开代理）

1. 准备一个托管在 Cloudflare 的个人域名；
2. 登录 Cloudflare One 控制台，进入 **Networks → Tunnels → Create a tunnel（Cloudflared）**；
3. 在 **Published application routes** 中添加子域名（如 `your-subdomain.example.com`），目标服务填写 `http://127.0.0.1:18788`；
4. 下载对应平台的 `cloudflared` 到系统 `PATH`（或放到 Sidecar 目录下的 `bin/cloudflared.exe` / `bin/cloudflared`）；
5. 在本地 `.env` 中填入：
   ```dotenv
   WEB_ENABLE_TUNNEL=true
   CLOUDFLARE_TUNNEL_TOKEN=<你的_Tunnel_Token>
   ```
6. 在 `sidecar://dashboard` 重启 `Antigravity Web` 即可自动常驻托管。
7. 手机 Safari / Chrome 打开你配置的域名登录后，点击分享菜单选择 **「添加到主屏幕」**，即可获得类原生全屏 PWA 体验。

### 方案 B：Tailscale / 局域网直连

无需开启隧道，手机与电脑处于同一局域网或同一 Tailscale 网络时，直接访问 `http://<电脑IP>:18788` 即可。

## 目录结构

```text
antigravity-web/
├── server.py               # 纯标准库 HTTP 后端 + ConversationService / agentapi 桥接
├── static/
│   ├── index.html          # PWA 单页入口
│   ├── style.css           # Cool Obsidian 双主题与移动端安全区样式
│   ├── app.js              # 前端交互、项目侧边栏、离线高亮与文件上传
│   ├── manifest.json       # PWA 清单
│   ├── icon.png            # 浏览器标签页图标
│   ├── apple-touch-icon.png# iOS 无黑边纯白满幅主屏幕图标
│   └── icon.svg            # 兜底矢量图标
├── .env.example            # 配置模板（不含任何敏感信息）
├── sidecar.example.json    # Sidecar 配置模板
├── install.ps1             # Windows 一键部署脚本
├── install.sh              # macOS / Linux 一键部署脚本
├── .gitignore
├── LICENSE
└── README.md
```

## 安全提示

- 请务必在 `.env` 中使用足够复杂的 `WEB_ACCESS_TOKEN`，切勿将 `.env` 与 `sidecar.json` 提交至任何代码仓库。
- 若使用公网隧道，建议在 Cloudflare Zero Trust 中额外叠加 Access 认证策略，为本机文件浏览与会话操作提供双重保护。

## License

MIT
