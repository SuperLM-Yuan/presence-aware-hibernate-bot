# -*- coding: utf-8 -*-
"""
Lumo v2.1 Harness Engineering 核心模块（吸收 freefall 开源架构精华）
包含四大独立、可单测组件：
  1. FastUIAScanner     —— Windows 原生 IUIAutomation CacheRequest 毫秒级控件树扫描（自带密码框硬隔离与超时保护）
  2. AppNotesStore      —— 按软件进程隔离的专属操作小抄（仅当前台匹配时注入 Prompt，越用越准）
  3. EscKillSwitch      —— 零依赖全局双击 Esc（450ms 内）安全急停器 + 修饰键强制释放
  4. LineDSLParser      —— 流式单行命令 DSL 解析器（边生成边执行，同时向下兼容 JSON 回退）
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shlex
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import uiautomation as _uia_auto
    HAS_FAST_UIA = True
except Exception:
    _uia_auto = None
    HAS_FAST_UIA = False


# =====================================================================
# 1. Windows 原生 IUIAutomation CacheRequest 毫秒级控件扫描器
# =====================================================================

_UIA_PROP_BOUNDING_RECT = 30001
_UIA_PROP_CONTROL_TYPE = 30003
_UIA_PROP_NAME = 30005
_UIA_PROP_IS_ENABLED = 30010
_UIA_PROP_AUTOMATION_ID = 30011
_UIA_PROP_HELP_TEXT = 30013
_UIA_PROP_IS_PASSWORD = 30019
_UIA_PROP_IS_OFFSCREEN = 30022

_UIA_INTERACTIVE_TYPES: Dict[int, str] = {
    50000: "button",      # UIA_ButtonControlTypeId
    50002: "checkbox",    # UIA_CheckBoxControlTypeId
    50003: "combobox",    # UIA_ComboBoxControlTypeId
    50004: "field",       # UIA_EditControlTypeId
    50005: "link",        # UIA_HyperlinkControlTypeId
    50007: "row",         # UIA_ListItemControlTypeId
    50011: "menuitem",    # UIA_MenuItemControlTypeId
    50013: "radio",       # UIA_RadioButtonControlTypeId
    50015: "slider",      # UIA_SliderControlTypeId
    50019: "tab",         # UIA_TabItemControlTypeId
    50024: "row",         # UIA_TreeItemControlTypeId
    50029: "cell",        # UIA_DataItemControlTypeId
    50031: "button",      # UIA_SplitButtonControlTypeId
}

_PWD_HINT_RE = re.compile(r"(password|passwd|passcode|pin\s*code|密码|口令|密保)", re.I)


@dataclass
class FastUIANode:
    """单条归一化 UIA 控件节点。"""
    name: str
    role: str
    rect: Tuple[int, int, int, int]  # (left, top, right, bottom)
    enabled: bool = True
    automation_id: str = ""
    help_text: str = ""

    @property
    def center(self) -> Tuple[int, int]:
        l, t, r, b = self.rect
        return ((l + r) // 2, (t + b) // 2)


def _clean_uia_label(text: str, max_len: int = 56) -> str:
    if not text:
        return ""
    # 剥离不可见格式字符（如零宽空格、方向控制符），防提示注入与空白错位
    cleaned = "".join(ch if ch.isprintable() else " " for ch in str(text))
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_len]


def _scan_uia_sync(
    hwnd: int,
    win_rect: Tuple[int, int, int, int],
    max_items: int = 100,
) -> List[FastUIANode]:
    if not HAS_FAST_UIA or not hwnd:
        return []
    wl, wt, wr, wb = win_rect
    ww = max(1, wr - wl)
    wh = max(1, wb - wt)
    nodes: List[FastUIANode] = []
    seen_pts: List[Tuple[int, int]] = []

    with _uia_auto.UIAutomationInitializerInThread():
        uia = _uia_auto.uiautomation._AutomationClient.instance().IUIAutomation
        root = uia.ElementFromHandle(int(hwnd))
        if not root:
            return []

        cr = uia.CreateCacheRequest()
        for pid in (
            _UIA_PROP_BOUNDING_RECT,
            _UIA_PROP_CONTROL_TYPE,
            _UIA_PROP_NAME,
            _UIA_PROP_IS_ENABLED,
            _UIA_PROP_AUTOMATION_ID,
            _UIA_PROP_HELP_TEXT,
            _UIA_PROP_IS_PASSWORD,
            _UIA_PROP_IS_OFFSCREEN,
        ):
            cr.AddProperty(pid)

        c_onscreen = uia.CreatePropertyCondition(_UIA_PROP_IS_OFFSCREEN, False)
        c_not_pwd = uia.CreatePropertyCondition(_UIA_PROP_IS_PASSWORD, False)
        type_conds = [uia.CreatePropertyCondition(_UIA_PROP_CONTROL_TYPE, ct) for ct in _UIA_INTERACTIVE_TYPES]
        cond_types = type_conds[0]
        for tc in type_conds[1:]:
            cond_types = uia.CreateOrCondition(cond_types, tc)
        cond = uia.CreateAndCondition(uia.CreateAndCondition(c_onscreen, c_not_pwd), cond_types)

        # TreeScope_Descendants = 4
        arr = root.FindAllBuildCache(4, cond, cr)
        if not arr:
            return []
        total = min(int(arr.Length), 650)
        for i in range(total):
            if len(nodes) >= max_items:
                break
            try:
                el = arr.GetElement(i)
                if el.CachedIsPassword:
                    continue
                if el.CachedIsOffscreen:
                    continue
                ctype = int(el.CachedControlType)
                role = _UIA_INTERACTIVE_TYPES.get(ctype)
                if not role:
                    continue
                r = el.CachedBoundingRectangle
                x1, y1, x2, y2 = int(r.left), int(r.top), int(r.right), int(r.bottom)
                ew, eh = x2 - x1, y2 - y1
                if ew < 6 or eh < 6 or ew > ww + 40 or eh > wh + 40:
                    continue
                cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
                # 只保留中心点严格位于当前截取区域内的元素（所见即所得）
                if not (wl <= cx <= wr and wt <= cy <= wb):
                    continue

                raw_name = _clean_uia_label(el.CachedName or "")
                help_txt = _clean_uia_label(el.CachedHelpText or "", max_len=40)
                aid = _clean_uia_label(el.CachedAutomationId or "", max_len=36)
                label = raw_name or help_txt
                if not label:
                    # 裸输入框保留占位，便于“点搜索框/输入框”
                    if role == "field":
                        label = aid or "输入框"
                    else:
                        continue

                # 密码类编辑框双保险剔除（即使控件未正确声明 IsPassword）
                if role == "field" and _PWD_HINT_RE.search(f"{label} {aid}"):
                    continue

                # 空间去重（避免父子套娃控件在同一坐标反复占位）
                if any(abs(cx - px) < 12 and abs(cy - py) < 10 for px, py in seen_pts):
                    continue
                seen_pts.append((cx, cy))

                enabled = True
                try:
                    enabled = bool(el.CachedIsEnabled)
                except Exception:
                    enabled = True

                nodes.append(
                    FastUIANode(
                        name=label,
                        role=role,
                        rect=(x1, y1, x2, y2),
                        enabled=enabled,
                        automation_id=aid,
                        help_text=help_txt,
                    )
                )
            except Exception:
                continue
    return nodes


class FastUIAScanner:
    """带超时保护的 Windows 原生 UIA 控件树高速扫描器（单次通常 20~100ms）。"""

    @staticmethod
    def scan(
        hwnd: int,
        win_rect: Tuple[int, int, int, int],
        max_items: int = 90,
        timeout_s: float = 0.50,
    ) -> Tuple[List[FastUIANode], int]:
        """返回 (nodes, elapsed_ms)。若 COM 慢于 timeout_s，立刻放弃返回空列表供 OCR 兜底。"""
        if not HAS_FAST_UIA or not hwnd:
            return [], 0
        t0 = time.perf_counter()
        result: List[FastUIANode] = []
        done = threading.Event()

        def _worker():
            nonlocal result
            try:
                result = _scan_uia_sync(hwnd, win_rect, max_items=max_items)
            except Exception:
                result = []
            finally:
                done.set()

        th = threading.Thread(target=_worker, daemon=True, name="Lumo-FastUIA")
        th.start()
        if not done.wait(timeout=max(0.15, float(timeout_s))):
            return [], int((time.perf_counter() - t0) * 1000)
        return result, int((time.perf_counter() - t0) * 1000)


# =====================================================================
# 2. 应用专属操作小抄（AppNotes —— 借鉴 freefall/app_notes.py）
# =====================================================================

DEFAULT_APP_NOTES: Dict[str, List[str]] = {
    "wps": [
        "在文档编辑页想回到首页时，点击最左上角的「WPS Office」标签页。",
        "在首页/云文档列表打开文件时用 double #N 双击目标文件行；WPS 打开 .doc/.docx 即代表 Word 文档已完成。",
        "在「新建文档 - WPS Office」模板选择页时，必须点击「+ 空白文档」卡片，点完立刻停止等待标题变为「文字文稿…」真正进入白纸编辑区后再写正文，严禁在模板页直接 type 或 done！",
    ],
    "weixin": [
        "点击左侧会话列表切换联系人或群聊；切完后再在右侧输入框输入文字。",
        "严禁未经用户明确要求就按下 Enter 发送消息给陌生人或群聊。",
    ],
    "qq": [
        "如果出现 QQ 登录界面且用户说了“不用登录”，停在登录界面即可直接 done，不要点击登录按钮。",
    ],
    "cloudmusic": [
        "播放音乐时可点击底部播放按钮或按 ctrl+alt+p，搜索歌曲先点顶部搜索框再输入歌名按 enter。",
    ],
    "code": [
        "切换文件用 press ctrl+p，命令面板用 press ctrl+shift+p，关闭当前标签页用 press ctrl+w。",
    ],
    "msedge": [
        "聚焦地址栏用 press ctrl+l，新建标签页用 press ctrl+t，页面内查找用 press ctrl+f。",
    ],
    "chrome": [
        "聚焦地址栏用 press ctrl+l，新建标签页用 press ctrl+t，页面内查找用 press ctrl+f。",
    ],
}


def _norm_app_key(proc_name: str) -> str:
    key = (proc_name or "").strip().lower()
    for suf in (".exe", ".app"):
        if key.endswith(suf):
            key = key[: -len(suf)]
    # 别名归一
    alias = {
        "wpsoffice": "wps",
        "et": "wps",
        "wpp": "wps",
        "wechat": "weixin",
    }
    return alias.get(key, key)


class AppNotesStore:
    """按软件进程隔离的轻量小抄存储，仅在前台匹配时注入 Prompt，避免污染其他应用。"""

    MAX_LINES_PER_APP = 6
    MAX_CHARS_PER_LINE = 180

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._custom: Dict[str, List[str]] = {}
        self._load()

    def _load(self):
        with self._lock:
            if not self.path or not os.path.isfile(self.path):
                self._custom = {}
                return
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                apps = data.get("apps") if isinstance(data, dict) else {}
                out: Dict[str, List[str]] = {}
                if isinstance(apps, dict):
                    for k, v in apps.items():
                        nk = _norm_app_key(str(k))
                        if nk and isinstance(v, list):
                            lines = [
                                str(x).strip()[: self.MAX_CHARS_PER_LINE]
                                for x in v
                                if str(x).strip()
                            ][: self.MAX_LINES_PER_APP]
                            if lines:
                                out[nk] = lines
                self._custom = out
            except Exception:
                self._custom = {}

    def _save(self):
        if not self.path:
            return
        try:
            parent = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(parent, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".app_notes_", suffix=".tmp", dir=parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"version": 1, "apps": self._custom}, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.path)
            except Exception:
                try:
                    os.unlink(tmp)
                except Exception:
                    pass
        except Exception:
            pass

    def for_process(self, proc_name: str) -> List[str]:
        """返回该软件专属小抄（用户自定义优先 + 内置默认去重合并，最多 6 条）。"""
        key = _norm_app_key(proc_name)
        if not key:
            return []
        with self._lock:
            merged: List[str] = []
            for src in (self._custom.get(key, []), DEFAULT_APP_NOTES.get(key, [])):
                for line in src:
                    if line and line not in merged:
                        merged.append(line)
            return merged[: self.MAX_LINES_PER_APP]

    def set_notes(self, proc_name: str, lines: List[str]):
        key = _norm_app_key(proc_name)
        if not key:
            return
        cleaned = [str(x).strip()[: self.MAX_CHARS_PER_LINE] for x in lines if str(x).strip()][: self.MAX_LINES_PER_APP]
        with self._lock:
            if cleaned:
                self._custom[key] = cleaned
            else:
                self._custom.pop(key, None)
            self._save()

    def all_notes(self) -> Dict[str, List[str]]:
        with self._lock:
            merged = {k: list(v) for k, v in DEFAULT_APP_NOTES.items()}
            for k, v in self._custom.items():
                merged[k] = list(v)
            return merged


# =====================================================================
# 3. 全局双击 Esc 急停器（KillSwitch —— 借鉴 freefall/safety/killswitch.py）
# =====================================================================

_MODIFIER_VKS = (
    0x10,  # VK_SHIFT
    0xA0,  # VK_LSHIFT
    0xA1,  # VK_RSHIFT
    0x11,  # VK_CONTROL
    0xA2,  # VK_LCONTROL
    0xA3,  # VK_RCONTROL
    0x12,  # VK_MENU (Alt)
    0xA4,  # VK_LMENU
    0xA5,  # VK_RMENU
    0x5B,  # VK_LWIN
    0x5C,  # VK_RWIN
)


def release_all_modifiers():
    """强制释放所有可能按住的修饰键，防止急停或异常退出时键盘卡死。"""
    try:
        u32 = ctypes.windll.user32
        KEYEVENTF_KEYUP = 0x0002
        for vk in _MODIFIER_VKS:
            if u32.GetAsyncKeyState(vk) & 0x8000:
                u32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
    except Exception:
        pass


class EscKillSwitch:
    """
    轻量级双击 Esc 急停上下文管理器：
      - 仅在视觉 Agent 执行期间运行 30ms 轮询线程，不挂全局 Hook、不触发杀软误报；
      - 450ms 内连按两次 Esc 立即触发 triggered=True，并释放所有修饰键。
    """

    VK_ESCAPE = 0x1B

    def __init__(
        self,
        double_tap_window_s: float = 0.45,
        on_trigger: Optional[Callable[[], None]] = None,
    ):
        self.double_tap_window_s = double_tap_window_s
        self.on_trigger = on_trigger
        self._stop_ev = threading.Event()
        self._triggered_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def triggered(self) -> bool:
        return self._triggered_ev.is_set()

    def trigger_manual(self):
        if not self._triggered_ev.is_set():
            self._triggered_ev.set()
            release_all_modifiers()
            if self.on_trigger:
                try:
                    self.on_trigger()
                except Exception:
                    pass

    def _poll_loop(self):
        try:
            u32 = ctypes.windll.user32
        except Exception:
            return
        was_down = bool(u32.GetAsyncKeyState(self.VK_ESCAPE) & 0x8000)
        last_tap_t = 0.0
        while not self._stop_ev.is_set():
            try:
                is_down = bool(u32.GetAsyncKeyState(self.VK_ESCAPE) & 0x8000)
                if is_down and not was_down:
                    now = time.monotonic()
                    if last_tap_t > 0 and (now - last_tap_t) <= self.double_tap_window_s:
                        self.trigger_manual()
                        return
                    last_tap_t = now
                was_down = is_down
            except Exception:
                pass
            self._stop_ev.wait(0.03)

    def start(self):
        if self._thread is not None:
            return
        self._stop_ev.clear()
        self._triggered_ev.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="Lumo-EscKillSwitch")
        self._thread.start()

    def stop(self):
        self._stop_ev.set()
        if self._thread is not None:
            self._thread.join(timeout=0.25)
            self._thread = None

    def __enter__(self) -> "EscKillSwitch":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()
        if self.triggered:
            release_all_modifiers()
        return False


# =====================================================================
# 4. 流式单行 DSL 解析器（借鉴 freefall/commands.py + brain/prompt.py）
# =====================================================================

@dataclass
class LineDSLCommand:
    verb: str  # click | double | right | type | press | open | scroll | wait | say | done | fail
    mark_id: Optional[int] = None
    x: Optional[float] = None  # 0..1000 归一化坐标
    y: Optional[float] = None
    text: str = ""
    keys: List[str] = field(default_factory=list)
    delta: int = 0
    ms: int = 0
    raw: str = ""


_PREFIX_NOISE_RE = re.compile(r"^\s*(?:[-*•>]+\s*|\d+[.)、]\s*)")
_MARK_REF_RE = re.compile(r"^#?\[?(\d{1,3})\]?$")


def _unquote(s: str) -> str:
    s = s.strip()
    # 剥离最多 3 层成对引号（兼容模型误吐 """文本""" 或 ""文本""）
    for _ in range(3):
        if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
            s = s[1:-1].strip()
        elif len(s) >= 2 and ((s[0] == "「" and s[-1] == "」") or (s[0] == "『" and s[-1] == "』")):
            s = s[1:-1].strip()
        else:
            break
    # 兜底清理开头偶发残留的孤立双引号（如流式截断导致的 `""出师表`）
    while s.startswith('""'):
        s = s[1:]
    if s.startswith('"') and s.count('"') == 1:
        s = s[1:]
    return s.replace("\\n", "\n").replace('\\"', '"').strip()


def _parse_mark_or_xy(tokens: List[str]) -> Tuple[Optional[int], Optional[float], Optional[float]]:
    if not tokens:
        return None, None, None
    t0 = tokens[0].strip()
    # 明确带 # 或 [...] 的一律按标号处理
    if t0.startswith("#") or (t0.startswith("[") and t0.endswith("]")):
        m = _MARK_REF_RE.match(t0)
        if m:
            return int(m.group(1)), None, None
    # 两个数字：0..1000 归一化坐标
    if len(tokens) >= 2:
        try:
            x = float(tokens[0].rstrip(","))
            y = float(tokens[1].rstrip(","))
            return None, max(0.0, min(1000.0, x)), max(0.0, min(1000.0, y))
        except Exception:
            pass
    # 单个纯数字：按标号兜底
    if len(tokens) == 1 and t0.isdigit():
        return int(t0), None, None
    return None, None, None


def parse_dsl_line(line: str) -> Optional[LineDSLCommand]:
    """解析单行 DSL 命令；空行/代码围栏/思考注释返回 None。"""
    if not line:
        return None
    s = line.strip()
    if not s or s.startswith("```") or s.startswith("//") or s.startswith("# "):
        return None
    # 去掉模型偶尔误加的列表编号，但小心不要把 `#12` 去掉
    s = _PREFIX_NOISE_RE.sub("", s).strip()
    if not s:
        return None
    # 忽略类似 "thought: ..." 的散文说明行
    low = s.lower()
    if low.startswith(("thought:", "思考:", "思考：", "note:", "说明:", "说明：")):
        return None

    m_verb = re.match(r"^([A-Za-z_]+)(?:\s+(.*))?$", s, flags=re.S)
    if not m_verb:
        return None
    verb = m_verb.group(1).lower()
    rest = (m_verb.group(2) or "").strip()

    # 别名统一
    alias = {
        "double_click": "double",
        "dblclick": "double",
        "right_click": "right",
        "rclick": "right",
        "type_text": "type",
        "input": "type",
        "hotkey": "press",
        "key": "press",
        "launch": "open",
        "launch_app": "open",
        "failed": "fail",
    }
    verb = alias.get(verb, verb)

    if verb in ("click", "double", "right"):
        # 兼容 `click #N`、`click 500 500` 以及偶发的 `click @(500,500)`
        cleaned_rest = re.sub(r"@?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*\)", r"\1 \2", rest)
        toks = cleaned_rest.replace(",", " ").split()
        mid, x, y = _parse_mark_or_xy(toks)
        if mid is None and (x is None or y is None):
            return None
        return LineDSLCommand(verb=verb, mark_id=mid, x=x, y=y, raw=s)

    if verb == "type":
        # 支持 `type #7 "hello"` 或 `type "多行\n文本"`
        m_ref = re.match(r"^(#?\[\d+\]|#\d+)\s+(.*)$", rest, flags=re.S)
        mid = None
        txt_part = rest
        if m_ref:
            m_id = _MARK_REF_RE.match(m_ref.group(1))
            if m_id:
                mid = int(m_id.group(1))
                txt_part = m_ref.group(2).strip()
        txt = _unquote(txt_part)
        if not txt:
            return None
        return LineDSLCommand(verb="type", mark_id=mid, text=txt, raw=s)

    if verb == "press":
        if not rest:
            return None
        combo = _unquote(rest).replace(" ", "+")
        keys = [k.strip().lower() for k in combo.split("+") if k.strip()]
        # 归一化常见键名
        norm_map = {"return": "enter", "control": "ctrl", "escape": "esc", "cmd": "win"}
        keys = [norm_map.get(k, k) for k in keys]
        if not keys:
            return None
        return LineDSLCommand(verb="press", keys=keys, raw=s)

    if verb == "open":
        tgt = _unquote(rest)
        if not tgt:
            return None
        return LineDSLCommand(verb="open", text=tgt, raw=s)

    if verb == "scroll":
        nums = re.findall(r"-?\d+", rest)
        if not nums:
            delta = -5
        elif len(nums) >= 4:
            # 兼容 Freefall `scroll X Y DX DY`（DY>0 向下 -> Win32 负值向下）
            dy = int(nums[3])
            delta = -max(1, min(15, abs(dy) // 60 or abs(dy))) if dy > 0 else max(1, min(15, abs(dy) // 60 or abs(dy)))
        else:
            delta = max(-15, min(15, int(nums[-1])))
        return LineDSLCommand(verb="scroll", delta=delta, raw=s)

    if verb == "wait":
        nums = re.findall(r"\d+", rest)
        ms = int(nums[0]) if nums else 800
        ms = max(100, min(5000, ms))
        return LineDSLCommand(verb="wait", ms=ms, raw=s)

    if verb in ("say", "done", "fail"):
        txt = _unquote(rest)
        return LineDSLCommand(verb=verb, text=txt, raw=s)

    return None


def parse_json_fallback(full_text: str) -> List[LineDSLCommand]:
    """向下兼容兜底：当某些模型忽略单行 DSL、返回旧版 JSON 对象时自动转换为 LineDSLCommand。"""
    if not full_text:
        return []
    m_js = re.search(r"\{.*\}", full_text, flags=re.S)
    if not m_js:
        return []
    try:
        obj = json.loads(m_js.group(0))
    except Exception:
        return []
    if not isinstance(obj, dict):
        return []
    if obj.get("failed"):
        return [LineDSLCommand(verb="fail", text=str(obj.get("reply") or obj.get("thought") or ""), raw=m_js.group(0)[:120])]
    if obj.get("done"):
        return [LineDSLCommand(verb="done", text=str(obj.get("reply") or ""), raw=m_js.group(0)[:120])]

    act = str(obj.get("action") or "").strip().lower()
    if not act:
        return []
    if act in ("click", "double_click", "right_click"):
        v = {"click": "click", "double_click": "double", "right_click": "right"}[act]
        mid = obj.get("mark_id")
        mid_i = int(mid) if mid is not None and str(mid).isdigit() else None
        x = float(obj["x"]) if obj.get("x") is not None else None
        y = float(obj["y"]) if obj.get("y") is not None else None
        return [LineDSLCommand(verb=v, mark_id=mid_i, x=x, y=y, raw=act)]
    if act == "type_text":
        txt = str(obj.get("text") or "")
        return [LineDSLCommand(verb="type", text=txt, raw=act)] if txt else []
    if act == "hotkey":
        keys = [str(k).lower() for k in (obj.get("keys") or []) if str(k).strip()]
        return [LineDSLCommand(verb="press", keys=keys, raw=act)] if keys else []
    if act == "launch_app":
        tgt = str(obj.get("target") or obj.get("text") or "").strip()
        return [LineDSLCommand(verb="open", text=tgt, raw=act)] if tgt else []
    if act == "scroll":
        return [LineDSLCommand(verb="scroll", delta=int(obj.get("delta") or -5), raw=act)]
    if act == "wait":
        return [LineDSLCommand(verb="wait", ms=800, raw=act)]
    return []


class StreamingLineBuffer:
    """引号感知的 SSE 文本流切分器：
    - 普通单行命令（click/press/open/...）一收到 `\n` 立刻吐出执行；
    - 多行带引号文本命令（如 `type "出师表\n先帝创业未半..."`）在引号未闭合前，
      不因文本内部 `\n` 提前截断，直到引号闭合后再遇 `\n` 或流结束一次性完整吐出！
    """

    _NEXT_CMD_LINE_RE = re.compile(
        r"^(?:click|double|right|type|press|open|scroll|wait|say|done|fail)\b", re.I
    )

    def __init__(self):
        self._buf = ""
        self.full_text_parts: List[str] = []

    @staticmethod
    def _has_unclosed_quote(chunk: str) -> bool:
        s = chunk.lstrip()
        if not re.match(r"^(?:type|say|done|fail)\b", s, re.I):
            return False
        in_q = False
        esc = False
        for ch in s:
            if esc:
                esc = False
                continue
            if ch == "\\":
                esc = True
                continue
            if ch == '"':
                in_q = not in_q
        return in_q

    def feed(self, delta: str) -> List[str]:
        if not delta:
            return []
        self.full_text_parts.append(delta)
        self._buf += delta
        lines: List[str] = []
        while "\n" in self._buf:
            idx = self._buf.find("\n")
            cand = self._buf[:idx]
            rest = self._buf[idx + 1 :]
            if self._has_unclosed_quote(cand) and len(cand) < 4000:
                # 若剩余部分已经明显开始下一条 DSL 命令且模型忘了写闭合引号，自动补全并切分
                next_line_head = rest.lstrip()
                if next_line_head and self._NEXT_CMD_LINE_RE.match(next_line_head):
                    lines.append(cand + '"')
                    self._buf = rest
                    continue
                # 仍在多行字符串内部，暂不切分，等待后续闭合引号
                # 检查 rest 中是否已经出现闭合后的换行
                next_nl = self._buf.find("\n", idx + 1)
                found_split = False
                pos = idx
                while next_nl != -1:
                    cand2 = self._buf[:next_nl]
                    if not self._has_unclosed_quote(cand2) or len(cand2) >= 4000:
                        lines.append(cand2)
                        self._buf = self._buf[next_nl + 1 :]
                        found_split = True
                        break
                    pos = next_nl
                    next_nl = self._buf.find("\n", pos + 1)
                if not found_split:
                    break
            else:
                lines.append(cand)
                self._buf = rest
        return lines

    def flush(self) -> List[str]:
        tail = self._buf.strip()
        self._buf = ""
        return [tail] if tail else []

    @property
    def full_text(self) -> str:
        return "".join(self.full_text_parts)


# =====================================================================
# 5. 本地 Whisper 抢跑转录器（EarlyTranscriber —— 借鉴 freefall/audio/early.py）
# =====================================================================

def rms_dbfs_pcm16(window: bytes) -> float:
    """计算 16-bit 小端 PCM 片段的 RMS dBFS（兼容 Python 3.13，零外部依赖）。"""
    import array as _arr
    import math as _math

    n = len(window) // 2
    if n <= 0:
        return -96.0
    samples = _arr.array("h")
    samples.frombytes(window[: n * 2])
    acc = 0.0
    for s in samples:
        acc += s * s
    rms = _math.sqrt(acc / n)
    if rms <= 1e-6:
        return -96.0
    return 20.0 * _math.log10(rms / 32768.0)


class EarlyTranscriptHandle:
    """单次抢跑转录的异步结果句柄。"""

    def __init__(self, thread: threading.Thread, result_box: Dict[str, Any], done_ev: threading.Event):
        self._thread = thread
        self._box = result_box
        self._done = done_ev

    def take(self, timeout_s: float = 2.5) -> Tuple[Optional[str], int]:
        """返回 (text_or_none, wait_ms)。若抢跑失败或为空，返回 (None, wait_ms) 供主流程正常回退。"""
        t0 = time.perf_counter()
        if not self._done.wait(timeout=max(0.1, float(timeout_s))):
            return None, int((time.perf_counter() - t0) * 1000)
        wait_ms = int((time.perf_counter() - t0) * 1000)
        txt = self._box.get("text")
        if isinstance(txt, str) and txt.strip():
            return txt.strip(), wait_ms
        return None, wait_ms


class EarlyTranscriber:
    """
    在板端 VAD 等待静音收尾（~800~1200ms）之前，一旦检测到说话后停顿 pause_ms（默认 280ms），
    立即用本地 Whisper 后台抢跑转录；如果随后用户没有继续开口，PKT_MIC_END 到达瞬间即可零等待命中文字；
    如果用户又继续说话（含轻声尾字），自动作废本次抢跑结果，由主流程完整重跑（本地算力零成本）。
    """

    WINDOW_MS = 30

    def __init__(
        self,
        transcribe_fn: Callable[[bytes], Optional[str]],
        sample_rate: int = 16000,
        pause_ms: int = 280,
        min_audio_s: float = 0.55,
    ):
        self.transcribe_fn = transcribe_fn
        self.sample_rate = sample_rate
        self.pause_ms = pause_ms
        self.min_audio_bytes = int(sample_rate * 2 * min_audio_s)
        self.margin_db = 11.0
        self.min_voice_db = -44.0
        self.after_margin_db = 6.0
        self.after_min_db = -50.0
        self.noise_db = -60.0
        self.reset()

    def reset(self):
        self._heard = False
        self._silent_samples = 0
        self._valid = False
        self._handle: Optional[EarlyTranscriptHandle] = None
        self._rest = b""

    @property
    def _window_bytes(self) -> int:
        return max(2, int(self.sample_rate * self.WINDOW_MS / 1000) * 2)

    def _classify_window(self, win: bytes) -> str:
        db = rms_dbfs_pcm16(win)
        if db > max(self.min_voice_db, self.noise_db + self.margin_db):
            return "voice"
        is_sound = db > max(self.after_min_db, self.noise_db + self.after_margin_db)
        # 仅在开口前或真正安静时跟踪环境底噪，防止轻声尾字抬高底噪导致误判静音
        if (not self._heard) or (not is_sound):
            self.noise_db = 0.94 * self.noise_db + 0.06 * db
        return "sound" if is_sound else "quiet"

    def feed(self, chunk: bytes, get_full_pcm: Callable[[], bytes], allow_start: bool = True):
        if not chunk:
            return
        data = self._rest + chunk
        step = self._window_bytes
        whole = len(data) - (len(data) % step)
        self._rest = data[whole:]

        for i in range(0, whole, step):
            lvl = self._classify_window(data[i : i + step])
            if lvl == "quiet" or (lvl == "sound" and not self._heard):
                self._silent_samples += step // 2
                continue
            if lvl == "voice":
                self._heard = True
            self._silent_samples = 0
            if self._handle is not None and self._valid:
                # 用户继续说话了（含轻声补充），立刻作废刚才的抢跑快照
                self._valid = False

        if (
            allow_start
            and self._heard
            and not self._valid
            and self._handle is None
            and (self._silent_samples * 1000) >= (self.pause_ms * self.sample_rate)
        ):
            pcm_snap = get_full_pcm()
            if len(pcm_snap) >= self.min_audio_bytes:
                self._start_early(pcm_snap)

    def _start_early(self, pcm_snap: bytes):
        box: Dict[str, Any] = {}
        done_ev = threading.Event()

        def _run():
            try:
                box["text"] = self.transcribe_fn(pcm_snap)
            except Exception:
                box["text"] = None
            finally:
                done_ev.set()

        th = threading.Thread(target=_run, daemon=True, name="Lumo-EarlyASR")
        self._handle = EarlyTranscriptHandle(th, box, done_ev)
        self._valid = True
        th.start()

    def finish(self) -> Optional[EarlyTranscriptHandle]:
        """在语音段结束时取出有效抢跑句柄并重置状态。"""
        h = self._handle if self._valid else None
        self.reset()
        return h

