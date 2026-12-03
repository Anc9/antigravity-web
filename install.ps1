# Windows 一键部署为 Google Antigravity 2.0 Sidecar
# 用法：powershell -ExecutionPolicy Bypass -File .\install.ps1

$ErrorActionPreference = "Stop"

$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$TargetDir = Join-Path $env:USERPROFILE ".gemini\config\sidecars\antigravity-web"

# 自动查找本机可用 Python 3.10+ 可执行文件
$PythonExe = (Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
if (-not $PythonExe) {
    $PythonExe = (Get-Command python3 -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
}
if (-not $PythonExe) {
    Write-Error "未在 PATH 中找到 python，请先安装 Python 3.10+。"
}

& $PythonExe -c "import sys; assert sys.version_info >= (3, 10)" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Error "检测到的 Python 版本低于 3.10（$PythonExe），请升级至 Python 3.10+ 后重试。"
}

# 先做语法校验再覆盖部署，避免中途失败留下半安装状态
& $PythonExe -m py_compile (Join-Path $RepoDir "server.py") (Join-Path $RepoDir "webpush.py") (Join-Path $RepoDir "ask_question_hook.py")
if ($LASTEXITCODE -ne 0) {
    Write-Error "server.py / webpush.py / ask_question_hook.py 语法校验未通过，已中止安装。"
}

Write-Host "目标 Sidecar 目录: $TargetDir" -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $TargetDir "static") | Out-Null

# 复制程序与静态资源（绝不覆盖用户已有的 .env 与手工维护的 sidecar.json）
Copy-Item -Force (Join-Path $RepoDir "server.py") (Join-Path $TargetDir "server.py")
Copy-Item -Force (Join-Path $RepoDir "webpush.py") (Join-Path $TargetDir "webpush.py")
Copy-Item -Force (Join-Path $RepoDir "ask_question_hook.py") (Join-Path $TargetDir "ask_question_hook.py")
Copy-Item -Force (Join-Path $RepoDir ".env.example") (Join-Path $TargetDir ".env.example")
Copy-Item -Force -Recurse (Join-Path $RepoDir "static\*") (Join-Path $TargetDir "static\")

$SidecarPath = Join-Path $TargetDir "sidecar.json"
if (-not (Test-Path $SidecarPath)) {
    $SidecarObj = [ordered]@{
        command        = $PythonExe
        args           = @((Join-Path $TargetDir "server.py"))
        env            = [ordered]@{
            PYTHONUTF8       = "1"
            PYTHONUNBUFFERED = "1"
        }
        restart_policy = "always"
        display_name   = "Antigravity Web"
        description    = "轻量极速本地 Web 控制台（适配手机 PWA、本地与自建隧道），实时同步操作 Google Antigravity 2.0 桌面端主会话。"
    }
    $SidecarJson = $SidecarObj | ConvertTo-Json -Depth 4
    [System.IO.File]::WriteAllText($SidecarPath, $SidecarJson, (New-Object System.Text.UTF8Encoding($false)))
} else {
    Write-Host "检测到已有 sidecar.json，已保留你的自定义启动配置。" -ForegroundColor Yellow
}

# 首次安装自动生成含随机高熵强口令的 .env（不在终端明文回显口令）
$EnvPath = Join-Path $TargetDir ".env"
if (-not (Test-Path $EnvPath)) {
    $Bytes = New-Object byte[] 18
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($Bytes)
    $RandToken = "agy-" + ([Convert]::ToBase64String($Bytes) -replace '\+', '-' -replace '/', '_' -replace '=', '')
    $EnvContent = (Get-Content -Raw -Encoding UTF8 (Join-Path $RepoDir ".env.example")) -replace "change-me-to-a-strong-token", $RandToken
    [System.IO.File]::WriteAllText($EnvPath, $EnvContent, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "已生成初始配置 .env（含随机高熵访问口令，请自行打开 $EnvPath 查看 WEB_ACCESS_TOKEN）。" -ForegroundColor Green
} else {
    Write-Host "检测到已有 .env，已保留你的原配置与口令。" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "部署完成！请打开 Google Antigravity 桌面端访问 sidecar://dashboard 启用（或重启）Antigravity Web。" -ForegroundColor Green
Write-Host "默认本机访问地址: http://127.0.0.1:18788" -ForegroundColor Cyan
