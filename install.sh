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

# 校验 Python 版本 >= 3.10 且可执行
if ! "${PYTHON_BIN}" -c 'import sys; assert sys.version_info >= (3, 10)' 2>/dev/null; then
  echo "检测到的 Python 版本低于 3.10（${PYTHON_BIN}），请升级后重试。" >&2
  exit 1
fi

# 暂存升级避免中途失败留下半安装状态
STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "${STAGE_DIR}"' EXIT
mkdir -p "${STAGE_DIR}/static"
cp -f "${REPO_DIR}/server.py" "${STAGE_DIR}/server.py"
cp -f "${REPO_DIR}/webpush.py" "${STAGE_DIR}/webpush.py"
cp -f "${REPO_DIR}/ask_question_hook.py" "${STAGE_DIR}/ask_question_hook.py"
cp -f "${REPO_DIR}/.env.example" "${STAGE_DIR}/.env.example"
cp -Rf "${REPO_DIR}/static/." "${STAGE_DIR}/static/"
"${PYTHON_BIN}" -m py_compile "${STAGE_DIR}/server.py" "${STAGE_DIR}/webpush.py" "${STAGE_DIR}/ask_question_hook.py"

mkdir -p "${TARGET_DIR}/static"
cp -f "${STAGE_DIR}/server.py" "${TARGET_DIR}/server.py"
cp -f "${STAGE_DIR}/webpush.py" "${TARGET_DIR}/webpush.py"
cp -f "${STAGE_DIR}/ask_question_hook.py" "${TARGET_DIR}/ask_question_hook.py"
cp -f "${STAGE_DIR}/.env.example" "${TARGET_DIR}/.env.example"
cp -Rf "${STAGE_DIR}/static/." "${TARGET_DIR}/static/"

# 已存在 sidecar.json 时保留用户手工配置；首次安装使用 Python 安全序列化 JSON
if [ ! -f "${TARGET_DIR}/sidecar.json" ]; then
  "${PYTHON_BIN}" - "${PYTHON_BIN}" "${TARGET_DIR}" <<'PY'
import json, pathlib, sys
py_bin, target_dir = sys.argv[1], sys.argv[2]
cfg = {
    "command": py_bin,
    "args": [str(pathlib.Path(target_dir) / "server.py")],
    "env": {"PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"},
    "restart_policy": "always",
    "display_name": "Antigravity Web",
    "description": "轻量极速本地 Web 控制台（适配手机 PWA、本地与自建隧道），实时同步操作 Google Antigravity 2.0 桌面端主会话。",
}
pathlib.Path(target_dir, "sidecar.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
else
  echo "检测到已有 sidecar.json，已保留你的自定义启动配置。"
fi

# 首次安装以受限权限 0600 创建 .env，不在终端明文回显口令
if [ ! -f "${TARGET_DIR}/.env" ]; then
  (
    umask 077
    "${PYTHON_BIN}" - "${REPO_DIR}/.env.example" "${TARGET_DIR}/.env" <<'PY'
import pathlib, secrets, sys
src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
tok = "agy-" + secrets.token_urlsafe(18)
txt = src.read_text(encoding="utf-8").replace("change-me-to-a-strong-token", tok)
dst.write_text(txt, encoding="utf-8")
PY
  )
  chmod 600 "${TARGET_DIR}/.env"
  echo "已生成受限权限初始配置 ${TARGET_DIR}/.env（含自动随机强口令，请自行打开 .env 查看 WEB_ACCESS_TOKEN）。"
else
  echo "检测到已有 .env，已保留原配置。"
fi

echo "部署完成！请在 Google Antigravity 桌面端打开 sidecar://dashboard 启用（或重启）Antigravity Web。"
echo "默认本机访问地址: http://127.0.0.1:18788"
