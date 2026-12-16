# -*- coding: utf-8 -*-
"""
Lumo (哦莫) v2.0 公共大脑 — 白名单授权读屏引擎 (Authorized Whitelist Screen Guard)

隐私红线设计：
  1. 默认显式白名单机制：仅允许读取用户勾选/添加的进程（如 微信/QQ/飞书/浏览器/VSCode/记事本）
  2. 硬编码永久敏感黑名单：任何包含密码管理器、网银、支付、无痕/InPrivate 标题的窗口一律硬拦截，绝不截屏或读字
  3. 文本自动脱敏：自动屏蔽疑似 API Key / 身份证号 / 银行卡号，防止隐私泄露给云端大模型
  4. 双模式取证：优先走 Windows UIA 毫秒级提取可见文字（极省 Token、CPU 即可跑）；按需支持授权窗口低分辨率 JPEG 截图
  5. 完整审计记录：每次读屏都记录时间、进程、窗口标题与方式，用户随时可查
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import io
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

try:
    import psutil
    HAS_PSUTIL = True
except Exception:
    HAS_PSUTIL = False

try:
    from PIL import Image, ImageGrab
    HAS_PIL = True
except Exception:
    HAS_PIL = False

try:
    import uiautomation as auto
    HAS_UIA = True
except Exception:
    HAS_UIA = False


DEFAULT_SCREEN_WHITELIST = [
    "msedge.exe",
    "chrome.exe",
    "firefox.exe",
    "code.exe",
    "notepad.exe",
    "weixin.exe",
    "wechat.exe",
    "qq.exe",
    "feishu.exe",
    "lark.exe",
    "dingtalk.exe",
    "winword.exe",
    "wps.exe",
    "wpsoffice.exe",
    "ksolaunch.exe",
    "et.exe",
    "wpp.exe",
    "cloudmusic.exe",
    "explorer.exe",
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "applicationframehost.exe",
]

# 硬编码永久禁止读屏的敏感进程与标题关键词（即使白名单也不放行）
PERMANENT_DENY_PROCESSES = {
    "keepass.exe",
    "keepassxc.exe",
    "1password.exe",
    "bitwarden.exe",
    "enpass.exe",
    "lastpass.exe",
    "credentialuibroker.exe",
    "mstsc.exe",
}

PERMANENT_DENY_TITLE_KEYWORDS = (
    "inprivate",
    "incognito",
    "无痕",
    "隐私浏览",
    "密码管理",
    "收银台",
    "支付密码",
    "网银",
    "支付宝收银",
    "微信支付",
    "1password",
    "bitwarden",
    "keepass",
)


user32 = ctypes.windll.user32


@dataclass
class WindowInfo:
    hwnd: int
    title: str
    process_name: str
    pid: int
    rect: Tuple[int, int, int, int]  # (left, top, right, bottom)
    is_foreground: bool = False
    allowed: bool = False
    deny_reason: str = ""


@dataclass
class ScreenReadResult:
    ok: bool
    mode: str  # "uia_text" | "screenshot" | "blocked" | "disabled"
    window: Optional[WindowInfo] = None
    text_summary: str = ""
    jpeg_bytes: bytes = b""
    error: str = ""
    elapsed_ms: int = 0


def redact_sensitive_text(text: str) -> str:
    """脱敏 API Key、长串令牌、身份证号与银行卡号。"""
    if not text:
        return ""
    s = re.sub(r"\b(sk-[A-Za-z0-9_\-]{12,})\b", "[REDACTED_API_KEY]", text)
    s = re.sub(r"\b([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b", "[REDACTED_TOKEN]", s)
    s = re.sub(r"\b\d{17}[\dXx]\b", "[REDACTED_ID]", s)
    s = re.sub(r"\b\d{16,19}\b", "[REDACTED_CARD]", s)
    return s


def _get_process_name(pid: int) -> str:
    if pid <= 0:
        return ""
    if HAS_PSUTIL:
        try:
            return (psutil.Process(pid).name() or "").lower()
        except Exception:
            return ""
    return ""


def _get_window_rect(hwnd: int) -> Tuple[int, int, int, int]:
    rect = wintypes.RECT()
    if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    return (0, 0, 0, 0)


def _get_window_title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value.strip()


def _check_policy(proc: str, title: str, whitelist_lower: set, allow_all: bool = False) -> Tuple[bool, str]:
    p = (proc or "").strip().lower()
    tl = (title or "").strip().lower()
    if p in PERMANENT_DENY_PROCESSES:
        return False, f"永久敏感进程拦截({p})"
    for kw in PERMANENT_DENY_TITLE_KEYWORDS:
        if kw in tl:
            return False, f"永久敏感标题拦截({kw})"
    if allow_all:
        return True, ""
    if not whitelist_lower:
        return False, "白名单为空"
    if p and p in whitelist_lower:
        return True, ""
    return False, f"进程 {p or 'unknown'} 不在授权白名单中"


class WhitelistScreenGuard:
    """白名单授权读屏守卫（支持白名单保守模式 / 完全放行模式，永久敏感黑名单始终生效）。"""

    def __init__(
        self,
        whitelist: Optional[List[str]] = None,
        enabled: bool = False,
        allow_all: bool = False,
        on_log: Optional[Callable[[str], None]] = None,
    ):
        self.enabled = bool(enabled)
        self.allow_all = bool(allow_all)
        self.whitelist: List[str] = [w.strip().lower() for w in (whitelist or DEFAULT_SCREEN_WHITELIST) if w.strip()]
        self.log = on_log or (lambda _m: None)
        self.audit_log: List[Dict[str, str]] = []

    def set_policy(self, enabled: bool, whitelist: List[str], allow_all: Optional[bool] = None):
        self.enabled = bool(enabled)
        if allow_all is not None:
            self.allow_all = bool(allow_all)
        self.whitelist = sorted({w.strip().lower() for w in whitelist if w.strip()})

    def _record_audit(self, proc: str, title: str, mode: str, status: str):
        self.audit_log.append({
            "time": time.strftime("%H:%M:%S"),
            "process": proc or "-",
            "title": (title or "-")[:48],
            "mode": mode,
            "status": status,
        })
        if len(self.audit_log) > 80:
            self.audit_log = self.audit_log[-80:]

    def list_visible_windows(self, limit: int = 30) -> List[WindowInfo]:
        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        wl = set(self.whitelist)
        found: List[WindowInfo] = []

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def _enum_cb(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            if user32.IsIconic(hwnd):
                return True
            title = _get_window_title(hwnd)
            if not title:
                return True
            rect = _get_window_rect(hwnd)
            if (rect[2] - rect[0]) < 80 or (rect[3] - rect[1]) < 60:
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            proc = _get_process_name(int(pid.value))
            allowed, reason = _check_policy(proc, title, wl, allow_all=self.allow_all)
            found.append(WindowInfo(
                hwnd=int(hwnd),
                title=title,
                process_name=proc,
                pid=int(pid.value),
                rect=rect,
                is_foreground=(int(hwnd) == fg_hwnd),
                allowed=allowed,
                deny_reason=reason,
            ))
            return len(found) < limit

        user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
        found.sort(key=lambda w: (0 if w.is_foreground else 1, 0 if w.allowed else 1))
        return found

    def get_foreground_window(self) -> Optional[WindowInfo]:
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return None
        title = _get_window_title(hwnd)
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc = _get_process_name(int(pid.value))
        rect = _get_window_rect(hwnd)
        allowed, reason = _check_policy(proc, title, set(self.whitelist), allow_all=self.allow_all)
        return WindowInfo(
            hwnd=hwnd, title=title, process_name=proc, pid=int(pid.value),
            rect=rect, is_foreground=True, allowed=allowed, deny_reason=reason,
        )

    def _extract_uia_text(self, hwnd: int, max_nodes: int = 90, max_chars: int = 1600) -> str:
        if not HAS_UIA:
            return ""
        texts: List[str] = []
        seen = set()
        try:
            with auto.UIAutomationInitializerInThread():
                root = auto.ControlFromHandle(hwnd)
                if not root:
                    return ""
                queue_nodes = [(root, 0)]
                visited = 0
                while queue_nodes and visited < max_nodes:
                    ctrl, depth = queue_nodes.pop(0)
                    visited += 1
                    try:
                        name = (ctrl.Name or "").strip()
                        if name and len(name) >= 2 and name not in seen:
                            seen.add(name)
                            texts.append(name)
                        if depth < 5:
                            for ch in ctrl.GetChildren():
                                queue_nodes.append((ch, depth + 1))
                                if len(queue_nodes) > max_nodes * 2:
                                    break
                    except Exception:
                        continue
        except Exception:
            pass
        joined = " | ".join(texts)
        joined = redact_sensitive_text(joined)
        if len(joined) > max_chars:
            joined = joined[:max_chars] + "…"
        return joined

    def _capture_window_jpeg(self, rect: Tuple[int, int, int, int], max_width: int = 1024, quality: int = 72) -> bytes:
        img = self.capture_window_pil(rect, max_width=max_width)
        if img is None:
            return b""
        try:
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=quality)
            return buf.getvalue()
        except Exception:
            return b""

    def capture_window_pil(self, rect: Tuple[int, int, int, int], max_width: int = 1280):
        if not HAS_PIL:
            return None
        l, t, r, b = rect
        if r - l < 20 or b - t < 20:
            return None
        try:
            img = ImageGrab.grab(bbox=(l, t, r, b), all_screens=True)
            if img.width > max_width:
                nh = max(1, int(img.height * (max_width / float(img.width))))
                resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR", 2)
                img = img.resize((max_width, nh), resample)
            return img.convert("RGB")
        except Exception:
            return None

    def capture_window_direct_pil(self, hwnd: int, rect: Tuple[int, int, int, int], max_width: int = 1920):
        """使用 Win32 PrintWindow(PW_RENDERFULLCONTENT) 直接抓取目标窗口自身画面，
        即使 Lumo 控制窗口当前挡在 WPS/微信 前面也能准确读到目标窗口正文；失败时自动回退桌面区域截图。"""
        if not HAS_PIL or not hwnd:
            return self.capture_window_pil(rect, max_width=max_width)
        l, t, r, b = rect
        w, h = r - l, b - t
        if w < 40 or h < 40:
            return None
        try:
            gdi32 = ctypes.windll.gdi32
            class _BITMAPINFOHEADER(ctypes.Structure):
                _fields_ = [
                    ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                    ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
                ]
            hwnd_dc = user32.GetWindowDC(hwnd)
            if not hwnd_dc:
                return self.capture_window_pil(rect, max_width=max_width)
            mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
            bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
            old_bmp = gdi32.SelectObject(mem_dc, bmp)
            ok = user32.PrintWindow(hwnd, mem_dc, 2)  # PW_RENDERFULLCONTENT = 2
            if not ok:
                ok = user32.PrintWindow(hwnd, mem_dc, 0)
            img = None
            if ok:
                bmi = _BITMAPINFOHEADER()
                bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
                bmi.biWidth = w
                bmi.biHeight = -h  # top-down DIB
                bmi.biPlanes = 1
                bmi.biBitCount = 32
                bmi.biCompression = 0  # BI_RGB
                buf = ctypes.create_string_buffer(w * h * 4)
                got = gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
                if got:
                    img = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()
            gdi32.SelectObject(mem_dc, old_bmp)
            gdi32.DeleteObject(bmp)
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(hwnd, hwnd_dc)
            if img is not None:
                # 检查是否为纯黑/全空白失败帧
                extrema = img.convert("L").getextrema()
                if extrema and (extrema[1] - extrema[0]) >= 12:
                    if img.width > max_width:
                        nh = max(1, int(img.height * (max_width / float(img.width))))
                        resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR", 2)
                        img = img.resize((max_width, nh), resample)
                    return img
        except Exception:
            pass
        return self.capture_window_pil(rect, max_width=max_width)

    def read_authorized_window(
        self,
        target_hint: str = "",
        include_screenshot: bool = False,
        force_allow_preview: bool = False,
    ) -> ScreenReadResult:
        """读取当前前台窗口或匹配 target_hint 的白名单授权窗口。"""
        t0 = time.time()
        if not self.enabled and not force_allow_preview:
            return ScreenReadResult(
                ok=False, mode="disabled",
                error="白名单读屏尚未开启，请在「读屏与控电脑」页勾选启用授权读屏。",
            )

        target: Optional[WindowInfo] = None
        hint_l = (target_hint or "").strip().lower()
        windows = self.list_visible_windows(limit=40)

        if hint_l:
            for w in windows:
                if hint_l in w.title.lower() or hint_l in w.process_name.lower():
                    target = w
                    break
        if target is None:
            target = self.get_foreground_window()

        if target is None:
            return ScreenReadResult(ok=False, mode="blocked", error="未找到可读取的可见窗口")

        if not target.allowed:
            self._record_audit(target.process_name, target.title, "blocked", target.deny_reason)
            self.log(f"[读屏守卫] 🛡 已拦截未授权窗口 [{target.process_name}] {target.title}: {target.deny_reason}")
            return ScreenReadResult(
                ok=False, mode="blocked", window=target,
                error=f"隐私保护拦截：{target.deny_reason}",
                elapsed_ms=int((time.time() - t0) * 1000),
            )

        uia_text = self._extract_uia_text(target.hwnd)
        jpg = self._capture_window_jpeg(target.rect) if include_screenshot else b""
        mode = "screenshot+uia" if jpg else "uia_text"
        summary = (
            f"当前授权窗口：{target.title}（进程：{target.process_name}）\n"
            f"界面可见文本摘要：{uia_text or '（该窗口为自绘界面，可开启截图模式辅助识别）'}"
        )
        elapsed = int((time.time() - t0) * 1000)
        self._record_audit(target.process_name, target.title, mode, f"已放行 ({elapsed}ms)")
        self.log(f"[读屏守卫] ✅ 授权读取 [{target.process_name}] {target.title[:36]} ({mode}, {elapsed}ms)")
        return ScreenReadResult(
            ok=True, mode=mode, window=target,
            text_summary=summary, jpeg_bytes=jpg, elapsed_ms=elapsed,
        )
