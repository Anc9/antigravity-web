"""Process identity guards, Windows Job Object, PID lockfile, tunnel manager, and log retention cleaner."""

from __future__ import annotations

import ctypes
import errno
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

_srv: Any = None


def bind_server(srv_mod: Any) -> None:
    """Bind host server module once for shared runtime paths."""
    global _srv
    _srv = srv_mod


TRY_CF_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


def _find_cloudflared() -> Optional[str]:
    for cand in (_srv.BASE_DIR / "bin" / "cloudflared.exe", _srv.BASE_DIR / "bin" / "cloudflared"):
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
        self._url_file = _srv.DATA_DIR / "tunnel_url.txt"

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
                            _srv.DATA_DIR.mkdir(parents=True, exist_ok=True)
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
