"""Web Push subscription persistence, granular notification/DND prefs, and transcript watcher."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

try:
    import webpush as _webpush
except Exception:
    _webpush = None  # type: ignore[assignment]

_srv: Any = None


def bind_server(srv_mod: Any) -> None:
    """Bind host server module once for shared runtime caches and transcript lookup helpers."""
    global _srv
    _srv = srv_mod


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
            _srv._write_restricted_text(self._subs_path, json.dumps(items, ensure_ascii=False, indent=2) + "\n")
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
            _srv._write_restricted_text(self._prefs_path, json.dumps(self._prefs, ensure_ascii=False, indent=2) + "\n")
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
        tpath = _srv.resolve_transcript(cid)
        if not tpath:
            return "", "", "", "", ""
        raw = _srv._parse_transcript_raw(cid, tpath)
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
            head_ok, head_items, _ = _srv._fetch_ls_conversations_head(page_size=12, timeout=4.0)
            if head_ok:
                now_ts = time.time()
                out: list[dict[str, Any]] = []
                with _srv._LS_ITEM_LOCK:
                    for it in head_items:
                        cid = str(it.get("id") or "").strip()
                        if not cid:
                            continue
                        ann = it.get("annotations") or {}
                        st = it.get("state") or {}
                        if ann.get("archived"):
                            continue
                        title = (ann.get("title") or "").strip() or (st.get("summary") or "").strip() or _srv._CONV_TITLE_CACHE.get(cid, "") or cid[:8]
                        rs = str(st.get("runState") or "RUN_STATE_IDLE")
                        _srv._LS_ITEM_CACHE[cid] = (now_ts, it)
                        if title and title != cid[:8]:
                            _srv._CONV_TITLE_CACHE[cid] = title
                        out.append({"id": cid, "title": title, "run_state": rs})
                with _srv._RUN_STATE_LOCK:
                    for item in out:
                        _srv._RUN_STATE_CACHE[item["id"]] = (now_ts, item["run_state"])
                return out
            return _srv.list_conversations(limit=12, include_archived=False)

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
                            tpath = _srv.resolve_transcript(cid)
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
                            tpath = _srv.resolve_transcript(cid)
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
