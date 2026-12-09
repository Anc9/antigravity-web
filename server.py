# -*- coding: utf-8 -*-
"""
Google Antigravity 2.0 移动端极速 Web 控制台 Sidecar 后端。

设计要点：
1. 纯 Python 标准库实现（零第三方依赖、0.1s 启动、超低内存）；
2. 静态资源 100% 本地化（零外网 CDN 请求，国内手机通过局域网或 Tailscale 打开即秒出）；
3. 直接读取 Antigravity 2.0 桌面端本地 `brain/` 会话日志（优先 `transcript_full.jsonl`）
   并合并官方 `ConversationService` 元数据与实时运行状态；
4. 直接调用 Sidecar 原生 `agentapi`（`send-message` / `new-conversation`）双向同步桌面端会话；
5. 内置访问口令 + HttpOnly Cookie 30 天免登录 + 防 XSS/路径穿越安全保护。
"""

from __future__ import annotations

import atexit
import base64
from collections import OrderedDict
import ctypes
import difflib
import errno
import gzip
import hashlib
import hmac
import http.client
import http.cookies
import io
import json
import logging
import logging.handlers
import mimetypes
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import string
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import zlib
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

try:
    import webpush as _webpush
except Exception:
    _webpush = None  # type: ignore[assignment]

APP_VERSION = "0.3.0"
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
ENV_FILE = BASE_DIR / ".env"

GEMINI_HOME = Path.home() / ".gemini"
PROJECTS_DIR = GEMINI_HOME / "config" / "projects"
HOOKS_FILE = GEMINI_HOME / "config" / "hooks.json"
BRAIN_DIR = GEMINI_HOME / "antigravity" / "brain"
SCRATCH_DIR = GEMINI_HOME / "antigravity" / "scratch"
SIDECAR_ROOT = GEMINI_HOME / "antigravity" / "sidecar_data" / "antigravity-web"
DATA_DIR = SIDECAR_ROOT / "data"
EVENTS_DIR = SIDECAR_ROOT / "events"
QUESTION_BRIDGE_FILE = DATA_DIR / "question_bridge.json"
QUESTION_BRIDGE_HOOK_KEY = "antigravity-web-ask-question"
QUESTION_BRIDGE_MARKER = "[AGY_WEB_BRIDGE]"
_QUESTION_BRIDGE_LOCK = threading.Lock()
_WEB_ACTIVE_WRITE_TS: dict[str, float] = {}

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
UUID_SEARCH_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
MSG_TAG_RE = re.compile(
    r"\[Message\][^\n]*?content=(.*?)(?:\s*</SYSTEM_MESSAGE>|\s*$)", re.DOTALL
)

# 元数据缓存（conv_id -> (ts, title, is_child)）
_META_CACHE_LOCK = threading.Lock()
_META_CACHE: dict[str, tuple[float, str, Optional[bool]]] = {}

# 会话实时运行状态短缓存（conv_id -> (ts, run_state)），避免高频 SSE/轮询压垮 LS
_RUN_STATE_LOCK = threading.Lock()
_RUN_STATE_CACHE: dict[str, tuple[float, str]] = {}

# LS 会话元信息短缓存（conv_id -> (ts, ls_item)）与进程级标题/快照持久化缓存
# 消除切会话时重复 RPC、SSE 标题抖动，以及 LS 短暂超时/高负载时项目分组坍塌问题
_LS_ITEM_LOCK = threading.Lock()
_LS_ITEM_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CONV_TITLE_CACHE: dict[str, str] = {}
_LS_META_DISK_CACHE = DATA_DIR / "ls_meta_cache.json"
_LS_LAST_GOOD_MAP: dict[str, dict[str, Any]] = {}
_LS_LAST_GOOD_TS: float = 0.0
_LS_DISK_LOADED: bool = False
_LS_DISK_SAVED_TS: float = 0.0
_LS_DISK_SAVED_SIG: str = ""
_LS_LIST_DEGRADED: bool = False
_LS_LIST_LAST_FAIL_TS: float = 0.0
_LS_FULL_SYNC_TS: float = 0.0
_LS_FULL_SYNC_ARCH_TS: float = 0.0
_LS_HEAD_SYNC_TS: float = 0.0
_LS_FULL_SYNC_INFLIGHT: bool = False
_LS_FULL_SYNC_TTL: float = 45.0
_LS_HEAD_PROBE_SIZE: int = 12
_LS_HEAD_PROBE_MIN_INTERVAL: float = 2.0
_LS_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# 本地 LS HTTP/1.1 Keep-Alive 连接池，消除高频 RPC 造成的 TCP 握手与 TIME_WAIT 抖动
_LS_CONN_POOL_LOCK = threading.Lock()
_LS_CONN_POOL: dict[str, list[tuple[float, http.client.HTTPConnection]]] = {}
_LS_CONN_MAX_IDLE_PER_HOST = 4
_LS_CONN_IDLE_TTL = 25.0

# 项目配置短缓存（按目录 mtime/文件签名校验，避免每次列表刷新重复读盘）
_PROJECTS_CACHE_LOCK = threading.Lock()
_PROJECTS_CACHE: tuple[float, tuple[int, int, int], list[dict[str, Any]]] = (0.0, (0, 0, 0), [])

# 全局会话变更通知总线（Windows 下由 ReadDirectoryChangesW 驱动，<10ms 唤醒 SSE 与推送监听，空闲 0 轮询）
class BrainChangeHub:
    """统一管理 `brain/` 文件变更通知与进程内写操作唤醒，支持多路 SSE 订阅与 PushManager 共享。"""

    def __init__(self, brain_dir: Path) -> None:
        self._dir = brain_dir
        self._lock = threading.Lock()
        self._waiters: dict[str, set[threading.Event]] = {}
        self._any_callbacks: list[Any] = []
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._win_handle: int = 0
        self._native_active: bool = False
        self._last_any_notify: float = 0.0

    @property
    def native_active(self) -> bool:
        return self._native_active

    def add_any_callback(self, cb: Any) -> None:
        with self._lock:
            if cb not in self._any_callbacks:
                self._any_callbacks.append(cb)

    def notify(self, conv_id: str) -> None:
        cid = str(conv_id or "").strip()
        if not cid:
            return
        now = time.monotonic()
        with self._lock:
            waiters = list(self._waiters.get(cid) or ())
            fire_any = (now - self._last_any_notify) >= 0.35
            if fire_any:
                self._last_any_notify = now
            cbs = list(self._any_callbacks) if fire_any else []
        for ev in waiters:
            ev.set()
        for cb in cbs:
            try:
                cb()
            except Exception:
                pass

    def wait_for(self, conv_id: str, timeout: float) -> bool:
        ev = threading.Event()
        with self._lock:
            self._waiters.setdefault(conv_id, set()).add(ev)
        try:
            return ev.wait(timeout=max(0.05, float(timeout)))
        finally:
            with self._lock:
                bucket = self._waiters.get(conv_id)
                if bucket is not None:
                    bucket.discard(ev)
                    if not bucket:
                        self._waiters.pop(conv_id, None)

    def start(self, logger: Optional[logging.Logger] = None) -> None:
        if os.name != "nt":
            return
        if self._thread is not None and self._thread.is_alive():
            return
        if not self._dir.is_dir():
            return
        self._stop_event.clear()

        def _win_watch_loop() -> None:
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            FILE_LIST_DIRECTORY = 0x0001
            FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
            OPEN_EXISTING = 3
            FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
            INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
            NOTIFY_FILTER = 0x00000001 | 0x00000008 | 0x00000010  # FILE_NAME | SIZE | LAST_WRITE

            kernel32.CreateFileW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
            ]
            kernel32.CreateFileW.restype = wintypes.HANDLE
            kernel32.ReadDirectoryChangesW.argtypes = [
                wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL,
                wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, ctypes.c_void_p,
            ]
            kernel32.ReadDirectoryChangesW.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.CreateFileW(
                str(self._dir),
                FILE_LIST_DIRECTORY,
                FILE_SHARE_ALL,
                None,
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS,
                None,
            )
            if not handle or handle == INVALID_HANDLE_VALUE:
                if logger:
                    logger.debug("ReadDirectoryChangesW 句柄打开失败，回退常规轮询模式")
                return

            self._win_handle = int(handle)
            self._native_active = True
            if logger:
                logger.info("已启用 Windows 原生 ReadDirectoryChangesW 实时事件监听")
            buf_size = 65536
            buf = ctypes.create_string_buffer(buf_size)
            bytes_returned = wintypes.DWORD(0)

            try:
                while not self._stop_event.is_set():
                    ok = kernel32.ReadDirectoryChangesW(
                        handle,
                        buf,
                        buf_size,
                        True,
                        NOTIFY_FILTER,
                        ctypes.byref(bytes_returned),
                        None,
                        None,
                    )
                    if self._stop_event.is_set():
                        break
                    if not ok:
                        if self._stop_event.wait(0.5):
                            break
                        continue
                    nbytes = int(bytes_returned.value)
                    if nbytes < 12:
                        continue
                    raw = buf.raw[:nbytes]
                    pos = 0
                    notified_cids: set[str] = set()
                    while pos + 12 <= nbytes:
                        next_off = int.from_bytes(raw[pos : pos + 4], "little")
                        fname_len = int.from_bytes(raw[pos + 8 : pos + 12], "little")
                        if pos + 12 + fname_len > nbytes:
                            break
                        rel = raw[pos + 12 : pos + 12 + fname_len].decode("utf-16-le", errors="ignore")
                        if rel:
                            head_seg = rel.replace("/", "\\").split("\\", 1)[0]
                            low_rel = rel.lower()
                            if (
                                head_seg not in notified_cids
                                and UUID_RE.match(head_seg)
                                and ("transcript" in low_rel or low_rel.endswith(".md"))
                            ):
                                notified_cids.add(head_seg)
                                self.notify(head_seg)
                        if next_off <= 0:
                            break
                        pos += next_off
            except Exception as exc:
                if logger and not self._stop_event.is_set():
                    logger.debug("ReadDirectoryChangesW 监听退出，已回退轮询: %s", exc)
            finally:
                self._native_active = False
                h_close = self._win_handle
                self._win_handle = 0
                if h_close:
                    try:
                        kernel32.CloseHandle(wintypes.HANDLE(h_close))
                    except Exception:
                        pass

        self._thread = threading.Thread(target=_win_watch_loop, name="brain-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if os.name == "nt" and self._win_handle:
            try:
                from ctypes import wintypes

                kernel32 = ctypes.windll.kernel32
                if hasattr(kernel32, "CancelIoEx"):
                    kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
                    kernel32.CancelIoEx.restype = wintypes.BOOL
                    kernel32.CancelIoEx(wintypes.HANDLE(self._win_handle), None)
            except Exception:
                pass
        with self._lock:
            for bucket in self._waiters.values():
                for ev in bucket:
                    ev.set()


_BRAIN_HUB = BrainChangeHub(BRAIN_DIR)


def _sse_msg_sig(msg: dict[str, Any]) -> str:
    """计算单条消息的稳定内容指纹，用于 SSE 增量补丁（event: patch）精确前缀比对。"""
    encoded = json.dumps(msg, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.blake2b(encoded, digest_size=8).hexdigest()


# 静态资源内存预压缩缓存（rel_name -> (mtime_ns, hash_sig, ctype, raw_bytes, gzip_bytes, etag)）
_STATIC_MEM_CACHE_LOCK = threading.Lock()
_STATIC_MEM_CACHE: dict[str, tuple[int, str, str, bytes, Optional[bytes], str]] = {}


def _etag_matches(if_none_match: str, etag: str) -> bool:
    if not if_none_match or not etag:
        return False
    raw = if_none_match.strip()
    if raw == "*":
        return True
    norm_target = etag[2:] if etag.startswith("W/") else etag
    for part in raw.split(","):
        tok = part.strip()
        if tok == etag or (tok.startswith("W/") and tok[2:] == norm_target) or tok == norm_target:
            return True
    return False


# Transcript 磁盘解析结果增量 LRU 缓存（conv_id -> _TranscriptParseState）
_TRANSCRIPT_CACHE_LOCK = threading.Lock()
_TRANSCRIPT_CACHE: OrderedDict[str, Any] = OrderedDict()
MAX_TRANSCRIPT_CACHE = 12

# 活跃 SSE 连接计数保护
_SSE_LOCK = threading.Lock()
_SSE_ACTIVE_COUNT = 0
MAX_SSE_CONNECTIONS = 24

# 模型列表缓存（ts, is_real, source, list[{"id", "label", "family", "tier", "group"}]）+ 磁盘持久化缓存
_MODELS_CACHE_LOCK = threading.Lock()
_MODELS_CACHE: tuple[float, bool, str, list[dict[str, str]]] = (0.0, False, "", [])
_MODELS_REFRESHING = False
_MODELS_DISK_CACHE = DATA_DIR / "models_cache.json"

# 官方 Antigravity 2.0 常用模型目录（无 `agy` CLI 时仍可完整显示并与 ConversationService/CreateConversation 对齐）
BUILTIN_OFFICIAL_MODELS: list[dict[str, str]] = [
    {"id": "gemini-4-neon-low", "label": "Gemini 4 Neon (Low)", "family": "Gemini 4 Neon", "tier": "Low", "group": "main"},
    {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)", "family": "Gemini 4 Neon", "tier": "Medium", "group": "main"},
    {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)", "family": "Gemini 4 Neon", "tier": "High", "group": "main"},
    {"id": "gemini-4-neon-xhigh", "label": "Gemini 4 Neon (Extra High)", "family": "Gemini 4 Neon", "tier": "Extra High", "group": "main"},
    {"id": "gemini-4-carbon-low", "label": "Gemini 4 Carbon (Low)", "family": "Gemini 4 Carbon", "tier": "Low", "group": "main"},
    {"id": "gemini-4-carbon-medium", "label": "Gemini 4 Carbon (Medium)", "family": "Gemini 4 Carbon", "tier": "Medium", "group": "main"},
    {"id": "gemini-4-carbon-high", "label": "Gemini 4 Carbon (High)", "family": "Gemini 4 Carbon", "tier": "High", "group": "main"},
    {"id": "gemini-4-hydrogen-low", "label": "Gemini 4 Hydrogen (Low)", "family": "Gemini 4 Hydrogen", "tier": "Low", "group": "main"},
    {"id": "gemini-4-hydrogen-medium", "label": "Gemini 4 Hydrogen (Medium)", "family": "Gemini 4 Hydrogen", "tier": "Medium", "group": "main"},
    {"id": "gemini-4-hydrogen-high", "label": "Gemini 4 Hydrogen (High)", "family": "Gemini 4 Hydrogen", "tier": "High", "group": "main"},
    {"id": "gemini-4-hydrogen-xhigh", "label": "Gemini 4 Hydrogen (Extra High)", "family": "Gemini 4 Hydrogen", "tier": "Extra High", "group": "main"},
    {"id": "claude-opus-5-5-low", "label": "Claude Opus 5.5 (Low)", "family": "Claude Opus 5.5", "tier": "Low", "group": "main"},
    {"id": "claude-opus-5-5-medium", "label": "Claude Opus 5.5 (Medium)", "family": "Claude Opus 5.5", "tier": "Medium", "group": "main"},
    {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)", "family": "Claude Opus 5.5", "tier": "High", "group": "main"},
    {"id": "claude-sonnet-5-5-low", "label": "Claude Sonnet 5.5 (Low)", "family": "Claude Sonnet 5.5", "tier": "Low", "group": "main"},
    {"id": "claude-sonnet-5-5-medium", "label": "Claude Sonnet 5.5 (Medium)", "family": "Claude Sonnet 5.5", "tier": "Medium", "group": "main"},
    {"id": "claude-sonnet-5-5-high", "label": "Claude Sonnet 5.5 (High)", "family": "Claude Sonnet 5.5", "tier": "High", "group": "main"},
    {"id": "gemini-pro-orchestrator-neon", "label": "Orchestrator (Neon)", "family": "Orchestrator", "tier": "Neon", "group": "orchestrator"},
    {"id": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)", "family": "Orchestrator", "tier": "Carbon", "group": "orchestrator"},
    {"id": "gemini-pro-orchestrator-argon", "label": "Orchestrator (Argon)", "family": "Orchestrator", "tier": "Argon", "group": "orchestrator"},
]

DEFAULT_MODELS_FALLBACK = [
    {"id": "pro", "label": "Pro", "family": "默认档位", "tier": "Pro", "group": "main"},
    {"id": "flash", "label": "Flash", "family": "默认档位", "tier": "Flash", "group": "main"},
    {"id": "flash_lite", "label": "Flash Lite", "family": "默认档位", "tier": "Flash Lite", "group": "main"},
]

_TIER_ORDER = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "extra high": 4,
    "xhigh": 4,
    "max": 5,
    "neon": 1,
    "carbon": 2,
    "argon": 3,
}

_TIER_PRETTY = {
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra High",
    "max": "Max",
    "thinking": "Thinking",
}

_FAMILY_ORDER = {
    "gemini 4 neon": 1,
    "gemini 4 carbon": 2,
    "gemini 4 hydrogen": 3,
    "claude opus 5.5": 4,
    "claude sonnet 5.5": 5,
    "orchestrator": 90,
}

_BUILTIN_MODEL_LABEL_MAP = {m["id"].lower(): m["label"] for m in BUILTIN_OFFICIAL_MODELS}


def _discover_agy_binary() -> Optional[str]:
    """查找本机已安装的 Antigravity CLI (`agy`) 可执行文件路径。"""
    found = shutil.which("agy")
    if found and Path(found).is_file():
        return found
    home = Path.home()
    candidates = [
        home / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
        home / ".local" / "bin" / "agy.exe",
        home / ".local" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
        Path("/opt/homebrew/bin/agy"),
    ]
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return None


def _normalize_model_entry(mid: str, raw_label: str) -> dict[str, str]:
    """将 agy models 的原始行规范为包含 family / tier / group 的官方显示结构。"""
    clean_id = mid.strip()
    lbl = raw_label.strip()
    m = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", lbl)
    if m:
        family = m.group(1).strip()
        tier = m.group(2).strip()
        if tier.lower() == "xhigh":
            tier = "Extra High"
        lbl = f"{family} ({tier})"
    else:
        family = lbl
        tier = ""
    group = "orchestrator" if ("orchestrator" in clean_id.lower() or family.lower() == "orchestrator") else "main"
    return {
        "id": clean_id,
        "label": lbl,
        "family": family,
        "tier": tier,
        "group": group,
    }


def _sort_model_entries(items: list[dict[str, str]]) -> list[dict[str, str]]:
    """按官方模型家族优先级 + 档位从低到高（Low → Medium → High → Extra High）稳定排序。"""
    indexed = list(enumerate(items))

    def _key(pair: tuple[int, dict[str, str]]) -> tuple[int, int, int, int]:
        orig_idx, item = pair
        grp_rank = 1 if item.get("group") == "orchestrator" else 0
        fam_low = str(item.get("family") or "").lower()
        fam_rank = _FAMILY_ORDER.get(fam_low, 50)
        tier_low = str(item.get("tier") or "").lower()
        tier_rank = _TIER_ORDER.get(tier_low, 50)
        return (grp_rank, fam_rank, tier_rank, orig_idx)

    indexed.sort(key=_key)
    return [item for _, item in indexed]


def _load_models_disk_cache() -> list[dict[str, str]]:
    """读取上次持久化落盘的真实模型列表，消除 Sidecar 重启前几秒露出兜底假项的问题。"""
    try:
        if not _MODELS_DISK_CACHE.is_file():
            return []
        raw = json.loads(_MODELS_DISK_CACHE.read_text(encoding="utf-8"))
        if isinstance(raw, list) and raw:
            valid = [
                _normalize_model_entry(str(x.get("id") or ""), str(x.get("label") or ""))
                for x in raw
                if isinstance(x, dict) and x.get("id") and x.get("label")
            ]
            return _sort_model_entries(valid) if valid else []
    except Exception:
        pass
    return []


def _save_models_disk_cache(items: list[dict[str, str]]) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _MODELS_DISK_CACHE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _refresh_models_worker() -> None:
    """后台线程刷新本机 `agy models` 真实可用模型清单；若未安装 `agy` CLI 则回退内置官方目录。"""
    global _MODELS_REFRESHING, _MODELS_CACHE
    try:
        real_items: list[dict[str, str]] = []
        seen: set[str] = set()
        agy_bin = _discover_agy_binary()
        if agy_bin:
            try:
                proc = subprocess.run(
                    [agy_bin, "models"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
                if proc.returncode == 0 and proc.stdout:
                    for line in proc.stdout.splitlines():
                        line = line.strip()
                        if not line or line.startswith("-") or line.lower().startswith("fetching") or line.lower().startswith("model"):
                            continue
                        parts = re.split(r"\t+|\s{2,}", line, maxsplit=1)
                        if len(parts) == 2:
                            mid, label = parts[0].strip(), parts[1].strip()
                            if mid and mid not in seen:
                                seen.add(mid)
                                real_items.append(_normalize_model_entry(mid, label))
            except Exception:
                pass
        if real_items:
            sorted_items = _sort_model_entries(real_items)
            _save_models_disk_cache(sorted_items)
            with _MODELS_CACHE_LOCK:
                _MODELS_CACHE = (time.time(), True, "agy", sorted_items)
        else:
            with _MODELS_CACHE_LOCK:
                _, _, cur_src, cur_cached = _MODELS_CACHE
                if cur_cached and cur_src in ("agy", "cache"):
                    _MODELS_CACHE = (time.time(), True, cur_src, cur_cached)
                else:
                    _MODELS_CACHE = (time.time(), True, "builtin", _sort_model_entries(list(BUILTIN_OFFICIAL_MODELS)))
    finally:
        with _MODELS_CACHE_LOCK:
            _MODELS_REFRESHING = False


def trigger_models_refresh_async() -> None:
    """若当前未在刷新模型清单，则启动后台守护线程静默更新。"""
    global _MODELS_REFRESHING
    with _MODELS_CACHE_LOCK:
        if _MODELS_REFRESHING:
            return
        _MODELS_REFRESHING = True
    threading.Thread(target=_refresh_models_worker, daemon=True, name="models-refresh").start()


def get_available_models_with_meta() -> tuple[list[dict[str, str]], bool]:
    """
    非阻塞获取真实模型清单 `(models, loading)`：
    - 优先返回 `agy models` 实时清单或磁盘持久化缓存；
    - 未安装 `agy` CLI（纯 Antigravity 2.0 桌面端环境）时立即返回内置官方模型目录，
      不再长期停留在 `Pro / Flash / Flash Lite` 占位项。
    """
    global _MODELS_CACHE
    now = time.time()
    need_refresh = False
    with _MODELS_CACHE_LOCK:
        ts, is_real, src, cached = _MODELS_CACHE
        ttl = 1800 if src == "agy" else 300
        if cached and is_real and (now - ts) < ttl:
            return cached, False
        if not cached:
            disk_items = _load_models_disk_cache()
            if disk_items:
                _MODELS_CACHE = (0.0, True, "cache", disk_items)
                cached = disk_items
                is_real = True
                src = "cache"
        has_agy = bool(_discover_agy_binary())
        if not cached:
            builtin_items = _sort_model_entries(list(BUILTIN_OFFICIAL_MODELS))
            if not has_agy:
                _MODELS_CACHE = (now, True, "builtin", builtin_items)
                return builtin_items, False
            result = builtin_items
            still_loading = True
            need_refresh = True
        else:
            result = cached
            still_loading = False
            need_refresh = has_agy or src == "cache"
    if need_refresh:
        trigger_models_refresh_async()
    return result, still_loading


def get_models_source() -> str:
    """返回当前模型清单来源（agy / cache / builtin）。"""
    with _MODELS_CACHE_LOCK:
        return _MODELS_CACHE[2] or "builtin"


def get_available_models() -> list[dict[str, str]]:
    """非阻塞获取可用模型清单。"""
    return get_available_models_with_meta()[0]


def _canonical_model_id(model_id: str) -> str:
    """归一化 transcript 中可能出现的内部变体 ID（如去掉 -tiered- 路由后缀）。"""
    low = str(model_id or "").strip().lower()
    if not low:
        return ""
    low = low.replace("-tiered-", "-")
    if low.endswith("-tiered"):
        low = low[: -len("-tiered")]
    return low


def _prettify_model_id(model_id: str) -> str:
    """将常见 Antigravity 内部模型 slug 转为与桌面端一致的人类可读名称。"""
    raw = str(model_id or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    canon = _canonical_model_id(raw)

    for key in (low, canon):
        if key in _BUILTIN_MODEL_LABEL_MAP:
            return _BUILTIN_MODEL_LABEL_MAP[key]

    static_map = {
        "pro": "Pro",
        "flash": "Flash",
        "flash_lite": "Flash Lite",
        "claude-opus-4-6-thinking": "Claude Opus 4.6 (Thinking)",
        "claude-sonnet-4-6": "Claude Sonnet 4.6",
        "gemini-3.5-flash-lite": "Gemini 3.5 Flash Lite",
        "gemini-3.8-flash": "Gemini 3.8 Flash",
    }
    for key in (low, canon):
        if key in static_map:
            return static_map[key]

    m_orch = re.fullmatch(r"gemini-pro-orchestrator(?:-([a-z0-9]+))?", canon)
    if m_orch:
        planner = (m_orch.group(1) or "carbon").capitalize()
        return f"Orchestrator ({planner})"

    m_claude = re.fullmatch(r"claude-([a-z]+)-(\d+)-(\d+)(?:-(low|medium|high|xhigh|max|thinking))?", canon)
    if m_claude:
        fam = m_claude.group(1).capitalize()
        ver = f"{m_claude.group(2)}.{m_claude.group(3)}"
        tier_raw = m_claude.group(4) or ""
        if tier_raw:
            return f"Claude {fam} {ver} ({_TIER_PRETTY.get(tier_raw, tier_raw.capitalize())})"
        return f"Claude {fam} {ver}"

    m_gem = re.fullmatch(r"gemini-([0-9]+(?:\.[0-9]+)?)-([a-z0-9-]+?)(?:-(low|medium|high|xhigh|max|thinking))?", canon)
    if m_gem:
        ver = m_gem.group(1)
        mid_words = " ".join(w.capitalize() for w in m_gem.group(2).split("-") if w)
        tier_raw = m_gem.group(3) or ""
        if tier_raw:
            return f"Gemini {ver} {mid_words} ({_TIER_PRETTY.get(tier_raw, tier_raw.capitalize())})"
        return f"Gemini {ver} {mid_words}"

    return raw


def resolve_model_label(model_id: str) -> str:
    """将内部 model ID 转为与桌面端一致的人类可读名称（0ms 内存查找，永不阻塞）。"""
    raw = str(model_id or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    canon = _canonical_model_id(raw)
    models = get_available_models()
    for m in models:
        mid_low = m["id"].lower()
        if mid_low == low or mid_low == canon:
            return m["label"]
    return _prettify_model_id(raw)


def _uri_to_local_path(uri: str) -> Optional[Path]:
    """将 projectResources 中的 `file:///` URI 转为本机 Path。"""
    if not uri or not uri.startswith("file://"):
        return None
    parsed = urllib.parse.urlparse(uri)
    raw_p = urllib.parse.unquote(parsed.path or "")
    if os.name == "nt" and len(raw_p) >= 3 and raw_p[0] == "/" and raw_p[2] == ":":
        raw_p = raw_p[1:]
    try:
        return Path(raw_p)
    except Exception:
        return None


def _discover_project_folders() -> list[tuple[str, Path]]:
    """自动从 `~/.gemini/config/projects/*.json` 提取当前用户配置的本地工作目录。"""
    found: list[tuple[str, Path]] = []
    seen: set[str] = set()
    if not PROJECTS_DIR.is_dir():
        return found
    for p in sorted(PROJECTS_DIR.glob("*.json")):
        try:
            obj = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(obj, dict) or obj.get("sidecar"):
            continue
        proj_name = str(obj.get("name") or "").strip()
        resources = ((obj.get("projectResources") or {}).get("resources") or [])
        if not isinstance(resources, list):
            continue
        for item in resources:
            if not isinstance(item, dict):
                continue
            uri = str(item.get("folderUri") or (item.get("gitFolder") or {}).get("folderUri") or "").strip()
            lp = _uri_to_local_path(uri)
            if not lp or not lp.is_dir():
                continue
            key = str(lp.resolve()).lower()
            if key in seen:
                continue
            seen.add(key)
            label = f"{proj_name} ({lp.name})" if proj_name and proj_name.lower() != lp.name.lower() else (proj_name or lp.name)
            found.append((label, lp))
    return found


def _is_unc_or_device_path(raw: str) -> bool:
    """拦截 Windows UNC 网络路径、设备路径及空字节，防止站外访问与凭据泄露。"""
    s = (raw or "").strip()
    if not s or "\x00" in s:
        return True
    if s.startswith(("\\\\", "//")):
        return True
    if os.name == "nt" and re.match(r"^[a-zA-Z]:[^\\/]", s):
        # 拒绝驱动器相对路径（如 C:foo），避免依赖进程当前目录
        return True
    return False


def _get_allowed_fs_roots(extra_shortcuts: str = "") -> list[tuple[str, Path]]:
    """
    返回显式授权的只读文件系统根目录列表（严格收口，默认绝不暴露整机磁盘或用户主目录）：
    1. Antigravity 桌面端已配置的项目目录；
    2. 用户在 .env 中通过 WEB_EXTRA_SHORTCUTS / WEB_ALLOWED_ROOTS 显式添加的目录；
    3. 会话产物目录 BRAIN_DIR（用于点击打开 Artifact 与会话上传图片）。
    """
    roots: list[tuple[str, Path]] = []
    seen: set[str] = set()

    def _push(label: str, path_obj: Path) -> None:
        try:
            if not path_obj.is_dir():
                return
            resolved = path_obj.resolve(strict=True)
        except OSError:
            return
        key = str(resolved).lower() if os.name == "nt" else str(resolved)
        if key in seen:
            return
        seen.add(key)
        roots.append((label, resolved))

    for name, lp in _discover_project_folders():
        _push(name, lp)

    for part in (extra_shortcuts or "").split(";"):
        part = part.strip()
        if not part or _is_unc_or_device_path(part):
            continue
        lp = Path(part).expanduser()
        _push(lp.name or str(lp), lp)

    if SCRATCH_DIR.is_dir():
        _push("默认工作区 (scratch)", SCRATCH_DIR)

    if BRAIN_DIR.is_dir():
        _push("会话产物 (brain)", BRAIN_DIR)

    return roots


def _resolve_authorized_path(
    raw_path: str,
    extra_shortcuts: str = "",
    *,
    must_be_file: bool = False,
    must_be_dir: bool = False,
) -> Path:
    """将请求路径解析为真实规范路径，并严格验证其位于显式授权根目录内且非敏感文件。"""
    s = (raw_path or "").strip()
    if not s or _is_unc_or_device_path(s):
        raise PermissionError("拒绝访问非法路径或网络/设备路径")
    candidate = Path(s).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError:
        raise FileNotFoundError(f"文件或目录不存在：{s}")
    except OSError as exc:
        raise ValueError(f"路径不可访问：{exc}")

    roots = _get_allowed_fs_roots(extra_shortcuts)
    in_root = False
    for _, root in roots:
        try:
            if resolved.is_relative_to(root):
                in_root = True
                break
        except ValueError:
            continue
    if not in_root:
        # 仅放行草稿首轮上传目录内的非敏感普通文件（绝不放行 DATA_DIR 下 sessions/vapid/logs/pid 等文件）
        try:
            draft_dir = (DATA_DIR / "draft_uploads").resolve()
            if draft_dir.is_dir() and not (DATA_DIR / "draft_uploads").is_symlink():
                if resolved.parent == draft_dir and resolved.is_file():
                    in_root = True
        except OSError:
            pass
    if not in_root:
        raise PermissionError("目标路径不在已授权的项目目录范围内（如需访问可在 .env 的 WEB_EXTRA_SHORTCUTS 中显式授权）")

    # 限制 brain 内部系统日志不可经文件接口泄露
    try:
        brain_resolved = BRAIN_DIR.resolve()
        if resolved.is_relative_to(brain_resolved):
            rel_parts = [p.lower() for p in resolved.relative_to(brain_resolved).parts]
            if ".system_generated" in rel_parts:
                raise PermissionError("禁止通过文件接口直接访问内部系统日志目录")
    except OSError:
        pass

    if must_be_dir and not resolved.is_dir():
        raise ValueError(f"目标不是目录：{s}")
    if must_be_file:
        try:
            st = resolved.stat()
        except OSError as exc:
            raise FileNotFoundError(f"文件不可访问：{exc}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("目标不是普通文件")
        if _is_sensitive_file(resolved):
            raise PermissionError("出于安全保护，禁止远程读取 .env / 私钥 / 凭据等敏感文件")

    return resolved


def build_authorized_files_zip(
    raw_paths: list[str],
    extra_shortcuts: str = "",
    *,
    max_files: int = 120,
    max_total_bytes: int = 50 * 1024 * 1024,
) -> tuple[bytes, int, list[str]]:
    """
    将多个位于授权目录内的已修改文件打包为内存 ZIP（零第三方依赖）：
    - 每个路径均严格经过 `_resolve_authorized_path(..., must_be_file=True)` 校验；
    - 自动提取公共父目录作为相对归档路径，防止绝对路径泄露与同名冲突；
    - 限制最大文件数与总字节上限，避免内存膨胀。
    """
    if not isinstance(raw_paths, list) or not raw_paths:
        raise ValueError("请提供至少一个文件路径")
    if len(raw_paths) > max_files:
        raise ValueError(f"单次最多打包下载 {max_files} 个文件")

    resolved_files: list[Path] = []
    seen_real: set[str] = set()
    skipped: list[str] = []
    total_bytes = 0
    last_perm_err = ""

    for item in raw_paths:
        raw_p = str(item or "").strip()
        if not raw_p:
            continue
        clean_p, _, _ = _parse_path_and_lines(raw_p)
        try:
            target = _resolve_authorized_path(clean_p, extra_shortcuts, must_be_file=True)
        except PermissionError as exc:
            last_perm_err = str(exc)
            skipped.append(raw_p)
            continue
        except (FileNotFoundError, ValueError):
            skipped.append(raw_p)
            continue

        key = str(target).lower() if os.name == "nt" else str(target)
        if key in seen_real:
            continue
        seen_real.add(key)

        try:
            sz = target.stat().st_size
        except OSError:
            skipped.append(raw_p)
            continue
        if total_bytes + sz > max_total_bytes:
            raise OverflowError(f"选中文件总大小超过 {max_total_bytes // (1024 * 1024)} MB 打包限制")
        total_bytes += sz
        resolved_files.append(target)

    if not resolved_files:
        if last_perm_err:
            raise PermissionError(last_perm_err)
        raise FileNotFoundError("未找到可下载的已修改文件（文件可能已删除或移出授权目录）")

    # 计算相对归档路径，尽量保留项目内目录结构且不暴露本机用户路径
    common_parent: Optional[Path] = None
    if len(resolved_files) == 1:
        common_parent = resolved_files[0].parent
    else:
        try:
            cp = Path(os.path.commonpath([str(p.parent) for p in resolved_files]))
            if cp.parent != cp:  # 排除磁盘根目录 /
                common_parent = cp
        except ValueError:
            common_parent = None

    used_arcnames: set[str] = set()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for target in resolved_files:
            arc = ""
            if common_parent is not None:
                try:
                    rel = target.relative_to(common_parent).as_posix()
                    if rel and not rel.startswith(".."):
                        arc = rel
                except ValueError:
                    arc = ""
            if not arc:
                p_name = target.parent.name
                arc = f"{p_name}/{target.name}" if p_name else target.name
            arc = arc.replace("\\", "/").lstrip("/")
            # 防极端重名覆盖
            if arc.lower() in used_arcnames:
                stem = Path(arc).stem
                suf = Path(arc).suffix
                par = str(Path(arc).parent).replace("\\", "/")
                idx = 2
                while True:
                    cand = f"{stem}_{idx}{suf}" if par in ("", ".") else f"{par}/{stem}_{idx}{suf}"
                    if cand.lower() not in used_arcnames:
                        arc = cand
                        break
                    idx += 1
            used_arcnames.add(arc.lower())
            zf.write(target, arcname=arc)

    return buf.getvalue(), len(resolved_files), skipped


def list_local_filesystem(req_path: str = "", extra_shortcuts: str = "", sort_by: str = "mtime") -> dict[str, Any]:
    """只读浏览已授权项目目录，支持按修改时间(mtime)或名称(name)排序，严禁越权遍历。"""
    raw = (req_path or "").strip()
    sort_mode = "name" if (sort_by or "").strip().lower() == "name" else "mtime"
    roots = _get_allowed_fs_roots(extra_shortcuts)

    if not raw:
        shortcuts: list[dict[str, Any]] = []
        brain_key = str(BRAIN_DIR.resolve()).lower() if BRAIN_DIR.is_dir() else ""
        for name, root in roots:
            rkey = str(root).lower() if os.name == "nt" else str(root)
            if brain_key and rkey == brain_key:
                # 会话产物目录仅用于点击会话内链接直达，不在顶层文件浏览器刷屏
                continue
            try:
                r_mtime = float(root.stat().st_mtime)
            except OSError:
                r_mtime = 0.0
            shortcuts.append({"name": name, "path": str(root), "is_dir": True, "size": 0, "mtime": r_mtime, "kind": "shortcut"})
        return {"path": "", "parent": "", "entries": shortcuts, "sort": sort_mode}

    target = _resolve_authorized_path(raw, extra_shortcuts, must_be_dir=True)

    # 仅当父目录也在授权根内时提供 parent，到达授权根顶部后返回 "" 回到快捷入口首页
    parent = ""
    if target.parent != target:
        for _, root in roots:
            try:
                if target.parent.is_relative_to(root):
                    parent = str(target.parent)
                    break
            except ValueError:
                continue

    skip_names = {".git", "__pycache__", "node_modules", "$recycle.bin", "system volume information", ".system_generated"}
    entries: list[dict[str, Any]] = []
    try:
        for child in target.iterdir():
            if child.name.lower() in skip_names:
                continue
            try:
                child_resolved = child.resolve(strict=True)
            except OSError:
                continue
            # 拦截指向授权根之外的符号链接/联接点
            if not any(child_resolved.is_relative_to(root) for _, root in roots):
                continue
            try:
                st = child_resolved.stat()
            except OSError:
                continue
            is_dir = stat.S_ISDIR(st.st_mode)
            if not is_dir and _is_sensitive_file(child_resolved):
                continue
            entries.append(
                {
                    "name": child.name,
                    "path": str(child_resolved),
                    "is_dir": is_dir,
                    "size": 0 if is_dir else int(st.st_size),
                    "mtime": float(st.st_mtime),
                    "kind": "dir" if is_dir else "file",
                }
            )
    except PermissionError:
        raise PermissionError("无权访问该目录")

    if sort_mode == "mtime":
        # 按最新修改时间全局倒序（最新下载/修改的文件与文件夹直达最顶部）
        entries.sort(key=lambda x: (-float(x["mtime"]), x["name"].lower()))
    else:
        entries.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"].lower()))
    return {"path": str(target), "parent": parent, "entries": entries[:200], "total": len(entries), "sort": sort_mode}


_SENSITIVE_NAMES = {
    ".env", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "known_hosts", ".netrc", "_netrc",
    "credentials.json", "service_account.json", "secrets.json", "secrets.yaml", "secrets.yml",
    "auth.json", "sessions.json", "generated_token.txt", "config.json", "mcp_config.json",
    "sidecar.json", "web.log", "server.pid",
}
_SENSITIVE_EXTS = {".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx", ".token", ".secret"}
# 仅放行安全栅格图片做同源内嵌预览（坚决排除 .svg 防止同源脚本执行）
_SAFE_INLINE_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}
_IMAGE_EXTS = set(_SAFE_INLINE_IMAGE_MIME.keys())
_BINARY_EXTS = {
    ".pdf", ".zip", ".7z", ".rar", ".tar", ".gz", ".exe", ".dll", ".so", ".dylib",
    ".bin", ".elf", ".hex", ".s19", ".asar", ".db", ".sqlite", ".sqlite3",
    ".xlsx", ".xls", ".docx", ".doc", ".pptx", ".ppt", ".mp4", ".mp3", ".wav", ".woff2", ".ico",
}
_EXT_LANG_MAP = {
    ".py": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".jsx": "javascript",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".cc": "cpp",
    ".json": "json", ".jsonc": "json", ".jsonl": "json",
    ".html": "html", ".htm": "html", ".css": "css", ".scss": "css", ".svg": "xml",
    ".sh": "bash", ".bash": "bash", ".ps1": "powershell",
    ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".ini": "ini",
    ".go": "go", ".rs": "rust", ".java": "java", ".sql": "sql", ".xml": "xml",
    ".md": "markdown", ".markdown": "markdown", ".txt": "text", ".log": "text", ".dbc": "text",
    ".patch": "diff", ".diff": "diff",
}


def _sniff_safe_raster_mime(ext: str, head: bytes) -> Optional[str]:
    """根据扩展名与文件魔数双重校验安全栅格图片，拒绝伪造扩展名的主动内容。"""
    mime = _SAFE_INLINE_IMAGE_MIME.get(ext.lower())
    if not mime or not head:
        return None
    if ext == ".png" and head.startswith(b"\x89PNG\r\n\x1a\n"):
        return mime
    if ext in (".jpg", ".jpeg") and head.startswith(b"\xff\xd8\xff"):
        return mime
    if ext == ".gif" and (head.startswith(b"GIF87a") or head.startswith(b"GIF89a")):
        return mime
    if ext == ".webp" and len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return mime
    if ext == ".bmp" and head.startswith(b"BM"):
        return mime
    return None


def _is_sensitive_file(p: Path) -> bool:
    """拦截远程读取私钥、.env、凭据与服务配置等高敏文件（校验解析后的真实文件名）。"""
    name = p.name.lower()
    if name in (".env.example", "sidecar.example.json"):
        return False
    if name in _SENSITIVE_NAMES or name.startswith(".env.") or name.startswith("id_rsa") or name.startswith("id_ed25519"):
        return True
    if p.suffix.lower() in _SENSITIVE_EXTS:
        return True
    return False


def _parse_path_and_lines(raw_path: str, start_line: int = 0, end_line: int = 0) -> tuple[str, int, int]:
    """剥离路径尾部可能携带的 `#L10-L20` 或 `file:///` 前缀并解析高亮行号（避免二次解码损伤含 % 的文件名）。"""
    s = (raw_path or "").strip()
    if s.startswith("file://"):
        parsed = urllib.parse.urlparse(s)
        s_path = urllib.parse.unquote(parsed.path or "")
        if os.name == "nt" and len(s_path) >= 3 and s_path[0] == "/" and s_path[2] == ":":
            s_path = s_path[1:]
        if parsed.fragment:
            s = f"{s_path}#{parsed.fragment}"
        else:
            s = s_path
    lm = re.search(r"#L(\d+)(?:-L?(\d+))?$", s, re.IGNORECASE)
    if lm:
        if not start_line:
            start_line = int(lm.group(1))
        if not end_line:
            end_line = int(lm.group(2) or lm.group(1))
        s = s[: lm.start()]
    return s.strip(), max(0, int(start_line or 0)), max(0, int(end_line or 0))


def _extract_diff_files(all_lines: list[str]) -> list[dict[str, Any]]:
    """快速扫描 Unified/SVN Patch，支持含空格与 Git 引号路径，提取文件起止行与增删统计。"""
    files: list[dict[str, Any]] = []
    cur: Optional[dict[str, Any]] = None
    total = len(all_lines)
    git_diff_re = re.compile(r'^diff --git (?:"a/(.+?)"|a/(.+?)) (?:"b/(.+?)"|b/(.+?))\s*$')
    for idx, ln in enumerate(all_lines, start=1):
        new_path = ""
        if ln.startswith("Index: "):
            new_path = ln[7:].strip()
        elif ln.startswith("diff --git "):
            gm = git_diff_re.match(ln)
            if gm:
                new_path = (gm.group(3) or gm.group(4) or "").strip()
            else:
                parts = ln.split(" b/", 1)
                if len(parts) == 2:
                    new_path = parts[1].strip()
        if new_path:
            if cur is not None:
                cur["end_line"] = idx - 1
                files.append(cur)
            short_name = new_path.replace("\\", "/").split("/")[-1] or new_path
            cur = {"name": short_name, "path": new_path, "start_line": idx, "end_line": total, "added": 0, "deleted": 0}
        elif cur is not None:
            if ln.startswith("+") and not ln.startswith("+++ "):
                cur["added"] += 1
            elif ln.startswith("-") and not ln.startswith("--- "):
                cur["deleted"] += 1
    if cur is not None:
        cur["end_line"] = total
        files.append(cur)
    return files


def read_local_file(
    req_path: str,
    start_line: int = 0,
    end_line: int = 0,
    offset: int = 0,
    limit: int = 0,
    extra_shortcuts: str = "",
) -> dict[str, Any]:
    """安全只读预览已授权根目录内的本地文件（支持行号定位、分页续载、Patch 导航、Markdown 与安全栅格图）。"""
    clean_path, hs, he = _parse_path_and_lines(req_path, start_line, end_line)
    if not clean_path:
        raise ValueError("文件路径不能为空")
    target = _resolve_authorized_path(clean_path, extra_shortcuts)
    if target.is_dir():
        return {"kind": "dir", "name": target.name or str(target), "path": str(target)}
    target = _resolve_authorized_path(clean_path, extra_shortcuts, must_be_file=True)

    size = target.stat().st_size
    ext = target.suffix.lower()
    raw_url = f"/api/fs/raw?path={urllib.parse.quote(str(target))}"

    if ext in _IMAGE_EXTS:
        with open(target, "rb") as fb:
            head = fb.read(32)
        if _sniff_safe_raster_mime(ext, head):
            return {
                "kind": "image",
                "name": target.name,
                "path": str(target),
                "parent": str(target.parent),
                "size": size,
                "raw_url": raw_url,
            }

    is_bin = ext in _BINARY_EXTS
    if not is_bin:
        try:
            with open(target, "rb") as fb:
                probe = fb.read(4096)
            if b"\x00" in probe:
                is_bin = True
        except OSError as exc:
            raise ValueError(f"无法读取文件：{exc}")

    if is_bin:
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return {
            "kind": "binary",
            "name": target.name,
            "path": str(target),
            "parent": str(target.parent),
            "size": size,
            "mime": ctype,
            "raw_url": raw_url,
        }

    max_bytes = 5 * 1024 * 1024
    with open(target, "rb") as fb:
        raw_bytes = fb.read(max_bytes + 1)
    byte_truncated = len(raw_bytes) > max_bytes
    if byte_truncated:
        raw_bytes = raw_bytes[:max_bytes]
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw_bytes.decode("gb18030", errors="replace")
        except Exception:
            text = raw_bytes.decode("utf-8", errors="replace")

    all_lines = text.splitlines()
    total_lines = len(all_lines)
    kind = "markdown" if ext in (".md", ".markdown") else "code"
    lang = _EXT_LANG_MAP.get(ext, ext.lstrip(".") or "text")
    diff_files = _extract_diff_files(all_lines) if lang == "diff" else []

    if offset > 0:
        # 严格尊重请求行数（最低 1 行），避免向前续读被强补到 100 行导致客户端拼接重复
        lim = min(max(limit or 1500, 1), 8000)
        v_start = max(1, min(offset, max(1, total_lines)))
        v_end = min(total_lines, v_start + lim - 1)
        view_text = "\n".join(all_lines[v_start - 1 : v_end])
        truncated = byte_truncated or v_start > 1 or v_end < total_lines
    elif total_lines <= 2500:
        v_start = 1
        v_end = total_lines
        view_text = text
        truncated = byte_truncated
    else:
        if hs > 0:
            v_start = max(1, hs - 150)
            v_end = min(total_lines, max(he or hs, hs) + 600)
        else:
            v_start = 1
            v_end = 1500
        truncated = True
        view_text = "\n".join(all_lines[v_start - 1 : v_end])

    return {
        "kind": kind,
        "name": target.name,
        "path": str(target),
        "parent": str(target.parent),
        "lang": lang,
        "size": size,
        "total_lines": total_lines,
        "view_start": v_start,
        "view_end": v_end,
        "highlight_start": hs,
        "highlight_end": he or hs,
        "truncated": truncated,
        "byte_truncated": byte_truncated,
        "has_more_before": v_start > 1,
        "has_more_after": v_end < total_lines,
        "diff_files": diff_files,
        "content": view_text,
    }


MAX_UPLOAD_FILE_BYTES = 80 * 1024 * 1024   # 单文件上传上限 80 MB（支持大型 PPT/PDF/压缩包）
MAX_CONV_UPLOAD_QUOTA = 500 * 1024 * 1024  # 单会话累计上传配额 500 MB


def _gunzip_file_limited(src_path: Path, dst_path: Path, max_bytes: int) -> int:
    """流式限额解压磁盘上的 gzip 临时文件到目标临时文件，防 Zip Bomb 与高内存占用。"""
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    written = 0
    fd = os.open(str(dst_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with open(src_path, "rb") as fin, os.fdopen(fd, "wb") as fout:
            while True:
                buf = fin.read(65536)
                if not buf:
                    break
                out = decomp.decompress(buf, max_bytes - written + 1)
                if out:
                    written += len(out)
                    if written > max_bytes or decomp.unconsumed_tail:
                        raise OverflowError(f"解压后文件超过 {max_bytes // (1024 * 1024)} MB 限制")
                    fout.write(out)
            tail = decomp.flush(max_bytes - written + 1)
            if tail:
                written += len(tail)
                if written > max_bytes:
                    raise OverflowError(f"解压后文件超过 {max_bytes // (1024 * 1024)} MB 限制")
                fout.write(tail)
        return written
    except Exception:
        try:
            dst_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _resolve_conv_upload_dir(conv_id: str) -> Path:
    if not UUID_RE.match(conv_id):
        raise ValueError("非法会话 ID")
    brain_root = BRAIN_DIR.resolve()
    conv_dir = BRAIN_DIR / conv_id
    if not conv_dir.is_dir() or conv_dir.is_symlink():
        raise ValueError("目标会话不存在，禁止创建孤立上传目录")
    conv_resolved = conv_dir.resolve(strict=True)
    if not conv_resolved.is_relative_to(brain_root):
        raise PermissionError("非法会话目录路径")
    up_dir = conv_resolved / ".user_uploaded"
    if up_dir.exists() and up_dir.is_symlink():
        raise PermissionError("上传目录存在非法符号链接")
    up_dir.mkdir(exist_ok=True)
    up_resolved = up_dir.resolve(strict=True)
    if not up_resolved.is_relative_to(conv_resolved):
        raise PermissionError("上传目录路径越界")
    return up_resolved


def _check_conv_upload_quota(up_resolved: Path, add_bytes: int) -> None:
    used_bytes = 0
    for existing in up_resolved.iterdir():
        try:
            if existing.is_file() and not existing.is_symlink() and not existing.name.startswith(".part_"):
                used_bytes += existing.stat().st_size
        except OSError:
            continue
    if used_bytes + add_bytes > MAX_CONV_UPLOAD_QUOTA:
        raise ValueError(f"当前会话上传附件累计超过 {MAX_CONV_UPLOAD_QUOTA // (1024 * 1024)} MB 配额上限")


def _sanitize_upload_name(filename: str) -> str:
    safe_name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", Path(filename or "upload.bin").name).strip(" .") or "upload.bin"
    return safe_name[:120]


class ChunkedUploadStore:
    """大文件分片上传管理器（支持 512KB 分片幂等重试、超时自动清理与原子落盘）。"""

    CHUNK_SIZE_HINT = 512 * 1024
    SESSION_TTL = 1800
    MAX_ACTIVE = 24

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}

    def _prune_locked(self, now: float) -> None:
        stale = [uid for uid, it in self._items.items() if now - float(it["updated_at"]) > self.SESSION_TTL]
        for uid in stale:
            it = self._items.pop(uid, None)
            if it:
                try:
                    Path(it["tmp_path"]).unlink(missing_ok=True)
                except OSError:
                    pass

    def init_upload(self, conv_id: str, filename: str, total_size: int, encoding: str = "") -> dict[str, Any]:
        if total_size <= 0:
            raise ValueError("文件内容为空")
        if total_size > MAX_UPLOAD_FILE_BYTES:
            raise OverflowError(f"单个文件不能超过 {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB")
        enc = str(encoding or "").strip().lower()
        if enc not in ("", "gzip"):
            raise ValueError(f"不支持的上传压缩编码: {enc}")
        up_resolved = _resolve_conv_upload_dir(conv_id)
        _check_conv_upload_quota(up_resolved, total_size)
        safe_name = _sanitize_upload_name(filename)
        uid = secrets.token_hex(16)
        tmp_path = up_resolved / f".part_{uid}"
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            if len(self._items) >= self.MAX_ACTIVE:
                oldest = min(self._items.items(), key=lambda kv: kv[1]["updated_at"])[0]
                old = self._items.pop(oldest, None)
                if old:
                    try:
                        Path(old["tmp_path"]).unlink(missing_ok=True)
                    except OSError:
                        pass
            self._items[uid] = {
                "cid": conv_id,
                "up_dir": up_resolved,
                "filename": safe_name,
                "total_size": total_size,
                "encoding": enc,
                "tmp_path": tmp_path,
                "written_end": 0,
                "created_at": now,
                "updated_at": now,
            }
        return {"upload_id": uid, "chunk_size": self.CHUNK_SIZE_HINT}

    def write_chunk(self, conv_id: str, upload_id: str, offset: int, chunk: bytes) -> dict[str, Any]:
        if not chunk:
            raise ValueError("分片内容为空")
        with self._lock:
            it = self._items.get(upload_id)
            if not it or it["cid"] != conv_id:
                raise FileNotFoundError("上传会话不存在或已过期，请重新上传")
            if offset < 0 or offset > it["written_end"] or offset + len(chunk) > it["total_size"]:
                raise ValueError("分片偏移量异常")
            tmp_path: Path = it["tmp_path"]
            with open(tmp_path, "r+b") as f:
                f.seek(offset)
                f.write(chunk)
            new_end = max(it["written_end"], offset + len(chunk))
            it["written_end"] = new_end
            it["updated_at"] = time.time()
            return {"received": new_end, "total_size": it["total_size"]}

    def finish_upload(self, conv_id: str, upload_id: str) -> tuple[dict[str, Any], int, int]:
        with self._lock:
            it = self._items.pop(upload_id, None)
        if not it or it["cid"] != conv_id:
            raise FileNotFoundError("上传会话不存在或已过期")
        tmp_path: Path = it["tmp_path"]
        up_resolved: Path = it["up_dir"]
        safe_name: str = it["filename"]
        enc: str = it["encoding"]
        wire_size = int(it["written_end"])
        try:
            if wire_size != int(it["total_size"]):
                raise ValueError(f"上传文件不完整（已收 {wire_size} / 共 {it['total_size']} 字节）")
            ts_ms = int(time.time() * 1000)
            rand_tag = secrets.token_hex(3)
            final_name = f"web_{ts_ms}_{rand_tag}_{safe_name}"
            dest = up_resolved / final_name
            if enc == "gzip":
                out_tmp = up_resolved / f".tmp_{secrets.token_hex(8)}"
                saved_size = _gunzip_file_limited(tmp_path, out_tmp, MAX_UPLOAD_FILE_BYTES)
                _check_conv_upload_quota(up_resolved, saved_size)
                os.replace(str(out_tmp), str(dest))
                tmp_path.unlink(missing_ok=True)
            else:
                saved_size = wire_size
                _check_conv_upload_quota(up_resolved, saved_size)
                os.replace(str(tmp_path), str(dest))
            with open(dest, "rb") as fb:
                head32 = fb.read(32)
            ext = dest.suffix.lower()
            is_img = bool(_sniff_safe_raster_mime(ext, head32))
            return (
                {
                    "name": safe_name,
                    "stored_name": final_name,
                    "path": str(dest).replace("\\", "/"),
                    "size": saved_size,
                    "is_image": is_img,
                },
                wire_size,
                int((time.time() - float(it["created_at"])) * 1000),
            )
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def abort_upload(self, conv_id: str, upload_id: str) -> None:
        with self._lock:
            it = self._items.get(upload_id)
            if it and it["cid"] == conv_id:
                self._items.pop(upload_id, None)
            else:
                it = None
        if it:
            try:
                Path(it["tmp_path"]).unlink(missing_ok=True)
            except OSError:
                pass


_CHUNKED_UPLOADS = ChunkedUploadStore()


def _gunzip_limited(data: bytes, max_bytes: int) -> bytes:
    """安全限额流式解压 gzip 数据，严防 Zip Bomb 内存耗尽。"""
    if not data:
        return b""
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    step = 65536
    mv = memoryview(data)
    for off in range(0, len(data), step):
        chunk = decomp.decompress(mv[off : off + step], max_bytes - len(out) + 1)
        out.extend(chunk)
        if len(out) > max_bytes or decomp.unconsumed_tail:
            raise OverflowError(f"解压后文件超过 {max_bytes // (1024 * 1024)} MB 限制")
    tail = decomp.flush(max_bytes - len(out) + 1)
    out.extend(tail)
    if len(out) > max_bytes:
        raise OverflowError(f"解压后文件超过 {max_bytes // (1024 * 1024)} MB 限制")
    return bytes(out)


_SEARCH_SKIP_DIRS = {
    ".git", ".svn", ".hg", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".next", ".nuxt", ".cache", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".idea", ".vs", "target", "out", ".system_generated", "coverage",
}


def search_authorized_files(
    query: str = "",
    *,
    project_id: str = "",
    extra_shortcuts: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    """为输入框 `@` 文件提及提供有界、零越界、低开销的本地文件与目录模糊搜索。"""
    q_raw = (query or "").strip().replace("\\", "/")
    q_low = q_raw.lower()
    cap = max(1, min(int(limit or 20), 40))

    roots: list[tuple[str, Path]] = []
    scope_label = "已授权目录"
    pid = (project_id or "").strip()
    if pid and pid != "outside-of-project":
        for proj in load_projects():
            if proj.get("id") == pid and proj.get("folder"):
                try:
                    resolved = _resolve_authorized_path(str(proj["folder"]), extra_shortcuts, must_be_dir=True)
                    roots = [(str(proj.get("name") or resolved.name), resolved)]
                    scope_label = str(proj.get("name") or resolved.name)
                except Exception:
                    roots = []
                break

    single_project = bool(roots)
    if not roots:
        brain_resolved: Optional[Path] = None
        try:
            brain_resolved = BRAIN_DIR.resolve()
        except OSError:
            brain_resolved = None
        for label, rpath in _get_allowed_fs_roots(extra_shortcuts):
            if brain_resolved is not None and rpath == brain_resolved:
                continue
            roots.append((label, rpath))
            if len(roots) >= 6:
                break

    if not roots:
        return {"items": [], "scope": scope_label, "truncated": False}

    max_depth = 4 if single_project else 2
    max_scanned = 1800 if q_low else 260
    deadline = time.monotonic() + 0.25
    scanned = 0
    truncated = False
    candidates: list[tuple[tuple[int, int, float, str], dict[str, Any]]] = []
    seen_paths: set[str] = set()

    queue: list[tuple[str, Path, Path, int]] = [(lbl, rp, rp, 0) for lbl, rp in roots]
    qi = 0
    while qi < len(queue):
        if time.monotonic() > deadline or scanned >= max_scanned:
            truncated = True
            break
        r_label, r_root, cur_dir, depth = queue[qi]
        qi += 1
        try:
            with os.scandir(cur_dir) as it:
                for ent in it:
                    if scanned >= max_scanned or time.monotonic() > deadline:
                        truncated = True
                        break
                    name = ent.name
                    if not name or name in (".", ".."):
                        continue
                    name_low = name.lower()
                    try:
                        if ent.is_symlink():
                            continue
                        is_dir = ent.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_dir:
                        if name_low in _SEARCH_SKIP_DIRS:
                            continue
                        if name.startswith(".") and not q_low.startswith("."):
                            continue
                    scanned += 1
                    full_p = Path(ent.path)
                    if not is_dir and _is_sensitive_file(full_p):
                        continue
                    try:
                        rel = full_p.relative_to(r_root).as_posix()
                    except ValueError:
                        rel = name
                    rel_low = rel.lower()
                    dedup_key = str(full_p).lower() if os.name == "nt" else str(full_p)
                    if dedup_key in seen_paths:
                        continue

                    matched = False
                    score = 50
                    if not q_low:
                        # 空查询仅展示顶层项，敲 `@` 秒出当前项目结构
                        if depth == 0:
                            matched = True
                            score = 0 if is_dir else 1
                    else:
                        if name_low == q_low:
                            matched, score = True, 0
                        elif name_low.startswith(q_low):
                            matched, score = True, 1
                        elif q_low in name_low:
                            matched, score = True, 2
                        elif q_low in rel_low:
                            matched, score = True, 3
                        else:
                            # 支持以 `/` 或空格分隔的多词子串匹配
                            parts = [t for t in re.split(r"[\s/]+", q_low) if t]
                            if len(parts) > 1 and all(t in rel_low for t in parts):
                                matched, score = True, 4

                    if matched:
                        seen_paths.add(dedup_key)
                        mtime = 0.0
                        size = 0
                        try:
                            st = ent.stat(follow_symlinks=False)
                            mtime = float(st.st_mtime)
                            size = 0 if is_dir else int(st.st_size)
                        except OSError:
                            pass
                        disp_rel = rel if single_project else f"{r_label}/{rel}"
                        candidates.append((
                            (score, depth, -mtime if not q_low else 0.0, disp_rel.lower()),
                            {
                                "name": name,
                                "rel": disp_rel,
                                "path": str(full_p).replace("\\", "/"),
                                "is_dir": is_dir,
                                "size": size,
                            },
                        ))

                    if is_dir and q_low and depth + 1 < max_depth:
                        queue.append((r_label, r_root, full_p, depth + 1))
        except OSError:
            continue

    candidates.sort(key=lambda x: x[0])
    return {
        "items": [item for _, item in candidates[:cap]],
        "scope": scope_label,
        "truncated": truncated,
    }


def _write_uploaded_bytes_to_dir(up_resolved: Path, filename: str, raw_bytes: bytes) -> dict[str, Any]:
    """将原生字节流独占且原子地写入目标受限上传目录。"""
    if not raw_bytes:
        raise ValueError("文件内容为空")
    if len(raw_bytes) > MAX_UPLOAD_FILE_BYTES:
        raise ValueError(f"单个文件不能超过 {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB")
    _check_conv_upload_quota(up_resolved, len(raw_bytes))
    safe_name = _sanitize_upload_name(filename)
    ts_ms = int(time.time() * 1000)
    rand_tag = secrets.token_hex(3)
    final_name = f"web_{ts_ms}_{rand_tag}_{safe_name}"
    dest = up_resolved / final_name
    tmp_path = up_resolved / f".tmp_{secrets.token_hex(8)}"

    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw_bytes)
        os.replace(str(tmp_path), str(dest))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    ext = dest.suffix.lower()
    is_img = bool(_sniff_safe_raster_mime(ext, raw_bytes[:32]))
    return {
        "name": safe_name,
        "stored_name": final_name,
        "path": str(dest).replace("\\", "/"),
        "size": len(raw_bytes),
        "is_image": is_img,
    }


def _resolve_draft_upload_dir() -> Path:
    """获取新建会话草稿态临时上传目录，并顺手清理超 7 天的旧草稿附件。"""
    data_root = DATA_DIR.resolve()
    up_dir = DATA_DIR / "draft_uploads"
    if up_dir.exists() and up_dir.is_symlink():
        raise PermissionError("草稿上传目录存在非法符号链接")
    up_dir.mkdir(parents=True, exist_ok=True)
    up_resolved = up_dir.resolve(strict=True)
    if not up_resolved.is_relative_to(data_root):
        raise PermissionError("草稿上传目录路径越界")
    cutoff = time.time() - 7 * 24 * 3600
    try:
        checked = 0
        with os.scandir(up_resolved) as it:
            for ent in it:
                checked += 1
                if checked > 120:
                    break
                try:
                    if ent.is_file(follow_symlinks=False) and ent.stat(follow_symlinks=False).st_mtime < cutoff:
                        os.unlink(ent.path)
                except OSError:
                    continue
    except OSError:
        pass
    return up_resolved


def save_draft_uploaded_bytes(filename: str, raw_bytes: bytes) -> dict[str, Any]:
    """保存新建会话草稿态的首轮附件，供主画布直接创建会话时随首条消息引用。"""
    up_resolved = _resolve_draft_upload_dir()
    return _write_uploaded_bytes_to_dir(up_resolved, filename, raw_bytes)


def save_uploaded_bytes(conv_id: str, filename: str, raw_bytes: bytes) -> dict[str, Any]:
    """将原生字节流安全、独占且原子地写入真实会话的 `.user_uploaded/` 目录。"""
    if not UUID_RE.match(conv_id):
        raise ValueError("非法会话 ID")
    up_resolved = _resolve_conv_upload_dir(conv_id)
    return _write_uploaded_bytes_to_dir(up_resolved, filename, raw_bytes)


def save_uploaded_file(conv_id: str, filename: str, data_b64: str) -> dict[str, Any]:
    """兼容旧版 Base64 JSON 上传接口，启用严格 Base64 校验并复用原生字节落盘逻辑。"""
    try:
        raw_bytes = base64.b64decode(data_b64, validate=True)
    except Exception:
        raise ValueError("Base64 编码格式无效")
    return save_uploaded_bytes(conv_id, filename, raw_bytes)


def _write_restricted_text(path: Path, text: str) -> None:
    """以受限权限写入敏感文本文件（POSIX 下强制 0600）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{secrets.token_hex(4)}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(str(tmp), str(path))
        if os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_question_bridge_doc() -> dict[str, Any]:
    try:
        if QUESTION_BRIDGE_FILE.is_file():
            raw = json.loads(QUESTION_BRIDGE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return {"mode": "off", "web_active_ttl_sec": 1800, "active_convs": {}, "web_created_convs": {}}


def get_question_bridge_state() -> dict[str, Any]:
    """读取当前 Web 提问桥接模式及官方 `~/.gemini/config/hooks.json` 注册状态。"""
    hook_script = BASE_DIR / "ask_question_hook.py"
    with _QUESTION_BRIDGE_LOCK:
        doc = _read_question_bridge_doc()
        mode = str(doc.get("mode") or "off").strip().lower()
        if mode not in ("always", "web_active", "off"):
            mode = "off"
        hook_installed = False
        hook_enabled = False
        try:
            if HOOKS_FILE.is_file():
                hdata = json.loads(HOOKS_FILE.read_text(encoding="utf-8"))
                if isinstance(hdata, dict) and isinstance(hdata.get(QUESTION_BRIDGE_HOOK_KEY), dict):
                    hook_installed = True
                    hook_enabled = bool(hdata[QUESTION_BRIDGE_HOOK_KEY].get("enabled", True))
        except Exception:
            pass
    effective_mode = mode if (mode == "off" or (hook_installed and hook_enabled and hook_script.is_file())) else "off"
    return {
        "mode": effective_mode,
        "configured_mode": mode,
        "hook_installed": hook_installed,
        "hook_enabled": hook_enabled,
        "hook_script_exists": hook_script.is_file(),
    }


def set_question_bridge_mode(mode: str, logger: Optional[logging.Logger] = None) -> dict[str, Any]:
    """切换 Web 提问桥接模式，并安全合并更新官方 `~/.gemini/config/hooks.json`（保留用户其他 Hook）。"""
    clean_mode = str(mode or "").strip().lower()
    if clean_mode not in ("always", "web_active", "off"):
        raise ValueError("不支持的桥接模式（仅支持 always / web_active / off）")
    hook_script = (BASE_DIR / "ask_question_hook.py").resolve()
    if clean_mode != "off" and not hook_script.is_file():
        raise FileNotFoundError("未找到 ask_question_hook.py，请重新执行 install 脚本部署")

    with _QUESTION_BRIDGE_LOCK:
        doc = _read_question_bridge_doc()
        active_convs = doc.get("active_convs") if isinstance(doc.get("active_convs"), dict) else {}
        web_created = doc.get("web_created_convs") if isinstance(doc.get("web_created_convs"), dict) else {}
        now = time.time()
        pruned = {
            k: int(v)
            for k, v in active_convs.items()
            if isinstance(k, str) and isinstance(v, (int, float)) and (now - float(v)) < 7200
        }
        pruned_created = {
            k: int(v)
            for k, v in web_created.items()
            if isinstance(k, str) and isinstance(v, (int, float)) and (now - float(v)) < 86400
        }
        new_doc = {
            "mode": clean_mode,
            "web_active_ttl_sec": int(doc.get("web_active_ttl_sec") or 1800),
            "active_convs": pruned,
            "web_created_convs": pruned_created,
            "updated_at": int(now),
        }
        _write_restricted_text(QUESTION_BRIDGE_FILE, json.dumps(new_doc, ensure_ascii=False, indent=2) + "\n")

        hdata: dict[str, Any] = {}
        if HOOKS_FILE.is_file():
            try:
                parsed = json.loads(HOOKS_FILE.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    hdata = parsed
                else:
                    raise ValueError("~/.gemini/config/hooks.json 格式异常（根节点非 JSON 对象），已中止写入以防覆盖")
            except json.JSONDecodeError as exc:
                raise ValueError(f"~/.gemini/config/hooks.json JSON 解析失败：{exc}")

        py_exe = sys.executable or ("python" if os.name == "nt" else "python3")
        cmd_str = f'"{py_exe}" "{hook_script}"'
        hdata[QUESTION_BRIDGE_HOOK_KEY] = {
            "enabled": clean_mode != "off",
            "PreToolUse": [
                {
                    "matcher": "^ask_question$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": cmd_str,
                            "timeout": 10,
                        }
                    ],
                }
            ],
        }
        _write_restricted_text(HOOKS_FILE, json.dumps(hdata, ensure_ascii=False, indent=2) + "\n")

    if logger:
        logger.info("Web 提问桥接模式已更新: mode=%s", clean_mode)
    return get_question_bridge_state()


# --- 斜杠命令自动发现与展开 + 真实 /compact 压缩续聊引擎 ---
_SLASH_CACHE_LOCK = threading.Lock()
_SLASH_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_INTERNAL_ONLY_SKILLS = {
    "swarm_monitor",
    "swarm_pane",
    "swarm_narrator",
    "permissioned-github",
    "conversations",
}

_BUILTIN_WORKFLOW_SLASH_CMDS: list[dict[str, Any]] = [
    {
        "name": "plan",
        "kind": "workflow",
        "badge": "规划",
        "arg_hint": "<任务描述>",
        "description": "先只读探索代码、澄清需求并产出可审阅的实施计划，经你确认后再修改代码",
        "desktop_only": False,
        "directive": (
            "先进入只读规划模式：充分阅读相关代码并梳理设计方案，输出清晰的实施计划"
            "（关键改动文件、步骤与验证方式），在获得用户明确确认前不要修改源码文件。"
        ),
    },
    {
        "name": "grill-me",
        "kind": "workflow",
        "badge": "访谈",
        "arg_hint": "<需求或方案>",
        "description": "动手前逐题追问关键设计决策并给出推荐选项（配合 Web 提问桥接可直接在手机点选）",
        "desktop_only": False,
        "directive": (
            "在开始实现之前，围绕关键设计决策与边界条件逐题向用户发问（每次聚焦核心问题并给出推荐选项），"
            "等需求全部对齐后再动手实现。"
        ),
    },
    {
        "name": "goal",
        "kind": "workflow",
        "badge": "目标模式",
        "arg_hint": "<最终目标>",
        "description": "持续自主推进直到端到端验证目标完全达成，中途不无故停下确认",
        "desktop_only": False,
        "directive": (
            "以端到端达成目标为导向持续推进：自主拆解步骤、编写与修改代码、运行实测验证并修复发现的问题，"
            "除非遇到必须由用户拍板的高风险或外部阻塞，否则不要中途停下，直到目标彻底验证通过。"
        ),
    },
    {
        "name": "schedule",
        "kind": "workflow",
        "badge": "定时任务",
        "arg_hint": "<延时或 Cron> <任务>",
        "description": "在当前会话设置一次性延时提醒或周期性 Cron 定时任务",
        "desktop_only": False,
        "directive": "请使用内置 schedule 工具按用户要求在当前会话中创建定时提醒或周期性 Cron 任务，并回显设定详情。",
    },
    {
        "name": "browser",
        "kind": "workflow",
        "badge": "浏览器",
        "arg_hint": "<网页任务>",
        "description": "委派内置浏览器子代理打开网页、交互操作与截图验证",
        "desktop_only": False,
        "directive": "请直接委派内置 browser 子代理完成以下网页浏览、交互操作或页面验证任务，并返回验证结果。",
    },
    {
        "name": "learn",
        "kind": "workflow",
        "badge": "沉淀规则",
        "arg_hint": "[经验或纠偏]",
        "description": "把本会话的纠偏、偏好或复杂配置沉淀为持久化的 Rule 或 Skill 提案",
        "desktop_only": False,
        "directive": (
            "请梳理本会话中用户的纠偏、偏好或已解决的复杂配置，给出可复用的 Rule 或 Skill 草案（含建议落盘路径），"
            "经用户确认后再写入对应配置目录。"
        ),
    },
]

_DESKTOP_ONLY_SLASH_CMDS: list[dict[str, Any]] = [
    {
        "name": "compact",
        "kind": "desktop_only",
        "badge": "仅桌面端",
        "arg_hint": "[保留重点]",
        "description": "原地压缩上下文（需桌面端或官方 Remote Control；接近上限时桌面端会自动压缩）",
        "desktop_only": True,
    },
    {
        "name": "boost",
        "kind": "desktop_only",
        "badge": "仅桌面端",
        "arg_hint": "<复杂任务>",
        "description": "多代理深度推理引擎（需在桌面端或官方 Remote Control 触发）",
        "desktop_only": True,
    },
    {
        "name": "teamwork",
        "kind": "desktop_only",
        "badge": "仅桌面端",
        "arg_hint": "<大型项目>",
        "description": "多代理协作团队模式（需在桌面端或官方 Remote Control 触发）",
        "desktop_only": True,
    },
    {
        "name": "btw",
        "kind": "desktop_only",
        "badge": "仅桌面端",
        "arg_hint": "<旁路问题>",
        "description": "不写入主历史的只读旁路提问（需在桌面端或官方 Remote Control 触发）",
        "desktop_only": True,
    },
]


def _parse_skill_frontmatter(skill_md: Path) -> Optional[dict[str, Any]]:
    """轻量解析 SKILL.md 的 YAML frontmatter（纯标准库，支持单行与多行折叠描述）。"""
    try:
        with open(skill_md, "rb") as f:
            head = f.read(8192).decode("utf-8", errors="replace")
    except OSError:
        return None
    if not head.startswith("---"):
        return None
    lines = head.splitlines()
    end_idx = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx <= 0:
        return None

    meta: dict[str, str] = {}
    i = 1
    while i < end_idx:
        ln = lines[i]
        m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", ln)
        if m:
            k = m.group(1).strip().lower()
            v = m.group(2).strip()
            if v in (">", ">-", "|", "|-"):
                buf: list[str] = []
                i += 1
                while i < end_idx and (lines[i].startswith("  ") or lines[i].startswith("\t") or not lines[i].strip()):
                    buf.append(lines[i].strip())
                    i += 1
                meta[k] = " ".join(x for x in buf if x).strip()
                continue
            meta[k] = v.strip('"').strip("'")
        i += 1

    if meta.get("disable-slash-command", "").lower() in ("true", "yes", "1"):
        return None
    name = (meta.get("name") or skill_md.parent.name).strip()
    if not name or name.lower() in _INTERNAL_ONLY_SKILLS:
        return None
    desc = (meta.get("description") or "").strip()
    if len(desc) > 160:
        desc = desc[:157].rstrip() + "..."
    return {
        "name": name,
        "description": desc or f"调用技能 /{name}",
        "skill_path": str(skill_md.resolve()).replace("\\", "/"),
    }


_HOST_META_CACHE: tuple[float, dict[str, Any]] = (0.0, {})
_PLUGINS_CACHE: tuple[float, list[dict[str, Any]]] = (0.0, [])


def _read_host_ui_meta() -> dict[str, Any]:
    """脱敏读取 config.json 中用于原生 UI 展示的只读状态（主机名、权限预设档位、终端沙盒开关）。"""
    global _HOST_META_CACHE
    now = time.time()
    if _HOST_META_CACHE[1] and (now - _HOST_META_CACHE[0]) < 20.0:
        return dict(_HOST_META_CACHE[1])

    sys_host = socket.gethostname()
    remote_host = ""
    preset_key = "auto"
    preset_label = "Auto"
    sandbox_on = False
    greeting_name = ""

    cfg_p = GEMINI_HOME / "config" / "config.json"
    try:
        if cfg_p.is_file():
            obj = json.loads(cfg_p.read_text(encoding="utf-8", errors="replace"))
            us = obj.get("userSettings") if isinstance(obj, dict) else None
            if isinstance(us, dict):
                rh = str(us.get("remoteControlHostname") or "").strip()
                if rh and len(rh) <= 80:
                    remote_host = rh
                raw_preset = str(us.get("permissionPreset") or "").strip().upper()
                if "TURBO" in raw_preset:
                    preset_key, preset_label = "turbo", "Turbo"
                elif "PLAN" in raw_preset:
                    preset_key, preset_label = "plan", "Plan"
                elif "ACCEPT_EDITS" in raw_preset or "EDIT" in raw_preset:
                    preset_key, preset_label = "accept-edits", "Accept Edits"
                elif "ASK" in raw_preset or "STRICT" in raw_preset or "MANUAL" in raw_preset:
                    preset_key, preset_label = "ask", "Ask"
                elif "AUTO" in raw_preset:
                    preset_key, preset_label = "auto", "Auto"
                elif raw_preset:
                    short = raw_preset.replace("AGENT_PERMISSION_PRESET_", "").replace("_", " ").title()
                    preset_key, preset_label = short.lower(), short[:24]
                sandbox_on = bool(us.get("enableTerminalSandbox", False))
    except Exception:
        pass

    env_user = (os.environ.get("USERNAME") or os.environ.get("USER") or "").strip()
    if remote_host and "-" in remote_host:
        lead = remote_host.split("-", 1)[0].strip()
        if lead and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{1,23}", lead):
            greeting_name = lead
    if not greeting_name and env_user and not env_user.isdigit() and len(env_user) <= 24:
        greeting_name = env_user

    meta = {
        "hostname": remote_host or sys_host,
        "system_hostname": sys_host,
        "remote_hostname": remote_host,
        "permission_preset": preset_key,
        "permission_label": preset_label,
        "terminal_sandbox": sandbox_on,
        "greeting_name": greeting_name,
    }
    _HOST_META_CACHE = (now, meta)
    return dict(meta)


def list_installed_plugins(force: bool = False) -> list[dict[str, Any]]:
    """只读扫描 ~/.gemini/config/plugins 下的已安装插件元数据与技能列表（绝不读取 auth/凭据）。"""
    global _PLUGINS_CACHE
    now = time.time()
    if not force and _PLUGINS_CACHE[1] and (now - _PLUGINS_CACHE[0]) < 30.0:
        return list(_PLUGINS_CACHE[1])

    cfg_map: dict[str, dict[str, Any]] = {}
    cfg_p = GEMINI_HOME / "config" / "config.json"
    try:
        if cfg_p.is_file():
            obj = json.loads(cfg_p.read_text(encoding="utf-8", errors="replace"))
            plugs = obj.get("plugins") if isinstance(obj, dict) else None
            if isinstance(plugs, dict):
                for k, v in plugs.items():
                    if isinstance(v, dict):
                        cfg_map[str(k).strip().lower()] = v
    except Exception:
        pass

    plugs_root = GEMINI_HOME / "config" / "plugins"
    out: list[dict[str, Any]] = []
    if plugs_root.is_dir():
        try:
            dirs = sorted(plugs_root.iterdir(), key=lambda x: x.name.lower())
        except OSError:
            dirs = []
        for pdir in dirs:
            if not pdir.is_dir() or pdir.is_symlink() or pdir.name.startswith("."):
                continue
            pid = pdir.name
            pcfg = cfg_map.get(pid.lower()) or {}
            enabled = pcfg.get("enabled") is not False
            inst = pcfg.get("installedFrom") if isinstance(pcfg.get("installedFrom"), dict) else {}

            meta_obj: dict[str, Any] = {}
            pj = pdir / "plugin.json"
            if pj.is_file():
                try:
                    raw = json.loads(pj.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(raw, dict):
                        meta_obj = raw
                except Exception:
                    meta_obj = {}

            display_name = str(
                meta_obj.get("displayName") or meta_obj.get("display_name") or meta_obj.get("name") or pid
            ).strip()
            version = str(meta_obj.get("version") or inst.get("version") or "").strip()
            desc = str(meta_obj.get("description") or "").strip()
            marketplace = str(inst.get("marketplace") or "").strip()

            skills: list[dict[str, str]] = []
            sdir = pdir / "skills"
            if sdir.is_dir():
                try:
                    for schild in sorted(sdir.iterdir(), key=lambda x: x.name.lower()):
                        if not schild.is_dir():
                            continue
                        smd = schild / "SKILL.md"
                        if not smd.is_file():
                            continue
                        parsed = _parse_skill_frontmatter(smd)
                        if parsed:
                            skills.append({
                                "name": str(parsed.get("name") or schild.name),
                                "description": str(parsed.get("description") or "")[:160],
                            })
                except OSError:
                    pass

            has_mcp = (pdir / "mcp.json").is_file() or (pdir / "mcp_config.json").is_file()
            has_hooks = (pdir / "hooks.json").is_file()
            has_sidecars = (pdir / "sidecars").is_dir()
            has_rules = (pdir / "rules").is_dir()

            out.append({
                "id": pid,
                "name": display_name,
                "version": version[:32],
                "description": desc[:260],
                "marketplace": marketplace[:64],
                "enabled": enabled,
                "skills": skills,
                "skill_count": len(skills),
                "has_mcp": has_mcp,
                "has_hooks": has_hooks,
                "has_sidecars": has_sidecars,
                "has_rules": has_rules,
            })

    out.sort(key=lambda x: (not x["enabled"], x["name"].lower()))
    _PLUGINS_CACHE = (now, out)
    return list(out)


_OFFICIAL_USAGE_LOCK = threading.Lock()
_OFFICIAL_USAGE_DISK = DATA_DIR / "official_usage_cache.json"
_OFFICIAL_USAGE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None, "error": "", "loading": False}
_DISK_USAGE_LOCK = threading.Lock()
_DISK_USAGE_CACHE: tuple[float, Optional[dict[str, Any]]] = (0.0, None)
_PLUGIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_SAFE_SUBPROC_BLOCK_PREFIXES = ("ANTIGRAVITY_", "WEB_ACCESS_", "CLOUDFLARE_TUNNEL_")
_LOG_SECRET_RE = re.compile(r"(--token\s+|Bearer\s+|eyJ[A-Za-z0-9_-]{16,})[^\s\"']*")


def _atomic_write_json(path: Path, obj: Any) -> None:
    """原子写入 UTF-8 JSON 文件，保留目录并防止中途崩溃损坏配置文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _clean_subproc_env() -> dict[str, str]:
    return {
        k: v for k, v in os.environ.items()
        if not any(k.startswith(p) for p in _SAFE_SUBPROC_BLOCK_PREFIXES)
    }


def _invalidate_slash_cache() -> None:
    with _SLASH_CACHE_LOCK:
        _SLASH_CACHE.clear()


def toggle_installed_plugin(plugin_id: str, enabled: bool, logger: Optional[logging.Logger] = None) -> dict[str, Any]:
    """启用或禁用已安装插件：优先调用官方 `agy plugin enable/disable`，缺失 CLI 时原子更新 config.json。"""
    global _PLUGINS_CACHE
    pid = (plugin_id or "").strip()
    if not pid or not _PLUGIN_ID_RE.match(pid):
        raise ValueError("非法插件名称")
    plugs_root = (GEMINI_HOME / "config" / "plugins").resolve()
    target_dir = GEMINI_HOME / "config" / "plugins" / pid
    if not target_dir.is_dir() or target_dir.is_symlink():
        raise FileNotFoundError(f"未找到插件：{pid}")
    if not target_dir.resolve().is_relative_to(plugs_root):
        raise PermissionError("非法插件路径")

    via = "config"
    agy_bin = _discover_agy_binary()
    if agy_bin:
        action = "enable" if enabled else "disable"
        try:
            proc = subprocess.run(
                [agy_bin, "plugin", action, pid],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
                env=_clean_subproc_env(),
            )
            if proc.returncode == 0:
                via = "agy-cli"
            else:
                err_txt = (proc.stderr or proc.stdout or "").strip()
                if logger:
                    logger.warning("agy plugin %s %s 返回 %d: %s，回退 config.json", action, pid, proc.returncode, err_txt[:200])
        except Exception as exc:
            if logger:
                logger.warning("调用 agy plugin 异常: %s，回退 config.json", exc)

    if via == "config":
        cfg_p = GEMINI_HOME / "config" / "config.json"
        obj: dict[str, Any] = {}
        if cfg_p.is_file():
            raw = json.loads(cfg_p.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, dict):
                obj = raw
        plugs = obj.get("plugins")
        if not isinstance(plugs, dict):
            plugs = {}
            obj["plugins"] = plugs
        entry = plugs.get(pid)
        if not isinstance(entry, dict):
            entry = {}
            plugs[pid] = entry
        entry["enabled"] = bool(enabled)
        _atomic_write_json(cfg_p, obj)

    _PLUGINS_CACHE = (0.0, [])
    _invalidate_slash_cache()
    if logger:
        logger.info("插件状态已更新 id=%s enabled=%s via=%s", pid, enabled, via)
    return {"id": pid, "enabled": bool(enabled), "via": via, "plugins": list_installed_plugins(force=True)}


def _sanitize_mcp_server_entry(
    name: str,
    cfg: dict[str, Any],
    *,
    source: str,
    plugin_id: str = "",
    editable: bool = False,
) -> dict[str, Any]:
    cmd = str(cfg.get("command") or "").strip()
    args = cfg.get("args") if isinstance(cfg.get("args"), list) else []
    url = str(cfg.get("serverUrl") or cfg.get("url") or cfg.get("httpUrl") or "").strip()
    transport = "http" if url else ("stdio" if cmd else str(cfg.get("type") or "unknown"))
    disabled = bool(cfg.get("disabled", False) or cfg.get("enabled") is False)
    env_keys = sorted(str(k) for k in cfg["env"].keys())[:20] if isinstance(cfg.get("env"), dict) else []
    header_keys = sorted(str(k) for k in cfg["headers"].keys())[:20] if isinstance(cfg.get("headers"), dict) else []
    safe_args = [str(a)[:100] for a in args[:8] if not _LOG_SECRET_RE.search(str(a))]
    target_desc = url.split("?", 1)[0][:120] if url else (f"{Path(cmd).name} {' '.join(safe_args)}".strip()[:140] if cmd else "")
    return {
        "name": name[:80],
        "transport": transport,
        "target": target_desc,
        "enabled": not disabled,
        "source": source,
        "plugin_id": plugin_id,
        "editable": editable,
        "env_keys": env_keys,
        "header_keys": header_keys,
    }


def list_mcp_servers() -> list[dict[str, Any]]:
    """合并读取全局 mcp_config.json（可开关）与已安装插件内 MCP 声明（只读，绝不泄露 env/headers 值）。"""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    global_p = GEMINI_HOME / "config" / "mcp_config.json"
    if global_p.is_file():
        try:
            raw = json.loads(global_p.read_text(encoding="utf-8", errors="replace"))
            servers = raw.get("mcpServers") if isinstance(raw, dict) else None
            if isinstance(servers, dict):
                for sname, scfg in sorted(servers.items(), key=lambda kv: str(kv[0]).lower()):
                    if isinstance(scfg, dict):
                        out.append(_sanitize_mcp_server_entry(str(sname), scfg, source="user", editable=True))
                        seen.add(("user", str(sname).lower()))
        except Exception:
            pass

    disabled_plugs = _get_disabled_plugins()
    plugs_root = GEMINI_HOME / "config" / "plugins"
    if plugs_root.is_dir():
        try:
            pdirs = sorted(plugs_root.iterdir(), key=lambda x: x.name.lower())
        except OSError:
            pdirs = []
        for pdir in pdirs:
            if not pdir.is_dir() or pdir.is_symlink():
                continue
            pid = pdir.name
            p_enabled = pid.lower() not in disabled_plugs
            for fname in ("mcp_config.json", "mcp.json"):
                mp = pdir / fname
                if not mp.is_file():
                    continue
                try:
                    raw = json.loads(mp.read_text(encoding="utf-8", errors="replace"))
                    servers = raw.get("mcpServers") if isinstance(raw, dict) else None
                    if not isinstance(servers, dict) and isinstance(raw, dict) and any(
                        isinstance(v, dict) and (v.get("command") or v.get("url") or v.get("serverUrl"))
                        for v in raw.values()
                    ):
                        servers = raw
                    if isinstance(servers, dict):
                        for sname, scfg in sorted(servers.items(), key=lambda kv: str(kv[0]).lower()):
                            if not isinstance(scfg, dict):
                                continue
                            key = (pid.lower(), str(sname).lower())
                            if key in seen:
                                continue
                            seen.add(key)
                            item = _sanitize_mcp_server_entry(
                                str(sname), scfg, source="plugin", plugin_id=pid, editable=False
                            )
                            if not p_enabled:
                                item["enabled"] = False
                            out.append(item)
                except Exception:
                    continue
    return out


def toggle_mcp_server(name: str, enabled: bool, logger: Optional[logging.Logger] = None) -> dict[str, Any]:
    """启用/禁用全局 mcp_config.json 中的 MCP 服务器（优先调用 `agy mcp enable/disable`）。"""
    sname = (name or "").strip()
    if not sname or len(sname) > 80 or any(ch in sname for ch in "\r\n\t\x00"):
        raise ValueError("非法 MCP 服务器名称")

    global_p = GEMINI_HOME / "config" / "mcp_config.json"
    raw_obj: dict[str, Any] = {}
    if global_p.is_file():
        loaded = json.loads(global_p.read_text(encoding="utf-8", errors="replace"))
        if isinstance(loaded, dict):
            raw_obj = loaded
    servers = raw_obj.get("mcpServers")
    if not isinstance(servers, dict) or sname not in servers:
        raise FileNotFoundError(f"全局 mcp_config.json 中未找到 MCP 服务器：{sname}（插件内置 MCP 请直接开关对应插件）")

    via = "config"
    agy_bin = _discover_agy_binary()
    if agy_bin:
        action = "enable" if enabled else "disable"
        try:
            proc = subprocess.run(
                [agy_bin, "mcp", action, sname],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
                env=_clean_subproc_env(),
            )
            if proc.returncode == 0:
                via = "agy-cli"
        except Exception:
            pass

    if via == "config":
        scfg = servers.get(sname)
        if isinstance(scfg, dict):
            scfg["disabled"] = not bool(enabled)
            _atomic_write_json(global_p, raw_obj)

    if logger:
        logger.info("MCP 状态已更新 name=%s enabled=%s via=%s", sname, enabled, via)
    return {"name": sname, "enabled": bool(enabled), "via": via, "servers": list_mcp_servers()}


def _refresh_official_usage_worker() -> None:
    try:
        agy_bin = _discover_agy_binary()
        if not agy_bin:
            with _OFFICIAL_USAGE_LOCK:
                _OFFICIAL_USAGE_CACHE["loading"] = False
                _OFFICIAL_USAGE_CACHE["error"] = "未检测到 agy CLI"
            return
        proc = subprocess.run(
            [agy_bin, "usage", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
            env=_clean_subproc_env(),
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:200]
            with _OFFICIAL_USAGE_LOCK:
                _OFFICIAL_USAGE_CACHE["loading"] = False
                _OFFICIAL_USAGE_CACHE["error"] = err
            return
        raw_out = (proc.stdout or "").strip()
        j_start = raw_out.find("{")
        if j_start < 0:
            raise ValueError("agy usage 未返回有效 JSON")
        parsed = json.loads(raw_out[j_start:])
        cmd_data = ((parsed.get("command") or {}).get("data")) if isinstance(parsed, dict) else None
        raw_groups = cmd_data.get("groups") if isinstance(cmd_data, dict) else None
        groups: list[dict[str, Any]] = []
        if isinstance(raw_groups, list):
            for g in raw_groups:
                if not isinstance(g, dict):
                    continue
                buckets_out: list[dict[str, Any]] = []
                for b in (g.get("buckets") or []):
                    if not isinstance(b, dict):
                        continue
                    frac = b.get("remaining_fraction")
                    pct = round(max(0.0, min(1.0, float(frac))) * 100.0, 1) if frac is not None else None
                    rt = str(b.get("reset_time") or "")
                    if rt.startswith("1970-01-01"):
                        rt = ""
                    buckets_out.append({
                        "id": str(b.get("id") or ""),
                        "name": str(b.get("name") or ""),
                        "window": str(b.get("window") or ""),
                        "remaining_pct": pct,
                        "reset_time": rt,
                        "description": str(b.get("description") or "")[:180],
                    })
                groups.append({
                    "name": str(g.get("name") or ""),
                    "description": str(g.get("description") or "")[:220],
                    "buckets": buckets_out,
                })
        now_ts = time.time()
        payload = {
            "groups": groups,
            "description": str((cmd_data or {}).get("description") or "")[:360],
            "updated_at": round(now_ts, 3),
        }
        try:
            _atomic_write_json(_OFFICIAL_USAGE_DISK, payload)
        except OSError:
            pass
        with _OFFICIAL_USAGE_LOCK:
            _OFFICIAL_USAGE_CACHE["ts"] = now_ts
            _OFFICIAL_USAGE_CACHE["data"] = payload
            _OFFICIAL_USAGE_CACHE["error"] = ""
            _OFFICIAL_USAGE_CACHE["loading"] = False
    except Exception as exc:
        with _OFFICIAL_USAGE_LOCK:
            _OFFICIAL_USAGE_CACHE["loading"] = False
            _OFFICIAL_USAGE_CACHE["error"] = str(exc)[:180]


def get_official_usage_quota(refresh: bool = False) -> dict[str, Any]:
    """返回官方 `agy usage --json` 账号配额（5 分钟内存+磁盘缓存，后台线程刷新绝不阻塞 HTTP）。"""
    agy_bin = _discover_agy_binary()
    now = time.time()
    need_spawn = False
    with _OFFICIAL_USAGE_LOCK:
        if _OFFICIAL_USAGE_CACHE["data"] is None and _OFFICIAL_USAGE_DISK.is_file():
            try:
                disk = json.loads(_OFFICIAL_USAGE_DISK.read_text(encoding="utf-8"))
                if isinstance(disk, dict) and isinstance(disk.get("groups"), list):
                    _OFFICIAL_USAGE_CACHE["data"] = disk
                    _OFFICIAL_USAGE_CACHE["ts"] = float(disk.get("updated_at") or 0.0)
            except Exception:
                pass
        age = now - float(_OFFICIAL_USAGE_CACHE["ts"] or 0.0)
        if agy_bin and not _OFFICIAL_USAGE_CACHE["loading"] and (refresh or _OFFICIAL_USAGE_CACHE["data"] is None or age > 300.0):
            _OFFICIAL_USAGE_CACHE["loading"] = True
            need_spawn = True
        snap_data = _OFFICIAL_USAGE_CACHE["data"]
        snap_loading = bool(_OFFICIAL_USAGE_CACHE["loading"])
        snap_err = str(_OFFICIAL_USAGE_CACHE["error"] or "")

    if need_spawn:
        threading.Thread(target=_refresh_official_usage_worker, name="agy-usage-refresh", daemon=True).start()

    return {
        "available": bool(agy_bin),
        "loading": snap_loading,
        "error": snap_err,
        "groups": (snap_data or {}).get("groups") or [],
        "description": (snap_data or {}).get("description") or "",
        "updated_at": (snap_data or {}).get("updated_at") or 0,
    }


_SIDECAR_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_SIDECAR_CTRL_LOCK = threading.Lock()
_SELF_SIDECAR_IDS = {"antigravity-web", Path(__file__).resolve().parent.name}


def _resolve_registered_sidecar(sidecar_id: str) -> tuple[str, Path, dict[str, Any]]:
    """严格白名单解析 ~/.gemini/config/sidecars/<id>/sidecar.json，拒绝路径穿越与符号链接。"""
    sid = str(sidecar_id or "").strip()
    if not sid or not _SIDECAR_ID_RE.fullmatch(sid) or ".." in sid:
        raise ValueError("无效的 Sidecar ID")
    sc_root = (GEMINI_HOME / "config" / "sidecars").resolve()
    target_dir = sc_root / sid
    if not target_dir.exists() or target_dir.is_symlink() or not target_dir.is_dir():
        raise FileNotFoundError(f"未找到已注册 Sidecar：{sid}")
    resolved_dir = target_dir.resolve()
    if resolved_dir.parent != sc_root:
        raise PermissionError("拒绝访问 Sidecar 目录之外的路径")
    sj = resolved_dir / "sidecar.json"
    if not sj.is_file() or sj.is_symlink():
        raise FileNotFoundError(f"Sidecar 缺少 sidecar.json：{sid}")
    obj = json.loads(sj.read_text(encoding="utf-8", errors="replace"))
    if not isinstance(obj, dict):
        raise ValueError("sidecar.json 格式无效")
    return sid, resolved_dir, obj


def _read_sidecar_log_tail(sid: str, max_lines: int = 60, query: str = "") -> dict[str, Any]:
    """读取并脱敏指定 Sidecar 的最近日志尾部，可选不区分大小写关键字过滤。"""
    limit = max(1, min(int(max_lines or 60), 200))
    kw = str(query or "").strip()[:80].lower()
    log_path = GEMINI_HOME / "antigravity" / "sidecar_data" / sid / "logs" / "sidecar.log"
    if not log_path.is_file() or log_path.is_symlink():
        return {"lines": [], "total": 0, "matched": 0, "mtime": 0.0, "size": 0}
    try:
        st = log_path.stat()
        sz = int(st.st_size)
        read_cap = 32768
        with open(log_path, "rb") as f:
            if sz > read_cap:
                f.seek(sz - read_cap)
            chunk = f.read().decode("utf-8", errors="replace")
        raw_lines = chunk.splitlines()
        if sz > read_cap and raw_lines:
            raw_lines = raw_lines[1:]
        redacted = [_LOG_SECRET_RE.sub(r"\1[REDACTED]", ln)[:280] for ln in raw_lines[-200:]]
        total = len(redacted)
        if kw:
            filtered = [ln for ln in redacted if kw in ln.lower()]
        else:
            filtered = redacted
        return {
            "lines": filtered[-limit:],
            "total": total,
            "matched": len(filtered),
            "mtime": float(st.st_mtime),
            "size": sz,
        }
    except OSError:
        return {"lines": [], "total": 0, "matched": 0, "mtime": 0.0, "size": 0}


def _read_sidecar_pid_status(sid: str, obj: dict[str, Any]) -> tuple[Optional[bool], Optional[int], bool]:
    """检查 Sidecar 的 data/server.pid 存活状态与进程身份（exe + ctime），防止误伤复用 PID。"""
    pid_file = GEMINI_HOME / "antigravity" / "sidecar_data" / sid / "data" / "server.pid"
    if not pid_file.is_file() or pid_file.is_symlink():
        return None, None, False
    try:
        prec = json.loads(pid_file.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(prec, dict):
            return None, None, False
        p_val = int(prec.get("pid") or 0)
        if p_val <= 4:
            return False, None, False
        alive = _is_pid_alive(p_val)
        if alive is not True:
            return alive, None, False
        if p_val in (os.getpid(), os.getppid()):
            return True, p_val, False
        exe_name, proc_ctime = _get_process_identity(p_val)
        expected_exe = Path(str(obj.get("command") or "")).name.lower()
        exe_ok = (not expected_exe) or (bool(exe_name) and exe_name == expected_exe)
        rec_ctime = prec.get("ctime")
        ctime_ok = False
        if rec_ctime is not None and proc_ctime is not None:
            try:
                ctime_ok = abs(float(proc_ctime) - float(rec_ctime)) <= 3.0
            except (TypeError, ValueError):
                ctime_ok = False
        return True, p_val, bool(exe_ok and ctime_ok)
    except Exception:
        return None, None, False


def _read_config_sidecars_map() -> dict[str, dict[str, Any]]:
    cfg_p = GEMINI_HOME / "config" / "config.json"
    if not cfg_p.is_file():
        return {}
    try:
        raw = json.loads(cfg_p.read_text(encoding="utf-8", errors="replace"))
        sc_map = raw.get("sidecars") if isinstance(raw, dict) else None
        if isinstance(sc_map, dict):
            return {str(k): v for k, v in sc_map.items() if isinstance(v, dict)}
    except Exception:
        pass
    return {}


def list_system_sidecars_and_hooks() -> dict[str, Any]:
    """读取本机 sidecars（含 config.json 启用态与可控能力）与 hooks 配置及脱敏运行日志尾。"""
    sidecars: list[dict[str, Any]] = []
    sc_root = GEMINI_HOME / "config" / "sidecars"
    sc_cfg_map = _read_config_sidecars_map()
    if sc_root.is_dir():
        try:
            dirs = sorted(sc_root.iterdir(), key=lambda x: x.name.lower())
        except OSError:
            dirs = []
        for d in dirs:
            if not d.is_dir() or d.is_symlink():
                continue
            sid = d.name
            if not _SIDECAR_ID_RE.fullmatch(sid):
                continue
            sj = d / "sidecar.json"
            if not sj.is_file() or sj.is_symlink():
                continue
            try:
                obj = json.loads(sj.read_text(encoding="utf-8", errors="replace"))
                if not isinstance(obj, dict):
                    continue
            except Exception:
                continue
            cmd_str = str(obj.get("builtin") or Path(str(obj.get("command") or "")).name or "")
            args_list = obj.get("args") if isinstance(obj.get("args"), list) else []
            env_keys = sorted(str(k) for k in obj["env"].keys())[:20] if isinstance(obj.get("env"), dict) else []
            log_info = _read_sidecar_log_tail(sid, max_lines=60)
            pid_alive, pid_val, pid_verified = _read_sidecar_pid_status(sid, obj)
            cfg_entry = sc_cfg_map.get(sid) or {}
            enabled = bool(cfg_entry.get("enabled", pid_alive is True))
            restart_policy = str(obj.get("restart_policy") or "never")[:24]
            is_self = sid in _SELF_SIDECAR_IDS
            sidecars.append({
                "id": sid,
                "display_name": str(obj.get("display_name") or obj.get("displayName") or sid)[:80],
                "description": str(obj.get("description") or "")[:220],
                "kind": "schedule" if obj.get("builtin") == "schedule" else ("builtin" if obj.get("builtin") else "command"),
                "command": cmd_str[:80],
                "schedule": str(args_list[0])[:64] if obj.get("builtin") == "schedule" and args_list else "",
                "restart_policy": restart_policy,
                "env_keys": env_keys,
                "enabled": enabled,
                "is_self": is_self,
                "can_toggle": not is_self,
                "can_restart": bool(not is_self and enabled and pid_alive is True and pid_verified and restart_policy != "never"),
                "pid": pid_val if (pid_alive is True) else None,
                "alive": pid_alive,
                "log_mtime": log_info["mtime"],
                "log_total": log_info["total"],
                "log_tail": log_info["lines"],
            })

    hooks: list[dict[str, Any]] = []
    hk_path = GEMINI_HOME / "config" / "hooks.json"
    if hk_path.is_file():
        try:
            raw = json.loads(hk_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, dict):
                for hname, hcfg in sorted(raw.items(), key=lambda kv: str(kv[0]).lower()):
                    if not isinstance(hcfg, dict):
                        continue
                    events: list[dict[str, Any]] = []
                    for ev_name, ev_list in hcfg.items():
                        if ev_name == "enabled" or not isinstance(ev_list, list):
                            continue
                        for item in ev_list:
                            if isinstance(item, dict):
                                events.append({
                                    "event": str(ev_name)[:32],
                                    "matcher": str(item.get("matcher") or "*")[:64],
                                    "count": len(item.get("hooks") or []) if isinstance(item.get("hooks"), list) else 1,
                                })
                    hooks.append({
                        "name": str(hname)[:80],
                        "enabled": hcfg.get("enabled") is not False,
                        "events": events,
                    })
        except Exception:
            pass
    return {"sidecars": sidecars, "hooks": hooks}


def read_sidecar_logs(sidecar_id: str, max_lines: int = 100, query: str = "") -> dict[str, Any]:
    """按白名单 Sidecar ID 读取脱敏运行日志尾部（支持关键字筛选）。"""
    sid, _, _ = _resolve_registered_sidecar(sidecar_id)
    info = _read_sidecar_log_tail(sid, max_lines=max_lines, query=query)
    info["id"] = sid
    return info


def control_system_sidecar(sidecar_id: str, action: str) -> dict[str, Any]:
    """受控切换已注册 Sidecar 的启用态或触发常驻进程重启（严格禁止操作当前 Web 控制台自身，绝不改写 sidecar.json）。"""
    act = str(action or "").strip().lower()
    if act not in ("enable", "disable", "restart"):
        raise ValueError("仅支持 enable / disable / restart 操作")
    sid, _, obj = _resolve_registered_sidecar(sidecar_id)
    if sid in _SELF_SIDECAR_IDS:
        raise PermissionError("为防止断开当前 Web 控制台连接，禁止在 Web 端停用或重启自身 Sidecar")

    cfg_p = GEMINI_HOME / "config" / "config.json"
    with _SIDECAR_CTRL_LOCK:
        cfg: dict[str, Any] = {}
        if cfg_p.is_file():
            raw = json.loads(cfg_p.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, dict):
                cfg = raw
        sc_map = cfg.get("sidecars")
        if not isinstance(sc_map, dict):
            sc_map = {}
            cfg["sidecars"] = sc_map
        entry = sc_map.get(sid)
        if not isinstance(entry, dict):
            entry = {"schemaVersion": 1}
            sc_map[sid] = entry

        pid_alive, pid_val, pid_verified = _read_sidecar_pid_status(sid, obj)
        restart_policy = str(obj.get("restart_policy") or "never")
        signaled = False

        if act in ("enable", "disable"):
            want_enabled = act == "enable"
            entry["enabled"] = want_enabled
            _atomic_write_json(cfg_p, cfg)
            if not want_enabled and pid_alive is True and pid_verified and pid_val:
                try:
                    os.kill(pid_val, signal.SIGTERM)
                    signaled = True
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    raise RuntimeError(f"已写入禁用状态，但结束进程失败：{exc}")
            msg = (
                "已启用（写入 config.json；若桌面端未自动拉起，可在 sidecar://dashboard 启动）"
                if want_enabled
                else (
                    "已禁用并停止运行中进程"
                    if signaled
                    else "已禁用（写入 config.json；若桌面端未即时同步，可在 sidecar://dashboard 刷新）"
                )
            )
            return {"ok": True, "id": sid, "action": act, "enabled": want_enabled, "signaled": signaled, "message": msg}

        if not bool(entry.get("enabled", False)):
            raise ValueError("该 Sidecar 当前已禁用，请先启用后再重启")
        if restart_policy == "never":
            raise ValueError("该 Sidecar 的 restart_policy 为 never，无法由桌面端自动拉起重启")
        if not (pid_alive is True and pid_verified and pid_val):
            raise ValueError("未检测到可验证的运行中 PID（定时任务类 Sidecar 无需手动重启）")
        try:
            os.kill(pid_val, signal.SIGTERM)
        except ProcessLookupError:
            raise ValueError("目标进程已退出，请刷新状态")
        except OSError as exc:
            raise RuntimeError(f"重启信号发送失败：{exc}")
        return {
            "ok": True,
            "id": sid,
            "action": "restart",
            "enabled": True,
            "signaled": True,
            "message": "已向旧进程发送退出信号，桌面端将按 restart_policy 自动拉起",
        }


_PERM_PRESET_MAP = {
    "turbo": "AGENT_PERMISSION_PRESET_TURBO",
    "auto": "AGENT_PERMISSION_PRESET_AUTO",
    "accept-edits": "AGENT_PERMISSION_PRESET_ACCEPT_EDITS",
    "ask": "AGENT_PERMISSION_PRESET_ASK",
    "plan": "AGENT_PERMISSION_PRESET_PLAN",
}


def set_permission_settings(
    preset: Optional[str] = None,
    terminal_sandbox: Optional[bool] = None,
    logger: Optional[logging.Logger] = None,
) -> dict[str, Any]:
    """安全白名单更新 ~/.gemini/config/config.json 的 permissionPreset / enableTerminalSandbox。"""
    global _HOST_META_CACHE
    cfg_p = GEMINI_HOME / "config" / "config.json"
    obj: dict[str, Any] = {}
    if cfg_p.is_file():
        raw = json.loads(cfg_p.read_text(encoding="utf-8", errors="replace"))
        if isinstance(raw, dict):
            obj = raw
    us = obj.get("userSettings")
    if not isinstance(us, dict):
        us = {}
        obj["userSettings"] = us

    changed = False
    if preset is not None:
        pk = str(preset).strip().lower()
        if pk not in _PERM_PRESET_MAP:
            raise ValueError(f"不支持的权限预设：{pk}")
        us["permissionPreset"] = _PERM_PRESET_MAP[pk]
        changed = True
    if terminal_sandbox is not None:
        us["enableTerminalSandbox"] = bool(terminal_sandbox)
        changed = True
    if not changed:
        raise ValueError("没有需要更新的权限项")

    _atomic_write_json(cfg_p, obj)
    _HOST_META_CACHE = (0.0, {})
    meta = _read_host_ui_meta()
    if logger:
        logger.info("已更新权限配置 preset=%s sandbox=%s", meta["permission_preset"], meta["terminal_sandbox"])
    return meta


def _get_git_bin() -> Optional[str]:
    return shutil.which("git")


def _run_git(repo_root: Path, args: list[str], timeout: float = 6.0) -> subprocess.CompletedProcess[str]:
    git_bin = _get_git_bin()
    if not git_bin:
        raise FileNotFoundError("本机未安装 git")
    return subprocess.run(
        [git_bin, "-c", "core.quotepath=false", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=_clean_subproc_env(),
    )


def _resolve_git_repo_for_request(project_id: str = "", hint_path: str = "", extra_shortcuts: str = "") -> Optional[Path]:
    """严格在显式授权目录范围内解析目标项目或文件路径所属的 Git 仓库根目录。"""
    candidates: list[Path] = []
    pid = (project_id or "").strip()
    if pid and pid != "outside-of-project":
        for proj in load_projects():
            if proj.get("id") == pid and proj.get("folder"):
                try:
                    candidates.append(_resolve_authorized_path(str(proj["folder"]), extra_shortcuts, must_be_dir=True))
                except Exception:
                    pass
                break
    hp = (hint_path or "").strip()
    if hp:
        try:
            cp, _, _ = _parse_path_and_lines(hp)
            rp = _resolve_authorized_path(cp, extra_shortcuts)
            candidates.append(rp if rp.is_dir() else rp.parent)
        except Exception:
            pass

    for base in candidates:
        cur = base
        for _ in range(8):
            if (cur / ".git").exists():
                try:
                    return _resolve_authorized_path(str(cur), extra_shortcuts, must_be_dir=True)
                except Exception:
                    return None
            if cur.parent == cur:
                break
            cur = cur.parent
    return None


def get_project_git_status(project_id: str = "", hint_path: str = "", extra_shortcuts: str = "") -> dict[str, Any]:
    """获取项目 Git 分支、未提交文件清单（含增删行统计）及最近提交记录。"""
    if not _get_git_bin():
        return {"is_git": False, "error": "本机未检测到 git"}
    repo_root = _resolve_git_repo_for_request(project_id=project_id, hint_path=hint_path, extra_shortcuts=extra_shortcuts)
    if repo_root is None:
        return {"is_git": False, "repo_root": "", "branch": "", "files": [], "commits": [], "total_added": 0, "total_deleted": 0}

    st_proc = _run_git(repo_root, ["status", "--porcelain=v1", "-b", "-uall"])
    if st_proc.returncode != 0:
        return {"is_git": False, "error": (st_proc.stderr or "git status 失败").strip()[:160]}

    branch = ""
    ahead = 0
    behind = 0
    raw_files: list[dict[str, Any]] = []
    for idx, line in enumerate(st_proc.stdout.splitlines()):
        if idx == 0 and line.startswith("## "):
            hdr = line[3:].strip()
            m_ab = re.search(r"\[([^\]]+)\]$", hdr)
            if m_ab:
                info = m_ab.group(1)
                ma = re.search(r"ahead\s+(\d+)", info)
                mb = re.search(r"behind\s+(\d+)", info)
                if ma:
                    ahead = int(ma.group(1))
                if mb:
                    behind = int(mb.group(1))
                hdr = hdr[: m_ab.start()].strip()
            branch = hdr.split("...", 1)[0].strip()
            continue
        if len(line) < 4:
            continue
        xy = line[:2]
        rel = line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        rel = rel.strip('"').replace("\\", "/")
        if not rel or rel.startswith("/") or ".." in Path(rel).parts:
            continue
        abs_p = repo_root / rel
        if _is_sensitive_file(abs_p):
            continue
        untracked = xy == "??"
        staged = (xy[0] not in (" ", "?"))
        code = "?" if untracked else (xy[1] if xy[1] != " " else xy[0])
        raw_files.append({
            "path": rel,
            "name": Path(rel).name,
            "abs_path": str(abs_p).replace("\\", "/"),
            "status": code,
            "xy": xy,
            "staged": staged,
            "untracked": untracked,
            "added": 0,
            "deleted": 0,
        })
        if len(raw_files) >= 160:
            break

    # 采集工作区与暂存区 numstat
    stat_map: dict[str, list[int]] = {}
    for diff_args in (["diff", "--numstat"], ["diff", "--cached", "--numstat"]):
        dp = _run_git(repo_root, diff_args)
        if dp.returncode == 0:
            for ln in dp.stdout.splitlines():
                parts = ln.split("\t")
                if len(parts) < 3:
                    continue
                a_s, d_s, r_s = parts[0], parts[1], parts[-1].strip().replace("\\", "/")
                a_n = int(a_s) if a_s.isdigit() else 0
                d_n = int(d_s) if d_s.isdigit() else 0
                pair = stat_map.setdefault(r_s, [0, 0])
                pair[0] += a_n
                pair[1] += d_n

    tot_a = 0
    tot_d = 0
    for f in raw_files:
        pair = stat_map.get(f["path"])
        if pair:
            f["added"], f["deleted"] = pair[0], pair[1]
            tot_a += pair[0]
            tot_d += pair[1]

    commits: list[dict[str, str]] = []
    lg = _run_git(repo_root, ["log", "-n", "8", "--pretty=format:%H\x1f%h\x1f%s\x1f%cr\x1f%an"])
    if lg.returncode == 0:
        for ln in lg.stdout.splitlines():
            ps = ln.split("\x1f")
            if len(ps) >= 5:
                commits.append({
                    "hash": ps[0],
                    "short": ps[1],
                    "subject": ps[2][:120],
                    "rel_time": ps[3][:32],
                    "author": ps[4][:40],
                })

    return {
        "is_git": True,
        "repo_root": str(repo_root).replace("\\", "/"),
        "repo_name": repo_root.name,
        "branch": branch or "HEAD",
        "ahead": ahead,
        "behind": behind,
        "files": raw_files,
        "total_added": tot_a,
        "total_deleted": tot_d,
        "commits": commits,
    }


def _safe_repo_rel_file(repo_root: Path, raw_file: str) -> tuple[str, Path]:
    rf = (raw_file or "").strip().replace("\\", "/")
    if not rf or "\x00" in rf or rf.startswith("-"):
        raise ValueError("非法文件路径")
    p_obj = Path(rf)
    if p_obj.is_absolute():
        abs_resolved = p_obj.resolve()
        if not abs_resolved.is_relative_to(repo_root):
            raise PermissionError("文件不在目标 Git 仓库内")
        rel = abs_resolved.relative_to(repo_root).as_posix()
    else:
        if ".." in p_obj.parts:
            raise PermissionError("拒绝路径穿越")
        abs_resolved = (repo_root / p_obj).resolve()
        if not abs_resolved.is_relative_to(repo_root):
            raise PermissionError("文件越出 Git 仓库根目录")
        rel = abs_resolved.relative_to(repo_root).as_posix()
    if _is_sensitive_file(abs_resolved):
        raise PermissionError("出于安全保护，禁止查看或操作敏感文件")
    return rel, abs_resolved


def get_project_git_diff(
    project_id: str = "",
    hint_path: str = "",
    file_path: str = "",
    staged: bool = False,
    extra_shortcuts: str = "",
) -> dict[str, Any]:
    """返回指定文件或整仓的 Unified Diff（含未跟踪纯文本文件预览，严格过滤敏感文件与截断大 Diff）。"""
    repo_root = _resolve_git_repo_for_request(
        project_id=project_id, hint_path=hint_path or file_path, extra_shortcuts=extra_shortcuts
    )
    if repo_root is None:
        raise FileNotFoundError("未找到已授权的 Git 仓库")

    max_chars = 320_000
    rel = ""
    abs_p: Optional[Path] = None
    if file_path:
        rel, abs_p = _safe_repo_rel_file(repo_root, file_path)
        args = ["diff", "--no-color", "-U3"]
        if staged:
            args.append("--cached")
        else:
            # 默认对比 HEAD（若存在），涵盖已暂存与未暂存变动
            chk_head = _run_git(repo_root, ["rev-parse", "--verify", "HEAD"])
            if chk_head.returncode == 0:
                args.append("HEAD")
        args.extend(["--", rel])
        dp = _run_git(repo_root, args, timeout=8.0)
        diff_text = dp.stdout or ""
        is_untracked = False
        if not diff_text.strip() and abs_p.is_file() and not abs_p.is_symlink():
            ut = _run_git(repo_root, ["ls-files", "--others", "--exclude-standard", "--", rel])
            if ut.returncode == 0 and ut.stdout.strip():
                is_untracked = True
                raw_b = abs_p.read_bytes()[:160_000]
                if b"\x00" in raw_b[:4096]:
                    diff_text = f"Binary file {rel} (untracked)"
                else:
                    lines = raw_b.decode("utf-8", errors="replace").splitlines()[:500]
                    hdr = f"--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(lines)} @@\n"
                    diff_text = hdr + "\n".join("+" + ln for ln in lines)
        truncated = len(diff_text) > max_chars
        if truncated:
            diff_text = diff_text[:max_chars] + "\n... (Diff 过长已截断) ..."
        return {
            "repo_root": str(repo_root).replace("\\", "/"),
            "file": rel,
            "abs_path": str(abs_p).replace("\\", "/"),
            "untracked": is_untracked,
            "diff": diff_text,
            "truncated": truncated,
        }

    args = ["diff", "--no-color", "-U3"]
    if staged:
        args.append("--cached")
    dp = _run_git(repo_root, args, timeout=8.0)
    diff_text = dp.stdout or ""
    truncated = len(diff_text) > max_chars
    if truncated:
        diff_text = diff_text[:max_chars] + "\n... (Diff 过长已截断) ..."
    return {"repo_root": str(repo_root).replace("\\", "/"), "file": "", "diff": diff_text, "truncated": truncated}


def revert_project_git_file(
    project_id: str,
    file_path: str,
    *,
    hint_path: str = "",
    extra_shortcuts: str = "",
    logger: Optional[logging.Logger] = None,
) -> dict[str, Any]:
    """安全撤销单个已跟踪文件的未提交改动（`git checkout -- <rel>`，绝不删除未跟踪新文件）。"""
    repo_root = _resolve_git_repo_for_request(
        project_id=project_id, hint_path=hint_path or file_path, extra_shortcuts=extra_shortcuts
    )
    if repo_root is None:
        raise FileNotFoundError("未找到已授权的 Git 仓库")
    rel, _ = _safe_repo_rel_file(repo_root, file_path)
    chk = _run_git(repo_root, ["ls-files", "--error-unmatch", "--", rel])
    if chk.returncode != 0:
        raise ValueError("该文件尚未被 Git 跟踪（为防止误删新建文件，不支持在此直接删除）")
    # 若已暂存则先 unstage 再恢复工作区
    _run_git(repo_root, ["reset", "HEAD", "--", rel])
    res = _run_git(repo_root, ["checkout", "--", rel])
    if res.returncode != 0:
        raise RuntimeError((res.stderr or "撤销文件失败").strip()[:200])
    if logger:
        logger.warning("已通过 Web Git 工作台撤销文件改动 repo=%s file=%s", repo_root.name, rel)
    return {"ok": True, "file": rel}


def get_conversations_disk_usage() -> dict[str, Any]:
    """轻量统计 BRAIN_DIR 会话磁盘占用（Top 20 + 总大小，60s 缓存）。"""
    global _DISK_USAGE_CACHE
    now = time.time()
    with _DISK_USAGE_LOCK:
        ts_c, cached = _DISK_USAGE_CACHE
        if cached is not None and (now - ts_c) < 60.0:
            return cached

    rows: list[dict[str, Any]] = []
    total_bytes = 0
    total_convs = 0
    if BRAIN_DIR.is_dir():
        try:
            for cdir in BRAIN_DIR.iterdir():
                if not cdir.is_dir() or cdir.is_symlink() or not UUID_RE.match(cdir.name):
                    continue
                total_convs += 1
                cbytes = 0
                has_backup = False
                stack = [cdir]
                while stack:
                    cur = stack.pop()
                    try:
                        with os.scandir(cur) as it:
                            for ent in it:
                                try:
                                    if ent.is_symlink():
                                        continue
                                    if ent.is_dir(follow_symlinks=False):
                                        stack.append(Path(ent.path))
                                    elif ent.is_file(follow_symlinks=False):
                                        cbytes += int(ent.stat(follow_symlinks=False).st_size)
                                        if ".bak" in ent.name.lower() or "pre_compact" in ent.name.lower():
                                            has_backup = True
                                except OSError:
                                    continue
                    except OSError:
                        continue
                total_bytes += cbytes
                with _LS_ITEM_LOCK:
                    title = _CONV_TITLE_CACHE.get(cdir.name, "")
                rows.append({
                    "id": cdir.name,
                    "title": title or cdir.name[:8],
                    "bytes": cbytes,
                    "has_backup": has_backup,
                })
        except OSError:
            pass
    rows.sort(key=lambda x: x["bytes"], reverse=True)
    out = {
        "total_bytes": total_bytes,
        "total_conversations": total_convs,
        "top": rows[:20],
        "updated_at": round(now, 3),
    }
    with _DISK_USAGE_LOCK:
        _DISK_USAGE_CACHE = (now, out)
    return out


def list_conversation_subagents(parent_cid: str) -> list[dict[str, Any]]:
    """查询指定主会话派生的子代理会话（合并 LS parentConversationId 与 transcript 中的 invoke_subagent ID）。"""
    if not UUID_RE.match(parent_cid):
        raise ValueError("非法会话 ID")

    found: dict[str, dict[str, Any]] = {}
    ls_res = call_ls_service(
        "ListConversations",
        {"parentConversationId": parent_cid, "pageSize": 50, "includeArchived": True},
        timeout=4.0,
    )
    if isinstance(ls_res, dict) and isinstance(ls_res.get("conversations"), list):
        for it in ls_res["conversations"]:
            if not isinstance(it, dict):
                continue
            sid = str(it.get("id") or "").strip()
            if not UUID_RE.match(sid) or sid == parent_cid:
                continue
            ann = it.get("annotations") or {}
            st = it.get("state") or {}
            title = str(ann.get("title") or st.get("summary") or "").strip()
            found[sid] = {
                "id": sid,
                "title": title or f"子代理 {sid[:8]}",
                "role": "",
                "run_state": str(st.get("runState") or "RUN_STATE_IDLE"),
                "update_time": str(st.get("updateTime") or ""),
            }

    # 兜底：从主会话 transcript 中扫描 invoke_subagent 返回的 conversationId（带角色名）
    tpath = resolve_transcript(parent_cid)
    if tpath and tpath.is_file():
        try:
            text_tail = ""
            sz = tpath.stat().st_size
            with open(tpath, "rb") as f:
                if sz > 1_500_000:
                    f.seek(sz - 1_500_000)
                text_tail = f.read().decode("utf-8", errors="replace")
            for m in re.finditer(r'"conversationId"\s*:\s*"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"', text_tail):
                sid = m.group(1)
                if sid == parent_cid:
                    continue
                if not (BRAIN_DIR / sid).is_dir():
                    continue
                if sid not in found:
                    found[sid] = {
                        "id": sid,
                        "title": f"子代理 {sid[:8]}",
                        "role": "",
                        "run_state": "RUN_STATE_IDLE",
                        "update_time": "",
                    }
            # 顺手匹配 Role 标签
            for m in re.finditer(r'"Role"\s*:\s*"([^"]{1,60})"', text_tail):
                role_txt = m.group(1).strip()
                window = text_tail[m.end() : m.end() + 900]
                mc = re.search(r'"conversationId"\s*:\s*"([0-9a-fA-F-]{36})"', window)
                if mc and mc.group(1) in found and not found[mc.group(1)]["role"]:
                    found[mc.group(1)]["role"] = role_txt
        except OSError:
            pass

    items: list[dict[str, Any]] = []
    now_ts = time.time()
    for sid, info in found.items():
        sp = resolve_transcript(sid)
        mtime = 0.0
        msg_count = 0
        preview = ""
        if sp and sp.is_file():
            try:
                mtime = float(sp.stat().st_mtime)
                parsed = _parse_transcript_raw(sid, sp)
                msgs = parsed.get("messages") or []
                msg_count = len(msgs)
                for mm in reversed(msgs):
                    if mm.get("role") == "assistant" and mm.get("content"):
                        preview = re.sub(r"\s+", " ", str(mm["content"])).strip()[:160]
                        break
                if info["run_state"] == "RUN_STATE_IDLE" and (now_ts - mtime) < 4.5:
                    info["run_state"] = "RUN_STATE_RUNNING"
            except Exception:
                pass
        items.append({
            "id": sid,
            "short_id": sid[:8],
            "title": info["role"] or info["title"],
            "role": info["role"],
            "run_state": info["run_state"],
            "mtime": mtime,
            "updated_text": datetime.fromtimestamp(mtime).strftime("%m-%d %H:%M") if mtime > 0 else "",
            "msg_count": msg_count,
            "preview": preview,
        })
    items.sort(key=lambda x: (0 if x["run_state"] == "RUN_STATE_RUNNING" else 1, -x["mtime"]))
    return items


def export_conversation_markdown(cid: str) -> tuple[str, str]:
    """将完整会话导出为易读 Markdown 文本，返回 (filename, markdown_text)。"""
    if not UUID_RE.match(cid):
        raise ValueError("非法会话 ID")
    tpath = resolve_transcript(cid)
    if not tpath or not tpath.is_file():
        raise FileNotFoundError("会话日志不存在")
    raw = _parse_transcript_raw(cid, tpath)
    msgs = raw.get("messages") or []
    with _LS_ITEM_LOCK:
        title = _CONV_TITLE_CACHE.get(cid, "") or raw.get("fallback_title") or f"conversation-{cid[:8]}"
    lines = [
        f"# {title}",
        "",
        f"- **Conversation ID**: `{cid}`",
        f"- **Exported At**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- **Messages**: {len(msgs)}",
        "",
        "---",
        "",
    ]
    for m in msgs:
        role = m.get("role")
        content = str(m.get("content") or "").strip()
        ts = str(m.get("created_at") or "").replace("T", " ")[:19]
        if role == "user":
            if not content:
                continue
            lines.append(f"## User{f' ({ts})' if ts else ''}")
            lines.append("")
            lines.append(content)
            lines.append("")
        elif role == "assistant":
            fc = m.get("files_changed")
            if not content and not fc:
                continue
            hdr_tag = "Assistant (step)" if m.get("intermediate") else "Assistant"
            lines.append(f"## {hdr_tag}{f' ({ts})' if ts else ''}")
            lines.append("")
            if content:
                lines.append(content)
                lines.append("")
            if isinstance(fc, dict) and fc.get("files"):
                f_names = ", ".join(f"`{f.get('name') or f.get('path')}`" for f in fc["files"][:20])
                lines.append(f"> Files changed ({fc.get('count', len(fc['files']))}): {f_names}")
                lines.append("")
    safe_fn = re.sub(r'[\\/:*?"<>|\r\n]+', "-", title).strip(" .-")[:64] or f"conversation-{cid[:8]}"
    return f"{safe_fn}.md", "\n".join(lines)


def compact_conversation_by_id(cid: str, *, undo: bool = False, logger: Optional[logging.Logger] = None) -> dict[str, Any]:
    """调用官方 `agy conversations compact -y [--undo] <id>` 原地压缩空闲会话或撤销压缩备份。"""
    if not UUID_RE.match(cid):
        raise ValueError("非法会话 ID")
    agy_bin = _discover_agy_binary()
    if not agy_bin:
        raise FileNotFoundError("本机未检测到 agy CLI，无法执行压缩")
    info = call_ls_service("GetConversation", {"conversationId": cid}, timeout=3.0)
    if isinstance(info, dict):
        st = (info.get("conversation") or info).get("state") or {}
        if st.get("runState") == "RUN_STATE_RUNNING":
            raise ValueError("会话正在运行中，请等待任务空闲后再压缩")
    cmd = [agy_bin, "conversations", "compact", "-y"]
    if undo:
        cmd.append("--undo")
    cmd.append(cid)
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        env=_clean_subproc_env(),
    )
    out_txt = (proc.stdout or "").strip()
    err_txt = (proc.stderr or "").strip()
    if proc.returncode != 0:
        raise RuntimeError((err_txt or out_txt or f"compact 失败 (exit {proc.returncode})")[:260])
    with _DISK_USAGE_LOCK:
        global _DISK_USAGE_CACHE
        _DISK_USAGE_CACHE = (0.0, None)
    if logger:
        logger.info("会话压缩完成 cid=%s undo=%s", cid[:8], undo)
    return {"ok": True, "undo": bool(undo), "output": (out_txt or err_txt or ("已从备份恢复会话" if undo else "已完成会话压缩"))[:400]}


def _get_disabled_plugins() -> set[str]:
    disabled: set[str] = set()
    cfg_p = GEMINI_HOME / "config" / "config.json"
    try:
        if cfg_p.is_file():
            obj = json.loads(cfg_p.read_text(encoding="utf-8", errors="replace"))
            plugs = obj.get("plugins") if isinstance(obj, dict) else None
            if isinstance(plugs, dict):
                for pname, pcfg in plugs.items():
                    if isinstance(pcfg, dict) and pcfg.get("enabled") is False:
                        disabled.add(str(pname).strip().lower())
    except Exception:
        pass
    return disabled


def _list_slash_commands_internal(project_id: str = "") -> list[dict[str, Any]]:
    cache_key = (project_id or "").strip()
    now = time.time()
    with _SLASH_CACHE_LOCK:
        hit = _SLASH_CACHE.get(cache_key)
        if hit and (now - hit[0]) < 30.0:
            return hit[1]

    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(entry: dict[str, Any]) -> None:
        key = str(entry.get("name") or "").strip().lower()
        if not key or key in seen:
            return
        seen.add(key)
        items.append(entry)

    for w in _BUILTIN_WORKFLOW_SLASH_CMDS:
        _add(dict(w))

    def _scan_skills_dir(base_dir: Path, source: str, badge: str) -> None:
        if not base_dir.is_dir():
            return
        try:
            children = sorted(base_dir.iterdir(), key=lambda x: x.name.lower())
        except OSError:
            return
        for child in children:
            if not child.is_dir():
                continue
            smd = child / "SKILL.md"
            if not smd.is_file():
                continue
            parsed = _parse_skill_frontmatter(smd)
            if not parsed:
                continue
            _add(
                {
                    "name": parsed["name"],
                    "kind": "skill",
                    "source": source,
                    "badge": badge,
                    "arg_hint": "[任务说明]",
                    "description": parsed["description"],
                    "skill_path": parsed["skill_path"],
                    "desktop_only": False,
                }
            )

    # 1. 当前项目内技能（.agents/skills）
    if cache_key and cache_key != "outside-of-project":
        for proj in load_projects():
            if proj.get("id") == cache_key and proj.get("folder"):
                _scan_skills_dir(Path(proj["folder"]) / ".agents" / "skills", "project", "项目")
                break

    # 2. 用户自定义全局技能
    _scan_skills_dir(GEMINI_HOME / "config" / "skills", "user", "自定义")
    _scan_skills_dir(Path.home() / ".agents" / "skills", "user", "自定义")

    # 3. Antigravity 官方内置技能（含 /swarm、/run-workflow、/automation 等）
    _scan_skills_dir(GEMINI_HOME / "antigravity" / "builtin" / "skills", "builtin", "内置")

    # 4. 已启用插件技能
    disabled_plugs = _get_disabled_plugins()
    plugs_root = GEMINI_HOME / "config" / "plugins"
    if plugs_root.is_dir():
        try:
            for pdir in sorted(plugs_root.iterdir(), key=lambda x: x.name.lower()):
                if not pdir.is_dir() or pdir.name.lower() in disabled_plugs:
                    continue
                _scan_skills_dir(pdir / "skills", "plugin", pdir.name)
        except OSError:
            pass

    # 5. 仅桌面端命令（放底部灰显，避免用户疑惑）
    for d in _DESKTOP_ONLY_SLASH_CMDS:
        _add(dict(d))

    with _SLASH_CACHE_LOCK:
        _SLASH_CACHE[cache_key] = (now, items)
    return items


def list_slash_commands(project_id: str = "") -> list[dict[str, Any]]:
    """返回脱敏后的斜杠命令列表供前端 `/` 补全菜单使用（不暴露本机绝对路径）。"""
    out: list[dict[str, Any]] = []
    for item in _list_slash_commands_internal(project_id):
        out.append(
            {
                "name": item["name"],
                "kind": item["kind"],
                "badge": item.get("badge", ""),
                "arg_hint": item.get("arg_hint", ""),
                "description": item.get("description", ""),
                "desktop_only": bool(item.get("desktop_only")),
            }
        )
    return out


def expand_slash_command(prompt: str, project_id: str = "") -> str:
    """将 Web 端输入的 `/命令 参数` 规范展开为 Antigravity Agent 可执行的完整指令。"""
    raw = str(prompt or "").strip()
    m = re.match(r"^/([A-Za-z0-9_.:-]+)(?:\s+([\s\S]*))?$", raw)
    if not m:
        return raw
    cmd_name = m.group(1).strip().lower()
    args = (m.group(2) or "").strip()

    for item in _list_slash_commands_internal(project_id):
        if str(item.get("name") or "").strip().lower() != cmd_name:
            continue
        kind = item.get("kind")
        if kind == "desktop_only":
            if item["name"] == "compact":
                raise ValueError("/compact 原地压缩仅支持在电脑桌面端或官方 Remote Control 中触发（接近上下文上限时桌面端也会自动压缩）。")
            raise ValueError(f"/{item['name']} 需要桌面端底层宿主引擎支持，请在电脑桌面端或官方 Remote Control 中使用。")
        if kind == "workflow":
            directive = str(item.get("directive") or "").strip()
            body = args or "请结合当前会话上下文开始执行。"
            return f"[AGY_WEB_SLASH cmd=\"/{item['name']}\"]\n{directive}\n\n[USER_TASK]\n{body}"
        if kind == "skill":
            spath = str(item.get("skill_path") or "").strip()
            body = args or f"请按 /{item['name']} 技能流程开始协助。"
            return (
                f"[AGY_WEB_SLASH cmd=\"/{item['name']}\"]\n"
                f"用户显式调用了斜杠技能 `/{item['name']}`。请先使用 `read_file` 阅读技能文档 `{spath}`，"
                f"并严格遵循其中的步骤与规则处理以下请求：\n\n[USER_TASK]\n{body}"
            )
    return raw


def mark_web_active_conv(conv_id: str, created: bool = False) -> None:
    """记录近期通过 Web 端交互或新建的会话 ID，供 `web_active` 智能桥接模式按轮次实时判定。"""
    if not conv_id or not UUID_RE.match(conv_id):
        return
    now = time.time()
    with _QUESTION_BRIDGE_LOCK:
        last_w = _WEB_ACTIVE_WRITE_TS.get(conv_id, 0.0)
        if not created and (now - last_w) < 30.0:
            return
        if not QUESTION_BRIDGE_FILE.is_file():
            return
        doc = _read_question_bridge_doc()
        active_convs = doc.get("active_convs") if isinstance(doc.get("active_convs"), dict) else {}
        web_created = doc.get("web_created_convs") if isinstance(doc.get("web_created_convs"), dict) else {}
        pruned = {
            k: int(v)
            for k, v in active_convs.items()
            if isinstance(k, str) and isinstance(v, (int, float)) and (now - float(v)) < 7200
        }
        pruned_created = {
            k: int(v)
            for k, v in web_created.items()
            if isinstance(k, str) and isinstance(v, (int, float)) and (now - float(v)) < 86400
        }
        pruned[conv_id] = int(now)
        if created:
            pruned_created[conv_id] = int(now)
        doc["active_convs"] = pruned
        doc["web_created_convs"] = pruned_created
        try:
            _write_restricted_text(QUESTION_BRIDGE_FILE, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
            _WEB_ACTIVE_WRITE_TS[conv_id] = now
        except OSError:
            pass


def load_config() -> dict[str, str]:
    """读取 `.env` 并允许环境变量覆盖；默认仅监听 127.0.0.1，禁止弱口令与口令落入日志。"""
    cfg = {
        "WEB_HOST": "127.0.0.1",
        "WEB_PORT": "18788",
        "WEB_ACCESS_TOKEN": "",
        "WEB_ENABLE_TUNNEL": "false",
        "CLOUDFLARE_TUNNEL_TOKEN": "",
        "WEB_EXTRA_SHORTCUTS": "",
        "WEB_ALLOWED_ROOTS": "",
        "WEB_PUSH_SUBJECT": "mailto:antigravity-web@users.noreply.github.com",
        "WEB_LOG_LEVEL": "INFO",
    }
    if ENV_FILE.exists():
        for raw in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    for k in list(cfg.keys()):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    # 合并 WEB_ALLOWED_ROOTS 与 WEB_EXTRA_SHORTCUTS
    combined_roots = ";".join(x for x in (cfg.get("WEB_ALLOWED_ROOTS", ""), cfg.get("WEB_EXTRA_SHORTCUTS", "")) if x.strip())
    cfg["WEB_EXTRA_SHORTCUTS"] = combined_roots

    tok = cfg.get("WEB_ACCESS_TOKEN", "").strip()
    weak_placeholders = {"", "change-me", "change-me-to-a-strong-token", "your-access-token", "password", "123456", "admin"}
    if tok.lower() in weak_placeholders or len(tok) < 10:
        gen_tok = "agy-" + secrets.token_urlsafe(18)
        cfg["WEB_ACCESS_TOKEN"] = gen_tok
        cfg["_TOKEN_AUTO_GENERATED"] = "1"
        try:
            _write_restricted_text(DATA_DIR / "generated_token.txt", gen_tok + "\n")
        except OSError:
            pass
    return cfg


def setup_logger(level: str = "INFO") -> logging.Logger:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("antigravity-web")
    if logger.handlers:
        return logger
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = logging.handlers.RotatingFileHandler(
        DATA_DIR / "web.log",
        maxBytes=2 * 1024 * 1024,
        backupCount=2,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


def get_agentapi_cmd() -> Optional[list[str]]:
    exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
    if exe and Path(exe).is_file():
        return [exe, "agentapi"]
    w = shutil.which("agentapi")
    if w:
        return [w]
    return None


def _candidate_ls_addresses(addr: str) -> list[str]:
    """Windows 上 `localhost` 往往优先尝试 IPv6 `[::1]` 并在拒连前白耗 ~2 秒，优先直连 `127.0.0.1` 并在必要时回退原地址。"""
    clean = (addr or "").strip()
    if not clean:
        return []
    low = clean.lower()
    if low == "localhost":
        return ["127.0.0.1", clean]
    if low.startswith("localhost:"):
        return ["127.0.0.1:" + clean.split(":", 1)[1], clean]
    return [clean]


def _parse_host_port(host_addr: str) -> tuple[str, int]:
    """解析 `host:port` 或 `[ipv6]:port` 为 `(host, port)`。"""
    s = (host_addr or "").strip()
    if s.startswith("["):
        end_b = s.find("]")
        if end_b > 0:
            host = s[1:end_b]
            rest = s[end_b + 1 :]
            if rest.startswith(":") and rest[1:].isdigit():
                return host, int(rest[1:])
            return host, 80
    if ":" in s:
        h, p = s.rsplit(":", 1)
        if p.isdigit():
            return h, int(p)
    return s, 80


def _borrow_ls_conn(host_addr: str, timeout: float) -> tuple[http.client.HTTPConnection, bool]:
    """从 Keep-Alive 池借出连接；返回 `(conn, from_pool)`。"""
    now = time.monotonic()
    with _LS_CONN_POOL_LOCK:
        bucket = _LS_CONN_POOL.get(host_addr)
        while bucket:
            ts, conn = bucket.pop()
            if (now - ts) <= _LS_CONN_IDLE_TTL and conn.sock is not None:
                try:
                    conn.timeout = timeout
                    conn.sock.settimeout(timeout)
                    return conn, True
                except OSError:
                    try:
                        conn.close()
                    except Exception:
                        pass
            else:
                try:
                    conn.close()
                except Exception:
                    pass
    host, port = _parse_host_port(host_addr)
    return http.client.HTTPConnection(host, port, timeout=timeout), False


def _return_ls_conn(host_addr: str, conn: http.client.HTTPConnection) -> None:
    if conn.sock is None:
        return
    now = time.monotonic()
    with _LS_CONN_POOL_LOCK:
        bucket = _LS_CONN_POOL.setdefault(host_addr, [])
        if len(bucket) < _LS_CONN_MAX_IDLE_PER_HOST:
            bucket.append((now, conn))
            return
    try:
        conn.close()
    except Exception:
        pass


_LS_IDEMPOTENT_READ_METHODS = frozenset({"ListConversations", "GetConversation"})


def call_ls_service_detailed(
    method: str, body: dict[str, Any], timeout: float = 3
) -> tuple[Optional[dict[str, Any]], int, str]:
    """若当前运行环境具备官方 Language Server 凭证，通过 Keep-Alive 池调用 ConversationService 并返回 `(data, status, err_msg)`。"""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not csrf:
        return None, 0, ""
    payload_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
    path = f"/product.v1.ConversationService/{method}"
    use_pool = method in _LS_IDEMPOTENT_READ_METHODS
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf,
        "Connection": "keep-alive" if use_pool else "close",
    }
    candidates = _candidate_ls_addresses(addr)
    last_err = ""
    for idx, host_addr in enumerate(candidates):
        # 读接口复用池化连接时若遇服务端静默关闭的陈旧连接，透明重连一次
        max_tries = 2 if use_pool else 1
        for attempt in range(max_tries):
            if use_pool:
                conn, from_pool = _borrow_ls_conn(host_addr, timeout)
            else:
                host, port = _parse_host_port(host_addr)
                conn, from_pool = http.client.HTTPConnection(host, port, timeout=timeout), False
            keep = False
            try:
                conn.request("POST", path, body=payload_bytes, headers=headers)
                resp = conn.getresponse()
                raw_bytes = resp.read()
                status = int(resp.status)
                conn_hdr = str(resp.getheader("Connection") or "").lower()
                keep = use_pool and (not resp.will_close) and (conn_hdr != "close")
                text = raw_bytes.decode("utf-8", errors="replace")
                if 200 <= status < 300:
                    return json.loads(text), status, ""
                err_msg = ""
                try:
                    parsed_err = json.loads(text)
                    if isinstance(parsed_err, dict):
                        err_msg = str(parsed_err.get("message") or parsed_err.get("error") or text)
                    else:
                        err_msg = text
                except Exception:
                    err_msg = text or f"HTTP {status}"
                return None, status, err_msg.strip()
            except (http.client.RemoteDisconnected, http.client.CannotSendRequest, http.client.BadStatusLine, BrokenPipeError, ConnectionResetError) as exc:
                last_err = str(exc)
                if from_pool and attempt == 0:
                    continue
                return None, 0, last_err
            except ConnectionRefusedError as exc:
                last_err = str(exc)
                # 仅在首个 IPv4 归一化地址连接被拒时回退原始地址（兼容仅监听 IPv6 场景）
                if idx == 0 and len(candidates) > 1:
                    break
                return None, 0, last_err
            except Exception as exc:
                return None, 0, str(exc)
            finally:
                if keep:
                    _return_ls_conn(host_addr, conn)
                else:
                    try:
                        conn.close()
                    except Exception:
                        pass
    return None, 0, last_err


def call_ls_service(method: str, body: dict[str, Any], timeout: float = 3) -> Optional[dict[str, Any]]:
    """若当前运行环境具备官方 Language Server 凭证，调用 ConversationService。"""
    data, _, _ = call_ls_service_detailed(method, body, timeout=timeout)
    return data


def fetch_meta_via_agentapi(conv_id: str) -> tuple[str, Optional[bool]]:
    """通过 `agentapi get-conversation-metadata` 获取 `(title, is_child_subagent)`；失败时不毒化长缓存。"""
    now = time.time()
    prev_cached: Optional[tuple[float, str, Optional[bool]]] = None
    with _META_CACHE_LOCK:
        cached = _META_CACHE.get(conv_id)
        if cached:
            if now - cached[0] < 300:
                return (cached[1], cached[2])
            prev_cached = cached
    base = get_agentapi_cmd()
    title = ""
    is_child: Optional[bool] = None
    ok = False
    if base:
        try:
            proc = subprocess.run(
                [*base, "get-conversation-metadata", conv_id],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                md = json.loads(proc.stdout)
                if isinstance(md, dict):
                    ok = True
                    resp_obj = md.get("response") if isinstance(md.get("response"), dict) else md
                    cm = resp_obj.get("conversationMetadata") if isinstance(resp_obj.get("conversationMetadata"), dict) else resp_obj
                    inner_meta = cm.get("metadata") if isinstance(cm.get("metadata"), dict) else {}
                    parent_id = (
                        inner_meta.get("parentConversationId")
                        or inner_meta.get("parent_conversation_id")
                        or cm.get("parentConversationId")
                        or md.get("parentConversationId")
                    )
                    if parent_id is not None:
                        is_child = bool(str(parent_id).strip())
                    for cand in (
                        cm.get("title"),
                        cm.get("summary"),
                        md.get("title"),
                        md.get("summary"),
                        md.get("name"),
                        (cm.get("annotations") or {}).get("title") if isinstance(cm.get("annotations"), dict) else None,
                        (cm.get("state") or {}).get("summary") if isinstance(cm.get("state"), dict) else None,
                        (md.get("annotations") or {}).get("title") if isinstance(md.get("annotations"), dict) else None,
                        (md.get("state") or {}).get("summary") if isinstance(md.get("state"), dict) else None,
                    ):
                        if isinstance(cand, str) and cand.strip():
                            title = cand.strip()
                            break
        except Exception:
            pass
    with _META_CACHE_LOCK:
        if ok:
            _META_CACHE[conv_id] = (now, title, is_child)
            return (title, is_child)
        # 失败/超时仅短冷却 15 秒，且若历史已有有效元数据则保留
        if prev_cached and (prev_cached[1] or prev_cached[2] is not None):
            _META_CACHE[conv_id] = (now - 285.0, prev_cached[1], prev_cached[2])
            return (prev_cached[1], prev_cached[2])
        _META_CACHE[conv_id] = (now - 285.0, "", None)
    return ("", None)


def fetch_title_via_agentapi(conv_id: str) -> str:
    return fetch_meta_via_agentapi(conv_id)[0]


def is_likely_subagent_transcript(tpath: Path) -> bool:
    """磁盘兜底判断：子代理日志通常无任何 USER_INPUT，且首步为 SYSTEM_MESSAGE。"""
    try:
        has_user_input = False
        first_is_system = False
        with open(tpath, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i > 60:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                rtype = obj.get("type", "")
                if i == 0 and rtype == "SYSTEM_MESSAGE":
                    first_is_system = True
                if rtype == "USER_INPUT":
                    has_user_input = True
                    break
        return first_is_system and not has_user_input
    except OSError:
        return False


def resolve_transcript(conv_id: str) -> Optional[Path]:
    """定位某会话日志，优先返回未截断的 `transcript_full.jsonl`。"""
    if not UUID_RE.match(conv_id):
        return None
    logs = BRAIN_DIR / conv_id / ".system_generated" / "logs"
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        p = logs / name
        if p.is_file():
            return p
    return None


def clean_user_text(raw: str) -> str:
    if not raw:
        return ""
    m = USER_REQUEST_RE.search(raw)
    if m:
        return m.group(1).strip()
    return raw.strip()


def extract_external_system_user_msg(raw: str) -> Optional[str]:
    """
    识别通过 `agentapi send-message` 送入的外部消息（在 transcript 中记为 SYSTEM_MESSAGE），
    过滤掉系统内部提示词与后台任务回调，仅保留真正发进会话的外部文本。
    """
    if not raw:
        return None
    if (
        "Reminder: work efficiently" in raw
        or "finished with result:" in raw
        or "was canceled with result:" in raw
        or "[BROWSER_HOST_FACTS" in raw
        or "[Notice] All your subagents" in raw
    ):
        return None
    m = MSG_TAG_RE.search(raw)
    if m:
        content = m.group(1).strip()
        if content and "sender=system" in raw:
            return content
    return None


def _clean_peeked_title(raw: str) -> str:
    txt = (raw or "").strip()
    if not txt:
        return ""
    # 剥离 Web 端内部协议前缀（如斜杠指令展开头、附件头）
    if txt.startswith("[AGY_WEB_SLASH"):
        m_cmd = re.search(r"command=([^\s\]]+)", txt)
        if m_cmd:
            return m_cmd.group(1)[:48]
    if txt.startswith("请结合以下本地文件/附件处理我的请求"):
        parts = [ln.strip() for ln in txt.splitlines() if ln.strip() and not ln.strip().startswith(("-", "•", "请结合以下本地文件"))]
        if parts:
            txt = parts[-1]
    return re.sub(r"\s+", " ", txt).strip()[:48]


def peek_first_user_title(tpath: Path) -> str:
    """快速扫描前 40 行提取首条用户提问（含 Web 端发起消息）作为兜底标题。"""
    ext_fallback = ""
    try:
        with open(tpath, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i > 40:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                t = obj.get("type")
                if t == "USER_INPUT":
                    txt = _clean_peeked_title(clean_user_text(str(obj.get("content") or "")))
                    if txt:
                        return txt
                elif t == "SYSTEM_MESSAGE" and not ext_fallback:
                    ext = extract_external_system_user_msg(str(obj.get("content") or ""))
                    if ext:
                        ext_fallback = _clean_peeked_title(ext)
    except OSError:
        pass
    return ext_fallback


_WIN_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
    "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
}


def _local_path_to_uri(path_obj: Path) -> str:
    """将本地规范目录转为 Antigravity 2.0 桌面端兼容的 file:/// URI。"""
    resolved = path_obj.resolve()
    posix = resolved.as_posix()
    if os.name == "nt" and len(posix) >= 2 and posix[1] == ":":
        drive = posix[0].lower()
        rest = urllib.parse.quote(posix[2:], safe="/")
        return f"file:///{drive}%3A{rest}"
    if not posix.startswith("/"):
        posix = "/" + posix
    return "file://" + urllib.parse.quote(posix, safe="/")


def _extract_project_primary_folder(obj: dict[str, Any]) -> Optional[Path]:
    resources = ((obj.get("projectResources") or {}).get("resources") or [])
    if not isinstance(resources, list):
        return None
    for item in resources:
        if not isinstance(item, dict):
            continue
        uri = str(item.get("folderUri") or (item.get("gitFolder") or {}).get("folderUri") or "").strip()
        lp = _uri_to_local_path(uri)
        if lp:
            return lp
    return None


def _is_safe_project_folder_name(name: str) -> bool:
    s = (name or "").strip()
    if not s or len(s) > 80:
        return False
    if s in (".", "..") or s.startswith(".") or s.endswith(".") or s.endswith(" "):
        return False
    if any(ch in s for ch in '/\\:*?"<>|\x00') or any(ord(ch) < 32 for ch in s):
        return False
    stem = s.split(".", 1)[0].lower()
    if stem in _WIN_RESERVED_NAMES:
        return False
    return True


def _suggest_folder_name(project_name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "-", (project_name or "").strip())
    cleaned = re.sub(r"\s+", "-", cleaned).strip(" .-")
    if len(cleaned) > 64:
        cleaned = cleaned[:64].rstrip(" .-")
    if _is_safe_project_folder_name(cleaned):
        return cleaned
    return f"project-{uuid.uuid4().hex[:8]}"


def _is_forbidden_project_dir(resolved: Path) -> bool:
    """阻止将系统根目录、用户主目录或敏感配置目录绑定为项目工作区。"""
    if resolved.parent == resolved:
        return True
    try:
        home_real = Path.home().resolve()
        if resolved == home_real:
            return True
    except OSError:
        pass
    try:
        gemini_real = GEMINI_HOME.resolve()
        scratch_real = SCRATCH_DIR.resolve()
        # 禁止直接绑定 ~/.gemini 或其内部敏感目录（仅允许 ~/.gemini/antigravity/scratch/<子目录>）
        if resolved == gemini_real or resolved == scratch_real:
            return True
        if resolved.is_relative_to(gemini_real) and not resolved.is_relative_to(scratch_real):
            return True
    except OSError:
        pass
    parts_low = [p.lower() for p in resolved.parts]
    if any(seg in (".ssh", ".gnupg", ".aws", ".git") for seg in parts_low):
        return True
    return False


def _get_project_base_roots(extra_shortcuts: str = "") -> list[tuple[str, Path, bool]]:
    """
    返回允许用于新建/绑定项目的安全基目录列表：(source, resolved_path, require_strict_child)。
    - SCRATCH_DIR：允许其下任意子目录（不允许绑定 SCRATCH_DIR 自身）
    - WEB_EXTRA_SHORTCUTS：允许该目录自身或其子目录
    - 已有项目目录：允许其子目录
    """
    bases: list[tuple[str, Path, bool]] = []
    seen: set[str] = set()

    def _add(source: str, path_obj: Path, strict_child: bool) -> None:
        try:
            if not path_obj.is_dir():
                return
            resolved = path_obj.resolve(strict=True)
        except OSError:
            return
        key = str(resolved).lower() if os.name == "nt" else str(resolved)
        if key in seen:
            return
        seen.add(key)
        bases.append((source, resolved, strict_child))

    if SCRATCH_DIR.is_dir():
        _add("scratch", SCRATCH_DIR, True)

    for part in (extra_shortcuts or "").split(";"):
        part = part.strip()
        if not part or _is_unc_or_device_path(part):
            continue
        _add("extra", Path(part).expanduser(), False)

    for _, lp in _discover_project_folders():
        _add("project", lp, False)

    return bases


def _invalidate_projects_cache() -> None:
    global _PROJECTS_CACHE
    with _PROJECTS_CACHE_LOCK:
        _PROJECTS_CACHE = (0.0, (0, 0, 0), [])


def load_projects() -> list[dict[str, Any]]:
    """读取桌面端 `~/.gemini/config/projects/*.json` 中的用户项目（按目录与文件签名短缓存，自动过滤内部 Sidecar 项目）。"""
    global _PROJECTS_CACHE
    if not PROJECTS_DIR.is_dir():
        return []
    now = time.monotonic()
    with _PROJECTS_CACHE_LOCK:
        ts_c, sig_c, cached_items = _PROJECTS_CACHE
        if cached_items and (now - ts_c) < 3.0:
            return [dict(x) for x in cached_items]
    try:
        dir_mtime = int(PROJECTS_DIR.stat().st_mtime_ns)
        p_files = sorted(PROJECTS_DIR.glob("*.json"))
        max_fmtime = 0
        for p in p_files:
            try:
                mt = int(p.stat().st_mtime_ns)
                if mt > max_fmtime:
                    max_fmtime = mt
            except OSError:
                pass
        cur_sig = (dir_mtime, len(p_files), max_fmtime)
    except OSError:
        return []

    with _PROJECTS_CACHE_LOCK:
        _, sig_c, cached_items = _PROJECTS_CACHE
        if cached_items and cur_sig == sig_c:
            _PROJECTS_CACHE = (now, cur_sig, cached_items)
            return [dict(x) for x in cached_items]

    items: list[dict[str, Any]] = []
    for p in p_files:
        try:
            obj = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        is_sidecar = bool(obj.get("sidecar"))
        pid = str(obj.get("id") or p.stem).strip()
        name = str(obj.get("name") or pid).strip()
        if not pid or pid == "outside-of-project":
            continue
        lp = _extract_project_primary_folder(obj)
        items.append(
            {
                "id": pid,
                "name": name,
                "is_cli": pid == "default-cli-project",
                "is_sidecar": is_sidecar,
                "folder": str(lp) if lp else "",
            }
        )
    # 常规项目按名称排序，CLI Project 随后，自动化 Sidecar 项目置于末尾（对齐官方侧边栏）
    items.sort(key=lambda x: (2 if x["is_sidecar"] else (1 if x["is_cli"] else 0), x["name"].lower()))
    with _PROJECTS_CACHE_LOCK:
        _PROJECTS_CACHE = (now, cur_sig, items)
    return [dict(x) for x in items]


def list_project_folder_candidates(extra_shortcuts: str = "") -> dict[str, Any]:
    """列出可绑定为项目的安全候选目录（默认工作区 scratch 子目录与显式授权目录）。"""
    bound_map: dict[str, str] = {}
    for proj in load_projects():
        f_raw = str(proj.get("folder") or "").strip()
        if not f_raw:
            continue
        try:
            fp = Path(f_raw).resolve()
            key = str(fp).lower() if os.name == "nt" else str(fp)
            bound_map[key] = str(proj.get("name") or "")
        except OSError:
            pass

    skip_names = {".git", "__pycache__", "node_modules", "$recycle.bin", "system volume information", ".system_generated"}
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _push_dir(dir_path: Path, source: str) -> None:
        try:
            resolved = dir_path.resolve(strict=True)
        except OSError:
            return
        if not resolved.is_dir() or _is_forbidden_project_dir(resolved):
            return
        key = str(resolved).lower() if os.name == "nt" else str(resolved)
        if key in seen:
            return
        seen.add(key)
        try:
            mtime = float(resolved.stat().st_mtime)
        except OSError:
            mtime = 0.0
        bound_name = bound_map.get(key, "")
        candidates.append(
            {
                "name": resolved.name or str(resolved),
                "path": str(resolved),
                "source": source,
                "is_git": (resolved / ".git").exists(),
                "already_bound": bool(bound_name),
                "bound_project_name": bound_name,
                "mtime": mtime,
            }
        )

    if SCRATCH_DIR.is_dir():
        try:
            scratch_real = SCRATCH_DIR.resolve(strict=True)
            for child in scratch_real.iterdir():
                if child.name.startswith(".") or child.name.lower() in skip_names:
                    continue
                try:
                    c_real = child.resolve(strict=True)
                except OSError:
                    continue
                if c_real.is_dir() and c_real.is_relative_to(scratch_real) and c_real != scratch_real:
                    _push_dir(c_real, "scratch")
        except OSError:
            pass

    for part in (extra_shortcuts or "").split(";"):
        part = part.strip()
        if not part or _is_unc_or_device_path(part):
            continue
        lp = Path(part).expanduser()
        if not lp.is_dir():
            continue
        _push_dir(lp, "extra")
        try:
            lp_real = lp.resolve(strict=True)
            for child in lp_real.iterdir():
                if child.name.startswith(".") or child.name.lower() in skip_names:
                    continue
                try:
                    c_real = child.resolve(strict=True)
                except OSError:
                    continue
                if c_real.is_dir() and c_real.is_relative_to(lp_real):
                    _push_dir(c_real, "extra")
        except OSError:
            pass

    # 未绑定的目录优先显示，再按最近修改时间倒序
    candidates.sort(key=lambda x: (1 if x["already_bound"] else 0, -float(x["mtime"]), x["name"].lower()))
    return {
        "scratch_dir": str(SCRATCH_DIR),
        "git_available": bool(shutil.which("git")),
        "candidates": candidates[:80],
    }


def create_project(
    name: str,
    folder_mode: str = "scratch",
    folder_name: str = "",
    folder_path: str = "",
    init_git: bool = True,
    extra_shortcuts: str = "",
    logger: Optional[logging.Logger] = None,
) -> dict[str, Any]:
    """创建 Antigravity 2.0 项目并写入 `~/.gemini/config/projects/<uuid>.json`。"""
    clean_name = re.sub(r"[\r\n\t]+", " ", (name or "")).strip()
    if not clean_name:
        raise ValueError("请输入项目名称")
    if len(clean_name) > 80:
        raise ValueError("项目名称不能超过 80 个字符")

    existing = load_projects()
    if any(str(p.get("name") or "").strip().lower() == clean_name.lower() for p in existing):
        raise ValueError(f"已存在同名项目「{clean_name}」，请换一个名称")

    mode = (folder_mode or "scratch").strip().lower()
    if mode not in ("scratch", "existing", "none"):
        raise ValueError("不支持的目录模式")

    bound_dir: Optional[Path] = None

    if mode == "scratch":
        fname = (folder_name or "").strip() or _suggest_folder_name(clean_name)
        if not _is_safe_project_folder_name(fname):
            raise ValueError("目录名不合法（仅支持单级合法目录名，不能包含路径分隔符或特殊字符）")
        SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
        scratch_real = SCRATCH_DIR.resolve(strict=True)
        target = scratch_real / fname
        if target.exists():
            if target.is_symlink():
                try:
                    t_real = target.resolve(strict=True)
                except OSError:
                    raise PermissionError("拒绝访问失效或跨根目录的符号链接")
                if not t_real.is_relative_to(scratch_real) or t_real == scratch_real:
                    raise PermissionError("拒绝跨目录符号链接")
            if not target.is_dir():
                raise ValueError(f"目标路径已存在同名文件：{fname}")
        else:
            target.mkdir(parents=True, exist_ok=True)
        bound_dir = target.resolve(strict=True)
        if not bound_dir.is_relative_to(scratch_real) or bound_dir == scratch_real or _is_forbidden_project_dir(bound_dir):
            raise PermissionError("目标目录超出允许范围")

    elif mode == "existing":
        raw_p = (folder_path or "").strip()
        if not raw_p or _is_unc_or_device_path(raw_p):
            raise PermissionError("请选择或输入有效的本地目录路径（禁止 UNC/设备路径）")
        try:
            resolved = Path(raw_p).expanduser().resolve(strict=True)
        except FileNotFoundError:
            raise FileNotFoundError(f"目录不存在：{raw_p}")
        except OSError as exc:
            raise ValueError(f"目录不可访问：{exc}")
        if not resolved.is_dir():
            raise ValueError(f"目标不是目录：{raw_p}")
        if _is_forbidden_project_dir(resolved):
            raise PermissionError("出于安全保护，禁止将系统根目录、主目录或敏感配置目录设为项目")
        bases = _get_project_base_roots(extra_shortcuts)
        allowed = False
        for _, base_root, strict_child in bases:
            try:
                if resolved.is_relative_to(base_root):
                    if strict_child and resolved == base_root:
                        continue
                    allowed = True
                    break
            except ValueError:
                continue
        if not allowed:
            raise PermissionError("目录不在允许的项目范围内（仅支持 ~/.gemini/antigravity/scratch/ 下的子目录或 .env 中 WEB_EXTRA_SHORTCUTS 授权的目录）")
        bound_dir = resolved

    is_git = False
    if bound_dir is not None:
        is_git = (bound_dir / ".git").exists()
        if init_git and not is_git:
            git_bin = shutil.which("git")
            if git_bin:
                try:
                    git_env = {
                        k: v
                        for k, v in os.environ.items()
                        if not k.startswith("ANTIGRAVITY_") and not k.startswith("WEB_ACCESS_")
                    }
                    proc = subprocess.run(
                        [git_bin, "init"],
                        cwd=str(bound_dir),
                        capture_output=True,
                        text=True,
                        timeout=8,
                        env=git_env,
                    )
                    if proc.returncode == 0 and (bound_dir / ".git").exists():
                        is_git = True
                except Exception as exc:
                    if logger:
                        logger.warning("新项目 git init 失败 (%s): %s", bound_dir, exc)

    proj_id = str(uuid.uuid4())
    proj_resources: dict[str, Any] = {}
    if bound_dir is not None:
        uri = _local_path_to_uri(bound_dir)
        if is_git:
            proj_resources = {"resources": [{"gitFolder": {"folderUri": uri}}]}
        else:
            proj_resources = {"resources": [{"folderUri": uri}]}

    proj_doc: dict[str, Any] = {
        "id": proj_id,
        "name": clean_name,
        "projectResources": proj_resources,
        "permissionGrants": {"v2Migrated": True},
        "settings": {},
        "isWorkspaceOnly": False,
    }

    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    target_json = PROJECTS_DIR / f"{proj_id}.json"
    tmp_json = PROJECTS_DIR / f".{proj_id}.{secrets.token_hex(4)}.tmp"
    payload_text = json.dumps(proj_doc, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp_json.write_text(payload_text, encoding="utf-8")
        os.replace(tmp_json, target_json)
    finally:
        try:
            if tmp_json.exists():
                tmp_json.unlink()
        except OSError:
            pass

    if logger:
        logger.info("已创建项目 id=%s name=%s folder=%s git=%s", proj_id[:8], clean_name, str(bound_dir) if bound_dir else "<none>", is_git)
    _invalidate_projects_cache()

    return {
        "id": proj_id,
        "name": clean_name,
        "is_cli": False,
        "folder": str(bound_dir) if bound_dir else "",
        "is_git": is_git,
    }


def _resolve_editable_project_file(project_id: str) -> tuple[Path, dict[str, Any]]:
    pid = (project_id or "").strip()
    if not pid or pid in ("default-cli-project", "outside-of-project") or not re.fullmatch(r"[A-Za-z0-9_-]{4,80}", pid):
        raise ValueError("该项目为内置系统项目，不支持修改或删除")
    target = PROJECTS_DIR / f"{pid}.json"
    if not target.is_file() or target.is_symlink():
        raise FileNotFoundError("项目配置文件不存在")
    if not target.resolve().is_relative_to(PROJECTS_DIR.resolve()):
        raise PermissionError("非法项目路径")
    obj = json.loads(target.read_text(encoding="utf-8-sig"))
    if not isinstance(obj, dict):
        raise ValueError("项目配置文件格式无效")
    if obj.get("sidecar"):
        raise ValueError("自动化 Sidecar 项目暂不支持在此修改或删除")
    return target, obj


def update_project(
    project_id: str,
    *,
    name: Optional[str] = None,
    folder_path: Optional[str] = None,
    extra_shortcuts: str = "",
    logger: Optional[logging.Logger] = None,
) -> dict[str, Any]:
    """安全更新项目名称或绑定工作目录（原子写入，保留 permissionGrants / settings 等原有字段）。"""
    target, obj = _resolve_editable_project_file(project_id)
    if name is not None:
        clean_name = re.sub(r"[\r\n\t]+", " ", str(name)).strip()
        if not clean_name or len(clean_name) > 80:
            raise ValueError("项目名称需为 1–80 个字符")
        obj["name"] = clean_name
    if folder_path is not None:
        fp_s = str(folder_path).strip()
        if not fp_s:
            obj["projectResources"] = {}
        else:
            bound = _resolve_authorized_path(fp_s, extra_shortcuts, must_be_dir=True)
            uri = _local_path_to_uri(bound)
            if (bound / ".git").exists():
                obj["projectResources"] = {"resources": [{"gitFolder": {"folderUri": uri}}]}
            else:
                obj["projectResources"] = {"resources": [{"folderUri": uri}]}
    _atomic_write_json(target, obj)
    _invalidate_projects_cache()
    if logger:
        logger.info("已更新项目 id=%s name=%s", project_id[:8], obj.get("name"))
    lp = _extract_project_primary_folder(obj)
    return {"id": project_id, "name": str(obj.get("name") or project_id), "folder": str(lp) if lp else ""}


def delete_project(project_id: str, *, logger: Optional[logging.Logger] = None) -> dict[str, Any]:
    """仅删除 ~/.gemini/config/projects/<id>.json 分组配置文件，绝不删除本机代码目录。"""
    target, obj = _resolve_editable_project_file(project_id)
    pname = str(obj.get("name") or project_id)
    target.unlink()
    _invalidate_projects_cache()
    if logger:
        logger.warning("已删除项目分组配置 id=%s name=%s（未删除代码目录）", project_id[:8], pname)
    return {"ok": True, "id": project_id, "name": pname}


def _compact_ls_item(item: dict[str, Any], include_run_state: bool = False) -> dict[str, Any]:
    """提取会话列表与项目分组所需的精简 LS 元数据字段，供内存快照与磁盘缓存使用。"""
    cid = str(item.get("id") or "").strip()
    meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    ann = item.get("annotations") if isinstance(item.get("annotations"), dict) else {}
    st = item.get("state") if isinstance(item.get("state"), dict) else {}
    compact_meta: dict[str, Any] = {}
    for k in ("projectId", "parentConversationId", "createTime"):
        val = meta.get(k)
        if val not in (None, ""):
            compact_meta[k] = val
    if isinstance(meta.get("tags"), list) and meta["tags"]:
        compact_meta["tags"] = [str(t).strip()[:32] for t in meta["tags"][:12] if str(t).strip()]
    compact_ann: dict[str, Any] = {}
    if isinstance(ann.get("title"), str) and ann["title"].strip():
        compact_ann["title"] = ann["title"].strip()
    for k in ("pinned", "starred", "archived"):
        if k in ann:
            compact_ann[k] = bool(ann[k])
    if isinstance(ann.get("tags"), list) and ann["tags"]:
        compact_ann["tags"] = [str(t).strip()[:32] for t in ann["tags"][:12] if str(t).strip()]
    compact_st: dict[str, Any] = {}
    st_keys = ("summary", "updateTime", "runState") if include_run_state else ("summary", "updateTime")
    for k in st_keys:
        val = st.get(k)
        if val not in (None, ""):
            compact_st[k] = val
    return {
        "id": cid,
        "metadata": compact_meta,
        "annotations": compact_ann,
        "state": compact_st,
    }


def _strip_ls_run_state(item: dict[str, Any]) -> dict[str, Any]:
    """返回剥离过时 runState 的副本，避免 RPC 失败兜底时锁死旧运行态。"""
    if not isinstance(item, dict) or not item:
        return {}
    copied = dict(item)
    st = copied.get("state")
    if isinstance(st, dict) and "runState" in st:
        st_copy = dict(st)
        st_copy.pop("runState", None)
        copied["state"] = st_copy
    return copied


def _ensure_ls_meta_disk_loaded() -> None:
    """进程冷启动时从 DATA_DIR/ls_meta_cache.json 预热上次成功的 LS 项目归属与标题缓存。"""
    global _LS_DISK_LOADED, _LS_LAST_GOOD_TS
    with _LS_ITEM_LOCK:
        if _LS_DISK_LOADED:
            return
        _LS_DISK_LOADED = True
    try:
        if not _LS_META_DISK_CACHE.is_file():
            return
        raw = json.loads(_LS_META_DISK_CACHE.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(raw, dict):
            return
        saved_at = float(raw.get("saved_at") or 0.0)
        convs = raw.get("conversations")
        if not isinstance(convs, dict):
            return
        now = time.time()
        with _LS_ITEM_LOCK:
            for cid, item in convs.items():
                if not isinstance(cid, str) or not UUID_RE.match(cid) or not isinstance(item, dict):
                    continue
                compact = _compact_ls_item(item, include_run_state=False)
                if not compact.get("id"):
                    compact["id"] = cid
                if cid not in _LS_LAST_GOOD_MAP:
                    _LS_LAST_GOOD_MAP[cid] = compact
                if cid not in _LS_ITEM_CACHE:
                    # 设为已过期时间戳：LS 正常时仍会刷新，LS 失败时可作为有效兜底
                    _LS_ITEM_CACHE[cid] = (0.0, compact)
                ann_i = compact.get("annotations") or {}
                st_i = compact.get("state") or {}
                t_i = (ann_i.get("title") or "").strip() or (st_i.get("summary") or "").strip()
                if t_i and cid not in _CONV_TITLE_CACHE:
                    _CONV_TITLE_CACHE[cid] = t_i
            if saved_at > _LS_LAST_GOOD_TS and _LS_LAST_GOOD_MAP:
                _LS_LAST_GOOD_TS = min(saved_at, now)
    except Exception:
        pass


def _save_ls_meta_disk_cache(force: bool = False) -> None:
    """将最近一次健康的 LS 会话项目归属/标题快照防抖持久化到磁盘（重启后仍可防分组坍塌）。"""
    global _LS_DISK_SAVED_TS, _LS_DISK_SAVED_SIG
    now = time.time()
    with _LS_ITEM_LOCK:
        if not _LS_LAST_GOOD_MAP:
            return
        snapshot = {
            cid: _compact_ls_item(it, include_run_state=False)
            for cid, it in list(_LS_LAST_GOOD_MAP.items())[:400]
            if cid
        }
        sig = hashlib.blake2b(
            json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8"),
            digest_size=8,
        ).hexdigest()
        if not force and sig == _LS_DISK_SAVED_SIG:
            return
        if not force and (now - _LS_DISK_SAVED_TS) < 15.0:
            return
        _LS_DISK_SAVED_TS = now
        _LS_DISK_SAVED_SIG = sig
        saved_at = _LS_LAST_GOOD_TS or now
    try:
        payload = {"version": 1, "saved_at": saved_at, "conversations": snapshot}
        _write_restricted_text(
            _LS_META_DISK_CACHE,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
        )
    except OSError:
        pass


def _upsert_ls_cached_item(item: dict[str, Any], persist: bool = False) -> None:
    """新建或更新会话后立即同步内存与磁盘 LS 元数据缓存。"""
    global _LS_LAST_GOOD_TS
    if not isinstance(item, dict):
        return
    cid = str(item.get("id") or "").strip()
    if not cid or not UUID_RE.match(cid):
        return
    now = time.time()
    compact = _compact_ls_item(item, include_run_state=False)
    ann_i = item.get("annotations") or {}
    st_i = item.get("state") or {}
    t_i = (ann_i.get("title") or "").strip() or (st_i.get("summary") or "").strip()
    with _LS_ITEM_LOCK:
        _LS_ITEM_CACHE[cid] = (now, item)
        _LS_LAST_GOOD_MAP[cid] = compact
        if not _LS_LAST_GOOD_TS:
            _LS_LAST_GOOD_TS = now
        if t_i:
            _CONV_TITLE_CACHE[cid] = t_i
    if persist:
        _save_ls_meta_disk_cache(force=True)


def _fetch_ls_conversations_all(
    include_archived: bool = False, retry_once: bool = True
) -> tuple[bool, list[dict[str, Any]]]:
    """
    从官方 ConversationService/ListConversations 拉取主会话列表：
    - 放宽单页超时（适配 Windows 大历史库冷扫描）并在健康态偶发抖动时自动短退避重试 1 次
    - 自动跟随 nextPageToken 翻页（最多 3 页 / 300 条），避免项目会话被 100 条截断
    返回 `(ls_live_ok, items)`。
    """
    if not (os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip() and os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()):
        return False, []

    max_pages = 3
    page_token = ""
    collected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    max_attempts = 2 if retry_once else 1

    for page_idx in range(max_pages):
        body: dict[str, Any] = {
            "pageSize": 100,
            "parentConversationId": "",
            "includeArchived": bool(include_archived),
        }
        if page_token:
            body["pageToken"] = page_token

        resp: Optional[dict[str, Any]] = None
        status = 0
        for attempt in range(max_attempts):
            req_timeout = 10.0 if (attempt == 0 and retry_once) else 7.0
            resp, status, _ = call_ls_service_detailed("ListConversations", body, timeout=req_timeout)
            if status == 200 and isinstance(resp, dict):
                # 首次返回空列表但此前已有健康缓存时复核一次，防范 LS 重启刚就绪尚未加载完索引
                convs_raw = resp.get("conversations")
                if page_idx == 0 and attempt == 0 and max_attempts > 1 and not convs_raw:
                    with _LS_ITEM_LOCK:
                        has_prev = bool(_LS_LAST_GOOD_MAP)
                    if has_prev:
                        time.sleep(0.35)
                        continue
                break
            if attempt + 1 < max_attempts:
                time.sleep(0.35)

        if status != 200 or not isinstance(resp, dict):
            if page_idx > 0 and collected:
                break
            return False, []

        convs = resp.get("conversations")
        if isinstance(convs, list):
            for it in convs:
                if not isinstance(it, dict):
                    continue
                cid = str(it.get("id") or "").strip()
                if cid and cid not in seen_ids:
                    seen_ids.add(cid)
                    collected.append(it)

        next_tok = str(resp.get("nextPageToken") or "").strip()
        if not next_tok or next_tok == page_token:
            break
        page_token = next_tok

    return True, collected


def _fetch_ls_conversations_head(
    page_size: int = _LS_HEAD_PROBE_SIZE, timeout: float = 4.0
) -> tuple[bool, list[dict[str, Any]], bool]:
    """
    快速头部增量探测（小 pageSize 触发 LS 早停，避免每次轮询全扫所有已归档/子代理 DB）。
    返回 `(ok, items, has_more)`；若 `has_more` 为 False 说明本次结果已是完整活跃主会话集。
    """
    if not (os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip() and os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()):
        return False, [], False
    body: dict[str, Any] = {
        "pageSize": max(1, int(page_size)),
        "parentConversationId": "",
        "includeArchived": False,
    }
    resp, status, _ = call_ls_service_detailed("ListConversations", body, timeout=timeout)
    if status != 200 or not isinstance(resp, dict):
        return False, [], False
    convs = resp.get("conversations")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(convs, list):
        for it in convs:
            if not isinstance(it, dict):
                continue
            cid = str(it.get("id") or "").strip()
            if cid and cid not in seen:
                seen.add(cid)
                items.append(it)
    has_more = bool(str(resp.get("nextPageToken") or "").strip())
    return True, items, has_more


def list_conversations_with_meta(
    limit: int = 100, search: str = "", include_archived: bool = False, force: bool = False
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    优先同步官方 ConversationService 主会话及项目归属：
    - 常规轮询优先采用小 pageSize 头部增量探测 + 45 秒周期全量同步，避免频繁触发 LS 全库尾扫；
    - 显式手动刷新（`force=True`）直接触发一次权威全量同步；
    - LS 短暂超时/高负载时优先复用最近一次健康快照（含磁盘持久化缓存），绝不清空项目分组或把历史 brain/ 目录倾倒进独立列表；
    - 仅当实时 LS 与历史缓存均为空（首次离线启动）时才降级扫描 brain/ 目录。
    返回 `(conversations, sync_meta)`。
    """
    global _LS_LAST_GOOD_TS, _LS_LIST_DEGRADED, _LS_LIST_LAST_FAIL_TS
    global _LS_FULL_SYNC_TS, _LS_FULL_SYNC_ARCH_TS, _LS_HEAD_SYNC_TS, _LS_FULL_SYNC_INFLIGHT
    _ensure_ls_meta_disk_loaded()

    projects = load_projects()
    proj_map = {p["id"]: p["name"] for p in projects}

    now = time.time()
    ls_configured = bool(
        os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        and os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    )
    sync_mode = "offline"
    was_degraded = False
    with _LS_ITEM_LOCK:
        was_degraded = _LS_LIST_DEGRADED
        has_good = bool(_LS_LAST_GOOD_MAP)
        if not ls_configured:
            sync_mode = "offline"
        elif force:
            if _LS_FULL_SYNC_INFLIGHT and has_good:
                sync_mode = "reuse_inflight"
            else:
                sync_mode = "full"
                _LS_FULL_SYNC_INFLIGHT = True
        elif _LS_LIST_DEGRADED and has_good and (now - _LS_LIST_LAST_FAIL_TS) < 4.0:
            sync_mode = "skip_degraded"
        elif not include_archived:
            recent_ts = max(_LS_FULL_SYNC_TS, _LS_HEAD_SYNC_TS)
            if has_good and not _LS_LIST_DEGRADED and recent_ts > 0 and (now - recent_ts) < _LS_HEAD_PROBE_MIN_INTERVAL:
                sync_mode = "reuse_fresh"
            elif has_good and not _LS_LIST_DEGRADED and _LS_FULL_SYNC_TS > 0 and (now - _LS_FULL_SYNC_TS) < _LS_FULL_SYNC_TTL:
                sync_mode = "head"
            elif _LS_FULL_SYNC_INFLIGHT and has_good:
                sync_mode = "reuse_inflight"
            else:
                sync_mode = "full"
                _LS_FULL_SYNC_INFLIGHT = True
        else:
            if has_good and not _LS_LIST_DEGRADED and _LS_FULL_SYNC_ARCH_TS > 0 and (now - _LS_FULL_SYNC_ARCH_TS) < 15.0:
                sync_mode = "reuse_fresh"
            elif _LS_FULL_SYNC_INFLIGHT and has_good:
                sync_mode = "reuse_inflight"
            else:
                sync_mode = "full"
                _LS_FULL_SYNC_INFLIGHT = True

    ls_live_ok = False
    is_authoritative_full = False
    ls_items: list[dict[str, Any]] = []
    if sync_mode == "full":
        try:
            ls_live_ok, ls_items = _fetch_ls_conversations_all(
                include_archived=include_archived,
                retry_once=not was_degraded,
            )
            is_authoritative_full = ls_live_ok
        finally:
            with _LS_ITEM_LOCK:
                _LS_FULL_SYNC_INFLIGHT = False
                if ls_live_ok:
                    _LS_LIST_DEGRADED = False
                    _LS_LIST_LAST_FAIL_TS = 0.0
                else:
                    _LS_LIST_DEGRADED = True
                    _LS_LIST_LAST_FAIL_TS = time.time()
    elif sync_mode == "head":
        head_ok, head_items, head_has_more = _fetch_ls_conversations_head(
            page_size=_LS_HEAD_PROBE_SIZE,
            timeout=4.0,
        )
        ls_live_ok = head_ok
        ls_items = head_items
        is_authoritative_full = bool(head_ok and not head_has_more)
        with _LS_ITEM_LOCK:
            if head_ok:
                _LS_LIST_DEGRADED = False
                _LS_LIST_LAST_FAIL_TS = 0.0
            else:
                _LS_LIST_DEGRADED = True
                _LS_LIST_LAST_FAIL_TS = time.time()

    ls_map: dict[str, dict[str, Any]] = {}
    used_cached_ls = False
    cache_snapshot_ts = 0.0

    if sync_mode == "reuse_fresh":
        now_reuse = time.time()
        with _LS_ITEM_LOCK:
            for cid, item in _LS_LAST_GOOD_MAP.items():
                cached_entry = _LS_ITEM_CACHE.get(cid)
                if cached_entry and (now_reuse - cached_entry[0]) < 15.0 and isinstance(cached_entry[1], dict) and cached_entry[1].get("id"):
                    ls_map[cid] = cached_entry[1]
                else:
                    ls_map[cid] = item
        ls_live_ok = True
    elif ls_live_ok:
        now_ls = time.time()
        if is_authoritative_full:
            for item in ls_items:
                cid = str(item.get("id") or "").strip()
                if cid:
                    ls_map[cid] = item
            with _LS_ITEM_LOCK:
                for cid, item in ls_map.items():
                    _LS_ITEM_CACHE[cid] = (now_ls, item)
                    ann_i = item.get("annotations") or {}
                    st_i = item.get("state") or {}
                    t_i = (ann_i.get("title") or "").strip() or (st_i.get("summary") or "").strip()
                    if t_i:
                        _CONV_TITLE_CACHE[cid] = t_i
                new_good: dict[str, dict[str, Any]] = {}
                if not include_archived:
                    for old_cid, old_item in _LS_LAST_GOOD_MAP.items():
                        if old_cid not in ls_map and (old_item.get("annotations") or {}).get("archived"):
                            new_good[old_cid] = old_item
                for cid, item in ls_map.items():
                    new_good[cid] = _compact_ls_item(item, include_run_state=False)
                _LS_LAST_GOOD_MAP.clear()
                _LS_LAST_GOOD_MAP.update(new_good)
                _LS_LAST_GOOD_TS = now_ls
                _LS_FULL_SYNC_TS = now_ls
                _LS_HEAD_SYNC_TS = now_ls
                if include_archived:
                    _LS_FULL_SYNC_ARCH_TS = now_ls
            _save_ls_meta_disk_cache(force=False)
        else:
            # 头部增量合入：保留完整项目分组，并用最新头部实时状态刷新前 N 条活跃会话
            head_map: dict[str, dict[str, Any]] = {}
            for item in ls_items:
                cid = str(item.get("id") or "").strip()
                if cid:
                    head_map[cid] = item
            with _LS_ITEM_LOCK:
                for cid, item in _LS_LAST_GOOD_MAP.items():
                    ls_map[cid] = item
                for cid, item in head_map.items():
                    ls_map[cid] = item
                    _LS_ITEM_CACHE[cid] = (now_ls, item)
                    _LS_LAST_GOOD_MAP[cid] = _compact_ls_item(item, include_run_state=False)
                    ann_i = item.get("annotations") or {}
                    st_i = item.get("state") or {}
                    t_i = (ann_i.get("title") or "").strip() or (st_i.get("summary") or "").strip()
                    if t_i:
                        _CONV_TITLE_CACHE[cid] = t_i
                _LS_LAST_GOOD_TS = now_ls
                _LS_HEAD_SYNC_TS = now_ls
            _save_ls_meta_disk_cache(force=False)
    else:
        with _LS_ITEM_LOCK:
            if _LS_LAST_GOOD_MAP:
                ls_map = dict(_LS_LAST_GOOD_MAP)
                used_cached_ls = True
                cache_snapshot_ts = _LS_LAST_GOOD_TS
            else:
                for cid, (_, cached_item) in _LS_ITEM_CACHE.items():
                    if isinstance(cached_item, dict) and cached_item.get("id"):
                        ls_map[cid] = _compact_ls_item(cached_item, include_run_state=False)
                if ls_map:
                    used_cached_ls = True
                    cache_snapshot_ts = now

    rows: list[tuple[float, str, Optional[Path]]] = []
    if ls_live_ok or used_cached_ls:
        # 严格对齐桌面端活跃主会话（实时或最近一次健康快照），不混入已删/已归档的 brain/ 遗留目录
        for cid, item in ls_map.items():
            tpath = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
            tpath_opt: Optional[Path] = tpath if tpath.is_file() else None
            ts_str = ((item.get("state") or {}).get("updateTime") or (item.get("metadata") or {}).get("createTime") or "")
            try:
                ls_mtime = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp() if ts_str else 0.0
            except Exception:
                ls_mtime = 0.0
            file_mtime = 0.0
            if tpath_opt is not None:
                try:
                    file_mtime = tpath_opt.stat().st_mtime
                except OSError:
                    file_mtime = 0.0
            mtime = max(ls_mtime, file_mtime) or time.time()
            rows.append((mtime, cid, tpath_opt))

        # 缓存降级期间，仅补充“快照之后新出现”的非子代理目录，防止降级窗口内新开会话短暂隐身
        if used_cached_ls and cache_snapshot_ts > 0 and BRAIN_DIR.exists():
            cutoff = cache_snapshot_ts + 2.0
            for child in BRAIN_DIR.iterdir():
                cid = child.name
                if cid in ls_map or not child.is_dir() or not UUID_RE.match(cid):
                    continue
                tpath = resolve_transcript(cid)
                if tpath is None:
                    continue
                try:
                    fmtime = tpath.stat().st_mtime
                except OSError:
                    continue
                if fmtime <= cutoff:
                    continue
                rows.append((fmtime, cid, tpath))
    elif BRAIN_DIR.exists():
        for child in BRAIN_DIR.iterdir():
            if not child.is_dir() or not UUID_RE.match(child.name):
                continue
            tpath = resolve_transcript(child.name)
            if tpath is None:
                continue
            try:
                mtime = tpath.stat().st_mtime
            except OSError:
                continue
            rows.append((mtime, child.name, tpath))

    rows.sort(key=lambda x: x[0], reverse=True)
    q = search.strip().lower()
    result: list[dict[str, Any]] = []
    agentapi_meta_budget = 0 if (ls_configured and not ls_live_ok) else 6
    now_run = time.time()

    for mtime, cid, tpath in rows:
        ls_item = ls_map.get(cid)
        is_known_main = ls_item is not None

        raw_pid = ""
        if is_known_main:
            meta_obj = ls_item.get("metadata") or {}
            if str(meta_obj.get("parentConversationId") or "").strip():
                continue
            raw_pid = str(meta_obj.get("projectId") or "").strip()
            ann = ls_item.get("annotations") or {}
            st = ls_item.get("state") or {}
            if ann.get("archived") and not include_archived:
                continue
            title = (ann.get("title") or "").strip() or (st.get("summary") or "").strip()
        else:
            if tpath is not None and is_likely_subagent_transcript(tpath):
                continue
            with _LS_ITEM_LOCK:
                cached_title = _CONV_TITLE_CACHE.get(cid, "")
            api_title = ""
            if agentapi_meta_budget > 0:
                agentapi_meta_budget -= 1
                api_title, is_child = fetch_meta_via_agentapi(cid)
                if is_child is True:
                    continue
            ann = {}
            st = {}
            title = api_title or cached_title

        project_id = "" if (not raw_pid or raw_pid == "outside-of-project") else raw_pid
        project_name = proj_map.get(project_id, "") if project_id else ""

        if not title and tpath is not None:
            title = peek_first_user_title(tpath)
        if not title:
            title = f"会话 {cid[:8]}"

        if q and q not in title.lower() and q not in cid.lower() and q not in project_name.lower():
            continue

        if ls_live_ok:
            run_state = str(st.get("runState") or "")
            if run_state:
                with _RUN_STATE_LOCK:
                    _RUN_STATE_CACHE[cid] = (now_run, run_state)
        else:
            run_state = ""
            with _RUN_STATE_LOCK:
                rc = _RUN_STATE_CACHE.get(cid)
                if rc and (now_run - rc[0]) < 15.0:
                    run_state = rc[1]
        if not run_state and tpath is not None:
            try:
                if now_run - tpath.stat().st_mtime < 5.0:
                    run_state = "RUN_STATE_RUNNING"
            except OSError:
                pass
        elif not run_state and (now_run - mtime < 4.0):
            run_state = "RUN_STATE_RUNNING"

        merged_tags: list[str] = []
        raw_tag_sources = []
        if isinstance(ann.get("tags"), list):
            raw_tag_sources.extend(ann["tags"])
        if is_known_main and isinstance((ls_item.get("metadata") or {}).get("tags"), list):
            raw_tag_sources.extend((ls_item.get("metadata") or {})["tags"])
        seen_t: set[str] = set()
        for tg in raw_tag_sources:
            ts_clean = str(tg).strip()[:32]
            if ts_clean and ts_clean.lower() not in seen_t:
                seen_t.add(ts_clean.lower())
                merged_tags.append(ts_clean)

        result.append(
            {
                "id": cid,
                "short_id": cid[:8],
                "title": title,
                "project_id": project_id,
                "project_name": project_name,
                "pinned": bool(ann.get("pinned", False)),
                "starred": bool(ann.get("starred", False)),
                "archived": bool(ann.get("archived", False)),
                "tags": merged_tags[:12],
                "run_state": run_state or "RUN_STATE_IDLE",
                "mtime": mtime,
                "updated_text": datetime.fromtimestamp(mtime).strftime("%m-%d %H:%M"),
            }
        )
        if len(result) >= limit:
            break

    # 置顶会话排最前，其余按更新时间倒序
    result.sort(key=lambda x: (0 if x["pinned"] else 1, -x["mtime"]))
    sync_meta = {
        "ls_synced": bool(ls_live_ok),
        "ls_from_cache": bool(used_cached_ls),
        "ls_configured": bool(ls_configured),
    }
    return result, sync_meta


def list_conversations(limit: int = 100, search: str = "", include_archived: bool = False) -> list[dict[str, Any]]:
    """优先同步官方 ConversationService 主会话及项目归属；异常时自动复用健康缓存。"""
    items, _ = list_conversations_with_meta(limit=limit, search=search, include_archived=include_archived)
    return items


def _get_cached_ls_item(conv_id: str, ttl: float = 2.0) -> dict[str, Any]:
    """带短 TTL 缓存获取单会话 LS 元信息，优先复用 list_conversations 预热结果；RPC 超时不覆盖已有缓存。"""
    _ensure_ls_meta_disk_loaded()
    now = time.time()
    prev_item: dict[str, Any] = {}
    with _LS_ITEM_LOCK:
        cached = _LS_ITEM_CACHE.get(conv_id)
        if cached:
            if (now - cached[0]) < ttl:
                return cached[1]
            if cached[1]:
                prev_item = cached[1]
        if not prev_item and conv_id in _LS_LAST_GOOD_MAP:
            prev_item = _LS_LAST_GOOD_MAP[conv_id]

    raw_fetched = call_ls_service("GetConversation", {"conversationId": conv_id}, timeout=2.5)
    fetched: Optional[dict[str, Any]] = None
    if isinstance(raw_fetched, dict):
        if isinstance(raw_fetched.get("conversation"), dict):
            fetched = raw_fetched["conversation"]
        elif raw_fetched:
            fetched = raw_fetched

    if fetched:
        with _LS_ITEM_LOCK:
            _LS_ITEM_CACHE[conv_id] = (now, fetched)
            if len(_LS_ITEM_CACHE) > 256:
                oldest = min(_LS_ITEM_CACHE.items(), key=lambda kv: kv[1][0])[0]
                _LS_ITEM_CACHE.pop(oldest, None)
            ann = fetched.get("annotations") or {}
            st = fetched.get("state") or {}
            t = (ann.get("title") or "").strip() or (st.get("summary") or "").strip()
            if t:
                _CONV_TITLE_CACHE[conv_id] = t
        return fetched

    # RPC 失败或超时：绝不用空 dict 覆盖历史有效元数据；剥离旧 runState 以便交由日志 mtime 实时判断
    fallback = _strip_ls_run_state(prev_item) if prev_item else {}
    with _LS_ITEM_LOCK:
        _LS_ITEM_CACHE[conv_id] = (now, fallback)
        if len(_LS_ITEM_CACHE) > 256:
            oldest = min(_LS_ITEM_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _LS_ITEM_CACHE.pop(oldest, None)
    return fallback


def _get_conv_run_state(
    conv_id: str,
    tpath: Optional[Path],
    ls_item: Optional[dict[str, Any]] = None,
    ttl: float = 0.8,
) -> str:
    """获取会话实时运行状态（带短 TTL 缓存，支持高频 SSE / 轮询）。"""
    now = time.time()
    run_state = ""
    if ls_item is not None:
        run_state = str((ls_item.get("state") or {}).get("runState") or "")
        if run_state:
            with _RUN_STATE_LOCK:
                _RUN_STATE_CACHE[conv_id] = (now, run_state)
    else:
        with _RUN_STATE_LOCK:
            cached = _RUN_STATE_CACHE.get(conv_id)
        if cached and (now - cached[0]) < ttl:
            run_state = cached[1]
        else:
            fetched = _get_cached_ls_item(conv_id, ttl=ttl)
            run_state = str((fetched.get("state") or {}).get("runState") or "")
            with _RUN_STATE_LOCK:
                _RUN_STATE_CACHE[conv_id] = (now, run_state)

    if not run_state and tpath is not None:
        try:
            run_state = "RUN_STATE_RUNNING" if (now - tpath.stat().st_mtime < 5.0) else "RUN_STATE_IDLE"
        except OSError:
            run_state = "RUN_STATE_IDLE"
    return run_state or "RUN_STATE_IDLE"


def compute_conv_version(conv_id: str, tpath: Optional[Path], run_state: str, title: str = "") -> str:
    """生成包含日志文件 mtime/size、实时运行态与标题摘要的复合版本号，避免状态或标题变化被跳过。"""
    t_hash = hashlib.blake2b(title.encode("utf-8"), digest_size=4).hexdigest() if title else "0"
    if tpath is not None:
        try:
            st = tpath.stat()
            return f"{int(st.st_mtime_ns)}:{st.st_size}:{run_state}:{t_hash}"
        except OSError:
            pass
    return f"0:0:{run_state}:{t_hash}"


def _short_basename(raw_path: str) -> str:
    """提取路径末尾文件名（兼容 Windows/POSIX 分隔符）。"""
    p = str(raw_path or "").strip().strip('"').strip("'")
    if not p:
        return ""
    norm = p.replace("\\", "/").rstrip("/")
    return norm.rsplit("/", 1)[-1] or norm


def _parse_tc_args(tc: dict[str, Any]) -> dict[str, Any]:
    raw = tc.get("arguments")
    if raw is None:
        raw = tc.get("args")
    if raw is None:
        raw = tc.get("input")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {}


def _format_tool_call(tc: dict[str, Any], created: str) -> Optional[dict[str, Any]]:
    """将底层工具调用语义化为与桌面端一致的可读动作对象。"""
    name = str(tc.get("name") or tc.get("tool") or "").strip()
    if not name:
        return None
    args = _parse_tc_args(tc)

    # 桌面端内置焦点/步骤工具：不作为噪音工具名刷屏，转为实时焦点与步骤清单
    if name == "update_focus":
        focus = str(args.get("focus") or "").strip()
        return {"kind": "focus", "focus": focus} if focus else None

    if name == "update_steps":
        raw_steps = args.get("steps")
        if isinstance(raw_steps, list):
            clean_steps: list[dict[str, str]] = []
            for s in raw_steps[:12]:
                if isinstance(s, dict) and s.get("title"):
                    clean_steps.append(
                        {
                            "title": str(s.get("title") or "").strip(),
                            "status": str(s.get("status") or "pending").strip(),
                        }
                    )
            if clean_steps:
                return {"kind": "steps", "steps": clean_steps}
        return None

    tool_summary = str(args.get("toolSummary") or "").strip()

    if name == "read_file":
        fpath = str(args.get("Path") or args.get("path") or "").strip()
        base = _short_basename(fpath) or "文件"
        s_ln = args.get("StartLine")
        e_ln = args.get("EndLine")
        detail = f"L{s_ln}-L{e_ln}" if (s_ln and e_ln) else (f"L{s_ln}+" if s_ln else "")
        return {
            "kind": "tool",
            "action": "read",
            "label": f"读取 {base}",
            "detail": detail,
            "file": fpath,
            "created_at": created,
        }

    if name in ("edit_file", "write_file"):
        fpath = str(args.get("Path") or args.get("path") or "").strip()
        base = _short_basename(fpath) or "文件"
        verb = "编辑" if name == "edit_file" else "写入"
        return {
            "kind": "tool",
            "action": "edit",
            "label": f"{verb} {base}",
            "detail": "",
            "file": fpath,
            "created_at": created,
        }

    if name.endswith("apply_edits"):
        edits = args.get("edits") if isinstance(args.get("edits"), list) else []
        cwd = str(args.get("cwd") or "").strip()
        files: list[str] = []
        full_paths: list[str] = []
        for ed in edits:
            if isinstance(ed, dict) and ed.get("path"):
                ep = str(ed["path"]).strip()
                files.append(_short_basename(ep))
                if cwd and not (ep.startswith("/") or (len(ep) > 2 and ep[1] == ":")):
                    full_paths.append(str(Path(cwd) / ep))
                else:
                    full_paths.append(ep)
        label_files = ", ".join(files[:3]) + (f" 等 {len(files)} 个文件" if len(files) > 3 else "")
        return {
            "kind": "tool",
            "action": "edit",
            "label": f"编辑 {label_files}" if label_files else (tool_summary or "批量编辑文件"),
            "detail": tool_summary if label_files else "",
            "file": full_paths[0] if len(full_paths) == 1 else "",
            "created_at": created,
        }

    if name.endswith("quick_outline") or name.endswith("read_slices"):
        paths = args.get("paths") or args.get("outlines") or []
        cnt = len(paths) if isinstance(paths, list) else 0
        label = f"浏览代码结构（{cnt} 个文件）" if cnt else (tool_summary or "浏览代码结构")
        detail = ", ".join(_short_basename(str(x)) for x in paths[:4]) if isinstance(paths, list) and paths else ""
        return {
            "kind": "tool",
            "action": "read",
            "label": label,
            "detail": detail,
            "created_at": created,
        }

    if name.endswith("batch_search"):
        queries = args.get("queries") if isinstance(args.get("queries"), list) else []
        pats = [str(q.get("pattern") or "")[:24] for q in queries[:2] if isinstance(q, dict) and q.get("pattern")]
        label = f"检索代码 · {tool_summary}" if tool_summary else (f"检索代码 · {', '.join(pats)}" if pats else "检索代码")
        return {
            "kind": "tool",
            "action": "search",
            "label": label,
            "detail": ", ".join(pats) if tool_summary and pats else "",
            "created_at": created,
        }

    if name == "run_command":
        cmd = str(args.get("CommandLine") or "").strip()
        first_line = next((ln.strip() for ln in cmd.splitlines() if ln.strip()), "")
        label = f"运行命令 · {tool_summary}" if tool_summary else f"运行命令 · {first_line[:44]}"
        return {
            "kind": "tool",
            "action": "cmd",
            "label": label,
            "detail": first_line[:120] if tool_summary and first_line else "",
            "created_at": created,
        }

    if name.endswith("run_checks"):
        cmds = args.get("commands") if isinstance(args.get("commands"), list) else []
        label = f"并行检查 · {tool_summary}" if tool_summary else f"并行检查（{len(cmds)} 项）"
        return {
            "kind": "tool",
            "action": "cmd",
            "label": label,
            "detail": "",
            "created_at": created,
        }

    if name == "search_web":
        q = str(args.get("query") or "").strip()
        return {
            "kind": "tool",
            "action": "search",
            "label": f"联网搜索 · {q[:42]}" if q else "联网搜索",
            "detail": "",
            "created_at": created,
        }

    if name == "invoke_subagent":
        role = str(args.get("Role") or args.get("TypeName") or "子代理").strip()
        return {
            "kind": "tool",
            "action": "agent",
            "label": f"委派子代理 · {role}",
            "detail": "",
            "created_at": created,
        }

    if name == "send_message":
        return {
            "kind": "tool",
            "action": "agent",
            "label": "与子代理通信",
            "detail": "",
            "created_at": created,
        }

    short_name = name.replace("mcp_agy-fast_fast_", "")
    return {
        "kind": "tool",
        "action": "other",
        "label": f"{short_name} · {tool_summary}" if tool_summary else short_name,
        "detail": "",
        "created_at": created,
    }


def _parse_iso_ts(iso_str: str) -> Optional[float]:
    """解析 ISO-8601 时间戳为 Unix 秒，失败返回 None。"""
    raw = str(iso_str or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _calc_duration_sec(start_iso: str, end_iso: str) -> int:
    """计算两时间点之间的有效执行耗时（秒），过滤异常跨天跳变。"""
    t0 = _parse_iso_ts(start_iso)
    t1 = _parse_iso_ts(end_iso)
    if t0 is None or t1 is None or t1 < t0:
        return 0
    dt = int(round(t1 - t0))
    if dt > 7200:
        return 0
    return dt


def _format_duration_short(sec: int) -> str:
    """将秒数格式化为官方同款紧凑耗时（如 10s、1m 23s）。"""
    if sec < 1:
        return ""
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    return f"{m}m {s}s" if s else f"{m}m"


def _diff_line_counts(old_text: str, new_text: str) -> tuple[int, int]:
    """统计单次文本替换的新增行数与删除行数。"""
    old_lines = old_text.splitlines() if old_text else []
    new_lines = new_text.splitlines() if new_text else []
    if not old_lines:
        return len(new_lines), 0
    if not new_lines:
        return 0, len(old_lines)
    if len(old_text) + len(new_text) > 120000 or len(old_lines) + len(new_lines) > 4000:
        diff = len(new_lines) - len(old_lines)
        return (max(1, diff), 0) if diff >= 0 else (0, max(1, -diff))
    added = 0
    deleted = 0
    sm = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "insert":
            added += j2 - j1
        elif tag == "delete":
            deleted += i2 - i1
        elif tag == "replace":
            deleted += i2 - i1
            added += j2 - j1
    return added, deleted


def _record_file_changes(turn_changes: dict[str, dict[str, Any]], name: str, args: dict[str, Any]) -> None:
    """从编辑/写入工具调用参数中累加本轮各改动文件的 +added / -deleted 行数。"""
    def _push(raw_path: str, add_n: int, del_n: int) -> None:
        p = str(raw_path or "").strip().strip('"').strip("'")
        if not p:
            return
        norm_disp = p.replace("\\", "/")
        key = norm_disp.lower()
        entry = turn_changes.get(key)
        if entry is None:
            entry = {
                "path": norm_disp,
                "name": _short_basename(norm_disp) or norm_disp,
                "added": 0,
                "deleted": 0,
            }
            turn_changes[key] = entry
        entry["added"] += max(0, int(add_n))
        entry["deleted"] += max(0, int(del_n))

    if name == "edit_file":
        fpath = str(args.get("Path") or args.get("path") or "").strip()
        add_n, del_n = _diff_line_counts(str(args.get("Target") or ""), str(args.get("Replacement") or ""))
        _push(fpath, add_n, del_n)
        return

    if name == "write_file":
        fpath = str(args.get("Path") or args.get("path") or "").strip()
        content = str(args.get("Content") or "")
        add_n = len(content.splitlines()) if content else 0
        _push(fpath, max(1, add_n) if content else 0, 0)
        return

    if name.endswith("apply_edits"):
        raw_edits = args.get("edits")
        if isinstance(raw_edits, str):
            try:
                raw_edits = json.loads(raw_edits)
            except json.JSONDecodeError:
                raw_edits = []
        if not isinstance(raw_edits, list):
            return
        cwd = str(args.get("cwd") or "").strip()
        for ed in raw_edits:
            if not isinstance(ed, dict):
                continue
            ep = str(ed.get("path") or "").strip()
            if not ep:
                continue
            if cwd and not (ep.startswith("/") or (len(ep) > 2 and ep[1] == ":")):
                full_p = str(Path(cwd) / ep)
            else:
                full_p = ep
            if isinstance(ed.get("create"), str):
                c_txt = ed["create"]
                _push(full_p, len(c_txt.splitlines()) if c_txt else 0, 0)
            hunks = ed.get("hunks")
            if isinstance(hunks, list):
                tot_a = 0
                tot_d = 0
                for h in hunks:
                    if isinstance(h, dict):
                        a, d = _diff_line_counts(str(h.get("target") or ""), str(h.get("replacement") or ""))
                        tot_a += a
                        tot_d += d
                _push(full_p, tot_a, tot_d)


def _finalize_turn_changes(turn_changes: dict[str, dict[str, Any]]) -> Optional[dict[str, Any]]:
    """生成官方同款每轮改动文件汇总结构（总文件数、+新增、-删除及逐文件清单）。"""
    if not turn_changes:
        return None
    files = list(turn_changes.values())
    return {
        "count": len(files),
        "added": sum(int(x["added"]) for x in files),
        "deleted": sum(int(x["deleted"]) for x in files),
        "files": files,
    }


def _attach_turn_changes(
    messages: list[dict[str, Any]],
    turn_start_idx: int,
    turn_changes: dict[str, dict[str, Any]],
) -> None:
    """将本轮改动文件汇总挂载到该轮最后一条有效回复上。"""
    summary = _finalize_turn_changes(turn_changes)
    if not summary or turn_start_idx >= len(messages):
        return
    target_idx: Optional[int] = None
    fallback_idx: Optional[int] = None
    for idx in range(len(messages) - 1, turn_start_idx - 1, -1):
        m = messages[idx]
        if m.get("role") != "assistant":
            continue
        if fallback_idx is None and m.get("id") != "live-thinking":
            fallback_idx = idx
        if m.get("content"):
            target_idx = idx
            break
    chosen = target_idx if target_idx is not None else fallback_idx
    if chosen is not None:
        # 浅拷贝目标消息字典，避免污染 _TRANSCRIPT_CACHE 中的只读缓存项
        messages[chosen] = {**messages[chosen], "files_changed": summary}


def _summarize_trace(
    trace: list[dict[str, Any]],
    focus_hint: str = "",
    is_live: bool = False,
    live_phase: str = "",
    duration_sec: int = 0,
) -> str:
    """为折叠步骤行生成对标官方 Web 端的极简自然短语（如 浏览了 3 个文件、思考了 8s、执行了 12s）。"""
    dur_txt = _format_duration_short(duration_sec)
    if is_live:
        if live_phase == "thinking":
            return focus_hint or "正在思考"
        if focus_hint:
            return focus_hint
        for item in reversed(trace):
            if item.get("kind") == "tool" and item.get("label"):
                lbl = str(item["label"])
                return lbl if lbl.startswith("正在") else f"正在{lbl}"
        return "正在执行"

    if focus_hint:
        return focus_hint

    tool_items = [t for t in trace if t.get("kind") == "tool"]
    think_items = [t for t in trace if t.get("kind") == "think"]
    retry_items = [t for t in trace if t.get("kind") == "retry"]

    if not tool_items:
        if think_items:
            return f"思考了 {dur_txt}" if dur_txt else "思考过程"
        if retry_items:
            return f"网络重试（{len(retry_items)} 次）"
        return f"执行了 {dur_txt}" if dur_txt else f"执行轨迹 · {len(trace)} 步"

    if len(tool_items) == 1:
        return str(tool_items[0].get("label") or "工具调用")

    actions = {str(t.get("action") or "other") for t in tool_items}
    edit_cnt = sum(1 for t in tool_items if t.get("action") == "edit")
    read_cnt = sum(1 for t in tool_items if t.get("action") in ("read", "search"))
    cmd_cnt = sum(1 for t in tool_items if t.get("action") == "cmd")

    if actions <= {"read", "search"}:
        unique_files = {str(t.get("file") or "").lower() for t in tool_items if t.get("file")}
        if len(unique_files) >= 2:
            return f"浏览了 {len(unique_files)} 个文件"
        return f"查阅了 {read_cnt} 处代码与文件"
    if actions == {"edit"}:
        return f"编辑了 {edit_cnt} 处文件"
    if actions == {"cmd"}:
        return f"运行了 {cmd_cnt} 项命令"
    if dur_txt:
        return f"执行了 {dur_txt}"
    if edit_cnt > 0 and cmd_cnt > 0:
        return "编辑代码并运行验证"
    if edit_cnt > 0:
        return f"查阅并编辑了 {edit_cnt} 处文件"
    if cmd_cnt > 0:
        return "查阅代码并执行检查"
    return f"执行了 {len(tool_items)} 项操作"


def _extract_ask_questions(args: dict[str, Any]) -> list[dict[str, Any]]:
    """从 ask_question 工具参数中提取规范化问题与选项列表。"""
    raw_qs = args.get("questions")
    if not isinstance(raw_qs, list):
        return []
    out: list[dict[str, Any]] = []
    for q in raw_qs[:10]:
        if not isinstance(q, dict):
            continue
        q_text = str(q.get("question") or "").strip()
        raw_opts = q.get("options") if isinstance(q.get("options"), list) else []
        opts = [str(o).strip() for o in raw_opts if str(o).strip()]
        if not q_text and not opts:
            continue
        out.append(
            {
                "question": q_text,
                "options": opts,
                "is_multi_select": bool(q.get("is_multi_select", False)),
                "answer": "",
            }
        )
    return out


def _parse_question_answers(generic_content: str) -> dict[int, str]:
    """从 ask_question 对应的 GENERIC 工具返回中解析 A1:/A2: 用户答案。"""
    if not generic_content:
        return {}
    lines: list[str] = []
    for ln in generic_content.splitlines():
        if ln.startswith(("Created At:", "Completed At:")):
            continue
        lines.append(ln)
    body = "\n".join(lines).strip()
    if not body:
        return {}
    answers: dict[int, str] = {}
    for m in re.finditer(r"(?m)^A(\d+):\s*(.*?)(?=^A\d+:|\Z)", body, re.DOTALL):
        idx = int(m.group(1))
        val = m.group(2).strip()
        if val:
            answers[idx] = val
    return answers


_FAST_GENERIC_TYPE_RE = re.compile(rb'"type"\s*:\s*"GENERIC"')
_FAST_CREATED_AT_RE = re.compile(rb'"created_at"\s*:\s*"([^"]{8,40})"')


class _TranscriptParseState:
    """单个会话的增量 JSONL 解析状态，支持追加写时 O(delta) 仅解析新增行。"""

    __slots__ = (
        "lock",
        "tpath_str",
        "prefix_sig",
        "offset",
        "mtime_ns",
        "size",
        "file_mtime",
        "messages",
        "cur_trace",
        "cur_trace_start_ts",
        "cur_focus",
        "cur_steps",
        "turn_changes",
        "turn_start_idx",
        "active_subagents",
        "active_bg_tasks",
        "pending_tool_count",
        "received_tool_results",
        "usage_total_in",
        "usage_total_cache",
        "usage_total_out",
        "usage_calls",
        "usage_last_in",
        "usage_last_cache",
        "usage_last_out",
        "pending_question_idx",
        "bridged_question_idx",
        "last_planner_ts",
        "last_event_ts",
        "prev_event_ts",
        "last_user_ts",
        "last_model",
        "fallback_title",
        "pruned_msg_count",
        "snapshot",
    )

    def __init__(self, tpath_str: str) -> None:
        self.lock = threading.Lock()
        self.reset(tpath_str)

    def reset(self, tpath_str: str) -> None:
        self.tpath_str = tpath_str
        self.prefix_sig = b""
        self.offset = 0
        self.mtime_ns = -1
        self.size = -1
        self.file_mtime = 0.0
        self.messages: list[dict[str, Any]] = []
        self.cur_trace: list[dict[str, Any]] = []
        self.cur_trace_start_ts = ""
        self.cur_focus = ""
        self.cur_steps: list[dict[str, str]] = []
        self.turn_changes: dict[str, dict[str, Any]] = {}
        self.turn_start_idx = 0
        self.active_subagents = 0
        self.active_bg_tasks = 0
        self.pending_tool_count = 0
        self.received_tool_results = 0
        self.usage_total_in = 0
        self.usage_total_cache = 0
        self.usage_total_out = 0
        self.usage_calls = 0
        self.usage_last_in = 0
        self.usage_last_cache = 0
        self.usage_last_out = 0
        self.pending_question_idx: Optional[int] = None
        self.bridged_question_idx: Optional[int] = None
        self.last_planner_ts = ""
        self.last_event_ts = ""
        self.prev_event_ts = ""
        self.last_user_ts = ""
        self.last_model = ""
        self.fallback_title = ""
        self.pruned_msg_count = 0
        self.snapshot: Optional[dict[str, Any]] = None

    def compact_old_messages(self, keep_max: int = 260) -> None:
        """超出前端 240 条展示窗口的早年消息裁剪出内存，同时保留精确计数，防止超长会话持续涨内存。"""
        if len(self.messages) <= keep_max + 40:
            return
        max_drop = len(self.messages) - keep_max
        guards = [self.turn_start_idx]
        if self.pending_question_idx is not None:
            guards.append(self.pending_question_idx)
        if self.bridged_question_idx is not None:
            guards.append(self.bridged_question_idx)
        drop = min(max_drop, min(guards))
        if drop <= 0:
            return
        del self.messages[:drop]
        self.pruned_msg_count += drop
        self.turn_start_idx = max(0, self.turn_start_idx - drop)
        if self.pending_question_idx is not None:
            self.pending_question_idx -= drop
        if self.bridged_question_idx is not None:
            self.bridged_question_idx -= drop

    def flush_orphan_trace(self, tag_step: int, end_ts: str = "") -> None:
        if self.cur_trace:
            eff_end = end_ts or str(self.cur_trace[-1].get("created_at") or "")
            dur = _calc_duration_sec(self.cur_trace_start_ts or str(self.cur_trace[0].get("created_at") or ""), eff_end)
            self.messages.append(
                {
                    "id": f"tr-{tag_step}",
                    "role": "assistant",
                    "content": "",
                    "intermediate": True,
                    "trace": self.cur_trace,
                    "trace_duration_sec": dur,
                    "trace_title": _summarize_trace(self.cur_trace, self.cur_focus, is_live=False, duration_sec=dur),
                    "created_at": str(self.cur_trace[-1].get("created_at") or ""),
                    "step_index": tag_step,
                }
            )
            self.cur_trace = []
            self.cur_trace_start_ts = ""
            self.cur_focus = ""

    def close_pending_question(self, ans_map: Optional[dict[int, str]] = None) -> None:
        if self.pending_question_idx is None:
            return
        q_msg = self.messages[self.pending_question_idx]
        q_card = q_msg.get("question_card")
        if isinstance(q_card, dict):
            q_card["answered"] = True
            if ans_map:
                for q_idx, q_obj in enumerate(q_card.get("questions") or []):
                    if isinstance(q_obj, dict) and (q_idx + 1) in ans_map:
                        q_obj["answer"] = ans_map[q_idx + 1]
        self.pending_question_idx = None

    def close_bridged_question(self, user_reply: str = "") -> None:
        if self.bridged_question_idx is None:
            return
        q_msg = self.messages[self.bridged_question_idx]
        q_card = q_msg.get("question_card")
        if isinstance(q_card, dict):
            q_card["answered"] = True
            clean_reply = str(user_reply or "").strip()
            ans_map = _parse_question_answers(clean_reply) if clean_reply else {}
            qs_list = q_card.get("questions") or []
            if not ans_map and clean_reply and len(qs_list) == 1:
                ans_map = {1: clean_reply}
            if ans_map:
                for q_idx, q_obj in enumerate(qs_list):
                    if isinstance(q_obj, dict) and (q_idx + 1) in ans_map:
                        q_obj["answer"] = ans_map[q_idx + 1]
        self.bridged_question_idx = None

    def start_new_turn(self, user_reply: str = "") -> None:
        self.close_pending_question()
        self.close_bridged_question(user_reply)
        _attach_turn_changes(self.messages, self.turn_start_idx, self.turn_changes)
        self.turn_changes = {}
        self.cur_steps = []
        self.active_subagents = 0
        self.active_bg_tasks = 0
        self.pending_tool_count = 0
        self.received_tool_results = 0

    def feed_record(self, rec: dict[str, Any]) -> None:
        rtype = rec.get("type", "")
        step_idx = rec.get("step_index", 0)
        created = str(rec.get("created_at") or "")
        if created:
            self.last_event_ts = created

        if rtype == "USER_INPUT":
            txt = clean_user_text(str(rec.get("content") or ""))
            if not txt:
                return
            if not self.fallback_title:
                self.fallback_title = txt.replace("\n", " ")[:48]
            self.flush_orphan_trace(step_idx, end_ts=self.prev_event_ts)
            self.start_new_turn(txt)
            self.last_user_ts = created
            if created:
                self.prev_event_ts = created
            self.messages.append(
                {
                    "id": f"u-{step_idx}",
                    "role": "user",
                    "source": "desktop",
                    "content": txt,
                    "created_at": created,
                    "step_index": step_idx,
                }
            )
            self.turn_start_idx = len(self.messages)
        elif rtype == "SYSTEM_MESSAGE":
            raw_sys = str(rec.get("content") or "")
            ext_txt = extract_external_system_user_msg(raw_sys)
            if ext_txt:
                if not self.fallback_title:
                    self.fallback_title = ext_txt.replace("\n", " ")[:48]
                self.flush_orphan_trace(step_idx, end_ts=self.prev_event_ts)
                self.start_new_turn(ext_txt)
                self.last_user_ts = created
                if created:
                    self.prev_event_ts = created
                self.messages.append(
                    {
                        "id": f"ext-{step_idx}",
                        "role": "user",
                        "source": "remote",
                        "content": ext_txt,
                        "created_at": created,
                        "step_index": step_idx,
                    }
                )
                self.turn_start_idx = len(self.messages)
            else:
                low_sys = raw_sys.lower()
                if self.active_subagents > 0 and (
                    "subagent" in low_sys
                    or "message from" in low_sys
                    or "browser_host_facts" in low_sys
                ):
                    self.active_subagents = max(0, self.active_subagents - 1)
                if self.active_bg_tasks > 0 and (
                    "workflow" in low_sys or "timer" in low_sys or "background task" in low_sys or "schedule" in low_sys
                ):
                    self.active_bg_tasks = max(0, self.active_bg_tasks - 1)
                if created:
                    self.prev_event_ts = created
        elif rtype == "GENERIC":
            self.received_tool_results += 1
            if self.pending_question_idx is not None:
                gen_content = str(rec.get("content") or "")
                gen_err = str(rec.get("error") or "")
                if QUESTION_BRIDGE_MARKER in gen_err or QUESTION_BRIDGE_MARKER in gen_content:
                    q_card = self.messages[self.pending_question_idx].get("question_card")
                    if isinstance(q_card, dict):
                        q_card["web_bridged"] = True
                    self.bridged_question_idx = self.pending_question_idx
                    self.pending_question_idx = None
                else:
                    ans_map = _parse_question_answers(gen_content)
                    if ans_map or self.received_tool_results >= self.pending_tool_count:
                        self.close_pending_question(ans_map)
            if created:
                self.prev_event_ts = created
        elif rtype == "PLANNER_RESPONSE":
            content = str(rec.get("content") or "").strip()
            thinking = str(rec.get("thinking") or "").strip()
            tool_calls = rec.get("tool_calls") or rec.get("toolCalls") or []
            err_text = str(rec.get("error") or "").strip()
            rec_model = str(rec.get("model") or "").strip()
            if rec_model:
                self.last_model = rec_model
            in_tok = int(rec.get("input_tokens") or 0)
            cache_tok = int(rec.get("cache_read_tokens") or 0)
            out_tok = int(rec.get("output_tokens") or 0)
            if in_tok > 0 or cache_tok > 0 or out_tok > 0:
                self.usage_total_in += max(0, in_tok)
                self.usage_total_cache += max(0, cache_tok)
                self.usage_total_out += max(0, out_tok)
                self.usage_calls += 1
                self.usage_last_in = max(0, in_tok)
                self.usage_last_cache = max(0, cache_tok)
                self.usage_last_out = max(0, out_tok)

            step_focus = ""
            real_tools: list[dict[str, Any]] = []
            ask_questions_list: list[dict[str, Any]] = []
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                tc_name = str(tc.get("name") or tc.get("tool") or "").strip()
                tc_args = _parse_tc_args(tc)
                if tc_name == "ask_question":
                    qs_extracted = _extract_ask_questions(tc_args)
                    if qs_extracted:
                        ask_questions_list.extend(qs_extracted)
                    continue
                if tc_name:
                    _record_file_changes(self.turn_changes, tc_name, tc_args)
                    if tc_name == "invoke_subagent":
                        self.active_subagents += 1
                    elif tc_name in ("run_workflow", "schedule"):
                        self.active_bg_tasks += 1
                    elif tc_name == "manage_subagents" and str(tc_args.get("Action") or "") in ("kill", "kill_all"):
                        self.active_subagents = 0

                parsed_tc = _format_tool_call(tc, created)
                if not parsed_tc:
                    continue
                if parsed_tc.get("kind") == "focus":
                    step_focus = str(parsed_tc.get("focus") or "")
                elif parsed_tc.get("kind") == "steps":
                    self.cur_steps = parsed_tc.get("steps") or []
                else:
                    real_tools.append(parsed_tc)

            if self.pending_question_idx is not None and (content or real_tools or ask_questions_list):
                self.close_pending_question()

            if content:
                if thinking:
                    if not self.cur_trace_start_ts:
                        self.cur_trace_start_ts = self.prev_event_ts or self.last_user_ts or created
                    self.cur_trace.append(
                        {
                            "kind": "think",
                            "label": "思考过程",
                            "detail": thinking[:800],
                            "created_at": created,
                        }
                    )
                if err_text:
                    if not self.cur_trace_start_ts:
                        self.cur_trace_start_ts = self.prev_event_ts or self.last_user_ts or created
                    self.cur_trace.append(
                        {
                            "kind": "retry",
                            "label": "执行重试",
                            "detail": err_text[:240],
                            "created_at": created,
                        }
                    )

                item: dict[str, Any] = {
                    "id": f"a-{step_idx}",
                    "role": "assistant",
                    "content": content,
                    "intermediate": bool(tool_calls),
                    "created_at": created,
                    "step_index": step_idx,
                    "model": rec_model,
                }
                if self.cur_trace:
                    dur = _calc_duration_sec(self.cur_trace_start_ts or self.prev_event_ts or self.last_user_ts, created)
                    item["trace"] = self.cur_trace
                    item["trace_duration_sec"] = dur
                    item["trace_title"] = _summarize_trace(self.cur_trace, self.cur_focus, is_live=False, duration_sec=dur)
                    self.cur_trace = []
                    self.cur_trace_start_ts = ""
                self.messages.append(item)

                if ask_questions_list:
                    self.close_bridged_question()
                    self.messages.append(
                        {
                            "id": f"q-{step_idx}",
                            "role": "assistant",
                            "content": "",
                            "intermediate": False,
                            "question_card": {
                                "questions": ask_questions_list,
                                "answered": False,
                                "web_bridged": False,
                            },
                            "created_at": created,
                            "step_index": step_idx,
                            "model": rec_model,
                        }
                    )
                    self.pending_question_idx = len(self.messages) - 1
                elif self.bridged_question_idx is not None and not real_tools:
                    prev_q_msg = self.messages[self.bridged_question_idx]
                    prev_q_card = prev_q_msg.pop("question_card", None)
                    if isinstance(prev_q_card, dict):
                        item["question_card"] = prev_q_card
                        if prev_q_msg.get("trace") and not item.get("trace"):
                            item["trace"] = prev_q_msg["trace"]
                            item["trace_duration_sec"] = prev_q_msg.get("trace_duration_sec", 0)
                            item["trace_title"] = prev_q_msg.get("trace_title", "")
                        if not str(prev_q_msg.get("content") or "").strip():
                            del self.messages[self.bridged_question_idx]
                        self.bridged_question_idx = len(self.messages) - 1

                self.cur_focus = step_focus
                if real_tools:
                    self.cur_trace_start_ts = created or self.prev_event_ts
                    self.cur_trace.extend(real_tools)
                self.pending_tool_count = len(tool_calls)
                self.received_tool_results = 0
                self.last_planner_ts = created
            elif ask_questions_list:
                self.close_bridged_question()
                if thinking:
                    if not self.cur_trace_start_ts:
                        self.cur_trace_start_ts = self.prev_event_ts or self.last_user_ts or created
                    self.cur_trace.append(
                        {
                            "kind": "think",
                            "label": "思考过程",
                            "detail": thinking[:600],
                            "created_at": created,
                        }
                    )
                q_item: dict[str, Any] = {
                    "id": f"q-{step_idx}",
                    "role": "assistant",
                    "content": "",
                    "intermediate": False,
                    "question_card": {
                        "questions": ask_questions_list,
                        "answered": False,
                        "web_bridged": False,
                    },
                    "created_at": created,
                    "step_index": step_idx,
                    "model": rec_model,
                }
                if self.cur_trace:
                    dur = _calc_duration_sec(self.cur_trace_start_ts or self.prev_event_ts or self.last_user_ts, created)
                    q_item["trace"] = self.cur_trace
                    q_item["trace_duration_sec"] = dur
                    q_item["trace_title"] = _summarize_trace(self.cur_trace, self.cur_focus, is_live=False, duration_sec=dur)
                    self.cur_trace = []
                    self.cur_trace_start_ts = ""
                self.messages.append(q_item)
                self.pending_question_idx = len(self.messages) - 1
                self.cur_focus = step_focus
                if real_tools:
                    self.cur_trace_start_ts = created or self.prev_event_ts
                    self.cur_trace.extend(real_tools)
                self.pending_tool_count = len(tool_calls)
                self.received_tool_results = 0
                self.last_planner_ts = created
            else:
                if step_focus:
                    self.cur_focus = step_focus
                if not self.cur_trace_start_ts and (thinking or real_tools or err_text):
                    self.cur_trace_start_ts = self.prev_event_ts or self.last_user_ts or created
                if thinking:
                    self.cur_trace.append(
                        {
                            "kind": "think",
                            "label": "思考过程",
                            "detail": thinking[:600],
                            "created_at": created,
                        }
                    )
                if real_tools:
                    self.cur_trace.extend(real_tools)
                if err_text:
                    self.cur_trace.append(
                        {
                            "kind": "retry",
                            "label": "执行重试",
                            "detail": err_text[:240],
                            "created_at": created,
                        }
                    )
                if tool_calls:
                    self.pending_tool_count = len(tool_calls)
                    self.received_tool_results = 0
                    self.last_planner_ts = created
            if created:
                self.prev_event_ts = created
        elif rtype == "ERROR_MESSAGE":
            err_txt = str(rec.get("error") or "").strip()
            if err_txt:
                if not self.cur_trace_start_ts:
                    self.cur_trace_start_ts = self.prev_event_ts or self.last_user_ts or created
                self.cur_trace.append(
                    {
                        "kind": "retry",
                        "label": "网络重试记录",
                        "detail": err_txt[:300],
                        "created_at": created,
                    }
                )
            if created:
                self.prev_event_ts = created

    def build_snapshot(self) -> dict[str, Any]:
        msgs_copy = list(self.messages)
        for q_idx in (self.pending_question_idx, self.bridged_question_idx):
            if q_idx is not None and 0 <= q_idx < len(msgs_copy):
                qm = dict(msgs_copy[q_idx])
                qc = qm.get("question_card")
                if isinstance(qc, dict):
                    qc_copy = dict(qc)
                    if isinstance(qc.get("questions"), list):
                        qc_copy["questions"] = [dict(x) if isinstance(x, dict) else x for x in qc["questions"]]
                    qm["question_card"] = qc_copy
                msgs_copy[q_idx] = qm
        return {
            "messages": msgs_copy,
            "cur_trace": list(self.cur_trace),
            "cur_trace_start_ts": self.cur_trace_start_ts,
            "cur_focus": self.cur_focus,
            "cur_steps": list(self.cur_steps),
            "turn_changes": {k: dict(v) for k, v in self.turn_changes.items()},
            "turn_start_idx": self.turn_start_idx,
            "active_subagents": self.active_subagents,
            "active_bg_tasks": self.active_bg_tasks,
            "pending_tool_count": self.pending_tool_count,
            "received_tool_results": self.received_tool_results,
            "waiting_question": self.pending_question_idx is not None or self.bridged_question_idx is not None,
            "last_planner_ts": self.last_planner_ts,
            "last_event_ts": self.last_event_ts,
            "last_user_ts": self.last_user_ts,
            "last_model": self.last_model,
            "fallback_title": self.fallback_title,
            "pruned_msg_count": self.pruned_msg_count,
            "file_mtime": self.file_mtime,
            "usage": {
                "total_input": self.usage_total_in,
                "total_cache_read": self.usage_total_cache,
                "total_output": self.usage_total_out,
                "total_calls": self.usage_calls,
                "last_input": self.usage_last_in,
                "last_cache_read": self.usage_last_cache,
                "last_output": self.usage_last_out,
            },
        }


def _parse_transcript_raw(conv_id: str, tpath: Path) -> dict[str, Any]:
    """
    增量解析磁盘上的 transcript JSONL 并按 (mtime_ns, size) 做线程安全 LRU 缓存：
    - 未变更会话：0.01ms 直接命中只读快照；
    - 运行中追加写会话：seek 到上次偏移量，仅 O(delta) 解析新增字节；
    - 冷加载超大日志：对无需解析正文的大体积 GENERIC 工具返回行快速跳过 json.loads，CPU 与内存大幅下降。
    """
    tpath_str = str(tpath)
    try:
        st_file = tpath.stat()
        f_mtime_ns = int(st_file.st_mtime_ns)
        f_size = int(st_file.st_size)
        f_mtime = float(st_file.st_mtime)
    except OSError:
        f_mtime_ns = 0
        f_size = 0
        f_mtime = 0.0

    with _TRANSCRIPT_CACHE_LOCK:
        state: Optional[_TranscriptParseState] = _TRANSCRIPT_CACHE.get(conv_id)
        if state is not None:
            _TRANSCRIPT_CACHE.move_to_end(conv_id)
            if (
                state.snapshot is not None
                and state.tpath_str == tpath_str
                and state.mtime_ns == f_mtime_ns
                and state.size == f_size
            ):
                return state.snapshot
        else:
            state = _TranscriptParseState(tpath_str)
            _TRANSCRIPT_CACHE[conv_id] = state
            while len(_TRANSCRIPT_CACHE) > MAX_TRANSCRIPT_CACHE:
                _TRANSCRIPT_CACHE.popitem(last=False)

    with state.lock:
        if (
            state.snapshot is not None
            and state.tpath_str == tpath_str
            and state.mtime_ns == f_mtime_ns
            and state.size == f_size
        ):
            return state.snapshot

        try:
            with open(tpath, "rb") as fb:
                prefix = fb.read(256)
                can_append = (
                    state.tpath_str == tpath_str
                    and state.offset > 0
                    and f_size >= state.offset
                    and bool(state.prefix_sig)
                    and prefix == state.prefix_sig
                )
                if can_append:
                    fb.seek(state.offset - 1)
                    if fb.read(1) != b"\n":
                        can_append = False
                if not can_append:
                    state.reset(tpath_str)
                    state.prefix_sig = prefix
                    fb.seek(0)
                else:
                    fb.seek(state.offset)

                while True:
                    raw_line = fb.readline()
                    if not raw_line:
                        break
                    # 若遇到写到一半尚未落盘换行的尾部残行，保留偏移等待下一次轮询补齐
                    if not raw_line.endswith(b"\n"):
                        break
                    state.offset = fb.tell()
                    stripped = raw_line.strip()
                    if not stripped:
                        continue

                    # 快速跳过大体积 GENERIC 工具返回（占全量日志 ~80% 字节，非等待提问态时无需 json.loads 正文）
                    if state.pending_question_idx is None and len(stripped) > 512:
                        head = stripped[:240]
                        c_pos = head.find(b'"content"')
                        t_pos = head.find(b'"thinking"')
                        tc_pos = head.find(b'"tool_calls"')
                        cut_positions = [p for p in (c_pos, t_pos, tc_pos) if p >= 0]
                        head_scope = head[: min(cut_positions)] if cut_positions else head
                        if _FAST_GENERIC_TYPE_RE.search(head_scope):
                            m_ts = _FAST_CREATED_AT_RE.search(head_scope) or _FAST_CREATED_AT_RE.search(stripped[-240:])
                            created = m_ts.group(1).decode("ascii", errors="ignore") if m_ts else ""
                            state.received_tool_results += 1
                            if created:
                                state.last_event_ts = created
                                state.prev_event_ts = created
                            continue

                    try:
                        rec = json.loads(stripped.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if isinstance(rec, dict):
                        state.feed_record(rec)
        except OSError:
            if state.snapshot is None:
                state.reset(tpath_str)

        state.compact_old_messages(keep_max=260)
        state.mtime_ns = f_mtime_ns
        state.size = f_size
        state.file_mtime = f_mtime
        state.snapshot = state.build_snapshot()
        return state.snapshot


def _estimate_context_window(model_id: str, current_tokens: int = 0) -> int:
    """按模型家族估算有效上下文窗口上限（与桌面端自动压缩基线对齐），实测超限时平滑自适应。"""
    low = str(model_id or "").lower()
    if any(k in low for k in ("neon", "carbon", "hydrogen", "gemini-4")):
        win = 512_000
    elif any(k in low for k in ("gemini", "pro", "flash")):
        win = 1_000_000
    elif any(k in low for k in ("claude", "sonnet", "opus", "haiku")):
        win = 200_000
    elif any(k in low for k in ("gpt", "codex", "o1", "o3", "o4")):
        win = 200_000
    else:
        win = 200_000
    if current_tokens > win:
        win = 1_000_000 if current_tokens <= 1_000_000 else 2_000_000
    return win


def _build_context_usage(raw_usage: dict[str, int] | None, model_id: str) -> dict[str, Any]:
    u = raw_usage or {}
    last_in = int(u.get("last_input") or 0)
    last_cache = int(u.get("last_cache_read") or 0)
    last_out = int(u.get("last_output") or 0)
    total_in = int(u.get("total_input") or 0)
    total_cache = int(u.get("total_cache_read") or 0)
    total_out = int(u.get("total_output") or 0)
    calls = int(u.get("total_calls") or 0)
    ctx_tokens = last_in + last_cache + last_out
    win = _estimate_context_window(model_id, ctx_tokens)
    pct = round(min(100.0, (ctx_tokens * 100.0) / win), 1) if win > 0 and ctx_tokens > 0 else 0.0
    total_prompt = total_in + total_cache
    hit_rate = round((total_cache * 100.0) / total_prompt, 1) if total_prompt > 0 else 0.0
    last_prompt = last_in + last_cache
    last_hit = round((last_cache * 100.0) / last_prompt, 1) if last_prompt > 0 else 0.0
    return {
        "context_tokens": ctx_tokens,
        "context_window": win,
        "context_pct": pct,
        "last_input": last_in,
        "last_cache_read": last_cache,
        "last_output": last_out,
        "last_cache_hit_rate": last_hit,
        "total_input": total_in,
        "total_cache_read": total_cache,
        "total_output": total_out,
        "total_calls": calls,
        "cache_hit_rate": hit_rate,
        "model_label": resolve_model_label(model_id),
        "suggest_compact": bool(pct >= 50.0 or ctx_tokens >= 300_000),
    }


_USAGE_FILE_CACHE_LOCK = threading.Lock()
# path -> (mtime_ns, size, parsed_offset, events_list)
_USAGE_FILE_CACHE: OrderedDict[str, tuple[int, int, int, list[tuple[float, str, int, int, int]]]] = OrderedDict()
_USAGE_SUMMARY_CACHE: tuple[float, dict[str, Any]] = (0.0, {})


def _parse_iso_ts_fast(s: str) -> float:
    if not s:
        return 0.0
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _read_usage_events_cached(tpath: Path) -> list[tuple[float, str, int, int, int]]:
    """按 (mtime_ns, size) + 追加偏移量增量缓存单个日志文件的 Token 消耗事件列表。"""
    key = str(tpath)
    try:
        st = tpath.stat()
        f_mtime_ns = int(st.st_mtime_ns)
        f_size = int(st.st_size)
        f_mtime = float(st.st_mtime)
    except OSError:
        return []
    prev_offset = 0
    prev_events: list[tuple[float, str, int, int, int]] = []
    with _USAGE_FILE_CACHE_LOCK:
        hit = _USAGE_FILE_CACHE.get(key)
        if hit:
            if hit[0] == f_mtime_ns and hit[1] == f_size:
                _USAGE_FILE_CACHE.move_to_end(key)
                return hit[3]
            if f_size >= hit[2] and hit[2] > 0:
                prev_offset = hit[2]
                prev_events = list(hit[3])

    events: list[tuple[float, str, int, int, int]] = prev_events if prev_offset > 0 else []
    new_offset = prev_offset
    try:
        with open(tpath, "rb") as fb:
            if prev_offset > 0:
                fb.seek(prev_offset - 1)
                if fb.read(1) != b"\n":
                    fb.seek(0)
                    events = []
                    new_offset = 0
            while True:
                raw_line = fb.readline()
                if not raw_line:
                    break
                if not raw_line.endswith(b"\n"):
                    break
                new_offset = fb.tell()
                if b'"PLANNER_RESPONSE"' not in raw_line or b'"input_tokens"' not in raw_line:
                    continue
                try:
                    rec = json.loads(raw_line.decode("utf-8", errors="replace"))
                except Exception:
                    continue
                if not isinstance(rec, dict) or rec.get("type") != "PLANNER_RESPONSE":
                    continue
                in_t = max(0, int(rec.get("input_tokens") or 0))
                ca_t = max(0, int(rec.get("cache_read_tokens") or 0))
                ou_t = max(0, int(rec.get("output_tokens") or 0))
                if in_t == 0 and ca_t == 0 and ou_t == 0:
                    continue
                ts = _parse_iso_ts_fast(str(rec.get("created_at") or ""))
                if ts <= 0:
                    ts = f_mtime
                model = str(rec.get("model") or "").strip() or "unknown"
                events.append((ts, model, in_t, ca_t, ou_t))
    except OSError:
        return []

    with _USAGE_FILE_CACHE_LOCK:
        _USAGE_FILE_CACHE[key] = (f_mtime_ns, f_size, new_offset, events)
        _USAGE_FILE_CACHE.move_to_end(key)
        while len(_USAGE_FILE_CACHE) > 256:
            _USAGE_FILE_CACHE.popitem(last=False)
    return events


_QUOTA_SAMPLES_PATHS = (
    GEMINI_HOME / "antigravity" / "plugin_data" / "agy-powertools" / "quota-samples.json",
    GEMINI_HOME / "antigravity-cli" / "plugin_data" / "agy-powertools" / "quota-samples.json",
)


def _format_reset_countdown(reset_sec: int) -> str:
    if reset_sec <= 60:
        return ""
    total_min = (reset_sec + 59) // 60
    days, rem_min = divmod(total_min, 1440)
    hours, mins = divmod(rem_min, 60)
    if days > 0:
        return f"{days} 天 {hours} 小时后重置" if hours > 0 else f"{days} 天后重置"
    if hours > 0:
        return f"{hours} 小时 {mins} 分钟后重置" if mins > 0 else f"{hours} 小时后重置"
    return f"{mins} 分钟后重置"


def load_local_quota_pools() -> dict[str, Any]:
    """
    纯离线读取本机磁盘上的配额快照缓存（不发任何网络请求，不暴露账号邮箱）。
    若本机存在 agy-powertools 维护的 quota-samples.json，则提取最近活跃账号的
    Gemini / Claude & GPT 周限额与 5 小时限额剩余比例和重置倒计时。
    """
    target: Optional[Path] = None
    best_mtime = -1.0
    for cand in _QUOTA_SAMPLES_PATHS:
        try:
            if cand.is_file() and not cand.is_symlink():
                mt = cand.stat().st_mtime
                if mt > best_mtime:
                    best_mtime = mt
                    target = cand
        except OSError:
            continue
    if target is None:
        return {"available": False, "updated_at": 0, "groups": []}

    try:
        raw = json.loads(target.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return {"available": False, "updated_at": 0, "groups": []}
    if not isinstance(raw, list) or not raw:
        return {"available": False, "updated_at": 0, "groups": []}

    # 仅按最近活跃账号归组（账号键仅用于内部隔离多账号，绝不输出到返回值）
    now_ms = int(time.time() * 1000)
    by_acct: dict[str, dict[str, dict[str, Any]]] = {}
    acct_latest: dict[str, int] = {}

    for item in raw:
        if not isinstance(item, dict):
            continue
        raw_id = str(item.get("id") or "")
        if "::" in raw_id:
            acct_key, pool_key = raw_id.split("::", 1)
        else:
            acct_key, pool_key = "_default", raw_id
        pool_key = pool_key.strip().lower()
        if not pool_key:
            continue
        cps = item.get("checkpoints") or []
        last_cp = cps[-1] if isinstance(cps, list) and cps and isinstance(cps[-1], dict) else {}
        frac = last_cp.get("fraction")
        if not isinstance(frac, (int, float)):
            continue
        reset_ms = int(item.get("resetTimeMs") or 0)
        last_at = int(item.get("lastAt") or last_cp.get("atMs") or 0)
        active = bool(item.get("active"))

        acct_map = by_acct.setdefault(acct_key, {})
        prev = acct_map.get(pool_key)
        if prev is None or (active, last_at) > (prev["active"], prev["last_at"]):
            acct_map[pool_key] = {
                "active": active,
                "last_at": last_at,
                "reset_ms": reset_ms,
                "fraction": max(0.0, min(1.0, float(frac))),
            }
        if last_at > acct_latest.get(acct_key, 0):
            acct_latest[acct_key] = last_at

    if not by_acct:
        return {"available": False, "updated_at": 0, "groups": []}

    active_acct = max(by_acct.keys(), key=lambda a: acct_latest.get(a, 0))
    pools = by_acct[active_acct]
    updated_ms = acct_latest.get(active_acct, int(best_mtime * 1000))

    def _build_pool_item(pool_key: str, label: str) -> Optional[dict[str, Any]]:
        rec = pools.get(pool_key)
        if not rec:
            return None
        reset_ms = int(rec["reset_ms"])
        if reset_ms > 0 and now_ms >= reset_ms:
            # 上一周期重置时间已过且之后无新消耗，额度已恢复满额 100%
            pct = 100
            reset_sec = 0
        else:
            pct = max(0, min(100, int(round(rec["fraction"] * 100.0))))
            reset_sec = max(0, (reset_ms - now_ms) // 1000) if reset_ms > now_ms else 0
        return {
            "key": pool_key,
            "label": label,
            "remaining_pct": pct,
            "reset_in_sec": reset_sec,
            "reset_text": _format_reset_countdown(reset_sec),
        }

    group_defs = [
        ("gemini", "Gemini 模型", [("gemini-weekly", "周限额"), ("gemini-5h", "5 小时限额")]),
        ("3p", "Claude 和 GPT 模型", [("3p-weekly", "周限额"), ("3p-5h", "5 小时限额")]),
    ]
    groups: list[dict[str, Any]] = []
    for gid, gtitle, items_spec in group_defs:
        gitems = [x for pk, lbl in items_spec if (x := _build_pool_item(pk, lbl)) is not None]
        if gitems:
            groups.append({"id": gid, "title": gtitle, "items": gitems})

    return {
        "available": bool(groups),
        "updated_at": int(updated_ms // 1000) if updated_ms > 10_000_000_000 else int(updated_ms),
        "groups": groups,
    }


def get_local_usage_summary() -> dict[str, Any]:
    """离线聚合近 5 小时 / 今日 / 近 7 天本机会话 Token 消耗（0 外部请求，45s 缓存）。"""
    global _USAGE_SUMMARY_CACHE
    now = time.time()
    with _USAGE_FILE_CACHE_LOCK:
        ts_c, cached = _USAGE_SUMMARY_CACHE
        if cached and (now - ts_c) < 45.0:
            return cached

    local_now = datetime.now()
    today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    cutoffs = {
        "5h": now - 5 * 3600,
        "today": today_start,
        "7d": now - 7 * 86400,
    }
    oldest_cut = min(cutoffs.values())

    def _new_bucket() -> dict[str, Any]:
        return {
            "calls": 0,
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "output_tokens": 0,
            "convs": set(),
            "models": {},
        }

    buckets = {k: _new_bucket() for k in cutoffs}
    if BRAIN_DIR.is_dir():
        try:
            for cdir in BRAIN_DIR.iterdir():
                if not cdir.is_dir() or cdir.is_symlink() or not UUID_RE.match(cdir.name):
                    continue
                tpath = cdir / ".system_generated" / "logs" / "transcript_full.jsonl"
                if not tpath.is_file() or tpath.is_symlink():
                    continue
                try:
                    if tpath.stat().st_mtime < oldest_cut:
                        continue
                except OSError:
                    continue
                for ts, model, in_t, ca_t, ou_t in _read_usage_events_cached(tpath):
                    if ts < oldest_cut:
                        continue
                    for wkey, cut in cutoffs.items():
                        if ts >= cut:
                            b = buckets[wkey]
                            b["calls"] += 1
                            b["input_tokens"] += in_t
                            b["cache_read_tokens"] += ca_t
                            b["output_tokens"] += ou_t
                            b["convs"].add(cdir.name)
                            m_stat = b["models"].get(model)
                            if m_stat is None:
                                m_stat = {"model": model, "label": resolve_model_label(model), "calls": 0, "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}
                                b["models"][model] = m_stat
                            m_stat["calls"] += 1
                            m_stat["input_tokens"] += in_t
                            m_stat["cache_read_tokens"] += ca_t
                            m_stat["output_tokens"] += ou_t
        except OSError:
            pass

    windows_out: dict[str, Any] = {}
    for wkey, b in buckets.items():
        prompt_sum = b["input_tokens"] + b["cache_read_tokens"]
        hit_rate = round((b["cache_read_tokens"] * 100.0) / prompt_sum, 1) if prompt_sum > 0 else 0.0
        models_sorted = sorted(
            b["models"].values(),
            key=lambda x: (x["calls"], x["output_tokens"] + x["input_tokens"]),
            reverse=True,
        )[:8]
        for m in models_sorted:
            mp = m["input_tokens"] + m["cache_read_tokens"]
            m["cache_hit_rate"] = round((m["cache_read_tokens"] * 100.0) / mp, 1) if mp > 0 else 0.0
        windows_out[wkey] = {
            "calls": b["calls"],
            "input_tokens": b["input_tokens"],
            "cache_read_tokens": b["cache_read_tokens"],
            "output_tokens": b["output_tokens"],
            "total_tokens": b["input_tokens"] + b["cache_read_tokens"] + b["output_tokens"],
            "cache_hit_rate": hit_rate,
            "active_convs": len(b["convs"]),
            "by_model": models_sorted,
        }

    quota_info = load_local_quota_pools()
    result = {
        "updated_at": int(now),
        "account_quota_available": bool(quota_info.get("available")),
        "quota": quota_info,
        "windows": windows_out,
    }
    with _USAGE_FILE_CACHE_LOCK:
        _USAGE_SUMMARY_CACHE = (now, result)
    return result


def parse_conversation_messages(conv_id: str, tail: int = 240) -> dict[str, Any]:
    """
    将本地 transcript 极速组装为对标官方 Antigravity 2.0 Web 端的实时消息流：
    - 复用磁盘解析 LRU 缓存与 LS 元信息短缓存，严禁在热路径同步起 agentapi 子进程；
    - 支持按需 `tail` 切片（首屏仅传最近 40 条，展开再秒出全量 240 条）。
    """
    eff_tail = max(10, min(int(tail or 240), 240))
    tpath = resolve_transcript(conv_id)
    ls_item = _get_cached_ls_item(conv_id, ttl=2.0)
    ann = ls_item.get("annotations") or {}
    st = ls_item.get("state") or {}
    with _LS_ITEM_LOCK:
        cached_title = _CONV_TITLE_CACHE.get(conv_id, "")
    title = (ann.get("title") or "").strip() or (st.get("summary") or "").strip() or cached_title
    run_state = _get_conv_run_state(conv_id, tpath, ls_item=ls_item)

    if not tpath:
        msgs_empty: list[dict[str, Any]] = []
        if run_state == "RUN_STATE_RUNNING":
            msgs_empty.append(
                {
                    "id": "live-thinking",
                    "role": "assistant",
                    "content": "",
                    "pending": True,
                    "live_phase": "thinking",
                    "trace": [],
                    "trace_title": "正在思考",
                    "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "created_at": "",
                    "step_index": 999999,
                }
            )
        final_title = title or f"会话 {conv_id[:8]}"
        with _LS_ITEM_LOCK:
            _CONV_TITLE_CACHE[conv_id] = final_title
        return {
            "id": conv_id,
            "title": final_title,
            "run_state": run_state,
            "current_model": "",
            "current_model_label": resolve_model_label(""),
            "version": compute_conv_version(conv_id, None, run_state, final_title),
            "messages": msgs_empty,
            "active_steps": [],
            "live_focus": "",
            "waiting_hint": "",
            "total_messages": len(msgs_empty),
            "has_more": False,
            "remaining_count": 0,
            "tail": eff_tail,
            "context_usage": _build_context_usage(None, ""),
        }

    raw = _parse_transcript_raw(conv_id, tpath)
    messages = list(raw["messages"])
    cur_trace = raw["cur_trace"]
    cur_trace_start_ts = raw["cur_trace_start_ts"]
    cur_focus = raw["cur_focus"]
    cur_steps = raw["cur_steps"]
    turn_changes = raw["turn_changes"]
    turn_start_idx = raw["turn_start_idx"]
    active_subagents = raw["active_subagents"]
    active_bg_tasks = raw["active_bg_tasks"]
    pending_tool_count = raw["pending_tool_count"]
    received_tool_results = raw["received_tool_results"]
    last_planner_ts = raw["last_planner_ts"]
    last_event_ts = raw["last_event_ts"]
    last_user_ts = raw["last_user_ts"]
    last_model = raw["last_model"]

    is_running = run_state == "RUN_STATE_RUNNING"

    # 若本轮仍在运行中，判断当前精确阶段：正在执行工具 vs 工具刚返回正在思考出字
    tools_in_flight = pending_tool_count > 0 and received_tool_results < pending_tool_count
    live_phase = "tool" if tools_in_flight else "thinking"
    live_started_at = (last_planner_ts if tools_in_flight else (last_event_ts or last_planner_ts or last_user_ts))

    waiting_question = bool(raw.get("waiting_question"))
    if cur_trace:
        tail_dur = 0 if is_running else _calc_duration_sec(
            cur_trace_start_ts or str(cur_trace[0].get("created_at") or ""),
            last_event_ts or str(cur_trace[-1].get("created_at") or ""),
        )
        messages.append(
            {
                "id": "live-trace",
                "role": "assistant",
                "content": "",
                "intermediate": True,
                "pending": is_running,
                "live_phase": live_phase if is_running else "",
                "trace": cur_trace,
                "trace_duration_sec": tail_dur,
                "trace_title": _summarize_trace(
                    cur_trace, cur_focus, is_live=is_running, live_phase=live_phase, duration_sec=tail_dur
                ),
                "started_at": live_started_at if is_running else "",
                "created_at": str(cur_trace[-1].get("created_at") or ""),
                "step_index": 999999,
            }
        )
    elif is_running and not waiting_question:
        messages.append(
            {
                "id": "live-thinking",
                "role": "assistant",
                "content": "",
                "intermediate": True,
                "pending": True,
                "live_phase": "thinking",
                "trace": [],
                "trace_title": cur_focus or "正在思考",
                "started_at": live_started_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "created_at": "",
                "step_index": 999999,
            }
        )

    # 收口当前最后一轮的改动文件汇总（浅拷贝写入，不污染 LRU 缓存）
    _attach_turn_changes(messages, turn_start_idx, turn_changes)

    # 推导后台异步等待纯文字行（防历史旧会话误报：仅运行中或最近 15 分钟内活跃会话才显示）
    waiting_hint = ""
    if active_subagents > 0 or active_bg_tasks > 0:
        recent_enough = is_running or ((time.time() - float(raw["file_mtime"] or 0.0)) < 900.0)
        if recent_enough:
            if active_subagents > 0 and active_bg_tasks > 0:
                waiting_hint = f"等待 {active_subagents} 个子代理与后台任务返回结果..."
            elif active_subagents > 0:
                waiting_hint = f"等待 {active_subagents} 个子代理运行返回..."
            else:
                waiting_hint = "等待后台任务或定时器完成..."

    final_title = title or raw["fallback_title"] or f"会话 {conv_id[:8]}"
    with _LS_ITEM_LOCK:
        _CONV_TITLE_CACHE[conv_id] = final_title
    version = compute_conv_version(conv_id, tpath, run_state, final_title)

    recent_cap = messages[-240:]
    sliced = recent_cap[-eff_tail:] if len(recent_cap) > eff_tail else recent_cap
    remaining = max(0, len(recent_cap) - len(sliced))

    return {
        "id": conv_id,
        "title": final_title,
        "run_state": run_state,
        "current_model": last_model,
        "current_model_label": resolve_model_label(last_model),
        "version": version,
        "messages": sliced,
        "active_steps": cur_steps,
        "live_focus": ("等待确认选项" if waiting_question else (cur_focus if is_running else "")),
        "waiting_hint": waiting_hint,
        "total_messages": len(messages) + int(raw.get("pruned_msg_count") or 0),
        "has_more": remaining > 0,
        "remaining_count": remaining,
        "tail": eff_tail,
        "context_usage": _build_context_usage(raw.get("usage"), last_model),
    }


def _run_agentapi(subcmd: str, flags: list[str], positional: list[str], timeout: int = 25) -> subprocess.CompletedProcess:
    base = get_agentapi_cmd()
    if not base:
        raise RuntimeError("未检测到 Antigravity Sidecar 注入的 `agentapi`。请在桌面端 Sidecar 面板中启用 `Antigravity Web`。")
    proc = subprocess.run(
        [*base, subcmd, *flags, "--", *positional],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode == 0:
        return proc
    err_low = (proc.stderr or proc.stdout or "").lower()
    if "unknown flag" in err_low or "usage:" in err_low:
        return subprocess.run(
            [*base, subcmd, *flags, *positional],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    return proc


def send_message_to_conv(conv_id: str, prompt: str, logger: logging.Logger) -> None:
    if not UUID_RE.match(conv_id):
        raise ValueError("非法的会话 ID")
    proc = _run_agentapi("send-message", [], [conv_id, prompt])
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    logger.info("send-message conv=%s rc=%s out=%s", conv_id[:8], proc.returncode, combined[:200])
    if proc.returncode != 0:
        raise RuntimeError(combined[:300] or f"agentapi send-message 退出码 {proc.returncode}")


def create_new_conv(prompt: str, model: str, title: str, logger: logging.Logger, project_id: str = "") -> str:
    # 优先通过官方 ConversationService/CreateConversation 创建（原生支持指定 projectId 与 model）
    ls_payload: dict[str, Any] = {"prompt": [{"text": prompt}]}
    if project_id and project_id != "outside-of-project":
        ls_payload["projectId"] = project_id
    if title:
        ls_payload["title"] = title
    if model and model != "default":
        ls_payload["model"] = model
    ls_res, ls_code, ls_err = call_ls_service_detailed("CreateConversation", ls_payload, timeout=15.0)
    if ls_res and isinstance(ls_res.get("conversation"), dict):
        new_cid = str(ls_res["conversation"].get("id") or "").strip()
        if new_cid:
            _upsert_ls_cached_item(ls_res["conversation"], persist=True)
            logger.info(
                "CreateConversation via LS ok cid=%s proj=%s model=%s",
                new_cid[:8],
                project_id or "<none>",
                model or "default",
            )
            return new_cid
    if ls_code == 400 and ls_err:
        logger.warning("CreateConversation via LS rejected (400) model=%s err=%s", model, ls_err[:240])
        if "unknown model" in ls_err.lower() or "model" in ls_err.lower():
            label = resolve_model_label(model) or model
            raise ValueError(f"当前账号或客户端暂不支持模型「{label}」，请改选其他模型或使用默认模型。")
        raise ValueError(f"创建会话参数无效：{ls_err[:180]}")

    before_brain = (
        {c.name for c in BRAIN_DIR.iterdir() if c.is_dir() and UUID_RE.match(c.name)}
        if BRAIN_DIR.exists()
        else set()
    )
    before_events = (
        {c.name for c in EVENTS_DIR.iterdir() if c.is_file()}
        if EVENTS_DIR.exists()
        else set()
    )

    flags: list[str] = []
    if model and model != "default":
        flags.append(f"--model={model}")
    if title:
        flags.append(f"--title={title}")

    proc = _run_agentapi("new-conversation", flags, [prompt])
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    logger.info("new-conversation rc=%s out=%s", proc.returncode, combined[:240])
    if proc.returncode != 0:
        raise RuntimeError(combined[:300] or f"agentapi new-conversation 退出码 {proc.returncode}")

    m = UUID_SEARCH_RE.search(combined)
    if m:
        return m.group(0)

    # 兜底检测新创建的目录或事件文件（最多等 6 秒）
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        if EVENTS_DIR.exists():
            for ep in sorted(
                [p for p in EVENTS_DIR.iterdir() if p.is_file() and p.name not in before_events],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            ):
                try:
                    m2 = UUID_SEARCH_RE.search(ep.read_text(encoding="utf-8", errors="replace"))
                    if m2:
                        return m2.group(0)
                except OSError:
                    pass
        if BRAIN_DIR.exists():
            after_brain = {c.name for c in BRAIN_DIR.iterdir() if c.is_dir() and UUID_RE.match(c.name)}
            diff = list(after_brain - before_brain)
            if diff:
                diff.sort(key=lambda cid: (BRAIN_DIR / cid).stat().st_mtime, reverse=True)
                return diff[0]
        time.sleep(0.4)
    return ""


def _const_eq(a: str, b: str) -> bool:
    """字节级常量时间字符串比较，避免非 ASCII 字符触发 hmac.compare_digest 异常。"""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class SessionStore:
    """服务端可撤销随机会话存储（30 天过期、独立 CSRF token、退出即服务端吊销）。"""

    SESSION_TTL = 30 * 86400
    MAX_SESSIONS = 32

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            if not self._path.is_file():
                return
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                now = time.time()
                self._sessions = {
                    k: v
                    for k, v in data.items()
                    if isinstance(v, dict) and float(v.get("expires_at", 0)) > now and v.get("csrf")
                }
        except Exception:
            self._sessions = {}

    def _save_locked(self) -> None:
        try:
            _write_restricted_text(self._path, json.dumps(self._sessions, ensure_ascii=False))
        except OSError:
            pass

    def create(self) -> tuple[str, str]:
        now = time.time()
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        with self._lock:
            self._sessions = {k: v for k, v in self._sessions.items() if float(v.get("expires_at", 0)) > now}
            if len(self._sessions) >= self.MAX_SESSIONS:
                oldest = sorted(self._sessions.items(), key=lambda kv: float(kv[1].get("created_at", 0)))
                for k, _ in oldest[: len(self._sessions) - self.MAX_SESSIONS + 1]:
                    self._sessions.pop(k, None)
            self._sessions[sid] = {
                "csrf": csrf,
                "created_at": now,
                "expires_at": now + self.SESSION_TTL,
            }
            self._save_locked()
        return sid, csrf

    def get(self, sid: str) -> Optional[dict[str, Any]]:
        if not sid or len(sid) < 20:
            return None
        now = time.time()
        with self._lock:
            rec = self._sessions.get(sid)
            if not rec:
                return None
            if float(rec.get("expires_at", 0)) <= now:
                self._sessions.pop(sid, None)
                self._save_locked()
                return None
            return dict(rec)

    def revoke(self, sid: str) -> None:
        if not sid:
            return
        with self._lock:
            if sid in self._sessions:
                self._sessions.pop(sid, None)
                self._save_locked()


_STATIC_ALLOWED_FILES = {
    "index.html",
    "style.css",
    "app.js",
    "qr.js",
    "sw.js",
    "manifest.json",
    "icon.png",
    "apple-touch-icon.png",
    "icon.svg",
}

_STATIC_HASH_LOCK = threading.Lock()
_STATIC_HASH_CACHE: dict[str, tuple[int, int, str]] = {}
_STATIC_ASSET_REF_RE = re.compile(
    r"""(["'])(/static/[A-Za-z0-9._-]+|/manifest\.json)(?:\?[^"']*)?\1"""
)


def _get_static_asset_hash(fname: str) -> str:
    """按文件 (mtime_ns, size) 缓存 8 位 SHA-256 内容指纹，变更自动刷新缓存，零手工版本号。"""
    if fname not in _STATIC_ALLOWED_FILES:
        return ""
    target = STATIC_DIR / fname
    try:
        st = target.stat()
    except OSError:
        return ""
    sig = (int(st.st_mtime_ns), int(st.st_size))
    with _STATIC_HASH_LOCK:
        cached = _STATIC_HASH_CACHE.get(fname)
        if cached and cached[0] == sig[0] and cached[1] == sig[1]:
            return cached[2]
    try:
        digest = hashlib.sha256(target.read_bytes()).hexdigest()[:8]
    except OSError:
        return ""
    with _STATIC_HASH_LOCK:
        _STATIC_HASH_CACHE[fname] = (sig[0], sig[1], digest)
    return digest


def _inject_static_asset_hashes(text: str) -> str:
    """自动为 index.html / sw.js 中引用的本地静态资源追加 ?h=<sha256[:8]> 内容指纹。"""

    def _repl(m: re.Match[str]) -> str:
        quote, url = m.group(1), m.group(2)
        fname = url.rsplit("/", 1)[-1]
        h = _get_static_asset_hash(fname)
        if not h:
            return m.group(0)
        return f"{quote}{url}?h={h}{quote}"

    return _STATIC_ASSET_REF_RE.sub(_repl, text)


class PairingStore:
    """一次性短期扫码配对码管理器（纯内存，120 秒过期，验证一次即焚）。"""

    PAIR_TTL = 120
    MAX_ACTIVE = 6

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._codes: dict[str, float] = {}

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, exp in self._codes.items() if exp <= now]
        for k in expired:
            self._codes.pop(k, None)

    def create(self, ttl: int = PAIR_TTL) -> tuple[str, int]:
        now = time.time()
        exp = now + max(30, min(ttl, 300))
        code = secrets.token_urlsafe(24)
        with self._lock:
            self._prune_locked(now)
            while len(self._codes) >= self.MAX_ACTIVE:
                oldest = min(self._codes.items(), key=lambda kv: kv[1])[0]
                self._codes.pop(oldest, None)
            self._codes[code] = exp
        return code, int(exp)

    def claim(self, code: str) -> bool:
        c = str(code or "").strip()
        if not c or len(c) < 16 or len(c) > 128:
            return False
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            exp = self._codes.pop(c, None)
            return exp is not None and exp > now


class PushManager:
    """Web Push 订阅持久化与桌面端任务完成 / ask_question 后台监听推送器。"""

    MAX_SUBS = 16
    POLL_INTERVAL = 3.5
    DEDUP_WINDOW = 25.0
    DEFAULT_PREFS: dict[str, Any] = {
        "on_done": True,
        "on_question": True,
        "on_error": True,
        "dnd_enabled": False,
        "dnd_start": "23:00",
        "dnd_end": "08:00",
        "dnd_allow_question": False,
    }
    _HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

    def __init__(self, data_dir: Path, subject: str, logger: logging.Logger) -> None:
        self._logger = logger
        self._subs_path = data_dir / "push_subscriptions.json"
        self._prefs_path = data_dir / "push_prefs.json"
        self._vapid_path = data_dir / "vapid_keys.json"
        self._lock = threading.Lock()
        self._subs: dict[str, dict[str, Any]] = {}
        self._prefs: dict[str, Any] = dict(self.DEFAULT_PREFS)
        self._vapid: Optional[dict[str, Any]] = None
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._dedup: dict[str, float] = {}

        if _webpush is not None:
            try:
                self._vapid = _webpush.load_or_create_vapid_keys(self._vapid_path, subject=subject)
            except Exception as exc:
                self._logger.warning("初始化 VAPID 密钥失败: %s", exc)
        self._load_subs()
        self._load_prefs()

    @property
    def supported(self) -> bool:
        return _webpush is not None and self._vapid is not None

    @property
    def vapid_public_key(self) -> str:
        return str(self._vapid["public_key_b64"]) if self._vapid else ""

    @property
    def engine_name(self) -> str:
        return _webpush.active_engine_name() if _webpush is not None else "unavailable"

    def _load_subs(self) -> None:
        if not self._subs_path.exists():
            return
        try:
            raw = json.loads(self._subs_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw[: self.MAX_SUBS]:
                    ep = str(item.get("endpoint") or "").strip()
                    keys = item.get("keys") or {}
                    if ep and keys.get("p256dh") and keys.get("auth"):
                        self._subs[ep] = {
                            "endpoint": ep,
                            "keys": {"p256dh": str(keys["p256dh"]), "auth": str(keys["auth"])},
                            "label": str(item.get("label") or "")[:80],
                            "updated_at": float(item.get("updated_at") or time.time()),
                        }
        except Exception as exc:
            self._logger.warning("读取推送订阅失败: %s", exc)

    def _save_subs_locked(self) -> None:
        items = list(self._subs.values())
        try:
            _write_restricted_text(self._subs_path, json.dumps(items, ensure_ascii=False, indent=2) + "\n")
        except OSError as exc:
            self._logger.warning("写入推送订阅失败: %s", exc)

    def _load_prefs(self) -> None:
        if not self._prefs_path.exists():
            return
        try:
            raw = json.loads(self._prefs_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = dict(self.DEFAULT_PREFS)
                for bk in ("on_done", "on_question", "on_error", "dnd_enabled", "dnd_allow_question"):
                    if bk in raw and isinstance(raw[bk], bool):
                        merged[bk] = raw[bk]
                for tk in ("dnd_start", "dnd_end"):
                    val = str(raw.get(tk) or "").strip()
                    if self._HHMM_RE.fullmatch(val):
                        merged[tk] = val
                self._prefs = merged
        except Exception as exc:
            self._logger.warning("读取推送偏好失败: %s", exc)

    def _save_prefs_locked(self) -> None:
        try:
            _write_restricted_text(self._prefs_path, json.dumps(self._prefs, ensure_ascii=False, indent=2) + "\n")
        except OSError as exc:
            self._logger.warning("写入推送偏好失败: %s", exc)

    @classmethod
    def _parse_hhmm(cls, val: str) -> int:
        m = cls._HHMM_RE.fullmatch(str(val or "").strip())
        if not m:
            raise ValueError("时间格式须为 HH:MM（00:00–23:59）")
        return int(m.group(1)) * 60 + int(m.group(2))

    @classmethod
    def _is_in_dnd(cls, prefs: dict[str, Any], now_dt: Optional[datetime] = None) -> bool:
        if not prefs.get("dnd_enabled"):
            return False
        cur = now_dt or datetime.now()
        cur_m = cur.hour * 60 + cur.minute
        try:
            start_m = cls._parse_hhmm(str(prefs.get("dnd_start") or "23:00"))
            end_m = cls._parse_hhmm(str(prefs.get("dnd_end") or "08:00"))
        except ValueError:
            return False
        if start_m == end_m:
            return True
        if start_m < end_m:
            return start_m <= cur_m < end_m
        return cur_m >= start_m or cur_m < end_m

    def prefs_status(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._prefs)
        now_dt = datetime.now()
        return {
            "prefs": snap,
            "dnd_active": self._is_in_dnd(snap, now_dt),
            "server_time": now_dt.strftime("%H:%M"),
        }

    def update_prefs(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("无效的推送偏好载荷")
        with self._lock:
            nxt = dict(self._prefs)
            for bk in ("on_done", "on_question", "on_error", "dnd_enabled", "dnd_allow_question"):
                if bk in patch:
                    if not isinstance(patch[bk], bool):
                        raise ValueError(f"字段 {bk} 必须为布尔值")
                    nxt[bk] = patch[bk]
            for tk in ("dnd_start", "dnd_end"):
                if tk in patch:
                    val = str(patch[tk] or "").strip()
                    self._parse_hhmm(val)
                    nxt[tk] = val
            self._prefs = nxt
            self._save_prefs_locked()
        return self.prefs_status()

    def should_deliver(self, event_kind: str) -> tuple[bool, str]:
        key_map = {"done": "on_done", "question": "on_question", "error": "on_error"}
        pref_key = key_map.get(event_kind, "")
        with self._lock:
            snap = dict(self._prefs)
        if pref_key and not snap.get(pref_key, True):
            return False, f"disabled:{event_kind}"
        if self._is_in_dnd(snap):
            if event_kind == "question" and snap.get("dnd_allow_question"):
                return True, ""
            return False, "dnd"
        return True, ""

    def count(self) -> int:
        with self._lock:
            return len(self._subs)

    def subscribe(self, sub: dict[str, Any], label: str = "") -> int:
        if not self.supported or _webpush is None:
            raise RuntimeError("当前后端未启用 Web Push 引擎")
        endpoint = _webpush.validate_push_endpoint(str(sub.get("endpoint") or ""))
        keys = sub.get("keys") or {}
        p256dh = str(keys.get("p256dh") or "").strip()
        auth = str(keys.get("auth") or "").strip()
        if not p256dh or not auth:
            raise ValueError("订阅对象缺少 keys.p256dh 或 keys.auth")
        # 校验公钥与 auth 密钥合法性
        pub_bytes = _webpush.b64u_decode(p256dh)
        auth_bytes = _webpush.b64u_decode(auth)
        _webpush._p256_parse_uncompressed(pub_bytes)
        if len(auth_bytes) < 16:
            raise ValueError("无效的 auth 密钥长度")

        with self._lock:
            if endpoint not in self._subs and len(self._subs) >= self.MAX_SUBS:
                oldest_ep = min(self._subs.items(), key=lambda kv: kv[1].get("updated_at", 0))[0]
                self._subs.pop(oldest_ep, None)
            self._subs[endpoint] = {
                "endpoint": endpoint,
                "keys": {"p256dh": p256dh, "auth": auth},
                "label": str(label or "")[:80],
                "updated_at": time.time(),
            }
            self._save_subs_locked()
            cnt = len(self._subs)
        self._wake_event.set()
        return cnt

    def unsubscribe(self, endpoint: str) -> int:
        ep = str(endpoint or "").strip()
        with self._lock:
            if ep in self._subs:
                self._subs.pop(ep, None)
                self._save_subs_locked()
            return len(self._subs)

    def send_notification(
        self,
        title: str,
        body: str,
        *,
        conv_id: str = "",
        tag: str = "",
        target_endpoint: str = "",
    ) -> dict[str, Any]:
        if not self.supported or _webpush is None or self._vapid is None:
            return {"ok": False, "sent": 0, "failed": 0, "removed": 0, "error": "Web Push 不可用"}
        with self._lock:
            if target_endpoint:
                s = self._subs.get(target_endpoint)
                targets = [dict(s)] if s else []
            else:
                targets = [dict(v) for v in self._subs.values()]
        if not targets:
            return {"ok": False, "sent": 0, "failed": 0, "removed": 0, "error": "当前暂无已订阅设备"}

        payload = {
            "title": str(title or "Antigravity 提醒")[:100],
            "body": str(body or "")[:240],
            "conv_id": conv_id,
            "url": f"/?conv={conv_id}" if conv_id else "/",
            "tag": tag or (f"agy-{conv_id}" if conv_id else "agy-notice"),
        }
        sent = 0
        failed = 0
        stale_eps: list[str] = []
        last_err = ""
        for sub in targets:
            try:
                ok, code, detail = _webpush.send_webpush(sub, payload, self._vapid)
                if ok:
                    sent += 1
                else:
                    failed += 1
                    last_err = f"HTTP {code}: {detail}" if code else detail
                    if code in (404, 410):
                        stale_eps.append(sub["endpoint"])
            except Exception as exc:
                failed += 1
                last_err = str(exc)

        if stale_eps:
            with self._lock:
                for ep in stale_eps:
                    self._subs.pop(ep, None)
                self._save_subs_locked()
        return {
            "ok": sent > 0,
            "sent": sent,
            "failed": failed,
            "removed": len(stale_eps),
            "error": "" if sent > 0 else last_err,
        }

    def _should_fire(self, key: str) -> bool:
        now = time.time()
        last = self._dedup.get(key, 0.0)
        if now - last < self.DEDUP_WINDOW:
            return False
        self._dedup[key] = now
        if len(self._dedup) > 256:
            cutoff = now - 300.0
            self._dedup = {k: v for k, v in self._dedup.items() if v >= cutoff}
        return True

    @staticmethod
    def _extract_alert_state(cid: str) -> tuple[str, str, str, str, str]:
        """返回 (pending_question_id, pending_question_text, latest_assistant_snippet, tail_error_id, tail_error_text)。"""
        tpath = resolve_transcript(cid)
        if not tpath:
            return "", "", "", "", ""
        raw = _parse_transcript_raw(cid, tpath)
        msgs = raw.get("messages") or []
        pending_qid = ""
        pending_qtxt = ""
        last_reply = ""
        last_err_id = ""
        last_err_txt = ""
        for m in reversed(msgs):
            if m.get("role") == "user":
                break
            q_card = m.get("question_card")
            if not pending_qid and isinstance(q_card, dict) and not q_card.get("answered"):
                qs = q_card.get("questions") or []
                if qs:
                    pending_qid = str(m.get("id") or "")
                    if isinstance(qs[0], dict):
                        pending_qtxt = str(qs[0].get("question") or "").strip()
            if not last_err_id and m.get("role") == "error":
                etxt = re.sub(r"\s+", " ", str(m.get("content") or "")).strip()
                last_err_id = str(m.get("id") or "")
                last_err_txt = etxt or "桌面端任务执行出错，请点击查看详情。"
            if not last_reply and m.get("role") == "assistant" and not m.get("intermediate"):
                txt = re.sub(r"\s+", " ", str(m.get("content") or "")).strip()
                if txt:
                    last_reply = txt
        return pending_qid, pending_qtxt, last_reply, last_err_id, last_err_txt

    def start(self) -> None:
        if not self.supported:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()

        def _fetch_watch_convs() -> list[dict[str, Any]]:
            """仅做轻量头部探测（pageSize=12 早停，绝不触发 283 DB 全扫与项目目录读盘），顺带预热进程缓存。"""
            head_ok, head_items, _ = _fetch_ls_conversations_head(page_size=12, timeout=4.0)
            if head_ok:
                now_ts = time.time()
                out: list[dict[str, Any]] = []
                with _LS_ITEM_LOCK:
                    for it in head_items:
                        cid = str(it.get("id") or "").strip()
                        if not cid:
                            continue
                        ann = it.get("annotations") or {}
                        st = it.get("state") or {}
                        if ann.get("archived"):
                            continue
                        title = (ann.get("title") or "").strip() or (st.get("summary") or "").strip() or _CONV_TITLE_CACHE.get(cid, "") or cid[:8]
                        rs = str(st.get("runState") or "RUN_STATE_IDLE")
                        _LS_ITEM_CACHE[cid] = (now_ts, it)
                        if title and title != cid[:8]:
                            _CONV_TITLE_CACHE[cid] = title
                        out.append({"id": cid, "title": title, "run_state": rs})
                with _RUN_STATE_LOCK:
                    for item in out:
                        _RUN_STATE_CACHE[item["id"]] = (now_ts, item["run_state"])
                return out
            return list_conversations(limit=12, include_archived=False)

        def _watch_loop() -> None:
            known_state: dict[str, str] = {}
            known_qids: dict[str, str] = {}
            known_err_ids: dict[str, str] = {}
            known_sig: dict[str, tuple[int, int]] = {}
            initialized = False
            last_activity_mono = time.monotonic()

            while not self._stop_event.is_set():
                if self.count() == 0:
                    initialized = False
                    known_state.clear()
                    known_qids.clear()
                    known_err_ids.clear()
                    known_sig.clear()
                    self._wake_event.wait(timeout=15.0)
                    self._wake_event.clear()
                    continue

                any_running = False
                had_change = False
                try:
                    convs = _fetch_watch_convs()
                    if not initialized:
                        for c in convs:
                            cid = str(c.get("id") or "")
                            if not cid:
                                continue
                            rs0 = str(c.get("run_state") or "RUN_STATE_IDLE")
                            known_state[cid] = rs0
                            if rs0 == "RUN_STATE_RUNNING":
                                any_running = True
                            tpath = resolve_transcript(cid)
                            if tpath:
                                try:
                                    st = tpath.stat()
                                    known_sig[cid] = (st.st_mtime_ns, st.st_size)
                                except OSError:
                                    pass
                            qid, _, _, eid0, _ = self._extract_alert_state(cid)
                            if qid:
                                known_qids[cid] = qid
                            if eid0:
                                known_err_ids[cid] = eid0
                        initialized = True
                    else:
                        for idx, c in enumerate(convs):
                            cid = str(c.get("id") or "")
                            if not cid:
                                continue
                            title = str(c.get("title") or cid[:8]).strip()
                            cur_rs = str(c.get("run_state") or "RUN_STATE_IDLE")
                            prev_rs = known_state.get(cid, "")
                            known_state[cid] = cur_rs
                            if cur_rs == "RUN_STATE_RUNNING":
                                any_running = True
                            if prev_rs and prev_rs != cur_rs:
                                had_change = True

                            # 检查 transcript 文件是否发生变化（仅对前 6 个最活跃或刚状态跳变的会话解析）
                            tpath = resolve_transcript(cid)
                            sig_changed = False
                            if tpath and (idx < 6 or prev_rs == "RUN_STATE_RUNNING" or cur_rs == "RUN_STATE_RUNNING"):
                                try:
                                    st = tpath.stat()
                                    cur_sig = (st.st_mtime_ns, st.st_size)
                                    if known_sig.get(cid) != cur_sig:
                                        known_sig[cid] = cur_sig
                                        sig_changed = True
                                        had_change = True
                                except OSError:
                                    pass

                            pending_qid = ""
                            pending_qtxt = ""
                            last_reply = ""
                            tail_err_id = ""
                            tail_err_txt = ""
                            if sig_changed or (prev_rs == "RUN_STATE_RUNNING" and cur_rs != "RUN_STATE_RUNNING"):
                                pending_qid, pending_qtxt, last_reply, tail_err_id, tail_err_txt = self._extract_alert_state(cid)

                            # 事件 1：出现新的未回答 ask_question 交互提问
                            if pending_qid and known_qids.get(cid) != pending_qid:
                                known_qids[cid] = pending_qid
                                allow, reason = self.should_deliver("question")
                                if not allow:
                                    self._logger.debug("提问提醒已按偏好跳过 conv=%s reason=%s", cid[:8], reason)
                                elif self._should_fire(f"q:{cid}:{pending_qid}"):
                                    snippet = (pending_qtxt or "有新的确认问题等待你选择").strip()[:110]
                                    res = self.send_notification(
                                        f"需要你的确认 · {title}",
                                        snippet,
                                        conv_id=cid,
                                        tag=f"agy-q-{cid}",
                                    )
                                    self._logger.info(
                                        "已推送提问提醒 conv=%s sent=%s err=%s",
                                        cid[:8],
                                        res.get("sent"),
                                        res.get("error") or "-",
                                    )
                                continue

                            # 事件 2：当前轮次出现异常报错或进入错误/失败运行态
                            is_err_state = prev_rs == "RUN_STATE_RUNNING" and cur_rs in ("RUN_STATE_ERROR", "RUN_STATE_FAILED")
                            is_new_err_msg = bool(tail_err_id and known_err_ids.get(cid) != tail_err_id)
                            if is_new_err_msg:
                                known_err_ids[cid] = tail_err_id
                            if is_err_state or is_new_err_msg:
                                allow, reason = self.should_deliver("error")
                                dedup_key = f"err:{cid}:{tail_err_id or cur_rs}"
                                if not allow:
                                    self._logger.debug("异常提醒已按偏好跳过 conv=%s reason=%s", cid[:8], reason)
                                elif self._should_fire(dedup_key):
                                    snippet = (tail_err_txt or "桌面端任务执行异常中断，请点击查看详情。").strip()[:110]
                                    res = self.send_notification(
                                        f"执行异常 · {title}",
                                        snippet,
                                        conv_id=cid,
                                        tag=f"agy-err-{cid}",
                                    )
                                    self._logger.info(
                                        "已推送异常提醒 conv=%s sent=%s err=%s",
                                        cid[:8],
                                        res.get("sent"),
                                        res.get("error") or "-",
                                    )
                                continue

                            # 事件 3：运行中任务执行完毕（RUNNING -> IDLE 且当前不在等待提问/无报错）
                            if prev_rs == "RUN_STATE_RUNNING" and cur_rs != "RUN_STATE_RUNNING" and not pending_qid and not tail_err_txt:
                                allow, reason = self.should_deliver("done")
                                if not allow:
                                    self._logger.debug("完成提醒已按偏好跳过 conv=%s reason=%s", cid[:8], reason)
                                elif self._should_fire(f"done:{cid}"):
                                    snippet = (last_reply or "桌面端任务已执行完毕，点击查看详情。").strip()[:110]
                                    res = self.send_notification(
                                        f"任务已完成 · {title}",
                                        snippet,
                                        conv_id=cid,
                                        tag=f"agy-done-{cid}",
                                    )
                                    self._logger.info(
                                        "已推送完成提醒 conv=%s sent=%s err=%s",
                                        cid[:8],
                                        res.get("sent"),
                                        res.get("error") or "-",
                                    )
                except Exception as exc:
                    self._logger.debug("后台推送监听周期异常: %s", exc)

                now_mono = time.monotonic()
                if any_running or had_change:
                    last_activity_mono = now_mono
                    wait_sec = 3.0
                elif (now_mono - last_activity_mono) < 180.0:
                    wait_sec = 8.0
                else:
                    wait_sec = 15.0

                # 可被 Web 端发消息/新建会话瞬间唤醒，立刻切回 3s 灵敏监听
                if self._wake_event.wait(timeout=wait_sec):
                    self._wake_event.clear()
                    last_activity_mono = time.monotonic()

        self._thread = threading.Thread(target=_watch_loop, name="push-watcher", daemon=True)
        self._thread.start()

    def notify_activity(self) -> None:
        """外部（Web 发消息/新建会话）有新任务活动时立刻唤醒后台监听并恢复高频态。"""
        if self.count() > 0:
            self._wake_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()


def make_handler(
    cfg: dict[str, str],
    logger: logging.Logger,
    sessions: SessionStore,
    pairing: Optional[PairingStore] = None,
    push_mgr: Optional[PushManager] = None,
):
    pairing_store = pairing or PairingStore()
    access_token = cfg["WEB_ACCESS_TOKEN"]
    extra_shortcuts = cfg.get("WEB_EXTRA_SHORTCUTS", "")
    enable_tunnel = cfg.get("WEB_ENABLE_TUNNEL", "false").lower() in ("1", "true", "yes")
    has_named_tunnel = bool(cfg.get("CLOUDFLARE_TUNNEL_TOKEN", "").strip())
    # Cloudflare Quick Tunnel 不支持 SSE，服务端显式声明能力避免客户端无效重连
    sse_supported = (not enable_tunnel) or has_named_tunnel

    fail_lock = threading.Lock()
    login_failures: dict[str, list[float]] = {}
    max_tracked_ips = 2000

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            super().setup()
            try:
                self.connection.settimeout(30.0)
            except OSError:
                pass

        def _is_https_request(self) -> bool:
            xfp = self.headers.get("X-Forwarded-Proto", "").strip().lower()
            if xfp == "https":
                return True
            cfv = self.headers.get("CF-Visitor", "").strip().lower()
            if '"https"' in cfv:
                return True
            return False

        def _client_ip(self) -> str:
            peer = self.client_address[0] if self.client_address else "unknown"
            # 仅当来自本机回环反代（如 cloudflared / nginx）时信任代理转发头
            if peer in ("127.0.0.1", "::1"):
                for hdr in ("CF-Connecting-IP", "X-Forwarded-For"):
                    v = self.headers.get(hdr, "").strip()
                    if v:
                        return v.split(",")[0].strip()[:64]
            return peer

        def _check_or_record_fail(self, ip: str, record: bool = False) -> bool:
            """原子检查（并可选记录）认证失败限流，带全局容量上限防内存耗尽。"""
            now = time.time()
            with fail_lock:
                if len(login_failures) > max_tracked_ips:
                    expired = [k for k, v in login_failures.items() if not v or (now - v[-1]) >= 300]
                    for k in expired:
                        login_failures.pop(k, None)
                    if len(login_failures) > max_tracked_ips:
                        login_failures.clear()
                recent = [t for t in login_failures.get(ip, []) if now - t < 300]
                if record:
                    recent.append(now)
                if recent:
                    login_failures[ip] = recent
                else:
                    login_failures.pop(ip, None)
                return len(recent) >= 5

        def _clear_login_fail(self, ip: str) -> None:
            with fail_lock:
                login_failures.pop(ip, None)

        def log_message(self, format: str, *args: Any) -> None:
            # 脱敏访问日志：仅记录路径（剥离 query 参数）与状态码，严禁把任何参数写入日志
            raw_path = getattr(self, "path", "")
            clean_path = urllib.parse.urlparse(raw_path).path if raw_path else "-"
            status = args[1] if len(args) >= 2 else "-"
            logger.debug("HTTP %s %s %s -> %s", self._client_ip(), getattr(self, "command", "-"), clean_path, status)

        def _cookie_header(self, sid: str, max_age: int) -> str:
            sec = "; Secure" if self._is_https_request() else ""
            return f"agy_session={sid}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax{sec}"

        def _authenticate(self) -> tuple[bool, str, str, str]:
            """
            校验认证状态，返回 `(authed, method, sid, csrf_token)`：
            - 仅支持服务端随机会话 Cookie 与 Authorization Bearer；
            - 彻底移除 URL query token，避免主口令进入 URL、历史和代理日志；
            - 对错误 Bearer 同样触发原子限流。
            """
            raw_cookie = self.headers.get("Cookie", "")
            if raw_cookie:
                ck = http.cookies.SimpleCookie()
                try:
                    ck.load(raw_cookie)
                    if "agy_session" in ck:
                        sid = ck["agy_session"].value
                        rec = sessions.get(sid)
                        if rec:
                            return (True, "cookie", sid, str(rec.get("csrf") or ""))
                except Exception:
                    pass

            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                ip = self._client_ip()
                if self._check_or_record_fail(ip, record=False):
                    return (False, "rate_limited", "", "")
                if _const_eq(auth[7:].strip(), access_token):
                    self._clear_login_fail(ip)
                    return (True, "bearer", "", "")
                self._check_or_record_fail(ip, record=True)
            return (False, "", "", "")

        def _verify_csrf_and_origin(self, auth_method: str, expected_csrf: str) -> Optional[str]:
            """对 Cookie 认证的写请求强制校验 Origin 与会话绑定 CSRF token。"""
            if auth_method != "cookie":
                return None
            origin = self.headers.get("Origin", "").strip()
            host = self.headers.get("Host", "").strip().lower()
            if origin and host:
                try:
                    o_parsed = urllib.parse.urlparse(origin)
                    o_host = (o_parsed.netloc or "").lower()
                    if o_host != host:
                        return "跨源写请求被拒绝（Origin 不匹配）"
                except Exception:
                    return "非法 Origin 头"
            req_csrf = self.headers.get("X-CSRF-Token", "").strip()
            if not expected_csrf or not req_csrf or not _const_eq(req_csrf, expected_csrf):
                return "CSRF 校验失败，请刷新页面后重试"
            return None

        def _add_common_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")

        def _accepts_gzip(self) -> bool:
            ae = (self.headers.get("Accept-Encoding") or "").lower()
            return "gzip" in ae

        def _send_json(
            self,
            code: int,
            obj: Any,
            extra_headers: Optional[dict[str, str]] = None,
            close_conn: bool = False,
        ) -> None:
            if close_conn:
                self.close_connection = True
            body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            use_gzip = len(body) >= 1024 and self._accepts_gzip()
            if use_gzip:
                body = gzip.compress(body, compresslevel=5)
            self.send_response(code)
            self._add_common_security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if close_conn:
                self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_static(self, rel_name: str, req_hash: str = "") -> None:
            clean = rel_name.lstrip("/")
            if clean not in _STATIC_ALLOWED_FILES:
                self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
                return
            static_root = STATIC_DIR.resolve()
            try:
                target = (static_root / clean).resolve(strict=True)
                st_file = target.stat()
            except OSError:
                self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
                return
            if not target.is_relative_to(static_root) or not stat.S_ISREG(st_file.st_mode):
                self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
                return

            mtime_ns = int(st_file.st_mtime_ns)
            if clean in ("index.html", "sw.js"):
                # index.html / sw.js 会内联其余静态文件哈希，签名需关联关键资源指纹确保升级即刻刷新
                dep_sig = "|".join(_get_static_asset_hash(n) for n in ("app.js", "style.css", "qr.js", "manifest.json"))
            else:
                dep_sig = _get_static_asset_hash(clean)

            cached_entry = None
            with _STATIC_MEM_CACHE_LOCK:
                hit = _STATIC_MEM_CACHE.get(clean)
                if hit and hit[0] == mtime_ns and hit[1] == dep_sig:
                    cached_entry = hit

            if cached_entry is None:
                raw_data = target.read_bytes()
                if clean in ("index.html", "sw.js"):
                    raw_data = _inject_static_asset_hashes(raw_data.decode("utf-8")).encode("utf-8")
                ctype, _ = mimetypes.guess_type(str(target))
                compressible = False
                if target.suffix == ".js":
                    ctype = "application/javascript; charset=utf-8"
                    compressible = True
                elif target.suffix == ".css":
                    ctype = "text/css; charset=utf-8"
                    compressible = True
                elif target.suffix == ".html":
                    ctype = "text/html; charset=utf-8"
                    compressible = True
                elif target.suffix == ".json":
                    ctype = "application/manifest+json; charset=utf-8"
                    compressible = True
                elif target.suffix == ".svg":
                    ctype = "image/svg+xml"
                    compressible = True
                gz_data = gzip.compress(raw_data, compresslevel=6) if (compressible and len(raw_data) >= 1024) else None
                etag = '"' + hashlib.blake2b(raw_data, digest_size=8).hexdigest() + '"'
                cached_entry = (mtime_ns, dep_sig, ctype or "application/octet-stream", raw_data, gz_data, etag)
                with _STATIC_MEM_CACHE_LOCK:
                    _STATIC_MEM_CACHE[clean] = cached_entry

            _, _, ctype, raw_data, gz_data, etag = cached_entry
            is_fingerprinted = (
                clean not in ("index.html", "sw.js", "manifest.json")
                and bool(req_hash)
                and req_hash == _get_static_asset_hash(clean)
            )
            cache_ctrl = "public, max-age=31536000, immutable" if is_fingerprinted else "no-cache"

            if _etag_matches(self.headers.get("If-None-Match", ""), etag):
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self._add_common_security_headers()
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cache_ctrl)
                if clean == "sw.js":
                    self.send_header("Service-Worker-Allowed", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            use_gzip = gz_data is not None and self._accepts_gzip()
            data = gz_data if use_gzip and gz_data is not None else raw_data
            self.send_response(HTTPStatus.OK)
            self._add_common_security_headers()
            self.send_header("Content-Type", ctype)
            self.send_header("ETag", etag)
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_ctrl)
            if clean == "sw.js":
                self.send_header("Service-Worker-Allowed", "/")
            self.end_headers()
            self.wfile.write(data)

        def _send_file_safe(self, target: Path, force_download: bool = False, max_size: int = 25 * 1024 * 1024) -> None:
            """
            安全流式发送文件，彻底阻断同源 HTML/SVG 主动内容 XSS：
            - 仅通过魔数校验的安全栅格图片在非下载模式下可同源内嵌；
            - 其余任何类型一律强制 application/octet-stream + attachment + nosniff + sandbox CSP。
            """
            try:
                st = target.stat()
            except OSError:
                self._send_json(404, {"error": "文件不存在"})
                return
            if not stat.S_ISREG(st.st_mode):
                self._send_json(404, {"error": "文件不存在"})
                return
            sz = st.st_size
            if sz > max_size:
                self._send_json(413, {"error": f"文件超过 {max_size // (1024 * 1024)} MB 限制"})
                return
            try:
                with open(target, "rb") as fb:
                    head = fb.read(32)
                    fb.seek(0)
                    safe_img_mime = None if force_download else _sniff_safe_raster_mime(target.suffix.lower(), head)
                    if safe_img_mime:
                        img_etag = f'W/"{int(st.st_mtime_ns):x}-{sz:x}"'
                        if _etag_matches(self.headers.get("If-None-Match", ""), img_etag):
                            self.send_response(HTTPStatus.NOT_MODIFIED)
                            self._add_common_security_headers()
                            self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
                            self.send_header("ETag", img_etag)
                            self.send_header("Cache-Control", "private, max-age=86400")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                    self.send_response(200)
                    self._add_common_security_headers()
                    self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
                    if safe_img_mime:
                        self.send_header("ETag", img_etag)
                        self.send_header("Cache-Control", "private, max-age=86400")
                    else:
                        self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(sz))
                    if safe_img_mime:
                        self.send_header("Content-Type", safe_img_mime)
                    else:
                        safe_fn = urllib.parse.quote(target.name)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{safe_fn}")
                    self.end_headers()
                    rem = sz
                    while rem > 0:
                        chunk = fb.read(min(65536, rem))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        rem -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
            except OSError:
                self.close_connection = True

        def _read_chunked_body(self, max_bytes: int) -> bytes:
            """按 RFC 7230 读取 Transfer-Encoding: chunked 请求体，兼容 Cloudflare / 反代流式上传。"""
            buf = bytearray()
            while True:
                size_line = self.rfile.readline(256)
                if not size_line:
                    raise EOFError("客户端提前断开，分块请求体不完整")
                size_token = size_line.split(b";", 1)[0].strip()
                try:
                    chunk_len = int(size_token, 16)
                except ValueError:
                    raise ValueError("非法 chunked 分块长度")
                if chunk_len < 0:
                    raise ValueError("非法 chunked 分块长度")
                if chunk_len == 0:
                    # 消费尾随 trailer 头直至空行
                    while True:
                        trailer = self.rfile.readline(256)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                if len(buf) + chunk_len > max_bytes:
                    raise OverflowError("请求体超过大小限制")
                rem = chunk_len
                while rem > 0:
                    part = self.rfile.read(min(65536, rem))
                    if not part:
                        raise EOFError("客户端提前断开，分块数据不完整")
                    buf.extend(part)
                    rem -= len(part)
                # 消费每个分块末尾的 CRLF
                crlf = self.rfile.read(2)
                if crlf not in (b"\r\n", b"\n"):
                    raise ValueError("分块结尾格式异常")
            return bytes(buf)

        def _read_exact_body(self, max_bytes: int) -> bytes:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                return self._read_chunked_body(max_bytes)
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                raise ValueError("非法 Content-Length")
            if length < 0:
                raise ValueError("非法 Content-Length")
            if length > max_bytes:
                raise OverflowError("请求体超过大小限制")
            if length == 0:
                return b""
            buf = bytearray()
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    raise EOFError("客户端提前断开，请求体不完整")
                buf.extend(chunk)
                remaining -= len(chunk)
            return bytes(buf)

        def _read_json_body(self, max_bytes: int = 28 * 1024 * 1024) -> dict[str, Any]:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype and ctype != "application/json":
                raise TypeError("仅接受 application/json 请求体")
            raw_bytes = self._read_exact_body(max_bytes)
            if not raw_bytes.strip():
                return {}
            obj = json.loads(raw_bytes.decode("utf-8", errors="replace"))
            if not isinstance(obj, dict):
                raise ValueError("JSON 请求体必须为对象")
            return obj

        def _parse_int_qs(self, qs: dict[str, list[str]], key: str, default: int = 0) -> int:
            raw = (qs.get(key) or [""])[0].strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                return default

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            # 静态外壳文件允许直接加载（API 数据严格校验认证）
            if path == "/" or path == "/index.html":
                self._send_static("index.html")
                return

            if path in ("/favicon.ico", "/icon.png"):
                self._send_static("icon.png")
                return

            if path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
                self._send_static("apple-touch-icon.png")
                return

            if path.startswith("/static/") or path in ("/manifest.json", "/icon.svg", "/sw.js"):
                fname = path[len("/static/") :] if path.startswith("/static/") else path.lstrip("/")
                req_h = (qs.get("h") or [""])[0].strip()
                self._send_static(fname, req_hash=req_h)
                return

            if path == "/api/health":
                # 匿名健康探针仅返回存活信号，不暴露主机名等环境信息
                self._send_json(200, {"ok": True})
                return

            authed, auth_method, _sid, csrf_token = self._authenticate()
            if path == "/api/auth/status":
                if not authed:
                    self._send_json(200, {"authenticated": False})
                    return
                ui_meta = _read_host_ui_meta()
                self._send_json(
                    200,
                    {
                        "authenticated": True,
                        "version": APP_VERSION,
                        "csrf_token": csrf_token,
                        "hostname": ui_meta["hostname"],
                        "system_hostname": ui_meta["system_hostname"],
                        "remote_hostname": ui_meta["remote_hostname"],
                        "permission_preset": ui_meta["permission_preset"],
                        "permission_label": ui_meta["permission_label"],
                        "terminal_sandbox": ui_meta["terminal_sandbox"],
                        "greeting_name": ui_meta["greeting_name"],
                        "agentapi_ready": bool(get_agentapi_cmd()),
                        "ls_ready": bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS") and os.environ.get("ANTIGRAVITY_CSRF_TOKEN")),
                        "sse_supported": sse_supported,
                        "push_supported": bool(push_mgr and push_mgr.supported),
                    },
                )
                return

            if not authed:
                code = 429 if auth_method == "rate_limited" else 401
                msg = "口令错误次数过多，请 5 分钟后再试" if code == 429 else "未登录或口令无效"
                self._send_json(code, {"error": msg})
                return

            if path == "/api/conversations":
                q = (qs.get("q") or [""])[0]
                limit = self._parse_int_qs(qs, "limit", 100)
                inc_arch = (qs.get("include_archived") or ["0"])[0] in ("1", "true", "yes")
                force_sync = (qs.get("force") or ["0"])[0] in ("1", "true", "yes")
                items, sync_meta = list_conversations_with_meta(
                    limit=max(1, min(limit, 200)), search=q, include_archived=inc_arch, force=force_sync
                )
                payload_obj = {
                    "conversations": items,
                    "projects": load_projects(),
                    "agentapi_ready": bool(get_agentapi_cmd()),
                    "ls_synced": bool(sync_meta.get("ls_synced")),
                    "ls_from_cache": bool(sync_meta.get("ls_from_cache")),
                }
                raw_json = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                list_etag = 'W/"' + hashlib.blake2b(raw_json, digest_size=8).hexdigest() + '"'
                if not force_sync and _etag_matches(self.headers.get("If-None-Match", ""), list_etag):
                    self.send_response(HTTPStatus.NOT_MODIFIED)
                    self._add_common_security_headers()
                    self.send_header("ETag", list_etag)
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                use_gzip = len(raw_json) >= 1024 and self._accepts_gzip()
                out_body = gzip.compress(raw_json, compresslevel=5) if use_gzip else raw_json
                self.send_response(HTTPStatus.OK)
                self._add_common_security_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("ETag", list_etag)
                self.send_header("Cache-Control", "no-cache")
                if use_gzip:
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                self.send_header("Content-Length", str(len(out_body)))
                self.end_headers()
                self.wfile.write(out_body)
                return

            m_sse = re.fullmatch(r"/api/conversations/([^/]+)/stream", path)
            if m_sse:
                global _SSE_ACTIVE_COUNT
                cid = m_sse.group(1)
                if not UUID_RE.match(cid):
                    self._send_json(400, {"error": "非法会话 ID"})
                    return
                if not sse_supported:
                    self._send_json(501, {"error": "当前隧道模式不支持 SSE，请使用自适应轮询"})
                    return

                # 仅在锁内做名额判定，绝不在持锁期间写网络响应
                acquired = False
                with _SSE_LOCK:
                    if _SSE_ACTIVE_COUNT < MAX_SSE_CONNECTIONS:
                        _SSE_ACTIVE_COUNT += 1
                        acquired = True
                if not acquired:
                    self._send_json(429, {"error": "实时通道连接已满，请降级短轮询"}, close_conn=True)
                    return

                self.close_connection = True
                try:
                    try:
                        self.connection.settimeout(12.0)
                    except OSError:
                        pass
                    last_ver = (qs.get("version") or [""])[0]
                    tail_n = self._parse_int_qs(qs, "tail", 240)
                    self.send_response(HTTPStatus.OK)
                    self._add_common_security_headers()
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache, no-transform")
                    self.send_header("Connection", "close")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()

                    started = time.monotonic()
                    last_ping = started
                    last_state_check = 0.0
                    last_activity_mono = started
                    cached_run_state = ""
                    cached_tpath = resolve_transcript(cid)
                    with _LS_ITEM_LOCK:
                        cached_title = _CONV_TITLE_CACHE.get(cid, "")

                    # 预热增量补丁基线：若前端传来的 version 与服务端当前一致，首条变动即可直接走 1–6 KB 的 event: patch
                    last_sent_ver = ""
                    last_sent_sigs: list[tuple[str, str]] = []
                    if last_ver:
                        try:
                            seed_data = parse_conversation_messages(cid, tail=tail_n)
                            if str(seed_data.get("version") or "") == last_ver:
                                seed_msgs = seed_data.get("messages") or []
                                last_sent_sigs = [(str(m.get("id") or ""), _sse_msg_sig(m)) for m in seed_msgs]
                                last_sent_ver = last_ver
                                cached_run_state = str(seed_data.get("run_state") or cached_run_state)
                                cached_title = str(seed_data.get("title") or cached_title)
                                last_state_check = started
                        except Exception:
                            pass

                    # 最长保活 4 分钟后主动结束连接定界，由前端带最新 version 自动重连
                    while (time.monotonic() - started) < 240.0:
                        now_mono = time.monotonic()
                        if cached_tpath is None or not cached_tpath.is_file():
                            cached_tpath = resolve_transcript(cid)
                        tpath = cached_tpath
                        is_active_stream = (cached_run_state == "RUN_STATE_RUNNING") or ((now_mono - last_activity_mono) < 12.0)
                        state_interval = 1.5 if is_active_stream else 5.0
                        state_ttl = 1.2 if is_active_stream else 4.0
                        if not cached_run_state or (now_mono - last_state_check) >= state_interval:
                            new_rs = _get_conv_run_state(cid, tpath, ttl=state_ttl)
                            if new_rs != cached_run_state:
                                last_activity_mono = now_mono
                            cached_run_state = new_rs
                            last_state_check = now_mono

                        cur_ver = compute_conv_version(cid, tpath, cached_run_state, cached_title)
                        # 若仅标题未预热但文件 mtime/size/run_state 与前端完全一致，跳过重复首推
                        if (
                            last_ver
                            and not cached_title
                            and cur_ver.rsplit(":", 1)[0] == last_ver.rsplit(":", 1)[0]
                        ):
                            cur_ver = last_ver
                        if cur_ver != last_ver:
                            data = parse_conversation_messages(cid, tail=tail_n)
                            new_ver = str(data.get("version") or cur_ver)
                            msgs = data.get("messages") or []
                            cur_sigs = [(str(m.get("id") or ""), _sse_msg_sig(m)) for m in msgs]

                            sent_patch = False
                            if last_sent_ver and last_sent_ver == last_ver and last_sent_sigs and cur_sigs:
                                # 同时支持普通追加（drop_prefix=0）与满 tail 滑动窗口左移（drop_prefix=1..8）
                                drop_prefix = 0
                                if last_sent_sigs[0] != cur_sigs[0]:
                                    first_sig = cur_sigs[0]
                                    max_shift = min(12, len(last_sent_sigs) - 1)
                                    for sh in range(1, max_shift + 1):
                                        if last_sent_sigs[sh] == first_sig:
                                            drop_prefix = sh
                                            break
                                common = 0
                                lim = min(len(last_sent_sigs) - drop_prefix, len(cur_sigs))
                                while common < lim and last_sent_sigs[drop_prefix + common] == cur_sigs[common]:
                                    common += 1
                                replace_tail = msgs[common:]
                                if common > 0 and (len(replace_tail) <= 4 or len(replace_tail) * 2 < len(msgs)):
                                    patch_payload = {
                                        "id": data.get("id"),
                                        "base_version": last_sent_ver,
                                        "version": new_ver,
                                        "drop_prefix": drop_prefix,
                                        "keep_prefix": common,
                                        "replace_tail": replace_tail,
                                        "title": data.get("title"),
                                        "run_state": data.get("run_state"),
                                        "current_model": data.get("current_model"),
                                        "current_model_label": data.get("current_model_label"),
                                        "active_steps": data.get("active_steps"),
                                        "live_focus": data.get("live_focus"),
                                        "waiting_hint": data.get("waiting_hint"),
                                        "total_messages": data.get("total_messages"),
                                        "has_more": data.get("has_more"),
                                        "remaining_count": data.get("remaining_count"),
                                        "tail": data.get("tail"),
                                        "context_usage": data.get("context_usage"),
                                    }
                                    body = json.dumps(patch_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                                    self.wfile.write(b"event: patch\ndata: " + body + b"\n\n")
                                    self.wfile.flush()
                                    sent_patch = True

                            if not sent_patch:
                                body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                                self.wfile.write(b"event: update\ndata: " + body + b"\n\n")
                                self.wfile.flush()

                            last_ver = new_ver
                            last_sent_ver = new_ver
                            last_sent_sigs = cur_sigs
                            cached_run_state = str(data.get("run_state") or cached_run_state)
                            cached_title = str(data.get("title") or cached_title)
                            last_state_check = now_mono
                            last_activity_mono = now_mono
                            last_ping = now_mono
                        elif (now_mono - last_ping) >= 15.0:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                            last_ping = now_mono

                        # Windows 原生文件监听启用时事件驱动秒醒（<10ms），空闲 0 轮询；否则回退自适应短睡
                        still_active = (cached_run_state == "RUN_STATE_RUNNING") or ((now_mono - last_activity_mono) < 12.0)
                        if _BRAIN_HUB.native_active:
                            wait_s = 1.5 if still_active else 5.0
                        else:
                            wait_s = 0.25 if still_active else 1.0
                        if _BRAIN_HUB.wait_for(cid, wait_s):
                            last_activity_mono = time.monotonic()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout, OSError):
                    pass
                finally:
                    with _SSE_LOCK:
                        _SSE_ACTIVE_COUNT = max(0, _SSE_ACTIVE_COUNT - 1)
                return

            if path == "/api/conversations/disk-usage":
                self._send_json(200, get_conversations_disk_usage())
                return

            m = re.fullmatch(r"/api/conversations/([^/]+)", path)
            if m:
                cid = m.group(1)
                if not UUID_RE.match(cid):
                    self._send_json(400, {"error": "非法会话 ID"})
                    return
                since_ver = (qs.get("version") or [""])[0]
                tail_n = self._parse_int_qs(qs, "tail", 240)
                tpath = resolve_transcript(cid)
                if since_ver:
                    ls_item = _get_cached_ls_item(cid, ttl=1.2)
                    run_state = _get_conv_run_state(cid, tpath, ls_item=ls_item, ttl=0.8)
                    ann = ls_item.get("annotations") or {}
                    st_ls = ls_item.get("state") or {}
                    with _LS_ITEM_LOCK:
                        fallback_t = _CONV_TITLE_CACHE.get(cid, "")
                    cur_title = (ann.get("title") or "").strip() or (st_ls.get("summary") or "").strip() or fallback_t
                    cur_ver = compute_conv_version(cid, tpath, run_state, cur_title)
                    if cur_ver == since_ver or (
                        not cur_title and cur_ver.rsplit(":", 1)[0] == since_ver.rsplit(":", 1)[0]
                    ):
                        self._send_json(200, {"unchanged": True, "version": since_ver})
                        return
                data = parse_conversation_messages(cid, tail=tail_n)
                self._send_json(200, data)
                return

            m_sub = re.fullmatch(r"/api/conversations/([^/]+)/subagents", path)
            if m_sub:
                cid = m_sub.group(1)
                if not UUID_RE.match(cid):
                    self._send_json(400, {"error": "非法会话 ID"})
                    return
                try:
                    self._send_json(200, {"subagents": list_conversation_subagents(cid)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            m_exp = re.fullmatch(r"/api/conversations/([^/]+)/export", path)
            if m_exp:
                cid = m_exp.group(1)
                try:
                    fn, md_text = export_conversation_markdown(cid)
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                    return
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                raw_md = md_text.encode("utf-8")
                quoted_fn = urllib.parse.quote(fn, safe="")
                self.send_response(200)
                self._add_common_security_headers()
                self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quoted_fn}")
                self.send_header("Content-Length", str(len(raw_md)))
                self.end_headers()
                try:
                    self.wfile.write(raw_md)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    self.close_connection = True
                return

            m_art = re.fullmatch(r"/api/conversations/([^/]+)/artifacts", path)
            if m_art:
                cid = m_art.group(1)
                if not UUID_RE.match(cid):
                    self._send_json(400, {"error": "非法会话 ID"})
                    return
                meta_only = (qs.get("meta_only") or ["0"])[0] in ("1", "true", "yes")
                cdir = BRAIN_DIR / cid
                artifacts: list[dict[str, Any]] = []
                if cdir.is_dir() and not cdir.is_symlink():
                    for p in sorted(cdir.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
                        if p.name.startswith(".") or p.is_symlink():
                            continue
                        try:
                            sz = p.stat().st_size
                            if meta_only:
                                artifacts.append({"name": p.name, "size": sz})
                            else:
                                with open(p, "rb") as fb:
                                    raw_b = fb.read(160 * 1024 + 1)
                                truncated = len(raw_b) > 160 * 1024
                                txt = raw_b[: 160 * 1024].decode("utf-8", errors="replace")
                                artifacts.append({"name": p.name, "size": sz, "truncated": truncated, "content": txt[:40000]})
                        except OSError:
                            continue
                self._send_json(200, {"artifacts": artifacts, "meta_only": meta_only})
                return

            m_draft_get = re.fullmatch(r"/api/drafts/uploads/([^/]+)", path)
            if m_draft_get:
                fname = urllib.parse.unquote(m_draft_get.group(1))
                if not fname or "/" in fname or "\\" in fname or ".." in fname or "\x00" in fname:
                    self._send_json(400, {"error": "非法文件路径"})
                    return
                try:
                    up_resolved = _resolve_draft_upload_dir()
                    target = (up_resolved / fname).resolve(strict=True)
                except (OSError, PermissionError):
                    self._send_json(404, {"error": "附件不存在"})
                    return
                if target.parent != up_resolved or not target.is_file() or _is_sensitive_file(target):
                    self._send_json(404, {"error": "附件不存在"})
                    return
                dl = (qs.get("download") or ["0"])[0] in ("1", "true")
                self._send_file_safe(target, force_download=dl, max_size=50 * 1024 * 1024 if dl else 25 * 1024 * 1024)
                return

            m_up_get = re.fullmatch(r"/api/conversations/([^/]+)/uploads/([^/]+)", path)
            if m_up_get:
                cid = m_up_get.group(1)
                fname = urllib.parse.unquote(m_up_get.group(2))
                if not UUID_RE.match(cid) or not fname or "/" in fname or "\\" in fname or ".." in fname or "\x00" in fname:
                    self._send_json(400, {"error": "非法文件路径"})
                    return
                brain_root = BRAIN_DIR.resolve()
                conv_dir = BRAIN_DIR / cid
                if not conv_dir.is_dir() or conv_dir.is_symlink():
                    self._send_json(404, {"error": "附件不存在"})
                    return
                up_dir = conv_dir / ".user_uploaded"
                if not up_dir.is_dir() or up_dir.is_symlink():
                    self._send_json(404, {"error": "附件不存在"})
                    return
                try:
                    up_resolved = up_dir.resolve(strict=True)
                    target = (up_resolved / fname).resolve(strict=True)
                except OSError:
                    self._send_json(404, {"error": "附件不存在"})
                    return
                if not up_resolved.is_relative_to(brain_root) or target.parent != up_resolved or not target.is_file():
                    self._send_json(404, {"error": "附件不存在"})
                    return
                dl = (qs.get("download") or ["0"])[0] in ("1", "true")
                self._send_file_safe(target, force_download=dl, max_size=50 * 1024 * 1024 if dl else 25 * 1024 * 1024)
                return

            if path == "/api/projects/candidates":
                self._send_json(200, list_project_folder_candidates(extra_shortcuts=extra_shortcuts))
                return

            if path == "/api/models":
                models_list, is_loading = get_available_models_with_meta()
                self._send_json(
                    200,
                    {"models": models_list, "loading": is_loading, "source": get_models_source()},
                )
                return

            if path == "/api/settings/question-bridge":
                self._send_json(200, get_question_bridge_state())
                return

            if path == "/api/slash-commands":
                req_proj = (qs.get("project_id") or [""])[0].strip()
                self._send_json(200, {"commands": list_slash_commands(project_id=req_proj)})
                return

            if path == "/api/plugins":
                force_p = (qs.get("force") or ["0"])[0] in ("1", "true", "yes")
                self._send_json(200, {"plugins": list_installed_plugins(force=force_p)})
                return

            if path == "/api/fs/search":
                q_kw = (qs.get("q") or [""])[0]
                req_proj = (qs.get("project_id") or [""])[0].strip()
                lim = self._parse_int_qs(qs, "limit", 20)
                try:
                    self._send_json(
                        200,
                        search_authorized_files(
                            q_kw,
                            project_id=req_proj,
                            extra_shortcuts=extra_shortcuts,
                            limit=lim,
                        ),
                    )
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/usage/summary":
                self._send_json(200, get_local_usage_summary())
                return

            if path == "/api/usage/official":
                want_refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
                self._send_json(200, get_official_usage_quota(refresh=want_refresh))
                return

            if path == "/api/mcp":
                self._send_json(200, {"servers": list_mcp_servers()})
                return

            if path == "/api/system/sidecars":
                self._send_json(200, list_system_sidecars_and_hooks())
                return

            if path == "/api/system/sidecars/logs":
                req_sid = (qs.get("id") or [""])[0].strip()
                req_lines = self._parse_int_qs(qs, "lines", 100)
                req_q = (qs.get("q") or [""])[0]
                try:
                    self._send_json(200, read_sidecar_logs(req_sid, max_lines=req_lines, query=req_q))
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/git/status":
                req_proj = (qs.get("project_id") or [""])[0].strip()
                hint_p = (qs.get("path") or [""])[0].strip()
                try:
                    self._send_json(
                        200,
                        get_project_git_status(project_id=req_proj, hint_path=hint_p, extra_shortcuts=extra_shortcuts),
                    )
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/git/diff":
                req_proj = (qs.get("project_id") or [""])[0].strip()
                hint_p = (qs.get("path") or [""])[0].strip()
                req_file = (qs.get("file") or [""])[0].strip()
                want_staged = (qs.get("staged") or ["0"])[0] in ("1", "true", "yes")
                try:
                    self._send_json(
                        200,
                        get_project_git_diff(
                            project_id=req_proj,
                            hint_path=hint_p,
                            file_path=req_file,
                            staged=want_staged,
                            extra_shortcuts=extra_shortcuts,
                        ),
                    )
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/push/config":
                pstatus = push_mgr.prefs_status() if push_mgr else {
                    "prefs": dict(PushManager.DEFAULT_PREFS),
                    "dnd_active": False,
                    "server_time": datetime.now().strftime("%H:%M"),
                }
                if not push_mgr or not push_mgr.supported:
                    self._send_json(
                        200,
                        {
                            "supported": False,
                            "vapid_public_key": "",
                            "subscribed_count": 0,
                            "engine": "unavailable",
                            **pstatus,
                        },
                    )
                else:
                    self._send_json(
                        200,
                        {
                            "supported": True,
                            "vapid_public_key": push_mgr.vapid_public_key,
                            "subscribed_count": push_mgr.count(),
                            "engine": push_mgr.engine_name,
                            **pstatus,
                        },
                    )
                return

            if path == "/api/push/prefs":
                pstatus = push_mgr.prefs_status() if push_mgr else {
                    "prefs": dict(PushManager.DEFAULT_PREFS),
                    "dnd_active": False,
                    "server_time": datetime.now().strftime("%H:%M"),
                }
                self._send_json(200, pstatus)
                return

            if path == "/api/fs/list":
                req_p = (qs.get("path") or [""])[0]
                sort_by = (qs.get("sort") or ["mtime"])[0]
                try:
                    self._send_json(200, list_local_filesystem(req_p, extra_shortcuts=extra_shortcuts, sort_by=sort_by))
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/fs/read":
                req_p = (qs.get("path") or [""])[0]
                s_ln = self._parse_int_qs(qs, "start", 0)
                e_ln = self._parse_int_qs(qs, "end", 0)
                offset = self._parse_int_qs(qs, "offset", 0)
                limit = self._parse_int_qs(qs, "limit", 0)
                try:
                    self._send_json(
                        200,
                        read_local_file(req_p, s_ln, e_ln, offset=offset, limit=limit, extra_shortcuts=extra_shortcuts),
                    )
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/fs/raw":
                req_p = (qs.get("path") or [""])[0]
                dl = (qs.get("download") or ["0"])[0] in ("1", "true")
                clean_p, _, _ = _parse_path_and_lines(req_p)
                try:
                    target = _resolve_authorized_path(clean_p, extra_shortcuts, must_be_file=True)
                except FileNotFoundError:
                    self._send_json(404, {"error": "文件不存在"})
                    return
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                    return
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_file_safe(target, force_download=dl, max_size=25 * 1024 * 1024)
                return

            self._send_json(404, {"error": "接口不存在"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/auth/login":
                ip = self._client_ip()
                if self._check_or_record_fail(ip, record=False):
                    self._send_json(429, {"error": "口令错误次数过多，请 5 分钟后再试"}, close_conn=True)
                    return
                try:
                    body = self._read_json_body(max_bytes=16 * 1024)
                except TypeError as exc:
                    self._send_json(415, {"error": str(exc)}, close_conn=True)
                    return
                except OverflowError:
                    self._send_json(413, {"error": "请求体过大"}, close_conn=True)
                    return
                except Exception:
                    self._send_json(400, {"error": "JSON 格式错误"}, close_conn=True)
                    return
                tok = str(body.get("token") or "").strip()
                if not _const_eq(tok, access_token):
                    self._check_or_record_fail(ip, record=True)
                    logger.warning("登录口令校验失败 ip=%s", ip)
                    self._send_json(401, {"error": "访问口令不正确"})
                    return
                self._clear_login_fail(ip)
                sid, csrf = sessions.create()
                self._send_json(
                    200,
                    {"ok": True, "csrf_token": csrf},
                    extra_headers={"Set-Cookie": self._cookie_header(sid, SessionStore.SESSION_TTL)},
                )
                return

            if path == "/api/pair/claim":
                ip = self._client_ip()
                if self._check_or_record_fail(ip, record=False):
                    self._send_json(429, {"error": "尝试次数过多，请 5 分钟后再试"}, close_conn=True)
                    return
                origin_hdr = self.headers.get("Origin", "").strip()
                if origin_hdr:
                    host_hdr = (self.headers.get("Host") or "").strip().lower()
                    orig_host = (urllib.parse.urlparse(origin_hdr).netloc or "").strip().lower()
                    if host_hdr and orig_host and orig_host != host_hdr:
                        self._send_json(403, {"error": "跨站配对请求被拒绝"}, close_conn=True)
                        return
                try:
                    body = self._read_json_body(max_bytes=8 * 1024)
                except Exception:
                    self._send_json(400, {"error": "请求格式错误"}, close_conn=True)
                    return
                pair_code = str(body.get("code") or "").strip()
                if not pairing_store.claim(pair_code):
                    self._check_or_record_fail(ip, record=True)
                    logger.warning("一次性扫码配对码无效或已过期 ip=%s", ip)
                    self._send_json(401, {"error": "二维码已失效或已被使用，请重新生成"})
                    return
                self._clear_login_fail(ip)
                sid, csrf = sessions.create()
                logger.info("扫码配对登录成功 ip=%s", ip)
                self._send_json(
                    200,
                    {"ok": True, "csrf_token": csrf},
                    extra_headers={"Set-Cookie": self._cookie_header(sid, SessionStore.SESSION_TTL)},
                )
                return

            authed, auth_method, sid, csrf_token = self._authenticate()
            if not authed:
                code = 429 if auth_method == "rate_limited" else 401
                msg = "口令错误次数过多，请 5 分钟后再试" if code == 429 else "未登录或口令已失效"
                self._send_json(code, {"error": msg}, close_conn=True)
                return

            # Cookie 写请求强制校验 Origin 与会话 CSRF token（覆盖退出登录与全部写接口）
            csrf_err = self._verify_csrf_and_origin(auth_method, csrf_token)
            if csrf_err:
                self._send_json(403, {"error": csrf_err}, close_conn=True)
                return

            if path == "/api/auth/logout":
                if sid:
                    sessions.revoke(sid)
                self._send_json(
                    200,
                    {"ok": True},
                    extra_headers={"Set-Cookie": self._cookie_header("", 0)},
                )
                return

            if path == "/api/pair/create":
                code, exp_ts = pairing_store.create()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "code": code,
                        "expires_in": PairingStore.PAIR_TTL,
                        "expires_at": exp_ts,
                    },
                )
                return

            if path == "/api/push/subscribe":
                if not push_mgr or not push_mgr.supported:
                    self._send_json(503, {"error": "当前服务端未启用 Web Push"})
                    return
                try:
                    body = self._read_json_body(max_bytes=16 * 1024)
                    sub_obj = body.get("subscription") if isinstance(body.get("subscription"), dict) else body
                    label = str(body.get("label") or self.headers.get("User-Agent") or "")[:80]
                    cnt = push_mgr.subscribe(sub_obj, label=label)
                    self._send_json(200, {"ok": True, "subscribed_count": cnt})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/push/unsubscribe":
                if not push_mgr:
                    self._send_json(200, {"ok": True, "subscribed_count": 0})
                    return
                try:
                    body = self._read_json_body(max_bytes=8 * 1024)
                except Exception:
                    body = {}
                ep = str(body.get("endpoint") or "").strip()
                cnt = push_mgr.unsubscribe(ep)
                self._send_json(200, {"ok": True, "subscribed_count": cnt})
                return

            if path == "/api/push/test":
                if not push_mgr or not push_mgr.supported:
                    self._send_json(503, {"error": "当前服务端未启用 Web Push"})
                    return
                try:
                    body = self._read_json_body(max_bytes=8 * 1024)
                except Exception:
                    body = {}
                target_ep = str(body.get("endpoint") or "").strip()
                res = push_mgr.send_notification(
                    "Antigravity 推送测试",
                    "后台通知通道已就绪：任务完成或等待你确认时将自动提醒。",
                    tag="agy-test",
                    target_endpoint=target_ep,
                )
                self._send_json(200 if res.get("ok") else 502, res)
                return

            if path == "/api/push/prefs":
                if not push_mgr:
                    self._send_json(503, {"error": "当前服务端未初始化推送管理器"})
                    return
                try:
                    body = self._read_json_body(max_bytes=8 * 1024)
                    updated = push_mgr.update_prefs(body)
                    self._send_json(200, {"ok": True, **updated})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            if path == "/api/system/sidecars/control":
                try:
                    body = self._read_json_body(max_bytes=8 * 1024)
                    req_sid = str(body.get("id") or "").strip()
                    req_act = str(body.get("action") or "").strip().lower()
                    res = control_system_sidecar(req_sid, req_act)
                    self._send_json(200, res)
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            # 大文件分片上传：单块写入（512KB/片，支持单片重试、突破 Cloudflare 100s 单请求超时）
            m_up_chunk = re.fullmatch(r"/api/conversations/([^/]+)/upload-chunk", path)
            if m_up_chunk:
                cid = m_up_chunk.group(1)
                uid = (qs.get("upload_id") or [""])[0].strip()
                offset = self._parse_int_qs(qs, "offset", -1)
                try:
                    try:
                        self.connection.settimeout(90.0)
                    except OSError:
                        pass
                    chunk_bytes = self._read_exact_body(4 * 1024 * 1024)
                except OverflowError:
                    self._send_json(413, {"error": "单个分片超过 4 MB 限制"}, close_conn=True)
                    return
                except (TimeoutError, socket.timeout):
                    self._send_json(408, {"error": "分片上传超时，请重试"}, close_conn=True)
                    return
                except (EOFError, OSError, ValueError) as exc:
                    self._send_json(400, {"error": f"分片数据不完整: {exc}"}, close_conn=True)
                    return
                finally:
                    try:
                        self.connection.settimeout(30.0)
                    except OSError:
                        pass
                try:
                    st_res = _CHUNKED_UPLOADS.write_chunk(cid, uid, offset, chunk_bytes)
                    self._send_json(200, {"ok": True, **st_res})
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            # 新建会话草稿态原生二进制直传（支持主画布首轮直接附带图片/文档）
            if path == "/api/drafts/upload-raw":
                fname = urllib.parse.unquote(
                    (qs.get("filename") or [self.headers.get("X-Filename") or "upload.bin"])[0]
                )
                up_enc = (self.headers.get("X-Upload-Encoding") or "").strip().lower()
                t0 = time.monotonic()
                try:
                    try:
                        self.connection.settimeout(120.0)
                    except OSError:
                        pass
                    wire_bytes = self._read_exact_body(MAX_UPLOAD_FILE_BYTES)
                except OverflowError:
                    self._send_json(413, {"error": f"单个文件不能超过 {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB"}, close_conn=True)
                    return
                except (TimeoutError, socket.timeout):
                    self._send_json(408, {"error": "上传超时，请检查网络后重试"}, close_conn=True)
                    return
                except (EOFError, OSError):
                    self._send_json(400, {"error": "上传中断，文件不完整"}, close_conn=True)
                    return
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)}, close_conn=True)
                    return
                finally:
                    try:
                        self.connection.settimeout(30.0)
                    except OSError:
                        pass
                if not wire_bytes:
                    self._send_json(400, {"error": "文件内容为空"})
                    return
                if up_enc == "gzip":
                    try:
                        raw_bytes = _gunzip_limited(wire_bytes, MAX_UPLOAD_FILE_BYTES)
                    except OverflowError as exc:
                        self._send_json(413, {"error": str(exc)}, close_conn=True)
                        return
                    except Exception:
                        self._send_json(400, {"error": "压缩文件解码失败，请重试"})
                        return
                elif up_enc:
                    self._send_json(415, {"error": f"不支持的上传压缩编码: {up_enc}"})
                    return
                else:
                    raw_bytes = wire_bytes
                try:
                    saved = save_draft_uploaded_bytes(fname, raw_bytes)
                    cost_ms = int((time.monotonic() - t0) * 1000)
                    logger.info(
                        "草稿上传附件 ok file=%s wire=%d saved=%d enc=%s ms=%d",
                        saved.get("name", ""),
                        len(wire_bytes),
                        len(raw_bytes),
                        up_enc or "raw",
                        cost_ms,
                    )
                    self._send_json(200, {"ok": True, "file": saved})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            # 原生二进制极速直传（支持 chunked 流式接收、X-Upload-Encoding: gzip 限额解压与 120s 大文件超时）
            m_up_raw = re.fullmatch(r"/api/conversations/([^/]+)/upload-raw", path)
            if m_up_raw:
                cid = m_up_raw.group(1)
                fname = urllib.parse.unquote(
                    (qs.get("filename") or [self.headers.get("X-Filename") or "upload.bin"])[0]
                )
                up_enc = (self.headers.get("X-Upload-Encoding") or "").strip().lower()
                t0 = time.monotonic()
                try:
                    try:
                        self.connection.settimeout(120.0)
                    except OSError:
                        pass
                    wire_bytes = self._read_exact_body(MAX_UPLOAD_FILE_BYTES)
                except OverflowError:
                    self._send_json(413, {"error": f"单个文件不能超过 {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB"}, close_conn=True)
                    return
                except (TimeoutError, socket.timeout):
                    logger.warning("上传附件超时 conv=%s file=%s", cid[:8], fname[:60])
                    self._send_json(408, {"error": "上传超时，请检查网络后重试"}, close_conn=True)
                    return
                except (EOFError, OSError):
                    self._send_json(400, {"error": "上传中断，文件不完整"}, close_conn=True)
                    return
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)}, close_conn=True)
                    return
                finally:
                    try:
                        self.connection.settimeout(30.0)
                    except OSError:
                        pass
                if not wire_bytes:
                    self._send_json(400, {"error": "文件内容为空"})
                    return
                if up_enc == "gzip":
                    try:
                        raw_bytes = _gunzip_limited(wire_bytes, MAX_UPLOAD_FILE_BYTES)
                    except OverflowError as exc:
                        self._send_json(413, {"error": str(exc)}, close_conn=True)
                        return
                    except Exception:
                        self._send_json(400, {"error": "压缩文件解码失败，请重试"})
                        return
                elif up_enc:
                    self._send_json(415, {"error": f"不支持的上传压缩编码: {up_enc}"})
                    return
                else:
                    raw_bytes = wire_bytes
                try:
                    saved = save_uploaded_bytes(cid, fname, raw_bytes)
                    cost_ms = int((time.monotonic() - t0) * 1000)
                    logger.info(
                        "上传附件 ok conv=%s file=%s wire=%d saved=%d enc=%s ms=%d",
                        cid[:8],
                        saved.get("name", ""),
                        len(wire_bytes),
                        len(raw_bytes),
                        up_enc or "raw",
                        cost_ms,
                    )
                    self._send_json(200, {"ok": True, "file": saved})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            try:
                body = self._read_json_body()
            except TypeError as exc:
                self._send_json(415, {"error": str(exc)}, close_conn=True)
                return
            except OverflowError:
                self._send_json(413, {"error": "请求体超过上限"}, close_conn=True)
                return
            except Exception:
                self._send_json(400, {"error": "请求体 JSON 错误"}, close_conn=True)
                return

            if path == "/api/fs/download-zip":
                raw_paths = body.get("paths")
                req_name = str(body.get("filename") or "modified-files.zip").strip()
                safe_stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", Path(req_name).stem).strip(" ._") or "modified-files"
                zip_fname = f"{safe_stem[:64]}.zip"
                try:
                    zip_bytes, inc_cnt, skipped = build_authorized_files_zip(
                        raw_paths if isinstance(raw_paths, list) else [],
                        extra_shortcuts=extra_shortcuts,
                    )
                except OverflowError as exc:
                    self._send_json(413, {"error": str(exc)})
                    return
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                    return
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                    return
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                    return

                quoted_fn = urllib.parse.quote(zip_fname)
                self.send_response(200)
                self._add_common_security_headers()
                self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quoted_fn}")
                self.send_header("Content-Length", str(len(zip_bytes)))
                self.send_header("X-Zip-File-Count", str(inc_cnt))
                self.send_header("X-Zip-Skipped-Count", str(len(skipped)))
                self.end_headers()
                try:
                    self.wfile.write(zip_bytes)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    self.close_connection = True
                return

            if path == "/api/projects":
                try:
                    proj = create_project(
                        name=str(body.get("name") or ""),
                        folder_mode=str(body.get("folder_mode") or "scratch"),
                        folder_name=str(body.get("folder_name") or ""),
                        folder_path=str(body.get("folder_path") or ""),
                        init_git=bool(body.get("init_git", True)),
                        extra_shortcuts=extra_shortcuts,
                        logger=logger,
                    )
                    self._send_json(200, {"ok": True, "project": proj, "projects": load_projects()})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except (ValueError, FileNotFoundError) as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    logger.warning("创建项目失败: %s", exc)
                    self._send_json(500, {"error": "创建项目失败，请稍后重试"})
                return

            m_proj_upd = re.fullmatch(r"/api/projects/([^/]+)/update", path)
            if m_proj_upd:
                pid = urllib.parse.unquote(m_proj_upd.group(1))
                try:
                    updated = update_project(
                        pid,
                        name=body["name"] if "name" in body else None,
                        folder_path=body["folder_path"] if "folder_path" in body else None,
                        extra_shortcuts=extra_shortcuts,
                        logger=logger,
                    )
                    self._send_json(200, {"ok": True, "project": updated, "projects": load_projects()})
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    logger.warning("更新项目失败: %s", exc)
                    self._send_json(500, {"error": "更新项目失败"})
                return

            m_proj_del = re.fullmatch(r"/api/projects/([^/]+)/delete", path)
            if m_proj_del:
                pid = urllib.parse.unquote(m_proj_del.group(1))
                try:
                    res_del = delete_project(pid, logger=logger)
                    self._send_json(200, {**res_del, "projects": load_projects()})
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    logger.warning("删除项目分组失败: %s", exc)
                    self._send_json(500, {"error": "删除项目分组失败"})
                return

            if path == "/api/plugins/toggle":
                try:
                    out = toggle_installed_plugin(
                        str(body.get("id") or ""),
                        bool(body.get("enabled", True)),
                        logger=logger,
                    )
                    self._send_json(200, {"ok": True, **out})
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    logger.warning("切换插件失败: %s", exc)
                    self._send_json(500, {"error": "切换插件状态失败"})
                return

            if path == "/api/mcp/toggle":
                try:
                    out = toggle_mcp_server(
                        str(body.get("name") or ""),
                        bool(body.get("enabled", True)),
                        logger=logger,
                    )
                    self._send_json(200, {"ok": True, **out})
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    logger.warning("切换 MCP 失败: %s", exc)
                    self._send_json(500, {"error": "切换 MCP 状态失败"})
                return

            if path == "/api/settings/permissions":
                try:
                    meta = set_permission_settings(
                        preset=body["preset"] if "preset" in body else None,
                        terminal_sandbox=body["terminal_sandbox"] if "terminal_sandbox" in body else None,
                        logger=logger,
                    )
                    self._send_json(200, {"ok": True, **meta})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    logger.warning("更新权限设置失败: %s", exc)
                    self._send_json(500, {"error": "更新权限设置失败"})
                return

            if path == "/api/git/revert":
                try:
                    out = revert_project_git_file(
                        str(body.get("project_id") or ""),
                        str(body.get("file") or ""),
                        hint_path=str(body.get("path") or ""),
                        extra_shortcuts=extra_shortcuts,
                        logger=logger,
                    )
                    self._send_json(200, out)
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            if path == "/api/settings/question-bridge":
                mode = str(body.get("mode") or "").strip().lower()
                try:
                    st = set_question_bridge_mode(mode, logger=logger)
                    self._send_json(200, {"ok": True, **st})
                except (ValueError, FileNotFoundError) as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    logger.warning("更新 Web 提问桥接失败: %s", exc)
                    self._send_json(500, {"error": "更新提问桥接设置失败，请稍后重试"})
                return

            if path == "/api/conversations":
                prompt = str(body.get("prompt") or "").strip()
                model = str(body.get("model") or "default").strip()
                title = str(body.get("title") or "").strip()
                project_id = str(body.get("project_id") or "").strip()
                if not prompt:
                    self._send_json(400, {"error": "请输入首条消息内容"})
                    return
                try:
                    expanded_prompt = expand_slash_command(prompt, project_id=project_id)
                    cid = create_new_conv(expanded_prompt, model, title, logger, project_id=project_id)
                    if cid:
                        mark_web_active_conv(cid, created=True)
                    if push_mgr:
                        push_mgr.notify_activity()
                    self._send_json(200, {"ok": True, "conversation_id": cid})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    logger.warning("创建会话失败: %s", exc)
                    self._send_json(500, {"error": "创建桌面端会话失败，请稍后重试"})
                return

            m_upd = re.fullmatch(r"/api/conversations/([^/]+)/update", path)
            if m_upd:
                cid = m_upd.group(1)
                if not UUID_RE.match(cid):
                    self._send_json(400, {"error": "非法会话 ID"})
                    return
                ann_patch: dict[str, Any] = {}
                for k in ("pinned", "archived", "starred"):
                    if k in body:
                        ann_patch[k] = bool(body[k])
                if "title" in body and isinstance(body["title"], str):
                    clean_title = re.sub(r"[\r\n\t]+", " ", body["title"]).strip()
                    if len(clean_title) > 160:
                        self._send_json(400, {"error": "会话标题不能超过 160 个字符"})
                        return
                    if not clean_title and not ann_patch:
                        self._send_json(400, {"error": "会话标题不能为空"})
                        return
                    ann_patch["title"] = clean_title
                if "tags" in body and isinstance(body["tags"], list):
                    cleaned_tags: list[str] = []
                    seen_tg: set[str] = set()
                    for raw_t in body["tags"][:12]:
                        t_s = re.sub(r"[\r\n\t]+", " ", str(raw_t or "")).strip()[:32]
                        if t_s and t_s.lower() not in seen_tg:
                            seen_tg.add(t_s.lower())
                            cleaned_tags.append(t_s)
                    ann_patch["tags"] = cleaned_tags
                if not ann_patch:
                    self._send_json(400, {"error": "没有需要更新的字段"})
                    return
                res = call_ls_service(
                    "UpdateConversation",
                    {"conversationId": cid, "annotations": ann_patch},
                    timeout=8,
                )
                if res is None:
                    self._send_json(502, {"error": "桌面端 ConversationService 不可用"})
                    return
                # 同步刷新进程内标题与 LS 元数据/磁盘快照缓存，避免 SSE / 顶栏回弹旧标题或旧分组
                conv_obj = res.get("conversation") if isinstance(res, dict) and isinstance(res.get("conversation"), dict) else res
                if isinstance(conv_obj, dict) and conv_obj.get("id"):
                    _upsert_ls_cached_item(conv_obj, persist=True)
                else:
                    with _LS_ITEM_LOCK:
                        _LS_ITEM_CACHE.pop(cid, None)
                        if cid in _LS_LAST_GOOD_MAP:
                            patched = dict(_LS_LAST_GOOD_MAP[cid])
                            patched_ann = dict(patched.get("annotations") or {})
                            for k, v in ann_patch.items():
                                patched_ann[k] = v
                            patched["annotations"] = patched_ann
                            _LS_LAST_GOOD_MAP[cid] = patched
                    _save_ls_meta_disk_cache(force=True)
                if "title" in ann_patch:
                    with _LS_ITEM_LOCK:
                        if ann_patch["title"]:
                            _CONV_TITLE_CACHE[cid] = ann_patch["title"]
                        else:
                            _CONV_TITLE_CACHE.pop(cid, None)
                with _META_CACHE_LOCK:
                    _META_CACHE.pop(cid, None)
                _BRAIN_HUB.notify(cid)
                self._send_json(200, {"ok": True, "conversation": res, "title": ann_patch.get("title")})
                return

            m_del = re.fullmatch(r"/api/conversations/([^/]+)/delete", path)
            if m_del:
                cid = m_del.group(1)
                if not UUID_RE.match(cid):
                    self._send_json(400, {"error": "非法会话 ID"})
                    return
                res, code, err_msg = call_ls_service_detailed(
                    "DeleteConversation",
                    {"conversationId": cid},
                    timeout=10.0,
                )
                if res is None:
                    self._send_json(502 if code == 0 else code, {"error": err_msg or "桌面端 DeleteConversation 调用失败"})
                    return
                with _LS_ITEM_LOCK:
                    _LS_ITEM_CACHE.pop(cid, None)
                    _LS_LAST_GOOD_MAP.pop(cid, None)
                    _CONV_TITLE_CACHE.pop(cid, None)
                with _META_CACHE_LOCK:
                    _META_CACHE.pop(cid, None)
                with _DISK_USAGE_LOCK:
                    global _DISK_USAGE_CACHE
                    _DISK_USAGE_CACHE = (0.0, None)
                _save_ls_meta_disk_cache(force=True)
                logger.warning("已永久删除会话 cid=%s", cid[:8])
                self._send_json(200, {"ok": True, "conversation_id": cid})
                return

            m_cmp = re.fullmatch(r"/api/conversations/([^/]+)/compact", path)
            if m_cmp:
                cid = m_cmp.group(1)
                undo_flag = bool(body.get("undo", False))
                try:
                    out = compact_conversation_by_id(cid, undo=undo_flag, logger=logger)
                    self._send_json(200, out)
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            m_send = re.fullmatch(r"/api/conversations/([^/]+)/messages", path)
            if m_send:
                cid = m_send.group(1)
                prompt = str(body.get("prompt") or "").strip()
                if not prompt:
                    self._send_json(400, {"error": "消息不能为空"})
                    return
                try:
                    ls_item = _get_cached_ls_item(cid, ttl=5.0)
                    conv_proj = str((ls_item.get("metadata") or {}).get("projectId") or "").strip()
                    expanded_prompt = expand_slash_command(prompt, project_id=conv_proj)
                    mark_web_active_conv(cid)
                    send_message_to_conv(cid, expanded_prompt, logger)
                    _BRAIN_HUB.notify(cid)
                    if push_mgr:
                        push_mgr.notify_activity()
                    self._send_json(200, {"ok": True})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    logger.warning("发送消息失败 conv=%s: %s", cid[:8], exc)
                    self._send_json(500, {"error": "发送消息到桌面端失败，请稍后重试"})
                return

            m_up_init = re.fullmatch(r"/api/conversations/([^/]+)/upload-init", path)
            if m_up_init:
                cid = m_up_init.group(1)
                fname = str(body.get("filename") or "upload.bin")
                total_size = int(body.get("size") or 0)
                up_enc = str(body.get("encoding") or "")
                try:
                    res_init = _CHUNKED_UPLOADS.init_upload(cid, fname, total_size, encoding=up_enc)
                    self._send_json(200, {"ok": True, **res_init})
                except OverflowError as exc:
                    self._send_json(413, {"error": str(exc)})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            m_up_fin = re.fullmatch(r"/api/conversations/([^/]+)/upload-finish", path)
            if m_up_fin:
                cid = m_up_fin.group(1)
                uid = str(body.get("upload_id") or "").strip()
                try:
                    saved, wire_sz, cost_ms = _CHUNKED_UPLOADS.finish_upload(cid, uid)
                    logger.info(
                        "分片上传附件 ok conv=%s file=%s wire=%d saved=%d ms=%d",
                        cid[:8],
                        saved.get("name", ""),
                        wire_sz,
                        saved.get("size", 0),
                        cost_ms,
                    )
                    self._send_json(200, {"ok": True, "file": saved})
                except OverflowError as exc:
                    self._send_json(413, {"error": str(exc)})
                except FileNotFoundError as exc:
                    self._send_json(404, {"error": str(exc)})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            m_up_abort = re.fullmatch(r"/api/conversations/([^/]+)/upload-abort", path)
            if m_up_abort:
                cid = m_up_abort.group(1)
                uid = str(body.get("upload_id") or "").strip()
                if uid:
                    _CHUNKED_UPLOADS.abort_upload(cid, uid)
                self._send_json(200, {"ok": True})
                return

            m_up = re.fullmatch(r"/api/conversations/([^/]+)/upload", path)
            if m_up:
                cid = m_up.group(1)
                fname = str(body.get("filename") or "file.bin")
                data_b64 = str(body.get("data_base64") or "")
                if not data_b64:
                    self._send_json(400, {"error": "文件内容为空"})
                    return
                try:
                    saved = save_uploaded_file(cid, fname, data_b64)
                    self._send_json(200, {"ok": True, "file": saved})
                except PermissionError as exc:
                    self._send_json(403, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            self._send_json(404, {"error": "接口不存在"})

    return Handler


TRY_CF_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


def _find_cloudflared() -> Optional[str]:
    for cand in (BASE_DIR / "bin" / "cloudflared.exe", BASE_DIR / "bin" / "cloudflared"):
        if cand.is_file():
            return str(cand)
    return shutil.which("cloudflared")


def _win_kernel32() -> Any:
    """返回独立的 kernel32 WinDLL 实例（启用 use_last_error），避免修改全局 windll 签名。"""
    return ctypes.WinDLL("kernel32", use_last_error=True)


def _is_pid_alive(pid: int) -> Optional[bool]:
    """检测指定 PID 是否仍在运行；权限不足无法探测时保守返回 True，避免误判。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        from ctypes import wintypes

        SYNCHRONIZE = 0x00100000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        k32 = _win_kernel32()
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        handle = k32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            return True if err == ERROR_ACCESS_DENIED else False
        try:
            code = wintypes.DWORD(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return int(code.value) == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def _get_process_identity(pid: int) -> tuple[str, Optional[float]]:
    """无子进程开销地读取目标 PID 的可执行文件名（小写）与内核创建时间戳（Unix 秒）。"""
    if pid <= 0:
        return "", None
    if os.name == "nt":
        from ctypes import wintypes

        class _FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        k32 = _win_kernel32()
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
        ]
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return "", None
        try:
            exe_name = ""
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(size.value)
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                exe_name = os.path.basename(buf.value).lower()
            ctime: Optional[float] = None
            ft_create, ft_exit, ft_kernel, ft_user = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
            if k32.GetProcessTimes(
                handle,
                ctypes.byref(ft_create),
                ctypes.byref(ft_exit),
                ctypes.byref(ft_kernel),
                ctypes.byref(ft_user),
            ):
                ticks = (int(ft_create.dwHighDateTime) << 32) | int(ft_create.dwLowDateTime)
                if ticks > 0:
                    ctime = ticks / 10_000_000.0 - 11644473600.0
            return exe_name, ctime
        finally:
            k32.CloseHandle(handle)

    # Linux /proc 轻量校验（macOS 无 /proc 时保守返回空，避免盲杀复用的 PID）
    proc_exe = Path(f"/proc/{int(pid)}/exe")
    proc_cmd = Path(f"/proc/{int(pid)}/cmdline")
    exe_name = ""
    ctime_val: Optional[float] = None
    try:
        if proc_exe.exists():
            exe_name = os.path.basename(os.readlink(proc_exe)).lower()
        elif proc_cmd.is_file():
            raw = proc_cmd.read_bytes().split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
            exe_name = os.path.basename(raw).lower()
        st = Path(f"/proc/{int(pid)}").stat()
        ctime_val = float(st.st_mtime)
    except OSError:
        return "", None
    return exe_name, ctime_val


def _matches_process_identity(
    pid: int,
    expected_prefix: str,
    expected_ctime: Optional[float],
    tolerance_sec: float = 2.0,
) -> bool:
    """校验 PID 的可执行文件名前缀与创建时间，严格防止 PID 复用导致误杀无关进程。"""
    exe_name, actual_ctime = _get_process_identity(pid)
    if not exe_name or not exe_name.startswith(expected_prefix.lower()):
        return False
    if expected_ctime is None or actual_ctime is None:
        return False
    return abs(actual_ctime - expected_ctime) <= tolerance_sec


def _terminate_pid(pid: int, wait_sec: float = 2.5) -> bool:
    """终止已确认身份的残留进程并等待其退出。"""
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        from ctypes import wintypes

        PROCESS_TERMINATE = 0x0001
        SYNCHRONIZE = 0x00100000
        WAIT_OBJECT_0 = 0
        k32 = _win_kernel32()
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateProcess.restype = wintypes.BOOL
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        handle = k32.OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, False, int(pid))
        if not handle:
            return _is_pid_alive(pid) is False
        try:
            k32.TerminateProcess(handle, 1)
            rc = k32.WaitForSingleObject(handle, max(100, int(wait_sec * 1000)))
            return int(rc) == WAIT_OBJECT_0
        finally:
            k32.CloseHandle(handle)

    try:
        os.kill(int(pid), signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        if _is_pid_alive(pid) is False:
            return True
        time.sleep(0.1)
    try:
        os.kill(int(pid), getattr(signal, "SIGKILL", signal.SIGTERM))
    except ProcessLookupError:
        return True
    except OSError:
        return False
    time.sleep(0.2)
    return _is_pid_alive(pid) is False


class _WinChildJobObject:
    """Windows 匿名 Job Object（KILL_ON_JOB_CLOSE）：主进程即使被强杀，内核也会立刻回收 cloudflared 子进程。"""

    def __init__(self, logger: Optional[logging.Logger] = None) -> None:
        self._logger = logger
        self._lock = threading.Lock()
        self._handle: int = 0
        if os.name != "nt":
            return
        try:
            from ctypes import wintypes

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            JOB_OBJECT_EXTENDED_LIMIT_INFO = 9
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

            k32 = _win_kernel32()
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            k32.SetInformationJobObject.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL

            job = k32.CreateJobObjectW(None, None)
            if not job:
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                job,
                JOB_OBJECT_EXTENDED_LIMIT_INFO,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                err = ctypes.get_last_error()
                k32.CloseHandle(job)
                if self._logger:
                    self._logger.debug("初始化 Windows Job Object 失败 (err=%s)，回退常规子进程回收", err)
                return
            self._handle = int(job)
        except Exception as exc:
            if self._logger:
                self._logger.debug("创建 Windows Job Object 异常: %s", exc)

    @property
    def active(self) -> bool:
        return self._handle != 0

    def assign_popen(self, proc: subprocess.Popen[Any]) -> bool:
        if os.name != "nt":
            return False
        with self._lock:
            job = self._handle
        raw_handle = getattr(proc, "_handle", None)
        if not job or not raw_handle:
            return False
        try:
            from ctypes import wintypes

            k32 = _win_kernel32()
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.AssignProcessToJobObject.restype = wintypes.BOOL
            ok = bool(k32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(int(raw_handle))))
            if not ok and self._logger:
                self._logger.debug(
                    "绑定子进程 pid=%s 到 Job Object 失败 (err=%s)",
                    proc.pid,
                    ctypes.get_last_error(),
                )
            return ok
        except Exception as exc:
            if self._logger:
                self._logger.debug("绑定子进程到 Job Object 异常: %s", exc)
            return False

    def close(self) -> None:
        if os.name != "nt":
            return
        with self._lock:
            job = self._handle
            self._handle = 0
        if not job:
            return
        try:
            from ctypes import wintypes

            k32 = _win_kernel32()
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            k32.CloseHandle(wintypes.HANDLE(job))
        except Exception:
            pass


class _ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """Windows 下禁用 SO_REUSEADDR 并启用 SO_EXCLUSIVEADDRUSE，防止新旧实例并列双绑同一端口造成流量劫持。"""

    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt":
            excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if excl is not None:
                self.socket.setsockopt(socket.SOL_SOCKET, excl, 1)
        super().server_bind()


class _PidLockFile:
    """记录当前 Sidecar 与托管隧道的 PID / 创建时间，启动时仅回收经身份核验的孤儿残留实例。"""

    def __init__(self, path: Path, logger: Optional[logging.Logger] = None) -> None:
        self._path = path
        self._logger = logger
        self._lock = threading.Lock()
        self._pid = os.getpid()
        self._ppid = os.getppid()
        _, self._ctime = _get_process_identity(self._pid)
        self._port: int = 0
        self._tunnel_pid: Optional[int] = None
        self._tunnel_ctime: Optional[float] = None

    def _read_record(self) -> Optional[dict[str, Any]]:
        try:
            if not self._path.is_file():
                return None
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError, ValueError):
            return None

    def _write_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": self._pid,
            "ppid": self._ppid,
            "port": self._port,
            "ctime": self._ctime,
            "script": str(Path(__file__).resolve()),
            "tunnel_pid": self._tunnel_pid,
            "tunnel_ctime": self._tunnel_ctime,
            "updated_at": round(time.time(), 3),
        }
        tmp = self._path.with_name(f"{self._path.name}.tmp.{self._pid}")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def write(self, port: int) -> None:
        with self._lock:
            self._port = int(port)
            self._write_locked()

    def set_tunnel_pid(self, tunnel_pid: Optional[int]) -> None:
        tpid = int(tunnel_pid) if tunnel_pid and int(tunnel_pid) > 0 else None
        tctime = _get_process_identity(tpid)[1] if tpid is not None else None
        with self._lock:
            self._tunnel_pid = tpid
            self._tunnel_ctime = tctime
            if self._port > 0:
                self._write_locked()

    def remove_if_owned(self) -> None:
        with self._lock:
            rec = self._read_record()
            if rec is None or rec.get("pid") != self._pid:
                return
            try:
                if self._path.exists():
                    self._path.unlink()
            except OSError:
                pass

    def reclaim_stale(self, port: int, *, allow_same_parent: bool = False) -> bool:
        """检查并回收旧孤儿 server.py 及其托管 cloudflared 进程；PID 复用或父进程存活的无关实例一律不动。"""
        rec = self._read_record()
        if not rec:
            return False
        try:
            old_pid = int(rec.get("pid") or 0)
            old_ppid = int(rec.get("ppid") or 0)
            old_port = int(rec.get("port") or 0)
            old_ctime = float(rec["ctime"]) if rec.get("ctime") is not None else None
            old_tpid = int(rec.get("tunnel_pid") or 0)
            old_tctime = float(rec["tunnel_ctime"]) if rec.get("tunnel_ctime") is not None else None
        except (TypeError, ValueError):
            return False

        if old_pid <= 0 or old_pid == self._pid or old_port != int(port):
            return False

        server_alive = _is_pid_alive(old_pid)
        parent_dead = old_ppid > 1 and _is_pid_alive(old_ppid) is False
        same_parent = allow_same_parent and old_ppid > 1 and old_ppid == self._ppid

        reclaimed = False
        # 若旧 server.py 已亡但 cloudflared 意外残留，先清理经身份核验的残留隧道
        if server_alive is False:
            if old_tpid > 0 and _is_pid_alive(old_tpid) is True:
                if _matches_process_identity(old_tpid, "cloudflared", old_tctime):
                    if self._logger:
                        self._logger.warning("检测到已退出旧实例 (pid=%d) 残留的 cloudflared (pid=%d)，正在回收...", old_pid, old_tpid)
                    _terminate_pid(old_tpid, wait_sec=2.0)
                    reclaimed = True
            return reclaimed

        if not (parent_dead or same_parent):
            return False

        if not _matches_process_identity(old_pid, "python", old_ctime):
            if self._logger:
                self._logger.info("跳过 PID 文件中的 pid=%d（进程身份已变更，疑为系统复用 PID）", old_pid)
            return False

        reason = "父进程已退出" if parent_dead else "同父进程重启接管"
        if old_tpid > 0 and _is_pid_alive(old_tpid) is True:
            if _matches_process_identity(old_tpid, "cloudflared", old_tctime):
                if self._logger:
                    self._logger.warning("正在回收旧实例残留 cloudflared (pid=%d, 原因=%s)...", old_tpid, reason)
                _terminate_pid(old_tpid, wait_sec=2.0)

        if self._logger:
            self._logger.warning("正在回收占用端口 %d 的旧 Antigravity Web 实例 (pid=%d, ppid=%d, 原因=%s)...", port, old_pid, old_ppid, reason)
        if _terminate_pid(old_pid, wait_sec=2.5):
            reclaimed = True
        return reclaimed


class ParentProcessWatchdog:
    """父进程存活守护：Windows 走内核 WaitForSingleObject（零轮询 CPU），POSIX 走轻间隔 getppid 检测。"""

    def __init__(
        self,
        ppid: int,
        on_parent_exit: Any,
        logger: Optional[logging.Logger] = None,
        poll_interval: float = 2.0,
    ) -> None:
        self._ppid = int(ppid)
        self._on_parent_exit = on_parent_exit
        self._logger = logger
        self._poll_interval = max(0.05, float(poll_interval))
        self._stop_event = threading.Event()
        self._fired = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _trigger(self) -> None:
        if self._stop_event.is_set() or self._fired.is_set():
            return
        self._fired.set()
        if self._logger:
            self._logger.warning("检测到父进程 (pid=%d) 已退出，正在自动关闭 Antigravity Web 与托管隧道...", self._ppid)
        try:
            self._on_parent_exit()
        except Exception as exc:
            if self._logger:
                self._logger.debug("父进程退出回调异常: %s", exc)

    def start(self) -> bool:
        if self._ppid <= 1:
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop_event.clear()

        def _watch_win() -> None:
            from ctypes import wintypes

            SYNCHRONIZE = 0x00100000
            WAIT_OBJECT_0 = 0
            WAIT_TIMEOUT = 0x00000102
            ERROR_INVALID_PARAMETER = 87

            k32 = _win_kernel32()
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k32.WaitForSingleObject.restype = wintypes.DWORD
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL

            handle = k32.OpenProcess(SYNCHRONIZE, False, self._ppid)
            if not handle:
                err = ctypes.get_last_error()
                if err == ERROR_INVALID_PARAMETER:
                    self._trigger()
                elif self._logger:
                    self._logger.debug("无法监听父进程 pid=%d (err=%s)，跳过父进程守护", self._ppid, err)
                return
            try:
                wait_ms = max(100, min(1000, int(self._poll_interval * 1000)))
                while not self._stop_event.is_set():
                    rc = int(k32.WaitForSingleObject(handle, wait_ms))
                    if rc == WAIT_OBJECT_0:
                        self._trigger()
                        return
                    if rc != WAIT_TIMEOUT:
                        return
            finally:
                k32.CloseHandle(handle)

        def _watch_posix() -> None:
            while not self._stop_event.wait(self._poll_interval):
                cur = os.getppid()
                if cur != self._ppid or cur <= 1 or _is_pid_alive(self._ppid) is False:
                    self._trigger()
                    return

        target = _watch_win if os.name == "nt" else _watch_posix
        self._thread = threading.Thread(target=target, name="parent-watchdog", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()


def _is_sidecar_managed_env() -> bool:
    return bool(
        os.environ.get("ANTIGRAVITY_LS_ADDRESS")
        or os.environ.get("ANTIGRAVITY_AGENTAPI_EXE")
        or os.environ.get("ANTIGRAVITY_SIDECAR_NAME")
    )


def _is_addr_in_use_error(exc: OSError) -> bool:
    winerr = getattr(exc, "winerror", None)
    if winerr in (10048, 10013):  # WSAEADDRINUSE / WSAEACCES (SO_EXCLUSIVEADDRUSE conflict)
        return True
    return exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", 10048))


def _bind_http_server(
    host: str,
    port: int,
    handler_cls: type[BaseHTTPRequestHandler],
    pid_lock: _PidLockFile,
    logger: logging.Logger,
    *,
    is_managed: bool = False,
) -> _ExclusiveThreadingHTTPServer:
    """绑定独占 HTTP 监听端口；若发现父进程已亡或重启交接中的旧实例，先安全回收再重试。"""
    if pid_lock.reclaim_stale(port, allow_same_parent=False):
        time.sleep(0.25)

    same_parent_tried = False
    last_exc: Optional[OSError] = None
    for attempt in range(5):
        try:
            server = _ExclusiveThreadingHTTPServer((host, port), handler_cls)
            server.daemon_threads = True
            return server
        except OSError as exc:
            if not _is_addr_in_use_error(exc):
                raise
            last_exc = exc
            if attempt < 3:
                time.sleep(0.4)
                continue
            if is_managed and not same_parent_tried:
                same_parent_tried = True
                if pid_lock.reclaim_stale(port, allow_same_parent=True):
                    time.sleep(0.3)
                    continue
            break

    logger.error(
        "端口 %s:%s 已被占用，无法启动 Antigravity Web（已启用独占绑定以防止双进程流量劫持）: %s",
        host,
        port,
        last_exc,
    )
    assert last_exc is not None
    raise last_exc


class CloudflaredManager:
    """显式托管 cloudflared 子进程生命周期：支持环境变量传 token、Windows Job Object 强绑定与退出优雅回收。"""

    def __init__(
        self,
        cfg: dict[str, str],
        port: int,
        logger: logging.Logger,
        on_pid_change: Optional[Any] = None,
    ) -> None:
        self._cfg = cfg
        self._port = port
        self._logger = logger
        self._on_pid_change = on_pid_change
        self._stop_event = threading.Event()
        self._proc_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._thread: Optional[threading.Thread] = None
        self._job: Optional[_WinChildJobObject] = None
        self._url_file = DATA_DIR / "tunnel_url.txt"

    def _notify_pid(self, pid: Optional[int]) -> None:
        if self._on_pid_change is not None:
            try:
                self._on_pid_change(pid)
            except Exception:
                pass

    def _terminate_proc(self, proc: Optional[subprocess.Popen[str]]) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
        except OSError:
            pass

    def stop(self) -> None:
        self._stop_event.set()
        with self._proc_lock:
            proc = self._proc
            self._proc = None
            job = self._job
            self._job = None
        self._terminate_proc(proc)
        if job is not None:
            job.close()
        self._notify_pid(None)
        try:
            if self._url_file.exists():
                self._url_file.unlink()
        except OSError:
            pass

    def start(self) -> None:
        if self._cfg.get("WEB_ENABLE_TUNNEL", "false").lower() not in ("1", "true", "yes"):
            return
        cf_bin = _find_cloudflared()
        if not cf_bin:
            self._logger.warning("未找到 cloudflared 可执行文件，跳过公网隧道启动")
            return

        if os.name == "nt":
            with self._proc_lock:
                if self._job is None:
                    self._job = _WinChildJobObject(self._logger)

        named_token = self._cfg.get("CLOUDFLARE_TUNNEL_TOKEN", "").strip()

        def _runner() -> None:
            while not self._stop_event.is_set():
                # 最小化子进程环境：剥离 Antigravity LS 凭据，通过环境变量安全传入隧道令牌并收紧 Go 运行时内存上限
                child_env = {
                    k: v
                    for k, v in os.environ.items()
                    if not k.startswith("ANTIGRAVITY_") and not k.startswith("WEB_ACCESS_")
                }
                gomem = (self._cfg.get("CLOUDFLARE_GOMEMLIMIT") or os.environ.get("GOMEMLIMIT") or "48MiB").strip()
                gogc = (self._cfg.get("CLOUDFLARE_GOGC") or os.environ.get("GOGC") or "50").strip()
                if gomem:
                    child_env["GOMEMLIMIT"] = gomem
                if gogc:
                    child_env["GOGC"] = gogc
                if named_token:
                    cmd = [cf_bin, "tunnel", "--no-autoupdate", "run"]
                    child_env["TUNNEL_TOKEN"] = named_token
                else:
                    cmd = [cf_bin, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self._port}"]

                self._logger.info("正在启动 cloudflared 隧道 (%s)...", "Named Tunnel" if named_token else "Quick Tunnel")
                proc: Optional[subprocess.Popen[str]] = None
                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=child_env,
                    )
                    if self._stop_event.is_set():
                        continue
                    with self._proc_lock:
                        self._proc = proc
                        job = self._job
                    if job is not None:
                        job.assign_popen(proc)
                    self._notify_pid(proc.pid)
                    announced = False
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        if self._stop_event.is_set():
                            break
                        s = line.strip()
                        if not s:
                            continue
                        m = TRY_CF_URL_RE.search(s)
                        if m and not announced:
                            pub_url = m.group(0)
                            announced = True
                            DATA_DIR.mkdir(parents=True, exist_ok=True)
                            self._url_file.write_text(pub_url + "\n", encoding="utf-8")
                            self._logger.info("Cloudflare Quick Tunnel 已就绪: %s", pub_url)
                        elif "Registered tunnel connection" in s:
                            self._logger.info("cloudflared: %s", s)
                    rc = proc.wait(timeout=3.0) if proc.poll() is None else proc.returncode
                    if not self._stop_event.is_set():
                        self._logger.warning("cloudflared 退出 (rc=%s)，5 秒后自动重连...", rc)
                except Exception as exc:
                    if not self._stop_event.is_set():
                        self._logger.warning("cloudflared 异常: %s，5 秒后重试...", exc)
                finally:
                    self._terminate_proc(proc)
                    cleared = False
                    with self._proc_lock:
                        if self._proc is proc:
                            self._proc = None
                            cleared = True
                    if cleared:
                        self._notify_pid(None)
                if self._stop_event.wait(5.0):
                    break

        self._thread = threading.Thread(target=_runner, daemon=True)
        self._thread.start()


class EventsRetentionCleaner:
    """低优先级后台清理 Sidecar 遗留事件文件（`sidecar_data/antigravity-web/events/`），防止目录膨胀到数万文件拖慢磁盘与备份。"""

    MAX_AGE_SEC = 24 * 3600
    KEEP_MIN_FILES = 200
    CLEAN_INTERVAL_SEC = 6 * 3600

    def __init__(self, events_dir: Path, logger: logging.Logger) -> None:
        self._dir = events_dir
        self._logger = logger
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _prune_once(self) -> tuple[int, int]:
        if not self._dir.is_dir():
            return 0, 0
        cutoff = time.time() - self.MAX_AGE_SEC
        entries: list[tuple[float, int, str]] = []
        try:
            with os.scandir(self._dir) as it:
                for ent in it:
                    if self._stop_event.is_set():
                        return 0, 0
                    try:
                        if not ent.is_file(follow_symlinks=False):
                            continue
                        st = ent.stat(follow_symlinks=False)
                        entries.append((float(st.st_mtime), int(st.st_size), ent.path))
                    except OSError:
                        continue
        except OSError:
            return 0, 0

        if len(entries) <= self.KEEP_MIN_FILES:
            return 0, 0
        # 最新文件排前，始终保留最新 KEEP_MIN_FILES 份；其余超过 24 小时的分批删除
        entries.sort(key=lambda x: x[0], reverse=True)
        removed = 0
        reclaimed = 0
        for mtime, sz, fpath in entries[self.KEEP_MIN_FILES :]:
            if self._stop_event.is_set():
                break
            if mtime >= cutoff:
                continue
            try:
                os.unlink(fpath)
                removed += 1
                reclaimed += sz
            except OSError:
                continue
            # 每删 250 个小让出一次 CPU/磁盘时间片，避免 I/O 毛刺
            if removed % 250 == 0 and self._stop_event.wait(0.05):
                break
        return removed, reclaimed

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            # 启动后稍作避让，不抢冷启动 I/O
            if self._stop_event.wait(10.0):
                return
            while not self._stop_event.is_set():
                try:
                    removed, reclaimed = self._prune_once()
                    if removed > 0:
                        self._logger.info(
                            "Sidecar 事件缓存清理完成: 删除 %d 个过期文件，释放 %.1f MB",
                            removed,
                            reclaimed / (1024 * 1024),
                        )
                except Exception as exc:
                    self._logger.debug("事件缓存清理异常: %s", exc)
                if self._stop_event.wait(self.CLEAN_INTERVAL_SEC):
                    break

        self._thread = threading.Thread(target=_loop, name="events-cleaner", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()


def main() -> None:
    cfg = load_config()
    logger = setup_logger(cfg.get("WEB_LOG_LEVEL", "INFO"))
    if cfg.get("_TOKEN_AUTO_GENERATED") == "1":
        logger.warning(
            "未在 .env 中配置有效强口令（至少 10 位），本次已自动生成临时访问口令并写入受限文件: %s（请尽快在 .env 中设置固定强口令）",
            DATA_DIR / "generated_token.txt",
        )
    sessions = SessionStore(DATA_DIR / "sessions.json")
    pairing = PairingStore()
    push_mgr = PushManager(
        DATA_DIR,
        subject=cfg.get("WEB_PUSH_SUBJECT", "mailto:antigravity-web@users.noreply.github.com"),
        logger=logger,
    )
    host = cfg["WEB_HOST"]
    port = int(cfg["WEB_PORT"])
    is_managed = _is_sidecar_managed_env()
    pid_lock = _PidLockFile(DATA_DIR / "server.pid", logger=logger)
    handler_cls = make_handler(cfg, logger, sessions, pairing=pairing, push_mgr=push_mgr)
    server = _bind_http_server(host, port, handler_cls, pid_lock, logger, is_managed=is_managed)
    pid_lock.write(port)

    cf_mgr = CloudflaredManager(cfg, port, logger, on_pid_change=pid_lock.set_tunnel_pid)
    events_cleaner = EventsRetentionCleaner(EVENTS_DIR, logger)
    _shutting_down = threading.Event()
    parent_watchdog: Optional[ParentProcessWatchdog] = None

    def _cleanup_resources() -> None:
        if parent_watchdog is not None:
            parent_watchdog.stop()
        _BRAIN_HUB.stop()
        events_cleaner.stop()
        push_mgr.stop()
        cf_mgr.stop()
        pid_lock.remove_if_owned()

    def _request_shutdown(*, force_exit_timeout: float = 0.0) -> None:
        if _shutting_down.is_set():
            return
        _shutting_down.set()
        _cleanup_resources()
        threading.Thread(target=server.shutdown, daemon=True).start()
        if force_exit_timeout > 0:
            def _force_exit() -> None:
                time.sleep(force_exit_timeout)
                os._exit(0)
            threading.Thread(target=_force_exit, name="force-exit-guard", daemon=True).start()

    if is_managed:
        parent_watchdog = ParentProcessWatchdog(
            os.getppid(),
            on_parent_exit=lambda: _request_shutdown(force_exit_timeout=5.0),
            logger=logger,
        )

    _BRAIN_HUB.add_any_callback(push_mgr.notify_activity)
    atexit.register(_cleanup_resources)

    def _on_signal(_signum: int, _frame: Any) -> None:
        _request_shutdown(force_exit_timeout=5.0)

    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass

    # 启动后台静默预热模型清单、原生事件监听、事件缓存保洁、父进程存活守护与 Web Push 监听线程（零订阅时自动休眠）
    trigger_models_refresh_async()
    _BRAIN_HUB.start(logger=logger)
    events_cleaner.start()
    push_mgr.start()
    cf_mgr.start()
    watchdog_on = parent_watchdog.start() if parent_watchdog is not None else False
    logger.info(
        "Antigravity Web 控制台已启动: http://%s:%s (pid=%s, ppid=%s, agentapi=%s, ls=%s, push=%s, watchdog=%s)",
        host,
        port,
        os.getpid(),
        os.getppid(),
        bool(get_agentapi_cmd()),
        bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS")),
        push_mgr.engine_name if push_mgr.supported else "off",
        watchdog_on,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _cleanup_resources()
        server.server_close()


if __name__ == "__main__":
    main()
