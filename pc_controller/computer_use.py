# -*- coding: utf-8 -*-
"""
Lumo (哦莫) v2.0 公共大脑 — UIA / 视觉双轨高速控电脑 + 三级无按键安全确认 + 技能缓存

架构原则：
  - Track 1 (高速 UIA / Win32 原生通道，<80ms)：
      优先枚举目标窗口的 Windows UI Automation 控件树，直接定位并点击/聚焦/输入，
      或者直接执行原生快捷操作（打开应用、打开网页、切换窗口、媒体控制、系统音量、快捷键），
      彻底摆脱纯视觉点击慢吞吞的问题，且普通无独显 CPU 电脑飞速运行！
  - Track 2 (多模态视觉兜底通道)：
      当 UIA 找不到目标（Canvas/游戏/复杂 Web 自绘界面）时，自动抓取授权窗口低清截图，
      让大模型以 0..1000 归一化坐标定位目标，映射回屏幕像素点击。
  - Skill Cache (本地技能缓存 pc_controller/skill_cache.json)：
      高频成功动作自动记住 `(进程名, 意图关键词) -> 动作方案`，下次 <50ms 命中。
  - 三级无按键安全确认（彻底去掉硬件物理按钮）：
      * L1 低风险（自动执行）：查控件树、切窗口、调音量、滚轮、打开记事本/计算器/浏览器
      * L2 中风险（可配置自动放行或弹窗确认）：点击普通按钮、输入文字
      * L3 高风险（强制电脑端弹窗二次确认，绝不绕过）：发送消息、删除文件、关闭程序、支付/转账、运行命令
"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import json
import os
import re
import subprocess
import time
import webbrowser
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

try:
    import uiautomation as auto
    HAS_UIA = True
except Exception:
    HAS_UIA = False

from screen_guard import WhitelistScreenGuard, WindowInfo


user32 = ctypes.windll.user32

# Win32 鼠标/键盘常量
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

VK_MAP = {
    "ctrl": 0x11, "control": 0x11,
    "alt": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "enter": 0x0D, "return": 0x0D,
    "esc": 0x1B, "escape": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E, "del": 0x2E,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pgup": 0x21, "pgdn": 0x22,
    "vol_mute": 0xAD, "vol_down": 0xAE, "vol_up": 0xAF,
    "media_next": 0xB0, "media_prev": 0xB1, "media_play_pause": 0xB3,
    "f4": 0x73, "f5": 0x74,
}
for _i in range(26):
    VK_MAP[chr(ord("a") + _i)] = 0x41 + _i
for _i in range(10):
    VK_MAP[str(_i)] = 0x30 + _i


# 高风险关键词（无论什么动作，只要涉及就自动升级到 L3 强制确认）
L3_DANGER_KEYWORDS = (
    "发送", "发给", "send", "提交", "删除", "删掉", "清空", "格式化",
    "支付", "付款", "转账", "下单", "购买", "关闭", "退出", "关机", "重启",
    "alt+f4", "del", "delete", "rm ", "remove",
)


@dataclass
class ControlAction:
    kind: str  # "open_app" | "open_url" | "click_uia" | "click_xy" | "type_text" | "hotkey" | "scroll" | "media" | "focus_window"
    summary: str
    params: Dict[str, Any] = field(default_factory=dict)
    risk_level: str = "L1"  # "L1" | "L2" | "L3"
    track: str = "UIA/原生"  # "UIA/原生" | "视觉VLM" | "技能缓存"


@dataclass
class ControlResult:
    ok: bool
    message: str
    track: str = ""
    risk_level: str = "L1"
    elapsed_ms: int = 0
    needs_confirm: bool = False
    denied: bool = False


@dataclass
class UIAControlNode:
    idx: int
    name: str
    control_type: str
    rect: Tuple[int, int, int, int]

    @property
    def center(self) -> Tuple[int, int]:
        l, t, r, b = self.rect
        return ((l + r) // 2, (t + b) // 2)


# ---------------- Win32 轻量原生输入（免 pyautogui 依赖） ----------------
def _click_screen_xy(x: int, y: int, double: bool = False, right: bool = False):
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    down = MOUSEEVENTF_RIGHTDOWN if right else MOUSEEVENTF_LEFTDOWN
    up = MOUSEEVENTF_RIGHTUP if right else MOUSEEVENTF_LEFTUP
    user32.mouse_event(down, 0, 0, 0, 0)
    time.sleep(0.02)
    user32.mouse_event(up, 0, 0, 0, 0)
    if double and not right:
        time.sleep(0.05)
        user32.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.02)
        user32.mouse_event(up, 0, 0, 0, 0)


def _scroll_screen(delta: int):
    # delta > 0 向上滚，delta < 0 向下滚（120 为一格）
    user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, int(delta) * 120, 0)


def _press_hotkey(keys: List[str]):
    vks = [VK_MAP.get(k.strip().lower(), 0) for k in keys]
    vks = [v for v in vks if v]
    if not vks:
        return
    for vk in vks:
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.015)
    for vk in reversed(vks):
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.015)


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("_pad", ctypes.c_ubyte * 32)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


def _type_unicode_text(text: str):
    """使用 Win32 SendInput + KEYEVENTF_UNICODE 原生打字，100% 支持中英文且不破坏剪贴板。"""
    for ch in text:
        code = ord(ch)
        if code > 0xFFFF:
            continue
        inp_down = _INPUT()
        inp_down.type = 1  # INPUT_KEYBOARD
        inp_down.u.ki = _KEYBDINPUT(0, code, KEYEVENTF_UNICODE, 0, None)
        inp_up = _INPUT()
        inp_up.type = 1
        inp_up.u.ki = _KEYBDINPUT(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, None)
        arr = (_INPUT * 2)(inp_down, inp_up)
        user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(_INPUT))
        time.sleep(0.008)


def classify_action_risk(action: ControlAction) -> str:
    """自动判定三级安全风险等级 L1 / L2 / L3。"""
    blob = f"{action.kind} {action.summary} {json.dumps(action.params, ensure_ascii=False)}".lower()
    if any(k in blob for k in L3_DANGER_KEYWORDS):
        return "L3"
    if action.kind in ("open_app", "open_url", "media", "scroll", "focus_window"):
        return "L1"
    if action.kind == "hotkey":
        hk = "+".join(action.params.get("keys", [])).lower()
        if any(d in hk for d in ("f4", "del", "enter")):
            return "L3"
        return "L2"
    if action.kind in ("click_uia", "click_xy", "type_text"):
        return "L2"
    return "L3"


# 常见安全桌面应用速开表
SAFE_APP_ALIASES: Dict[str, Tuple[str, List[str]]] = {
    "记事本": ("记事本", ["notepad.exe"]),
    "notepad": ("记事本", ["notepad.exe"]),
    "计算器": ("计算器", ["calc.exe"]),
    "calculator": ("计算器", ["calc.exe"]),
    "资源管理器": ("文件资源管理器", ["explorer.exe"]),
    "文件夹": ("文件资源管理器", ["explorer.exe"]),
    "画图": ("画图", ["mspaint.exe"]),
    "浏览器": ("默认浏览器", ["__url__:https://www.bing.com"]),
    "b站": ("Bilibili", ["__url__:https://www.bilibili.com"]),
    "bilibili": ("Bilibili", ["__url__:https://www.bilibili.com"]),
    "github": ("GitHub", ["__url__:https://github.com"]),
}


def parse_natural_computer_command(text: str) -> Optional[ControlAction]:
    """将自然中文语音/文字指令解析为结构化控电脑动作（Track 1 快速规划）。"""
    raw = (text or "").strip()
    if not raw:
        return None
    low = raw.lower()

    # 1) 媒体与音量控制 (L1)
    if any(k in raw for k in ("调大音量", "声音大一点", "音量加", "大声一点")):
        return ControlAction("media", "调高系统音量", {"key": "vol_up", "repeat": 4}, risk_level="L1")
    if any(k in raw for k in ("调小音量", "声音小一点", "音量减", "小声一点")):
        return ControlAction("media", "调低系统音量", {"key": "vol_down", "repeat": 4}, risk_level="L1")
    if any(k in raw for k in ("静音", "闭麦", "关掉电脑声音")):
        return ControlAction("media", "切换系统静音", {"key": "vol_mute", "repeat": 1}, risk_level="L1")
    if any(k in raw for k in ("暂停音乐", "播放音乐", "暂停视频", "继续播放", "播放暂停")):
        return ControlAction("media", "播放 / 暂停媒体", {"key": "media_play_pause", "repeat": 1}, risk_level="L1")
    if any(k in raw for k in ("下一首", "切歌")):
        return ControlAction("media", "切换下一首", {"key": "media_next", "repeat": 1}, risk_level="L1")
    if "上一首" in raw:
        return ControlAction("media", "切换上一首", {"key": "media_prev", "repeat": 1}, risk_level="L1")

    # 2) 页面滚动 (L1)
    if any(k in raw for k in ("往下翻", "向下滚动", "往下滚", "下一页")):
        return ControlAction("scroll", "向下滚动页面", {"delta": -5}, risk_level="L1")
    if any(k in raw for k in ("往上翻", "向上滚动", "往上滚", "上一页")):
        return ControlAction("scroll", "向上滚动页面", {"delta": 5}, risk_level="L1")

    # 3) 打开常用应用或网址 (L1)
    m_open = re.search(r"(?:帮我|请)?打开\s*([^\s，,。！!？?]{1,24})", raw)
    if m_open:
        target = m_open.group(1).strip()
        tl = target.lower()
        for alias, (label, cmd) in SAFE_APP_ALIASES.items():
            if alias in tl:
                if cmd[0].startswith("__url__:"):
                    return ControlAction("open_url", f"打开网页 {label}", {"url": cmd[0][8:]}, risk_level="L1")
                return ControlAction("open_app", f"启动 {label}", {"cmd": cmd}, risk_level="L1")
        if "." in tl and not tl.endswith("."):
            url = tl if tl.startswith(("http://", "https://")) else f"https://{tl}"
            return ControlAction("open_url", f"打开网址 {url}", {"url": url}, risk_level="L1")

    # 4) 网页搜索 (L1)
    m_search = re.search(r"(?:帮我)?(?:搜索|搜一下|百度一下|查一下网页)\s*(.+)$", raw)
    if m_search:
        q = m_search.group(1).strip(" 。！!？?")
        if q:
            return ControlAction(
                "open_url",
                f"浏览器搜索「{q}」",
                {"url": f"https://www.bing.com/search?q={requests.utils.quote(q)}"},
                risk_level="L1",
            )

    # 5) UIA 点击目标控件 (L2 / L3)
    m_click = re.search(r"(?:帮我)?(?:点击|点一下|按下)\s*[「“\"']?([^」”\"'，,。！!？?]{1,20})[」”\"']?", raw)
    if m_click:
        target_name = m_click.group(1).strip()
        if target_name:
            act = ControlAction("click_uia", f"点击控件「{target_name}」", {"target_name": target_name})
            act.risk_level = classify_action_risk(act)
            return act

    # 6) 在当前焦点输入文字 (L2 / L3)
    m_type = re.search(r"(?:帮我)?(?:输入|打字|键入)[：:\s]*(.+)$", raw)
    if m_type:
        txt = m_type.group(1).strip()
        if txt:
            act = ControlAction("type_text", f"输入文字「{txt[:24]}」", {"text": txt})
            act.risk_level = classify_action_risk(act)
            return act

    # 7) 常用快捷键
    if any(k in raw for k in ("最小化所有窗口", "回到桌面", "显示桌面")):
        return ControlAction("hotkey", "显示桌面 (Win+D)", {"keys": ["win", "d"]}, risk_level="L1")
    if any(k in raw for k in ("关闭当前窗口", "关掉这个窗口")):
        return ControlAction("hotkey", "关闭当前窗口 (Alt+F4)", {"keys": ["alt", "f4"]}, risk_level="L3")

    return None


class DualTrackComputerController:
    """UIA / 视觉双轨高速控电脑控制器。"""

    def __init__(
        self,
        screen_guard: WhitelistScreenGuard,
        cache_path: str,
        get_cfg_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        confirm_fn: Optional[Callable[[ControlAction], bool]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ):
        self.guard = screen_guard
        self.cache_path = cache_path
        self.get_cfg = get_cfg_fn or (lambda: {})
        self.confirm_fn = confirm_fn  # (ControlAction) -> bool，在主线程弹出安全确认窗
        self.log = on_log or (lambda _m: None)
        self.enabled = False
        self.allow_l2_auto = False  # 默认 L2 也走确认，用户可手动放宽；L3 永远强制确认！
        self._skill_cache: Dict[str, Dict[str, Any]] = self._load_cache()

    def set_policy(self, enabled: bool, allow_l2_auto: bool = False):
        self.enabled = bool(enabled)
        self.allow_l2_auto = bool(allow_l2_auto)

    def _load_cache(self) -> Dict[str, Dict[str, Any]]:
        try:
            if os.path.isfile(self.cache_path):
                with open(self.cache_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        return data
        except Exception:
            pass
        return {}

    def _save_cache(self):
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.cache_path)), exist_ok=True)
            with open(self.cache_path, "w", encoding="utf-8") as f:
                json.dump(self._skill_cache, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def cache_count(self) -> int:
        return len(self._skill_cache)

    def clear_cache(self):
        self._skill_cache.clear()
        self._save_cache()

    # ---------------- Track 1: UIA 毫秒级控件枚举与定位 ----------------
    def inspect_uia_controls(self, hwnd: Optional[int] = None, max_items: int = 45) -> List[UIAControlNode]:
        if not HAS_UIA:
            return []
        if not hwnd:
            fg = self.guard.get_foreground_window()
            if not fg:
                return []
            hwnd = fg.hwnd
        interactive_types = {
            "ButtonControl", "EditControl", "MenuItemControl", "TabItemControl",
            "HyperlinkControl", "CheckBoxControl", "RadioButtonControl",
            "ComboBoxControl", "ListItemControl",
        }
        nodes: List[UIAControlNode] = []
        try:
            with auto.UIAutomationInitializerInThread():
                root = auto.ControlFromHandle(hwnd)
                if not root:
                    return []
                q = [(root, 0)]
                visited = 0
                while q and len(nodes) < max_items and visited < 220:
                    ctrl, depth = q.pop(0)
                    visited += 1
                    try:
                        ctype = ctrl.ControlTypeName or ""
                        name = (ctrl.Name or "").strip()
                        rect = ctrl.BoundingRectangle
                        if (
                            ctype in interactive_types
                            and name
                            and rect
                            and (rect.right - rect.left) >= 6
                            and (rect.bottom - rect.top) >= 6
                        ):
                            nodes.append(UIAControlNode(
                                idx=len(nodes) + 1,
                                name=name,
                                control_type=ctype.replace("Control", ""),
                                rect=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
                            ))
                        if depth < 6:
                            for ch in ctrl.GetChildren():
                                q.append((ch, depth + 1))
                                if len(q) > 360:
                                    break
                    except Exception:
                        continue
        except Exception:
            pass
        return nodes

    # ---------------- Track 2: 视觉 VLM 坐标兜底定位 ----------------
    def _locate_via_vlm(self, target_name: str, win: WindowInfo, jpeg_bytes: bytes) -> Optional[Tuple[int, int]]:
        cfg = self.get_cfg()
        base_url = (cfg.get("ai_base_url") or "").strip().rstrip("/")
        model = (cfg.get("ai_model") or "").strip()
        api_key = (cfg.get("ai_api_key") or "").strip() or "ollama"
        if not base_url or not model or not jpeg_bytes:
            return None

        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        prompt = (
            f"请在这张软件窗口截图中找到按钮或界面元素「{target_name}」的中心位置。"
            "只输出 JSON，不要任何解释。坐标使用 0 到 1000 的归一化比例："
            '{"found": true, "x": 500, "y": 500}；找不到则输出 {"found": false}。'
        )
        body = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                }
            ],
            "max_tokens": 64,
            "temperature": 0.0,
        }
        try:
            resp = requests.post(
                f"{base_url}/chat/completions",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                json=body,
                timeout=20,
            )
            if resp.status_code != 200:
                return None
            txt = resp.json()["choices"][0]["message"]["content"]
            m = re.search(r"\{.*\}", txt, flags=re.S)
            if not m:
                return None
            obj = json.loads(m.group(0))
            if not obj.get("found"):
                return None
            nx = max(0.0, min(1000.0, float(obj["x"]))) / 1000.0
            ny = max(0.0, min(1000.0, float(obj["y"]))) / 1000.0
            l, t, r, b = win.rect
            return (int(l + (r - l) * nx), int(t + (b - t) * ny))
        except Exception as e:
            self.log(f"[控电脑][VLM兜底] 视觉定位失败: {e}")
            return None

    # ---------------- 统一执行入口（含安全分级审核 + 技能缓存） ----------------
    def execute_action(self, action: ControlAction, allow_override_enable: bool = False) -> ControlResult:
        t0 = time.time()
        if not self.enabled and not allow_override_enable:
            return ControlResult(
                ok=False,
                message="电脑操作总开关未开启，请在「读屏与控电脑」页勾选启用。",
                risk_level=action.risk_level,
            )

        action.risk_level = classify_action_risk(action)

        # 三级安全确认审核
        need_popup = (action.risk_level == "L3") or (action.risk_level == "L2" and not self.allow_l2_auto)
        if need_popup:
            if self.confirm_fn is None:
                return ControlResult(
                    ok=False,
                    message=f"安全拦截：[{action.risk_level}] 操作「{action.summary}」需要电脑端弹窗确认",
                    risk_level=action.risk_level,
                    needs_confirm=True,
                    denied=True,
                )
            approved = False
            try:
                approved = bool(self.confirm_fn(action))
            except Exception as e:
                self.log(f"[控电脑] 安全确认弹窗异常: {e}")
                approved = False
            if not approved:
                self.log(f"[控电脑] 🛑 用户拒绝了 [{action.risk_level}] 操作: {action.summary}")
                return ControlResult(
                    ok=False,
                    message=f"已取消高/中风险操作：{action.summary}",
                    risk_level=action.risk_level,
                    denied=True,
                    elapsed_ms=int((time.time() - t0) * 1000),
                )

        # 执行具体动作
        try:
            if action.kind == "open_app":
                cmd = action.params.get("cmd") or []
                subprocess.Popen(cmd, shell=False)
                dt = int((time.time() - t0) * 1000)
                self.log(f"[控电脑][原生 {dt}ms] ✅ {action.summary}")
                return ControlResult(True, f"已为你{action.summary}", track="UIA/原生", risk_level=action.risk_level, elapsed_ms=dt)

            if action.kind == "open_url":
                url = str(action.params.get("url") or "")
                webbrowser.open(url)
                dt = int((time.time() - t0) * 1000)
                self.log(f"[控电脑][原生 {dt}ms] ✅ {action.summary}")
                return ControlResult(True, f"已为你{action.summary}", track="UIA/原生", risk_level=action.risk_level, elapsed_ms=dt)

            if action.kind == "media":
                key = str(action.params.get("key") or "")
                rep = max(1, min(10, int(action.params.get("repeat", 1))))
                for _ in range(rep):
                    _press_hotkey([key])
                dt = int((time.time() - t0) * 1000)
                self.log(f"[控电脑][原生 {dt}ms] ✅ {action.summary}")
                return ControlResult(True, f"已{action.summary}", track="UIA/原生", risk_level=action.risk_level, elapsed_ms=dt)

            if action.kind == "scroll":
                _scroll_screen(int(action.params.get("delta", -4)))
                dt = int((time.time() - t0) * 1000)
                return ControlResult(True, f"已{action.summary}", track="UIA/原生", risk_level=action.risk_level, elapsed_ms=dt)

            if action.kind == "hotkey":
                keys = list(action.params.get("keys") or [])
                _press_hotkey(keys)
                dt = int((time.time() - t0) * 1000)
                self.log(f"[控电脑][原生 {dt}ms] ✅ {action.summary}")
                return ControlResult(True, f"已执行{action.summary}", track="UIA/原生", risk_level=action.risk_level, elapsed_ms=dt)

            if action.kind == "type_text":
                txt = str(action.params.get("text") or "")
                _type_unicode_text(txt)
                dt = int((time.time() - t0) * 1000)
                self.log(f"[控电脑][原生 {dt}ms] ✅ {action.summary}")
                return ControlResult(True, "已帮你输入完成", track="UIA/原生", risk_level=action.risk_level, elapsed_ms=dt)

            if action.kind == "click_xy":
                x, y = int(action.params["x"]), int(action.params["y"])
                _click_screen_xy(x, y, double=bool(action.params.get("double")), right=bool(action.params.get("right")))
                dt = int((time.time() - t0) * 1000)
                return ControlResult(True, f"已点击坐标 ({x}, {y})", track=action.track, risk_level=action.risk_level, elapsed_ms=dt)

            if action.kind == "click_uia":
                target_name = str(action.params.get("target_name") or "").strip()
                fg = self.guard.get_foreground_window()
                if not fg:
                    return ControlResult(False, "未检测到前台窗口", risk_level=action.risk_level)
                if not fg.allowed:
                    return ControlResult(False, f"隐私保护拦截：{fg.deny_reason}（请先将该软件加入读屏白名单）", risk_level=action.risk_level)

                cache_key = f"{fg.process_name}::{target_name.lower()}"
                # Track 1: 毫秒级 UIA 控件树检索
                controls = self.inspect_uia_controls(hwnd=fg.hwnd)
                hit: Optional[UIAControlNode] = None
                for c in controls:
                    if target_name.lower() == c.name.lower():
                        hit = c
                        break
                if hit is None:
                    for c in controls:
                        if target_name.lower() in c.name.lower():
                            hit = c
                            break

                if hit is not None:
                    cx, cy = hit.center
                    _click_screen_xy(cx, cy)
                    l, t, r, b = fg.rect
                    self._skill_cache[cache_key] = {
                        "process": fg.process_name,
                        "target": target_name,
                        "control_name": hit.name,
                        "rel_x": round((cx - l) / max(1, r - l), 4),
                        "rel_y": round((cy - t) / max(1, b - t), 4),
                        "updated_at": time.time(),
                    }
                    self._save_cache()
                    dt = int((time.time() - t0) * 1000)
                    self.log(f"[控电脑][Track1 UIA {dt}ms] ✅ 命中控件「{hit.name}」({hit.control_type}) @ ({cx},{cy})")
                    return ControlResult(True, f"已快速点击「{hit.name}」", track="UIA高速通道", risk_level=action.risk_level, elapsed_ms=dt)

                # Skill Cache 相对坐标快速复用
                cached = self._skill_cache.get(cache_key)
                if cached:
                    l, t, r, b = fg.rect
                    cx = int(l + (r - l) * float(cached["rel_x"]))
                    cy = int(t + (b - t) * float(cached["rel_y"]))
                    _click_screen_xy(cx, cy)
                    dt = int((time.time() - t0) * 1000)
                    self.log(f"[控电脑][技能缓存 {dt}ms] ✅ 命中历史技能「{target_name}」 @ ({cx},{cy})")
                    return ControlResult(True, f"已通过技能缓存点击「{target_name}」", track="技能缓存", risk_level=action.risk_level, elapsed_ms=dt)

                # Track 2: 视觉 VLM 兜底定位
                snap = self.guard.read_authorized_window(include_screenshot=True, force_allow_preview=True)
                if snap.ok and snap.jpeg_bytes:
                    pt = self._locate_via_vlm(target_name, fg, snap.jpeg_bytes)
                    if pt:
                        cx, cy = pt
                        _click_screen_xy(cx, cy)
                        l, t, r, b = fg.rect
                        self._skill_cache[cache_key] = {
                            "process": fg.process_name,
                            "target": target_name,
                            "control_name": target_name,
                            "rel_x": round((cx - l) / max(1, r - l), 4),
                            "rel_y": round((cy - t) / max(1, b - t), 4),
                            "updated_at": time.time(),
                        }
                        self._save_cache()
                        dt = int((time.time() - t0) * 1000)
                        self.log(f"[控电脑][Track2 视觉VLM {dt}ms] ✅ 视觉定位并点击「{target_name}」 @ ({cx},{cy})")
                        return ControlResult(True, f"已通过视觉识别点击「{target_name}」", track="视觉VLM兜底", risk_level=action.risk_level, elapsed_ms=dt)

                dt = int((time.time() - t0) * 1000)
                return ControlResult(False, f"在当前窗口未找到「{target_name}」控件", track="UIA+视觉", risk_level=action.risk_level, elapsed_ms=dt)

            return ControlResult(False, f"不支持的动作类型: {action.kind}", risk_level=action.risk_level)
        except Exception as e:
            return ControlResult(False, f"执行失败: {e}", risk_level=action.risk_level, elapsed_ms=int((time.time() - t0) * 1000))
