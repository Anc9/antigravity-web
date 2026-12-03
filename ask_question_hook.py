# -*- coding: utf-8 -*-
"""
Google Antigravity 2.0 官方 PreToolUse Hook：Web 提问桥接器。

当用户在 Antigravity Web 控制台开启「Web 提问桥接」后，本脚本会在 Agent
即将弹出仅限桌面端点击的 `ask_question` 交互弹窗前被官方 Hook 引擎调用：
- mode == "off"：直接放行（{"decision": "allow"}），保持原版桌面弹窗；
- mode == "web_active"：仅当该会话最近在 Web 端有过发消息/创建/上传活动时拦截；
- mode == "always"：始终拦截并转为非阻塞文本回复 + Web 端可直接点选提交的交互卡片。

所有异常均 fail-open 返回 allow，绝不影响桌面端正常运行。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

BRIDGE_STATE_FILE = (
    Path.home()
    / ".gemini"
    / "antigravity"
    / "sidecar_data"
    / "antigravity-web"
    / "data"
    / "question_bridge.json"
)
DEFAULT_ACTIVE_TTL_SEC = 1800

DENY_REASON = (
    "[AGY_WEB_BRIDGE] The user is currently operating via Antigravity Web remote console "
    "where desktop-only ask_question popups cannot be submitted. "
    "Do NOT call ask_question again in this turn. "
    "Instead, briefly list the exact questions and numbered options in plain Markdown text "
    "(marking any recommended option) and end your turn immediately so the user can submit "
    "their choice from the Web interactive card or reply directly."
)


def _allow() -> None:
    sys.stdout.write(json.dumps({"decision": "allow"}, ensure_ascii=False))
    sys.stdout.flush()


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            _allow()
            return 0

        tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        tool_name = str(tool_call.get("name") or "").strip()
        if tool_name and tool_name != "ask_question":
            _allow()
            return 0

        if not BRIDGE_STATE_FILE.is_file():
            _allow()
            return 0

        cfg = json.loads(BRIDGE_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            _allow()
            return 0

        mode = str(cfg.get("mode") or "off").strip().lower()
        if mode == "off":
            _allow()
            return 0

        should_intercept = False
        if mode == "always":
            should_intercept = True
        elif mode == "web_active":
            conv_id = str(payload.get("conversationId") or "").strip()
            ttl = int(cfg.get("web_active_ttl_sec") or DEFAULT_ACTIVE_TTL_SEC)
            active_convs = cfg.get("active_convs") if isinstance(cfg.get("active_convs"), dict) else {}
            last_ts = float(active_convs.get(conv_id) or 0.0) if conv_id else 0.0
            if last_ts > 0 and (time.time() - last_ts) <= max(60, ttl):
                should_intercept = True

        if should_intercept:
            sys.stdout.write(
                json.dumps({"decision": "deny", "reason": DENY_REASON}, ensure_ascii=False)
            )
            sys.stdout.flush()
            return 0

        _allow()
        return 0
    except Exception:
        _allow()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
