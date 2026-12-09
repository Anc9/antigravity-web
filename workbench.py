"""Workbench features: slash commands, plugins/MCP, official quota, sidecars/hooks, Git diff, subagents, export."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from fs_ops import _is_sensitive_file, _parse_path_and_lines, _resolve_authorized_path
from proc_guard import _get_process_identity, _is_pid_alive

_srv: Any = None


def bind_server(srv_mod: Any) -> None:
    """Bind host server module once for shared paths, caches, and Language Server RPC calls."""
    global _srv, _OFFICIAL_USAGE_DISK
    _srv = srv_mod
    _OFFICIAL_USAGE_DISK = srv_mod.DATA_DIR / "official_usage_cache.json"


def invalidate_disk_usage_cache() -> None:
    """Clear the cached conversation disk-usage summary."""
    global _DISK_USAGE_CACHE
    with _DISK_USAGE_LOCK:
        _DISK_USAGE_CACHE = (0.0, None)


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

    cfg_p = _srv.GEMINI_HOME / "config" / "config.json"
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
    cfg_p = _srv.GEMINI_HOME / "config" / "config.json"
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

    plugs_root = _srv.GEMINI_HOME / "config" / "plugins"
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
_OFFICIAL_USAGE_DISK: Path = Path("official_usage_cache.json")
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
    plugs_root = (_srv.GEMINI_HOME / "config" / "plugins").resolve()
    target_dir = _srv.GEMINI_HOME / "config" / "plugins" / pid
    if not target_dir.is_dir() or target_dir.is_symlink():
        raise FileNotFoundError(f"未找到插件：{pid}")
    if not target_dir.resolve().is_relative_to(plugs_root):
        raise PermissionError("非法插件路径")

    via = "config"
    agy_bin = _srv._discover_agy_binary()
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
        cfg_p = _srv.GEMINI_HOME / "config" / "config.json"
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

    global_p = _srv.GEMINI_HOME / "config" / "mcp_config.json"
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
    plugs_root = _srv.GEMINI_HOME / "config" / "plugins"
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

    global_p = _srv.GEMINI_HOME / "config" / "mcp_config.json"
    raw_obj: dict[str, Any] = {}
    if global_p.is_file():
        loaded = json.loads(global_p.read_text(encoding="utf-8", errors="replace"))
        if isinstance(loaded, dict):
            raw_obj = loaded
    servers = raw_obj.get("mcpServers")
    if not isinstance(servers, dict) or sname not in servers:
        raise FileNotFoundError(f"全局 mcp_config.json 中未找到 MCP 服务器：{sname}（插件内置 MCP 请直接开关对应插件）")

    via = "config"
    agy_bin = _srv._discover_agy_binary()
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
        agy_bin = _srv._discover_agy_binary()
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
    agy_bin = _srv._discover_agy_binary()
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
    sc_root = (_srv.GEMINI_HOME / "config" / "sidecars").resolve()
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
    log_path = _srv.GEMINI_HOME / "antigravity" / "sidecar_data" / sid / "logs" / "sidecar.log"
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
    pid_file = _srv.GEMINI_HOME / "antigravity" / "sidecar_data" / sid / "data" / "server.pid"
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
    cfg_p = _srv.GEMINI_HOME / "config" / "config.json"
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
    sc_root = _srv.GEMINI_HOME / "config" / "sidecars"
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
    hk_path = _srv.GEMINI_HOME / "config" / "hooks.json"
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

    cfg_p = _srv.GEMINI_HOME / "config" / "config.json"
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
    cfg_p = _srv.GEMINI_HOME / "config" / "config.json"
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
        for proj in _srv.load_projects():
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
    if _srv.BRAIN_DIR.is_dir():
        try:
            for cdir in _srv.BRAIN_DIR.iterdir():
                if not cdir.is_dir() or cdir.is_symlink() or not _srv.UUID_RE.match(cdir.name):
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
                with _srv._LS_ITEM_LOCK:
                    title = _srv._CONV_TITLE_CACHE.get(cdir.name, "")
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
    if not _srv.UUID_RE.match(parent_cid):
        raise ValueError("非法会话 ID")

    found: dict[str, dict[str, Any]] = {}
    ls_res = _srv.call_ls_service(
        "ListConversations",
        {"parentConversationId": parent_cid, "pageSize": 50, "includeArchived": True},
        timeout=4.0,
    )
    if isinstance(ls_res, dict) and isinstance(ls_res.get("conversations"), list):
        for it in ls_res["conversations"]:
            if not isinstance(it, dict):
                continue
            sid = str(it.get("id") or "").strip()
            if not _srv.UUID_RE.match(sid) or sid == parent_cid:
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
    tpath = _srv.resolve_transcript(parent_cid)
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
                if not (_srv.BRAIN_DIR / sid).is_dir():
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
        sp = _srv.resolve_transcript(sid)
        mtime = 0.0
        msg_count = 0
        preview = ""
        if sp and sp.is_file():
            try:
                mtime = float(sp.stat().st_mtime)
                parsed = _srv._parse_transcript_raw(sid, sp)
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
    if not _srv.UUID_RE.match(cid):
        raise ValueError("非法会话 ID")
    tpath = _srv.resolve_transcript(cid)
    if not tpath or not tpath.is_file():
        raise FileNotFoundError("会话日志不存在")
    raw = _srv._parse_transcript_raw(cid, tpath)
    msgs = raw.get("messages") or []
    with _srv._LS_ITEM_LOCK:
        title = _srv._CONV_TITLE_CACHE.get(cid, "") or raw.get("fallback_title") or f"conversation-{cid[:8]}"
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
    if not _srv.UUID_RE.match(cid):
        raise ValueError("非法会话 ID")
    agy_bin = _srv._discover_agy_binary()
    if not agy_bin:
        raise FileNotFoundError("本机未检测到 agy CLI，无法执行压缩")
    info = _srv.call_ls_service("GetConversation", {"conversationId": cid}, timeout=3.0)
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
    cfg_p = _srv.GEMINI_HOME / "config" / "config.json"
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
        for proj in _srv.load_projects():
            if proj.get("id") == cache_key and proj.get("folder"):
                _scan_skills_dir(Path(proj["folder"]) / ".agents" / "skills", "project", "项目")
                break

    # 2. 用户自定义全局技能
    _scan_skills_dir(_srv.GEMINI_HOME / "config" / "skills", "user", "自定义")
    _scan_skills_dir(Path.home() / ".agents" / "skills", "user", "自定义")

    # 3. Antigravity 官方内置技能（含 /swarm、/run-workflow、/automation 等）
    _scan_skills_dir(_srv.GEMINI_HOME / "antigravity" / "builtin" / "skills", "builtin", "内置")

    # 4. 已启用插件技能
    disabled_plugs = _get_disabled_plugins()
    plugs_root = _srv.GEMINI_HOME / "config" / "plugins"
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
