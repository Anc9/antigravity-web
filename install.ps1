# Windows 一键部署为 Google Antigravity 2.0 Sidecar
# 用法：powershell -ExecutionPolicy Bypass -File .\install.ps1

$ErrorActionPreference = "Stop"

$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$TargetDir = Join-Path $env:USERPROFILE ".gemini\config\sidecars\antigravity-web"

# 自动查找本机 Python 3 可执行文件
$PythonExe = (Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
if (-not $PythonExe) {
    $PythonExe = (Get-Command python3 -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
}
if (-not $PythonExe) {
    Write-Error "未在 PATH 中找到 python，请先安装 Python 3.10+ 或手动填写 sidecar.json 中的 command。"
}

Write-Host "目标 Sidecar 目录: $TargetDir" -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $TargetDir "static") | Out-Null

# 复制程序与静态资源（绝不覆盖用户已有的 .env）
Copy-Item -Force (Join-Path $RepoDir "server.py") (Join-Path $TargetDir "server.py")
Copy-Item -Force (Join-Path $RepoDir ".env.example") (Join-Path $TargetDir ".env.example")
Copy-Item -Force -Recurse (Join-Path $RepoDir "static\*") (Join-Path $TargetDir "static\")

# 生成贴合本机路径的 sidecar.json
$SidecarObj = [ordered]@{
    command        = $PythonExe
    args           = @((Join-Path $TargetDir "server.py"))
    env            = [ordered]@{
        PYTHONUTF8       = "1"
        PYTHONUNBUFFERED = "1"
    }
    restart_policy = "always"
    display_name   = "Antigravity Web"
    description    = "轻量极速本地 Web 控制台（适配手机 PWA、局域网与自建隧道），实时同步操作 Google Antigravity 2.0 桌面端全部主会话。"
}
$SidecarJson = $SidecarObj | ConvertTo-Json -Depth 4
[System.IO.File]::WriteAllText((Join-Path $TargetDir "sidecar.json"), $SidecarJson, (New-Object System.Text.UTF8Encoding($false)))

# 首次安装自动生成含随机强口令的 .env
$EnvPath = Join-Path $TargetDir ".env"
if (-not (Test-Path $EnvPath)) {
    $Bytes = New-Object byte[] 12
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($Bytes)
    $RandToken = "agy-" + ([Convert]::ToBase64String($Bytes) -replace '\+', '-' -replace '/', '_' -replace '=', '')
    $EnvContent = (Get-Content -Raw -Encoding UTF8 (Join-Path $RepoDir ".env.example")) -replace "change-me-to-a-strong-token", $RandToken
    [System.IO.File]::WriteAllText($EnvPath, $EnvContent, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "已生成初始配置 .env，随机访问口令为: $RandToken" -ForegroundColor Green
} else {
    Write-Host "检测到已有 .env，已保留你的原配置与口令。" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "部署完成！请打开 Google Antigravity 桌面端访问 sidecar://dashboard 启用（或重启）Antigravity Web。" -ForegroundColor Green
Write-Host "默认本机访问地址: http://127.0.0.1:18788" -ForegroundColor Cyan
