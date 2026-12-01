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
    TTS_VOICES,
    AiVoiceGateway,
    asr_model_dir,
    asr_model_ready,
    download_asr_model,
    list_ollama_models,
)


APP_NAME = "DeskBot-S3"
APP_TITLE = "DeskBot-S3 — 智能桌面伴侣 · 控屏与 AI 语音识物"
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
    default_preset = "本地 Ollama (免Key/推荐5070Ti)"
    p = AI_PRESETS[default_preset]
    defaults = {
        "dim_sec": 30,
        "off_sec": 120,
        "min_bright": 0,
        "off_mode": "safe_black",
        "guard_input": True,
        "wifi_ssid": "",
        "start_minimized": True,
        # Phase 2 AI settings
        "ai_enabled": True,
        "ai_preset": default_preset,
        "ai_base_url": p["base_url"],
        "ai_api_key": p["api_key"],
        "ai_model": p["model"],
        "wake_words": "小智,你好小智,机器人",
        "free_talk": False,
        "tts_voice": "zh-CN-XiaoxiaoNeural",
        "tts_volume": 0.85,
        "asr_model": "base",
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
    def __init__(self, root, log_fn=print):
        self.root = root
        self.log = log_fn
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
        self.root.after(0, _create)

    def _hide_blackout(self):
        def _destroy():
            if self.blank_win is not None:
                try:
                    self.blank_win.destroy()
                except Exception:
                    pass
                self.blank_win = None
        self.root.after(0, _destroy)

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
DEVICE_ONLINE_SEC = 8.0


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
        "ver": str(msg.get("ver") or ""),
    }


class TriLinkManager:
    def __init__(self, on_message, on_status, log_fn, on_wifi_ip=None, on_presence=None):
        self.on_message = on_message
        self.on_status = on_status
        self.log = log_fn
        self.on_wifi_ip = on_wifi_ip
        self.on_presence = on_presence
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
        self.wifi_peer = None
        self.wifi_last_seen = 0.0

        self.ble_enabled = True
        self.ble_connected = False
        self.ble_last_ok = 0.0
        self.ble_loop = None
        self.ble_client = None
        self.ble_rx_buf = ""

    def start(self):
        threading.Thread(target=self._usb_loop, daemon=True).start()
        threading.Thread(target=self._udp_loop, daemon=True).start()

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
                    self._notify_status()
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
                self._notify_status()

                buf = b""
                while self.running and ser.is_open:
                    chunk = ser.read(256)
                    if chunk:
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            self._handle_line(line.decode("utf-8", errors="ignore").strip(), f"USB({port})")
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
                self._notify_status()
                time.sleep(1.5)

    def _udp_loop(self):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind(("0.0.0.0", UDP_PORT))
            sock.settimeout(1.0)
            self.udp_sock = sock
            self.log(f"[Wi-Fi] UDP 局域网/热点监听已启动 (端口 {UDP_PORT})")
        except Exception as e:
            self.log(f"[Wi-Fi] UDP 启动失败: {e}")
            return

        while self.running:
            try:
                data, addr = sock.recvfrom(2048)
                text = data.decode("utf-8", errors="ignore")
                selected = bool(self.wifi_peer) and addr[0] == self.wifi_peer[0]
                if selected:
                    self.wifi_last_seen = time.time()
                    self._notify_status()
                for line in text.splitlines():
                    line = line.strip()
                    if not (line.startswith("{") and line.endswith("}")):
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if self.on_presence:
                        self.on_presence(obj, addr[0])
                    if selected:
                        ip = obj.get("ip", "")
                        if ip and self.on_wifi_ip:
                            self.on_wifi_ip(ip)
                        self.on_message(obj, f"Wi-Fi({addr[0]})")
                self._maybe_discover()
            except socket.timeout:
                self._maybe_discover()
                now = time.time()
                if self.wifi_peer and self.wifi_last_seen and (now - self.wifi_last_seen > 15):
                    self.log("[Wi-Fi] 选中的机器人心跳超时")
                    self.wifi_last_seen = 0.0
                    self._notify_status()
            except Exception:
                time.sleep(0.5)

    def set_peer(self, ip):
        ip = (ip or "").strip()
        if not ip:
            self.wifi_peer = None
            self.wifi_last_seen = 0.0
        else:
            self.wifi_peer = (ip, UDP_PORT)
            self.wifi_last_seen = 0.0
        self._last_notify_key = None
        self._notify_status()

    def set_probe_ips(self, ips):
        with self._probe_lock:
            self.probe_ips = {ip for ip in ips if ip}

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
        try:
            self.udp_sock.sendto(payload, ("255.255.255.255", UDP_PORT))
        except Exception:
            pass
        with self._probe_lock:
            ips = list(self.probe_ips)
        for ip in ips:
            try:
                self.udp_sock.sendto(payload, (ip, UDP_PORT))
            except Exception:
                pass

    def provision_over_ble(self, ssid, password):
        """附近没有已选中的在线机器人时，临时连一次蓝牙把 Wi-Fi 写进去，写完即断开。"""
        if not HAS_BLE:
            self.log("[配网] 未安装 bleak，不能用本机蓝牙配网")
            return False

        async def _once():
            found = None
            devices = await BleakScanner.discover(timeout=6.0)
            for dev in devices:
                name = getattr(dev, "name", None) or ""
                if name.startswith(BLE_NAME_PREFIX) and ("Setup" in name or found is None):
                    found = dev
                    if "Setup" in name:
                        break
            if not found:
                return None
            payload = (json.dumps({"cmd": "set_wifi", "ssid": ssid, "pass": password}, separators=(",", ":")) + "\n").encode("utf-8")
            self.log(f"[BLE] 发现 {found.name}，正在写入 Wi-Fi...")
            async with BleakClient(found, timeout=12.0) as client:
                try:
                    mtu = int(getattr(client, "mtu_size", 23) or 23)
                except Exception:
                    mtu = 23
                step = max(20, mtu - 3)
                for i in range(0, len(payload), step):
                    await client.write_gatt_char(BLE_NUS_RX, payload[i:i + step], response=True)
            return found.name

        try:
            name = asyncio.run(_once())
        except Exception as e:
            self.log(f"[BLE] 配网失败: {e}")
            return False
        if not name:
            self.log("[配网] 附近没有搜到 DeskBot 蓝牙。也可以用手机连接开放热点 DeskBot-S3-，浏览器会弹出配网页。")
            return False
        self.log(f"[配网] 已通过蓝牙 {name} 写入 Wi-Fi：{ssid}")
        return True

    def _handle_line(self, text, source):
        if text.startswith("{") and text.endswith("}"):
            try:
                obj = json.loads(text)
                ip = obj.get("ip", "")
                if ip and self.on_wifi_ip:
                    self.on_wifi_ip(ip)
                self.on_message(obj, source)
            except Exception:
                pass

    def send_json(self, obj):
        payload = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        with self.ser_lock:
            if self.ser and self.ser.is_open:
                try:
                    self.ser.write(payload)
                    return True
                except Exception:
                    pass
        if self.udp_sock and self.wifi_peer:
            try:
                self.udp_sock.sendto(payload, self.wifi_peer)
                return True
            except Exception:
                pass
        if self.ble_connected and self.ble_client and self.ble_loop:
            async def _ble_write():
                try:
                    c = self.ble_client
                    if c and c.is_connected:
                        try:
                            mtu = int(getattr(c, "mtu_size", 23) or 23)
                        except Exception:
                            mtu = 23
                        step = max(20, mtu - 3)
                        for i in range(0, len(payload), step):
                            await c.write_gatt_char(BLE_NUS_RX, payload[i:i + step], response=True)
                except Exception as e:
                    now = time.time()
                    if now - getattr(self, "_ble_err_t", 0) > 5:
                        self._ble_err_t = now
                        self.log(f"[BLE] 写入设备失败: {e}")
            asyncio.run_coroutine_threadsafe(_ble_write(), self.ble_loop)
            return True
        return False

    def _notify_status(self):
        active = []
        if self.usb_connected:
            active.append(f"USB有线({self.usb_port_name})")
        fresh_wifi = bool(self.wifi_peer) and self.wifi_last_seen and (time.time() - self.wifi_last_seen < 15)
        if fresh_wifi:
            active.append(f"Wi-Fi({self.wifi_peer[0]})")
        if self.ble_connected:
            active.append("BLE蓝牙")
        if active:
            text, color, conn = "已连接: " + " + ".join(active), "green", True
        elif self.wifi_peer:
            text, color, conn = f"已选择 {self.wifi_peer[0]}，等待它出现在局域网...", "#d97706", False
        else:
            text, color, conn = "还没有选择机器人。配好网后，它会出现在下面的列表里。", "gray", False
        # 去重：文本没变就不要再 config 一次。
        # 否则心跳/串口/BLE 的每一次状态回调都会重绘这行 Label，
        # 用户看到的就是"文字没变却一直在闪"。
        if getattr(self, "_last_notify_key", None) == (text, color):
            return
        self._last_notify_key = (text, color)
        self.on_status(text, color, conn)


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
        self.disp = DisplayController(root=self.root, log_fn=self.log)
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
        self.ai_enabled_var = tk.BooleanVar(value=bool(self.cfg.get("ai_enabled", True)))
        self.ai_preset_var = tk.StringVar(value=self.cfg.get("ai_preset", "本地 Ollama (免Key/推荐5070Ti)"))
        self.ai_base_url_var = tk.StringVar(value=self.cfg.get("ai_base_url", "http://localhost:11434/v1"))
        self.ai_api_key_var = tk.StringVar(value=self.cfg.get("ai_api_key", "ollama"))
        self.ai_model_var = tk.StringVar(value=self.cfg.get("ai_model", "qwen2.5vl:7b"))
        self.wake_words_var = tk.StringVar(value=self.cfg.get("wake_words", "小智,你好小智,机器人"))
        self.free_talk_var = tk.BooleanVar(value=bool(self.cfg.get("free_talk", False)))
        self.tts_voice_label_var = tk.StringVar(value=self._voice_id_to_label(self.cfg.get("tts_voice", "zh-CN-XiaoxiaoNeural")))
        self.asr_model_var = tk.StringVar(value=self.cfg.get("asr_model", "base"))
        self.manual_input_var = tk.StringVar(value="")
        self._snap_photo_ref = None

        self.ai = AiVoiceGateway(
            get_cfg_fn=self._snapshot_ai_cfg,
            on_log=self.log,
            on_status=self.on_ai_status,
            on_chat=self.on_ai_chat,
            on_snapshot=self.on_ai_snapshot,
        )

        self.devices = {}
        self._dev_lock = threading.Lock()
        self._dev_sig = None
        self.active_id = str(self.cfg.get("active_id") or "")
        for item in self.cfg.get("devices") or []:
            if isinstance(item, dict) and item.get("id"):
                rec = {
                    "id": str(item.get("id")),
                    "name": str(item.get("name") or item.get("id")),
                    "ip": str(item.get("ip") or ""),
                    "note": str(item.get("note") or ""),
                    "ver": str(item.get("ver") or ""),
                    "last_seen": 0.0,
                }
                self.devices[rec["id"]] = rec

        self.link = TriLinkManager(
            on_message=self.on_device_msg,
            on_status=self.on_link_status,
            log_fn=self.log,
            on_wifi_ip=self.ai.set_device_ip,
            on_presence=self.on_robot_seen,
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
        if self.active_id in self.devices and self.devices[self.active_id].get("ip"):
            ip = self.devices[self.active_id]["ip"]
            self.link.set_peer(ip)
            self.ai.set_device_ip(ip)
        self.link.start()
        self.ai.start()
        self._refresh_monitors_ui()
        self._schedule_ticks()
        # 首次使用：没有任何语音识别模型时弹窗引导下载（模型不随仓库分发）
        self.root.after(1800, self._check_first_run_model)

    def _voice_id_to_label(self, vid):
        for k, label in TTS_VOICES:
            if k == vid:
                return f"{label} [{k}]"
        return f"{TTS_VOICES[0][1]} [{TTS_VOICES[0][0]}]"

    def _voice_label_to_id(self, label):
        for k, lbl in TTS_VOICES:
            if k in label or lbl in label:
                return k
        return "zh-CN-XiaoxiaoNeural"

    def _snapshot_ai_cfg(self):
        return {
            "ai_enabled": bool(self.ai_enabled_var.get()),
            "ai_base_url": self.ai_base_url_var.get().strip(),
            "ai_api_key": self.ai_api_key_var.get().strip(),
            "ai_model": self.ai_model_var.get().strip(),
            "wake_words": self.wake_words_var.get().strip(),
            "free_talk": bool(self.free_talk_var.get()),
            "tts_voice": self._voice_label_to_id(self.tts_voice_label_var.get()),
            "tts_volume": float(self.cfg.get("tts_volume", 0.85)),
            "asr_model": self.asr_model_var.get().strip() or "base",
        }

    def _build_ui(self):
        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True, padx=8, pady=8)

        tab_ctrl = ttk.Frame(nb)
        tab_ai = ttk.Frame(nb)
        nb.add(tab_ctrl, text="  控屏与设备连接  ")
        nb.add(tab_ai, text="  AI 语音对话与 800x600 拍照识物  ")

        self._build_ctrl_tab(tab_ctrl)
        self._build_ai_tab(tab_ai)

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

        frm_dev = ttk.LabelFrame(parent, text="局域网里的机器人", padding=8)
        frm_dev.pack(fill="x", **pad)
        ttk.Label(
            frm_dev,
            text="第一次使用：手机蓝牙搜 DeskBot-S3-Setup，或连接开放热点 DeskBot-S3-（屏幕上有完整名字）。连上热点后浏览器会打开配网页。配好后，机器人会出现在这个列表里，点一下再连接。以后要加别的机器人，同样配网，或手动填 IP。",
            wraplength=760,
            justify="left",
        ).pack(anchor="w", pady=(0, 6))
        cols = ("name", "ip", "note", "state")
        self.tree_dev = ttk.Treeview(frm_dev, columns=cols, show="headings", height=4)
        for col, title, width in (
            ("name", "名称", 180),
            ("ip", "IP", 140),
            ("note", "备注", 180),
            ("state", "状态", 80),
        ):
            self.tree_dev.heading(col, text=title)
            self.tree_dev.column(col, width=width, anchor="w")
        self.tree_dev.pack(fill="x")
        dev_btns = ttk.Frame(frm_dev)
        dev_btns.pack(fill="x", pady=(6, 0))
        ttk.Button(dev_btns, text="连接选中", command=self._connect_selected).pack(side="left", padx=(0, 6))
        ttk.Button(dev_btns, text="断开", command=self._disconnect_robot).pack(side="left", padx=(0, 6))
        ttk.Button(dev_btns, text="手动添加", command=self._add_robot).pack(side="left", padx=(0, 6))
        ttk.Button(dev_btns, text="改备注", command=self._rename_robot).pack(side="left", padx=(0, 6))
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
        ttk.Label(r3, text="Wi-Fi名(电脑移动热点/家里):").pack(side="left")
        ttk.Entry(r3, textvariable=self.ssid_var, width=18).pack(side="left", padx=4)
        ttk.Label(r3, text="密码:").pack(side="left")
        ttk.Entry(r3, textvariable=self.pass_var, width=16, show="*").pack(side="left", padx=4)
        ttk.Button(r3, text="推送Wi-Fi给设备", command=self._send_wifi_cfg).pack(side="left", padx=6)

        # 4. 日志区
        frm_log = ttk.LabelFrame(parent, text="系统运行日志", padding=6)
        frm_log.pack(fill="both", expand=True, **pad)
        self.txt_log = tk.Text(frm_log, height=10, font=("Consolas", 9), state="disabled")
        self.txt_log.pack(fill="both", expand=True)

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
        ttk.Checkbutton(row_sw, text="免唤醒直聊（看视频时请勿勾选，平时喊“小智”唤醒）", variable=self.free_talk_var, command=self._persist_cfg).pack(side="left")
        ttk.Button(row_sw, text="清空记忆", command=self.ai.clear_history).pack(side="right")

        # 2. 模型与语音配置
        frm_m = ttk.LabelFrame(parent, text="大模型后端配置（支持本地 Ollama / 免费云端视觉 API 一键切换）", padding=8)
        frm_m.pack(fill="x", **pad)

        r_p = ttk.Frame(frm_m)
        r_p.pack(fill="x", pady=2)
        ttk.Label(r_p, text="服务商预设:").pack(side="left")
        cmb_preset = ttk.Combobox(r_p, textvariable=self.ai_preset_var, values=list(AI_PRESETS.keys()), width=30, state="readonly")
        cmb_preset.pack(side="left", padx=6)
        cmb_preset.bind("<<ComboboxSelected>>", self._on_preset_change)
        ttk.Button(r_p, text="检测本机 Ollama 模型", command=self._detect_ollama).pack(side="left", padx=4)
        ttk.Button(r_p, text="保存 AI 配置", command=self._save_ai_cfg).pack(side="right")

        r_u = ttk.Frame(frm_m)
        r_u.pack(fill="x", pady=3)
        ttk.Label(r_u, text="Base URL:").pack(side="left")
        ttk.Entry(r_u, textvariable=self.ai_base_url_var, width=40).pack(side="left", padx=4)
        ttk.Label(r_u, text="模型:").pack(side="left", padx=(6, 0))
        self.cmb_model = ttk.Combobox(r_u, textvariable=self.ai_model_var, width=22)
        self.cmb_model.pack(side="left", padx=4)

        r_k = ttk.Frame(frm_m)
        r_k.pack(fill="x", pady=3)
        ttk.Label(r_k, text="API Key:").pack(side="left")
        ttk.Entry(r_k, textvariable=self.ai_api_key_var, width=32, show="*").pack(side="left", padx=4)
        ttk.Label(r_k, text="唤醒词:").pack(side="left", padx=(8, 0))
        ttk.Entry(r_k, textvariable=self.wake_words_var, width=24).pack(side="left", padx=4)

        r_v = ttk.Frame(frm_m)
        r_v.pack(fill="x", pady=3)
        ttk.Label(r_v, text="播报音色:").pack(side="left")
        voice_labels = [f"{lbl} [{vid}]" for vid, lbl in TTS_VOICES]
        ttk.Combobox(r_v, textvariable=self.tts_voice_label_var, values=voice_labels, width=34, state="readonly").pack(side="left", padx=4)
        ttk.Label(r_v, text="本地语音识别模型:").pack(side="left", padx=(10, 0))
        self.cmb_asr = ttk.Combobox(r_v, textvariable=self.asr_model_var, values=ASR_MODEL_CHOICES,
                                    width=8, state="readonly")
        self.cmb_asr.pack(side="left", padx=4)
        self.cmb_asr.bind("<<ComboboxSelected>>", self._on_asr_model_change)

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

    # ---------------- AI 界面交互 ----------------
    def _on_preset_change(self, _evt=None):
        name = self.ai_preset_var.get()
        p = AI_PRESETS.get(name)
        if p:
            if p["base_url"]:
                self.ai_base_url_var.set(p["base_url"])
            if p["model"]:
                self.ai_model_var.set(p["model"])
            if p["api_key"]:
                self.ai_api_key_var.set(p["api_key"])
            self._persist_cfg()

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
            self.root.after(0, _ui)
        self._run_async(_work)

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
                self.root.after(0, lambda: self._on_model_downloaded(size))
            except Exception as e:
                self.log(f"[模型] 下载失败: {str(e)[:160]}")
                self.log(f"[模型] 可手动下载后放到: {target_dir}")
            finally:
                self._dl_running = False
                self.root.after(0, self._restore_asr_combo)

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

    def _send_manual_chat(self, with_photo=False):
        q = self.manual_input_var.get().strip()
        if not q:
            q = "帮我看看摄像头前面是什么东西？" if with_photo else ""
        if not q:
            return
        self.manual_input_var.set("")
        self._persist_cfg()
        self.ai.ask_manual(q, with_photo=with_photo, speak=True)

    def _test_snap_only(self):
        def _work():
            if not self.ai.connected:
                self.log("[视觉] 设备尚未连入 Wi-Fi 语音通道，请先在第一页推送电脑移动热点 Wi-Fi！")
                self.on_ai_chat("sys", "请先连入电脑移动热点/Wi-Fi 后再抓拍 800x600 高清图")
                return
            self.log("[视觉] 正在抓拍 800x600 (SVGA) 测试图...")
            jpg = self.ai.request_hd_snapshot(timeout=6.0)
            if jpg:
                self.log(f"[视觉] 测试抓拍成功 ({len(jpg) / 1024:.1f} KB)，已保存到 {self.ai.last_jpg_path}")
            else:
                self.log("[视觉] 抓拍超时，请检查小板状态")
        self._run_async(_work)

    def on_ai_status(self, text, color):
        self.root.after(0, lambda: self.lbl_ai_status.config(text=text, foreground=color))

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
            self.root.after(0, _update)
        except Exception as e:
            self.log(f"[视觉] 缩略图解码失败: {e}")

    # ---------------- 系统托盘 ----------------
    def _start_tray(self):
        if not HAS_TRAY:
            return
        menu = pystray.Menu(
            pystray.MenuItem("打开控制面板", lambda _icon, _item: self.root.after(0, self.show_window), default=True),
            pystray.MenuItem("采集空座位背景 (5秒后)", lambda _icon, _item: self.root.after(0, self._calibrate_empty_seat)),
            pystray.MenuItem("立即恢复双屏亮度", lambda _icon, _item: self._run_async(lambda: self.disp.wake_and_restore("托盘手动恢复"))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "启用 AI 语音对话",
                lambda _icon, _item: self.root.after(0, lambda: self.ai_enabled_var.set(not self.ai_enabled_var.get())),
                checked=lambda _item: self.ai_enabled_var.get(),
            ),
            pystray.MenuItem(
                "暂停自动控屏",
                lambda _icon, _item: self.root.after(0, lambda: self.paused_var.set(not self.paused_var.get())),
                checked=lambda _item: self.paused_var.get(),
            ),
            pystray.MenuItem(
                "开机自动启动",
                lambda _icon, _item: self.root.after(0, self._toggle_autostart_from_tray),
                checked=lambda _item: self.autostart_var.get(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(f"退出 {APP_NAME}", lambda _icon, _item: self.root.after(0, self.quit_app)),
        )
        self.tray_icon = pystray.Icon(APP_NAME, make_tray_icon((130, 145, 165)), f"{APP_NAME} (等待连接)", menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def _update_tray_visual(self, color_rgb, tip):
        if self.tray_icon:
            try:
                self.tray_icon.icon = make_tray_icon(color_rgb)
                self.tray_icon.title = tip
            except Exception:
                pass

    def hide_to_tray(self):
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

    def _run_async(self, fn):
        threading.Thread(target=fn, daemon=True).start()

    def _persist_cfg(self):
        self.cfg.update({
            "dim_sec": int(self.dim_sec_var.get()),
            "off_sec": int(self.off_sec_var.get()),
            "min_bright": int(self.min_bright_var.get()),
            "off_mode": self.off_mode_var.get(),
            "guard_input": bool(self.guard_input_var.get()),
            "wifi_ssid": self.ssid_var.get().strip(),
            "devices": self._device_snapshots(),
            "active_id": self.active_id,
            "ai_enabled": bool(self.ai_enabled_var.get()),
            "ai_preset": self.ai_preset_var.get(),
            "ai_base_url": self.ai_base_url_var.get().strip(),
            "ai_api_key": self.ai_api_key_var.get().strip(),
            "ai_model": self.ai_model_var.get().strip(),
            "wake_words": self.wake_words_var.get().strip(),
            "free_talk": bool(self.free_talk_var.get()),
            "tts_voice": self._voice_label_to_id(self.tts_voice_label_var.get()),
            "asr_model": self.asr_model_var.get().strip() or "base",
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
            ok = self.link.send_json({"cmd": "calib_bg"})
            if ok:
                self.log("[标定] 已发送空座位背景采集指令！以后坐着思考/看剧不露脸也不会倒计时")
            else:
                self.log("[标定] 失败：设备尚未连接")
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
        ok = self.link.send_json({"cmd": "set_mode", "usb": int(usb_mode)})
        mode_str = "纯 USB 有线模式（关屏）" if usb_mode else "亮屏 Wi-Fi + BLE 模式"
        if ok:
            self.log(f"[指令] 已切换设备 → {mode_str}（设备将自动重启）")
        else:
            messagebox.showwarning("未连接", "尚未连接到设备，也可直接长按设备 BOOT 键 3 秒切换模式！")

    def _device_snapshots(self):
        with self._dev_lock:
            return [
                {
                    "id": rec["id"],
                    "name": rec.get("name") or rec["id"],
                    "ip": rec.get("ip") or "",
                    "note": rec.get("note") or "",
                    "ver": rec.get("ver") or "",
                }
                for rec in self.devices.values()
            ]

    def _sync_probe_ips(self):
        with self._dev_lock:
            ips = [rec.get("ip") or "" for rec in self.devices.values()]
        self.link.set_probe_ips(ips)

    def _save_devices(self):
        self.cfg["devices"] = self._device_snapshots()
        self.cfg["active_id"] = self.active_id
        save_config(self.cfg)
        self._sync_probe_ips()

    def _refresh_device_list(self):
        now = time.time()
        with self._dev_lock:
            rows = []
            for rec in self.devices.values():
                online = (now - float(rec.get("last_seen") or 0)) <= DEVICE_ONLINE_SEC
                if rec["id"] == self.active_id and online:
                    state = "已连接"
                elif online:
                    state = "在线"
                else:
                    state = "离线"
                rows.append((rec["id"], rec.get("name") or "", rec.get("ip") or "", rec.get("note") or "", state))
        rows.sort(key=lambda row: (row[4] == "离线", row[1]))
        sig = tuple(rows)
        if sig == self._dev_sig:
            return
        self._dev_sig = sig
        selected = self.tree_dev.selection()
        self.tree_dev.delete(*self.tree_dev.get_children())
        for dev_id, name, ip, note, state in rows:
            self.tree_dev.insert("", "end", iid=dev_id, values=(name, ip, note, state))
        if selected and self.tree_dev.exists(selected[0]):
            self.tree_dev.selection_set(selected[0])

    def on_robot_seen(self, msg, source_ip):
        info = robot_from_packet(msg, source_ip)
        if not info:
            return
        now = time.time()
        log_line = None
        ip_changed = None
        should_save = False
        with self._dev_lock:
            dev_id = info["id"]
            manual_id = "manual:" + info["ip"]
            carried_note = ""
            if manual_id in self.devices and manual_id != dev_id:
                carried_note = self.devices[manual_id].get("note") or ""
                if self.active_id == manual_id:
                    self.active_id = dev_id
                del self.devices[manual_id]
                should_save = True
            rec = self.devices.get(dev_id)
            was_online = bool(rec) and (now - float(rec.get("last_seen") or 0)) <= DEVICE_ONLINE_SEC
            if rec is None:
                rec = {"id": dev_id, "note": carried_note, "name": info["name"], "ip": info["ip"], "ver": info["ver"], "last_seen": 0.0}
                self.devices[dev_id] = rec
                should_save = True
            if carried_note and not rec.get("note"):
                rec["note"] = carried_note
                should_save = True
            if rec.get("ip") != info["ip"]:
                ip_changed = info["ip"]
                should_save = True
            rec["name"] = info["name"]
            rec["ip"] = info["ip"]
            if info["ver"]:
                rec["ver"] = info["ver"]
            rec["last_seen"] = now
            if not was_online:
                log_line = f"[发现] {info['name']}  {info['ip']}"
        if ip_changed and self.active_id == info["id"]:
            self.link.set_peer(ip_changed)
            self.ai.set_device_ip(ip_changed)
        if log_line:
            self.log(log_line)
        if should_save:
            self.root.after(0, self._save_devices)
        self.root.after(0, self._refresh_device_list)

    def _selected_device_id(self):
        sel = self.tree_dev.selection()
        return sel[0] if sel else ""

    def _connect_selected(self):
        dev_id = self._selected_device_id()
        with self._dev_lock:
            rec = dict(self.devices.get(dev_id) or {})
        if not rec:
            messagebox.showinfo("提示", "先在列表里选一台机器人")
            return
        if not rec.get("ip"):
            messagebox.showwarning("提示", "这台机器人还没有 IP")
            return
        self.active_id = dev_id
        self.link.set_peer(rec["ip"])
        self.ai.set_device_ip(rec["ip"])
        self._save_devices()
        self._dev_sig = None
        self._refresh_device_list()
        self.log(f"[连接] 已选择 {rec.get('name')} ({rec['ip']})")

    def _disconnect_robot(self):
        self.active_id = ""
        self.link.set_peer("")
        self.ai.set_device_ip("")
        self._save_devices()
        self._dev_sig = None
        self._refresh_device_list()
        self.log("[连接] 已断开当前机器人")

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
                    "last_seen": 0.0,
                }
        self._save_devices()
        self._dev_sig = None
        self._refresh_device_list()
        self.log(f"[发现] 已手动添加 {ip}，正在向这个地址询问")

    def _rename_robot(self):
        dev_id = self._selected_device_id()
        with self._dev_lock:
            rec = self.devices.get(dev_id)
            current = rec.get("note") if rec else None
        if current is None:
            messagebox.showinfo("提示", "先在列表里选一台机器人")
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
            messagebox.showinfo("提示", "先在列表里选一台机器人")
            return
        name = self.devices[dev_id].get("name") or dev_id
        if not messagebox.askyesno("删除", f"从列表里去掉 {name}？机器人本身不会被清除。"):
            return
        with self._dev_lock:
            self.devices.pop(dev_id, None)
        if self.active_id == dev_id:
            self.active_id = ""
            self.link.set_peer("")
            self.ai.set_device_ip("")
        self._save_devices()
        self._dev_sig = None
        self._refresh_device_list()

    def _send_wifi_cfg(self):
        ssid = self.ssid_var.get().strip()
        pwd = self.pass_var.get()
        if not ssid:
            messagebox.showwarning("提示", "请先填写 Wi-Fi / Windows 移动热点名称")
            return
        self._persist_cfg()
        fresh = bool(self.link.wifi_peer) and self.link.wifi_last_seen and (time.time() - self.link.wifi_last_seen < 15)
        if fresh and self.link.send_json({"cmd": "set_wifi", "ssid": ssid, "pass": pwd}):
            self.log(f"[配网] 已向选中的机器人推送 Wi-Fi：{ssid}")
            return
        if self.link.usb_connected and self.link.send_json({"cmd": "set_wifi", "ssid": ssid, "pass": pwd}):
            self.log(f"[配网] 已通过 USB 推送 Wi-Fi：{ssid}")
            return
        self.log("[配网] 没有已连接的机器人，改为搜索附近的 DeskBot 蓝牙...")
        self._run_async(lambda: self.link.provision_over_ble(ssid, pwd))

    def _refresh_monitors_ui(self):
        def _work():
            infos = self.disp.get_all_brightness()
            parts = [f"显示器#{m['idx']+1}: {m['cur']}%" if m["ok"] else f"显示器#{m['idx']+1}: 不支持DDC" for m in infos]
            text = "  |  ".join(parts) if parts else "未检测到 DDC/CI 显示器"
            self.root.after(0, lambda: self.lbl_monitors.config(text=text))
        self._run_async(_work)

    def on_link_status(self, text, color, connected):
        self.is_connected = connected
        # 双重去重：状态回调可能来自 BLE 事件、串口事件、心跳超时等多个线程，
        # 文本相同就不动 Label，避免无意义重绘造成的闪烁。
        if getattr(self, "_last_link_key", None) == (text, color):
            return
        self._last_link_key = (text, color)
        self.root.after(0, lambda: self.lbl_conn.config(text=text, foreground=color))
        self._update_tray_visual((56, 217, 255) if connected else (130, 145, 165), f"{APP_NAME} - {text}")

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

    def on_device_msg(self, msg, source):
        evt = msg.get("event")
        if not evt or evt == "announce":
            return
        away_s = msg.get("away_s", 0)
        faces = msg.get("faces", 0)
        seated = msg.get("seated", 0)
        occ = msg.get("occ", 0)
        ip = msg.get("ip", "")
        extra = f" | IP: {ip}" if ip else ""
        wst = msg.get("wst")
        wr = msg.get("wr", 0)
        if wst is not None:
            wtxt = self._wifi_state_text(int(wst), int(wr))
            extra += f" | Wi-Fi: {wtxt}"
            if wtxt != getattr(self, "_last_wifi_txt", None):
                self._last_wifi_txt = wtxt
                self.log(f"[设备Wi-Fi] {wtxt}")
        wd = msg.get("wd", "")
        if wd and wd != getattr(self, "_last_wifi_diag", ""):
            self._last_wifi_diag = wd
            self.log(f"[设备Wi-Fi诊断] {wd}")
        # ---- 语音链路诊断（板子屏幕日志抓不到时的唯一观测点）----
        mic_ok = msg.get("mic")
        spk_ok = msg.get("spk")
        rms = int(msg.get("rms") or 0)
        if mic_ok is not None:
            key = (int(mic_ok), int(spk_ok or 0))
            if key != getattr(self, "_last_voice_ok", None):
                self._last_voice_ok = key
                if not key[0]:
                    self.log("[语音] ⚠ 麦克风 I2S 未初始化成功 → 板子不会有任何声音上行"
                             "（多为内部 DMA 内存不足或引脚被占用）")
                elif not key[1]:
                    self.log("[语音] 麦克风已就绪，但喇叭 I2S 初始化失败（能听不能说）")
                else:
                    self.log("[语音] 麦克风+喇叭 I2S 均已就绪")
            self._rms_peak = max(rms, getattr(self, "_rms_peak", 0))
            nowt = time.time()
            if nowt - getattr(self, "_rms_log_t", 0) > 10:
                self._rms_log_t = nowt
                self.log(f"[语音] 麦克风电平 峰值={self._rms_peak} 当前={rms}"
                         "（正常说话峰值应 >600；长期 0~50 说明麦克风没信号）")
                self._rms_peak = 0
        bg_ready = msg.get("bg")
        bg_txt = ""
        if bg_ready is not None:
            bg_txt = "背景:已就绪" if int(bg_ready) else "背景:待自动采集"
            if bg_ready != getattr(self, "_last_bg_ready", None):
                self._last_bg_ready = bg_ready
                self.log("[空座背景] 从板子 Flash 自动恢复，无需手动采集" if int(bg_ready)
                         else "[空座背景] 尚未采集：倒计时已暂停，画面静止无人时板子会自动采集")
        seat_txt = "在座" if (seated or faces > 0) else "离座"
        # 不再显示"通道: xxx"：上方"已连接: Wi-Fi + BLE蓝牙"已经说明了链路，
        # 这里只保留感知/网络状态，既简洁也减少了文字长度变化带来的抖动
        status_text = f"{seat_txt} (人脸:{faces} 占座:{occ}%) | 状态:{evt} | 离开:{away_s}s{extra}" + (f" | {bg_txt}" if bg_txt else "")
        self.root.after(0, lambda: self.lbl_face.config(text=status_text))

        self.disp.off_mode = self.off_mode_var.get()

        if self.paused_var.get():
            return

        if evt in ("present", "wake"):
            if self.disp.is_dimmed or self.disp.is_screen_off:
                self._run_async(lambda: self.disp.wake_and_restore("设备检测到正脸回来"))
                self._update_tray_visual((64, 235, 155), f"{APP_NAME} - 在座")
                self.root.after(1200, self._refresh_monitors_ui)
            return

        if time.time() < self.suppress_until:
            return

        if self.guard_input_var.get() and get_pc_idle_seconds() < 20:
            return

        if evt == "dim":
            if not self.disp.is_dimmed and not self.disp.is_screen_off:
                self._update_tray_visual((255, 190, 60), f"{APP_NAME} - 离开已调暗")
                self._run_async(lambda: self.disp.dim_monitors(self.min_bright_var.get()))
                self.root.after(600, self._refresh_monitors_ui)
        elif evt == "off":
            if not self.disp.is_screen_off:
                self._update_tray_visual((110, 120, 140), f"{APP_NAME} - 离开已息屏")
                self._run_async(self.disp.turn_off_monitors)

    def _push_pc_telemetry(self):
        cpu = int(psutil.cpu_percent(interval=None)) if HAS_PSUTIL else 0
        mem = int(psutil.virtual_memory().percent) if HAS_PSUTIL else 0
        up_kb, dn_kb = 0, 0
        if HAS_PSUTIL and self.last_net:
            now_net = psutil.net_io_counters()
            now_t = time.time()
            dt = max(0.2, now_t - self.last_net_t)
            up_kb = int((now_net.bytes_sent - self.last_net.bytes_sent) / 1024 / dt)
            dn_kb = int((now_net.bytes_recv - self.last_net.bytes_recv) / 1024 / dt)
            self.last_net = now_net
            self.last_net_t = now_t

        self.link.send_json({
            "pc": {
                "cpu": cpu,
                "mem": mem,
                "up": up_kb,
                "dn": dn_kb,
                "time": time.strftime("%H:%M"),
                "date": time.strftime("%m-%d"),
                "dim_s": int(self.dim_sec_var.get()),
                "off_s": int(self.off_sec_var.get()),
            }
        })

    def _schedule_ticks(self):
        self._refresh_device_list()
        while not self.log_q.empty():
            line = self.log_q.get_nowait()
            self.txt_log.config(state="normal")
            self.txt_log.insert("end", line + "\n")
            self.txt_log.see("end")
            self.txt_log.config(state="disabled")

        while not self.chat_q.empty():
            role, ts, text = self.chat_q.get_nowait()
            prefix = "你: " if role == "user" else ("小智: " if role == "ai" else "[系统] ")
            self.txt_chat.config(state="normal")
            self.txt_chat.insert("end", f"[{ts}] {prefix}{text}\n", role)
            self.txt_chat.see("end")
            self.txt_chat.config(state="disabled")

        if self.guard_input_var.get() and (self.disp.is_dimmed or self.disp.is_screen_off):
            if get_pc_idle_seconds() < 1.5:
                self._run_async(lambda: self.disp.wake_and_restore("检测到键盘/鼠标操作"))
                self._update_tray_visual((56, 217, 255), f"{APP_NAME} - 在座")
                self.root.after(800, self._refresh_monitors_ui)

        self.root.after(250, self._schedule_ticks)

    def start_telemetry_timer(self):
        self._push_pc_telemetry()
        self.root.after(2000, self.start_telemetry_timer)

    def quit_app(self):
        try:
            self.disp.wake_and_restore("退出程序自动恢复")
        except Exception:
            pass
        self.ai.stop()
        self.link.stop()
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        self.root.destroy()


def main():
    start_hidden = ("--minimized" in sys.argv)
    root = tk.Tk()
    app = DeskBotApp(root, start_hidden=start_hidden)
    app.start_telemetry_timer()
    root.mainloop()


if __name__ == "__main__":
    main()
