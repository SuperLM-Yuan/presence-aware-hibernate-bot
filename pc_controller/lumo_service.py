# -*- coding: utf-8 -*-
"""
Lumo (咯莫) v2.0 现代桌面应用统一后台服务层 (Headless Backend Service)
--------------------------------------------------------------------
100% 复用既有核心模块（TriLinkManager / AiVoiceGateway / MemoryGraphStore /
WhitelistScreenGuard / DualTrackComputerController / DisplayController），
彻底解耦 Tkinter，向现代 WebView2 前端提供统一的状态快照、指令执行与 SSE 实时事件流。
"""

from __future__ import annotations

import base64
from llm_thinking import apply_no_thinking, set_disable_thinking
import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from ai_gateway import (
    AI_PRESETS,
    AiVoiceGateway,
    DEFAULT_TTS_PROVIDER,
    TTS_PROVIDERS,
    TTS_VOICES,
    find_same_subnet_local_ip,
    get_provider_defaults,
    get_provider_voices,
)
from computer_use import (
    ControlAction,
    DualTrackComputerController,
    detect_gpu_accel_status,
)
from deskbot_pc import (
    APP_DIR,
    APP_NAME,
    CONFIG_PATH,
    DisplayController,
    ES_DISPLAY_REQUIRED,
    ES_SYSTEM_REQUIRED,
    INPUT,
    MONITOR_OFF,
    MONITOR_ON,
    MOUSEEVENTF_MOVE,
    MOUSEINPUT,
    REG_RUN_KEY,
    SC_MONITORPOWER,
    TriLinkManager,
    WM_SYSCOMMAND,
    deskbot_key,
    get_autostart_enabled,
    get_pc_idle_seconds,
    kernel32,
    load_config,
    robot_from_packet,
    save_config,
    user32,
)
import winreg
from ambient_observer import AmbientScreenObserver
from memory_graph import MEMORY_CATEGORIES, MemoryGraphStore, parse_chinese_reminder
from screen_guard import DEFAULT_SCREEN_WHITELIST, WhitelistScreenGuard

HWND_BROADCAST = 0xFFFF


def set_lumo_autostart_enabled(enable: bool):
    """写入/移除 Windows 当前用户开机自启（打包 exe 直接启动 Lumo.exe --minimized）。"""
    if getattr(sys, "frozen", False):
        cmd = f'"{os.path.abspath(sys.executable)}" --minimized'
    else:
        entry = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lumo_desktop.py")
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if not os.path.exists(pyw):
            pyw = sys.executable
        cmd = f'"{pyw}" "{entry}" --minimized'
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enable:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


class HeadlessDisplayController(DisplayController):
    """无主窗口 Tkinter 依赖的多屏 DDC/CI 与安全极黑息屏控制器。"""

    def __init__(self, log_fn: Callable[[str], None]):
        super().__init__(root=None, log_fn=log_fn, post_ui_fn=lambda fn: fn())
        self._blank_stop_ev = threading.Event()
        self._blank_thread: Optional[threading.Thread] = None

    def _show_blackout(self):
        if self._blank_thread is not None and self._blank_thread.is_alive():
            return
        self._blank_stop_ev.clear()

        def _tk_blackout():
            try:
                import tkinter as tk
                r = tk.Tk()
                vx = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
                vy = user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
                vw = user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
                vh = user32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
                r.overrideredirect(True)
                r.configure(bg="black")
                r.attributes("-topmost", True)
                r.geometry(f"{vw}x{vh}+{vx}+{vy}")
                r.config(cursor="none")

                def _wake(_e=None):
                    self._blank_stop_ev.set()
                    threading.Thread(
                        target=self.wake_and_restore,
                        args=("键鼠点击唤醒",),
                        daemon=True,
                    ).start()

                r.bind("<Key>", _wake)
                r.bind("<Button>", _wake)
                r.focus_force()

                def _poll():
                    if self._blank_stop_ev.is_set():
                        try:
                            r.destroy()
                        except Exception:
                            pass
                        return
                    r.after(120, _poll)

                r.after(120, _poll)
                r.mainloop()
            except Exception:
                pass

        self._blank_thread = threading.Thread(target=_tk_blackout, daemon=True, name="lumo_blackout")
        self._blank_thread.start()

    def _hide_blackout(self):
        self._blank_stop_ev.set()

    def turn_off_monitors(self):
        if self.is_screen_off:
            return
        if not self.is_dimmed:
            self.dim_monitors(0)
        self.is_screen_off = True
        if self.off_mode == "safe_black":
            self.log("[控屏] 离开超阈值 → 启用【安全极黑模式】(双屏0%亮度+纯黑幕布)")
            self._show_blackout()
        else:
            self.log("[控屏] 离开超阈值 → 单次发送【硬件断电息屏】")
            time.sleep(0.35)
            user32.PostMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, MONITOR_OFF)

    def wake_and_restore(self, reason="检测到人脸"):
        if not (self.is_dimmed or self.is_screen_off):
            return
        was_hw_off = self.is_screen_off and (self.off_mode == "hw_power_off")
        self.is_screen_off = False
        self.is_dimmed = False
        self._hide_blackout()
        if was_hw_off:
            self.log(f"[控屏] {reason} → 唤醒硬件显示器...")
            kernel32.SetThreadExecutionState(ES_DISPLAY_REQUIRED | ES_SYSTEM_REQUIRED)
            for dx in (1, -1):
                inp = INPUT()
                inp.type = 0
                inp.u.mi = MOUSEINPUT(dx, 0, 0, MOUSEEVENTF_MOVE, 0, None)
                user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
                time.sleep(0.03)
            user32.PostMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, MONITOR_ON)
            time.sleep(1.5)
        else:
            self.log(f"[控屏] {reason} → 立即恢复双屏亮度")
        if self.saved_brightness:
            res = self.set_all_brightness(self.saved_brightness)
            self.log(f"[控屏] 已精准恢复原亮度 {self.saved_brightness} | {res}")
            self.saved_brightness.clear()


class LumoBackendService:
    """Lumo (咯莫) v2.0 现代桌面应用统一后端服务。"""

    def __init__(self, on_tray_state: Optional[Callable[[Tuple[int, int, int], str], None]] = None):
        self.on_tray_state = on_tray_state or (lambda _c, _t: None)
        self.cfg: Dict[str, Any] = load_config()
        set_disable_thinking(bool(self.cfg.get("ai_disable_thinking", True)))
        self._cfg_lock = threading.RLock()
        self._running = True

        # SSE 事件广播订阅者
        self._sse_lock = threading.RLock()
        self._sse_subs: List[queue.Queue] = []

        # 运行日志 / 对话记录 / 遥测缓存
        self._logs_lock = threading.RLock()
        self._logs: List[str] = []
        self._chats: List[Dict[str, str]] = []
        self._last_snapshot_b64: str = ""
        self._last_snapshot_ts: str = ""
        self._last_attention: Dict[str, Any] = {}
        self._ai_status_text: str = "等待设备连入 Wi-Fi / 手机热点..."
        self._ai_status_color: str = "muted"
        self._presence_text: str = "等待设备连接..."
        self._presence_state: str = "offline"
        self._gaze_now: int = 0
        self._monitors_info: List[Dict[str, Any]] = []
        self._vp_state: Dict[str, Any] = {"active": False}
        self._cuda_install_state: Dict[str, Any] = {"running": False, "status": ""}

        # 摄像头实时拉流
        self._cam_running = False
        self._cam_gen = 0
        self._cam_lock = threading.RLock()
        self._cam_frame_jpg: bytes = b""
        self._cam_fps: float = 0.0
        self._cam_res: str = ""
        self._last_ai_conn_flag: bool = False

        # 安全确认弹窗挂起队列 (WebView 内置 L2/L3 弹窗)
        self._confirm_lock = threading.RLock()
        self._pending_confirm: Optional[Dict[str, Any]] = None
        self._confirm_evt = threading.Event()
        self._confirm_result = False

        # 多设备注册表
        self._dev_lock = threading.RLock()
        self.devices: Dict[str, Dict[str, Any]] = {}
        self.wifi_connected_ids: set[str] = set()
        self.primary_id: str = str(self.cfg.get("active_id") or "")
        self._auto_ble_try_t: Dict[str, float] = {}
        self._auto_ble_off_timers: Dict[str, float] = {}
        self._saved_wifi_devs: Dict[str, Dict[str, Any]] = {}
        self._load_saved_devices()

        # 硬件控屏 & 三通道连接
        self.disp = HeadlessDisplayController(self.log)
        self.disp.off_mode = self.cfg.get("off_mode", "safe_black")
        self.paused = False

        self.link = TriLinkManager(
            on_message=self._on_device_message,
            on_status=self._on_link_status,
            log_fn=self.log,
            on_presence=self._on_robot_seen,
            on_ble=self._on_ble_device_found,
            on_ble_state=self._on_ble_state_change,
        )

        # AI 语音网关
        self.ai = AiVoiceGateway(
            get_cfg_fn=self._snapshot_cfg,
            on_log=self.log,
            on_status=self._on_ai_status,
            on_chat=self._on_ai_chat,
            on_snapshot=self._on_ai_snapshot,
            on_attention=self._on_ai_attention,
            on_voice_ready=self._on_ai_voice_ready,
        )

        # v2.0 公共大脑三大核心
        self.memory_store = MemoryGraphStore(
            db_path=os.path.join(APP_DIR, "lumo_memory.db"),
            on_log=self.log,
            on_reminder_due=self._on_reminder_due,
        )
        self.screen_guard = WhitelistScreenGuard(
            whitelist=list(self.cfg.get("screen_whitelist") or DEFAULT_SCREEN_WHITELIST),
            enabled=bool(self.cfg.get("screen_read_enabled", False)),
            allow_all=bool(self.cfg.get("screen_allow_all", False)),
            on_log=self.log,
        )
        self.computer_ctrl = DualTrackComputerController(
            screen_guard=self.screen_guard,
            cache_path=os.path.join(APP_DIR, "skill_cache.json"),
            get_cfg_fn=self._snapshot_cfg,
            confirm_fn=self._ask_confirm_via_webview,
            on_log=self.log,
        )
        self.computer_ctrl.set_policy(
            enabled=bool(self.cfg.get("computer_use_enabled", False)),
            allow_l2_auto=bool(self.cfg.get("computer_l2_auto", False)),
        )
        self.computer_ctrl.set_accel_policy(
            speculative_prewarm=bool(self.cfg.get("computer_prewarm_ocr", True)),
            gpu_ocr_enabled=bool(self.cfg.get("computer_gpu_ocr", False)),
            local_vlm_enabled=bool(self.cfg.get("computer_local_vlm_enabled", False)),
            local_vlm_model=str(self.cfg.get("computer_local_vlm_model", "") or ""),
            local_vlm_url=self._resolve_local_engine_url(self.cfg),
            visual_max_steps=max(4, min(25, int(self.cfg.get("computer_visual_max_steps", 12) or 12))),
        )
        self.ai.attach_v2_brain(
            memory_store=self.memory_store,
            screen_guard=self.screen_guard,
            computer_ctrl=self.computer_ctrl,
            on_memory_changed=lambda: self._emit("memory_changed", {}),
        )

        # 环境读屏感知器（四级漏斗：文档/消息自动沉淀记忆星图 & 待确认智能日程箱）
        self.ambient = AmbientScreenObserver(
            screen_guard=self.screen_guard,
            memory_store=self.memory_store,
            get_cfg_fn=self._snapshot_cfg,
            on_log=self.log,
            on_event=self._on_ambient_event,
            is_away_fn=lambda: bool(self.disp.is_dimmed or self.disp.is_screen_off),
            is_pc_busy_fn=lambda: bool(self.computer_ctrl.is_busy),
        )
        self.ambient.set_policy(
            enabled=bool(self.cfg.get("ambient_observe_enabled", False)),
            interval_sec=float(self.cfg.get("ambient_interval_sec", 5) or 5),
            auto_memory=bool(self.cfg.get("ambient_auto_memory", True)),
            reminder_mode=str(self.cfg.get("ambient_reminder_mode", "confirm") or "confirm"),
            voice_nudge=bool(self.cfg.get("ambient_voice_nudge", False)),
            vision_mode=str(self.cfg.get("ambient_vision_mode", "ocr_text") or "ocr_text"),
        )
        self.ai.attach_v2_brain(
            memory_store=self.memory_store,
            screen_guard=self.screen_guard,
            computer_ctrl=self.computer_ctrl,
            ambient_observer=self.ambient,
            on_memory_changed=lambda: self._emit("memory_changed", {}),
        )

        self._watchdog_thread: Optional[threading.Thread] = None

    # ---------------- 生命周期 ----------------
    def start(self):
        self.log(f"[系统] {APP_NAME} 现代桌面工作台已启动")
        self.link.start()
        self.ai.start()
        self.memory_store.start_scheduler()
        self.ambient.start()
        self._apply_saved_wifi_targets()
        self._watchdog_thread = threading.Thread(target=self._background_loop, daemon=True, name="lumo_bg_tick")
        self._watchdog_thread.start()
        threading.Thread(target=self.refresh_monitors, daemon=True).start()

    def stop(self):
        self._running = False
        self._cam_running = False
        try:
            self.ambient.stop()
        except Exception:
            pass
        try:
            self.disp._hide_blackout()
        except Exception:
            pass
        try:
            self.memory_store.stop_scheduler()
        except Exception:
            pass
        try:
            self.ai.stop()
        except Exception:
            pass
        try:
            self.link.stop()
        except Exception:
            pass

    # ---------------- SSE 实时广播 ----------------
    def subscribe_sse(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._sse_lock:
            self._sse_subs.append(q)
        return q

    def unsubscribe_sse(self, q: queue.Queue):
        with self._sse_lock:
            if q in self._sse_subs:
                self._sse_subs.remove(q)

    def _emit(self, event: str, data: Any):
        msg = (event, data)
        with self._sse_lock:
            dead = []
            for q in self._sse_subs:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(msg)
                    except Exception:
                        dead.append(q)
            for d in dead:
                if d in self._sse_subs:
                    self._sse_subs.remove(d)

    def log(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        with self._logs_lock:
            self._logs.append(line)
            if len(self._logs) > 600:
                self._logs = self._logs[-600:]
        self._emit("log", {"line": line})

    def _snapshot_cfg(self) -> Dict[str, Any]:
        with self._cfg_lock:
            return dict(self.cfg)

    def _persist_cfg(self):
        with self._cfg_lock:
            self.cfg["active_id"] = self.primary_id
            self.cfg["screen_whitelist"] = list(self.screen_guard.whitelist)
            self.cfg["devices"] = self._export_saved_devices()
            save_config(self.cfg)

    # ---------------- 配置与元数据 ----------------
    def get_metadata(self) -> Dict[str, Any]:
        presets = []
        for name, item in AI_PRESETS.items():
            if isinstance(item, dict):
                models = list(item.get("models") or [])
                def_m = str(item.get("model") or "")
                if def_m and def_m not in models:
                    models.insert(0, def_m)
                presets.append({
                    "name": name,
                    "url": item.get("base_url") or item.get("url") or "",
                    "default_model": def_m,
                    "models": models,
                })
            elif isinstance(item, (tuple, list)) and len(item) >= 2:
                models = list(item[1]) if isinstance(item[1], (list, tuple)) else [str(item[1])]
                presets.append({"name": name, "url": str(item[0]), "default_model": models[0] if models else "", "models": models})
        tts_provs = []
        for pid, label in TTS_PROVIDERS:
            voices = [{"id": vid, "label": vlbl} for vid, vlbl in get_provider_voices(pid)]
            defs = get_provider_defaults(pid)
            tts_provs.append({
                "id": pid,
                "label": label,
                "voices": voices,
                "defaults": defs,
            })
        return {
            "app_name": APP_NAME,
            "ai_presets": presets,
            "tts_providers": tts_provs,
            "asr_models": ["tiny", "base", "small", "medium"],
            "memory_categories": {
                k: {"label": v[0], "color": v[1]} for k, v in MEMORY_CATEGORIES.items()
            },
        }

    def get_state(self) -> Dict[str, Any]:
        cfg = self._snapshot_cfg()
        with self._logs_lock:
            logs_tail = list(self._logs[-160:])
            chats_tail = list(self._chats[-80:])
        return {
            "cfg": cfg,
            "autostart": get_autostart_enabled(),
            "paused": self.paused,
            "presence_text": self._presence_text,
            "presence_state": self._presence_state,
            "gaze_now": self._gaze_now,
            "ai_status_text": self._ai_status_text,
            "ai_status_color": self._ai_status_color,
            "ai_connected": bool(self.ai.connected),
            "devices": self.list_devices_snapshot(),
            "monitors": list(self._monitors_info),
            "usb_port": self.link.usb_port_name or self.link.preferred_port or "AUTO",
            "attention": dict(self._last_attention),
            "voiceprint": {
                "engine": self.ai.voiceprint.engine_label(),
                "enrolled": self.ai.voiceprint.is_enrolled(),
                "samples": self.ai.voiceprint.sample_count(),
                "wizard": dict(self._vp_state),
            },
            "snapshot_b64": self._last_snapshot_b64,
            "snapshot_ts": self._last_snapshot_ts,
            "cam_running": self._cam_running,
            "cam_fps": round(self._cam_fps, 1),
            "cam_res": self._cam_res,
            "screen_whitelist": list(self.screen_guard.whitelist),
            "skill_cache_count": self.computer_ctrl.cache_count(),
            "pending_confirm": self._pending_confirm,
            "cuda_install": dict(self._cuda_install_state),
            "ambient": self.ambient.get_snapshot(),
            "logs": logs_tail,
            "chats": chats_tail,
        }

    def update_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        old_asr = self.cfg.get("asr_model", "small")
        with self._cfg_lock:
            for k, v in patch.items():
                if k == "autostart":
                    set_lumo_autostart_enabled(bool(v))
                    continue
                if k == "paused":
                    self.paused = bool(v)
                    continue
                self.cfg[k] = v

            # 保存每个服务商独立的 API Key，切换供应商不丢 Key
            ai_preset = self.cfg.get("ai_preset", "")
            ai_key = str(self.cfg.get("ai_api_key") or "").strip()
            if ai_preset and ai_key:
                ak_map = dict(self.cfg.get("ai_provider_keys") or {})
                ak_map[ai_preset] = ai_key
                self.cfg["ai_provider_keys"] = ak_map

            tts_pid = self.cfg.get("tts_provider", DEFAULT_TTS_PROVIDER)
            tts_key = str(self.cfg.get("tts_api_key") or "").strip()
            if tts_pid and tts_key:
                tk_map = dict(self.cfg.get("tts_provider_keys") or {})
                tk_map[tts_pid] = tts_key
                self.cfg["tts_provider_keys"] = tk_map

            self.disp.off_mode = self.cfg.get("off_mode", "safe_black")

            wl = self.cfg.get("screen_whitelist")
            if isinstance(wl, str):
                wl = [x.strip().lower() for x in wl.split(",") if x.strip()]
            elif not isinstance(wl, list):
                wl = list(self.screen_guard.whitelist)
            self.cfg["screen_whitelist"] = wl
            cfg_snap = dict(self.cfg)

        set_disable_thinking(bool(cfg_snap.get("ai_disable_thinking", True)))

        # 所有子引擎策略同步全部在释放 _cfg_lock 之后执行，彻底杜绝任何回调重入死锁！
        self.screen_guard.set_policy(
            enabled=bool(cfg_snap.get("screen_read_enabled", False)),
            whitelist=list(cfg_snap.get("screen_whitelist") or []),
            allow_all=bool(cfg_snap.get("screen_allow_all", False)),
        )
        self.computer_ctrl.set_policy(
            enabled=bool(cfg_snap.get("computer_use_enabled", False)),
            allow_l2_auto=bool(cfg_snap.get("computer_l2_auto", False)),
        )
        self.computer_ctrl.set_accel_policy(
            speculative_prewarm=bool(cfg_snap.get("computer_prewarm_ocr", True)),
            gpu_ocr_enabled=bool(cfg_snap.get("computer_gpu_ocr", False)),
            local_vlm_enabled=bool(cfg_snap.get("computer_local_vlm_enabled", False)),
            local_vlm_model=str(cfg_snap.get("computer_local_vlm_model", "") or ""),
            local_vlm_url=self._resolve_local_engine_url(cfg_snap),
            visual_max_steps=max(4, min(25, int(cfg_snap.get("computer_visual_max_steps", 12) or 12))),
        )
        self.ambient.set_policy(
            enabled=bool(cfg_snap.get("ambient_observe_enabled", False)),
            interval_sec=float(cfg_snap.get("ambient_interval_sec", 5) or 5),
            auto_memory=bool(cfg_snap.get("ambient_auto_memory", True)),
            reminder_mode=str(cfg_snap.get("ambient_reminder_mode", "confirm") or "confirm"),
            voice_nudge=bool(cfg_snap.get("ambient_voice_nudge", False)),
            vision_mode=str(cfg_snap.get("ambient_vision_mode", "ocr_text") or "ocr_text"),
        )

        self._persist_cfg()
        new_asr = self.cfg.get("asr_model", "small")
        if new_asr != old_asr:
            self.ai.reload_asr(new_asr)

        if any(k in patch for k in ("dim_sec", "off_sec", "min_bright")):
            self.sync_thresholds_to_devices()

        self._emit("state_dirty", {"reason": "settings"})
        return {"ok": True, "cfg": self._snapshot_cfg()}

    # ---------------- 设备管理 / Wi-Fi / BLE / 控屏 ----------------
    def _load_saved_devices(self):
        for item in (self.cfg.get("devices") or []):
            if not isinstance(item, dict):
                continue
            did = str(item.get("id") or "").strip()
            if not did:
                continue
            self.devices[did] = {
                "id": did,
                "name": str(item.get("name") or did),
                "alias": str(item.get("note") or item.get("alias") or ""),
                "ip": str(item.get("ip") or ""),
                "ble_addr": str(item.get("ble_address") or item.get("ble_addr") or ""),
                "wifi_ssid": str(item.get("ssid") or item.get("wifi_ssid") or ""),
                "last_seen": 0.0,
                "ble_seen": 0.0,
                "online_wifi": False,
                "ble_connected": False,
                "state": "",
                "faces": 0,
                "occ": 0,
                "look": 0,
                "wifi_diag": "",
            }
            if item.get("ip"):
                self._saved_wifi_devs[did] = self.devices[did]

    def _export_saved_devices(self) -> List[Dict[str, str]]:
        out = []
        with self._dev_lock:
            for d in self.devices.values():
                out.append({
                    "id": d["id"],
                    "name": d.get("name") or d["id"],
                    "note": d.get("alias") or "",
                    "alias": d.get("alias") or "",
                    "ip": d.get("ip") or "",
                    "ble_address": d.get("ble_addr") or "",
                    "ssid": d.get("wifi_ssid") or "",
                })
        return out

    def _apply_saved_wifi_targets(self):
        ips = []
        with self._dev_lock:
            for did, d in self.devices.items():
                ip = d.get("ip") or ""
                if ip and ip != "0.0.0.0":
                    ips.append(ip)
                    if not self.primary_id:
                        self.primary_id = did
        if ips:
            self.link.set_probe_ips(ips)
        self._refresh_wifi_routes()

    def list_devices_snapshot(self) -> List[Dict[str, Any]]:
        now = time.time()
        out = []
        with self._dev_lock:
            for did, d in self.devices.items():
                wifi_live = (now - float(d.get("last_seen", 0.0))) < 12.0 and bool(d.get("ip"))
                tcp_live = bool(d.get("ip")) and self.ai.is_tcp_alive(d["ip"])
                ble_live = self.link.is_ble_connected(did)
                if wifi_live or tcp_live:
                    status = "已连接 Wi-Fi"
                elif ble_live:
                    status = "已连接蓝牙"
                elif (now - float(d.get("ble_seen", 0.0))) < 25.0:
                    status = "蓝牙可发现"
                else:
                    status = "离线"
                out.append({
                    "id": did,
                    "name": d.get("name") or did,
                    "alias": d.get("alias") or "",
                    "ip": d.get("ip") or "",
                    "ble_addr": d.get("ble_addr") or "",
                    "wifi_ssid": d.get("wifi_ssid") or "",
                    "status": status,
                    "wifi_live": wifi_live or tcp_live,
                    "ble_live": ble_live,
                    "is_primary": (did == self.primary_id),
                    "wifi_diag": d.get("wifi_diag") or "",
                })
        out.sort(key=lambda x: (0 if x["is_primary"] else 1, 0 if x["wifi_live"] else (1 if x["ble_live"] else 2), x["name"]))
        return out

    def _refresh_wifi_routes(self):
        mode = self.cfg.get("conn_mode", "single")
        now = time.time()
        peers = {}
        ai_targets = {}
        prim_ip = ""
        with self._dev_lock:
            for did, d in self.devices.items():
                ip = d.get("ip") or ""
                if not ip or ip == "0.0.0.0":
                    continue
                if mode == "multi" or did == self.primary_id or not self.primary_id:
                    peers[did] = ip
                    wifi_fresh = (now - float(d.get("last_seen") or 0.0)) <= 12.0
                    if wifi_fresh or find_same_subnet_local_ip(ip):
                        ai_targets[ip] = d.get("name") or did
                        if did == self.primary_id or not prim_ip:
                            prim_ip = ip
        self.link.set_wifi_peers(peers)
        sig = (tuple(sorted(ai_targets.items())), prim_ip)
        if getattr(self, "_last_ai_route_sig", None) != sig:
            self._last_ai_route_sig = sig
            self.ai.set_targets(ai_targets, primary_ip=prim_ip)

    def connect_device(self, dev_id: str) -> Dict[str, Any]:
        with self._dev_lock:
            d = self.devices.get(dev_id)
            if not d:
                return {"ok": False, "error": "未找到该设备"}
            self.primary_id = dev_id
            ip = d.get("ip") or ""
            ble_addr = d.get("ble_addr") or ""
            name = d.get("name") or dev_id
        self._persist_cfg()
        self._refresh_wifi_routes()
        if not ip and ble_addr:
            self.link.connect_ble(dev_id, ble_addr, name)
        self._emit("devices", self.list_devices_snapshot())
        return {"ok": True}

    def toggle_ble(self, dev_id: str) -> Dict[str, Any]:
        with self._dev_lock:
            d = self.devices.get(dev_id)
            if not d:
                return {"ok": False, "error": "未找到设备"}
            addr = d.get("ble_addr") or ""
            name = d.get("name") or dev_id
        if self.link.is_ble_connected(dev_id):
            self.link.disconnect_ble(dev_id)
        else:
            if not addr:
                return {"ok": False, "error": "该设备暂无蓝牙地址，请先点击扫描蓝牙"}
            self.link.connect_ble(dev_id, addr, name)
        return {"ok": True}

    def disconnect_device(self, dev_id: str) -> Dict[str, Any]:
        if self.link.is_ble_connected(dev_id):
            self.link.disconnect_ble(dev_id)
        with self._dev_lock:
            if self.primary_id == dev_id:
                self.primary_id = ""
        self._refresh_wifi_routes()
        self._emit("devices", self.list_devices_snapshot())
        return {"ok": True}

    def add_manual_device(self, ip: str, name: str = "") -> Dict[str, Any]:
        ip = ip.strip()
        if not ip:
            return {"ok": False, "error": "请输入设备 IP"}
        did = deskbot_key(name or f"DeskBot-{ip.split('.')[-1]}", ip)
        with self._dev_lock:
            self.devices[did] = {
                "id": did,
                "name": name.strip() or f"DeskBot ({ip})",
                "alias": "",
                "ip": ip,
                "ble_addr": "",
                "wifi_ssid": "",
                "last_seen": 0.0,
                "ble_seen": 0.0,
                "online_wifi": False,
                "ble_connected": False,
                "wifi_diag": "",
            }
            self.primary_id = did
        self._persist_cfg()
        self.link.set_probe_ips([ip])
        self._refresh_wifi_routes()
        self._emit("devices", self.list_devices_snapshot())
        return {"ok": True, "id": did}

    def rename_device(self, dev_id: str, alias: str) -> Dict[str, Any]:
        with self._dev_lock:
            if dev_id in self.devices:
                self.devices[dev_id]["alias"] = alias.strip()
        self._persist_cfg()
        self._emit("devices", self.list_devices_snapshot())
        return {"ok": True}

    def delete_device(self, dev_id: str) -> Dict[str, Any]:
        self.disconnect_device(dev_id)
        with self._dev_lock:
            self.devices.pop(dev_id, None)
        self._persist_cfg()
        self._emit("devices", self.list_devices_snapshot())
        return {"ok": True}

    def push_wifi(self, dev_id: str, ssid: str, password: str) -> Dict[str, Any]:
        ssid = ssid.strip()
        if not ssid:
            return {"ok": False, "error": "请先填写 2.4GHz Wi-Fi 名称"}
        with self._cfg_lock:
            self.cfg["wifi_ssid"] = ssid
        self._persist_cfg()

        target_id = dev_id or self.primary_id
        with self._dev_lock:
            d = self.devices.get(target_id) if target_id else (next(iter(self.devices.values()), None))
            if not d:
                return {"ok": False, "error": "当前未发现任何机器人设备，请先扫描蓝牙"}
            did = d["id"]
            addr = d.get("ble_addr") or ""
            name = d.get("name") or did

        def _bg():
            if not self.link.is_ble_connected(did) and addr:
                self.log(f"[配网] 先连接 {name} 蓝牙保底通道再下发 Wi-Fi…")
                self.link.connect_ble(did, addr, name)
                dl = time.time() + 8.0
                while time.time() < dl and not self.link.is_ble_connected(did):
                    time.sleep(0.25)
            ch = self.link.send_json_to(did, {"cmd": "set_wifi", "ssid": ssid, "pass": password}, prefer_ble=True)
            if ch:
                self.log(f"[配网] 已通过 {ch} 向 {name} 下发 Wi-Fi「{ssid}」")
            elif addr:
                self.link.provision_over_ble(ssid, password, target_address=addr, target_name=name)
            else:
                self.log(f"[配网] 未能连接到 {name}，请确认设备已开机且蓝牙在附近")

        threading.Thread(target=_bg, daemon=True).start()
        return {"ok": True}

    def set_device_mode(self, dev_id: str, usb_mode: int) -> Dict[str, Any]:
        tid = dev_id or self.primary_id
        ch = self.link.send_json_to(tid, {"cmd": "set_mode", "usb": int(usb_mode)})
        if not ch:
            ch = "ALL" if self.link.send_json_all({"cmd": "set_mode", "usb": int(usb_mode)}) > 0 else ""
        if ch:
            self.log(f"[指令] 已切换设备 → {'纯USB有线(关屏)' if usb_mode else '亮屏Wi-Fi+BLE'}（设备将自动重启）")
            return {"ok": True}
        return {"ok": False, "error": "尚未连接到设备，也可长按板子 BOOT 键 3 秒切换"}

    def calibrate_empty_seat(self, dev_id: str = "") -> Dict[str, Any]:
        tid = dev_id or self.primary_id
        if getattr(self, "_calib_running", False):
            return {"ok": False, "error": "正在倒计时采集空座背景，请稍候…"}
        self._calib_running = True
        self.log("[空座背景] 请在 5 秒内暂时离开座位，正在倒计时采集空座位背景…")
        self._emit("toast", {"title": "📷 准备采集空座背景", "message": "请在 5 秒内暂时离开座位，完成后会语音/弹窗提示"})

        def _worker():
            try:
                for sec in (5, 4, 3, 2, 1):
                    if not self._running:
                        return
                    if sec in (5, 3, 1):
                        self.log(f"[空座背景] 倒计时 {sec} 秒…")
                    time.sleep(1.0)
                # 固件 link_manager.cpp 识别的精确指令名是 "calib_bg"
                ch = self.link.send_json_to(tid, {"cmd": "calib_bg"})
                if not ch:
                    ch = "ALL" if self.link.send_json_all({"cmd": "calib_bg"}) > 0 else ""
                if ch:
                    # 等待板端主循环完成抓帧并写入 NVS (~0.6s) 后再播报完成提示
                    time.sleep(0.6)
                    self.log("[空座背景] ✅ 空座位背景采集完成并已保存到板端！现在离座会自动倒计时调暗/息屏。")
                    self._emit("toast", {"title": "✅ 空座背景采集完成", "message": "可以回来坐下啦！现在离座会自动倒计时调暗与息屏"})
                    try:
                        self.ai.speak_proactive(
                            "空座位背景采集完成啦，现在可以回来坐下咯。",
                            icon="📷",
                            open_followup_sec=0.0,
                        )
                    except Exception:
                        pass
                else:
                    self.log("[空座背景] ❌ 采集失败：尚未连接到设备")
                    self._emit("toast", {"title": "采集失败", "message": "尚未连接到设备，请先确认 Wi-Fi 或蓝牙在线"})
            finally:
                self._calib_running = False

        threading.Thread(target=_worker, daemon=True, name="lumo_calib_bg").start()
        return {"ok": True}

    def sync_thresholds_to_devices(self):
        cfg = self._snapshot_cfg()
        # 固件 link_manager.cpp 通过 "pc" 对象读取 dim_s / off_s / time / date
        payload = {
            "pc": {
                "dim_s": max(5, int(cfg.get("dim_sec", 30) or 30)),
                "off_s": max(15, int(cfg.get("off_sec", 120) or 120)),
                "time": time.strftime("%H:%M"),
                "date": time.strftime("%m-%d"),
            }
        }
        self.link.send_json_all(payload)

    def refresh_monitors(self) -> List[Dict[str, Any]]:
        try:
            self._monitors_info = self.disp.get_all_brightness()
            self._emit("monitors", self._monitors_info)
        except Exception:
            pass
        return list(self._monitors_info)

    def display_action(self, action: str) -> Dict[str, Any]:
        cfg = self._snapshot_cfg()
        if action == "refresh":
            return {"ok": True, "monitors": self.refresh_monitors()}
        if action == "dim":
            self.disp.dim_monitors(int(cfg.get("min_bright", 0)))
            self.refresh_monitors()
            return {"ok": True}
        if action == "off":
            threading.Thread(target=self.disp.turn_off_monitors, daemon=True).start()
            return {"ok": True}
        if action == "wake":
            if self.disp.is_dimmed or self.disp.is_screen_off:
                self.disp.wake_and_restore("手动恢复原亮度")
            else:
                # 兜底：若上次异常退出导致显示器停留在 0%，手动点“恢复原亮度”仍可直接拉回舒适亮度
                mons = self.disp.get_all_brightness()
                if any(m.get("ok") and int(m.get("cur", 100)) <= 5 for m in mons):
                    res = self.disp.set_all_brightness({m["idx"]: 75 for m in mons if m.get("ok")})
                    self.log(f"[控屏] 手动兜底恢复显示器亮度至 75% | {res}")
            self.refresh_monitors()
            return {"ok": True}
        return {"ok": False, "error": f"未知操作 {action}"}

    # ---------------- 设备回调处理 ----------------
    def _on_robot_seen(self, msg: dict, source_ip: str, from_udp: bool = True):
        info = robot_from_packet(msg, source_ip)
        if not info:
            return
        dev_id = deskbot_key(info["name"], info["id"])
        ip = info["ip"]
        now = time.time()
        ip_changed = False
        was_online = False
        with self._dev_lock:
            d = self.devices.setdefault(dev_id, {
                "id": dev_id, "name": info["name"] or dev_id, "alias": "", "ip": "", "ble_addr": "",
                "wifi_ssid": "", "last_seen": 0.0, "ble_seen": 0.0, "online_wifi": False,
                "ble_connected": False, "wifi_diag": "",
            })
            was_online = (now - float(d.get("last_seen") or 0.0)) <= 12.0
            if info["name"]:
                d["name"] = info["name"]
            if info["ssid"]:
                d["wifi_ssid"] = info["ssid"]
            if ip and ip != "0.0.0.0":
                ip_changed = (d.get("ip") != ip)
                d["ip"] = ip
                if from_udp:
                    d["last_seen"] = now
                    d["online_wifi"] = True
            if not self.primary_id:
                self.primary_id = dev_id
            dev_name = d["name"]
            ssid_s = d.get("wifi_ssid") or ""

        if from_udp and (not was_online or ip_changed):
            self.log(f"[Wi-Fi发现] {dev_name}  {ip}" + (f" ({ssid_s})" if ssid_s else ""))
            self._persist_cfg()
            self._refresh_wifi_routes()
            self.sync_thresholds_to_devices()
            self._emit("devices", self.list_devices_snapshot())
        elif (not from_udp) and ip and ip != "0.0.0.0" and int(msg.get("wst", 2)) == 2 and find_same_subnet_local_ip(ip):
            # 蓝牙上报板子已拿到同网段 IP -> 立刻拉起出站 TCP 19528 与定向 UDP 探测
            self.link.set_probe_ips([ip])
            self._refresh_wifi_routes()
            self._emit("devices", self.list_devices_snapshot())

    def _on_device_message(self, dev_id: str, msg: dict, source: str):
        if not isinstance(msg, dict):
            return
        evt = str(msg.get("event") or "")
        if not evt or evt == "announce":
            return
        now = time.time()
        is_ble = str(source or "").startswith("BLE")
        ip = str(msg.get("ip") or "").strip()
        ssid = str(msg.get("ssid") or "").strip()
        with self._dev_lock:
            d = self.devices.setdefault(dev_id, {
                "id": dev_id, "name": str(msg.get("name") or dev_id), "alias": "", "ip": "", "ble_addr": "",
                "wifi_ssid": "", "last_seen": 0.0, "ble_seen": 0.0, "online_wifi": False,
                "ble_connected": False, "wifi_diag": "",
            })
            if msg.get("name"):
                d["name"] = str(msg.get("name"))
            if ip and ip != "0.0.0.0":
                d["ip"] = ip
                if not is_ble:
                    d["last_seen"] = now
                    d["online_wifi"] = True
            if ssid:
                d["wifi_ssid"] = ssid
            if msg.get("wd"):
                wd = str(msg.get("wd"))
                if d.get("wifi_diag") != wd:
                    d["wifi_diag"] = wd
                    self.log(f"[设备Wi-Fi诊断][{d['name']}] {wd}")
            if not self.primary_id:
                self.primary_id = dev_id
            dev_name = d["name"]
            dev_ip = d.get("ip") or ip
            dev_ssid = d.get("wifi_ssid") or ssid

        if dev_ip and dev_ip != "0.0.0.0":
            # 若板端心跳（哪怕经蓝牙）回报已连网(wst==2)且与电脑同网段，但语音通道尚未拉起 -> 立刻刷新路由直连 TCP 19528
            if int(msg.get("wst", 2 if not is_ble else 0)) == 2 and not self.ai.is_tcp_alive(dev_ip):
                if find_same_subnet_local_ip(dev_ip) and (now - getattr(self, "_last_route_kick_t", 0.0)) > 3.0:
                    self._last_route_kick_t = now
                    self.link.set_probe_ips([dev_ip])
                    self._refresh_wifi_routes()

        # 麦克风电平周期日志
        rms = int(msg.get("rms") or 0)
        if msg.get("mic") is not None:
            self._rms_peak = max(rms, getattr(self, "_rms_peak", 0))
            if now - getattr(self, "_rms_log_t", 0.0) > 12.0:
                self._rms_log_t = now
                self.log(f"[语音][{dev_name}] 麦克风电平正常 峰值={self._rms_peak} 当前={rms}（说话一般 >400 触发 LISTENING）")
                self._rms_peak = 0

        # 实时注视度同步（固件真实字段名: look / look_pk / fa）
        faces = int(msg.get("faces", 0))
        occ = int(msg.get("occ", 0))
        look = int(msg.get("look", 0))
        look_pk = int(msg.get("look_pk", look))
        face_area = int(msg.get("fa", msg.get("face_area", 0)))
        self._gaze_now = look
        if dev_ip and ("look" in msg or "look_pk" in msg):
            try:
                self.ai.update_gaze_from_heartbeat(
                    dev_ip,
                    look_now=look,
                    look_peak=look_pk,
                    face_cnt=faces,
                    face_area=face_area,
                )
            except Exception:
                pass

        # 更新顶部在座遥测条
        away = int(msg.get("away_s", msg.get("away", 0)))
        self._presence_state = evt
        state_cn = {"present": "在座", "wake": "在座", "dim": "离开调暗", "off": "离开息屏"}.get(evt, evt)
        self._presence_text = (
            f"[{dev_name}] {state_cn} · 人脸:{faces} · 占座:{occ}% · 注视:{look}% · "
            f"离开:{away}s" + (f" · IP:{dev_ip}" if dev_ip else "") + (f" ({dev_ssid})" if dev_ssid else "")
        )
        self._emit("presence", {
            "text": self._presence_text,
            "state": evt,
            "faces": faces,
            "occ": occ,
            "look": look,
            "look_pk": look_pk,
            "away": away,
        })

        # 自动控屏触发
        if not self.paused:
            cfg = self._snapshot_cfg()
            if evt == "dim":
                if not (cfg.get("guard_input", True) and get_pc_idle_seconds() < 20.0):
                    self.disp.dim_monitors(int(cfg.get("min_bright", 0)))
                    self.on_tray_state((255, 180, 60), f"{APP_NAME} - 已调暗")
                    self.refresh_monitors()
            elif evt == "off":
                if not (cfg.get("guard_input", True) and get_pc_idle_seconds() < 20.0):
                    threading.Thread(target=self.disp.turn_off_monitors, daemon=True).start()
                    self.on_tray_state((120, 130, 140), f"{APP_NAME} - 已息屏")
            elif evt in ("present", "wake"):
                if self.disp.is_dimmed or self.disp.is_screen_off:
                    self.disp.wake_and_restore("设备感知回到座位")
                    self.on_tray_state((42, 111, 81), f"{APP_NAME} - 在座")
                    threading.Timer(0.8, self.refresh_monitors).start()
                    # 离座回座简报：若离开期间环境读屏捕获到重要消息/待办，先用隐私安全的温和引子提示，详情等用户追问再展开
                    digest = self.ambient.pop_away_digest()
                    if digest:
                        brief = "；".join(f"{x['app']}({x['summary']})" for x in digest[:3])
                        self.log(f"[回座简报] 离开期间捕获 {len(digest)} 条动态：{brief}")
                        self._emit("toast", {"title": "✨ 欢迎回来 · 离座简报", "message": brief})
                        if self.ambient.voice_nudge:
                            ctx_lines = [
                                f"- 触发事件：用户刚才离座期间捕获到 {len(digest)} 条电脑屏幕重要动态",
                                *[f"- [{x['time']}] {x['app']}: {x['summary']}" for x in digest[:5]],
                            ]
                            self.ai.speak_proactive(
                                f"欢迎回来，你刚才离开时收到 {len(digest)} 条重要动态哦，要我给你讲一下详情吗？",
                                context_note="\n".join(ctx_lines),
                                icon="✨",
                                open_followup_sec=30.0,
                            )

    def _on_link_status(self):
        self._emit("devices", self.list_devices_snapshot())

    def _on_ble_device_found(self, name: str, addr: str):
        did = deskbot_key(name, addr)
        now = time.time()
        need_auto_ble = False
        with self._dev_lock:
            d = self.devices.setdefault(did, {
                "id": did, "name": name, "alias": "", "ip": "", "ble_addr": addr,
                "wifi_ssid": "", "last_seen": 0.0, "ble_seen": now, "online_wifi": False,
                "ble_connected": False, "wifi_diag": "",
            })
            d["ble_addr"] = addr
            d["ble_seen"] = now
            wifi_ok = (now - float(d.get("last_seen", 0.0))) < 12.0 or (bool(d.get("ip")) and self.ai.is_tcp_alive(d["ip"]))
            if not wifi_ok and not self.link.is_ble_connected(did) and (did == self.primary_id or not self.primary_id):
                if now - self._auto_ble_try_t.get(did, 0.0) > 15.0:
                    self._auto_ble_try_t[did] = now
                    need_auto_ble = True
        if need_auto_ble:
            self.log(f"[自动蓝牙] {name} 当前未同网在线，自动连接蓝牙保底通道…")
            self.link.connect_ble(did, addr, name)
        self._emit("devices", self.list_devices_snapshot())

    def _on_ble_state_change(self, dev_id: str, connected: bool):
        with self._dev_lock:
            if dev_id in self.devices:
                self.devices[dev_id]["ble_connected"] = connected
        self._emit("devices", self.list_devices_snapshot())

    # ---------------- AI 语音 / 声纹 / 抓拍 / 实时眼 ----------------
    def _on_ai_status(self, text: str, color: str):
        self._ai_status_text = text
        self._ai_status_color = color
        conn_now = bool(self.ai.connected)
        self._emit("ai_status", {"text": text, "color": color, "connected": conn_now})
        if conn_now != getattr(self, "_last_ai_conn_flag", False):
            self._last_ai_conn_flag = conn_now
            self._emit("devices", self.list_devices_snapshot())

    def _on_ai_chat(self, role: str, text: str):
        item = {"role": role, "ts": time.strftime("%H:%M:%S"), "text": text}
        with self._logs_lock:
            self._chats.append(item)
            if len(self._chats) > 200:
                self._chats = self._chats[-200:]
        self._emit("chat", item)

    def _on_ai_snapshot(self, jpg_bytes: bytes):
        if jpg_bytes:
            self._last_snapshot_b64 = base64.b64encode(jpg_bytes).decode("ascii")
            self._last_snapshot_ts = time.strftime("%H:%M:%S")
            self._emit("snapshot", {"b64": self._last_snapshot_b64, "ts": self._last_snapshot_ts, "kb": round(len(jpg_bytes) / 1024.0, 1)})

    def _on_ai_attention(self, info: dict):
        self._last_attention = dict(info or {})
        self._emit("attention", self._last_attention)

    def _on_ai_voice_ready(self, ip: str, ready: bool):
        to_disc = []
        if ready:
            with self._dev_lock:
                for did, d in self.devices.items():
                    if d.get("ip") == ip:
                        d["last_seen"] = time.time()
                        d["online_wifi"] = True
                        to_disc.append((did, d["name"]))
        for did, name in to_disc:
            if self.link.is_ble_connected(did):
                self.log(f"[连接] {name} 已确认同 Wi-Fi 与语音通道稳定，自动断开蓝牙保底")
                self.link.disconnect_ble(did)
        self._emit("devices", self.list_devices_snapshot())

    def start_voiceprint_enroll(self, target_samples: int = 3, append: bool = False) -> Dict[str, Any]:
        # 立刻作废并清空进入向导前的残留对话与 TTS 队列，杜绝旧回复在录入第一句后抢话！
        self.ai.abort_pending_dialog()

        def _on_evt(info: dict):
            self._vp_state = {"active": True, **info}
            self._emit("vp_event", self._vp_state)

        self.ai.voiceprint.begin_enrollment(
            target_samples=target_samples,
            append=append,
            on_update=_on_evt,
        )
        self.ai.prewarm_enroll_tts()
        self._vp_state = {
            "active": True,
            "stage": "ready",
            "collected": 0,
            "target": target_samples,
            "append": append,
            "message": "请用平时自然的语气对着机器人说出第 1 句话…",
        }
        self._emit("vp_event", self._vp_state)
        return {"ok": True}

    def cancel_voiceprint_enroll(self) -> Dict[str, Any]:
        self.ai.voiceprint.cancel_enrollment()
        self._vp_state = {"active": False}
        self._emit("vp_event", self._vp_state)
        return {"ok": True}

    def clear_voiceprint(self) -> Dict[str, Any]:
        self.ai.voiceprint.clear_profile()
        self._emit("state_dirty", {"reason": "vp_clear"})
        return {"ok": True}

    def test_tts(self) -> Dict[str, Any]:
        self.ai.test_tts_async("你好呀，我是你的桌面伙伴咯莫，声音听起来还自然吗？")
        return {"ok": True}

    def _resolve_ai_endpoint(
        self,
        preset: str = "",
        base_url: str = "",
        api_key: str = "",
        model: str = "",
    ) -> Tuple[str, str, str, List[str]]:
        """解析前端当前未保存的 服务商 / URL / Key / Model 与预设兜底模型列表。"""
        cfg = self._snapshot_cfg()
        p_name = (preset or cfg.get("ai_preset") or "").strip()
        p_item = AI_PRESETS.get(p_name)
        preset_url = ""
        preset_models: List[str] = []
        if isinstance(p_item, dict):
            preset_url = str(p_item.get("base_url") or p_item.get("url") or "").strip()
            preset_models = list(p_item.get("models") or [])
            def_m = str(p_item.get("model") or "").strip()
            if def_m and def_m not in preset_models:
                preset_models.insert(0, def_m)
        elif isinstance(p_item, (tuple, list)) and len(p_item) >= 2:
            preset_url = str(p_item[0]).strip()
            preset_models = list(p_item[1]) if isinstance(p_item[1], (list, tuple)) else [str(p_item[1])]

        url = (base_url or preset_url or cfg.get("ai_base_url") or "").strip().rstrip("/")
        saved_keys = cfg.get("ai_provider_keys") or {}
        key = (api_key or saved_keys.get(p_name) or cfg.get("ai_api_key") or "").strip()
        mdl = (model or cfg.get("ai_model") or (preset_models[0] if preset_models else "")).strip()
        return url, key, mdl, preset_models

    def fetch_ai_models(self, preset: str = "", base_url: str = "", api_key: str = "") -> Dict[str, Any]:
        """根据当前服务商 Base URL 与 API Key 自动拉取远端可用模型列表（OpenAI /v1/models 兼容 + Ollama 兼容）。"""
        import requests

        url, key, _mdl, preset_models = self._resolve_ai_endpoint(preset=preset, base_url=base_url, api_key=api_key)
        if not url:
            return {"ok": False, "error": "请先选择大模型服务商或在高级设置填写接口 URL", "models": preset_models}
        is_local = any(h in url.lower() for h in ("127.0.0.1", "localhost", "0.0.0.0"))
        if not key and not is_local:
            return {"ok": False, "error": "请先填写 API Key", "models": preset_models}

        headers = {"Accept": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"

        t0 = time.perf_counter()
        models_url = f"{url}/models"
        try:
            resp = requests.get(models_url, headers=headers, timeout=10)
            ms = int((time.perf_counter() - t0) * 1000)
            if resp.status_code == 401 or resp.status_code == 403:
                return {"ok": False, "error": f"API Key 无效或无权限 (HTTP {resp.status_code})", "models": preset_models, "latency_ms": ms}
            if resp.status_code != 200:
                detail = (resp.text or "")[:120].replace("\n", " ").strip()
                return {"ok": False, "error": f"拉取模型列表失败 (HTTP {resp.status_code}){': ' + detail if detail else ''}", "models": preset_models, "latency_ms": ms}

            data = resp.json()
            raw_ids: List[str] = []
            if isinstance(data, dict):
                items = data.get("data") or data.get("models") or []
                for it in items:
                    if isinstance(it, dict):
                        mid = str(it.get("id") or it.get("name") or it.get("model") or "").strip()
                    else:
                        mid = str(it or "").strip()
                    if mid:
                        raw_ids.append(mid)
            elif isinstance(data, list):
                for it in data:
                    mid = str(it.get("id") if isinstance(it, dict) else it).strip()
                    if mid:
                        raw_ids.append(mid)

            # 去重并智能排序：预设推荐模型置顶，其后按视觉/对话常用模型优先 + 字母序
            seen = set()
            deduped: List[str] = []
            for m in raw_ids:
                if m not in seen:
                    seen.add(m)
                    deduped.append(m)

            if not deduped:
                return {"ok": False, "error": "接口返回了空的模型列表，保留默认预设模型", "models": preset_models, "latency_ms": ms}

            preset_set = {m: idx for idx, m in enumerate(preset_models)}
            priority_kws = ("vl", "vision", "flash", "plus", "max", "chat", "deepseek", "qwen", "glm-4", "gpt-4", "claude", "gemini")

            def _sort_key(mid: str):
                ml = mid.lower()
                if mid in preset_set:
                    return (0, preset_set[mid], ml)
                is_embed_audio = any(k in ml for k in ("embed", "rerank", "tts", "whisper", "asr", "moderation", "dall-e", "wanx", "flux", "cogview"))
                if is_embed_audio:
                    return (3, 0, ml)
                for pi, kw in enumerate(priority_kws):
                    if kw in ml:
                        return (1, pi, ml)
                return (2, 0, ml)

            deduped.sort(key=_sort_key)
            self.log(f"[AI配置] 已从 {url} 拉取到 {len(deduped)} 个可用模型 ({ms}ms)")
            return {
                "ok": True,
                "models": deduped,
                "count": len(deduped),
                "latency_ms": ms,
                "source": "remote",
            }
        except requests.exceptions.Timeout:
            return {"ok": False, "error": "拉取模型超时 (10s)，请检查网络或代理设置", "models": preset_models}
        except Exception as e:
            return {"ok": False, "error": f"无法连接接口：{type(e).__name__}", "models": preset_models}

    def test_ai_connection(self, preset: str = "", base_url: str = "", api_key: str = "", model: str = "") -> Dict[str, Any]:
        """发送轻量探针请求，实时测试当前服务的 Base URL + API Key + 模型是否真正可用并测量耗时。"""
        import requests

        url, key, mdl, _ = self._resolve_ai_endpoint(preset=preset, base_url=base_url, api_key=api_key, model=model)
        if not url:
            return {"ok": False, "error": "请先选择大模型服务商或在高级设置填写接口 URL"}
        is_local = any(h in url.lower() for h in ("127.0.0.1", "localhost", "0.0.0.0"))
        if not key and not is_local:
            return {"ok": False, "error": "请先填写 API Key"}
        if not mdl:
            return {"ok": False, "error": "请先选择或输入一个模型名称"}

        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        body: Dict[str, Any] = {
            "model": mdl,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 8,
            "temperature": 0.0,
        }
        apply_no_thinking(body, url, mdl)

        t0 = time.perf_counter()
        try:
            resp = requests.post(f"{url}/chat/completions", headers=headers, json=body, timeout=15)
            ms = int((time.perf_counter() - t0) * 1000)
            if resp.status_code == 200:
                reply_preview = ""
                try:
                    j = resp.json()
                    msg_obj = ((j.get("choices") or [{}])[0].get("message") or {})
                    reply_preview = str(msg_obj.get("content") or msg_obj.get("reasoning_content") or "").strip()[:32]
                except Exception:
                    pass
                ok_msg = f"连接成功 · {ms}ms · {mdl}"
                self.log(f"[AI配置] ✅ 连接测试通过: {ok_msg}" + (f" (回复: {reply_preview})" if reply_preview else ""))
                return {
                    "ok": True,
                    "latency_ms": ms,
                    "model": mdl,
                    "reply_preview": reply_preview,
                    "message": ok_msg,
                }
            err_body = ""
            try:
                ej = resp.json()
                err_obj = ej.get("error") if isinstance(ej, dict) else None
                if isinstance(err_obj, dict):
                    err_body = str(err_obj.get("message") or err_obj.get("code") or "")[:100]
                elif isinstance(err_obj, str):
                    err_body = err_obj[:100]
            except Exception:
                err_body = (resp.text or "")[:100].replace("\n", " ").strip()

            if resp.status_code in (401, 403):
                err_msg = f"API Key 无效或无权限 (HTTP {resp.status_code})"
            elif resp.status_code == 404:
                err_msg = f"模型「{mdl}」或接口路径不存在 (HTTP 404)"
            elif resp.status_code == 429:
                err_msg = f"配额不足或请求受限 (HTTP 429)"
            else:
                err_msg = f"接口返回异常 HTTP {resp.status_code}"
            if err_body:
                err_msg = f"{err_msg}：{err_body}"
            self.log(f"[AI配置] ❌ 连接测试失败 ({ms}ms): {err_msg}")
            return {"ok": False, "latency_ms": ms, "error": err_msg}
        except requests.exceptions.Timeout:
            return {"ok": False, "error": "连接超时 (15s)，请检查网络、代理或接口地址"}
        except Exception as e:
            return {"ok": False, "error": f"连接失败：{type(e).__name__}"}

    def trigger_snapshot(self) -> Dict[str, Any]:
        def _bg():
            jpg = self.ai.request_hd_snapshot(timeout=8.0)
            if jpg:
                self._on_ai_snapshot(jpg)
            else:
                self.log("[视觉] 抓拍超时，请确认设备已连入同 Wi-Fi")
        threading.Thread(target=_bg, daemon=True).start()
        return {"ok": True}

    def ask_manual_text(self, text: str, with_photo: bool = False) -> Dict[str, Any]:
        t = (text or "").strip()
        if not t:
            return {"ok": False, "error": "请输入内容"}
        threading.Thread(target=self.ai.ask_manual, args=(t, with_photo), daemon=True).start()
        return {"ok": True}

    # ---------------- 摄像头实时画面 ----------------
    def set_camera_stream(self, enabled: bool) -> Dict[str, Any]:
        with self._cam_lock:
            if enabled:
                if not self._cam_running:
                    self._cam_running = True
                    self._cam_gen += 1
                    gen = self._cam_gen
                    threading.Thread(target=self._camera_loop, args=(gen,), daemon=True, name="lumo_cam_stream").start()
            else:
                self._cam_running = False
                self._cam_gen += 1
                self._cam_fps = 0.0
            running_now = self._cam_running
        status_txt = "正在连接机器人镜头画面…" if running_now else "已停止实时预览"
        if running_now and not self.ai.connected:
            status_txt = "等待机器人连入同 Wi-Fi 语音视觉通道…"
        self._emit("cam_state", {"running": running_now, "status": status_txt})
        return {"ok": True, "running": running_now, "status": status_txt}

    def _camera_loop(self, gen: int):
        cnt = 0
        t0 = time.time()
        fail_streak = 0
        last_notice = ""
        target_interval = 0.25  # 上限 4 FPS，兼顾实时流畅与 ESP32-S3 Core0 Wi-Fi/语音稳定性
        while self._running and self._cam_running and self._cam_gen == gen:
            loop_t0 = time.time()
            yield_reason = self.ai.is_live_frame_yielding()
            if yield_reason:
                notice_map = {
                    "disconnected": "等待机器人连入同 Wi-Fi 通道…",
                    "speaking": "正在收音对话，镜头自动避让…",
                    "tts": "正在语音播报，镜头自动避让…",
                }
                msg = notice_map.get(yield_reason, "镜头暂缓中…")
                if msg != last_notice:
                    last_notice = msg
                    self._emit("cam_state", {"running": True, "status": msg, "yielding": True})
                time.sleep(0.5 if yield_reason == "disconnected" else 0.32)
                continue

            jpg = self.ai.request_live_frame(timeout=2.2)
            if not self._cam_running or self._cam_gen != gen:
                break
            if jpg and len(jpg) > 200:
                fail_streak = 0
                last_notice = ""
                with self._cam_lock:
                    self._cam_frame_jpg = jpg
                cnt += 1
                dt = time.time() - t0
                if dt >= 1.0:
                    self._cam_fps = cnt / dt
                    cnt = 0
                    t0 = time.time()
                elif self._cam_fps <= 0.0:
                    self._cam_fps = min(4.0, 1.0 / max(0.25, time.time() - loop_t0))
                self._emit("cam_frame", {"fps": round(self._cam_fps, 1), "kb": round(len(jpg) / 1024.0, 1)})
                rem = target_interval - (time.time() - loop_t0)
                if rem > 0.02:
                    time.sleep(rem)
            else:
                fail_streak += 1
                if fail_streak >= 3:
                    msg = "等待机器人镜头响应中（若正在识图或网络抖动会自动恢复）…"
                    if msg != last_notice:
                        last_notice = msg
                        self._emit("cam_state", {"running": True, "status": msg, "yielding": True})
                time.sleep(min(0.8, 0.28 + 0.12 * min(fail_streak, 4)))

    def get_latest_camera_jpeg(self) -> bytes:
        with self._cam_lock:
            return self._cam_frame_jpg

    # ---------------- 记忆星图与定时提醒 ----------------
    def get_memory_graph(self, query: str = "") -> Dict[str, Any]:
        nodes = self.memory_store.recall(query, top_k=60, min_score=0.05) if query.strip() else self.memory_store.list_memories(limit=60)
        edges = self.memory_store.list_edges(limit=160)
        reminders = self.memory_store.list_reminders(limit=40)
        return {
            "nodes": [
                {
                    "id": n.id,
                    "content": n.content,
                    "category": n.category,
                    "tags": list(n.tags),
                    "importance": n.importance,
                    "recall_count": n.recall_count,
                    "created_at": n.created_at,
                }
                for n in nodes
            ],
            "edges": [{"src": e.src_id, "dst": e.dst_id, "weight": e.weight} for e in edges],
            "reminders": [
                {
                    "id": r.id,
                    "content": r.content,
                    "due_str": r.due_str(),
                    "repeat_rule": r.repeat_rule,
                    "status": r.status,
                }
                for r in reminders
            ],
        }

    def add_memory(self, content: str, category: str = "note") -> Dict[str, Any]:
        c = (content or "").strip()
        if not c:
            return {"ok": False, "error": "内容不能为空"}
        node = self.memory_store.add_memory(c, category=category)
        self._emit("memory_changed", {})
        return {"ok": True, "id": node.id}

    def delete_memory(self, mem_id: int) -> Dict[str, Any]:
        ok = self.memory_store.delete_memory(int(mem_id))
        self._emit("memory_changed", {})
        return {"ok": ok}

    def add_reminder_nl(self, text: str) -> Dict[str, Any]:
        parsed = parse_chinese_reminder(text or "")
        if not parsed:
            return {"ok": False, "error": "未识别到明确时间，例如“10分钟后提醒我喝水”或“每天23:00提醒我睡觉”"}
        rem = self.memory_store.add_reminder(parsed.content, parsed.due_at, repeat_rule=parsed.repeat_rule)
        self._emit("memory_changed", {})
        return {"ok": True, "id": rem.id, "due": parsed.due_at, "content": parsed.content}

    def add_test_reminder(self) -> Dict[str, Any]:
        rem = self.memory_store.add_reminder("该喝口水休息一下眼睛啦", time.time() + 10.0, repeat_rule="once")
        self._emit("memory_changed", {})
        return {"ok": True, "id": rem.id}

    def delete_reminder(self, rem_id: int) -> Dict[str, Any]:
        ok = self.memory_store.delete_reminder(int(rem_id))
        self._emit("memory_changed", {})
        return {"ok": ok}

    def _on_reminder_due(self, item):
        self.ai.announce_reminder(item.content)
        self._emit("memory_changed", {})
        self._emit("toast", {"title": "⏰ 咯莫定时提醒", "message": item.content, "level": "orange"})

    # ---------------- 读屏、控电脑与 WebView 安全确认弹窗 ----------------
    def _ask_confirm_via_webview(self, action: ControlAction, timeout_sec: float = 25.0) -> bool:
        with self._confirm_lock:
            cid = uuid.uuid4().hex[:8]
            self._confirm_result = False
            self._confirm_evt.clear()
            self._pending_confirm = {
                "id": cid,
                "risk_level": action.risk_level,
                "summary": action.summary,
                "kind": action.kind,
                "timeout": int(timeout_sec),
            }
            self._emit("confirm_request", self._pending_confirm)

        signaled = self._confirm_evt.wait(timeout=timeout_sec)
        with self._confirm_lock:
            ok = bool(self._confirm_result) if signaled else False
            self._pending_confirm = None
            self._emit("confirm_cleared", {"id": cid})
        return ok

    def resolve_confirm(self, cid: str, approved: bool) -> Dict[str, Any]:
        with self._confirm_lock:
            if self._pending_confirm and self._pending_confirm.get("id") == cid:
                self._confirm_result = bool(approved)
                self._confirm_evt.set()
                return {"ok": True}
        return {"ok": False}

    def list_desktop_windows(self) -> List[Dict[str, Any]]:
        wins = self.screen_guard.list_visible_windows(limit=30)
        return [
            {
                "hwnd": w.hwnd,
                "process": w.process_name or "-",
                "title": w.title[:56],
                "foreground": w.is_foreground,
                "allowed": w.allowed,
                "allow_all": self.screen_guard.allow_all,
                "deny_reason": w.deny_reason,
            }
            for w in wins
        ]

    def test_read_window(self, hint: str = "") -> Dict[str, Any]:
        res = self.screen_guard.read_authorized_window(target_hint=hint, include_screenshot=False, force_allow_preview=True)
        return {
            "ok": res.ok,
            "mode": res.mode,
            "elapsed_ms": res.elapsed_ms,
            "summary": res.text_summary,
            "error": res.error,
        }

    def run_pc_command_test(self, cmd: str) -> Dict[str, Any]:
        res = self.computer_ctrl.handle_natural_instruction(cmd, allow_override_enable=True)
        if res is None:
            return {"ok": False, "message": f"未判定为电脑操作指令：{cmd}", "track": "-", "risk": "L1", "elapsed_ms": 0}
        return {
            "ok": res.ok,
            "denied": res.denied,
            "message": res.message,
            "track": res.track,
            "risk": res.risk_level,
            "elapsed_ms": res.elapsed_ms,
            "cache_count": self.computer_ctrl.cache_count(),
        }

    def scan_uia_now(self) -> Dict[str, Any]:
        t0 = time.time()
        fg = self.screen_guard.get_foreground_window()
        nodes = self.computer_ctrl.inspect_uia_controls(hwnd=fg.hwnd if fg else None, max_items=25)
        return {
            "ok": True,
            "elapsed_ms": int((time.time() - t0) * 1000),
            "title": fg.title if fg else "-",
            "items": [{"idx": n.idx, "type": n.control_type, "name": n.name, "center": list(n.center)} for n in nodes],
        }

    @staticmethod
    def _resolve_local_engine_url(cfg: Dict[str, Any]) -> str:
        eng = str(cfg.get("computer_local_engine") or "auto").strip().lower()
        custom = str(cfg.get("computer_local_vlm_url") or "").strip().rstrip("/")
        if eng == "lmstudio":
            return "http://127.0.0.1:1234/v1"
        if eng == "ollama":
            return "http://127.0.0.1:11434/v1"
        if eng == "custom" and custom:
            return custom if custom.endswith("/v1") else f"{custom}/v1"
        return custom or "http://127.0.0.1:11434/v1"

    def probe_gpu_accel(self) -> Dict[str, Any]:
        cfg = self._snapshot_cfg()
        eng = str(cfg.get("computer_local_engine") or "auto").strip().lower()
        u = str(cfg.get("computer_local_vlm_url") or "").strip()
        return detect_gpu_accel_status(check_ollama=True, local_engine=eng, local_url=u)

    # ---------------- 环境读屏自动记忆 & 智能日程箱 ----------------
    def _on_ambient_event(self, ev: str, data: Dict[str, Any]):
        if ev == "ambient_nudge_voice":
            txt = str((data or {}).get("text") or "").strip()
            ctx = str((data or {}).get("context_note") or "").strip()
            if txt:
                self.ai.speak_proactive(txt, context_note=ctx, icon="✨", open_followup_sec=30.0)
            return
        self._emit(ev, data)

    def get_ambient_state(self) -> Dict[str, Any]:
        return self.ambient.get_snapshot()

    def ambient_analyze_now(self, hint: str = "") -> Dict[str, Any]:
        return self.ambient.analyze_now(target_hint=hint)

    def ambient_approve_proposal(self, prop_id: str) -> Dict[str, Any]:
        return self.ambient.approve_proposal(prop_id)

    def ambient_dismiss_proposal(self, prop_id: str) -> Dict[str, Any]:
        return self.ambient.dismiss_proposal(prop_id)

    def install_cuda_ocr_async(self) -> Dict[str, Any]:
        if self._cuda_install_state.get("running"):
            return {"ok": False, "error": "正在安装中，请稍候"}
        if getattr(sys, "frozen", False):
            return {"ok": False, "error": "独立打包版暂不支持程序内在线替换 CUDA 库，请直接使用已内置环境或源码模式安装"}
        self._cuda_install_state = {"running": True, "status": "正在准备安装 CUDA 12 加速库…"}
        self._emit("cuda_install", self._cuda_install_state)

        def _bg():
            import glob
            py_exe = sys.executable
            if py_exe.lower().endswith("pythonw.exe"):
                cand = py_exe[:-11] + "python.exe"
                if os.path.isfile(cand):
                    py_exe = cand
            cf = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                sp = os.path.join(os.path.dirname(py_exe), "Lib", "site-packages")
                has_cu13 = bool(glob.glob(os.path.join(sp, "nvidia", "*", "bin", "cublasLt64_13.dll")))
                pkgs = ["onnxruntime-gpu"] if has_cu13 else ["onnxruntime-gpu==1.23.2", "nvidia-cuda-runtime-cu12", "nvidia-cufft-cu12", "nvidia-curand-cu12"]
                self._cuda_install_state = {"running": True, "status": "[1/2] 卸载 CPU 版 onnxruntime…"}
                self._emit("cuda_install", self._cuda_install_state)
                subprocess.run([py_exe, "-m", "pip", "uninstall", "-y", "onnxruntime"], capture_output=True, text=True, timeout=120, creationflags=cf)
                self._cuda_install_state = {"running": True, "status": f"[2/2] 正在下载安装 {' '.join(pkgs)}…"}
                self._emit("cuda_install", self._cuda_install_state)
                r = subprocess.run(
                    [py_exe, "-m", "pip", "install", "-U", *pkgs, "-i", "https://pypi.tuna.tsinghua.edu.cn/simple", "--trusted-host", "pypi.tuna.tsinghua.edu.cn"],
                    capture_output=True, text=True, timeout=420, creationflags=cf,
                )
                if r.returncode != 0:
                    r = subprocess.run([py_exe, "-m", "pip", "install", "-U", *pkgs], capture_output=True, text=True, timeout=420, creationflags=cf)
                if r.returncode == 0:
                    self.update_settings({"computer_gpu_ocr": True})
                    self._cuda_install_state = {"running": False, "status": "✅ 安装完成！请重启软件激活 CUDA OCR"}
                else:
                    self._cuda_install_state = {"running": False, "status": "❌ 安装失败：" + (r.stderr or r.stdout or "")[-120:]}
            except Exception as e:
                self._cuda_install_state = {"running": False, "status": f"❌ 安装异常：{e}"}
            self._emit("cuda_install", self._cuda_install_state)

        threading.Thread(target=_bg, daemon=True).start()
        return {"ok": True}

    def _background_loop(self):
        last_net_check = 0.0
        last_pc_sync = 0.0
        while self._running:
            time.sleep(0.5)
            try:
                if self.cfg.get("guard_input", True) and (self.disp.is_dimmed or self.disp.is_screen_off):
                    if get_pc_idle_seconds() < 1.5:
                        threading.Thread(target=self.disp.wake_and_restore, args=("检测到键盘/鼠标操作",), daemon=True).start()
                        self.on_tray_state((42, 111, 81), f"{APP_NAME} - 在座")
                # 每 3 秒巡检一次电脑网卡变化：即使先开 Lumo.exe 后连手机热点，也能自动发现同网段并拉起 Wi-Fi TCP 19528
                now = time.time()
                if now - last_net_check >= 3.0:
                    last_net_check = now
                    self._refresh_wifi_routes()
                # 每 30 秒同步一次调暗/息屏阈值与当前时钟给小板
                if now - last_pc_sync >= 30.0:
                    last_pc_sync = now
                    self.sync_thresholds_to_devices()
            except Exception:
                pass
