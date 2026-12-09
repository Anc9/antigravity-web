"""Authorized local filesystem browsing, safe file preview, ZIP bundling, search, and uploads."""

from __future__ import annotations

import base64
import io
import json
import mimetypes
import os
import re
import secrets
import stat
import threading
import time
import urllib.parse
import zipfile
import zlib
from pathlib import Path
from typing import Any, Optional

_srv: Any = None


def bind_server(srv_mod: Any) -> None:
    """Bind host server module once for shared directories and project metadata loader."""
    global _srv
    _srv = srv_mod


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
    if not _srv.PROJECTS_DIR.is_dir():
        return found
    for p in sorted(_srv.PROJECTS_DIR.glob("*.json")):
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

    if _srv.SCRATCH_DIR.is_dir():
        _push("默认工作区 (scratch)", _srv.SCRATCH_DIR)

    if _srv.BRAIN_DIR.is_dir():
        _push("会话产物 (brain)", _srv.BRAIN_DIR)

    return roots


def _list_local_drives() -> list[dict[str, Any]]:
    """快速枚举本机可用磁盘根入口（Windows 仅列本地磁盘/移动盘/内存盘，避免休眠网络盘卡顿）。"""
    drives: list[dict[str, Any]] = []
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetLogicalDrives.restype = wintypes.DWORD
        k32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        k32.GetDriveTypeW.restype = wintypes.UINT
        mask = int(k32.GetLogicalDrives())
        for idx in range(26):
            if not (mask & (1 << idx)):
                continue
            letter = chr(ord("A") + idx)
            root_str = f"{letter}:\\"
            dtype = int(k32.GetDriveTypeW(root_str))
            if dtype not in (2, 3, 6):  # REMOVABLE, FIXED, RAMDISK
                continue
            label = f"本地磁盘 ({letter}:)" if dtype == 3 else f"磁盘 ({letter}:)"
            drives.append({"name": label, "path": root_str, "is_dir": True, "size": 0, "mtime": 0.0, "kind": "drive"})
        return drives
    drives.append({"name": "根目录 (/)", "path": "/", "is_dir": True, "size": 0, "mtime": 0.0, "kind": "drive"})
    return drives


def _resolve_authorized_path(
    raw_path: str,
    extra_shortcuts: str = "",
    *,
    must_be_file: bool = False,
    must_be_dir: bool = False,
) -> Path:
    """将已登录用户的本地文件请求解析为真实规范路径（放开本机目录与文件名限制，仅拦截 UNC/设备路径与非法特殊节点）。"""
    del extra_shortcuts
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

    if _is_unc_or_device_path(str(resolved)):
        raise PermissionError("拒绝访问网络或设备路径")

    if must_be_dir and not resolved.is_dir():
        raise ValueError(f"目标不是目录：{s}")
    if must_be_file:
        try:
            st = resolved.stat()
        except OSError as exc:
            raise FileNotFoundError(f"文件不可访问：{exc}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("目标不是普通文件")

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
    """只读浏览本机常用目录、磁盘与任意本地文件夹，支持按修改时间(mtime)或名称(name)排序。"""
    raw = (req_path or "").strip()
    sort_mode = "name" if (sort_by or "").strip().lower() == "name" else "mtime"

    if not raw:
        roots = _get_allowed_fs_roots(extra_shortcuts)
        shortcuts: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        brain_key = str(_srv.BRAIN_DIR.resolve()).lower() if _srv.BRAIN_DIR.is_dir() else ""

        def _append_shortcut(label: str, path_obj: Path) -> None:
            try:
                if not path_obj.is_dir():
                    return
                rp = path_obj.resolve(strict=True)
            except OSError:
                return
            rkey = str(rp).lower() if os.name == "nt" else str(rp)
            if rkey in seen_keys or (brain_key and rkey == brain_key):
                return
            seen_keys.add(rkey)
            try:
                r_mtime = float(rp.stat().st_mtime)
            except OSError:
                r_mtime = 0.0
            shortcuts.append({"name": label, "path": str(rp), "is_dir": True, "size": 0, "mtime": r_mtime, "kind": "shortcut"})

        for name, root in roots:
            _append_shortcut(name, root)
        home = Path.home()
        for label, sub in (("桌面", home / "Desktop"), ("下载", home / "Downloads"), ("文档", home / "Documents"), ("用户主目录", home)):
            _append_shortcut(label, sub)
        shortcuts.extend(_list_local_drives())
        return {"path": "", "parent": "", "entries": shortcuts, "sort": sort_mode}

    target = _resolve_authorized_path(raw, extra_shortcuts, must_be_dir=True)
    parent = str(target.parent) if target.parent != target else ""

    skip_names = {"$recycle.bin", "system volume information"}
    entries: list[dict[str, Any]] = []
    try:
        for child in target.iterdir():
            if child.name.lower() in skip_names:
                continue
            try:
                child_resolved = child.resolve(strict=True)
            except OSError:
                continue
            if _is_unc_or_device_path(str(child_resolved)):
                continue
            try:
                st = child_resolved.stat()
            except OSError:
                continue
            is_dir = stat.S_ISDIR(st.st_mode)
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
    return {"path": str(target), "parent": parent, "entries": entries[:500], "total": len(entries), "sort": sort_mode}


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
    if not _srv.UUID_RE.match(conv_id):
        raise ValueError("非法会话 ID")
    brain_root = _srv.BRAIN_DIR.resolve()
    conv_dir = _srv.BRAIN_DIR / conv_id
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
        for proj in _srv.load_projects():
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
            brain_resolved = _srv.BRAIN_DIR.resolve()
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
    data_root = _srv.DATA_DIR.resolve()
    up_dir = _srv.DATA_DIR / "draft_uploads"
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
    if not _srv.UUID_RE.match(conv_id):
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
