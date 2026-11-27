#!/usr/bin/env bash
# macOS / Linux 一键部署为 Google Antigravity 2.0 Sidecar
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${HOME}/.gemini/config/sidecars/antigravity-web"
PYTHON_BIN="$(command -v python3 || command -v python || true)"

if [ -z "${PYTHON_BIN}" ]; then
  echo "未找到 python3，请先安装 Python 3.10+" >&2
  exit 1
fi

mkdir -p "${TARGET_DIR}/static"
cp -f "${REPO_DIR}/server.py" "${TARGET_DIR}/server.py"
cp -f "${REPO_DIR}/.env.example" "${TARGET_DIR}/.env.example"
cp -Rf "${REPO_DIR}/static/." "${TARGET_DIR}/static/"

cat > "${TARGET_DIR}/sidecar.json" <<EOF
{
  "command": "${PYTHON_BIN}",
  "args": [
    "${TARGET_DIR}/server.py"
  ],
  "env": {
    "PYTHONUTF8": "1",
    "PYTHONUNBUFFERED": "1"
  },
  "restart_policy": "always",
  "display_name": "Antigravity Web",
  "description": "轻量极速本地 Web 控制台（适配手机 PWA、局域网与自建隧道），实时同步操作 Google Antigravity 2.0 桌面端全部主会话。"
}
EOF

if [ ! -f "${TARGET_DIR}/.env" ]; then
  RAND_TOKEN="agy-$("${PYTHON_BIN}" -c 'import secrets; print(secrets.token_urlsafe(12))')"
  sed "s/change-me-to-a-strong-token/${RAND_TOKEN}/g" "${REPO_DIR}/.env.example" > "${TARGET_DIR}/.env"
  echo "已生成初始配置 ${TARGET_DIR}/.env，随机访问口令: ${RAND_TOKEN}"
else
  echo "检测到已有 .env，已保留原配置。"
fi

echo "部署完成！请在 Google Antigravity 桌面端打开 sidecar://dashboard 启用 Antigravity Web。"
echo "默认本机访问地址: http://127.0.0.1:18788"
