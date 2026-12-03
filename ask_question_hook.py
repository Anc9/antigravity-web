# -*- coding: utf-8 -*-
"""
Google Antigravity 2.0 官方 PreToolUse Hook：Web 提问桥接器。

当用户在 Antigravity Web 控制台开启「Web 提问桥接」后，本脚本会在 Agent
即将弹出仅限桌面端点击的 `ask_question` 交互弹窗前被官方 Hook 引擎调用：
- mode == "off"：直接放行（{"decision": "allow"}），保持原版桌面弹窗；
- mode == "web_active"（智能按本轮来源实时识别，0 延迟）：
  检查当前会话 transcript 中最新一条真实用户消息的来源：
  * 若本轮来自 Web 端（`agentapi send-message` 记为 `SYSTEM_MESSAGE` 且 `sender=system`，
    或由 Web 端新建会话的首条消息 `step_index == 0`），立即拦截并转为 Web 可提交卡片；
  * 若本轮来自桌面端（`USER_INPUT`），立刻放行弹出桌面端原生按钮弹窗，无需等待超时！
- mode == "always"：始终拦截并转为非阻塞文本回复 + Web 端可直接点选提交的交互卡片。

所有异常均 fail-open 返回 allow，绝不影响桌面端正常运行。
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional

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
TAIL_READ_BYTES = 512 * 1024

MSG_TAG_RE = re.compile(
    r"\[Message\][^\n]*?content=(.*?)(?:\s*</SYSTEM_MESSAGE>|\s*$)", re.DOTALL
)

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


def _is_external_web_system_msg(raw: str) -> bool:
    """与 server.py 的 extract_external_system_user_msg 对齐，精准识别 agentapi 外部消息。"""
    if not raw or "sender=system" not in raw:
        return False
    if (
        "Reminder: work efficiently" in raw
        or "finished with result:" in raw
        or "was canceled with result:" in raw
    ):
        return False
    m = MSG_TAG_RE.search(raw)
    return bool(m and m.group(1).strip())


def _scan_lines_for_latest_turn(lines: list[str]) -> Optional[tuple[str, int]]:
    """
    倒序扫描 JSONL 行，定位最新一条真实用户发言的来源：
    - ("web_msg", step_index)：通过 agentapi send-message 发入的 Web 消息
    - ("user_input", step_index)：原生 USER_INPUT（桌面端发言，或 Web 新建会话的第 0 步）
    """
    for raw_ln in reversed(lines):
        ln = raw_ln.strip()
        if not ln or ln[0] != "{":
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        rtype = obj.get("type")
        if rtype == "USER_INPUT":
            content = str(obj.get("content") or "").strip()
            if content:
                return ("user_input", int(obj.get("step_index") or 0))
        elif rtype == "SYSTEM_MESSAGE":
            content = str(obj.get("content") or "")
            if _is_external_web_system_msg(content):
                return ("web_msg", int(obj.get("step_index") or 0))
    return None


def _detect_latest_turn_source(payload: dict[str, Any]) -> Optional[tuple[str, int]]:
    """读取当前会话 transcript 尾部（必要时回退全文），0 延迟判断本轮由哪端发起。"""
    tpath_raw = str(payload.get("transcriptPath") or "").strip()
    candidates: list[Path] = []
    if tpath_raw:
        candidates.append(Path(tpath_raw))
    conv_id = str(payload.get("conversationId") or "").strip()
    if conv_id:
        base = Path.home() / ".gemini" / "antigravity" / "brain" / conv_id / ".system_generated" / "logs"
        candidates.append(base / "transcript.jsonl")
        candidates.append(base / "transcript_full.jsonl")

    target: Optional[Path] = None
    for cand in candidates:
        try:
            if cand.is_file():
                target = cand
                break
        except OSError:
            continue
    if target is None:
        return None

    try:
        size = target.stat().st_size
        with open(target, "rb") as f:
            if size > TAIL_READ_BYTES:
                f.seek(size - TAIL_READ_BYTES)
                chunk = f.read().decode("utf-8", errors="replace")
                lines = chunk.splitlines()[1:]  # 丢弃可能截断的首行
                found = _scan_lines_for_latest_turn(lines)
                if found is not None:
                    return found
                f.seek(0)
            full_text = f.read().decode("utf-8", errors="replace")
            return _scan_lines_for_latest_turn(full_text.splitlines())
    except OSError:
        return None


def should_intercept_request(payload: dict[str, Any], cfg: dict[str, Any]) -> bool:
    """根据桥接模式与本轮消息来源决定是否拦截 ask_question。"""
    mode = str(cfg.get("mode") or "off").strip().lower()
    if mode == "off":
        return False
    if mode == "always":
        return True
    if mode != "web_active":
        return False

    conv_id = str(payload.get("conversationId") or "").strip()
    web_created = cfg.get("web_created_convs") if isinstance(cfg.get("web_created_convs"), dict) else {}
    latest = _detect_latest_turn_source(payload)
    if latest is not None:
        kind, step_idx = latest
        if kind == "web_msg":
            return True
        if kind == "user_input":
            # 第 0 步仅当该会话确由 Web 端创建时才桥接；任意桌面端发出的发言（含回到桌面端续聊）立刻放行原生弹窗
            return bool(step_idx == 0 and conv_id and conv_id in web_created)

    # 仅在 transcript 暂不可读时回退近期活跃时间窗
    ttl = int(cfg.get("web_active_ttl_sec") or DEFAULT_ACTIVE_TTL_SEC)
    active_convs = cfg.get("active_convs") if isinstance(cfg.get("active_convs"), dict) else {}
    last_ts = float(active_convs.get(conv_id) or 0.0) if conv_id else 0.0
    return bool(last_ts > 0 and (time.time() - last_ts) <= max(60, ttl))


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

        if should_intercept_request(payload, cfg):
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
