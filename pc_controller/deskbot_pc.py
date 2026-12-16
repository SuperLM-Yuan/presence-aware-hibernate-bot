# -*- coding: utf-8 -*-
"""
DeskBot-S3 — AI Presence, Voice & Vision Companion (Windows Tray Edition)
开源通用桌面伴侣、自动控屏与 AI 语音视觉助手：
  - 系统托盘静默运行（不在底部任务栏显示）+ 一键 Windows 开机自启
  - 局域网发现多台机器人（UDP 19527），点选连接；蓝牙只在配网时按需使用
  - 双屏 DDC/CI 硬件亮度调节 + 安全极黑省电 + 空座位背景标定（在座不倒计时、看脸秒唤醒）
  - 阶段 2 AI 语音视觉网关 (TCP 19528)：本地 faster-whisper 唤醒识别 + 800x600 按需高清抓拍识物
    + 本地 Ollama / 云端多模态大模型 + edge-tts 小板扬声器自然播报
"""

import asyncio
import ctypes
from ctypes import wintypes
import io
import json
import os
import queue
import socket
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox
import winreg

try:
    import serial
    import serial.tools.list_ports
    HAS_SERIAL = True
except ImportError:
    HAS_SERIAL = False

try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    HAS_PSUTIL = False

try:
    from bleak import BleakScanner, BleakClient
    HAS_BLE = True
except ImportError:
    HAS_BLE = False

try:
    import pystray
    from PIL import Image, ImageDraw, ImageTk
    HAS_TRAY = True
    HAS_PIL = True
except ImportError:
    HAS_TRAY = False
    HAS_PIL = False

from ai_gateway import (
    AI_PRESETS,
    APP_DIR,
    ASR_MODEL_CHOICES,
    ASR_MODEL_SIZE_MB,
    DEFAULT_TTS_PROVIDER,
    TTS_PROVIDERS,
    TTS_VOICES,
    AiVoiceGateway,
    asr_model_dir,
    asr_model_ready,
    download_asr_model,
    find_same_subnet_local_ip,
    get_provider_defaults,
    get_provider_voices,
    list_ollama_models,
    list_real_ipv4_interfaces,
    normalize_ai_preset_name,
    provider_id_to_label,
    provider_label_to_id,
)
from voiceprint import (
    download_voiceprint_model,
    voiceprint_model_ready,
)
from memory_graph import MemoryGraphStore
from screen_guard import DEFAULT_SCREEN_WHITELIST, WhitelistScreenGuard
from computer_use import DualTrackComputerController
from lumo_brain_tabs import MemoryStarTab, ScreenControlTab, ask_action_confirm_on_ui


APP_NAME = "DeskBot-S3"
APP_TITLE = "Lumo (咯莫) v2.0 — 桌面伴侣公共大脑 · 控屏 / 语音 / 记忆星图 / 控电脑"
CONFIG_PATH = os.path.join(APP_DIR, "config.json")  # 打包成 exe 后指向 exe 所在目录
REG_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


# ============================================================
# Windows 开机自启（当前用户注册表，无需管理员权限）
# ============================================================
def get_autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_KEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_NAME)
            return bool(val)
    except FileNotFoundError:
        return False
    except Exception:
        return False


def set_autostart_enabled(enable: bool):
    script = os.path.abspath(__file__)
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = sys.executable
    cmd = f'"{pyw}" "{script}" --minimized'
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enable:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


def load_config():
    default_preset = "DeepSeek (多模态视觉 · 极速推荐)"
    p = AI_PRESETS[default_preset]
    defaults = {
        "dim_sec": 30,
        "off_sec": 120,
        "min_bright": 0,
        "off_mode": "safe_black",
        "guard_input": True,
        "wifi_ssid": "",
        "start_minimized": True,
        "conn_mode": "single",
        "connected_ids": [],
        "active_id": "",
        "devices": [],
        # Phase 2 AI settings
        "ai_enabled": True,
        "ai_preset": default_preset,
        "ai_base_url": p["base_url"],
        "ai_api_key": p["api_key"],
        "ai_provider_keys": {},
        "ai_model": p["model"],
        "wake_words": "咯莫,Lumo,小智,你好小智,机器人",
        "free_talk": False,
        "dialog_mode": "natural",
        "vp_threshold": 0.48,
        "vp_strict_owner": False,
        "allow_clarify": True,
        "gaze_boost": True,
        "tts_provider": DEFAULT_TTS_PROVIDER,
        "tts_api_key": "",
        "tts_base_url": "",
        "tts_model": "",
        "tts_provider_keys": {},
        "tts_voice": TTS_VOICES[0][0],
        "tts_volume": 0.85,
        "asr_model": "base",
        # v2.0 公共大脑配置（默认隐私保守：读屏与控电脑默认关闭，需用户显式授权开启）
        "screen_read_enabled": False,
        "screen_allow_all": False,
        "screen_whitelist": list(DEFAULT_SCREEN_WHITELIST),
        "computer_use_enabled": False,
        "computer_l2_auto": False,
        "computer_prewarm_ocr": True,
        "computer_gpu_ocr": False,
        "computer_local_vlm_enabled": False,
        "computer_local_vlm_model": "",
        "computer_visual_max_steps": 12,
        # 环境读屏自动沉淀记忆与智能日程（默认关闭，隐私保守）
        "ambient_observe_enabled": False,
        "ambient_interval_sec": 5,
        "ambient_auto_memory": True,
        "ambient_reminder_mode": "confirm",
        "ambient_voice_nudge": False,
        "ambient_ai_preset": "",
        "ambient_ai_model": "",
        "ambient_ai_api_key": "",
    }
    try:
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                defaults.update(data)
    except Exception:
        pass
    return defaults


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def make_tray_icon(state_color=(56, 217, 255)):
    """动态绘制可爱的机器人大眼睛系统托盘图标"""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4, 8, 60, 56], radius=14, fill=(18, 24, 38, 255), outline=state_color + (255,), width=3)
    d.rounded_rectangle([14, 21, 28, 41], radius=6, fill=state_color + (255,))
    d.rounded_rectangle([36, 21, 50, 41], radius=6, fill=state_color + (255,))
    d.ellipse([17, 24, 22, 29], fill=(255, 255, 255, 255))
    d.ellipse([39, 24, 44, 29], fill=(255, 255, 255, 255))
    return img


# ============================================================
# Win32 DDC/CI 双显示器亮度控制 + 安全息屏 / 唤醒 + 键鼠检测
# ============================================================
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
dxva2 = ctypes.windll.dxva2

WM_SYSCOMMAND = 0x0112
SC_MONITORPOWER = 0xF170
MONITOR_ON = -1
MONITOR_OFF = 2

ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


class PHYSICAL_MONITOR(ctypes.Structure):
    _fields_ = [
        ("hPhysicalMonitor", wintypes.HANDLE),
        ("szPhysicalMonitorDescription", wintypes.WCHAR * 128),
    ]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG)),
    ]


class _INPUTunion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", _INPUTunion),
    ]


MonitorEnumProc = ctypes.WINFUNCTYPE(
    wintypes.BOOL,
    wintypes.HMONITOR,
    wintypes.HDC,
    ctypes.POINTER(wintypes.RECT),
    wintypes.LPARAM,
)


def get_pc_idle_seconds():
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if user32.GetLastInputInfo(ctypes.byref(lii)):
        millis = (kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
        return millis / 1000.0
    return 9999.0


class DisplayController:
    def __init__(self, root, log_fn=print, post_ui_fn=None):
        self.root = root
        self.log = log_fn
        self._post_ui = post_ui_fn or (lambda fn, _d=0: self.root.after(_d, fn))
        self._lock = threading.Lock()
        self.saved_brightness = {}
        self.is_dimmed = False
        self.is_screen_off = False
        self.blank_win = None
        self.off_mode = "safe_black"

    def _with_monitors(self, action):
        results = []

        def _cb(hMon, hdc, lprc, dwData):
            cnt = wintypes.DWORD()
            if dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(hMon, ctypes.byref(cnt)):
                arr = (PHYSICAL_MONITOR * cnt.value)()
                if dxva2.GetPhysicalMonitorsFromHMONITOR(hMon, cnt, arr):
                    for pm in arr:
                        idx = len(results)
                        try:
                            res = action(idx, pm)
                        except Exception as e:
                            res = ("err", str(e))
                        results.append(res)
                        dxva2.DestroyPhysicalMonitor(pm.hPhysicalMonitor)
            return True

        user32.EnumDisplayMonitors(None, None, MonitorEnumProc(_cb), 0)
        return results

    def get_all_brightness(self):
        with self._lock:
            def _read(idx, pm):
                mn, cur, mx = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
                ok = dxva2.GetMonitorBrightness(
                    pm.hPhysicalMonitor, ctypes.byref(mn), ctypes.byref(cur), ctypes.byref(mx)
                )
                return {"idx": idx, "desc": pm.szPhysicalMonitorDescription, "ok": bool(ok), "min": mn.value, "cur": cur.value, "max": mx.value}
            return self._with_monitors(_read)

    def set_all_brightness(self, target_map_or_val):
        with self._lock:
            def _write(idx, pm):
                val = int(target_map_or_val.get(idx, 80)) if isinstance(target_map_or_val, dict) else int(target_map_or_val)
                val = max(0, min(100, val))
                ok = dxva2.SetMonitorBrightness(pm.hPhysicalMonitor, wintypes.DWORD(val))
                return (idx, val, bool(ok))
            return self._with_monitors(_write)

    def _show_blackout(self):
        def _create():
            if self.blank_win is not None:
                return
            vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
            vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
            vw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
            vh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)

            w = tk.Toplevel(self.root)
            w.overrideredirect(True)
            w.configure(bg="black")
            w.attributes("-topmost", True)
            w.geometry(f"{vw}x{vh}+{vx}+{vy}")
            w.config(cursor="none")
            w.bind("<Key>", lambda _e: threading.Thread(target=self.wake_and_restore, args=("键盘唤醒",), daemon=True).start())
            w.bind("<Button>", lambda _e: threading.Thread(target=self.wake_and_restore, args=("鼠标唤醒",), daemon=True).start())
            w.focus_force()
            self.blank_win = w
        self._post_ui(_create)

    def _hide_blackout(self):
        def _destroy():
            if self.blank_win is not None:
                try:
                    self.blank_win.destroy()
                except Exception:
                    pass
                self.blank_win = None
        self._post_ui(_destroy)

    def dim_monitors(self, min_brightness=0):
        if self.is_dimmed or self.is_screen_off:
            return
        infos = self.get_all_brightness()
        if not self.saved_brightness:
            for info in infos:
                if info["ok"] and info["cur"] > min_brightness:
                    self.saved_brightness[info["idx"]] = info["cur"]
        res = self.set_all_brightness(min_brightness)
        self.is_dimmed = True
        self.log(f"[控屏] 离开超时 → 双屏已调暗至 {min_brightness}% (备份原亮度: {self.saved_brightness}) | {res}")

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
            hwnd = self.root.winfo_id()
            user32.PostMessageW(hwnd, WM_SYSCOMMAND, SC_MONITORPOWER, MONITOR_OFF)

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
                inp.type = INPUT_MOUSE
                inp.u.mi = MOUSEINPUT(dx, 0, 0, MOUSEEVENTF_MOVE, 0, None)
                user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
                time.sleep(0.03)
            hwnd = self.root.winfo_id()
            user32.PostMessageW(hwnd, WM_SYSCOMMAND, SC_MONITORPOWER, MONITOR_ON)
            time.sleep(1.5)
        else:
            self.log(f"[控屏] {reason} → 立即恢复双屏亮度")

        if self.saved_brightness:
            res = self.set_all_brightness(self.saved_brightness)
            self.log(f"[控屏] 已精准恢复原亮度 {self.saved_brightness} | {res}")
            self.saved_brightness.clear()


# ============================================================
# 三模通信引擎：USB 有线 > Wi-Fi UDP (19527) > BLE 蓝牙 (DeskBot-S3)
# ============================================================
UDP_PORT = 19527
ESP32_USB_VID = 0x303A
BLE_NAME_PREFIX = "DeskBot-S3"
BLE_NUS_RX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
BLE_NUS_TX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
DEVICE_ONLINE_SEC = 5.0


def robot_from_packet(msg, source_ip):
    """从心跳或 announce 里取出一台机器人。不是设备包就返回 None。"""
    if not isinstance(msg, dict):
        return None
    event = msg.get("event")
    if event not in ("announce", "present", "dim", "off", "wake") and not msg.get("id"):
        return None
    ip = str(msg.get("ip") or source_ip or "").strip()
    if not ip or ip == "0.0.0.0":
        return None
    dev_id = str(msg.get("id") or f"ip:{ip}")
    return {
        "id": dev_id,
        "name": str(msg.get("name") or dev_id),
        "ip": ip,
        "ssid": str(msg.get("ssid") or "").strip(),
        "ver": str(msg.get("ver") or ""),
    }


def deskbot_key(name, fallback):
    """同一台机器人的蓝牙名和 Wi-Fi 名共用末四位，合成一个列表项。"""
    tail = str(name or "").strip().split("-")[-1]
    if len(tail) == 4 and all(c in "0123456789ABCDEFabcdef" for c in tail):
        return "deskbot:" + tail.upper()
    return fallback


class TriLinkManager:
    """支持单机/多机并行连接：
    - Wi-Fi UDP 19527：自动发现局域网内全部 DeskBot，按已连设备集合收发心跳与指令
    - BLE 蓝牙：后台持续发现附近全部 DeskBot，按设备 ID 独立连接并订阅 NUS TX 通知
    - USB 串口：支持有线模式连接
    """
    def __init__(self, on_message, on_status, log_fn, on_presence=None, on_ble=None, on_ble_state=None):
        self.on_message = on_message          # (dev_id, msg, source)
        self.on_status = on_status            # () -> None (由 App 汇总状态栏)
        self.log = log_fn
        self.on_presence = on_presence        # (obj, source_ip)
        self.on_ble = on_ble                  # (name, address)
        self.on_ble_state = on_ble_state      # (dev_id, connected_bool)
        self.running = True
        self._probe_lock = threading.Lock()
        self.probe_ips = set()
        self._last_discover = 0.0

        self.preferred_port = "AUTO"
        self.ser = None
        self.ser_lock = threading.Lock()
        self.usb_connected = False
        self.usb_port_name = ""

        self.udp_sock = None
        self._peer_lock = threading.Lock()
        self.wifi_peers = {}       # dev_id -> ip
        self.ip_to_dev_id = {}     # ip -> dev_id

        self.ble_loop = None
        self._ble_lock = threading.Lock()
        self.ble_clients = {}      # dev_id -> BleakClient
        self._ble_rx_bufs = {}     # dev_id -> str
        self._scan_now_evt = None

    def start(self):
        threading.Thread(target=self._usb_loop, daemon=True, name="link_usb").start()
        threading.Thread(target=self._udp_loop, daemon=True, name="link_udp").start()
        if HAS_BLE:
            threading.Thread(target=self._ble_thread, daemon=True, name="link_ble").start()

    def stop(self):
        self.running = False
        with self.ser_lock:
            if self.ser:
                try:
                    self.ser.close()
                except Exception:
                    pass
                self.ser = None
        if self.udp_sock:
            try:
                self.udp_sock.close()
            except Exception:
                pass
        if self.ble_loop:
            try:
                asyncio.run_coroutine_threadsafe(self._ble_disconnect_all(), self.ble_loop)
            except Exception:
                pass

    # ---------------- BLE 多设备管理 + 持续扫描 ----------------
    def _ble_thread(self):
        self.ble_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.ble_loop)
        self._scan_now_evt = asyncio.Event()
        self.ble_loop.run_until_complete(self._ble_scan_main())

    def trigger_ble_scan(self):
        if self.ble_loop and self._scan_now_evt:
            self.ble_loop.call_soon_threadsafe(self._scan_now_evt.set)

    async def _ble_disconnect_all(self):
        with self._ble_lock:
            items = list(self.ble_clients.items())
            self.ble_clients.clear()
        for _dev_id, c in items:
            try:
                await c.disconnect()
            except Exception:
                pass

    async def _ble_scan_main(self):
        self.log("[BLE] 蓝牙自动发现已就绪，正在搜索附近的 DeskBot...")
        while self.running:
            try:
                # 清理已断线的 BLE 客户端
                dropped = []
                with self._ble_lock:
                    for dev_id, c in list(self.ble_clients.items()):
                        if not getattr(c, "is_connected", False):
                            self.ble_clients.pop(dev_id, None)
                            dropped.append(dev_id)
                for dev_id in dropped:
                    self.log(f"[BLE] 设备 {dev_id} 蓝牙已断开")
                    if self.on_ble_state:
                        self.on_ble_state(dev_id, False)
                    self.on_status()

                devices = await BleakScanner.discover(timeout=3.5)
                for dev in devices:
                    name = getattr(dev, "name", None) or ""
                    if name.startswith(BLE_NAME_PREFIX) and self.on_ble:
                        self.on_ble(name, dev.address)
            except Exception:
                pass

            # 平时每 6 秒扫一次；点「扫描蓝牙」立刻唤醒
            self._scan_now_evt.clear()
            try:
                await asyncio.wait_for(self._scan_now_evt.wait(), timeout=6.0)
            except asyncio.TimeoutError:
                pass

    def is_ble_connected(self, dev_id: str) -> bool:
        with self._ble_lock:
            c = self.ble_clients.get(dev_id)
            return bool(c and getattr(c, "is_connected", False))

    def connected_ble_ids(self):
        with self._ble_lock:
            return {k for k, c in self.ble_clients.items() if getattr(c, "is_connected", False)}

    def connect_ble(self, dev_id: str, address: str, name: str = ""):
        if not HAS_BLE or not self.ble_loop:
            self.log("[BLE] 本机蓝牙不可用")
            return

        async def _go():
            try:
                with self._ble_lock:
                    old = self.ble_clients.pop(dev_id, None)
                if old:
                    try:
                        await old.disconnect()
                    except Exception:
                        pass

                def _on_disc(_client):
                    with self._ble_lock:
                        if self.ble_clients.get(dev_id) is _client:
                            self.ble_clients.pop(dev_id, None)
                    self.log(f"[BLE] {name or dev_id} 蓝牙已断开")
                    if self.on_ble_state:
                        self.on_ble_state(dev_id, False)
                    self.on_status()

                self.log(f"[BLE] 正在连接 {name or address} ...")
                client = BleakClient(address, timeout=12.0, disconnected_callback=_on_disc)
                await client.connect()

                # 必须订阅 NUS TX 通知，才能实时收到板子的 Wi-Fi 诊断、IP 回报和心跳！
                self._ble_rx_bufs[dev_id] = ""

                def _on_notify(_sender, data: bytearray):
                    buf = self._ble_rx_bufs.get(dev_id, "") + data.decode("utf-8", errors="ignore")
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        self._handle_ble_line(dev_id, line.strip())
                    if len(buf) > 1024:
                        buf = ""
                    self._ble_rx_bufs[dev_id] = buf

                try:
                    await client.start_notify(BLE_NUS_TX, _on_notify)
                except Exception as ne:
                    self.log(f"[BLE] 订阅通知失败({ne})，仍可推送 Wi-Fi")

                with self._ble_lock:
                    self.ble_clients[dev_id] = client
                self.log(f"[BLE] 已连接 {name or address}！现在可以直接推送 Wi-Fi 或同步设置。")
                if self.on_ble_state:
                    self.on_ble_state(dev_id, True)
                self.on_status()
            except Exception as e:
                self.log(f"[BLE] 连接 {name or address} 失败: {e}")
                if self.on_ble_state:
                    self.on_ble_state(dev_id, False)
                self.on_status()

        asyncio.run_coroutine_threadsafe(_go(), self.ble_loop)

    def disconnect_ble(self, dev_id: str = ""):
        if not self.ble_loop:
            return

        async def _go():
            targets = []
            with self._ble_lock:
                if dev_id:
                    c = self.ble_clients.pop(dev_id, None)
                    if c:
                        targets.append((dev_id, c))
                else:
                    targets = list(self.ble_clients.items())
                    self.ble_clients.clear()
            for did, c in targets:
                try:
                    await c.stop_notify(BLE_NUS_TX)
                except Exception:
                    pass
                try:
                    await c.disconnect()
                except Exception:
                    pass
                if self.on_ble_state:
                    self.on_ble_state(did, False)
            self.on_status()

        asyncio.run_coroutine_threadsafe(_go(), self.ble_loop)

    def _handle_ble_line(self, dev_id: str, text: str):
        if text.startswith("{") and text.endswith("}"):
            try:
                obj = json.loads(text)
            except Exception:
                return
            ip = str(obj.get("ip") or "").strip()
            if ip and ip != "0.0.0.0" and self.on_presence:
                # 注意 from_udp=False：蓝牙上报的 IP 不能直接当成“同局域网已通”，需等 UDP 验证！
                self.on_presence(obj, ip, False)
            self.on_message(dev_id, obj, "BLE蓝牙")

    # ---------------- USB 有线串口 ----------------
    def _find_esp32_port(self):
        if not HAS_SERIAL:
            return None
        ports = list(serial.tools.list_ports.comports())
        if self.preferred_port and self.preferred_port != "AUTO":
            for p in ports:
                if p.device.upper() == self.preferred_port.upper():
                    return p.device
            return None
        for p in ports:
            if p.vid == ESP32_USB_VID:
                return p.device
        return None

    def _usb_loop(self):
        if not HAS_SERIAL:
            return
        while self.running:
            port = self._find_esp32_port()
            if not port:
                if self.usb_connected:
                    self.usb_connected = False
                    self.usb_port_name = ""
                    self.on_status()
                time.sleep(1.5)
                continue
            try:
                ser = serial.Serial()
                ser.port = port
                ser.baudrate = 115200
                ser.timeout = 0.5
                ser.dtr = False
                ser.rts = False
                ser.open()
                with self.ser_lock:
                    self.ser = ser
                self.usb_connected = True
                self.usb_port_name = port
                self.log(f"[USB] 已连接有线串口: {port}")
                self.on_status()

                buf = b""
                while self.running and ser.is_open:
                    chunk = ser.read(256)
                    if chunk:
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            txt = line.decode("utf-8", errors="ignore").strip()
                            if txt.startswith("{") and txt.endswith("}"):
                                try:
                                    obj = json.loads(txt)
                                    did = deskbot_key(obj.get("name"), f"usb:{port}")
                                    self.on_message(did, obj, f"USB({port})")
                                except Exception:
                                    pass
                    if self.preferred_port != "AUTO" and self.preferred_port.upper() != port.upper():
                        break
            except Exception as e:
                if self.usb_connected:
                    self.log(f"[USB] 串口断开 ({port}): {e}")
            finally:
                with self.ser_lock:
                    if self.ser:
                        try:
                            self.ser.close()
                        except Exception:
                            pass
                        self.ser = None
                self.usb_connected = False
                self.usb_port_name = ""
                self.on_status()
                time.sleep(1.5)

    # ---------------- Wi-Fi UDP 19527 多机发现与收发 ----------------
    def set_wifi_peers(self, dev_id_to_ip: dict):
        with self._peer_lock:
            self.wifi_peers = {k: v for k, v in (dev_id_to_ip or {}).items() if v}
            self.ip_to_dev_id = {v: k for k, v in self.wifi_peers.items()}
        self.on_status()

    def set_probe_ips(self, ips):
        with self._probe_lock:
            self.probe_ips = {ip for ip in ips if ip}

    def _udp_loop(self):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind(("0.0.0.0", UDP_PORT))
            sock.settimeout(1.0)
            self.udp_sock = sock
            self.log(f"[Wi-Fi] UDP 局域网发现监听已启动 (端口 {UDP_PORT})")
        except Exception as e:
            self.log(f"[Wi-Fi] UDP 启动失败: {e}")
            return

        while self.running:
            try:
                data, addr = sock.recvfrom(2048)
                text = data.decode("utf-8", errors="ignore")
                for line in text.splitlines():
                    line = line.strip()
                    if not (line.startswith("{") and line.endswith("}")):
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if self.on_presence:
                        self.on_presence(obj, addr[0], True)
                    with self._peer_lock:
                        dev_id = self.ip_to_dev_id.get(addr[0], "")
                    if dev_id:
                        self.on_message(dev_id, obj, f"Wi-Fi({addr[0]})")
                self._maybe_discover()
            except socket.timeout:
                self._maybe_discover()
            except Exception:
                time.sleep(0.5)

    def _maybe_discover(self):
        now = time.time()
        if now - self._last_discover < 3.0:
            return
        self._last_discover = now
        self._send_discover()

    def _send_discover(self):
        if not self.udp_sock:
            return
        payload = b'{"cmd":"discover"}\n'
        # 1) 在每一块真实物理/热点 IPv4 网卡上定向广播（绕开 Clash/Meta TUN 198.18.0.1 劫持！）
        ifaces = list_real_ipv4_interfaces()
        for local_ip, _mask, bcast, _ifname in ifaces:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                s.bind((local_ip, 0))
                s.sendto(payload, (bcast, UDP_PORT))
                if bcast != "255.255.255.255":
                    s.sendto(payload, ("255.255.255.255", UDP_PORT))
                s.close()
            except Exception:
                pass
        # 2) 默认路由兜底广播
        try:
            self.udp_sock.sendto(payload, ("255.255.255.255", UDP_PORT))
        except Exception:
            pass
        # 3) 对历史已知 IP 做同子网单播探测（适配屏蔽广播的手机热点）
        with self._probe_lock:
            ips = list(self.probe_ips)
        for ip in ips:
            bind_ip = find_same_subnet_local_ip(ip)
            if bind_ip:
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    s.bind((bind_ip, 0))
                    s.sendto(payload, (ip, UDP_PORT))
                    s.close()
                except Exception:
                    pass
            # 必须同时从 self.udp_sock (本地19527端口) 发一次单播：
            # 这样 Windows 防火墙会自动为 19527 端口打开有状态回包通道，免管理员权限也能收到板端 1Hz 心跳！
            try:
                self.udp_sock.sendto(payload, (ip, UDP_PORT))
            except Exception:
                pass

    def _send_ble_payload(self, dev_id: str, payload: bytes) -> bool:
        with self._ble_lock:
            client = self.ble_clients.get(dev_id)
        if not (client and getattr(client, "is_connected", False) and self.ble_loop):
            return False

        async def _write():
            try:
                if client.is_connected:
                    try:
                        mtu = int(getattr(client, "mtu_size", 23) or 23)
                    except Exception:
                        mtu = 23
                    step = max(20, mtu - 3)
                    for i in range(0, len(payload), step):
                        await client.write_gatt_char(BLE_NUS_RX, payload[i:i + step], response=True)
            except Exception as e:
                now = time.time()
                if now - getattr(self, "_ble_err_t", 0) > 5:
                    self._ble_err_t = now
                    self.log(f"[BLE] 写入 {dev_id} 失败: {e}")

        asyncio.run_coroutine_threadsafe(_write(), self.ble_loop)
        return True

    def send_json_to(self, dev_id: str, obj: dict, prefer_ble: bool = False, ble_only: bool = False) -> str:
        """向指定设备发送 JSON，返回实际使用的通道名（'BLE'/'Wi-Fi'/'USB'），失败返回 ''。"""
        payload = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        if ble_only:
            return "BLE" if (dev_id and self._send_ble_payload(dev_id, payload)) else ""
        with self._peer_lock:
            ip = self.wifi_peers.get(dev_id, "")

        if prefer_ble and dev_id and self._send_ble_payload(dev_id, payload):
            return "BLE"
        if ip and self.udp_sock:
            try:
                self.udp_sock.sendto(payload, (ip, UDP_PORT))
                return "Wi-Fi"
            except Exception:
                pass
        if dev_id and self._send_ble_payload(dev_id, payload):
            return "BLE"
        with self.ser_lock:
            if self.ser and self.ser.is_open:
                try:
                    self.ser.write(payload)
                    return "USB"
                except Exception:
                    pass
        return ""

    def send_json_all(self, obj: dict) -> int:
        """向所有已连接的机器人广播指令/监控数据，返回成功发送的台数。"""
        payload = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        sent_ids = set()
        with self._peer_lock:
            peers = list(self.wifi_peers.items())
        for dev_id, ip in peers:
            if ip and self.udp_sock:
                try:
                    self.udp_sock.sendto(payload, (ip, UDP_PORT))
                    sent_ids.add(dev_id)
                except Exception:
                    pass
        with self._ble_lock:
            ble_ids = list(self.ble_clients.keys())
        for dev_id in ble_ids:
            if dev_id not in sent_ids and self._send_ble_payload(dev_id, payload):
                sent_ids.add(dev_id)
        if not sent_ids:
            with self.ser_lock:
                if self.ser and self.ser.is_open:
                    try:
                        self.ser.write(payload)
                        return 1
                    except Exception:
                        pass
        return len(sent_ids)

    def provision_over_ble(self, ssid, password, target_address="", target_name=""):
        """兜底：临时连一次指定或附近的 DeskBot 蓝牙写入 Wi-Fi。"""
        if not HAS_BLE:
            self.log("[配网] 未安装 bleak，不能用本机蓝牙配网")
            return False

        async def _once():
            found_addr = target_address
            found_name = target_name
            if not found_addr:
                devices = await BleakScanner.discover(timeout=5.0)
                found = None
                for dev in devices:
                    name = getattr(dev, "name", None) or ""
                    if name.startswith(BLE_NAME_PREFIX) and ("Setup" in name or found is None):
                        found = dev
                        if "Setup" in name:
                            break
                if not found:
                    return None
                found_addr = found.address
                found_name = found.name
            payload = (json.dumps({"cmd": "set_wifi", "ssid": ssid, "pass": password}, separators=(",", ":")) + "\n").encode("utf-8")
            self.log(f"[BLE] 正在连接 {found_name or found_addr} 写入 Wi-Fi...")
            async with BleakClient(found_addr, timeout=12.0) as client:
                try:
                    mtu = int(getattr(client, "mtu_size", 23) or 23)
                except Exception:
                    mtu = 23
                step = max(20, mtu - 3)
                for i in range(0, len(payload), step):
                    await client.write_gatt_char(BLE_NUS_RX, payload[i:i + step], response=True)
            return found_name or found_addr

        try:
            name = asyncio.run(_once())
        except Exception as e:
            self.log(f"[BLE] 配网失败: {e}")
            return False
        if not name:
            self.log("[配网] 附近没有搜到 DeskBot 蓝牙。也可以用手机连热点 DeskBot-S3-xxxx，浏览器打开 192.168.4.1。")
            return False
        self.log(f"[配网] 已通过蓝牙 {name} 写入 Wi-Fi：{ssid}")
        return True


# ============================================================
# 手机语音助手风格：3 步主人声纹引导录入向导
# ============================================================
class VoiceprintEnrollDialog:
    PROMPTS = [
        "“小智，帮我看看今天天气怎么样？”",
        "“待会儿记得提醒我休息一下眼睛。”",
        "“现在几点了，帮我查一下明天的安排。”",
    ]

    def __init__(self, parent, engine_label: str, target_samples: int, append: bool,
                 is_connected_fn, on_restart, on_close):
        self.target = max(1, int(target_samples))
        self.append = append
        self.is_connected = is_connected_fn
        self.on_restart = on_restart
        self.on_close = on_close
        self._done = False

        self.win = tk.Toplevel(parent)
        self.win.title("主人声纹录入向导" if not append else "追加主人声纹样本")
        self.win.geometry("500x370")
        self.win.resizable(False, False)
        self.win.transient(parent)
        self.win.protocol("WM_DELETE_WINDOW", self._handle_close)

        wrap = ttk.Frame(self.win, padding=16)
        wrap.pack(fill="both", expand=True)

        ttk.Label(
            wrap,
            text="🎙 主人声纹录入向导" if not append else "🎙 追加一条主人声纹样本",
            font=("微软雅黑", 13, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            wrap,
            text=f"当前引擎：{engine_label}  ·  对着机器人用平时自然的语气朗读或任意说话",
            font=("微软雅黑", 8),
            foreground="#64748b",
        ).pack(anchor="w", pady=(2, 10))

        # 步骤进度胶囊
        step_row = ttk.Frame(wrap)
        step_row.pack(fill="x", pady=(0, 12))
        self.step_labels = []
        for idx in range(self.target):
            lbl = tk.Label(
                step_row,
                text=f"① 第 {idx + 1} 句",
                font=("微软雅黑", 9, "bold"),
                padx=12, pady=6,
                relief="groove", bd=1,
            )
            lbl.pack(side="left", expand=True, fill="x", padx=4)
            self.step_labels.append(lbl)

        # 大号朗读提示卡
        card = tk.Frame(wrap, bg="#eff6ff", highlightbackground="#93c5fd", highlightthickness=1, padx=14, pady=16)
        card.pack(fill="x", pady=(0, 12))
        self.lbl_step_hint = tk.Label(card, text="", bg="#eff6ff", fg="#1d4ed8", font=("微软雅黑", 9, "bold"))
        self.lbl_step_hint.pack(anchor="w")
        self.lbl_phrase = tk.Label(card, text="", bg="#eff6ff", fg="#0f172a", font=("微软雅黑", 13, "bold"), wraplength=430, justify="left")
        self.lbl_phrase.pack(anchor="w", pady=(6, 0))

        # 实时状态与听写回显
        self.lbl_state = tk.Label(
            wrap,
            text="🎙 请对着机器人自然说出上面这句话（或任意 5~15 字句子）…",
            font=("微软雅黑", 10, "bold"),
            fg="#0369a1",
            wraplength=460,
            justify="left",
        )
        self.lbl_state.pack(anchor="w", pady=(2, 4))
        self.lbl_heard = ttk.Label(wrap, text="等待语音输入…", font=("微软雅黑", 9), foreground="#64748b")
        self.lbl_heard.pack(anchor="w")

        # 底部按钮
        btn_row = ttk.Frame(wrap)
        btn_row.pack(fill="x", side="bottom", pady=(14, 0))
        self.btn_retry = ttk.Button(btn_row, text="重新开始", command=self._handle_restart)
        self.btn_retry.pack(side="left")
        self.btn_close = ttk.Button(btn_row, text="取消录入", command=self._handle_close)
        self.btn_close.pack(side="right")

        self._render_step(0)
        self._tick_conn()

    def _render_step(self, collected: int):
        nums = ("①", "②", "③", "④", "⑤")
        for idx, lbl in enumerate(self.step_labels):
            sym = nums[idx] if idx < len(nums) else f"{idx+1}."
            if idx < collected:
                lbl.config(text=f"✔ 第 {idx + 1} 句通过", bg="#dcfce7", fg="#15803d")
            elif idx == collected and not self._done:
                lbl.config(text=f"{sym} 第 {idx + 1} 句(进行中)", bg="#dbeafe", fg="#1d4ed8")
            else:
                lbl.config(text=f"{sym} 第 {idx + 1} 句", bg="#f1f5f9", fg="#64748b")

        if self._done:
            self.lbl_step_hint.config(text="🎉 全部录入完成！")
            self.lbl_phrase.config(text="“太棒了，主人声纹录入完成！”")
            self.btn_close.config(text="完成并关闭")
        else:
            p = self.PROMPTS[collected % len(self.PROMPTS)]
            self.lbl_step_hint.config(text=f"请对着机器人说第 {collected + 1} / {self.target} 句（参考示例，也可自由发挥）：")
            self.lbl_phrase.config(text=p)

    def _tick_conn(self):
        if not self.win.winfo_exists():
            return
        if not self._done and not self.is_connected():
            self.lbl_state.config(
                text="⚠ 语音通道暂时断开，请检查电脑和机器人是否在同一 Wi-Fi！",
                fg="#dc2626",
            )
        self.win.after(1500, self._tick_conn)

    def on_event(self, info: dict):
        if not self.win.winfo_exists():
            return
        stage = info.get("stage", "")
        collected = int(info.get("collected", 0))
        if stage == "recording":
            self.lbl_state.config(text=f"🎙 正在收音（{info.get('detail', '')}）… 说完请停顿 1 秒", fg="#059669")
            return
        if stage == "analyzing":
            self.lbl_state.config(text=f"⏳ 已收到语音（{info.get('detail', '')}），正在提取声纹…", fg="#7c3aed")
            return
        if stage == "ready":
            next_idx = collected + 1
            self.lbl_state.config(
                text=f"🟢 可以说话了！请直接对着机器人说第 {next_idx} / {self.target} 句",
                fg="#15803d",
            )
            return
        if info.get("accepted") is False or stage == "rejected":
            self.lbl_state.config(text=f"⚠ {info.get('reason', '未采纳，请再说一遍')}", fg="#d97706")
            return
        if info.get("accepted"):
            heard = info.get("text") or ""
            sec = float(info.get("speech_sec", 0.0))
            if info.get("done"):
                self._done = True
                self._render_step(self.target)
                self.lbl_state.config(
                    text=f"✅ 声纹库已保存（共 {info.get('total', self.target)} 条样本），现在关闭唤醒词也只认你啦！",
                    fg="#15803d",
                )
                self.lbl_heard.config(text=f"最后一句识别：{heard} ({sec:.1f}s)")
            else:
                self._render_step(collected)
                self.lbl_state.config(
                    text=f"🔊 第 {collected} 句通过！机器人提示中（约 1 秒后变绿即可开口）…",
                    fg="#0369a1",
                )
                self.lbl_heard.config(text=f"刚才听到：{heard} ({sec:.1f}s)")

    def _handle_restart(self):
        self._done = False
        self.on_restart()
        self._render_step(0)
        self.lbl_state.config(text="🎙 已重置，请对着机器人自然说第 1 句话…", fg="#0369a1")
        self.lbl_heard.config(text="等待语音输入…")
        self.btn_close.config(text="取消录入")

    def _handle_close(self):
        try:
            self.win.destroy()
        except Exception:
            pass
        self.on_close()


# ============================================================
# 主界面（双标签页：控屏连接 + AI语音识物）+ 系统托盘驻留
# ============================================================
class DeskBotApp:
    def __init__(self, root, start_hidden=False):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("800x900")

        self.cfg = load_config()
        self.log_q = queue.Queue()
        self.chat_q = queue.Queue()
        self._ui_q = queue.Queue()        # 所有后台线程统一通过 _post_ui() 投递到主线程执行，杜绝 Tkinter 跨线程死锁！
        self._tray_q = queue.Queue(maxsize=8)
        self._main_tid = threading.get_ident()
        self.disp = DisplayController(root=self.root, log_fn=self.log, post_ui_fn=self._post_ui)
        self.disp.off_mode = self.cfg.get("off_mode", "safe_black")

        # Phase 1 Variables
        self.paused_var = tk.BooleanVar(value=False)
        self.guard_input_var = tk.BooleanVar(value=bool(self.cfg.get("guard_input", True)))
        self.autostart_var = tk.BooleanVar(value=get_autostart_enabled())
        self.off_mode_var = tk.StringVar(value=self.cfg.get("off_mode", "safe_black"))
        self.dim_sec_var = tk.IntVar(value=int(self.cfg.get("dim_sec", 30)))
        self.off_sec_var = tk.IntVar(value=int(self.cfg.get("off_sec", 120)))
        self.min_bright_var = tk.IntVar(value=int(self.cfg.get("min_bright", 0)))
        self.port_var = tk.StringVar(value="AUTO")
        self.ssid_var = tk.StringVar(value=self.cfg.get("wifi_ssid", ""))
        self.pass_var = tk.StringVar(value="")

        # Phase 2 AI Variables
        init_ai_preset = normalize_ai_preset_name(self.cfg.get("ai_preset", ""))
        self._ai_provider_keys = dict(self.cfg.get("ai_provider_keys") or {})
        self._last_ai_preset = init_ai_preset
        self.ai_enabled_var = tk.BooleanVar(value=bool(self.cfg.get("ai_enabled", True)))
        self.ai_preset_var = tk.StringVar(value=init_ai_preset)
        self.ai_base_url_var = tk.StringVar(value=self.cfg.get("ai_base_url") or AI_PRESETS[init_ai_preset]["base_url"])
        self.ai_api_key_var = tk.StringVar(value=self.cfg.get("ai_api_key", ""))
        init_ai_model = str(self.cfg.get("ai_model") or AI_PRESETS[init_ai_preset]["model"])
        if init_ai_preset.startswith("DeepSeek") and init_ai_model == "deepseek-chat":
            init_ai_model = "deepseek-flash"
        self.ai_model_var = tk.StringVar(value=init_ai_model)
        self.wake_words_var = tk.StringVar(value=self.cfg.get("wake_words", "小智,你好小智,机器人"))
        self.free_talk_var = tk.BooleanVar(value=bool(self.cfg.get("free_talk", False)))
        init_mode = str(self.cfg.get("dialog_mode") or ("free_talk" if self.cfg.get("free_talk") else "natural"))
        if init_mode not in ("natural", "wake_word", "free_talk"):
            init_mode = "natural"
        self.dialog_mode_var = tk.StringVar(value=init_mode)
        self.vp_threshold_var = tk.DoubleVar(value=float(self.cfg.get("vp_threshold", 0.48)))
        self.vp_strict_owner_var = tk.BooleanVar(value=bool(self.cfg.get("vp_strict_owner", False)))
        self.allow_clarify_var = tk.BooleanVar(value=bool(self.cfg.get("allow_clarify", True)))
        self.gaze_boost_var = tk.BooleanVar(value=bool(self.cfg.get("gaze_boost", True)))
        self._last_live_gaze = (-1, -1)  # (look_now, look_peak)
        self._last_att_info = {}
        # 摄像头实时画面流状态（后台线程只读纯 Python 字段，严禁跨线程碰 Tk Variable）
        self._cam_streaming = False
        self._cam_stream_gen = 0
        self._cam_fps_val = 5.0
        self._cam_mirror = True
        self._cam_last_jpg = b""
        self._cam_photo_ref = None
        self._cam_ui_pending = False
        self.cam_fps_var = tk.StringVar(value="流畅 (5 FPS)")
        self.cam_mirror_var = tk.BooleanVar(value=True)
        self.cam_auto_var = tk.BooleanVar(value=True)
        init_tts_pid = str(self.cfg.get("tts_provider") or DEFAULT_TTS_PROVIDER)
        init_tts_def = get_provider_defaults(init_tts_pid)
        self._tts_provider_keys = dict(self.cfg.get("tts_provider_keys") or {})
        self.tts_provider_label_var = tk.StringVar(value=provider_id_to_label(init_tts_pid))
        self.tts_api_key_var = tk.StringVar(value=str(self.cfg.get("tts_api_key") or self._tts_provider_keys.get(init_tts_pid, "")))
        self.tts_base_url_var = tk.StringVar(value=str(self.cfg.get("tts_base_url") or init_tts_def["base_url"]))
        self.tts_model_var = tk.StringVar(value=str(self.cfg.get("tts_model") or init_tts_def["model"]))
        self.tts_voice_label_var = tk.StringVar(
            value=self._voice_id_to_label(self.cfg.get("tts_voice", ""), init_tts_pid)
        )
        self.asr_model_var = tk.StringVar(value=self.cfg.get("asr_model", "base"))
        self.manual_input_var = tk.StringVar(value="")
        self._snap_photo_ref = None
        self._ai_cfg_cache = {}
        self._tray_paused = False
        self._tray_autostart = bool(self.autostart_var.get())
        self._conn_mode_cache = str(self.cfg.get("conn_mode", "single"))
        self._off_mode_cache = str(self.cfg.get("off_mode", "safe_black"))
        self._guard_input_cache = bool(self.cfg.get("guard_input", True))
        self._min_bright_cache = int(self.cfg.get("min_bright", 0))
        self._dim_sec_cache = int(self.cfg.get("dim_sec", 30))
        self._off_sec_cache = int(self.cfg.get("off_sec", 120))
        self._refresh_ai_cfg_cache()

        self.ai = AiVoiceGateway(
            get_cfg_fn=self._snapshot_ai_cfg,
            on_log=self.log,
            on_status=self.on_ai_status,
            on_chat=self.on_ai_chat,
            on_snapshot=self.on_ai_snapshot,
            on_attention=self.on_ai_attention,
            on_voice_ready=self.on_ai_voice_ready,
        )

        # v2.0 公共大脑核心引擎（所有硬件路线共享）
        self.screen_read_enabled_var = tk.BooleanVar(value=bool(self.cfg.get("screen_read_enabled", False)))
        self.screen_allow_all_var = tk.BooleanVar(value=bool(self.cfg.get("screen_allow_all", False)))
        self.computer_use_enabled_var = tk.BooleanVar(value=bool(self.cfg.get("computer_use_enabled", False)))
        self.computer_l2_auto_var = tk.BooleanVar(value=bool(self.cfg.get("computer_l2_auto", False)))
        self.computer_prewarm_var = tk.BooleanVar(value=bool(self.cfg.get("computer_prewarm_ocr", True)))
        self.computer_gpu_ocr_var = tk.BooleanVar(value=bool(self.cfg.get("computer_gpu_ocr", False)))
        self.computer_local_vlm_var = tk.BooleanVar(value=bool(self.cfg.get("computer_local_vlm_enabled", False)))
        self.computer_local_vlm_model_var = tk.StringVar(value=str(self.cfg.get("computer_local_vlm_model", "") or ""))
        self.computer_max_steps_var = tk.IntVar(value=max(4, min(25, int(self.cfg.get("computer_visual_max_steps", 12) or 12))))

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
            get_cfg_fn=self._snapshot_ai_cfg,
            confirm_fn=lambda act: ask_action_confirm_on_ui(self._post_ui, act),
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
            visual_max_steps=int(self.computer_max_steps_var.get()),
        )
        self.ai.attach_v2_brain(
            memory_store=self.memory_store,
            screen_guard=self.screen_guard,
            computer_ctrl=self.computer_ctrl,
            on_memory_changed=self._on_memory_changed,
        )
        self._mem_tab_ui = None
        self._screen_tab_ui = None

        self.devices = {}
        self._dev_lock = threading.Lock()
        self._dev_sig = None
        self.conn_mode_var = tk.StringVar(value=self.cfg.get("conn_mode", "single"))
        self.wifi_connected_ids = set()   # 当前已连接 Wi-Fi 的机器人 ID 集合
        self.primary_id = str(self.cfg.get("active_id") or "")
        self.pending_ble_switch_id = ""   # 单连接模式下：正在用蓝牙配网等待切入 Wi-Fi 的新机器人
        self._presence_map = {}           # dev_id -> (event, timestamp)
        self._manual_disconnected_ids = set()  # 用户本轮手动点过“断开”的设备
        self._manual_keep_ble_ids = set()      # 用户手动点开想常驻蓝牙的设备
        self._auto_ble_try_t = {}         # dev_id -> 上次自动重连蓝牙时间戳（防刷屏）
        self._pending_wifi_push = None    # {"did": str, "ssid": str, "pwd": str, "ts": float}
        self._vp_wizard = None            # 3 步语音录入向导弹窗引用

        for item in self.cfg.get("devices") or []:
            if isinstance(item, dict) and item.get("id"):
                rec = {
                    "id": str(item.get("id")),
                    "name": str(item.get("name") or item.get("id")),
                    "ip": str(item.get("ip") or ""),
                    "ssid": str(item.get("ssid") or ""),
                    "note": str(item.get("note") or ""),
                    "ver": str(item.get("ver") or ""),
                    "ble_address": str(item.get("ble_address") or ""),
                    "paired": bool(item.get("paired", bool(item.get("ip")))),
                    "wifi_last_seen": 0.0,
                    "ble_last_seen": 0.0,
                }
                self.devices[rec["id"]] = rec

        saved_ids = [str(x) for x in (self.cfg.get("connected_ids") or []) if str(x) in self.devices]
        if not saved_ids and self.primary_id in self.devices:
            saved_ids = [self.primary_id]
        if self.conn_mode_var.get() == "single" and len(saved_ids) > 1:
            saved_ids = [self.primary_id] if self.primary_id in saved_ids else [saved_ids[0]]
        for did in saved_ids:
            if self.devices[did].get("ip"):
                self.wifi_connected_ids.add(did)

        self.link = TriLinkManager(
            on_message=self.on_device_msg,
            on_status=self._update_top_conn_status,
            log_fn=self.log,
            on_presence=self.on_robot_seen,
            on_ble=self.on_ble_seen,
            on_ble_state=self.on_ble_state_changed,
        )

        self.suppress_until = time.time() + 10.0
        self.tray_icon = None
        self.is_connected = False
        self.last_net = psutil.net_io_counters() if HAS_PSUTIL else None
        self.last_net_t = time.time()

        self._build_ui()
        self._start_tray()

        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)

        if start_hidden and HAS_TRAY:
            self.root.withdraw()

        self._sync_probe_ips()
        self._apply_wifi_connections()
        self.link.start()
        self.ai.start()
        self.memory_store.start_scheduler()
        self._refresh_monitors_ui()
        self._schedule_ticks()
        # 首次使用：没有任何语音识别模型时弹窗引导下载（模型不随仓库分发）
        self.root.after(1800, self._check_first_run_model)

    def _current_tts_pid(self) -> str:
        return provider_label_to_id(self.tts_provider_label_var.get())

    def _voice_id_to_label(self, vid, pid: str = ""):
        pid = pid or (self._current_tts_pid() if hasattr(self, "tts_provider_label_var") else DEFAULT_TTS_PROVIDER)
        voices = get_provider_voices(pid)
        if pid == "kokoro_local":
            from kokoro_tts import normalize_voice_id
            vid = normalize_voice_id(vid)
        vid = (vid or "").strip()
        for k, label in voices:
            if k == vid:
                return f"{label} [{k}]"
        if vid and pid in ("qwen_tts", "doubao_tts", "openai_compat") and not vid.startswith(("kokoro_", "zh-CN-")):
            return vid
        return f"{voices[0][1]} [{voices[0][0]}]"

    def _voice_label_to_id(self, label, pid: str = ""):
        pid = pid or (self._current_tts_pid() if hasattr(self, "tts_provider_label_var") else DEFAULT_TTS_PROVIDER)
        voices = get_provider_voices(pid)
        s = (label or "").strip()
        if "[" in s and s.endswith("]"):
            inner = s[s.rfind("[") + 1:-1].strip()
            if inner:
                return inner
        for k, lbl in voices:
            if s == k or s == lbl or k in s or lbl in s:
                return k
        return s or voices[0][0]

    def _post_ui(self, fn, delay_ms: int = 0):
        """线程安全地投递任务到 Tkinter 主线程，绝不在后台线程调用 self.root.after()！"""
        try:
            self._ui_q.put_nowait((fn, int(delay_ms or 0)))
        except Exception:
            pass

    def _refresh_ai_cfg_cache(self):
        self._tray_paused = bool(self.paused_var.get())
        self._tray_autostart = bool(self.autostart_var.get())
        if hasattr(self, "conn_mode_var"):
            self._conn_mode_cache = self.conn_mode_var.get()
        self._off_mode_cache = self.off_mode_var.get()
        self._guard_input_cache = bool(self.guard_input_var.get())
        try:
            self._min_bright_cache = int(self.min_bright_var.get())
            self._dim_sec_cache = int(self.dim_sec_var.get())
            self._off_sec_cache = int(self.off_sec_var.get())
        except Exception:
            pass
        dmode = self.dialog_mode_var.get()
        try:
            vp_thr = float(self.vp_threshold_var.get())
        except Exception:
            vp_thr = 0.48
        self._ai_cfg_cache = {
            "ai_enabled": bool(self.ai_enabled_var.get()),
            "ai_base_url": self.ai_base_url_var.get().strip(),
            "ai_api_key": self.ai_api_key_var.get().strip(),
            "ai_provider_keys": {
                **self._ai_provider_keys,
                **({self.ai_preset_var.get(): self.ai_api_key_var.get().strip()} if self.ai_api_key_var.get().strip() else {}),
            },
            "ai_model": self.ai_model_var.get().strip(),
            "wake_words": self.wake_words_var.get().strip(),
            "free_talk": (dmode == "free_talk"),
            "dialog_mode": dmode,
            "vp_threshold": vp_thr,
            "vp_strict_owner": bool(self.vp_strict_owner_var.get()),
            "allow_clarify": bool(self.allow_clarify_var.get()),
            "gaze_boost": bool(self.gaze_boost_var.get()),
            "tts_provider": self._current_tts_pid(),
            "tts_api_key": self.tts_api_key_var.get().strip(),
            "tts_base_url": self.tts_base_url_var.get().strip(),
            "tts_model": self.tts_model_var.get().strip(),
            "tts_voice": self._voice_label_to_id(self.tts_voice_label_var.get()),
            "tts_volume": float(self.cfg.get("tts_volume", 0.85)),
            "asr_model": self.asr_model_var.get().strip() or "base",
        }

    def _snapshot_ai_cfg(self):
        # 纯字典副本，供后台线程安全读取（绝不跨线程访问 Tkinter Variable！）
        return dict(self._ai_cfg_cache)

    def _build_ui(self):
        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True, padx=8, pady=8)
        self.nb = nb

        tab_ctrl = ttk.Frame(nb)
        tab_ai = ttk.Frame(nb)
        tab_cam = ttk.Frame(nb)
        tab_mem = ttk.Frame(nb)
        tab_screen = ttk.Frame(nb)
        self.tab_ctrl = tab_ctrl
        self.tab_ai = tab_ai
        self.tab_cam = tab_cam
        self.tab_mem = tab_mem
        self.tab_screen = tab_screen
        nb.add(tab_ctrl, text="  控屏与设备连接  ")
        nb.add(tab_ai, text="  AI 语音对话与识物  ")
        nb.add(tab_cam, text="  摄像头实时画面  ")
        nb.add(tab_mem, text="  🧠 记忆星图与提醒  ")
        nb.add(tab_screen, text="  🖥 读屏与双轨控电脑  ")

        self._build_ctrl_tab(tab_ctrl)
        self._build_ai_tab(tab_ai)
        self._build_cam_tab(tab_cam)
        self._mem_tab_ui = MemoryStarTab(
            tab_mem,
            store=self.memory_store,
            on_log=self.log,
            on_test_speak=self.ai.announce_reminder,
        )
        self._screen_tab_ui = ScreenControlTab(
            tab_screen,
            guard=self.screen_guard,
            controller=self.computer_ctrl,
            screen_enabled_var=self.screen_read_enabled_var,
            allow_all_var=self.screen_allow_all_var,
            ctrl_enabled_var=self.computer_use_enabled_var,
            l2_auto_var=self.computer_l2_auto_var,
            on_policy_change=self._persist_cfg,
            on_log=self.log,
            prewarm_var=self.computer_prewarm_var,
            gpu_ocr_var=self.computer_gpu_ocr_var,
            local_vlm_var=self.computer_local_vlm_var,
            local_vlm_model_var=self.computer_local_vlm_model_var,
            max_steps_var=self.computer_max_steps_var,
        )
        nb.bind("<<NotebookTabChanged>>", self._on_tab_changed)

    def _on_memory_changed(self):
        if self._mem_tab_ui is not None:
            self._post_ui(self._mem_tab_ui.refresh_all)

    def _on_reminder_due(self, item):
        self.ai.announce_reminder(item.content)
        self._on_memory_changed()
        self._post_ui(lambda txt=item.content: self._show_reminder_toast(txt))

    def _show_reminder_toast(self, content: str):
        try:
            if self.tray_icon and hasattr(self.tray_icon, "notify"):
                self.tray_icon.notify(content, "Lumo (咯莫) 定时提醒")
        except Exception:
            pass

    def _build_ctrl_tab(self, parent):
        pad = {"padx": 8, "pady": 5}

        # 1. 连接与在座状态
        # 关键：状态文字【必须】用 pack + anchor="w" 单独占一个容器。
        # 原来用 grid(columnspan=5) 时，心跳每 1.5s 刷新一次文本，
        # "占座:30%"→"41%"、"离开:0s"→"120s" 这类长度变化会重新分配 5 个 grid 列的宽度，
        # 把下面那排按钮（USB串口/刷新串口/切换模式）左右推来推去 —— 就是那个抖动。
        frm_status = ttk.LabelFrame(parent, text="连接与在座感知状态", padding=8)
        frm_status.pack(fill="x", **pad)

        self.lbl_conn = ttk.Label(frm_status, text="还没有选择机器人。配好网后，它会出现在下面的列表里。", font=("微软雅黑", 10, "bold"))
        self.lbl_conn.pack(anchor="w")

        self.lbl_face = ttk.Label(frm_status, text="感知状态：尚未收到数据", font=("微软雅黑", 10))
        self.lbl_face.pack(anchor="w", pady=(2, 0))

        frm_dev = ttk.LabelFrame(parent, text="机器人设备列表（自动发现局域网 Wi-Fi 与附近蓝牙）", padding=8)
        frm_dev.pack(fill="x", **pad)

        mode_row = ttk.Frame(frm_dev)
        mode_row.pack(fill="x", pady=(0, 4))
        ttk.Label(mode_row, text="连接模式:").pack(side="left")
        ttk.Radiobutton(
            mode_row, text="单连接模式（推荐，蓝牙配网时安全保留旧连接防断档）",
            variable=self.conn_mode_var, value="single", command=self._on_conn_mode_change
        ).pack(side="left", padx=6)
        ttk.Radiobutton(
            mode_row, text="多连接模式（同时连接多台机器人）",
            variable=self.conn_mode_var, value="multi", command=self._on_conn_mode_change
        ).pack(side="left", padx=6)

        ttk.Label(
            frm_dev,
            text="说明：日常同 Wi-Fi 下无需连蓝牙即可全功能对话/控屏；蓝牙用于无手机初次配网或换网救场。手机配网请连热点 DeskBot-S3-xxxx 打开 192.168.4.1。",
            wraplength=760,
            justify="left",
            foreground="#4b5563",
        ).pack(anchor="w", pady=(0, 6))

        cols = ("name", "ssid", "addr", "note", "state")
        self.tree_dev = ttk.Treeview(frm_dev, columns=cols, show="headings", height=5)
        for col, title, width in (
            ("name", "机器人名称", 145),
            ("ssid", "所在 Wi-Fi", 125),
            ("addr", "IP / 蓝牙", 155),
            ("note", "备注", 105),
            ("state", "连接状态", 145),
        ):
            self.tree_dev.heading(col, text=title)
            self.tree_dev.column(col, width=width, anchor="w")
        self.tree_dev.pack(fill="x")
        self.tree_dev.bind("<Double-1>", lambda _e: self._connect_selected())
        self.tree_dev.bind("<<TreeviewSelect>>", lambda _e: self._update_wifi_target_label())

        dev_btns = ttk.Frame(frm_dev)
        dev_btns.pack(fill="x", pady=(6, 0))
        ttk.Button(dev_btns, text="连接选中", command=self._connect_selected).pack(side="left", padx=(0, 5))
        ttk.Button(dev_btns, text="连/断蓝牙", command=self._toggle_selected_ble).pack(side="left", padx=(0, 5))
        ttk.Button(dev_btns, text="断开选中", command=self._disconnect_robot).pack(side="left", padx=(0, 5))
        ttk.Button(dev_btns, text="扫描蓝牙", command=self._scan_ble_now).pack(side="left", padx=(0, 5))
        ttk.Button(dev_btns, text="手动添加", command=self._add_robot).pack(side="left", padx=(0, 5))
        ttk.Button(dev_btns, text="改备注", command=self._rename_robot).pack(side="left", padx=(0, 5))
        ttk.Button(dev_btns, text="删除", command=self._delete_robot).pack(side="left")

        # 2. 连接方式（按钮单独一格，不再受状态文字宽度影响）
        frm_top = ttk.LabelFrame(parent, text="连接方式 / 串口", padding=8)
        frm_top.pack(fill="x", **pad)

        ttk.Label(frm_top, text="USB串口:").grid(row=0, column=0, sticky="w")
        self.cmb_port = ttk.Combobox(frm_top, textvariable=self.port_var, width=10, state="readonly")
        self.cmb_port.grid(row=0, column=1, sticky="w", padx=4)
        self.cmb_port.bind("<<ComboboxSelected>>", self._on_port_change)
        ttk.Button(frm_top, text="刷新串口", command=self._refresh_ports).grid(row=0, column=2, sticky="w", padx=4)
        ttk.Button(frm_top, text="切换【纯USB有线(关屏)】", command=lambda: self._switch_board_mode(1)).grid(row=0, column=3, sticky="w", padx=4)
        ttk.Button(frm_top, text="切换【亮屏Wi-Fi+BLE】", command=lambda: self._switch_board_mode(0)).grid(row=0, column=4, sticky="w", padx=4)
        self._refresh_ports()

        # 2. 双屏 DDC/CI 与空座标定
        frm_disp = ttk.LabelFrame(parent, text="双显示器 DDC/CI 控制 & 空座位背景标定", padding=8)
        frm_disp.pack(fill="x", **pad)

        self.lbl_monitors = ttk.Label(frm_disp, text="正在检测显示器...", font=("微软雅黑", 9))
        self.lbl_monitors.pack(anchor="w", pady=(0, 6))

        btn_row = ttk.Frame(frm_disp)
        btn_row.pack(fill="x")
        ttk.Button(btn_row, text="刷新亮度", command=self._refresh_monitors_ui).pack(side="left", padx=(0, 5))
        ttk.Button(btn_row, text="采集空座位背景(5秒后)", command=self._calibrate_empty_seat).pack(side="left", padx=5)
        ttk.Button(btn_row, text="测试调暗", command=lambda: self._run_async(lambda: self.disp.dim_monitors(self.min_bright_var.get()))).pack(side="left", padx=5)
        ttk.Button(btn_row, text="测试极黑/息屏", command=self._manual_test_off).pack(side="left", padx=5)
        ttk.Button(btn_row, text="恢复原亮度", command=lambda: self._run_async(lambda: self.disp.wake_and_restore("手动恢复"))).pack(side="left", padx=5)

        # 3. 策略、托盘开机自启与配网
        frm_cfg = ttk.LabelFrame(parent, text="控屏策略 · 系统托盘 · Wi-Fi 热点配网 (AI语音需要连热点/Wi-Fi)", padding=8)
        frm_cfg.pack(fill="x", **pad)

        r1 = ttk.Frame(frm_cfg)
        r1.pack(fill="x", pady=2)
        ttk.Checkbutton(r1, text="开机自动启动（静默运行在右下角托盘）", variable=self.autostart_var, command=self._toggle_autostart).pack(side="left", padx=(0, 14))
        ttk.Checkbutton(r1, text="暂停自动控屏", variable=self.paused_var).pack(side="left", padx=(0, 14))
        ttk.Button(r1, text="隐藏到托盘", command=self.hide_to_tray).pack(side="right")

        r1b = ttk.Frame(frm_cfg)
        r1b.pack(fill="x", pady=2)
        ttk.Checkbutton(r1b, text="键鼠活跃(20s内)阻止调暗/息屏（动键鼠立即亮屏）", variable=self.guard_input_var, command=self._persist_cfg).pack(side="left")

        r_mode = ttk.Frame(frm_cfg)
        r_mode.pack(fill="x", pady=4)
        ttk.Label(r_mode, text="息屏方式:").pack(side="left")
        ttk.Radiobutton(
            r_mode, text="安全极黑省电（推荐：防DP断连/不掉Wallpaper Engine）",
            variable=self.off_mode_var, value="safe_black", command=self._on_off_mode_change
        ).pack(side="left", padx=6)
        ttk.Radiobutton(
            r_mode, text="硬件断电息屏（单次触发）",
            variable=self.off_mode_var, value="hw_power_off", command=self._on_off_mode_change
        ).pack(side="left", padx=6)

        r2 = ttk.Frame(frm_cfg)
        r2.pack(fill="x", pady=5)
        ttk.Label(r2, text="调暗(秒):").pack(side="left")
        ttk.Spinbox(r2, from_=5, to=600, textvariable=self.dim_sec_var, width=5).pack(side="left", padx=(3, 12))
        ttk.Label(r2, text="息屏(秒):").pack(side="left")
        ttk.Spinbox(r2, from_=15, to=1800, textvariable=self.off_sec_var, width=5).pack(side="left", padx=(3, 12))
        ttk.Label(r2, text="最低亮度(%):").pack(side="left")
        ttk.Spinbox(r2, from_=0, to=30, textvariable=self.min_bright_var, width=4).pack(side="left", padx=(3, 10))
        ttk.Button(r2, text="保存并同步阈值", command=self._sync_thresholds).pack(side="left")

        r3 = ttk.Frame(frm_cfg)
        r3.pack(fill="x", pady=(4, 0))
        ttk.Label(r3, text="Wi-Fi名(2.4GHz):").pack(side="left")
        ttk.Entry(r3, textvariable=self.ssid_var, width=16).pack(side="left", padx=4)
        ttk.Label(r3, text="密码:").pack(side="left")
        ttk.Entry(r3, textvariable=self.pass_var, width=14, show="*").pack(side="left", padx=4)
        ttk.Button(r3, text="推送Wi-Fi给选中设备", command=self._send_wifi_cfg).pack(side="left", padx=4)
        self.lbl_wifi_target = ttk.Label(r3, text="目标: 自动选择", font=("微软雅黑", 8), foreground="#2563eb")
        self.lbl_wifi_target.pack(side="left", padx=(4, 0))

        # 4. 日志区（智能跟随滚动：往上翻看旧日志时绝不强行拉回底部）
        frm_log = ttk.LabelFrame(parent, text="系统运行日志", padding=6)
        frm_log.pack(fill="both", expand=True, **pad)
        log_bar = ttk.Frame(frm_log)
        log_bar.pack(fill="x", pady=(0, 4))
        self.log_autoscroll_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            log_bar,
            text="在底部时自动跟随新日志（向上滚动翻阅时自动暂停，不抢视野）",
            variable=self.log_autoscroll_var,
        ).pack(side="left")
        ttk.Button(log_bar, text="清空", width=6, command=self._clear_log_view).pack(side="right", padx=(4, 0))
        ttk.Button(log_bar, text="⬇ 回到底部", width=10, command=self._scroll_log_bottom).pack(side="right")

        log_wrap = ttk.Frame(frm_log)
        log_wrap.pack(fill="both", expand=True)
        log_sb = ttk.Scrollbar(log_wrap, orient="vertical")
        log_sb.pack(side="right", fill="y")
        self.txt_log = tk.Text(
            log_wrap, height=10, font=("Consolas", 9), state="disabled", yscrollcommand=log_sb.set
        )
        self.txt_log.pack(side="left", fill="both", expand=True)
        log_sb.config(command=self.txt_log.yview)

    def _build_ai_tab(self, parent):
        pad = {"padx": 8, "pady": 5}

        # 1. 语音通道状态与开关
        frm_st = ttk.LabelFrame(parent, text="AI 语音与视觉通道状态 (TCP 19528)", padding=8)
        frm_st.pack(fill="x", **pad)

        row_st = ttk.Frame(frm_st)
        row_st.pack(fill="x")
        self.lbl_ai_status = ttk.Label(row_st, text="等待设备连入 Wi-Fi / 电脑移动热点...", font=("微软雅黑", 10, "bold"), foreground="gray")
        self.lbl_ai_status.pack(side="left")

        row_sw = ttk.Frame(frm_st)
        row_sw.pack(fill="x", pady=(6, 0))
        ttk.Checkbutton(row_sw, text="启用 AI 语音对话网关", variable=self.ai_enabled_var, command=self._persist_cfg).pack(side="left", padx=(0, 14))
        ttk.Button(row_sw, text="清空记忆", command=self.ai.clear_history).pack(side="right")

        row_dm = ttk.Frame(frm_st)
        row_dm.pack(fill="x", pady=(4, 0))
        ttk.Label(row_dm, text="触发模式:").pack(side="left")
        ttk.Radiobutton(
            row_dm, text="自然感知免唤醒（声纹+眼神+语境，推荐）",
            variable=self.dialog_mode_var, value="natural", command=self._on_dialog_mode_change
        ).pack(side="left", padx=(6, 10))
        ttk.Radiobutton(
            row_dm, text="唤醒词模式",
            variable=self.dialog_mode_var, value="wake_word", command=self._on_dialog_mode_change
        ).pack(side="left", padx=(0, 10))
        ttk.Radiobutton(
            row_dm, text="全免唤醒直聊",
            variable=self.dialog_mode_var, value="free_talk", command=self._on_dialog_mode_change
        ).pack(side="left")

        # 1b. v1.0.2 声纹识别与眼神注视感知
        frm_vp = ttk.LabelFrame(parent, text="声纹识别 · 眼神瞥视 · 自然对话感知 (v1.0.2)", padding=7)
        frm_vp.pack(fill="x", **pad)

        vp_r1 = ttk.Frame(frm_vp)
        vp_r1.pack(fill="x", pady=(0, 4))
        self.lbl_vp_status = ttk.Label(vp_r1, text="", font=("微软雅黑", 9, "bold"), foreground="#1d4ed8")
        self.lbl_vp_status.pack(side="left")

        vp_btns = ttk.Frame(frm_vp)
        vp_btns.pack(fill="x", pady=(0, 4))
        self.btn_vp_enroll = ttk.Button(vp_btns, text="🎙 录入主人声纹(向导)", command=self._toggle_vp_enroll)
        self.btn_vp_enroll.pack(side="left", padx=(0, 6))
        ttk.Button(vp_btns, text="➕ 追加1句", command=self._append_vp_sample).pack(side="left", padx=(0, 6))
        ttk.Button(vp_btns, text="清空声纹", command=self._clear_vp_profile).pack(side="left", padx=(0, 6))
        self.btn_vp_dl = ttk.Button(vp_btns, text="下载CAM++模型", command=self._download_vp_model)
        self.btn_vp_dl.pack(side="left")

        vp_r2 = ttk.Frame(frm_vp)
        vp_r2.pack(fill="x", pady=2)
        ttk.Checkbutton(vp_r2, text="启用主人声纹识别（仅认主人/防旁人）", variable=self.vp_strict_owner_var, command=self._persist_cfg).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(vp_r2, text="眼神/瞥视感知", variable=self.gaze_boost_var, command=self._persist_cfg).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(vp_r2, text="拿不准时反问(\"问我吗?\")", variable=self.allow_clarify_var, command=self._persist_cfg).pack(side="left", padx=(0, 10))
        ttk.Label(vp_r2, text="声纹阈值:").pack(side="left")
        ttk.Spinbox(vp_r2, from_=0.30, to=0.75, increment=0.02, textvariable=self.vp_threshold_var, width=5, command=self._persist_cfg).pack(side="left", padx=3)

        self.lbl_att_live = ttk.Label(
            frm_vp,
            text="实时感知：等待机器人注视与语音数据（关闭唤醒词也可安静待命，瞥一眼或直接问它就会回应）",
            font=("微软雅黑", 8),
            foreground="#475569",
        )
        self.lbl_att_live.pack(anchor="w", pady=(3, 0))
        self._refresh_vp_ui()

        # 2. 模型与语音配置（精简为 3 行消费者级布局，接口 URL/集群/本机检测归入二级「⚙ 高级设置」）
        frm_m = ttk.LabelFrame(parent, text="大模型与语音配置（选好服务商并填 API Key 即可开聊，URL 在「高级设置」里调整）", padding=8)
        frm_m.pack(fill="x", **pad)

        # 第 1 行：服务商 + 模型下拉 + 高级设置 + 保存
        r_p = ttk.Frame(frm_m)
        r_p.pack(fill="x", pady=3)
        ttk.Label(r_p, text="服务商:").pack(side="left")
        cmb_preset = ttk.Combobox(r_p, textvariable=self.ai_preset_var, values=list(AI_PRESETS.keys()), width=28, state="readonly")
        cmb_preset.pack(side="left", padx=4)
        cmb_preset.bind("<<ComboboxSelected>>", self._on_preset_change)

        ttk.Label(r_p, text="模型:").pack(side="left", padx=(6, 0))
        init_models = list(AI_PRESETS.get(self.ai_preset_var.get(), {}).get("models") or [])
        self.cmb_model = ttk.Combobox(r_p, textvariable=self.ai_model_var, values=init_models, width=26)
        self.cmb_model.pack(side="left", padx=4)
        self.cmb_model.bind("<<ComboboxSelected>>", lambda _e: self._persist_cfg())

        ttk.Button(r_p, text="保存 AI 配置", command=self._save_ai_cfg).pack(side="right")
        ttk.Button(r_p, text="⚙ 高级设置", command=self._open_ai_advanced_dialog).pack(side="right", padx=(0, 6))

        # 第 2 行：API Key + 唤醒词
        r_k = ttk.Frame(frm_m)
        r_k.pack(fill="x", pady=3)
        ttk.Label(r_k, text="API Key:").pack(side="left")
        ttk.Entry(r_k, textvariable=self.ai_api_key_var, width=42, show="*").pack(side="left", padx=4)
        ttk.Label(r_k, text="唤醒词:").pack(side="left", padx=(10, 0))
        ttk.Entry(r_k, textvariable=self.wake_words_var, width=26).pack(side="left", padx=4, fill="x", expand=True)

        # 第 3 行：语音合成 + 音色 + 试听 + TTS Key + 识别模型
        r_v = ttk.Frame(frm_m)
        r_v.pack(fill="x", pady=3)
        ttk.Label(r_v, text="语音合成:").pack(side="left")
        provider_labels = [lbl for _pid, lbl in TTS_PROVIDERS]
        self.cmb_tts_provider = ttk.Combobox(
            r_v, textvariable=self.tts_provider_label_var, values=provider_labels, width=28, state="readonly"
        )
        self.cmb_tts_provider.pack(side="left", padx=4)
        self.cmb_tts_provider.bind("<<ComboboxSelected>>", self._on_tts_provider_change)

        ttk.Label(r_v, text="音色:").pack(side="left", padx=(4, 0))
        init_voices = [f"{lbl} [{vid}]" for vid, lbl in get_provider_voices(self._current_tts_pid())]
        self.cmb_tts_voice = ttk.Combobox(
            r_v, textvariable=self.tts_voice_label_var, values=init_voices, width=22
        )
        self.cmb_tts_voice.pack(side="left", padx=4)
        self.cmb_tts_voice.bind("<<ComboboxSelected>>", lambda _e: self._persist_cfg())
        ttk.Button(r_v, text="试听", width=5, command=self._test_tts_voice).pack(side="left", padx=2)

        ttk.Label(r_v, text="TTS Key:").pack(side="left", padx=(6, 0))
        ttk.Entry(r_v, textvariable=self.tts_api_key_var, width=16, show="*").pack(side="left", padx=3)

        ttk.Label(r_v, text="识别:").pack(side="left", padx=(4, 0))
        self.cmb_asr = ttk.Combobox(r_v, textvariable=self.asr_model_var, values=ASR_MODEL_CHOICES,
                                    width=6, state="readonly")
        self.cmb_asr.pack(side="left", padx=2)
        self.cmb_asr.bind("<<ComboboxSelected>>", self._on_asr_model_change)
        self.lbl_tts_hint = None

        # 3. 互动对话区 + 800x600 高清抓拍预览
        frm_body = ttk.Frame(parent)
        frm_body.pack(fill="both", expand=True, **pad)

        # 左侧聊天框
        frm_chat = ttk.LabelFrame(frm_body, text="对话记录（对小板说“小智，帮我看看这是啥”将自动拍800x600高清图）", padding=6)
        frm_chat.pack(side="left", fill="both", expand=True, padx=(0, 6))

        self.txt_chat = tk.Text(frm_chat, font=("微软雅黑", 9), state="disabled", wrap="word")
        self.txt_chat.pack(fill="both", expand=True, pady=(0, 6))
        self.txt_chat.tag_config("user", foreground="#1d4ed8", font=("微软雅黑", 9, "bold"))
        self.txt_chat.tag_config("ai", foreground="#047857", font=("微软雅黑", 9))
        self.txt_chat.tag_config("sys", foreground="#6b7280", font=("微软雅黑", 8))

        inp_row = ttk.Frame(frm_chat)
        inp_row.pack(fill="x")
        ent = ttk.Entry(inp_row, textvariable=self.manual_input_var)
        ent.pack(side="left", fill="x", expand=True, padx=(0, 4))
        ent.bind("<Return>", lambda _e: self._send_manual_chat(with_photo=False))
        ttk.Button(inp_row, text="发送文字", command=lambda: self._send_manual_chat(with_photo=False)).pack(side="left", padx=2)
        ttk.Button(inp_row, text="📷 拍照问一问", command=lambda: self._send_manual_chat(with_photo=True)).pack(side="left", padx=2)

        # 右侧 800x600 高清图预览
        frm_cam = ttk.LabelFrame(frm_body, text="800x600 高清抓拍预览", padding=6, width=256)
        frm_cam.pack(side="right", fill="y")

        self.lbl_snap_img = ttk.Label(frm_cam, text="尚未抓拍\n\n喊“小智，看看这个”\n或点下方按钮抓拍", anchor="center", justify="center", width=30)
        self.lbl_snap_img.pack(fill="both", expand=True, pady=6)

        self.lbl_snap_info = ttk.Label(frm_cam, text="分辨率: 等待抓拍", font=("微软雅黑", 8), foreground="gray")
        self.lbl_snap_info.pack(pady=(0, 4))

        ttk.Button(frm_cam, text="📷 仅抓拍 800x600 测试", command=self._test_snap_only).pack(fill="x", pady=2)

    # ---------------- 摄像头实时画面标签页（无需改固件，复用 TCP 19528 低开销取景流） ----------------
    def _build_cam_tab(self, parent):
        pad = {"padx": 8, "pady": 5}

        frm_top = ttk.LabelFrame(parent, text="实时画面控制（离开此页或最小化会自动暂停，零额外带宽占用）", padding=8)
        frm_top.pack(fill="x", **pad)

        r1 = ttk.Frame(frm_top)
        r1.pack(fill="x")
        self.btn_cam_toggle = ttk.Button(r1, text="▶ 开启实时预览", command=self._toggle_cam_stream, width=16)
        self.btn_cam_toggle.pack(side="left", padx=(0, 8))

        ttk.Label(r1, text="刷新率:").pack(side="left")
        cmb_fps = ttk.Combobox(
            r1,
            textvariable=self.cam_fps_var,
            values=["省流 (2 FPS)", "流畅 (5 FPS)", "高刷 (8 FPS)"],
            state="readonly",
            width=13,
        )
        cmb_fps.pack(side="left", padx=(4, 10))
        cmb_fps.bind("<<ComboboxSelected>>", self._on_cam_fps_change)

        ttk.Checkbutton(
            r1, text="水平镜像(自拍视角)", variable=self.cam_mirror_var, command=self._on_cam_mirror_change
        ).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(
            r1, text="切到此页自动开启", variable=self.cam_auto_var
        ).pack(side="left", padx=(0, 10))
        ttk.Button(r1, text="📷 抓拍保存", command=self._save_live_frame).pack(side="right")

        self.lbl_cam_stats = ttk.Label(
            frm_top,
            text="状态：未开启 · 确保电脑与机器人连在同一 Wi-Fi 且语音视觉通道就绪后点击“开启实时预览”",
            font=("微软雅黑", 9),
            foreground="#475569",
        )
        self.lbl_cam_stats.pack(anchor="w", pady=(6, 0))

        # 居中大画幅实时视频区（640x480 4:3 等比平滑放大）
        frm_view = ttk.LabelFrame(parent, text="ESP32-S3 实时摄像头画面 (OV3660)", padding=6)
        frm_view.pack(fill="both", expand=True, **pad)

        self.cam_stage = tk.Frame(frm_view, bg="#0f172a")
        self.cam_stage.pack(fill="both", expand=True)
        self.lbl_cam_video = tk.Label(
            self.cam_stage,
            text="尚未开启摄像头实时画面\n\n点击上方“▶ 开启实时预览”即可查看板端镜头画面\n（可边看画面边调整摆放角度与距离，40~75cm 人脸识别最准）",
            bg="#0f172a",
            fg="#94a3b8",
            font=("微软雅黑", 11),
            justify="center",
        )
        self.lbl_cam_video.pack(fill="both", expand=True)

        # 底部实时感知 HUD（方便对着画面调距离、亮度与注视度）
        frm_hud = ttk.LabelFrame(parent, text="实时在座与注视感知 HUD（边看镜头边调角度）", padding=8)
        frm_hud.pack(fill="x", **pad)
        self.lbl_cam_hud = ttk.Label(
            frm_hud,
            text="等待板端感知数据…（最佳人脸距离约 40~75 cm，避免紧贴镜头虚焦）",
            font=("微软雅黑", 9, "bold"),
            foreground="#0f172a",
        )
        self.lbl_cam_hud.pack(anchor="w")

    def _on_cam_fps_change(self, _evt=None):
        txt = self.cam_fps_var.get()
        if "8" in txt:
            self._cam_fps_val = 8.0
        elif "2" in txt:
            self._cam_fps_val = 2.0
        else:
            self._cam_fps_val = 5.0

    def _on_cam_mirror_change(self):
        self._cam_mirror = bool(self.cam_mirror_var.get())

    def _on_tab_changed(self, _evt=None):
        try:
            cur = self.nb.select()
            on_cam = (cur == str(self.tab_cam))
        except Exception:
            return
        if on_cam:
            if self.cam_auto_var.get() and self.ai.connected and not self._cam_streaming:
                self._start_cam_stream()
        else:
            if self._cam_streaming:
                self._stop_cam_stream(silent=True)

    def _toggle_cam_stream(self):
        if self._cam_streaming:
            self._stop_cam_stream()
        else:
            self._start_cam_stream()

    def _start_cam_stream(self):
        if not HAS_PIL:
            messagebox.showwarning("缺少 Pillow", "请先安装 pillow：pip install pillow")
            return
        if not self.ai.connected:
            self.lbl_cam_stats.config(
                text="⚠ 尚未与机器人建立同网 TCP 19528 通道，请先让电脑和机器人连上同一 Wi-Fi！",
                foreground="#dc2626",
            )
            return
        self._on_cam_fps_change()
        self._on_cam_mirror_change()
        self._cam_streaming = True
        self._cam_stream_gen += 1
        gen = self._cam_stream_gen
        self.btn_cam_toggle.config(text="⏹ 停止实时预览")
        self.lbl_cam_stats.config(text="正在连接摄像头实时画面…", foreground="#0369a1")
        threading.Thread(target=self._cam_stream_loop, args=(gen,), daemon=True, name="cam_live").start()

    def _stop_cam_stream(self, silent: bool = False):
        self._cam_streaming = False
        self._cam_stream_gen += 1
        if hasattr(self, "btn_cam_toggle"):
            try:
                self.btn_cam_toggle.config(text="▶ 开启实时预览")
                if not silent:
                    self.lbl_cam_stats.config(text="状态：已停止实时预览", foreground="#475569")
                else:
                    self.lbl_cam_stats.config(text="状态：已自动暂停（切回此页可继续）", foreground="#64748b")
            except Exception:
                pass

    def _cam_stream_loop(self, gen: int):
        fps_cnt = 0
        fps_t0 = time.time()
        fps_disp = 0.0
        fail_streak = 0
        flip_code = getattr(getattr(Image, "Transpose", Image), "FLIP_LEFT_RIGHT", 0)
        resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR", 2)

        while self._cam_streaming and self._cam_stream_gen == gen:
            target_fps = max(1.0, float(self._cam_fps_val))
            interval = 1.0 / target_fps
            t0 = time.time()

            if not self.ai.connected:
                self._post_ui(lambda: self.lbl_cam_stats.config(
                    text="⚠ 语音视觉通道断开，等待机器人重新同网连上…", foreground="#d97706"
                ) if self._cam_streaming and self._cam_stream_gen == gen else None)
                time.sleep(0.5)
                continue

            jpg = self.ai.request_live_frame(timeout=1.6)
            dt_ms = (time.time() - t0) * 1000.0
            if not jpg:
                fail_streak += 1
                if fail_streak >= 4:
                    self._post_ui(lambda: self.lbl_cam_stats.config(
                        text="等待镜头响应中（若正在 AI 识图抓拍会自动避让）…", foreground="#d97706"
                    ) if self._cam_streaming and self._cam_stream_gen == gen else None)
                time.sleep(0.15)
                continue

            fail_streak = 0
            self._cam_last_jpg = jpg
            fps_cnt += 1
            now = time.time()
            if now - fps_t0 >= 1.0:
                fps_disp = fps_cnt / max(0.001, now - fps_t0)
                fps_cnt = 0
                fps_t0 = now

            if not self._cam_ui_pending:
                try:
                    im = Image.open(io.BytesIO(jpg))
                    orig_w, orig_h = im.size
                    if self._cam_mirror:
                        im = im.transpose(flip_code)
                    # 按 4:3 等比放大到适合窗口的 640x480 清晰画幅
                    im_disp = im.resize((640, 480), resample)
                    kb = len(jpg) / 1024.0
                    stat_txt = (
                        f"🟢 实时预览中 · {fps_disp:.1f} FPS  |  源分辨率 {orig_w}×{orig_h}  |  "
                        f"{kb:.1f} KB/帧  |  延迟 {dt_ms:.0f} ms"
                    )
                    self._cam_ui_pending = True

                    def _render(img=im_disp, st=stat_txt, g=gen):
                        self._cam_ui_pending = False
                        if not self._cam_streaming or self._cam_stream_gen != g:
                            return
                        try:
                            photo = ImageTk.PhotoImage(img)
                            self._cam_photo_ref = photo
                            self.lbl_cam_video.config(image=photo, text="")
                            self.lbl_cam_stats.config(text=st, foreground="#047857")
                        except Exception:
                            pass

                    self._post_ui(_render)
                except Exception:
                    pass

            rem = interval - (time.time() - t0)
            if rem > 0.005:
                time.sleep(rem)

    def _save_live_frame(self):
        jpg = self._cam_last_jpg
        if not jpg:
            if self.ai.connected:
                jpg = self.ai.request_live_frame(timeout=2.0)
        if not jpg:
            messagebox.showinfo("提示", "暂无可保存的画面，请先确保机器人同网在线。")
            return
        snap_dir = os.path.join(APP_DIR, "snapshots")
        os.makedirs(snap_dir, exist_ok=True)
        path = os.path.join(snap_dir, time.strftime("cam_%Y%m%d_%H%M%S.jpg"))
        try:
            with open(path, "wb") as f:
                f.write(jpg)
            self.log(f"[摄像头] 已保存实时抓拍: {path}")
            self.lbl_cam_stats.config(text=f"✅ 已保存抓拍到 snapshots/{os.path.basename(path)}", foreground="#047857")
        except Exception as e:
            messagebox.showerror("保存失败", str(e))

    # ---------------- AI 界面交互 ----------------
    def _on_preset_change(self, _evt=None):
        old_name = getattr(self, "_last_ai_preset", "")
        old_key = self.ai_api_key_var.get().strip()
        if old_name and old_key:
            self._ai_provider_keys[old_name] = old_key

        name = self.ai_preset_var.get()
        self._last_ai_preset = name
        p = AI_PRESETS.get(name)
        if p:
            if p["base_url"]:
                self.ai_base_url_var.set(p["base_url"])
            models = list(p.get("models") or [])
            if hasattr(self, "cmb_model"):
                self.cmb_model["values"] = models
            if p["model"]:
                self.ai_model_var.set(p["model"])
            saved_key = self._ai_provider_keys.get(name, "")
            self.ai_api_key_var.set(saved_key if saved_key else p["api_key"])
            self._persist_cfg()
            self.log(f"[AI配置] 已切换服务商: {name}（默认模型: {self.ai_model_var.get()}）")

    def _open_ai_advanced_dialog(self):
        """二级「⚙ 高级设置」弹窗：收纳 Base URL、TTS 接口 URL、TTS 模型/集群与本机 Ollama 检测。"""
        win = tk.Toplevel(self.root)
        win.title("⚙ AI 与语音高级设置")
        win.geometry("580x270")
        win.resizable(False, False)
        win.transient(self.root)
        win.grab_set()

        pad = {"padx": 12, "pady": 6}
        frm_llm = ttk.LabelFrame(win, text="大模型接口高级选项（仅自定义中转/代理或本地 Ollama 时需要修改）", padding=8)
        frm_llm.pack(fill="x", **pad)

        r1 = ttk.Frame(frm_llm)
        r1.pack(fill="x", pady=3)
        ttk.Label(r1, text="Base URL:", width=12).pack(side="left")
        ttk.Entry(r1, textvariable=self.ai_base_url_var).pack(side="left", fill="x", expand=True, padx=4)

        r2 = ttk.Frame(frm_llm)
        r2.pack(fill="x", pady=(4, 0))
        ttk.Button(r2, text="检测本机 Ollama 模型", command=self._detect_ollama).pack(side="left", padx=(0, 6))

        def _reset_urls():
            p = AI_PRESETS.get(self.ai_preset_var.get(), {})
            if p.get("base_url"):
                self.ai_base_url_var.set(p["base_url"])
            tinfo = get_provider_defaults(self._current_tts_pid())
            self.tts_base_url_var.set(tinfo["base_url"])
            self.tts_model_var.set(tinfo["model"])
            self._persist_cfg()

        ttk.Button(r2, text="恢复当前服务商默认地址", command=_reset_urls).pack(side="left")

        frm_tts = ttk.LabelFrame(win, text="语音合成 (TTS) 高级选项", padding=8)
        frm_tts.pack(fill="x", **pad)

        t1 = ttk.Frame(frm_tts)
        t1.pack(fill="x", pady=3)
        ttk.Label(t1, text="TTS 接口 URL:", width=12).pack(side="left")
        ttk.Entry(t1, textvariable=self.tts_base_url_var).pack(side="left", fill="x", expand=True, padx=4)

        t2 = ttk.Frame(frm_tts)
        t2.pack(fill="x", pady=3)
        ttk.Label(t2, text="TTS 模型/集群:", width=12).pack(side="left")
        ttk.Entry(t2, textvariable=self.tts_model_var, width=24).pack(side="left", padx=4)
        ttk.Label(
            t2,
            text=get_provider_defaults(self._current_tts_pid())["key_hint"],
            font=("微软雅黑", 8),
            foreground="#64748b",
        ).pack(side="left", padx=6)

        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=12, pady=(4, 10))

        def _save_close():
            self._save_ai_cfg()
            win.destroy()

        ttk.Button(btns, text="保存并关闭", command=_save_close).pack(side="right")
        ttk.Button(btns, text="关闭", command=win.destroy).pack(side="right", padx=(0, 6))

    def _detect_ollama(self):
        def _work():
            models = list_ollama_models(self.ai_base_url_var.get() or "http://localhost:11434")
            def _ui():
                if models:
                    self.cmb_model["values"] = models
                    # 优先自动选中视觉模型
                    vl = [m for m in models if any(k in m.lower() for k in ("vl", "vision", "llava", "gemma3", "minicpm"))]
                    self.ai_model_var.set(vl[0] if vl else models[0])
                    self.log(f"[Ollama] 检测到本机已安装模型: {', '.join(models)}")
                    self.on_ai_chat("sys", f"检测到本机 Ollama 模型: {', '.join(models)}")
                else:
                    self.log("[Ollama] 未检测到运行中的本机 Ollama (可安装 ollama 后执行 ollama pull qwen2.5vl:7b，或切换云端免费智谱 GLM-4V)")
                    messagebox.showinfo("未检测到 Ollama", "当前未检测到本机运行 Ollama。\n\n你可以：\n1. 在上方下拉选择【智谱 GLM-4V-Flash】或【通义千问】填入免费 API Key；\n2. 或安装 Ollama 后运行 ollama pull qwen2.5vl:7b（5070 Ti 本地秒答！）。")
            self._post_ui(_ui)
        self._run_async(_work)

    def _on_tts_provider_change(self, _evt=None):
        # 切换前先把旧供应商的 Key 记下来，来回切换时不丢 Key
        old_pid = str(self.cfg.get("tts_provider") or DEFAULT_TTS_PROVIDER)
        old_key = self.tts_api_key_var.get().strip()
        if old_pid and old_key:
            self._tts_provider_keys[old_pid] = old_key

        pid = self._current_tts_pid()
        info = get_provider_defaults(pid)
        self.tts_base_url_var.set(info["base_url"])
        self.tts_model_var.set(info["model"])
        self.tts_api_key_var.set(self._tts_provider_keys.get(pid, ""))

        voices = info["voices"]
        vlabels = [f"{lbl} [{vid}]" for vid, lbl in voices]
        if hasattr(self, "cmb_tts_voice"):
            self.cmb_tts_voice["values"] = vlabels
        self.tts_voice_label_var.set(vlabels[0] if vlabels else "")
        if getattr(self, "lbl_tts_hint", None) is not None:
            try:
                self.lbl_tts_hint.config(text=info["key_hint"])
            except Exception:
                pass
        self._persist_cfg()
        self.log(f"[TTS] 已切换语音合成供应商: {provider_id_to_label(pid)}")

    def _test_tts_voice(self):
        self._persist_cfg()
        self.ai.test_tts_async("你好呀，我是咯莫，很高兴认识你！")

    def _save_ai_cfg(self):
        self._persist_cfg()
        self.log("[AI配置] 已保存到 config.json")
        self.on_ai_chat("sys", "AI 参数已保存生效")
        size = self.asr_model_var.get().strip()
        if size and not asr_model_ready(size):
            self._offer_model_download(size)

    # ============================================================
    # 语音识别模型管理（模型不进仓库，首次使用/切换时按需下载）
    # ============================================================
    def _on_asr_model_change(self, _e=None):
        size = self.asr_model_var.get().strip()
        if not size:
            return
        if asr_model_ready(size):
            self.log(f"[模型] 已切换到 {size}（本地已存在）")
            self._persist_cfg()
            self.ai.reload_asr(size)
            return
        self._offer_model_download(size, rollback=True)

    def _offer_model_download(self, size, rollback=False):
        mb = ASR_MODEL_SIZE_MB.get(size, 0)
        ok = messagebox.askyesno(
            "需要下载语音识别模型",
            f"本地还没有「{size}」模型（约 {mb}MB）。\n\n"
            f"下载源：hf-mirror.com（国内镜像），只需下载一次，之后完全离线可用。\n"
            f"建议 small：中文准确率和速度平衡最好。\n\n"
            f"现在开始下载吗？")
        if ok:
            self._start_model_download(size)
        elif rollback:
            existing = [m for m in ASR_MODEL_CHOICES if asr_model_ready(m)]
            back = existing[0] if existing else ""
            self.asr_model_var.set(back)
            if back:
                self.log(f"[模型] 保持使用已有的 {back}")
            else:
                self.log("[模型] 还没有任何本地模型，语音识别暂不可用")

    def _start_model_download(self, size):
        if getattr(self, "_dl_running", False):
            self.log("[模型] 已有下载任务在进行，请稍候…")
            return
        self._dl_running = True
        mb = ASR_MODEL_SIZE_MB.get(size, 0)
        target_dir = asr_model_dir(size)
        self.log(f"[模型] 开始下载 {size}（约 {mb}MB，走 hf-mirror 镜像）…")
        try:
            self.cmb_asr.configure(state="disabled")
        except Exception:
            pass

        last = {"mb": -999.0}

        def _work():
            def _prog(cur_mb):
                if cur_mb - last["mb"] >= 20 or cur_mb <= 0.2:
                    last["mb"] = cur_mb
                    self.log(f"[模型] 下载中 {cur_mb:.0f}/{mb} MB")

            try:
                download_asr_model(size, on_progress=_prog)
                self.log(f"[模型] {size} 下载完成，正在加载到内存…")
                self._post_ui(lambda: self._on_model_downloaded(size))
            except Exception as e:
                self.log(f"[模型] 下载失败: {str(e)[:160]}")
                self.log(f"[模型] 可手动下载后放到: {target_dir}")
            finally:
                self._dl_running = False
                self._post_ui(self._restore_asr_combo)

        threading.Thread(target=_work, daemon=True, name="model_dl").start()

    def _restore_asr_combo(self):
        try:
            self.cmb_asr.configure(state="readonly")
        except Exception:
            pass

    def _on_model_downloaded(self, size):
        self.asr_model_var.set(size)
        self._persist_cfg()
        self.ai.reload_asr(size)
        self.on_ai_chat("sys", f"语音识别模型 {size} 已就绪，可以直接说话了")

    def _check_first_run_model(self):
        size = self.cfg.get("asr_model", "small") or "small"
        if asr_model_ready(size):
            return
        existing = [m for m in ASR_MODEL_CHOICES if asr_model_ready(m)]
        if existing:
            self.asr_model_var.set(existing[0])
            self.cfg["asr_model"] = existing[0]
            self._persist_cfg()
            self.log(f"[模型] 改用已存在的本地模型 {existing[0]}")
            return
        self.log("[模型] 未检测到任何本地语音识别模型，语音识别暂不可用")
        self._offer_model_download(size)

    def _manual_target_ip_and_name(self):
        sel_id = self._selected_device_id()
        with self._dev_lock:
            for did in (sel_id, self.primary_id):
                if did and did in self.devices and did in self.wifi_connected_ids and self.devices[did].get("ip"):
                    rec = self.devices[did]
                    return rec["ip"], rec.get("name") or rec["ip"]
        return "", ""

    def _send_manual_chat(self, with_photo=False):
        q = self.manual_input_var.get().strip()
        if not q:
            q = "帮我看看摄像头前面是什么东西？" if with_photo else ""
        if not q:
            return
        self.manual_input_var.set("")
        self._persist_cfg()
        tip, tname = self._manual_target_ip_and_name()
        self.ai.ask_manual(q, with_photo=with_photo, speak=True, target_ip=tip, target_name=tname)

    def _test_snap_only(self):
        def _work():
            if not self.ai.connected:
                self.log("[视觉] 设备尚未连入 Wi-Fi 语音通道，请先在第一页确保机器人和电脑在同一 Wi-Fi！")
                self.on_ai_chat("sys", "请先连入同一 Wi-Fi 后再抓拍测试")
                return
            tip, tname = self._manual_target_ip_and_name()
            self.log(f"[视觉] 正在向 {tname or '当前机器人'} 请求抓拍测试图...")
            jpg = self.ai.request_hd_snapshot(timeout=8.0, target_ip=tip)
            if jpg:
                self.log(f"[视觉] 测试抓拍成功 ({len(jpg) / 1024:.1f} KB)，已保存到 {self.ai.last_jpg_path}")
            else:
                self.log("[视觉] 抓拍超时，请检查小板状态")
        self._run_async(_work)

    def on_ai_status(self, text, color):
        self._post_ui(lambda: self.lbl_ai_status.config(text=text, foreground=color))

    def _on_dialog_mode_change(self):
        m = self.dialog_mode_var.get()
        self.free_talk_var.set(m == "free_talk")
        self._persist_cfg()
        labels = {
            "natural": "自然感知免唤醒（声纹 + 眼神 + 语境 + 不确定反问）",
            "wake_word": "唤醒词模式",
            "free_talk": "全免唤醒直聊",
        }
        self.log(f"[AI模式] 已切换为：{labels.get(m, m)}")

    def _refresh_vp_ui(self):
        if not hasattr(self, "lbl_vp_status"):
            return
        vp = self.ai.voiceprint
        eng = vp.engine_label()
        cnt = vp.sample_count()
        if vp.is_enrolling():
            self.lbl_vp_status.config(
                text=f"🔴 正在录入主人声纹… 请对着机器人自然说完整句子（已录 {cnt} 条）",
                foreground="#dc2626",
            )
            self.btn_vp_enroll.config(text="⏹ 取消录入")
        else:
            if cnt > 0:
                self.lbl_vp_status.config(
                    text=f"声纹引擎：{eng}  |  主人声纹：已录入 ({cnt} 条样本)",
                    foreground="#047857",
                )
            else:
                self.lbl_vp_status.config(
                    text=f"声纹引擎：{eng}  |  主人声纹：尚未录入（点右侧按钮 10 秒录入）",
                    foreground="#b45309",
                )
            self.btn_vp_enroll.config(text="🎙 录入主人声纹(3句)")
        if voiceprint_model_ready():
            self.btn_vp_dl.config(text="✅ CAM++已就绪", state="disabled")
        else:
            self.btn_vp_dl.config(text="⬇ 下载CAM++(27MB)", state="normal")

    def _on_vp_enroll_update(self, info: dict):
        self._post_ui(self._refresh_vp_ui)
        wiz = self._vp_wizard
        if wiz is not None:
            self._post_ui(lambda i=dict(info), w=wiz: w.on_event(i))
        if info.get("done"):
            self._post_ui(lambda: self.lbl_att_live.config(
                text=f"主人声纹录入完成（共 {info.get('total', 0)} 条样本），现在关闭唤醒词也可以只认你啦！",
                foreground="#047857",
            ))

    def _open_vp_wizard(self, target_samples: int = 3, append: bool = False):
        if self._vp_wizard is not None:
            try:
                if self._vp_wizard.win.winfo_exists():
                    self._vp_wizard.win.lift()
                    self._vp_wizard.win.focus_force()
                    return
            except Exception:
                self._vp_wizard = None
        if not self.ai.connected:
            my_ips = ", ".join(ip for ip, *_ in list_real_ipv4_interfaces()) or "无局域网IP"
            messagebox.showwarning(
                "语音通道尚未真正连通",
                "请先确认电脑与机器人连在【同一个 Wi-Fi / 热点】下，"
                "并且上方语音通道变为绿色“语音+视觉通道已就绪”后再开始录入声纹。\n\n"
                f"当前电脑真实局域网 IP：{my_ips}\n"
                "提示：若开启了 Clash / Meta 代理的 TUN 模式，请关闭 TUN 或在代理里放行局域网网段。",
            )
            return
        self.ai.prewarm_enroll_tts()
        self.ai.voiceprint.begin_enrollment(
            target_samples=target_samples, append=append, on_update=self._on_vp_enroll_update
        )
        self._refresh_vp_ui()
        self._vp_wizard = VoiceprintEnrollDialog(
            self.root,
            engine_label=self.ai.voiceprint.engine_label(),
            target_samples=target_samples,
            append=append,
            is_connected_fn=lambda: self.ai.connected,
            on_restart=lambda: self._restart_vp_wizard(target_samples, append),
            on_close=self._close_vp_wizard,
        )

    def _restart_vp_wizard(self, target_samples: int, append: bool):
        self.ai.prewarm_enroll_tts()
        self.ai.voiceprint.begin_enrollment(
            target_samples=target_samples, append=append, on_update=self._on_vp_enroll_update
        )
        self._refresh_vp_ui()

    def _close_vp_wizard(self):
        if self.ai.voiceprint.is_enrolling():
            self.ai.voiceprint.cancel_enrollment()
        self._vp_wizard = None
        self._refresh_vp_ui()

    def _toggle_vp_enroll(self):
        vp = self.ai.voiceprint
        if vp.is_enrolling():
            if self._vp_wizard is not None:
                try:
                    self._vp_wizard.win.destroy()
                except Exception:
                    pass
                self._vp_wizard = None
            vp.cancel_enrollment()
            self._refresh_vp_ui()
            self.log("[声纹] 已取消主人声纹录入")
            return
        self._open_vp_wizard(target_samples=3, append=False)

    def _append_vp_sample(self):
        self._open_vp_wizard(target_samples=1, append=True)

    def _clear_vp_profile(self):
        if self.ai.voiceprint.sample_count() == 0:
            return
        if messagebox.askyesno("清空声纹", "确定要清空已录入的主人声纹吗？"):
            self.ai.voiceprint.clear_profile()
            self._refresh_vp_ui()

    def _download_vp_model(self):
        if voiceprint_model_ready():
            self._refresh_vp_ui()
            return
        self.btn_vp_dl.config(text="下载中...", state="disabled")

        def _work():
            try:
                download_voiceprint_model(on_log=self.log)
                self.ai.voiceprint.ensure_model_loaded()
                self._post_ui(self._refresh_vp_ui)
            except Exception as e:
                self.log(f"[声纹] 下载 CAM++ 模型失败: {e}")
                self._post_ui(self._refresh_vp_ui)

        self._run_async(_work)

    def _update_att_live_label(self):
        if not hasattr(self, "lbl_att_live"):
            return
        look_now, look_pk = self._last_live_gaze
        if look_now >= 0:
            g_tag = "正眼看你!" if look_now >= 70 else ("瞥视中" if look_now >= 45 else "未看机器人")
            g_str = f"实时注视: {look_now}%({g_tag}, 4s峰值{look_pk}%)"
        else:
            g_str = "实时注视: 待板端上报(需刷入v1.0.2固件)"

        info = self._last_att_info
        if info:
            vp_v = info.get("vp_verdict", "UNENROLLED")
            vp_s = float(info.get("vp_score", 0.0))
            vp_map = {"OWNER": "主人", "UNCERTAIN": "模糊", "OTHER": "非主人", "UNENROLLED": "未录", "DISABLED": "已关闭", "TOO_SHORT": "过短"}
            vp_str = f"声纹: {vp_map.get(vp_v, vp_v)}" + (f"({vp_s:.2f})" if info.get("vp_enrolled") else "")
            dec_str = f"最近判定: {info.get('decision', '-')} ({info.get('reason', '')[:32]})"
            txt = f"{g_str}  |  {vp_str}  |  {dec_str}"
        else:
            txt = f"{g_str}  |  声纹: {'已录入' if self.ai.voiceprint.is_enrolled() else '未录入'}"
        col = "#047857" if look_now >= 65 else "#475569"
        self.lbl_att_live.config(text=txt, foreground=col)

    def on_ai_attention(self, info: dict):
        self._last_att_info = dict(info)
        self._post_ui(self._update_att_live_label)

    def on_ai_chat(self, role, text):
        ts = time.strftime("%H:%M:%S")
        self.chat_q.put((role, ts, text))

    def on_ai_snapshot(self, jpg_bytes: bytes):
        if not HAS_PIL or not jpg_bytes:
            return
        try:
            im = Image.open(io.BytesIO(jpg_bytes))
            w, h = im.size
            thumb = im.copy()
            thumb.thumbnail((240, 180))

            def _update():
                photo = ImageTk.PhotoImage(thumb)
                self._snap_photo_ref = photo
                self.lbl_snap_img.config(image=photo, text="")
                self.lbl_snap_info.config(text=f"实际分辨率: {w}x{h} ({len(jpg_bytes)/1024:.1f} KB)")
            self._post_ui(_update)
        except Exception as e:
            self.log(f"[视觉] 缩略图解码失败: {e}")

    # ---------------- 系统托盘 ----------------
    def _start_tray(self):
        if not HAS_TRAY:
            return
        menu = pystray.Menu(
            pystray.MenuItem("打开控制面板", lambda _icon, _item: self._post_ui(self.show_window), default=True),
            pystray.MenuItem("采集空座位背景 (5秒后)", lambda _icon, _item: self._post_ui(self._calibrate_empty_seat)),
            pystray.MenuItem("立即恢复双屏亮度", lambda _icon, _item: self._run_async(lambda: self.disp.wake_and_restore("托盘手动恢复"))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "启用 AI 语音对话",
                lambda _icon, _item: self._post_ui(lambda: (self.ai_enabled_var.set(not self.ai_enabled_var.get()), self._persist_cfg())),
                checked=lambda _item: bool(self._ai_cfg_cache.get("ai_enabled", True)),
            ),
            pystray.MenuItem(
                "暂停自动控屏",
                lambda _icon, _item: self._post_ui(lambda: self.paused_var.set(not self.paused_var.get())),
                checked=lambda _item: bool(self._tray_paused),
            ),
            pystray.MenuItem(
                "开机自动启动",
                lambda _icon, _item: self._post_ui(self._toggle_autostart_from_tray),
                checked=lambda _item: bool(self._tray_autostart),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(f"退出 {APP_NAME}", lambda _icon, _item: self._post_ui(self.quit_app)),
        )
        self.tray_icon = pystray.Icon(APP_NAME, make_tray_icon((130, 145, 165)), f"{APP_NAME} (等待连接)", menu)
        threading.Thread(target=self.tray_icon.run, daemon=True, name="tray_run").start()
        threading.Thread(target=self._tray_visual_worker, daemon=True, name="tray_vis").start()

    def _tray_visual_worker(self):
        while True:
            item = self._tray_q.get()
            if item is None:
                break
            color_rgb, tip = item
            if self.tray_icon:
                try:
                    self.tray_icon.icon = make_tray_icon(color_rgb)
                    self.tray_icon.title = tip
                except Exception:
                    pass

    def _update_tray_visual(self, color_rgb, tip):
        if not self.tray_icon:
            return
        try:
            while self._tray_q.full():
                self._tray_q.get_nowait()
            self._tray_q.put_nowait((color_rgb, tip))
        except Exception:
            pass

    def hide_to_tray(self):
        self._stop_cam_stream(silent=True)
        if HAS_TRAY:
            self.root.withdraw()
        else:
            self.quit_app()

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _toggle_autostart_from_tray(self):
        self.autostart_var.set(not self.autostart_var.get())
        self._toggle_autostart()

    def _toggle_autostart(self):
        en = self.autostart_var.get()
        try:
            set_autostart_enabled(en)
            self.log(f"[系统] 开机自动启动已{'开启（静默托盘启动）' if en else '关闭'}")
        except Exception as e:
            self.autostart_var.set(not en)
            messagebox.showerror("错误", f"设置开机自启失败: {e}")

    # ---------------- 核心控屏逻辑 ----------------
    def log(self, msg):
        ts = time.strftime("%H:%M:%S")
        self.log_q.put(f"[{ts}] {msg}")

    def _scroll_log_bottom(self):
        try:
            self.log_autoscroll_var.set(True)
            self.txt_log.see("end")
        except Exception:
            pass

    def _clear_log_view(self):
        try:
            self.txt_log.config(state="normal")
            self.txt_log.delete("1.0", "end")
            self.txt_log.config(state="disabled")
        except Exception:
            pass

    def _run_async(self, fn):
        threading.Thread(target=fn, daemon=True).start()

    def _persist_cfg(self):
        self._refresh_ai_cfg_cache()
        self.cfg.update({
            "dim_sec": int(self.dim_sec_var.get()),
            "off_sec": int(self.off_sec_var.get()),
            "min_bright": int(self.min_bright_var.get()),
            "off_mode": self.off_mode_var.get(),
            "guard_input": bool(self.guard_input_var.get()),
            "wifi_ssid": self.ssid_var.get().strip(),
            "conn_mode": self.conn_mode_var.get(),
            "devices": self._device_snapshots(),
            "connected_ids": sorted(self.wifi_connected_ids),
            "active_id": self.primary_id,
            "ai_enabled": bool(self.ai_enabled_var.get()),
            "ai_preset": self.ai_preset_var.get(),
            "ai_base_url": self.ai_base_url_var.get().strip(),
            "ai_api_key": self.ai_api_key_var.get().strip(),
            "ai_provider_keys": {
                **self._ai_provider_keys,
                **({self.ai_preset_var.get(): self.ai_api_key_var.get().strip()} if self.ai_api_key_var.get().strip() else {}),
            },
            "ai_model": self.ai_model_var.get().strip(),
            "wake_words": self.wake_words_var.get().strip(),
            "free_talk": (self.dialog_mode_var.get() == "free_talk"),
            "dialog_mode": self.dialog_mode_var.get(),
            "vp_threshold": float(self._ai_cfg_cache.get("vp_threshold", 0.48)),
            "vp_strict_owner": bool(self.vp_strict_owner_var.get()),
            "allow_clarify": bool(self.allow_clarify_var.get()),
            "gaze_boost": bool(self.gaze_boost_var.get()),
            "tts_provider": self._current_tts_pid(),
            "tts_api_key": self.tts_api_key_var.get().strip(),
            "tts_base_url": self.tts_base_url_var.get().strip(),
            "tts_model": self.tts_model_var.get().strip(),
            "tts_provider_keys": {
                **self._tts_provider_keys,
                **({self._current_tts_pid(): self.tts_api_key_var.get().strip()} if self.tts_api_key_var.get().strip() else {}),
            },
            "tts_voice": self._voice_label_to_id(self.tts_voice_label_var.get()),
            "asr_model": self.asr_model_var.get().strip() or "base",
            "screen_read_enabled": bool(self.screen_read_enabled_var.get()),
            "screen_allow_all": bool(self.screen_allow_all_var.get()),
            "screen_whitelist": list(self.screen_guard.whitelist),
            "computer_use_enabled": bool(self.computer_use_enabled_var.get()),
            "computer_l2_auto": bool(self.computer_l2_auto_var.get()),
            "computer_prewarm_ocr": bool(self.computer_prewarm_var.get()),
            "computer_gpu_ocr": bool(self.computer_gpu_ocr_var.get()),
            "computer_local_vlm_enabled": bool(self.computer_local_vlm_var.get()),
            "computer_local_vlm_model": self.computer_local_vlm_model_var.get().strip(),
            "computer_visual_max_steps": max(4, min(25, int(self.computer_max_steps_var.get()))),
        })
        save_config(self.cfg)

    def _on_off_mode_change(self):
        self.disp.off_mode = self.off_mode_var.get()
        self._persist_cfg()
        self.log(f"[设置] 息屏方式已切换为: {self.disp.off_mode}")

    def _manual_test_off(self):
        self.disp.off_mode = self.off_mode_var.get()
        self._run_async(self.disp.turn_off_monitors)

    def _calibrate_empty_seat(self):
        def _worker():
            self.log("[标定] 请在 5 秒内暂时离开座位，正在倒计时采集空座位背景...")
            for _s in (5, 4, 3, 2, 1):
                time.sleep(1)
            cnt = self.link.send_json_all({"cmd": "calib_bg"})
            if cnt > 0:
                self.log(f"[标定] 已向 {cnt} 台已连机器人发送空座位背景采集指令！")
            else:
                self.log("[标定] 失败：尚未连接任何机器人")
        self._run_async(_worker)

    def _sync_thresholds(self):
        self.suppress_until = time.time() + 10.0
        self._persist_cfg()
        self._push_pc_telemetry()
        self.log(f"[设置] 已保存并同步阈值 (调暗={self.dim_sec_var.get()}s, 息屏={self.off_sec_var.get()}s)")

    def _refresh_ports(self):
        items = ["AUTO"]
        if HAS_SERIAL:
            for p in serial.tools.list_ports.comports():
                items.append(p.device)
        self.cmb_port["values"] = items

    def _on_port_change(self, _evt=None):
        self.link.preferred_port = self.port_var.get()

    def _switch_board_mode(self, usb_mode):
        target_id = self._selected_device_id() or self.primary_id
        ch = self.link.send_json_to(target_id, {"cmd": "set_mode", "usb": int(usb_mode)})
        if not ch:
            ch = "ALL" if self.link.send_json_all({"cmd": "set_mode", "usb": int(usb_mode)}) > 0 else ""
        mode_str = "纯 USB 有线模式（关屏）" if usb_mode else "亮屏 Wi-Fi + BLE 模式"
        if ch:
            self.log(f"[指令] 已切换设备 → {mode_str}（设备将自动重启）")
        else:
            messagebox.showwarning("未连接", "尚未连接到设备，也可直接长按设备 BOOT 键 3 秒切换模式！")

    # ---------------- 多机 / 单机设备发现与连接核心 ----------------
    def _device_snapshots(self):
        with self._dev_lock:
            return [
                {
                    "id": rec["id"],
                    "name": rec.get("name") or rec["id"],
                    "ip": rec.get("ip") or "",
                    "ssid": rec.get("ssid") or "",
                    "note": rec.get("note") or "",
                    "ver": rec.get("ver") or "",
                    "ble_address": rec.get("ble_address") or "",
                    "paired": bool(rec.get("paired", False)),
                }
                for rec in self.devices.values()
            ]

    def _sync_probe_ips(self):
        with self._dev_lock:
            ips = [rec.get("ip") or "" for rec in self.devices.values()]
        self.link.set_probe_ips(ips)

    def _save_devices(self):
        self.cfg["devices"] = self._device_snapshots()
        self.cfg["conn_mode"] = self.conn_mode_var.get()
        self.cfg["connected_ids"] = sorted(self.wifi_connected_ids)
        self.cfg["active_id"] = self.primary_id
        save_config(self.cfg)
        self._sync_probe_ips()

    def _apply_wifi_connections(self):
        """把当前真正同局域网在线的 wifi_connected_ids 同步给 UDP 监听和 AI 语音网关。
        关键：绝不对“与电脑不在同一网段”的历史 IP 瞎拨 TCP 19528（防止触发代理 TUN 假连接刷屏）。"""
        now = time.time()
        peers = {}
        ai_targets = {}
        primary_ip = ""
        mismatch_hints = []
        with self._dev_lock:
            for did in list(self.wifi_connected_ids):
                rec = self.devices.get(did)
                if not rec or not rec.get("ip"):
                    continue
                ip = rec["ip"]
                w_last = float(rec.get("wifi_last_seen") or 0.0)
                wifi_fresh = w_last > 0 and (now - w_last) <= DEVICE_ONLINE_SEC
                same_net = bool(find_same_subnet_local_ip(ip))
                # 只要历史有 IP 就加入 UDP peer 接收列表；但 TCP 19528 语音通道仅在同网段或真实 UDP 在线时才拨号！
                peers[did] = ip
                if wifi_fresh or same_net:
                    ai_targets[ip] = rec.get("name") or ip
                    if did == self.primary_id:
                        primary_ip = ip
                else:
                    ssid_s = rec.get("ssid") or "其他网络"
                    mismatch_hints.append(f"{rec.get('name') or did} 连在 {ssid_s}({ip})")
        self.link.set_wifi_peers(peers)
        if not ai_targets and mismatch_hints:
            my_ips = ", ".join(ip for ip, *_ in list_real_ipv4_interfaces()) or "无局域网IP"
            self.ai.set_idle_hint(
                f"等待同 Wi-Fi：{', '.join(mismatch_hints)}，电脑当前为 {my_ips}（请在首页通过蓝牙推送同一 Wi-Fi）"
            )
        else:
            self.ai.set_idle_hint("")
        self.ai.set_targets(ai_targets, primary_ip=primary_ip)
        self._update_top_conn_status()

    def on_ai_voice_ready(self, ip: str, ok: bool):
        """真实 TCP 19528 握手成功（收到板端 PKT_PONG）后，若蓝牙仍在连且无待推送任务，自动断开蓝牙保底通道。"""
        if not ok or not ip:
            return

        def _maybe_release_ble():
            time.sleep(2.5)
            if ip not in self.ai.connected_ips():
                return
            did_found = ""
            name_found = ""
            with self._dev_lock:
                for did, rec in self.devices.items():
                    if rec.get("ip") == ip:
                        did_found = did
                        name_found = rec.get("name") or did
                        break
            if not did_found:
                return
            if self._pending_wifi_push and self._pending_wifi_push.get("did") == did_found:
                return
            if did_found in self._manual_keep_ble_ids:
                return
            if self.link.is_ble_connected(did_found):
                self.log(f"[连接] {name_found} 已确认同 Wi-Fi 与语音通道稳定，自动断开蓝牙保底（断网或推送新 Wi-Fi 时会自动重连蓝牙）")
                self.link.disconnect_ble(did_found)

        threading.Thread(target=_maybe_release_ble, daemon=True).start()

    def _on_conn_mode_change(self):
        mode = self.conn_mode_var.get()
        if mode == "single" and len(self.wifi_connected_ids) > 1:
            keep = self.primary_id if self.primary_id in self.wifi_connected_ids else next(iter(self.wifi_connected_ids))
            self.wifi_connected_ids = {keep}
            self.primary_id = keep
            # 多机切单机时，其余蓝牙也清理只留主设备
            for did in list(self.link.connected_ble_ids()):
                if did != keep:
                    self.link.disconnect_ble(did)
            self._apply_wifi_connections()
            self.log("[连接] 已切回单连接模式，仅保留当前主机器人")
        elif mode == "multi":
            self.log("[连接] 已开启多连接模式：可在列表里同时连接多台机器人（共享本地语音模型）")
        self._save_devices()
        self._dev_sig = None
        self._refresh_device_list()

    def _resolve_wifi_push_target(self):
        """决定「推送 Wi-Fi」的目标机器人：(dev_id, rec_dict, channel_hint)。
        铁律：推送 Wi-Fi 永远走蓝牙保底（若当前没连蓝牙则先自动连蓝牙再断旧 Wi-Fi 推送），绝不盲发 UDP！"""
        sel = self._selected_device_id()
        ble_ids = self.link.connected_ble_ids()
        with self._dev_lock:
            for cand in [sel, *ble_ids, self.primary_id, *self.wifi_connected_ids]:
                if cand and cand in self.devices:
                    rec = dict(self.devices[cand])
                    ch = "蓝牙直推" if cand in ble_ids else ("先连蓝牙再推" if rec.get("ble_address") else "搜蓝牙再推")
                    return cand, rec, ch
        return "", {}, "自动搜蓝牙"

    def _update_wifi_target_label(self):
        if not hasattr(self, "lbl_wifi_target"):
            return
        did, rec, ch = self._resolve_wifi_push_target()
        if rec:
            txt = f"目标: {rec.get('name') or did} ({ch})"
        else:
            txt = "目标: 自动搜附近蓝牙"
        self.lbl_wifi_target.config(text=txt)

    def _maybe_auto_ble(self, dev_id: str, rec: dict, reason: str = ""):
        """已配对过的已知设备（paired=True）在无同网 Wi-Fi 或断网时自动接上蓝牙保底；
        首次开箱未配对过的新设备留给用户手动选。"""
        ble_addr = (rec.get("ble_address") or "").strip()
        if not ble_addr:
            return
        if not rec.get("paired", False):
            return
        if self.link.is_ble_connected(dev_id):
            return
        now = time.time()
        if now - float(self._auto_ble_try_t.get(dev_id, 0.0)) < 20.0:
            return
        self._auto_ble_try_t[dev_id] = now
        name = rec.get("name") or dev_id
        if reason:
            self.log(f"[自动蓝牙] {name} {reason}，自动连接蓝牙保底通道…")
        self.link.connect_ble(dev_id, ble_addr, name)

    def _refresh_device_list(self):
        now = time.time()
        ble_conns = self.link.connected_ble_ids()
        lost_ips = []
        auto_ble_list = []
        with self._dev_lock:
            rows = []
            for rec in self.devices.values():
                did = rec["id"]
                w_last = float(rec.get("wifi_last_seen") or 0)
                ip_cur = rec.get("ip") or ""
                # 若 TCP 19528 语音通道在最近 8 秒内持续有真实收包（音频/PONG/拍照），说明 Wi-Fi 绝对畅通，
                # 绝不能因手机热点偶发丢 1~2 个 UDP 心跳包而误判“Wi-Fi断开”去杀 TCP 和反复拉起蓝牙！
                if ip_cur and self.ai.is_tcp_alive(ip_cur, 8.0):
                    w_last = now
                    rec["wifi_last_seen"] = now
                wifi_fresh = bool(ip_cur) and w_last > 0 and (now - w_last) <= DEVICE_ONLINE_SEC
                ble_fresh = bool(rec.get("ble_address")) and (now - float(rec.get("ble_last_seen") or 0)) <= 16.0
                is_wifi_conn = did in self.wifi_connected_ids and bool(ip_cur)
                is_ble_conn = did in ble_conns

                if is_wifi_conn and not wifi_fresh and w_last > 0:
                    lost_ips.append(rec["ip"])
                    if ble_fresh and not is_ble_conn and did not in self._manual_disconnected_ids:
                        auto_ble_list.append((did, dict(rec), "Wi-Fi 已断开"))

                same_net = bool(rec.get("ip")) and bool(find_same_subnet_local_ip(rec["ip"]))
                joined = bool(rec.get("wifi_joined", wifi_fresh))
                if is_ble_conn and is_wifi_conn:
                    if wifi_fresh:
                        state = "已连接蓝牙+Wi-Fi"
                    elif joined and rec.get("ssid") and not same_net:
                        state = "已连接蓝牙 (与电脑不同Wi-Fi)"
                    else:
                        state = "已连接蓝牙 (未连Wi-Fi)"
                elif is_wifi_conn:
                    if wifi_fresh:
                        state = "已连接Wi-Fi"
                    elif joined and rec.get("ssid") and not same_net:
                        state = "不在同一Wi-Fi(需同网)"
                    else:
                        state = "Wi-Fi已断开(等待重连)"
                elif is_ble_conn:
                    if joined and rec.get("ssid") and not same_net:
                        state = "已连接蓝牙 (不同Wi-Fi)"
                    elif not joined:
                        state = "已连接蓝牙 (未连Wi-Fi)"
                    else:
                        state = "已连接蓝牙"
                elif wifi_fresh and ble_fresh:
                    state = "在线(Wi-Fi+蓝牙)"
                elif wifi_fresh:
                    state = "在线(Wi-Fi)"
                elif ble_fresh:
                    state = "附近(蓝牙)" if rec.get("paired", False) else "附近(蓝牙·首次配网)"
                else:
                    state = "离线"

                if wifi_fresh:
                    ssid_txt = rec.get("ssid") or "-"
                elif joined and rec.get("ssid") and not same_net:
                    ssid_txt = f"{rec.get('ssid')}(未同网)"
                elif not joined:
                    ssid_txt = "未连网"
                else:
                    ssid_txt = f"{rec.get('ssid')}(断)" if rec.get("ssid") else "-"
                ip_s = rec.get("ip") or ""
                ble_s = rec.get("ble_address") or ""
                if ip_s and ble_s:
                    addr_txt = f"{ip_s} | 蓝牙"
                elif ip_s:
                    addr_txt = ip_s
                elif ble_s:
                    addr_txt = f"蓝牙 {ble_s[-8:]}"
                else:
                    addr_txt = "-"

                prio = 0 if (is_wifi_conn or is_ble_conn) else (1 if (wifi_fresh or ble_fresh) else 2)
                rows.append((prio, did, rec.get("name") or "", ssid_txt, addr_txt, rec.get("note") or "", state))

        for lip in lost_ips:
            self.ai.notify_wifi_lost(lip)
        for did, rec, rsn in auto_ble_list:
            self._maybe_auto_ble(did, rec, rsn)

        rows.sort(key=lambda r: (r[0], r[2]))
        sig = tuple((r[1], r[2], r[3], r[4], r[5], r[6]) for r in rows)
        if sig != self._dev_sig:
            self._dev_sig = sig
            selected = self.tree_dev.selection()
            self.tree_dev.delete(*self.tree_dev.get_children())
            for _prio, dev_id, name, ssid_txt, addr_txt, note, state in rows:
                self.tree_dev.insert("", "end", iid=dev_id, values=(name, ssid_txt, addr_txt, note, state))
            if selected and self.tree_dev.exists(selected[0]):
                self.tree_dev.selection_set(selected[0])
            self._update_wifi_target_label()
        # 每次刷新都同步顶部状态栏（内部已去重，0 闪烁），确保 5 秒断网立刻变橙色！
        self._update_top_conn_status()

    def _update_top_conn_status(self):
        now = time.time()
        ble_conns = self.link.connected_ble_ids()
        wifi_parts = []
        ble_parts = []
        if self.link.usb_connected:
            wifi_parts.append(f"USB({self.link.usb_port_name})")
        with self._dev_lock:
            all_ids = sorted(self.wifi_connected_ids | ble_conns)
            for did in all_ids:
                rec = self.devices.get(did)
                if not rec:
                    continue
                name = rec.get("name") or did
                w_last = float(rec.get("wifi_last_seen") or 0)
                w_ok = did in self.wifi_connected_ids and bool(rec.get("ip")) and w_last > 0 and (now - w_last) <= DEVICE_ONLINE_SEC
                b_ok = did in ble_conns
                ssid_s = rec.get("ssid") or ""
                wf_tag = f"Wi-Fi:{ssid_s} · {rec['ip']}" if ssid_s else f"Wi-Fi {rec['ip']}"
                if w_ok and b_ok:
                    wifi_parts.append(f"{name}[蓝牙+{wf_tag}]")
                elif w_ok:
                    wifi_parts.append(f"{name}[{wf_tag}]")
                elif b_ok:
                    joined = bool(rec.get("wifi_joined", False))
                    if joined and ssid_s and rec.get("ip") and not find_same_subnet_local_ip(rec["ip"]):
                        ble_parts.append(f"{name}(机器人在 {ssid_s}，与电脑不同网)")
                    elif joined and ssid_s:
                        ble_parts.append(f"{name}(已连 {ssid_s}，等待同网确认)")
                    else:
                        ble_parts.append(f"{name}(未连Wi-Fi，可直接推送)")
            waiting_wifi = [
                self.devices[did].get("name") or did
                for did in self.wifi_connected_ids
                if did in self.devices and did not in ble_conns
                and (not float(self.devices[did].get("wifi_last_seen") or 0)
                     or (now - float(self.devices[did].get("wifi_last_seen") or 0)) > DEVICE_ONLINE_SEC)
            ]

        if wifi_parts:
            text = "已连接: " + "  |  ".join(wifi_parts + ([f"蓝牙保底:{', '.join(ble_parts)}"] if ble_parts else []))
            color, conn = "green", True
        elif ble_parts:
            text = "蓝牙保底已连: " + "  |  ".join(ble_parts)
            color, conn = "#2563eb", True
        elif waiting_wifi:
            text = f"等待连接: {', '.join(waiting_wifi)}（正在自动搜索同网 Wi-Fi 与蓝牙保底通道…）"
            color, conn = "#d97706", False
        else:
            text = "尚未连接机器人 — 首次使用请先在下方列表选中蓝牙连接配网"
            color, conn = "gray", False

        self.is_connected = conn
        if getattr(self, "_last_link_key", None) == (text, color):
            return
        self._last_link_key = (text, color)
        self._post_ui(lambda t=text, c=color: self.lbl_conn.config(text=t, foreground=c))
        if not conn and waiting_wifi:
            self._post_ui(lambda: self.lbl_face.config(text="感知状态：未检测到同网 Wi-Fi 或蓝牙连接，请确认机器人已开机..."))
        self._update_tray_visual((56, 217, 255) if wifi_parts else ((96, 165, 250) if ble_parts else (130, 145, 165)), f"{APP_NAME} - {text}")

    def on_ble_state_changed(self, dev_id, connected):
        pending_ready = False
        if connected:
            with self._dev_lock:
                if dev_id in self.devices:
                    self.devices[dev_id]["ble_last_seen"] = time.time()
                    self.devices[dev_id]["paired"] = True
            p = self._pending_wifi_push
            if p and (p.get("did") == dev_id or not p.get("did")) and (time.time() - float(p.get("ts", 0)) <= 45.0):
                p["did"] = dev_id
                pending_ready = True
            self._post_ui(self._save_devices)
        self._dev_sig = None
        self._post_ui(self._refresh_device_list)
        if pending_ready:
            self._post_ui(lambda d=dev_id: self._execute_ble_wifi_push(d), delay_ms=150)

    def on_ble_seen(self, name, address):
        dev_id = deskbot_key(name, "ble:" + address.replace(":", ""))
        now = time.time()
        log_line = None
        should_save = False
        auto_ble_rec = None
        auto_ble_reason = ""
        with self._dev_lock:
            rec = self.devices.get(dev_id)
            was_seen = bool(rec) and (now - float(rec.get("ble_last_seen") or 0)) <= 20.0
            if rec is None:
                rec = {
                    "id": dev_id,
                    "name": name,
                    "ip": "",
                    "ssid": "",
                    "note": "",
                    "ver": "",
                    "ble_address": address,
                    "paired": False,
                    "wifi_last_seen": 0.0,
                    "ble_last_seen": 0.0,
                }
                self.devices[dev_id] = rec
                should_save = True
            # 若已有正常 Wi-Fi 名称 DeskBot-S3-8690，不要被 Setup 蓝牙名覆盖得不好看
            if not rec.get("ip") or not str(rec.get("name", "")).startswith("DeskBot-S3-"):
                rec["name"] = name or rec.get("name") or dev_id
            if rec.get("ble_address") != address:
                rec["ble_address"] = address
                should_save = True
            rec["ble_last_seen"] = now
            if not was_seen:
                log_line = f"[BLE] 附近发现蓝牙机器人: {name} ({address})"

            # 1) 若正在等待配网推送的目标刚被扫到 -> 立即连蓝牙执行推送
            p = self._pending_wifi_push
            if p and (time.time() - float(p.get("ts", 0)) <= 45.0) and (p.get("did") in ("", dev_id)):
                p["did"] = dev_id
                rec["paired"] = True
                auto_ble_rec = dict(rec)
                auto_ble_reason = "已搜到蓝牙，准备推送 Wi-Fi"
            # 2) 已配对过的老设备，开机/打开软件后只要尚未确认同网 Wi-Fi 在线 -> 自动连蓝牙保底！
            elif rec.get("paired", False) and dev_id not in self._manual_disconnected_ids:
                w_last = float(rec.get("wifi_last_seen") or 0.0)
                wifi_fresh = bool(rec.get("ip")) and w_last > 0 and (now - w_last) <= DEVICE_ONLINE_SEC
                if not wifi_fresh and not self.link.is_ble_connected(dev_id):
                    auto_ble_rec = dict(rec)
                    auto_ble_reason = "当前未同网在线"

        if log_line:
            self.log(log_line)
        if should_save:
            self._post_ui(self._save_devices)
        if auto_ble_rec:
            self._maybe_auto_ble(dev_id, auto_ble_rec, auto_ble_reason)
        self._post_ui(self._refresh_device_list)

    def on_robot_seen(self, msg, source_ip, from_udp: bool = True):
        info = robot_from_packet(msg, source_ip)
        if not info:
            return
        now = time.time()
        log_line = None
        ip_changed = None
        should_save = False
        auto_connected = False
        upgraded_pending = False
        trigger_udp_probe = False

        with self._dev_lock:
            dev_id = deskbot_key(info.get("name"), info["id"])
            carried_note = ""
            carried_ble = ""
            carried_ble_t = 0.0
            for old_id, old in list(self.devices.items()):
                if old_id != dev_id and deskbot_key(old.get("name"), "") == dev_id:
                    carried_note = carried_note or old.get("note") or ""
                    carried_ble = carried_ble or old.get("ble_address") or ""
                    carried_ble_t = max(carried_ble_t, float(old.get("ble_last_seen") or 0.0))
                    if self.primary_id == old_id:
                        self.primary_id = dev_id
                    if old_id in self.wifi_connected_ids:
                        self.wifi_connected_ids.discard(old_id)
                        self.wifi_connected_ids.add(dev_id)
                    if self.pending_ble_switch_id == old_id:
                        self.pending_ble_switch_id = dev_id
                    del self.devices[old_id]
                    should_save = True
            manual_id = "manual:" + info["ip"]
            if manual_id in self.devices and manual_id != dev_id:
                carried_note = self.devices[manual_id].get("note") or carried_note
                if self.primary_id == manual_id:
                    self.primary_id = dev_id
                if manual_id in self.wifi_connected_ids:
                    self.wifi_connected_ids.discard(manual_id)
                    self.wifi_connected_ids.add(dev_id)
                del self.devices[manual_id]
                should_save = True

            rec = self.devices.get(dev_id)
            was_wifi_online = bool(rec) and (now - float(rec.get("wifi_last_seen") or 0)) <= DEVICE_ONLINE_SEC
            if rec is None:
                rec = {
                    "id": dev_id,
                    "note": carried_note,
                    "name": info["name"],
                    "ip": info["ip"],
                    "ssid": info.get("ssid") or "",
                    "ver": info["ver"],
                    "ble_address": carried_ble,
                    "wifi_last_seen": 0.0,
                    "ble_last_seen": carried_ble_t,
                }
                self.devices[dev_id] = rec
                should_save = True
            if carried_note and not rec.get("note"):
                rec["note"] = carried_note
                should_save = True
            if carried_ble and not rec.get("ble_address"):
                rec["ble_address"] = carried_ble
                rec["ble_last_seen"] = max(float(rec.get("ble_last_seen") or 0.0), carried_ble_t)
            if rec.get("ip") != info["ip"]:
                ip_changed = info["ip"]
                should_save = True
            if info.get("ssid") and rec.get("ssid") != info["ssid"]:
                rec["ssid"] = info["ssid"]
                should_save = True
            rec["name"] = info["name"]
            rec["ip"] = info["ip"]
            if info["ver"]:
                rec["ver"] = info["ver"]

            if not from_udp:
                # 仅由蓝牙回报的 IP：不直接标记为同局域网在线，如果电脑确实在同一子网则立刻发 UDP 核实
                if int(msg.get("wst", 2)) == 2 and info["ip"]:
                    rec["wifi_joined"] = True
                    if find_same_subnet_local_ip(info["ip"]):
                        trigger_udp_probe = True
            else:
                rec["wifi_last_seen"] = now
                rec["wifi_joined"] = True
                rec["paired"] = True
                if not was_wifi_online:
                    ssid_s = f" ({rec.get('ssid')})" if rec.get("ssid") else ""
                    log_line = f"[Wi-Fi发现] {info['name']}  {info['ip']}{ssid_s}"

                single = (self._conn_mode_cache == "single")
                # 当前是否已有至少一台真正在线的 Wi-Fi 连接机器人
                any_conn_online = any(
                    did in self.devices
                    and float(self.devices[did].get("wifi_last_seen") or 0) > 0
                    and (now - float(self.devices[did].get("wifi_last_seen") or 0)) <= DEVICE_ONLINE_SEC
                    for did in self.wifi_connected_ids
                )

                # 场景1：单连接模式下正在用蓝牙配网等待切入的新机器人终于在同局域网 UDP 在线 -> 无缝切换！
                if self.pending_ble_switch_id == dev_id:
                    self.pending_ble_switch_id = ""
                    self._manual_disconnected_ids.discard(dev_id)
                    if single:
                        self.wifi_connected_ids = {dev_id}
                    else:
                        self.wifi_connected_ids.add(dev_id)
                    self.primary_id = dev_id
                    upgraded_pending = True
                    should_save = True

                # 场景2：同局域网发现机器人且当前没有在线的 Wi-Fi 连接 -> 自动连接（多台在线时默认连列表靠上的一台）！
                elif not any_conn_online and dev_id not in self._manual_disconnected_ids:
                    if single:
                        online_cands = [
                            (r.get("name") or k, k)
                            for k, r in self.devices.items()
                            if k not in self._manual_disconnected_ids
                            and r.get("ip")
                            and (now - float(r.get("wifi_last_seen") or 0)) <= DEVICE_ONLINE_SEC
                        ]
                        online_cands.sort()
                        pick_id = online_cands[0][1] if online_cands else dev_id
                        self.wifi_connected_ids = {pick_id}
                        self.primary_id = pick_id
                    else:
                        self.wifi_connected_ids.add(dev_id)
                        if not self.primary_id:
                            self.primary_id = dev_id
                    auto_connected = True
                    should_save = True

                # 场景3：多连接模式下同局域网新上线机器人 -> 自动连入（除非用户手动断开过）
                elif (not single) and dev_id not in self.wifi_connected_ids and dev_id not in self._manual_disconnected_ids:
                    self.wifi_connected_ids.add(dev_id)
                    if not self.primary_id:
                        self.primary_id = dev_id
                    auto_connected = True
                    should_save = True

                # 场景4：蓝牙已连的机器人刚配好网进入同一 Wi-Fi -> 自动升级为 Wi-Fi
                elif self.link.is_ble_connected(dev_id) and dev_id not in self.wifi_connected_ids and dev_id not in self._manual_disconnected_ids:
                    if single:
                        self.wifi_connected_ids = {dev_id}
                    else:
                        self.wifi_connected_ids.add(dev_id)
                    self.primary_id = dev_id
                    upgraded_pending = True
                    should_save = True

        if trigger_udp_probe:
            self._sync_probe_ips()
            self._run_async(self.link._send_discover)
        if log_line:
            self.log(log_line)
        if auto_connected:
            self.log(f"[自动连接] 同一 Wi-Fi 下发现 {info['name']} ({info['ip']})，已自动接通，模型加载完即可直接对话！")
            self._apply_wifi_connections()
        elif upgraded_pending:
            self.log(f"[配网成功] {info['name']} 已连入同一 Wi-Fi ({info['ip']})，自动切换语音与控屏通道！")
            self._apply_wifi_connections()
        elif from_udp and dev_id in self.wifi_connected_ids and (ip_changed or not was_wifi_online):
            if ip_changed:
                self.log(f"[Wi-Fi] {info['name']} IP 更新为 {info['ip']}，正在重连语音通道")
            self._apply_wifi_connections()

        if should_save:
            self._post_ui(self._save_devices)
        self._post_ui(self._refresh_device_list)

    def _selected_device_id(self):
        sel = self.tree_dev.selection()
        return sel[0] if sel else ""

    def _connect_selected(self):
        dev_id = self._selected_device_id()
        now = time.time()
        with self._dev_lock:
            rec = dict(self.devices.get(dev_id) or {})
        if not rec:
            messagebox.showinfo("提示", "请先在列表里选中一台机器人")
            return
        has_wifi = bool(rec.get("ip"))
        wifi_fresh = has_wifi and (now - float(rec.get("wifi_last_seen") or 0)) <= 15.0
        has_ble = bool(rec.get("ble_address"))
        if not has_wifi and not has_ble:
            messagebox.showwarning("提示", "这台机器人既没有 Wi-Fi IP，也没有搜到蓝牙地址")
            return

        single = (self.conn_mode_var.get() == "single")
        name = rec.get("name") or dev_id
        self._manual_disconnected_ids.discard(dev_id)

        # 情况 A：目标机器人有可用 Wi-Fi（已在线或手动添加的 IP）
        if wifi_fresh or (has_wifi and not has_ble):
            self.pending_ble_switch_id = ""
            auto_ble_old = []
            if single:
                old_ids = self.wifi_connected_ids - {dev_id}
                self.wifi_connected_ids = {dev_id}
                # 单连接切到新机器人时：被断开 Wi-Fi 的旧机器人自动连上蓝牙保持待命（方便随时切回/换网）
                with self._dev_lock:
                    for oid in old_ids:
                        if oid in self.devices:
                            auto_ble_old.append((oid, dict(self.devices[oid])))
                if old_ids:
                    self.log(f"[切换] 单连接已切换至 {name} ({rec['ip']})，被切走的机器人将自动连上蓝牙待命")
                else:
                    self.log(f"[连接] 已通过 Wi-Fi 连接 {name} ({rec['ip']})")
            else:
                self.wifi_connected_ids.add(dev_id)
                self.log(f"[多连接] 已加入 Wi-Fi 连接：{name} ({rec['ip']})")
            self.primary_id = dev_id
            self._apply_wifi_connections()
            for oid, orec in auto_ble_old:
                self._maybe_auto_ble(oid, orec, "Wi-Fi 已切走")

        # 情况 B：目标机器人还没在当前 Wi-Fi 在线，但搜到了蓝牙 -> 用蓝牙做安全配网中继！
        elif has_ble:
            if single:
                # 关键安全设计：先只连目标蓝牙，不立刻断掉当前已连的旧 Wi-Fi 机器人！
                # 等新机器人推送 Wi-Fi 真正成功后，on_robot_seen 会自动切过去；若配网失败，旧机器人也不受影响！
                self.pending_ble_switch_id = dev_id
                if self.wifi_connected_ids and dev_id not in self.wifi_connected_ids:
                    self.log(f"[安全切换] 正在连接 {name} 蓝牙准备配网（配网成功前保留原 Wi-Fi 连接，防止配网失败两头断档）")
                else:
                    self.primary_id = dev_id
            self.link.connect_ble(dev_id, rec["ble_address"], name)

        self._save_devices()
        self._dev_sig = None
        self._refresh_device_list()

    def _toggle_selected_ble(self):
        """主动控制选中机器人的蓝牙开关（日常可关蓝牙纯跑 Wi-Fi，要改网时随时点开蓝牙）。"""
        dev_id = self._selected_device_id()
        with self._dev_lock:
            rec = dict(self.devices.get(dev_id) or {})
        if not rec:
            messagebox.showinfo("提示", "请先在列表里选中一台机器人")
            return
        name = rec.get("name") or dev_id
        if self.link.is_ble_connected(dev_id):
            self._manual_keep_ble_ids.discard(dev_id)
            self.link.disconnect_ble(dev_id)
            if self.pending_ble_switch_id == dev_id:
                self.pending_ble_switch_id = ""
            self.log(f"[BLE] 已主动断开 {name} 的蓝牙（Wi-Fi 如已连则继续全功能运行）")
        else:
            if not rec.get("ble_address"):
                messagebox.showinfo("提示", f"暂未搜到 {name} 的蓝牙地址，请点「扫描蓝牙」稍等几秒再试")
                self.link.trigger_ble_scan()
                return
            self._manual_keep_ble_ids.add(dev_id)
            self.link.connect_ble(dev_id, rec["ble_address"], name)

    def _scan_ble_now(self):
        self.log("[BLE] 正在立即扫描附近的 DeskBot 蓝牙...")
        self.link.trigger_ble_scan()

    def _disconnect_robot(self):
        dev_id = self._selected_device_id() or self.primary_id
        if not dev_id:
            # 没选中则断开全部
            self.wifi_connected_ids.clear()
            self.primary_id = ""
            self.pending_ble_switch_id = ""
            self.link.disconnect_ble()
            self._apply_wifi_connections()
            self._save_devices()
            self._dev_sig = None
            self._refresh_device_list()
            self.log("[连接] 已断开所有机器人")
            return

        with self._dev_lock:
            rec = dict(self.devices.get(dev_id) or {})
            name = rec.get("name") or dev_id
        was_wifi = dev_id in self.wifi_connected_ids
        self._manual_disconnected_ids.add(dev_id)
        self.wifi_connected_ids.discard(dev_id)
        self._presence_map.pop(dev_id, None)
        if self.pending_ble_switch_id == dev_id:
            self.pending_ble_switch_id = ""
        if self.primary_id == dev_id:
            self.primary_id = next(iter(self.wifi_connected_ids), "")
        self._apply_wifi_connections()
        if was_wifi and rec.get("ble_address") and not self.link.is_ble_connected(dev_id):
            # 主动断开 Wi-Fi 时自动接上蓝牙待命（再次点断开则会把蓝牙也断开）
            self._maybe_auto_ble(dev_id, rec, "Wi-Fi 已断开")
            self.log(f"[连接] 已断开 {name} 的 Wi-Fi，自动连上蓝牙保持待命")
        else:
            if self.link.is_ble_connected(dev_id):
                self.link.disconnect_ble(dev_id)
            self.log(f"[连接] 已断开 {name}（机器人本身保持待命，随时可重连）")
        self._save_devices()
        self._dev_sig = None
        self._refresh_device_list()

    def _ask_fields(self, title, fields):
        win = tk.Toplevel(self.root)
        win.title(title)
        win.transient(self.root)
        win.grab_set()
        variables = {}
        for key, label, initial in fields:
            ttk.Label(win, text=label).pack(anchor="w", padx=12, pady=(8, 0))
            var = tk.StringVar(value=initial)
            ttk.Entry(win, textvariable=var, width=34).pack(padx=12, fill="x")
            variables[key] = var
        result = {}

        def _ok():
            result.update({key: var.get().strip() for key, var in variables.items()})
            win.destroy()

        row = ttk.Frame(win)
        row.pack(pady=12)
        ttk.Button(row, text="确定", command=_ok).pack(side="left", padx=6)
        ttk.Button(row, text="取消", command=win.destroy).pack(side="left", padx=6)
        win.wait_window()
        return result or None

    @staticmethod
    def _valid_ip(ip):
        parts = str(ip).split(".")
        if len(parts) != 4:
            return False
        try:
            return all(0 <= int(part) <= 255 and str(int(part)) == part for part in parts)
        except ValueError:
            return False

    def _add_robot(self):
        got = self._ask_fields("手动添加机器人", (("ip", "IP 地址", ""), ("note", "备注（可空）", "")))
        if not got:
            return
        ip = got.get("ip", "")
        if not self._valid_ip(ip):
            messagebox.showwarning("提示", "IP 地址看起来不对")
            return
        dev_id = "manual:" + ip
        with self._dev_lock:
            for rec in self.devices.values():
                if rec.get("ip") == ip:
                    dev_id = rec["id"]
                    if got.get("note"):
                        rec["note"] = got["note"]
                    break
            else:
                self.devices[dev_id] = {
                    "id": dev_id,
                    "name": "手动添加",
                    "ip": ip,
                    "note": got.get("note") or "",
                    "ver": "",
                    "ble_address": "",
                    "wifi_last_seen": 0.0,
                    "ble_last_seen": 0.0,
                }
        self._save_devices()
        self._dev_sig = None
        self._refresh_device_list()
        self.log(f"[发现] 已手动添加 {ip}，正在向这个地址探测")

    def _rename_robot(self):
        dev_id = self._selected_device_id()
        with self._dev_lock:
            rec = self.devices.get(dev_id)
            current = rec.get("note") if rec else None
        if current is None:
            messagebox.showinfo("提示", "请先在列表里选一台机器人")
            return
        got = self._ask_fields("备注", (("note", "备注", current),))
        if not got:
            return
        with self._dev_lock:
            if dev_id in self.devices:
                self.devices[dev_id]["note"] = got.get("note") or ""
        self._save_devices()
        self._dev_sig = None
        self._refresh_device_list()

    def _delete_robot(self):
        dev_id = self._selected_device_id()
        if not dev_id or dev_id not in self.devices:
            messagebox.showinfo("提示", "请先在列表里选一台机器人")
            return
        name = self.devices[dev_id].get("name") or dev_id
        if not messagebox.askyesno("删除", f"从列表里去掉 {name}？机器人本身不会被清除。"):
            return
        with self._dev_lock:
            self.devices.pop(dev_id, None)
        self.wifi_connected_ids.discard(dev_id)
        self._presence_map.pop(dev_id, None)
        if self.pending_ble_switch_id == dev_id:
            self.pending_ble_switch_id = ""
        if self.link.is_ble_connected(dev_id):
            self.link.disconnect_ble(dev_id)
        if self.primary_id == dev_id:
            self.primary_id = next(iter(self.wifi_connected_ids), "")
        self._apply_wifi_connections()
        self._save_devices()
        self._dev_sig = None
        self._refresh_device_list()

    def _execute_ble_wifi_push(self, did: str):
        """在确认蓝牙已连上后执行安全配网事务：
        1) 断开旧 Wi-Fi 语音通道（防止旧 IP 残留）
        2) 严格通过蓝牙保底通道下发新 Wi-Fi 账号密码
        3) 保持蓝牙连接，实时接收板端回传的连接进度/失败原因，直到新 Wi-Fi 同网确认后再自动断蓝牙。"""
        p = self._pending_wifi_push
        if not p or p.get("did") != did:
            return
        ssid = p["ssid"]
        pwd = p["pwd"]
        self._pending_wifi_push = None

        with self._dev_lock:
            rec = dict(self.devices.get(did) or {})
            if did in self.devices:
                self.devices[did]["wifi_last_seen"] = 0.0
                self.devices[did]["paired"] = True
        name = rec.get("name") or did

        # 先断开旧 Wi-Fi/TCP 目标，留蓝牙作为保底沟通底线
        if did in self.wifi_connected_ids:
            self.wifi_connected_ids.discard(did)
            self._apply_wifi_connections()
        self.pending_ble_switch_id = did
        self._manual_disconnected_ids.discard(did)

        payload = {"cmd": "set_wifi", "ssid": ssid, "pass": pwd}
        used = self.link.send_json_to(did, payload, prefer_ble=True, ble_only=True)
        if used == "BLE":
            self.log(f"[配网] 已通过蓝牙保底通道向 {name} 下发 Wi-Fi「{ssid}」（蓝牙保持连接，将实时回传连网进度或失败原因）")
        else:
            self.log(f"[配网] 蓝牙写入 {name} 失败，请确认设备已开机且蓝牙距离正常后重试")
        self._dev_sig = None
        self._refresh_device_list()

    def _send_wifi_cfg(self):
        """蓝牙保底优先配网：绝不盲走 Wi-Fi 推送！
        若蓝牙已连 -> 立刻断旧 Wi-Fi 并走蓝牙下发；
        若蓝牙未连 -> 先自动连接蓝牙，连上后自动断旧 Wi-Fi 并走蓝牙下发（失败时蓝牙永不断链）。"""
        ssid = self.ssid_var.get().strip()
        pwd = self.pass_var.get()
        if not ssid:
            messagebox.showwarning("提示", "请先填写 2.4GHz Wi-Fi / 热点名称")
            return
        self._persist_cfg()
        did, rec, _ch_hint = self._resolve_wifi_push_target()
        name = rec.get("name") or did or "附近机器人"

        if self.link.usb_connected and not did:
            if self.link.send_json_to("", {"cmd": "set_wifi", "ssid": ssid, "pass": pwd}):
                self.log(f"[配网] 已通过 USB 推送 Wi-Fi：{ssid}")
                return

        self._pending_wifi_push = {"did": did, "ssid": ssid, "pwd": pwd, "ts": time.time()}

        if did and self.link.is_ble_connected(did):
            self._execute_ble_wifi_push(did)
            return

        if did and rec.get("ble_address"):
            self.log(f"[配网] 蓝牙保底优先：正在先连接 {name} 蓝牙，连上后再断开旧 Wi-Fi 并写入「{ssid}」…")
            self.link.connect_ble(did, rec["ble_address"], name)
            return

        self.log(f"[配网] 正在扫描附近 DeskBot 蓝牙以建立保底配网通道，搜到后将自动连接并写入「{ssid}」…")
        self.link.trigger_ble_scan()

    def _refresh_monitors_ui(self):
        def _work():
            infos = self.disp.get_all_brightness()
            parts = [f"显示器#{m['idx']+1}: {m['cur']}%" if m["ok"] else f"显示器#{m['idx']+1}: 不支持DDC" for m in infos]
            text = "  |  ".join(parts) if parts else "未检测到 DDC/CI 显示器"
            self._post_ui(lambda t=text: self.lbl_monitors.config(text=t))
        self._run_async(_work)

    @staticmethod
    def _wifi_state_text(st, reason):
        reasons = {
            201: "找不到该热点(名称不对/热点是5GHz/信号太弱)",
            202: "认证失败(密码错误或加密方式不兼容)",
            15: "四次握手超时(多半是密码错误)",
            204: "连接超时(AP未响应/密码错误/热点5GHz)",
            205: "连接失败",
            203: "关联失败(热点拒绝接入)",
            200: "信标超时(信号丢失)",
            2: "认证过期",
            8: "已主动断开",
        }
        if st == 2:
            return "已连上"
        if st == 0:
            return "未配置 Wi-Fi 名称"
        if st == 3:
            return "扫描不到热点(确认2.4GHz/热点开启)"
        if reason == 204:
            return "连接超时 · 正在退避重试"
        if reason:
            return f"连接中/重试 · 上次失败原因 {reason}: {reasons.get(reason, '未知原因')}"
        return "正在扫描/连接热点..."

    def on_device_msg(self, dev_id, msg, source):
        evt = msg.get("event")
        if not evt or evt == "announce":
            return

        with self._dev_lock:
            rec = self.devices.get(dev_id)
            dev_name = (rec.get("name") if rec else "") or msg.get("name") or dev_id

        away_s = msg.get("away_s", 0)
        faces = msg.get("faces", 0)
        seated = msg.get("seated", 0)
        occ = msg.get("occ", 0)
        ip = msg.get("ip", "")
        ssid = str(msg.get("ssid") or "").strip()
        extra = f" | IP: {ip}" if ip else ""

        wst = msg.get("wst")
        wr = msg.get("wr", 0)
        if wst is not None:
            wst_i = int(wst)
            # 同步机器人真实联网状态：一旦板子未连网(wst!=2，例如在 SETUP 配网页/重连中)，
            # 立即清掉历史残留 ssid/ip，绝不再误显示“机器人在 SUPERLM 1314”！
            with self._dev_lock:
                rec_u = self.devices.get(dev_id)
                if rec_u is not None:
                    if wst_i == 2:
                        rec_u["wifi_joined"] = True
                        if ssid:
                            rec_u["ssid"] = ssid
                        if ip and ip != "0.0.0.0":
                            rec_u["ip"] = ip
                    else:
                        rec_u["wifi_joined"] = False
                        rec_u["ssid"] = ""
                        rec_u["wifi_last_seen"] = 0.0
                        if not ip or ip == "0.0.0.0":
                            rec_u["ip"] = ""
            wtxt = self._wifi_state_text(wst_i, int(wr))
            if wst_i == 2 and ssid:
                wtxt = f"已连上({ssid})"
            extra += f" | Wi-Fi: {wtxt}"
            cache_k = (dev_id, wtxt)
            if cache_k != getattr(self, "_last_wifi_txt", None):
                self._last_wifi_txt = cache_k
                self.log(f"[设备Wi-Fi][{dev_name}] {wtxt}")
                self._post_ui(self._refresh_device_list)
        wd = msg.get("wd", "")
        if wd and (dev_id, wd) != getattr(self, "_last_wifi_diag", None):
            self._last_wifi_diag = (dev_id, wd)
            self.log(f"[设备Wi-Fi诊断][{dev_name}] {wd}")

        # ---- 语音链路诊断 ----
        mic_ok = msg.get("mic")
        spk_ok = msg.get("spk")
        rms = int(msg.get("rms") or 0)
        if mic_ok is not None:
            m_val = int(mic_ok)
            s_val = int(spk_ok or 0)
            key = (dev_id, m_val, s_val)
            if key != getattr(self, "_last_voice_ok", None):
                self._last_voice_ok = key
                if m_val == 0:
                    self.log(f"[语音][{dev_name}] ⚠ 麦克风 I2S 未初始化成功")
                elif m_val == 2:
                    self.log(f"[语音][{dev_name}] ⚠ 麦克风 I2S 正常但采集任务创建失败（内存不足）")
                elif not s_val:
                    self.log(f"[语音][{dev_name}] 麦克风已就绪，但喇叭 I2S 初始化失败")
                else:
                    self.log(f"[语音][{dev_name}] 麦克风+喇叭 I2S 与采集任务均已就绪")
            self._rms_peak = max(rms, getattr(self, "_rms_peak", 0))
            nowt = time.time()
            if nowt - getattr(self, "_rms_log_t", 0) > 12:
                self._rms_log_t = nowt
                if self._rms_peak == 0 and rms == 0:
                    self.log(f"[语音][{dev_name}] 麦克风电平仍为 0（请刷入最新固件或检查麦克风）")
                else:
                    self.log(f"[语音][{dev_name}] 麦克风电平正常 峰值={self._rms_peak} 当前={rms}（说话一般 >400 触发 LISTENING）")
                self._rms_peak = 0

        bg_ready = msg.get("bg")
        bg_txt = ""
        if bg_ready is not None:
            bg_txt = "背景:已就绪" if int(bg_ready) else "背景:待自动采集"
            if (dev_id, bg_ready) != getattr(self, "_last_bg_ready", None):
                self._last_bg_ready = (dev_id, bg_ready)
                self.log(f"[空座背景][{dev_name}] " + ("从 Flash 自动恢复" if int(bg_ready) else "待静止自动采集"))

        # v1.0.2 实时眼神注视度同步到自然对话引擎 + UI
        look_now = msg.get("look")
        look_pk = msg.get("look_pk")
        face_area = msg.get("fa", 0)
        look_txt = ""
        if look_now is not None:
            ln = int(look_now)
            lp = int(look_pk if look_pk is not None else ln)
            if ip:
                self.ai.update_gaze_from_heartbeat(ip, ln, lp, int(faces), int(face_area or 0))
            look_txt = f" 注视:{ln}%"
            if not self.primary_id or dev_id == self.primary_id or len(self.wifi_connected_ids) <= 1:
                self._last_live_gaze = (ln, lp)
                self._post_ui(self._update_att_live_label)

        # 只在主设备或当前单设备时刷新顶部在座栏，避免多机互相覆盖闪烁
        if not self.primary_id or dev_id == self.primary_id or len(self.wifi_connected_ids) <= 1:
            seat_txt = "在座" if (seated or faces > 0) else "离座"
            status_text = f"[{dev_name}] {seat_txt} (人脸:{faces} 占座:{occ}%{look_txt}) | 状态:{evt} | 离开:{away_s}s{extra}" + (f" | {bg_txt}" if bg_txt else "")
            self._post_ui(lambda t=status_text: self.lbl_face.config(text=t))
            hud_text = (
                f"设备: {dev_name}   |   {seat_txt}（人脸: {faces}  占座: {occ}%）   |   "
                f"实时注视: {int(look_now) if look_now is not None else 0}% (6秒峰值: {int(look_pk) if look_pk is not None else 0}%)   |   "
                f"状态: {evt}"
            )
            self._post_ui(lambda ht=hud_text: self.lbl_cam_hud.config(text=ht) if hasattr(self, "lbl_cam_hud") else None)

        self.disp.off_mode = self._off_mode_cache
        if self._tray_paused:
            return

        # 仅已连接的机器人参与控屏（防止未选中的配网蓝牙干扰）
        active_ctrl_ids = self.wifi_connected_ids | self.link.connected_ble_ids()
        if active_ctrl_ids and dev_id not in active_ctrl_ids:
            return

        now = time.time()
        self._presence_map[dev_id] = (evt, now)

        # 任意一台已连机器人检测到在座/正脸唤醒 -> 立即唤醒/保持亮屏（多机安全 OR 逻辑）
        if evt in ("present", "wake"):
            if self.disp.is_dimmed or self.disp.is_screen_off:
                self._run_async(lambda: self.disp.wake_and_restore(f"{dev_name} 检测到正脸回来"))
                self._update_tray_visual((64, 235, 155), f"{APP_NAME} - 在座")
                self._post_ui(self._refresh_monitors_ui, delay_ms=1200)
            return

        if time.time() < self.suppress_until:
            return
        if self._guard_input_cache and get_pc_idle_seconds() < 20:
            return

        # 多机模式：只要还有另一台已连机器人最近 10 秒内报告在座，绝不调暗/息屏！
        for other_id, (other_evt, other_t) in list(self._presence_map.items()):
            if other_id != dev_id and other_id in active_ctrl_ids and (now - other_t < 10.0):
                if other_evt in ("present", "wake"):
                    return

        if evt == "dim":
            if not self.disp.is_dimmed and not self.disp.is_screen_off:
                self._update_tray_visual((255, 190, 60), f"{APP_NAME} - 离开已调暗")
                mb = self._min_bright_cache
                self._run_async(lambda: self.disp.dim_monitors(mb))
                self._post_ui(self._refresh_monitors_ui, delay_ms=600)
        elif evt == "off":
            if not self.disp.is_screen_off:
                self._update_tray_visual((110, 120, 140), f"{APP_NAME} - 离开已息屏")
                self._run_async(self.disp.turn_off_monitors)

    def _push_pc_telemetry(self):
        dim_s = self._dim_sec_cache
        off_s = self._off_sec_cache

        def _bg():
            cpu = int(psutil.cpu_percent(interval=None)) if HAS_PSUTIL else 0
            mem = int(psutil.virtual_memory().percent) if HAS_PSUTIL else 0
            up_kb, dn_kb = 0, 0
            if HAS_PSUTIL and self.last_net:
                try:
                    now_net = psutil.net_io_counters()
                    now_t = time.time()
                    dt = max(0.2, now_t - self.last_net_t)
                    up_kb = int((now_net.bytes_sent - self.last_net.bytes_sent) / 1024 / dt)
                    dn_kb = int((now_net.bytes_recv - self.last_net.bytes_recv) / 1024 / dt)
                    self.last_net = now_net
                    self.last_net_t = now_t
                except Exception:
                    pass
            self.link.send_json_all({
                "pc": {
                    "cpu": cpu,
                    "mem": mem,
                    "up": up_kb,
                    "dn": dn_kb,
                    "time": time.strftime("%H:%M"),
                    "date": time.strftime("%m-%d"),
                    "dim_s": dim_s,
                    "off_s": off_s,
                }
            })

        self._run_async(_bg)

    def _schedule_ticks(self):
        # 1) 在 Tkinter 主线程安全消费所有来自后台线程的 UI 回调（彻底杜绝跨线程死锁“未响应”！）
        for _ in range(40):
            try:
                fn, delay_ms = self._ui_q.get_nowait()
            except queue.Empty:
                break
            try:
                if delay_ms > 0:
                    self.root.after(delay_ms, fn)
                else:
                    fn()
            except Exception:
                pass

        # 2) 每 3 个 tick (~240ms) 同步缓存与刷新设备列表
        self._tick_n = getattr(self, "_tick_n", 0) + 1
        if self._tick_n % 3 == 0:
            self._refresh_ai_cfg_cache()
            self._refresh_device_list()

        if not self.log_q.empty():
            at_bottom = (self.txt_log.yview()[1] >= 0.985)
            lines_batch = []
            while not self.log_q.empty():
                lines_batch.append(self.log_q.get_nowait())
            self.txt_log.config(state="normal")
            self.txt_log.insert("end", "\n".join(lines_batch) + "\n")
            if self.log_autoscroll_var.get() and at_bottom:
                self.txt_log.see("end")
            self.txt_log.config(state="disabled")

        if not self.chat_q.empty():
            chat_at_bottom = (self.txt_chat.yview()[1] >= 0.985)
            self.txt_chat.config(state="normal")
            while not self.chat_q.empty():
                role, ts, text = self.chat_q.get_nowait()
                prefix = "你: " if role == "user" else ("小智: " if role == "ai" else "[系统] ")
                self.txt_chat.insert("end", f"[{ts}] {prefix}{text}\n", role)
            if chat_at_bottom:
                self.txt_chat.see("end")
            self.txt_chat.config(state="disabled")

        if self._guard_input_cache and (self.disp.is_dimmed or self.disp.is_screen_off):
            if get_pc_idle_seconds() < 1.5:
                self._run_async(lambda: self.disp.wake_and_restore("检测到键盘/鼠标操作"))
                self._update_tray_visual((56, 217, 255), f"{APP_NAME} - 在座")
                self.root.after(800, self._refresh_monitors_ui)

        self.root.after(80, self._schedule_ticks)

    def start_telemetry_timer(self):
        self._push_pc_telemetry()
        self.root.after(2000, self.start_telemetry_timer)

    def quit_app(self):
        self._stop_cam_stream(silent=True)
        try:
            self.disp.wake_and_restore("退出程序自动恢复")
        except Exception:
            pass
        self.memory_store.stop_scheduler()
        self.ai.stop()
        self.link.stop()
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        self.root.destroy()


def main():
    # 单实例互斥锁：防止误点两次 bat 开了两个托盘进程互抢 TCP 19528 语音端口
    mutex = kernel32.CreateMutexW(None, False, "DeskBotS3_PC_SingleInstance_Mutex")
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        try:
            r = tk.Tk()
            r.withdraw()
            messagebox.showinfo(APP_NAME, "DeskBot-S3 控制助手已经在运行了！\n\n请在桌面右下角系统托盘双击机器人图标打开主窗口。")
            r.destroy()
        except Exception:
            pass
        return

    start_hidden = ("--minimized" in sys.argv)
    root = tk.Tk()
    app = DeskBotApp(root, start_hidden=start_hidden)
    app.start_telemetry_timer()
    root.mainloop()
    if mutex:
        kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    main()
