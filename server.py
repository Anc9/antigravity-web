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

import base64
import hashlib
import hmac
import http.cookies
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import socket
import string
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
ENV_FILE = BASE_DIR / ".env"

GEMINI_HOME = Path.home() / ".gemini"
PROJECTS_DIR = GEMINI_HOME / "config" / "projects"
BRAIN_DIR = GEMINI_HOME / "antigravity" / "brain"
SIDECAR_ROOT = GEMINI_HOME / "antigravity" / "sidecar_data" / "antigravity-web"
DATA_DIR = SIDECAR_ROOT / "data"
EVENTS_DIR = SIDECAR_ROOT / "events"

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

# 模型列表缓存（ts, list[{"id", "label"}]）
_MODELS_CACHE_LOCK = threading.Lock()
_MODELS_CACHE: tuple[float, list[dict[str, str]]] = (0.0, [])

DEFAULT_MODELS_FALLBACK = [
    {"id": "default", "label": "桌面端默认模型"},
    {"id": "pro", "label": "Pro（强推理档位）"},
    {"id": "flash", "label": "Flash（快速档位）"},
    {"id": "flash_lite", "label": "Flash Lite（极速档位）"},
]


def get_available_models() -> list[dict[str, str]]:
    """动态读取本机 `agy models` 可用模型清单（10 分钟缓存）。"""
    now = time.time()
    with _MODELS_CACHE_LOCK:
        if _MODELS_CACHE[1] and now - _MODELS_CACHE[0] < 600:
            return _MODELS_CACHE[1]

    items: list[dict[str, str]] = list(DEFAULT_MODELS_FALLBACK)
    seen = {x["id"] for x in items}
    agy_bin = shutil.which("agy") or str(Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")
    if agy_bin and Path(agy_bin).is_file():
        try:
            proc = subprocess.run(
                [agy_bin, "models"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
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
                            items.append({"id": mid, "label": label})
        except Exception:
            pass

    with _MODELS_CACHE_LOCK:
        globals()["_MODELS_CACHE"] = (now, items)
    return items


def resolve_model_label(model_id: str) -> str:
    """将内部 model ID 转为人类可读名称。"""
    if not model_id:
        return ""
    for m in get_available_models():
        if m["id"].lower() == model_id.lower():
            return m["label"]
    return model_id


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


def list_local_filesystem(req_path: str = "", extra_shortcuts: str = "") -> dict[str, Any]:
    """只读浏览本机目录，方便手机端像桌面端 `@` 一样引用电脑本地文件或文件夹。"""
    raw = (req_path or "").strip()
    if not raw:
        shortcuts: list[dict[str, Any]] = []
        seen_paths: set[str] = set()

        def _add(name: str, path_obj: Path, kind: str = "shortcut") -> None:
            if not path_obj.is_dir():
                return
            key = str(path_obj.resolve()).lower()
            if key in seen_paths:
                return
            seen_paths.add(key)
            shortcuts.append({"name": name, "path": str(path_obj), "is_dir": True, "size": 0, "kind": kind})

        # 1. 自动识别用户在 Antigravity 中配置的项目目录
        for name, lp in _discover_project_folders():
            _add(name, lp, "shortcut")

        # 2. 用户在 .env 中通过 WEB_EXTRA_SHORTCUTS 自定义的快捷路径（分号分隔）
        for part in (extra_shortcuts or "").split(";"):
            part = part.strip()
            if not part:
                continue
            lp = Path(part).expanduser()
            _add(lp.name or str(lp), lp, "shortcut")

        # 3. 通用系统快捷目录
        for name, lp in [
            ("桌面", Path.home() / "Desktop"),
            ("文档", Path.home() / "Documents"),
            ("下载", Path.home() / "Downloads"),
            ("用户目录", Path.home()),
        ]:
            _add(name, lp, "shortcut")

        # 4. 跨平台根磁盘/根目录
        if os.name == "nt":
            for letter in string.ascii_uppercase:
                drv = Path(f"{letter}:\\")
                if drv.exists():
                    shortcuts.append({"name": f"本地磁盘 ({letter}:)", "path": str(drv), "is_dir": True, "size": 0, "kind": "drive"})
        else:
            shortcuts.append({"name": "根目录 (/)", "path": "/", "is_dir": True, "size": 0, "kind": "drive"})
        return {"path": "", "parent": "", "entries": shortcuts}

    target = Path(raw).expanduser()
    if not target.exists() or not target.is_dir():
        raise ValueError(f"目录不存在：{raw}")

    parent = str(target.parent) if target.parent != target else ""
    skip_names = {".git", "__pycache__", "node_modules", "$recycle.bin", "system volume information"}
    entries: list[dict[str, Any]] = []
    try:
        for child in target.iterdir():
            if child.name.lower() in skip_names:
                continue
            try:
                is_dir = child.is_dir()
                size = 0 if is_dir else child.stat().st_size
            except OSError:
                continue
            entries.append(
                {
                    "name": child.name,
                    "path": str(child),
                    "is_dir": is_dir,
                    "size": size,
                    "kind": "dir" if is_dir else "file",
                }
            )
    except PermissionError:
        raise ValueError("无权访问该目录")

    entries.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"].lower()))
    return {"path": str(target), "parent": parent, "entries": entries[:200]}


_SENSITIVE_NAMES = {
    ".env", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "known_hosts",
    "credentials.json", "service_account.json", "secrets.json", "secrets.yaml", "secrets.yml",
}
_SENSITIVE_EXTS = {".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx"}
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".ico"}
_BINARY_EXTS = {
    ".pdf", ".zip", ".7z", ".rar", ".tar", ".gz", ".exe", ".dll", ".so", ".dylib",
    ".bin", ".elf", ".hex", ".s19", ".asar", ".db", ".sqlite", ".sqlite3",
    ".xlsx", ".xls", ".docx", ".doc", ".pptx", ".ppt", ".mp4", ".mp3", ".wav", ".woff2",
}
_EXT_LANG_MAP = {
    ".py": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".jsx": "javascript",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".cc": "cpp",
    ".json": "json", ".jsonc": "json", ".jsonl": "json",
    ".html": "html", ".htm": "html", ".css": "css", ".scss": "css",
    ".sh": "bash", ".bash": "bash", ".ps1": "powershell",
    ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".ini": "ini",
    ".go": "go", ".rs": "rust", ".java": "java", ".sql": "sql", ".xml": "xml",
    ".md": "markdown", ".markdown": "markdown", ".txt": "text", ".log": "text", ".dbc": "text",
    ".patch": "diff", ".diff": "diff",
}


def _is_sensitive_file(p: Path) -> bool:
    """拦截远程读取私钥、.env 等高敏凭据文件。"""
    name = p.name.lower()
    if name == ".env.example":
        return False
    if name in _SENSITIVE_NAMES or name.startswith(".env."):
        return True
    if p.suffix.lower() in _SENSITIVE_EXTS:
        return True
    return False


def _parse_path_and_lines(raw_path: str, start_line: int = 0, end_line: int = 0) -> tuple[str, int, int]:
    """剥离路径尾部可能携带的 `#L10-L20` 或 `file:///` 前缀并解析高亮行号。"""
    s = urllib.parse.unquote((raw_path or "").strip())
    if s.startswith("file:///"):
        s = s[8:]
    lm = re.search(r"#L(\d+)(?:-L?(\d+))?$", s, re.IGNORECASE)
    if lm:
        if not start_line:
            start_line = int(lm.group(1))
        if not end_line:
            end_line = int(lm.group(2) or lm.group(1))
        s = s[: lm.start()]
    return s.strip(), max(0, int(start_line or 0)), max(0, int(end_line or 0))


def _extract_diff_files(all_lines: list[str]) -> list[dict[str, Any]]:
    """快速扫描 Unified/SVN Patch，提取每个改动文件的起止行号与 +N/-M 增删统计。"""
    files: list[dict[str, Any]] = []
    cur: Optional[dict[str, Any]] = None
    total = len(all_lines)
    for idx, ln in enumerate(all_lines, start=1):
        new_path = ""
        if ln.startswith("Index: "):
            new_path = ln[7:].strip()
        elif ln.startswith("diff --git "):
            parts = ln.split()
            if len(parts) >= 4:
                new_path = parts[3].removeprefix("b/")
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
) -> dict[str, Any]:
    """安全只读预览电脑本地文件（支持代码行号定位、大文件分页续载、Patch 按文件导航、Markdown 与图片）。"""
    clean_path, hs, he = _parse_path_and_lines(req_path, start_line, end_line)
    if not clean_path:
        raise ValueError("文件路径不能为空")
    target = Path(clean_path).expanduser()
    if not target.exists():
        raise FileNotFoundError(f"文件或目录不存在：{clean_path}")
    if target.is_dir():
        return {"kind": "dir", "name": target.name or str(target), "path": str(target)}
    if _is_sensitive_file(target):
        raise PermissionError("出于安全保护，禁止远程预览 .env / 私钥等敏感凭据文件")

    size = target.stat().st_size
    ext = target.suffix.lower()
    raw_url = f"/api/fs/raw?path={urllib.parse.quote(str(target))}"

    if ext in _IMAGE_EXTS:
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
        lim = min(max(limit or 1500, 100), 8000)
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
        "has_more_before": v_start > 1,
        "has_more_after": v_end < total_lines,
        "diff_files": diff_files,
        "content": view_text,
    }


def save_uploaded_file(conv_id: str, filename: str, data_b64: str) -> dict[str, Any]:
    """将手机/网页上传的文件保存到该会话的 `.user_uploaded/` 目录（与桌面端路径规范一致）。"""
    if not UUID_RE.match(conv_id):
        raise ValueError("非法会话 ID")
    raw_bytes = base64.b64decode(data_b64, validate=False)
    if len(raw_bytes) > 20 * 1024 * 1024:
        raise ValueError("单个文件不能超过 20 MB")
    safe_name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", Path(filename or "upload.bin").name).strip(" .") or "upload.bin"
    up_dir = BRAIN_DIR / conv_id / ".user_uploaded"
    up_dir.mkdir(parents=True, exist_ok=True)
    ts_ms = int(time.time() * 1000)
    dest = up_dir / f"web_{ts_ms}_{safe_name}"
    dest.write_bytes(raw_bytes)
    ext = dest.suffix.lower()
    return {
        "name": safe_name,
        "path": str(dest).replace("\\", "/"),
        "size": len(raw_bytes),
        "is_image": ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"),
    }


def load_config() -> dict[str, str]:
    """读取 `.env` 并允许环境变量覆盖；若未配置访问口令则自动生成一次性安全口令。"""
    cfg = {
        "WEB_HOST": "0.0.0.0",
        "WEB_PORT": "18788",
        "WEB_ACCESS_TOKEN": "",
        "WEB_ENABLE_TUNNEL": "false",
        "CLOUDFLARE_TUNNEL_TOKEN": "",
        "WEB_NOTIFY_FEISHU": "false",
        "WEB_EXTRA_SHORTCUTS": "",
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
    tok = cfg.get("WEB_ACCESS_TOKEN", "").strip()
    if not tok or tok in ("change-me", "change-me-to-a-strong-token", "your-access-token"):
        cfg["WEB_ACCESS_TOKEN"] = "agy-" + secrets.token_urlsafe(12)
        cfg["_TOKEN_AUTO_GENERATED"] = "1"
    return cfg


def setup_logger(level: str = "INFO") -> logging.Logger:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("antigravity-web")
    if logger.handlers:
        return logger
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = logging.FileHandler(DATA_DIR / "web.log", encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


def get_agentapi_cmd() -> Optional[list[str]]:
    exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
    if exe:
        return [exe, "agentapi"]
    w = shutil.which("agentapi")
    if w:
        return [w]
    return None


def call_ls_service(method: str, body: dict[str, Any], timeout: int = 3) -> Optional[dict[str, Any]]:
    """若当前运行环境具备官方 Language Server 凭证，调用 ConversationService。"""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not csrf:
        return None
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def fetch_meta_via_agentapi(conv_id: str) -> tuple[str, Optional[bool]]:
    """通过 `agentapi get-conversation-metadata` 获取 `(title, is_child_subagent)`。"""
    now = time.time()
    with _META_CACHE_LOCK:
        cached = _META_CACHE.get(conv_id)
        if cached and now - cached[0] < 300:
            return (cached[1], cached[2])
    base = get_agentapi_cmd()
    title = ""
    is_child: Optional[bool] = None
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
        _META_CACHE[conv_id] = (now, title, is_child)
    return (title, is_child)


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
    if "Reminder: work efficiently" in raw or "finished with result:" in raw or "was canceled with result:" in raw:
        return None
    m = MSG_TAG_RE.search(raw)
    if m:
        content = m.group(1).strip()
        if content and "sender=system" in raw:
            return content
    return None


def peek_first_user_title(tpath: Path) -> str:
    """快速扫描前 40 行提取首条用户提问作为兜底标题。"""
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
                if obj.get("type") == "USER_INPUT":
                    txt = clean_user_text(str(obj.get("content") or ""))
                    if txt:
                        return txt.replace("\n", " ")[:48]
    except OSError:
        pass
    return ""


def load_projects() -> list[dict[str, Any]]:
    """读取桌面端 `~/.gemini/config/projects/*.json` 中的用户项目（自动过滤内部 Sidecar 项目）。"""
    items: list[dict[str, Any]] = []
    if not PROJECTS_DIR.is_dir():
        return items
    for p in sorted(PROJECTS_DIR.glob("*.json")):
        try:
            obj = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("sidecar"):
            continue
        pid = str(obj.get("id") or p.stem).strip()
        name = str(obj.get("name") or pid).strip()
        if not pid or pid == "outside-of-project":
            continue
        items.append(
            {
                "id": pid,
                "name": name,
                "is_cli": pid == "default-cli-project",
            }
        )
    # 常规项目按名称排序，CLI Project 固定置于项目列表末尾（对齐桌面端侧边栏）
    items.sort(key=lambda x: (1 if x["is_cli"] else 0, x["name"].lower()))
    return items


def list_conversations(limit: int = 100, search: str = "", include_archived: bool = False) -> list[dict[str, Any]]:
    """优先同步官方 ConversationService 主会话及项目归属；离线时自动降级扫描 brain/ 目录。"""
    projects = load_projects()
    proj_map = {p["id"]: p["name"] for p in projects}

    ls_resp = call_ls_service(
        "ListConversations",
        {"pageSize": 100, "parentConversationId": "", "includeArchived": include_archived},
    )
    ls_map: dict[str, dict[str, Any]] = {}
    ls_available = bool(ls_resp and isinstance(ls_resp.get("conversations"), list))
    if ls_available:
        for item in ls_resp["conversations"]:
            cid = item.get("id")
            if cid:
                ls_map[cid] = item

    rows: list[tuple[float, str, Optional[Path]]] = []
    if ls_available:
        # 严格对齐桌面端活跃主会话，不混入已删/已归档的 brain/ 遗留目录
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
    elif BRAIN_DIR.exists():
        for child in BRAIN_DIR.iterdir():
            if not child.is_dir() or not UUID_RE.match(child.name):
                continue
            tpath = child / ".system_generated" / "logs" / "transcript.jsonl"
            if not tpath.is_file():
                continue
            try:
                mtime = tpath.stat().st_mtime
            except OSError:
                continue
            rows.append((mtime, child.name, tpath))

    rows.sort(key=lambda x: x[0], reverse=True)
    q = search.strip().lower()
    result: list[dict[str, Any]] = []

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
            api_title, is_child = fetch_meta_via_agentapi(cid)
            if is_child is True:
                continue
            ann = {}
            st = {}
            title = api_title

        project_id = "" if (not raw_pid or raw_pid == "outside-of-project") else raw_pid
        project_name = proj_map.get(project_id, "") if project_id else ""

        if not title and len(result) < 25:
            title = fetch_title_via_agentapi(cid)
        if not title and tpath is not None:
            title = peek_first_user_title(tpath)
        if not title:
            title = f"会话 {cid[:8]}"

        if q and q not in title.lower() and q not in cid.lower() and q not in project_name.lower():
            continue

        run_state = st.get("runState", "")
        if not run_state and (time.time() - mtime < 4.0):
            run_state = "RUN_STATE_RUNNING"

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
                "run_state": run_state or "RUN_STATE_IDLE",
                "mtime": mtime,
                "updated_text": datetime.fromtimestamp(mtime).strftime("%m-%d %H:%M"),
            }
        )
        if len(result) >= limit:
            break

    # 置顶会话排最前，其余按更新时间倒序
    result.sort(key=lambda x: (0 if x["pinned"] else 1, -x["mtime"]))
    return result


def parse_conversation_messages(conv_id: str) -> dict[str, Any]:
    """
    将本地 transcript 解析为面向聊天 UI 的干净消息流：
    - user 消息：来自桌面端 USER_INPUT 或外部注入消息；
    - assistant 消息：聚合同一轮中的思考、工具调用摘要与最终文本回复；
    - error 消息：明确标出错误提示。
    """
    tpath = resolve_transcript(conv_id)
    ls_item = call_ls_service("GetConversation", {"conversationId": conv_id}) or {}
    ann = ls_item.get("annotations") or {}
    st = ls_item.get("state") or {}
    title = (ann.get("title") or "").strip() or (st.get("summary") or "").strip() or fetch_title_via_agentapi(conv_id)

    if not tpath:
        return {
            "id": conv_id,
            "title": title or f"会话 {conv_id[:8]}",
            "run_state": st.get("runState", "RUN_STATE_IDLE"),
            "version": "0:0",
            "messages": [],
        }

    try:
        stat = tpath.stat()
        version = f"{int(stat.st_mtime_ns)}:{stat.st_size}"
    except OSError:
        version = "0:0"

    messages: list[dict[str, Any]] = []
    cur_trace: list[dict[str, str]] = []

    def flush_trace_into(msg: dict[str, Any]) -> None:
        nonlocal cur_trace
        if cur_trace:
            msg["trace"] = cur_trace
            cur_trace = []

    try:
        with open(tpath, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue

                rtype = rec.get("type", "")
                step_idx = rec.get("step_index", 0)
                created = str(rec.get("created_at") or "")

                if rtype == "USER_INPUT":
                    txt = clean_user_text(str(rec.get("content") or ""))
                    if not txt:
                        continue
                    if not title:
                        title = txt.replace("\n", " ")[:48]
                    cur_trace = []
                    messages.append(
                        {
                            "id": f"u-{step_idx}",
                            "role": "user",
                            "source": "desktop",
                            "content": txt,
                            "created_at": created,
                            "step_index": step_idx,
                        }
                    )
                elif rtype == "SYSTEM_MESSAGE":
                    ext_txt = extract_external_system_user_msg(str(rec.get("content") or ""))
                    if ext_txt:
                        cur_trace = []
                        messages.append(
                            {
                                "id": f"ext-{step_idx}",
                                "role": "user",
                                "source": "remote",
                                "content": ext_txt,
                                "created_at": created,
                                "step_index": step_idx,
                            }
                        )
                elif rtype == "PLANNER_RESPONSE":
                    content = str(rec.get("content") or "").strip()
                    thinking = str(rec.get("thinking") or "").strip()
                    tool_calls = rec.get("tool_calls") or rec.get("toolCalls") or []
                    err_text = str(rec.get("error") or "").strip()

                    if tool_calls:
                        # 带工具调用的中间步骤归入折叠轨迹，不刷屏主对话
                        names: list[str] = []
                        for tc in tool_calls:
                            if isinstance(tc, dict):
                                names.append(str(tc.get("name") or tc.get("tool") or "tool"))
                        cur_trace.append(
                            {
                                "kind": "tool",
                                "label": ", ".join(names[:4]) or "工具调用",
                                "detail": content[:300] or thinking[:240],
                            }
                        )
                    elif content:
                        item: dict[str, Any] = {
                            "id": f"a-{step_idx}",
                            "role": "assistant",
                            "content": content,
                            "created_at": created,
                            "step_index": step_idx,
                            "model": str(rec.get("model") or ""),
                        }
                        if thinking:
                            cur_trace.append({"kind": "think", "label": "思考摘要", "detail": thinking[:500]})
                        if err_text:
                            cur_trace.append({"kind": "retry", "label": "执行重试", "detail": err_text[:240]})
                        flush_trace_into(item)
                        messages.append(item)
                    elif err_text:
                        cur_trace.append({"kind": "retry", "label": "执行重试", "detail": err_text[:240]})
                elif rtype == "ERROR_MESSAGE":
                    err_txt = str(rec.get("error") or "").strip()
                    if err_txt:
                        # API 自动重试/网络抖动报错归入默认折叠轨迹，不再在主对话流弹出刺眼红框
                        cur_trace.append({"kind": "retry", "label": "网络重试记录", "detail": err_txt[:300]})
    except OSError:
        pass

    # 如果当前正在跑工具、最后一条还没有最终文字答复，把进行中的轨迹挂成一条状态消息
    if cur_trace:
        messages.append(
            {
                "id": "live-trace",
                "role": "assistant",
                "content": "",
                "pending": True,
                "trace": cur_trace,
                "created_at": "",
                "step_index": 999999,
            }
        )

    run_state = st.get("runState", "")
    if not run_state:
        try:
            run_state = "RUN_STATE_RUNNING" if (time.time() - tpath.stat().st_mtime < 5.0) else "RUN_STATE_IDLE"
        except OSError:
            run_state = "RUN_STATE_IDLE"

    # 提取该会话最近一条实际使用的模型
    last_model = ""
    for m_item in reversed(messages):
        if m_item.get("model"):
            last_model = str(m_item["model"])
            break

    return {
        "id": conv_id,
        "title": title or f"会话 {conv_id[:8]}",
        "run_state": run_state,
        "current_model": last_model,
        "current_model_label": resolve_model_label(last_model),
        "version": version,
        "messages": messages[-160:],  # 防止超长历史撑爆手机内存
        "total_messages": len(messages),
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
    # 优先通过官方 ConversationService/CreateConversation 创建（原生支持指定 projectId）
    ls_payload: dict[str, Any] = {"prompt": [{"text": prompt}]}
    if project_id and project_id != "outside-of-project":
        ls_payload["projectId"] = project_id
    if title:
        ls_payload["title"] = title
    if model and model != "default":
        ls_payload["model"] = model
    ls_res = call_ls_service("CreateConversation", ls_payload, timeout=15.0)
    if ls_res and isinstance(ls_res.get("conversation"), dict):
        new_cid = str(ls_res["conversation"].get("id") or "").strip()
        if new_cid:
            logger.info("CreateConversation via LS ok cid=%s proj=%s", new_cid[:8], project_id or "<none>")
            return new_cid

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


def make_session_cookie_value(token: str) -> str:
    return hmac.new(token.encode("utf-8"), b"antigravity-web-session-v1", hashlib.sha256).hexdigest()


def make_handler(cfg: dict[str, str], logger: logging.Logger):
    access_token = cfg["WEB_ACCESS_TOKEN"]
    expected_cookie = make_session_cookie_value(access_token)
    fail_lock = threading.Lock()
    login_failures: dict[str, list[float]] = {}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _client_ip(self) -> str:
            for hdr in ("CF-Connecting-IP", "X-Forwarded-For"):
                v = self.headers.get(hdr, "").strip()
                if v:
                    return v.split(",")[0].strip()
            return self.client_address[0] if self.client_address else "unknown"

        def _check_rate_limited(self, ip: str) -> bool:
            now = time.time()
            with fail_lock:
                recent = [t for t in login_failures.get(ip, []) if now - t < 300]
                login_failures[ip] = recent
                return len(recent) >= 5

        def _record_login_fail(self, ip: str) -> None:
            now = time.time()
            with fail_lock:
                recent = [t for t in login_failures.get(ip, []) if now - t < 300]
                recent.append(now)
                login_failures[ip] = recent

        def _clear_login_fail(self, ip: str) -> None:
            with fail_lock:
                login_failures.pop(ip, None)

        def log_message(self, format: str, *args: Any) -> None:
            logger.debug("HTTP %s - " + format, self.address_string(), *args)

        def _is_authenticated(self, parsed_qs: dict[str, list[str]]) -> tuple[bool, bool]:
            """返回 `(已认证, 是否刚通过 URL token 认证需下发 Cookie)`。"""
            # 1. Cookie
            raw_cookie = self.headers.get("Cookie", "")
            if raw_cookie:
                ck = http.cookies.SimpleCookie()
                try:
                    ck.load(raw_cookie)
                    if "agy_session" in ck and hmac.compare_digest(ck["agy_session"].value, expected_cookie):
                        return (True, False)
                except Exception:
                    pass
            # 2. Header Bearer
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip(), access_token):
                return (True, False)
            # 3. URL token（方便扫码一次登录）
            q_tok = (parsed_qs.get("token") or [""])[0].strip()
            if q_tok and hmac.compare_digest(q_tok, access_token):
                return (True, True)
            return (False, False)

        def _send_json(self, code: int, obj: Any, extra_headers: Optional[dict[str, str]] = None) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_static(self, rel_name: str, set_cookie: bool = False) -> None:
            target = (STATIC_DIR / rel_name.lstrip("/")).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
                return
            data = target.read_bytes()
            ctype, _ = mimetypes.guess_type(str(target))
            if target.suffix == ".js":
                ctype = "application/javascript; charset=utf-8"
            elif target.suffix == ".css":
                ctype = "text/css; charset=utf-8"
            elif target.suffix == ".html":
                ctype = "text/html; charset=utf-8"
            elif target.suffix == ".json":
                ctype = "application/manifest+json; charset=utf-8"
            elif target.suffix == ".svg":
                ctype = "image/svg+xml"
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            if set_cookie:
                self.send_header(
                    "Set-Cookie",
                    f"agy_session={expected_cookie}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax",
                )
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self, max_bytes: int = 28 * 1024 * 1024) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > max_bytes:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            # 静态外壳文件允许直接加载（API 数据严格校验认证）
            if path == "/" or path == "/index.html":
                authed, from_url = self._is_authenticated(qs)
                if from_url:
                    # 扫码带 token 访问时，写 Cookie 并重定向去掉地址栏 token
                    self.send_response(HTTPStatus.FOUND)
                    self.send_header(
                        "Set-Cookie",
                        f"agy_session={expected_cookie}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax",
                    )
                    self.send_header("Location", "/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_static("index.html")
                return

            if path in ("/favicon.ico", "/icon.png"):
                self._send_static("icon.png")
                return

            if path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
                self._send_static("apple-touch-icon.png")
                return

            if path.startswith("/static/") or path in ("/manifest.json", "/icon.svg"):
                fname = path[len("/static/") :] if path.startswith("/static/") else path.lstrip("/")
                self._send_static(fname)
                return

            if path == "/api/health":
                self._send_json(200, {"ok": True, "hostname": socket.gethostname()})
                return

            authed, _ = self._is_authenticated(qs)
            if path == "/api/auth/status":
                self._send_json(
                    200,
                    {
                        "authenticated": authed,
                        "hostname": socket.gethostname(),
                        "agentapi_ready": bool(get_agentapi_cmd()),
                        "ls_ready": bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS")),
                    },
                )
                return

            if not authed:
                self._send_json(401, {"error": "未登录或口令无效"})
                return

            if path == "/api/conversations":
                q = (qs.get("q") or [""])[0]
                limit = int((qs.get("limit") or ["100"])[0])
                inc_arch = (qs.get("include_archived") or ["0"])[0] in ("1", "true", "yes")
                items = list_conversations(limit=max(1, min(limit, 200)), search=q, include_archived=inc_arch)
                self._send_json(
                    200,
                    {
                        "conversations": items,
                        "projects": load_projects(),
                        "agentapi_ready": bool(get_agentapi_cmd()),
                    },
                )
                return

            m = re.fullmatch(r"/api/conversations/([^/]+)", path)
            if m:
                cid = m.group(1)
                if not UUID_RE.match(cid):
                    self._send_json(400, {"error": "非法会话 ID"})
                    return
                since_ver = (qs.get("version") or [""])[0]
                tpath = resolve_transcript(cid)
                if since_ver and tpath:
                    try:
                        st = tpath.stat()
                        cur_ver = f"{int(st.st_mtime_ns)}:{st.st_size}"
                        if cur_ver == since_ver:
                            self._send_json(200, {"unchanged": True, "version": cur_ver})
                            return
                    except OSError:
                        pass
                data = parse_conversation_messages(cid)
                self._send_json(200, data)
                return

            m_art = re.fullmatch(r"/api/conversations/([^/]+)/artifacts", path)
            if m_art:
                cid = m_art.group(1)
                if not UUID_RE.match(cid):
                    self._send_json(400, {"error": "非法会话 ID"})
                    return
                cdir = BRAIN_DIR / cid
                artifacts: list[dict[str, Any]] = []
                if cdir.is_dir():
                    for p in sorted(cdir.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
                        if p.name.startswith("."):
                            continue
                        try:
                            txt = p.read_text(encoding="utf-8", errors="replace")
                            artifacts.append({"name": p.name, "size": len(txt), "content": txt[:40000]})
                        except OSError:
                            continue
                self._send_json(200, {"artifacts": artifacts})
                return

            m_up_get = re.fullmatch(r"/api/conversations/([^/]+)/uploads/([^/]+)", path)
            if m_up_get:
                cid = m_up_get.group(1)
                fname = urllib.parse.unquote(m_up_get.group(2))
                if not UUID_RE.match(cid) or not fname or "/" in fname or "\\" in fname or ".." in fname:
                    self._send_json(400, {"error": "非法文件路径"})
                    return
                up_dir = (BRAIN_DIR / cid / ".user_uploaded").resolve()
                target = (up_dir / fname).resolve()
                if target.parent != up_dir or not target.is_file():
                    self._send_json(404, {"error": "附件不存在"})
                    return
                try:
                    raw_data = target.read_bytes()
                    ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(raw_data)))
                    self.send_header("Cache-Control", "private, max-age=86400")
                    self.end_headers()
                    self.wfile.write(raw_data)
                except OSError as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            if path == "/api/models":
                self._send_json(200, {"models": get_available_models()})
                return

            if path == "/api/fs/list":
                req_p = (qs.get("path") or [""])[0]
                try:
                    self._send_json(200, list_local_filesystem(req_p, extra_shortcuts=cfg.get("WEB_EXTRA_SHORTCUTS", "")))
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/fs/read":
                req_p = (qs.get("path") or [""])[0]
                s_ln = int((qs.get("start") or ["0"])[0] or 0)
                e_ln = int((qs.get("end") or ["0"])[0] or 0)
                offset = int((qs.get("offset") or ["0"])[0] or 0)
                limit = int((qs.get("limit") or ["0"])[0] or 0)
                try:
                    self._send_json(200, read_local_file(req_p, s_ln, e_ln, offset=offset, limit=limit))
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
                target = Path(clean_p).expanduser() if clean_p else None
                if not target or not target.is_file():
                    self._send_json(404, {"error": "文件不存在"})
                    return
                if _is_sensitive_file(target):
                    self._send_json(403, {"error": "禁止读取敏感凭据文件"})
                    return
                sz = target.stat().st_size
                if sz > 25 * 1024 * 1024:
                    self._send_json(413, {"error": "文件超过 25 MB 限制"})
                    return
                try:
                    raw_data = target.read_bytes()
                    ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(raw_data)))
                    self.send_header("Cache-Control", "private, max-age=300")
                    if dl:
                        safe_fn = urllib.parse.quote(target.name)
                        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{safe_fn}")
                    self.end_headers()
                    self.wfile.write(raw_data)
                except OSError as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            self._send_json(404, {"error": "接口不存在"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/auth/login":
                ip = self._client_ip()
                if self._check_rate_limited(ip):
                    self._send_json(429, {"error": "口令错误次数过多，请 5 分钟后再试"})
                    return
                try:
                    body = self._read_json_body()
                except Exception:
                    self._send_json(400, {"error": "JSON 格式错误"})
                    return
                tok = str(body.get("token") or "").strip()
                if not hmac.compare_digest(tok, access_token):
                    self._record_login_fail(ip)
                    logger.warning("公网/局域网登录口令校验失败 ip=%s", ip)
                    self._send_json(401, {"error": "访问口令不正确"})
                    return
                self._clear_login_fail(ip)
                self._send_json(
                    200,
                    {"ok": True},
                    extra_headers={
                        "Set-Cookie": f"agy_session={expected_cookie}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax"
                    },
                )
                return

            if path == "/api/auth/logout":
                self._send_json(
                    200,
                    {"ok": True},
                    extra_headers={"Set-Cookie": "agy_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"},
                )
                return

            authed, _ = self._is_authenticated(qs)
            if not authed:
                self._send_json(401, {"error": "未登录或口令已失效"})
                return

            try:
                body = self._read_json_body()
            except Exception:
                self._send_json(400, {"error": "请求体 JSON 错误"})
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
                    cid = create_new_conv(prompt, model, title, logger, project_id=project_id)
                    self._send_json(200, {"ok": True, "conversation_id": cid})
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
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
                    ann_patch["title"] = body["title"].strip()
                if not ann_patch:
                    self._send_json(400, {"error": "没有需要更新的字段"})
                    return
                res = call_ls_service(
                    "UpdateConversation",
                    {"conversationId": cid, "annotations": ann_patch},
                    timeout=8.0,
                )
                if res is None:
                    self._send_json(502, {"error": "桌面端 ConversationService 不可用"})
                    return
                self._send_json(200, {"ok": True, "conversation": res})
                return

            m_send = re.fullmatch(r"/api/conversations/([^/]+)/messages", path)
            if m_send:
                cid = m_send.group(1)
                prompt = str(body.get("prompt") or "").strip()
                if not prompt:
                    self._send_json(400, {"error": "消息不能为空"})
                    return
                try:
                    send_message_to_conv(cid, prompt, logger)
                    self._send_json(200, {"ok": True})
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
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
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            m_upd = re.fullmatch(r"/api/conversations/([^/]+)/update", path)
            if m_upd:
                cid = m_upd.group(1)
                if not UUID_RE.match(cid):
                    self._send_json(400, {"error": "非法会话 ID"})
                    return
                ann: dict[str, Any] = {}
                for k in ("title", "pinned", "archived", "starred"):
                    if k in body:
                        ann[k] = body[k]
                res = call_ls_service("UpdateConversation", {"conversationId": cid, "annotations": ann})
                if res is None:
                    self._send_json(400, {"error": "当前进程未获得 Language Server 管理权限，暂不支持修改元数据"})
                    return
                self._send_json(200, {"ok": True, "conversation": res})
                return

            self._send_json(404, {"error": "接口不存在"})

    return Handler


TRY_CF_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


def _find_cloudflared() -> Optional[str]:
    for cand in (BASE_DIR / "bin" / "cloudflared.exe", BASE_DIR / "bin" / "cloudflared"):
        if cand.is_file():
            return str(cand)
    return shutil.which("cloudflared")


def _notify_feishu_tunnel_url(public_url: str, access_token: str, logger: logging.Logger) -> None:
    """可选：若启用 WEB_NOTIFY_FEISHU=true 且本机配置了 Feishu Bridge，则推送临时隧道链接。"""
    try:
        fb_env = GEMINI_HOME / "config" / "sidecars" / "feishu-bridge" / ".env"
        fb_state = GEMINI_HOME / "antigravity" / "sidecar_data" / "feishu-bridge" / "data" / "state.json"
        if not fb_env.is_file() or not fb_state.is_file():
            return
        env_map: dict[str, str] = {}
        for line in fb_env.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                env_map[k.strip()] = v.strip().strip('"').strip("'")
        app_id = env_map.get("FEISHU_APP_ID", "")
        app_secret = env_map.get("FEISHU_APP_SECRET", "")
        st = json.loads(fb_state.read_text(encoding="utf-8"))
        chat_ids = list((st.get("chat_to_conv") or {}).keys())
        if not app_id or not app_secret or not chat_ids:
            return
        chat_id = chat_ids[0]
        tok_req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        with urllib.request.urlopen(tok_req, timeout=8) as r:
            tok = json.loads(r.read().decode("utf-8")).get("tenant_access_token", "")
        if not tok:
            return
        quick_link = f"{public_url}/?token={urllib.parse.quote(access_token)}"
        card = {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": "Antigravity Web 临时公网地址已就绪"}, "template": "green"},
            "elements": [
                {
                    "tag": "markdown",
                    "content": (
                        f"本地 **Antigravity 极速控制台** 已通过 Cloudflare Tunnel 上线：\n\n"
                        f"👉 [点击免密直达控制台]({quick_link})\n\n"
                        f"- 公网地址：`{public_url}`"
                    ),
                }
            ],
        }
        msg_req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
            data=json.dumps(
                {"receive_id": chat_id, "msg_type": "interactive", "content": json.dumps(card, ensure_ascii=False)},
                ensure_ascii=False,
            ).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {tok}"},
        )
        with urllib.request.urlopen(msg_req, timeout=8):
            pass
        logger.info("已将最新 Cloudflare Tunnel 链接推送到飞书 %s", chat_id)
    except Exception as exc:
        logger.debug("推送隧道链接到飞书跳过: %s", exc)


def start_cloudflared_thread(cfg: dict[str, str], port: int, logger: logging.Logger) -> Optional[threading.Thread]:
    """可选：在后台线程中托管 cloudflared 隧道（自动断线重连并记录当前公网 URL）。"""
    if cfg.get("WEB_ENABLE_TUNNEL", "false").lower() not in ("1", "true", "yes"):
        return None
    cf_bin = _find_cloudflared()
    if not cf_bin:
        logger.warning("未找到 cloudflared 可执行文件，跳过公网隧道启动")
        return None

    named_token = cfg.get("CLOUDFLARE_TUNNEL_TOKEN", "").strip()
    notify_feishu = cfg.get("WEB_NOTIFY_FEISHU", "false").lower() in ("1", "true", "yes")
    url_file = DATA_DIR / "tunnel_url.txt"

    def _runner() -> None:
        while True:
            cmd = (
                [cf_bin, "tunnel", "--no-autoupdate", "run", "--token", named_token]
                if named_token
                else [cf_bin, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"]
            )
            logger.info("正在启动 cloudflared 隧道 (%s)...", "Named Tunnel" if named_token else "Quick Tunnel")
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                announced = False
                assert proc.stdout is not None
                for line in proc.stdout:
                    s = line.strip()
                    if not s:
                        continue
                    m = TRY_CF_URL_RE.search(s)
                    if m and not announced:
                        pub_url = m.group(0)
                        announced = True
                        DATA_DIR.mkdir(parents=True, exist_ok=True)
                        url_file.write_text(pub_url + "\n", encoding="utf-8")
                        logger.info("Cloudflare Quick Tunnel 已就绪: %s", pub_url)
                        if notify_feishu:
                            _notify_feishu_tunnel_url(pub_url, cfg["WEB_ACCESS_TOKEN"], logger)
                    elif "Registered tunnel connection" in s:
                        logger.info("cloudflared: %s", s)
                rc = proc.wait()
                logger.warning("cloudflared 退出 (rc=%s)，5 秒后自动重连...", rc)
            except Exception as exc:
                logger.warning("cloudflared 异常: %s，5 秒后重试...", exc)
            time.sleep(5)

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    return t


def main() -> None:
    cfg = load_config()
    logger = setup_logger(cfg.get("WEB_LOG_LEVEL", "INFO"))
    if cfg.get("_TOKEN_AUTO_GENERATED") == "1":
        logger.warning(
            "未在 .env 中配置 WEB_ACCESS_TOKEN，本次已自动生成临时访问口令: %s（请在 .env 中设置固定强口令）",
            cfg["WEB_ACCESS_TOKEN"],
        )
    host = cfg["WEB_HOST"]
    port = int(cfg["WEB_PORT"])
    server = ThreadingHTTPServer((host, port), make_handler(cfg, logger))
    server.daemon_threads = True
    start_cloudflared_thread(cfg, port, logger)
    logger.info(
        "Antigravity Web 控制台已启动: http://%s:%s (agentapi=%s, ls=%s)",
        host,
        port,
        bool(get_agentapi_cmd()),
        bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS")),
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
