# -*- coding: utf-8 -*-
"""
Lumo (咯莫) v2.0 公共大脑 — 环境读屏感知器 (AmbientScreenObserver)
--------------------------------------------------------------------
四级漏斗感知管线（低耗、隐私优先、零重复废话、面向未来有线/无线双通道）：
  Stage 1 · 隐私门控 + 停留防抖 + 画面感知哈希去重（本地 0ms，拦掉 >90% 废帧）
            · 永久敏感进程/标题硬拦截（1Password/网银/收银台/无痕窗口绝不触碰）
            · 自动排除 Lumo 自身窗口、桌面空壳与全屏影音游戏
  Stage 2 · 本地高速取字 + 文本行级 Diff 差分（<150ms）
            · 优先 UIA 无损直读（<20ms）；若文字稀疏自动回退复用本地 GPU/CPU RapidOCR 单例
            · 全量强制脱敏（屏蔽 API Key / 身份证 / 银行卡 / UUID Token）
            · 与同一窗口历史行缓存做 Diff，只抽“新冒出来的几行聊天/新翻页的文档段落”
  Stage 3 · 轻量结构化 JSON 抽取 + 语义去重与会议改期冲突合并
            · 调用配置的大模型（纯文本极省 Token）提取长期事实记忆 + 带时间锚点的待办/会议
            · 写入星图前用 MemoryGraphStore.recall() 去重，避免重复刷屏
            · 提醒入箱前与现有 pending 提醒做语义相似度比对：同主题新时间自动标记为“改期更新”
  Stage 4 · 分级克制交付（默认不打扰，用户可控）
            · 长期事实/文档要点：静默写入本地记忆星图并标注来源
            · 日程/任务提醒：默认进入「待确认智能日程箱 (Pending Inbox)」一键确认，或开启全自动入闹钟
            · 支持离座简报缓存（主人离座期间收到的重要消息，回座亮屏时汇总播报）
"""

from __future__ import annotations

import base64
import datetime
import io
import json
import queue
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import requests

from ai_gateway import AI_PRESETS
from computer_use import _get_ocr_engine
from memory_graph import (
    MemoryGraphStore,
    compute_text_embedding,
    parse_chinese_reminder,
)
from screen_guard import (
    WhitelistScreenGuard,
    WindowInfo,
    redact_sensitive_text,
)

# 环境感知默认关注的办公/通讯/文档类进程（完全放行模式下用来跳过游戏/系统壳）
AMBIENT_FOCUS_PROCESSES = {
    "weixin.exe",
    "wechat.exe",
    "qq.exe",
    "feishu.exe",
    "lark.exe",
    "dingtalk.exe",
    "tim.exe",
    "wps.exe",
    "wpsoffice.exe",
    "ksolaunch.exe",
    "winword.exe",
    "et.exe",
    "wpp.exe",
    "excel.exe",
    "powerpnt.exe",
    "notepad.exe",
    "notepad++.exe",
    "obsidian.exe",
    "notion.exe",
    "typora.exe",
    "msedge.exe",
    "chrome.exe",
    "firefox.exe",
    "code.exe",
    "outlook.exe",
    "foxmail.exe",
    "thunderbird.exe",
    "acrobat.exe",
    "foxitpdfreader.exe",
}

# 永远跳过的自身或无意义壳窗口
AMBIENT_SELF_SKIP_PROCS = {
    "lumo.exe",
    "explorer.exe",
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "lockapp.exe",
    "taskmgr.exe",
    "applicationframehost.exe",
}

PROC_FRIENDLY_NAME = {
    "weixin.exe": "微信",
    "wechat.exe": "微信",
    "qq.exe": "QQ",
    "feishu.exe": "飞书",
    "lark.exe": "飞书",
    "dingtalk.exe": "钉钉",
    "wps.exe": "WPS",
    "wpsoffice.exe": "WPS",
    "winword.exe": "Word",
    "et.exe": "表格",
    "wpp.exe": "PPT",
    "notepad.exe": "记事本",
    "msedge.exe": "Edge 浏览器",
    "chrome.exe": "Chrome 浏览器",
    "firefox.exe": "Firefox",
    "code.exe": "VS Code",
    "obsidian.exe": "Obsidian",
    "notion.exe": "Notion",
    "outlook.exe": "Outlook 邮件",
    "foxmail.exe": "Foxmail 邮件",
}

_WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


@dataclass
class ReminderProposal:
    id: str
    content: str
    due_at: float
    due_str: str
    repeat_rule: str
    source_app: str
    source_title: str
    confidence: float
    action: str = "create"  # "create" | "reschedule"
    existing_reminder_id: Optional[int] = None
    old_due_str: str = ""
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "content": self.content,
            "due_at": self.due_at,
            "due_str": self.due_str,
            "repeat_rule": self.repeat_rule,
            "source_app": self.source_app,
            "source_title": self.source_title,
            "confidence": round(self.confidence, 2),
            "action": self.action,
            "existing_reminder_id": self.existing_reminder_id,
            "old_due_str": self.old_due_str,
            "created_at": self.created_at,
        }


def _fmt_due_str(ts: float) -> str:
    dt = datetime.datetime.fromtimestamp(ts)
    now = datetime.datetime.now()
    if dt.date() == now.date():
        prefix = "今天 "
    elif dt.date() == (now.date() + datetime.timedelta(days=1)):
        prefix = "明天 "
    else:
        prefix = dt.strftime("%m-%d ")
    return prefix + dt.strftime("%H:%M")


def _parse_due_iso(raw_iso: str, fallback_text: str = "") -> Optional[float]:
    s = (raw_iso or "").strip()
    now = datetime.datetime.now()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y-%m-%dT%H:%M"):
        try:
            dt = datetime.datetime.strptime(s[:19], fmt)
            if dt.timestamp() > time.time() - 60:
                return dt.timestamp()
        except Exception:
            pass
    # 兼容 "MM-DD HH:MM" 或 "HH:MM"
    m = re.match(r"^(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})$", s)
    if m:
        try:
            dt = datetime.datetime(now.year, int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
            if dt.timestamp() < time.time() - 3600:
                dt = dt.replace(year=now.year + 1)
            return dt.timestamp()
        except Exception:
            pass
    m2 = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if m2:
        dt = now.replace(hour=int(m2.group(1)), minute=int(m2.group(2)), second=0, microsecond=0)
        if dt.timestamp() <= time.time():
            dt += datetime.timedelta(days=1)
        return dt.timestamp()
    # 最后回退自然中文时间解析
    if fallback_text:
        p = parse_chinese_reminder("提醒我" + fallback_text)
        if p:
            return p.due_at
    return None


_CN_WEEKDAY_MAP = {
    "一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6,
}

_CN_HOUR_MAP = {
    "零": 0, "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12,
}


def _parse_sent_anchor_date(anchor_str: str, now: datetime.datetime) -> Optional[datetime.date]:
    """解析微信/QQ/飞书气泡上方的小日期分隔条（只能是今天或过去的日期）。"""
    s = (anchor_str or "").strip()
    if not s:
        return None
    today = now.date()
    if "大前天" in s:
        return today - datetime.timedelta(days=3)
    if "前天" in s:
        return today - datetime.timedelta(days=2)
    if "昨天" in s or "昨日" in s:
        return today - datetime.timedelta(days=1)
    if "今天" in s or "今日" in s:
        return today
    m_ymd = re.search(r"(20\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})", s)
    if m_ymd:
        try:
            return datetime.date(int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3)))
        except Exception:
            pass
    m_md = re.search(r"(\d{1,2})\s*[月/-]\s*(\d{1,2})\s*[日号]?", s)
    if m_md:
        try:
            cand = datetime.date(today.year, int(m_md.group(1)), int(m_md.group(2)))
            if cand > today + datetime.timedelta(days=1):
                cand = datetime.date(today.year - 1, cand.month, cand.day)
            return cand
        except Exception:
            pass
    m_wd = re.search(r"(?:星期|周)([一二三四五六日天])", s)
    if m_wd:
        target_wd = _CN_WEEKDAY_MAP[m_wd.group(1)]
        diff = (today.weekday() - target_wd) % 7
        if diff == 0:
            diff = 7
        return today - datetime.timedelta(days=diff)
    if re.match(r"^\d{1,2}:\d{2}$", s):
        return today
    return None


def _extract_clock_hm(expr: str) -> Optional[Tuple[int, int]]:
    """从中文/数字时间表达中提取 (hour, minute)，如“早上9点半”->(9, 30)，“下午3点”->(15, 0)。"""
    s = (expr or "").strip()
    if not s:
        return None
    pm_hint = any(k in s for k in ("下午", "晚上", "今晚", "明晚", "傍晚", "夜里"))
    noon_hint = "中午" in s
    m_col = re.search(r"(\d{1,2})\s*[:：]\s*(\d{2})", s)
    if m_col:
        h, m = int(m_col.group(1)), int(m_col.group(2))
        if pm_hint and 1 <= h <= 11:
            h += 12
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    m_pt = re.search(r"(?:(\d{1,2})|(十一|十二|[零一两二三四五六七八九十]))\s*点(?:(\d{1,2})分?|(半|一刻|三刻))?", s)
    if m_pt:
        h = int(m_pt.group(1)) if m_pt.group(1) else _CN_HOUR_MAP.get(m_pt.group(2), -1)
        if h < 0:
            return None
        if m_pt.group(3):
            m = int(m_pt.group(3))
        elif m_pt.group(4) == "半":
            m = 30
        elif m_pt.group(4) == "一刻":
            m = 15
        elif m_pt.group(4) == "三刻":
            m = 45
        else:
            m = 0
        if pm_hint and 1 <= h <= 11:
            h += 12
        elif noon_hint and 1 <= h <= 5:
            h += 12
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    return None


def _resolve_anchored_due_at(
    now: datetime.datetime,
    anchor_str: str,
    rel_expr: str,
    model_due_iso: str,
    fallback_text: str = "",
) -> Tuple[Optional[float], str]:
    """
    结合聊天消息上方小日期锚点（如“昨天 23:35”/“12月15日”）+ 相对时间词（如“后天早上9点”），
    做确定性 Python 日历换算，防止大模型把“昨天发的后天开会”错算成“今天+2天”！
    返回 (timestamp_or_None, note_str)
    """
    anchor_date = _parse_sent_anchor_date(anchor_str, now)
    rel_s = (rel_expr or "").strip() or (fallback_text or "").strip()
    base_date = anchor_date or now.date()

    target_date: Optional[datetime.date] = None
    if "大后天" in rel_s:
        target_date = base_date + datetime.timedelta(days=3)
    elif "后天" in rel_s:
        target_date = base_date + datetime.timedelta(days=2)
    elif any(k in rel_s for k in ("明天", "明日", "明早", "明晚")):
        target_date = base_date + datetime.timedelta(days=1)
    elif any(k in rel_s for k in ("今天", "今日", "今晚", "今早")):
        target_date = base_date
    else:
        m_nwd = re.search(r"下(?:个)?(?:星期|周)([一二三四五六日天])", rel_s)
        if m_nwd:
            twd = _CN_WEEKDAY_MAP[m_nwd.group(1)]
            monday = base_date - datetime.timedelta(days=base_date.weekday())
            target_date = monday + datetime.timedelta(days=7 + twd)
        else:
            m_wd = re.search(r"(?:本|这)?(?:星期|周)([一二三四五六日天])", rel_s)
            if m_wd and anchor_date is not None:
                twd = _CN_WEEKDAY_MAP[m_wd.group(1)]
                delta = (twd - base_date.weekday()) % 7
                target_date = base_date + datetime.timedelta(days=delta)

    if target_date is not None:
        hm = _extract_clock_hm(rel_s)
        if hm is None:
            m_iso_hm = re.search(r"(\d{1,2}):(\d{2})", model_due_iso or "")
            if m_iso_hm:
                hm = (int(m_iso_hm.group(1)), int(m_iso_hm.group(2)))
            else:
                hm = (9, 0)
        try:
            dt = datetime.datetime(target_date.year, target_date.month, target_date.day, hm[0], hm[1])
            ts = dt.timestamp()
            if ts > now.timestamp() - 60:
                note = ""
                if anchor_date is not None and anchor_date != now.date():
                    note = f"锚定「{anchor_str}」({anchor_date.strftime('%m-%d')})+「{rel_s[:16]}」→ {dt.strftime('%Y-%m-%d %H:%M')}"
                return ts, note
            if anchor_date is not None:
                return None, f"锚定「{anchor_str}」({anchor_date.strftime('%m-%d')})+「{rel_s[:16]}」→ {dt.strftime('%Y-%m-%d %H:%M')}（已过期，自动跳过）"
        except Exception:
            pass

    ts_fb = _parse_due_iso(model_due_iso, fallback_text=fallback_text)
    return ts_fb, ""


# Stage 2.5 本地极速值班门卫：过滤明显无日程价值的弹窗与纯文本，省去 75%+ 云端识图消耗
_EDGE_SKIP_TITLES = (
    "另存为", "打开", "保存", "打印", "是否保存文档", "qq登录界面", "登录", "新建文档",
    "lumo", "deskbot-s3", "搜索", "开始",
)

_EDGE_SIGNAL_RE = re.compile(
    r"(?:今天(?!下)|今日|今晚|今早|明天|明日|明早|明晚|后天|大后天|昨天|昨日|前天|下周|本周|这周|"
    r"周[一二三四五六日天]|星期[一二三四五六日天]|\d{1,2}\s*月\s*\d{1,2}\s*[日号]?|\d{1,2}\s*[:：点]\s*\d{0,2}|"
    r"上午|中午|下午|晚上|凌晨|截止|ddl|提醒|记得|别忘|不要忘|开会|会议|面试|宣讲|答辩|汇报|"
    r"提交|交作业|上课|考试|机票|高铁|航班|约好|见面|改到|改成|推迟|提前|顺延|取消|"
    r"@所有人|通知|公告|安排|任务|要求|材料|补贴|报名|审核|审批|发票|报销|快递|取件|集合|办公室|会议室)",
    re.I,
)


def _extract_json_object(raw: str) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    i = s.find("{")
    j = s.rfind("}")
    if i >= 0 and j > i:
        try:
            obj = json.loads(s[i:j + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def _compute_thumb_vec(pil_img, proc: str = "") -> Optional[np.ndarray]:
    if pil_img is None:
        return None
    try:
        img = pil_img
        w, h = img.size
        # 聊天软件（微信/QQ/飞书/钉钉）变化检测只盯右侧主聊天区（裁掉左侧 24% 未读列表与底部 16% 闪烁光标输入框），
        # 彻底杜绝“别的群来新消息”或“输入框光标闪一下”就反复把同一个未变聊天窗口送去 VLM 产生重复日程！
        if proc in ("weixin.exe", "wechat.exe", "qq.exe", "feishu.exe", "lark.exe", "dingtalk.exe", "tim.exe") and w > 500 and h > 360:
            img = img.crop((int(w * 0.24), int(h * 0.02), int(w * 0.98), int(h * 0.82)))
        sm = img.convert("L").resize((96, 64))
        return np.asarray(sm, dtype=np.float32) / 255.0
    except Exception:
        return None


def _has_localized_change(prev: Optional[np.ndarray], cur: Optional[np.ndarray]) -> Tuple[bool, float]:
    """局部块变化检测：解决 2K 满屏白底上新增一行字/一条微信气泡全局均值变化仅 0.1% 被误判“无变化”的问题！
    将 96x64 划为 8x8 共 64 个局部块，只要任意一块出现明显新字迹（局部块均值差 >= 0.018 或显著变化像素 >= 10）即放行。
    """
    if prev is None or cur is None or prev.shape != cur.shape:
        return True, 1.0
    diff = np.abs(cur - prev)
    # 排除最底部 1 行任务栏时间跳动，聚焦主内容区
    h, w = diff.shape
    body = diff[int(h * 0.08):int(h * 0.94), :]
    # 8x8 局部网格最大变化
    bh, bw = max(1, body.shape[0] // 8), max(1, body.shape[1] // 8)
    trimmed = body[:bh * 8, :bw * 8].reshape(8, bh, 8, bw)
    block_max = float(trimmed.mean(axis=(1, 3)).max())
    changed_px = int(np.sum(body > 0.06))
    return (block_max >= 0.016 or changed_px >= 10), block_max


# 自绘文档/聊天类软件：UIA 通常只能拿到顶部菜单栏按钮而拿不到正文，必须走本地 OCR！
OCR_REQUIRED_PROCESSES = {
    "wps.exe",
    "wpsoffice.exe",
    "winword.exe",
    "et.exe",
    "wpp.exe",
    "weixin.exe",
    "wechat.exe",
    "qq.exe",
    "feishu.exe",
    "lark.exe",
    "dingtalk.exe",
    "tim.exe",
    "acrobat.exe",
    "foxitpdfreader.exe",
}

# 常见办公软件顶部功能区菜单词（过滤后让正文在提示词里占比更高、LLM 提取更准）
_CHROME_NOISE_EXACT = {
    "文件", "自动保存", "开始", "插入", "页面", "引用", "审阅", "视图", "工具",
    "会员专享", "论文助手", "WPS AI", "WPS Office", "格式刷", "粘贴", "宋体",
    "黑体", "微软雅黑", "五号", "小四", "四号", "正文", "标题 1", "标题 2", "标题 3",
    "标题1", "标题2", "标题3", "样式集", "查找替换", "选择", "AI 校对", "校对",
    "翻译", "智能公文", "朗读", "未登录", "分享", "开通会员", "搜索", "新建", "打开",
    "最小化", "最大化", "关闭", "还原", "收藏", "发送", "表情", "截图", "聊天记录",
}


def _clean_text_lines(text: str) -> List[str]:
    parts = re.split(r"[\r\n|]+", text or "")
    out: List[str] = []
    seen = set()
    for p in parts:
        line = re.sub(r"\s+", " ", p).strip()
        if len(line) < 2:
            continue
        if line in _CHROME_NOISE_EXACT:
            continue
        # 过滤纯符号/纯数字时间噪点
        if not re.search(r"[\u4e00-\u9fffA-Za-z]{2,}", line):
            continue
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out


class AmbientScreenObserver:
    """四级漏斗环境读屏感知器：自动分析授权窗口文档/消息 -> 记忆星图 & 待办日程。"""

    def __init__(
        self,
        screen_guard: WhitelistScreenGuard,
        memory_store: MemoryGraphStore,
        get_cfg_fn: Callable[[], Dict[str, Any]],
        on_log: Optional[Callable[[str], None]] = None,
        on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        is_away_fn: Optional[Callable[[], bool]] = None,
        is_pc_busy_fn: Optional[Callable[[], bool]] = None,
    ):
        self.screen_guard = screen_guard
        self.memory_store = memory_store
        self.get_cfg = get_cfg_fn
        self.log = on_log or (lambda _m: None)
        self.on_event = on_event or (lambda _e, _d: None)
        self.is_away_fn = is_away_fn or (lambda: False)
        self.is_pc_busy_fn = is_pc_busy_fn or (lambda: False)

        self._lock = threading.RLock()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._worker_thread: Optional[threading.Thread] = None
        # 生产者-消费者异步画面队列（最多缓存 32 帧，高频 0.7s 轻抓零阻塞，快速划过微信也不漏单！）
        self._frame_queue: "queue.Queue[Tuple[WindowInfo, Any, float]]" = queue.Queue(maxsize=32)

        # 策略配置（默认保守关闭，需用户显式开启）
        self.enabled: bool = False
        self.interval_sec: float = 5.0
        self.dwell_sec: float = 0.55
        self.auto_memory: bool = True
        self.reminder_mode: str = "confirm"  # "confirm" | "auto"
        self.voice_nudge: bool = False
        self.vision_mode: str = "ocr_text"   # "ocr_text" (本地OCR传字省流) | "vision_vlm" (多模态整窗视觉分析)

        # Stage 1 停留/变化状态缓存
        self._cur_win_key: str = ""
        self._cur_win_since: float = 0.0
        self._last_focus_win: Optional[WindowInfo] = None
        self._last_scan_ts: Dict[str, float] = {}
        self._last_thumb: Dict[str, np.ndarray] = {}
        self._seen_lines: Dict[str, List[str]] = {}
        self._last_llm_ts: float = 0.0
        self._last_nudge_ts: float = 0.0
        self._edge_ollama_probe_ts: float = 0.0
        self._edge_ollama_model: str = ""
        self._edge_local_url: str = ""
        self._edge_local_vendor: str = ""

        # Stage 4 输出缓存：待确认日程箱 + 最近感知活动流 + 离座简报队列
        self._proposals: List[ReminderProposal] = []
        self._dismissed_proposals: List[Tuple[float, str, str]] = []  # (due_at, source_title, content) 防忽略后反复弹出
        self._activities: List[Dict[str, Any]] = []
        self._away_digest: List[Dict[str, Any]] = []

        # 运行遥测统计
        self._stats: Dict[str, Any] = {
            "scans_checked": 0,
            "skipped_unchanged": 0,
            "llm_calls": 0,
            "memories_saved": 0,
            "reminders_proposed": 0,
            "reminders_auto_added": 0,
            "queue_pending": 0,
            "last_window": "-",
            "last_scan_time": "-",
            "last_status": "待机（未开启自动环境读屏）",
        }

    # ---------------- 配置与生命周期 ----------------
    def set_policy(
        self,
        enabled: Optional[bool] = None,
        interval_sec: Optional[float] = None,
        auto_memory: Optional[bool] = None,
        reminder_mode: Optional[str] = None,
        voice_nudge: Optional[bool] = None,
        vision_mode: Optional[str] = None,
    ):
        with self._lock:
            if enabled is not None:
                self.enabled = bool(enabled)
            if interval_sec is not None:
                self.interval_sec = max(3.0, min(180.0, float(interval_sec)))
            if auto_memory is not None:
                self.auto_memory = bool(auto_memory)
            if reminder_mode in ("confirm", "auto"):
                self.reminder_mode = str(reminder_mode)
            if voice_nudge is not None:
                self.voice_nudge = bool(voice_nudge)
            if vision_mode in ("ocr_text", "vision_vlm"):
                self.vision_mode = str(vision_mode)
            mode_lbl = "多模态整窗识图" if self.vision_mode == "vision_vlm" else "本地OCR传字"
            if self.enabled:
                self._stats["last_status"] = f"守护运行中（{mode_lbl} · 每 {int(self.interval_sec)}s 变化感知）"
            else:
                self._stats["last_status"] = f"已暂停（当前模式：{mode_lbl}，可随时点「立即分析当前窗口」）"
        self._emit_snapshot()

    def start(self):
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="lumo_ambient_capture")
        self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True, name="lumo_ambient_worker")
        self._thread.start()
        self._worker_thread.start()

    def stop(self):
        self._running = False

    def _enqueue_frame(self, win: WindowInfo, pil_img: Any, ts: float):
        """将有变化的画面入队供后台异步消化；队满时淘汰最老帧保证内存恒定。"""
        while True:
            try:
                self._frame_queue.put_nowait((win, pil_img, ts))
                break
            except queue.Full:
                try:
                    self._frame_queue.get_nowait()
                except queue.Empty:
                    break
        with self._lock:
            self._stats["queue_pending"] = self._frame_queue.qsize()

    def _worker_loop(self):
        """后台异步消费者线程：不紧不慢依次从队列取图，过本地门卫 → 按需升云端精算，绝不阻塞前台抓图。"""
        while self._running:
            try:
                win, pil_img, _cap_ts = self._frame_queue.get(timeout=0.6)
            except queue.Empty:
                continue
            try:
                with self._lock:
                    self._stats["queue_pending"] = self._frame_queue.qsize()
                if not self.enabled:
                    continue
                self._process_window(win, force=False, pre_captured_img=pil_img)
            except Exception as e:
                self.log(f"[环境读屏] 异步队列消费异常: {e}")
            finally:
                with self._lock:
                    self._stats["queue_pending"] = self._frame_queue.qsize()

    def get_snapshot(self) -> Dict[str, Any]:
        _u, _k, mdl, dec = self._resolve_extract_llm_cfg()
        with self._lock:
            st = dict(self._stats)
            st["active_model"] = f"{'独立解耦' if dec else '跟随主模型'} ({mdl or '-'})"
            return {
                "enabled": self.enabled,
                "interval_sec": int(self.interval_sec),
                "auto_memory": self.auto_memory,
                "reminder_mode": self.reminder_mode,
                "voice_nudge": self.voice_nudge,
                "vision_mode": self.vision_mode,
                "stats": st,
                "proposals": [p.to_dict() for p in self._proposals],
                "activities": list(self._activities[-30:][::-1]),
                "away_digest_count": len(self._away_digest),
            }

    @staticmethod
    def _build_discreet_nudge(
        app_cn: str,
        win_title: str,
        due_str: str,
        content: str,
        summary: str,
        auto_added: bool,
    ) -> Tuple[str, str]:
        """构造隐私优先的轻声语音引子 + 供用户追问时展开的隐藏完整详情。
        默认绝不外放具体群名、人名、地点或敏感事由，防身旁有人听到；
        用户追问“几点呀 / 哪个群发的消息”时由对话模型结合隐藏上下文自然答复。
        """
        due_s = (due_str or "").strip()
        if "明天" in due_s:
            day_word = "明天"
        elif "后天" in due_s:
            day_word = "后天"
        elif "今天" in due_s:
            day_word = "今天"
        else:
            day_word = "接下来"
            m_md = re.match(r"^(\d{1,2})-(\d{1,2})\b", due_s)
            if m_md:
                try:
                    today = datetime.date.today()
                    target_d = datetime.date(today.year, int(m_md.group(1)), int(m_md.group(2)))
                    delta = (target_d - today).days
                    if delta == 2:
                        day_word = "后天"
                    elif delta == 1:
                        day_word = "明天"
                    elif delta == 0:
                        day_word = "今天"
                except Exception:
                    pass

        joined = f"{content} {summary}".lower()
        if any(k in joined for k in ("开会", "会议", "例会", "汇报", "答辩", "面试", "评审", "讨论")):
            cat_label = "有一场会议哦"
        elif any(k in joined for k in ("截止", "ddl", "提交", "交作业", "交报告", "交稿", "考试", "测验")):
            cat_label = "有一项截止安排哦"
        elif any(k in joined for k in ("办公室", "见面", "约", "聚餐", "吃饭", "出发", "航班", "高铁", "预约", "挂号")):
            cat_label = "有一个行程安排哦"
        elif any(k in joined for k in ("通知", "公告", "群")):
            cat_label = "有一条重要通知哦"
        else:
            cat_label = "有一条新日程哦"

        tail = "我先悄悄记下来啦，想听详情可以问我。" if auto_added else "我放进待确认日程啦，想听详情可以问我。"
        spoken = f"{day_word}{cat_label}，{tail}"

        status_label = "已自动加入定时提醒" if auto_added else "已放入待确认智能日程箱（用户同意后可确认）"
        detail_lines = [
            f"- 触发事件：环境读屏刚捕捉到一条新日程（{status_label}）",
            f"- 来源应用：{app_cn}",
            f"- 窗口/群聊/会话标题：{win_title or app_cn}",
            f"- 具体时间：{due_s or '未明确'}",
            f"- 具体事项：{content}",
        ]
        if summary:
            detail_lines.append(f"- 原始消息摘要：{summary}")
        return spoken, "\n".join(detail_lines)

    def _emit_snapshot(self):
        try:
            self.on_event("ambient_update", self.get_snapshot())
        except Exception:
            pass

    # ---------------- 离座回座简报 ----------------
    def pop_away_digest(self) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._away_digest)
            self._away_digest.clear()
        if items:
            self._emit_snapshot()
        return items

    # ---------------- 待确认智能日程箱操作 ----------------
    def approve_proposal(self, prop_id: str) -> Dict[str, Any]:
        target: Optional[ReminderProposal] = None
        with self._lock:
            for i, p in enumerate(self._proposals):
                if p.id == prop_id:
                    target = self._proposals.pop(i)
                    break
        if not target:
            return {"ok": False, "error": "该待确认日程已处理或不存在"}

        if target.action == "reschedule" and target.existing_reminder_id:
            rem = self.memory_store.update_reminder(
                target.existing_reminder_id,
                due_at=target.due_at,
                content=target.content,
                repeat_rule=target.repeat_rule,
            )
            if rem is None:
                rem = self.memory_store.add_reminder(target.content, target.due_at, repeat_rule=target.repeat_rule)
            msg = f"已更新改期提醒：{rem.due_str()} · {rem.content}"
        else:
            has_sim_star = bool(self.memory_store.recall(target.content, top_k=1, min_score=0.42))
            rem = self.memory_store.add_reminder(target.content, target.due_at, repeat_rule=target.repeat_rule, link_memory=(not has_sim_star))
            msg = f"已加入定时提醒：{rem.due_str()} · {rem.content}"

        self._record_activity("approved", target.source_app, target.source_title, msg)
        self.on_event("memory_changed", {})
        self._emit_snapshot()
        return {"ok": True, "id": rem.id, "message": msg}

    def dismiss_proposal(self, prop_id: str) -> Dict[str, Any]:
        removed = False
        with self._lock:
            for i, p in enumerate(self._proposals):
                if p.id == prop_id:
                    self._proposals.pop(i)
                    self._dismissed_proposals.append((p.due_at, p.source_title, p.content))
                    if len(self._dismissed_proposals) > 40:
                        self._dismissed_proposals = self._dismissed_proposals[-40:]
                    removed = True
                    break
        if removed:
            self._emit_snapshot()
        return {"ok": removed}

    def _is_duplicate_proposal(self, prop: ReminderProposal) -> bool:
        """语义 + 时间槽位 + 来源联合去重，彻底杜绝同一场日程因措辞微调生成 3~4 条重复卡片，
        同时拦截用户刚点过“忽略”的同条日程在几秒后复活。"""
        q_vec = compute_text_embedding(prop.content)
        q_norm = re.sub(r"[\s，。！？,.!?（）()【】\[\]：:]+", "", prop.content)
        q_bigrams = {q_norm[i:i + 2] for i in range(max(0, len(q_norm) - 1))} if len(q_norm) >= 2 else set()

        def _same_event(other_due: float, other_src: str, other_txt: str) -> bool:
            dt = abs(other_due - prop.due_at)
            if dt <= 900.0:
                if prop.source_title and other_src and (
                    prop.source_title == other_src
                    or prop.source_title in other_src
                    or other_src in prop.source_title
                ):
                    return True
                o_norm = re.sub(r"[\s，。！？,.!?（）()【】\[\]：:]+", "", other_txt)
                if q_norm and o_norm and (q_norm == o_norm or q_norm in o_norm or o_norm in q_norm):
                    return True
                o_bigrams = {o_norm[i:i + 2] for i in range(max(0, len(o_norm) - 1))} if len(o_norm) >= 2 else set()
                if q_bigrams and o_bigrams and len(q_bigrams & o_bigrams) >= 2:
                    return True
                sim = float(np.dot(q_vec, compute_text_embedding(other_txt)))
                if sim >= 0.35:
                    return True
            elif dt <= 3600.0:
                sim = float(np.dot(q_vec, compute_text_embedding(other_txt)))
                if sim >= 0.55:
                    return True
            return False

        with self._lock:
            for p in self._proposals:
                if _same_event(p.due_at, p.source_title, p.content):
                    return True
            for d_due, d_src, d_txt in self._dismissed_proposals:
                if _same_event(d_due, d_src, d_txt):
                    return True
        return False

    # ---------------- 手动单次立即分析 ----------------
    def analyze_now(self, target_hint: str = "") -> Dict[str, Any]:
        """用户手动触发（点击按钮或语音指令）立即分析当前或指定授权窗口，绕过等待计时与变化去重。"""
        win = self._pick_target_window(target_hint=target_hint, manual=True)
        if win is None:
            return {"ok": False, "error": "当前没有符合隐私授权策略的可分析窗口（Lumo 自身与敏感窗口会自动跳过）"}
        if not win.allowed:
            return {"ok": False, "error": f"隐私守卫拦截：{win.deny_reason}"}
        return self._process_window(win, force=True)

    # ---------------- 后台四级漏斗主循环（高频 0.7s 轻采样生产者，0 阻塞） ----------------
    def _loop(self):
        while self._running:
            time.sleep(0.7)
            try:
                # 即使未开启后台自动巡检，也轻量记录用户“切到 Lumo 前刚刚在看的工作窗口”，
                # 这样用户点「立即分析当前窗口」时能 100% 精准命中刚刚在看的 WPS/微信！
                fg = self.screen_guard.get_foreground_window()
                if fg and not self._is_lumo_self_window(fg):
                    p = (fg.process_name or "").lower()
                    if p not in AMBIENT_SELF_SKIP_PROCS and fg.allowed:
                        self._last_focus_win = fg
                if self.enabled:
                    # 控电脑长程执行期间保持环境读屏常开，高频轻抓入队，由消费者线程慢慢消化！
                    self._tick_once(fg)
            except Exception as e:
                self.log(f"[环境读屏] 后台轮询异常: {e}")

    def _is_lumo_self_window(self, win: WindowInfo) -> bool:
        proc = (win.process_name or "").lower()
        title = (win.title or "").lower()
        if proc == "lumo.exe":
            return True
        if "lumo（咯莫）" in title or "lumo (咯莫)" in title or "deskbot-s3" in title:
            return True
        return False

    def _pick_target_window(self, target_hint: str = "", manual: bool = False) -> Optional[WindowInfo]:
        if target_hint:
            hint = target_hint.lower()
            for w in self.screen_guard.list_visible_windows(limit=25):
                if self._is_lumo_self_window(w):
                    continue
                if hint in (w.process_name or "").lower() or hint in (w.title or "").lower():
                    return w
            return None

        fg = self.screen_guard.get_foreground_window()
        if fg and not self._is_lumo_self_window(fg):
            if manual:
                return fg
            return fg

        # 手动点“立即分析”时，前台很可能是 Lumo 自身窗口 -> 优先选切到 Lumo 前刚刚在看的工作窗口！
        if manual:
            if self._last_focus_win is not None:
                # 校验该窗口仍然存在且未最小化
                for w in self.screen_guard.list_visible_windows(limit=25):
                    if w.hwnd == self._last_focus_win.hwnd and w.allowed:
                        return w
            for w in self.screen_guard.list_visible_windows(limit=20):
                if self._is_lumo_self_window(w):
                    continue
                if (w.process_name or "").lower() in AMBIENT_SELF_SKIP_PROCS:
                    continue
                if w.allowed:
                    return w
        return None

    def _tick_once(self, fg: Optional[WindowInfo] = None):
        # Stage 1: 隐私门控 + 焦点停留防抖
        if fg is None:
            fg = self.screen_guard.get_foreground_window()
        if fg is None or self._is_lumo_self_window(fg):
            return
        proc = (fg.process_name or "").lower()
        if proc in AMBIENT_SELF_SKIP_PROCS:
            return
        if not fg.allowed:
            return
        # 完全放行模式下，自动巡检仅关注办公/通讯/文档应用，避免把游戏或电影送去 OCR
        if self.screen_guard.allow_all and proc not in AMBIENT_FOCUS_PROCESSES:
            return

        now = time.time()
        wkey = f"{proc}::{fg.title[:60]}"
        if wkey != self._cur_win_key:
            self._cur_win_key = wkey
            self._cur_win_since = now
            return

        if (now - self._cur_win_since) < self.dwell_sec:
            return

        # 聊天软件（微信/QQ/飞书/钉钉）支持每 1.0s 高频轻抓变化（快速划过不同联系人也能全抓入队！）；
        # 其他文档/浏览器软件按配置的最小采样间隔节流（上限 2.5s 轻抓，无变化 0ms 跳过不入队）
        is_chat_app = proc in ("weixin.exe", "wechat.exe", "qq.exe", "feishu.exe", "lark.exe", "dingtalk.exe", "tim.exe")
        sample_gap = 1.0 if is_chat_app else min(2.5, max(1.0, self.interval_sec * 0.5))
        last_t = self._last_scan_ts.get(wkey, 0.0)
        if (now - last_t) < sample_gap:
            return
        self._last_scan_ts[wkey] = now

        # 15ms 轻抓 + 8x8 局部网格变化预检：只有真正出现新内容才入队，绝不浪费内存！
        pil_img = self.screen_guard.capture_window_pil(fg.rect, max_width=1920)
        if pil_img is None:
            return
        thumb = _compute_thumb_vec(pil_img, proc=proc)
        if thumb is not None:
            prev = self._last_thumb.get(wkey)
            changed, _bmax = _has_localized_change(prev, thumb)
            if not changed:
                return
            self._last_thumb[wkey] = thumb

        self._enqueue_frame(fg, pil_img, now)

    def _process_window(self, win: WindowInfo, force: bool = False, pre_captured_img: Any = None) -> Dict[str, Any]:
        t0 = time.time()
        proc = (win.process_name or "").lower()
        app_cn = PROC_FRIENDLY_NAME.get(proc, proc or "应用")
        wkey = f"{proc}::{win.title[:60]}"

        with self._lock:
            self._stats["scans_checked"] += 1
            self._stats["last_window"] = f"{app_cn} · {win.title[:28]}"
            self._stats["last_scan_time"] = time.strftime("%H:%M:%S")

        # Stage 1b: 优先复用生产者已经抓好的瞬间画面（防止消费者处理时用户早已切走微信窗口！）
        if pre_captured_img is not None:
            pil_img = pre_captured_img
        elif win.is_foreground:
            pil_img = self.screen_guard.capture_window_pil(win.rect, max_width=1920)
        elif force:
            import ctypes
            u32 = ctypes.windll.user32
            prev_hwnd = int(u32.GetForegroundWindow() or 0)
            pil_img = None
            try:
                u32.ShowWindow(win.hwnd, 9)  # SW_RESTORE if needed
                u32.SetForegroundWindow(win.hwnd)
                time.sleep(0.22)
                pil_img = self.screen_guard.capture_window_pil(win.rect, max_width=1920)
            except Exception:
                pil_img = self.screen_guard.capture_window_direct_pil(win.hwnd, win.rect, max_width=1920)
            finally:
                if prev_hwnd and prev_hwnd != win.hwnd:
                    try:
                        u32.SetForegroundWindow(prev_hwnd)
                    except Exception:
                        pass
        else:
            pil_img = self.screen_guard.capture_window_direct_pil(win.hwnd, win.rect, max_width=1920)
        thumb = _compute_thumb_vec(pil_img, proc=proc)
        if pre_captured_img is None:
            if not force and thumb is not None:
                prev = self._last_thumb.get(wkey)
                changed, bmax = _has_localized_change(prev, thumb)
                if not changed:
                    with self._lock:
                        self._stats["skipped_unchanged"] += 1
                        self._stats["last_status"] = f"巡检 {app_cn}（画面无新增变化，省流跳过）"
                    self._emit_snapshot()
                    return {"ok": True, "skipped": True, "reason": "画面无变化"}
            if thumb is not None:
                self._last_thumb[wkey] = thumb

        # Stage 2 & 3: 双模分流 — 「多模态整窗识图 (高准确)」 vs 「本地 OCR 传字 (极省流)」
        extract_mode = "UIA"
        extracted: Optional[Dict[str, Any]] = None
        vlm_fallback_to_ocr = False

        if self.vision_mode == "vision_vlm" and pil_img is not None:
            # Stage 2.5: 自动巡检先过「本地极速值班门卫」，过滤弹窗/古文/代码/无信号画面，有价值才升云端！
            if not force:
                should_up, gate_tag, gate_reason = self._edge_gate_check(win, proc, app_cn, pil_img)
                if not should_up:
                    with self._lock:
                        self._stats["skipped_unchanged"] += 1
                        self._stats["last_status"] = f"本地门卫拦截 {app_cn}（{gate_reason}，0云端消耗）"
                    self.log(f"[环境读屏][{gate_tag}] {app_cn}「{win.title[:18]}」→ {gate_reason}（0云端消耗）")
                    self._emit_snapshot()
                    return {"ok": True, "skipped": True, "reason": gate_reason}
            self._last_llm_ts = time.time()
            self.log(f"[环境读屏][VLM-识图] 门卫放行，正将 {app_cn}「{win.title[:18]}」整窗送入云端视觉精算…")
            extracted, vlm_err_kind = self._call_extract_vlm(app_cn, win.title, pil_img)
            if extracted is not None:
                extract_mode = "VLM-识图"
            elif vlm_err_kind == "unsupported_vision":
                self.log("[环境读屏] 当前所选模型不支持识图，本次自动回退本地 OCR 传字模式")
                vlm_fallback_to_ocr = True
            else:
                return {"ok": False, "error": "视觉大模型分析未返回有效 JSON（请确认所选模型支持识图及 API Key）"}

        if extracted is None and (self.vision_mode != "vision_vlm" or vlm_fallback_to_ocr):
            # Stage 2: UIA 无损直读 + 自绘文档/聊天软件强制走高清本地 GPU/CPU RapidOCR（绝不被 WPS 菜单栏欺骗！）
            raw_text = self.screen_guard._extract_uia_text(win.hwnd, max_nodes=120, max_chars=2400)
            lines = _clean_text_lines(raw_text)
            meaningful_len = sum(len(x) for x in lines)
            need_ocr = (proc in OCR_REQUIRED_PROCESSES) or (meaningful_len < 80)

            if need_ocr and pil_img is not None:
                cfg = self.get_cfg()
                prefer_gpu = bool(cfg.get("computer_gpu_ocr", False))
                ocr_lines = self._run_local_ocr(pil_img, prefer_gpu=prefer_gpu, proc=proc)
                if ocr_lines:
                    extract_mode = "GPU-OCR" if prefer_gpu else "CPU-OCR"
                    lines = _clean_text_lines("\n".join(ocr_lines))

            if not lines:
                return {"ok": True, "skipped": True, "reason": "未提取到有效文字"}

            # 行级 Diff 差分（保留高达 140 行，绝不在工具栏之后把文档正文截断！）
            prev_seen = set(self._seen_lines.get(wkey) or [])
            if force:
                new_lines = lines[:140]
            else:
                new_lines = [ln for ln in lines if ln not in prev_seen][:120]

            # 更新滚动已见行缓存
            merged_seen = list(dict.fromkeys((self._seen_lines.get(wkey) or [])[-200:] + lines))[-300:]
            self._seen_lines[wkey] = merged_seen

            diff_text = redact_sensitive_text("\n".join(new_lines))
            if len(re.sub(r"\s+", "", diff_text)) < 8:
                with self._lock:
                    self._stats["skipped_unchanged"] += 1
                    self._stats["last_status"] = f"巡检 {app_cn}（文字无新增，省流跳过）"
                self._emit_snapshot()
                return {"ok": True, "skipped": True, "reason": "无新增文本内容"}

            # 把实际提取到的正文样本记入日志，透明可审计
            longest = sorted(new_lines, key=len, reverse=True)[:2]
            sample_preview = " / ".join(longest)[:60]
            self.log(f"[环境读屏][{extract_mode}] 读取 {app_cn}「{win.title[:18]}」({len(new_lines)}行) 例:「{sample_preview}」")

            # Stage 3: 轻量纯文本 LLM 结构化抽取
            self._last_llm_ts = time.time()
            extracted = self._call_extract_llm(app_cn, win.title, diff_text[:3400])
            if not extracted:
                return {"ok": False, "error": "大模型抽取未返回有效 JSON（请确认 AI 配置与 API Key）"}

        with self._lock:
            self._stats["llm_calls"] += 1

        if not extracted.get("worth", False):
            elapsed = int((time.time() - t0) * 1000)
            peer_tag = str(extracted.get("source_peer") or win.title[:18]).strip()
            reason_s = str(extracted.get("summary") or "无新增待办/记忆").strip()[:36]
            self.log(f"[环境读屏][{extract_mode} {elapsed}ms] {app_cn}「{peer_tag}」→ {reason_s}")
            with self._lock:
                self._stats["last_status"] = f"已扫描 {app_cn}·{peer_tag}（{extract_mode} · {reason_s}，{elapsed}ms）"
            self._emit_snapshot()
            return {"ok": True, "worth": False, "mode": extract_mode, "elapsed_ms": elapsed, "summary": reason_s}

        # Stage 4: 去重写入记忆星图 + 日程改期检测与分流
        summary = str(extracted.get("summary") or "").strip()[:48]
        source_peer = str(extracted.get("source_peer") or "").strip()[:36]
        effective_title = source_peer or win.title[:36]
        saved_mems = []
        created_props = []
        auto_rems = []

        if self.auto_memory:
            for m in (extracted.get("memories") or [])[:4]:
                if not isinstance(m, dict):
                    continue
                content = str(m.get("content") or "").strip()
                if len(content) < 5:
                    continue
                cat = str(m.get("category") or "note").strip()
                if cat not in ("preference", "fact", "schedule", "project", "person", "note"):
                    cat = "note"
                imp = max(1, min(5, int(m.get("importance") or 3)))
                # 语义去重：已有高度相似记忆则不重复写入
                dups = self.memory_store.recall(content, top_k=2, min_score=0.68)
                if dups:
                    continue
                node = self.memory_store.add_memory(
                    content=content,
                    category=cat,
                    tags=[app_cn, "环境感知"],
                    importance=imp,
                )
                saved_mems.append({"id": node.id, "content": node.content, "category": node.category})
                with self._lock:
                    self._stats["memories_saved"] += 1

        now_dt = datetime.datetime.now()
        for r in (extracted.get("reminders") or [])[:3]:
            if not isinstance(r, dict):
                continue
            r_content = str(r.get("content") or "").strip()
            if len(r_content) < 3:
                continue
            anchor_s = str(r.get("msg_sent_anchor") or "").strip()
            rel_expr = str(r.get("relative_time_expr") or "").strip()
            due_ts, anchor_note = _resolve_anchored_due_at(
                now_dt,
                anchor_str=anchor_s,
                rel_expr=rel_expr,
                model_due_iso=str(r.get("due_iso") or ""),
                fallback_text=r_content,
            )
            if not due_ts:
                continue
            if anchor_note:
                self.log(f"[环境读屏][日期锚定复核] {anchor_note}")
            rep = str(r.get("repeat_rule") or "once")
            if rep not in ("once", "daily", "weekly"):
                rep = "once"
            conf = float(r.get("confidence") or 0.8)

            # 冲突与改期合并检测
            match_state, exist_rem = self._check_existing_reminder(r_content, due_ts)
            if match_state == "duplicate":
                continue

            if self.reminder_mode == "auto" and conf >= 0.75:
                # 若本次扫描或星图里已存在同主题记忆，建提醒时不再重复插第二颗星（link_memory=False）
                has_sim_star = bool(self.memory_store.recall(r_content, top_k=1, min_score=0.42))
                if match_state == "reschedule" and exist_rem is not None:
                    rem = self.memory_store.update_reminder(exist_rem.id, due_at=due_ts, content=r_content, repeat_rule=rep)
                else:
                    rem = self.memory_store.add_reminder(r_content, due_ts, repeat_rule=rep, link_memory=(not has_sim_star))
                if rem:
                    auto_rems.append({"id": rem.id, "content": rem.content, "due_str": rem.due_str()})
                    with self._lock:
                        self._stats["reminders_auto_added"] += 1
            else:
                prop = ReminderProposal(
                    id=uuid.uuid4().hex[:8],
                    content=r_content,
                    due_at=due_ts,
                    due_str=_fmt_due_str(due_ts),
                    repeat_rule=rep,
                    source_app=app_cn,
                    source_title=effective_title,
                    confidence=conf,
                    action="reschedule" if (match_state == "reschedule" and exist_rem) else "create",
                    existing_reminder_id=exist_rem.id if exist_rem else None,
                    old_due_str=exist_rem.due_str() if exist_rem else "",
                )
                if not self._is_duplicate_proposal(prop):
                    with self._lock:
                        self._proposals.insert(0, prop)
                        self._proposals = self._proposals[:20]
                        self._stats["reminders_proposed"] += 1
                        created_props.append(prop.to_dict())

        elapsed = int((time.time() - t0) * 1000)
        if saved_mems or created_props or auto_rems:
            parts = []
            if saved_mems:
                parts.append(f"记入 {len(saved_mems)} 条星图记忆")
            if created_props:
                parts.append(f"发现 {len(created_props)} 条待确认日程")
            if auto_rems:
                parts.append(f"自动加入 {len(auto_rems)} 条提醒")
            detail = f"{summary + ' · ' if summary else ''}{'，'.join(parts)}"
            self.log(f"[环境读屏][{extract_mode} {elapsed}ms] {app_cn}「{effective_title[:22]}」→ {detail}")
            self._record_activity("captured", app_cn, effective_title, detail)

            # 记录离座简报
            if self.is_away_fn():
                with self._lock:
                    self._away_digest.append({
                        "time": time.strftime("%H:%M"),
                        "app": app_cn,
                        "summary": detail,
                    })
                    self._away_digest = self._away_digest[-12:]

            if saved_mems or auto_rems:
                self.on_event("memory_changed", {})

            # 轻提示事件（隐私优先渐进式语音提示：只说模糊引子防止身旁有人泄密，完整详情存入隐藏上下文供用户随时追问）
            if created_props or auto_rems:
                is_auto = (not created_props) and bool(auto_rems)
                first_txt = (created_props[0]["content"] if created_props else auto_rems[0]["content"])
                first_due = (created_props[0]["due_str"] if created_props else auto_rems[0]["due_str"])
                self.on_event("toast", {
                    "title": f"✨ Lumo 发现新日程（来自 {app_cn}）",
                    "message": f"{first_due} · {first_txt}",
                })
                if self.voice_nudge and (time.time() - self._last_nudge_ts) > 60.0:
                    self._last_nudge_ts = time.time()
                    spoken_nudge, detail_ctx = self._build_discreet_nudge(
                        app_cn=app_cn,
                        win_title=effective_title,
                        due_str=first_due,
                        content=first_txt,
                        summary=summary,
                        auto_added=is_auto,
                    )
                    self.on_event("ambient_nudge_voice", {
                        "text": spoken_nudge,
                        "context_note": detail_ctx,
                    })
        else:
            self.log(f"[环境读屏][{extract_mode} {elapsed}ms] {app_cn}「{effective_title[:22]}」→ 已识别但已在日程/记忆列表中，自动去重跳过")

        with self._lock:
            self._stats["last_status"] = f"上次分析 {app_cn}·{effective_title[:16]} ({extract_mode} · {elapsed}ms)"
        self._emit_snapshot()

        return {
            "ok": True,
            "worth": True,
            "mode": extract_mode,
            "elapsed_ms": elapsed,
            "app": app_cn,
            "title": win.title[:48],
            "summary": summary,
            "memories": saved_mems,
            "proposals": created_props,
            "auto_reminders": auto_rems,
        }

    def _run_local_ocr(self, pil_img, prefer_gpu: bool = False, proc: str = "") -> List[str]:
        engine = _get_ocr_engine(prefer_gpu=prefer_gpu)
        if engine is None:
            return []
        try:
            # 办公文档（WPS/Word/Excel/PPT）裁掉顶部 11% Ribbon 菜单；
            # 聊天软件（微信/QQ/飞书/钉钉）裁掉左侧 25% 会话列表栏与底部 12% 输入工具栏，
            # 只保留当前打开的右侧聊天主窗口（顶部联系人名 + 聊天消息），彻底杜绝把别的群名张冠李戴！
            img_rgb = pil_img.convert("RGB")
            w_img, h_img = img_rgb.size
            if proc in ("wps.exe", "wpsoffice.exe", "winword.exe", "et.exe", "wpp.exe") and h_img > 400:
                img_rgb = img_rgb.crop((0, int(h_img * 0.11), w_img, int(h_img * 0.96)))
            elif proc in ("weixin.exe", "wechat.exe", "qq.exe", "feishu.exe", "lark.exe", "dingtalk.exe", "tim.exe") and w_img > 560 and h_img > 360:
                img_rgb = img_rgb.crop((int(w_img * 0.23), 0, w_img, int(h_img * 0.88)))
            arr = np.asarray(img_rgb)
            result, _ = engine(arr)
            if not result:
                return []
            # 按视觉 Y 坐标从上到下排序，还原阅读顺序
            items = []
            for row in result:
                if not row or len(row) < 2:
                    continue
                box, txt = row[0], str(row[1] or "").strip()
                conf = float(row[2]) if len(row) > 2 else 1.0
                if conf < 0.50 or len(txt) < 2:
                    continue
                y = float(box[0][1]) if box and len(box) >= 1 else 0.0
                x = float(box[0][0]) if box and len(box) >= 1 else 0.0
                items.append((int(y // 20), int(x), txt))
            items.sort()
            return [t for _, _, t in items]
        except Exception:
            return []

    def _check_existing_reminder(self, content: str, due_ts: float) -> Tuple[str, Optional[Any]]:
        """返回 ('new'|'duplicate'|'reschedule', matched_reminder)。
        同时结合语义向量相似度与核心中文短语（如“学生评教”“实习动员会”）重叠度，
        确保正式通知给出更准确截止日期时能精准匹配已有提醒并自动改期覆盖。
        """
        pending = self.memory_store.list_reminders(status="pending", limit=40)
        if not pending:
            return "new", None
        q_vec = compute_text_embedding(content)
        _strip_re = re.compile(r"[\s，。！？,.!?（）()【】\[\]：:0-9\-/年月日点分时]+|按时|记得|参加|完成|进行|提交|截止|通知|工作|安排|提醒")
        q_clean = _strip_re.sub("", content or "")
        q_grams = {q_clean[i:i + 2] for i in range(max(0, len(q_clean) - 1))} if len(q_clean) >= 2 else set()
        best_rem = None
        best_score = 0.0
        for r in pending:
            sim = float(np.dot(q_vec, compute_text_embedding(r.content)))
            r_clean = _strip_re.sub("", r.content or "")
            r_grams = {r_clean[i:i + 2] for i in range(max(0, len(r_clean) - 1))} if len(r_clean) >= 2 else set()
            overlap = 0.0
            shared = len(q_grams & r_grams)
            if q_grams and r_grams:
                min_sz = max(1, min(len(q_grams), len(r_grams)))
                overlap = shared / min_sz
            score = max(sim, overlap * 0.92 if shared >= 3 else 0.0)
            if score > best_score:
                best_score = score
                best_rem = r
        if best_rem is not None and best_score >= 0.48:
            if abs(best_rem.due_at - due_ts) <= 180.0:
                return "duplicate", best_rem
            return "reschedule", best_rem
        return "new", None

    def _record_activity(self, kind: str, app: str, title: str, detail: str):
        with self._lock:
            self._activities.append({
                "time": time.strftime("%H:%M:%S"),
                "kind": kind,
                "app": app,
                "title": title,
                "detail": detail,
            })
            if len(self._activities) > 60:
                self._activities = self._activities[-60:]

    def _detect_local_gate_endpoint(self) -> Tuple[str, str, str]:
        """每 60s 轻量探测一次本机本地模型服务，严格尊重用户自选引擎（auto / lmstudio / ollama / custom）。
        返回 (base_url, model_name, vendor_label)，未运行则返回 ("", "", "")。
        """
        cfg = self.get_cfg()
        eng = str(cfg.get("computer_local_engine") or "auto").strip().lower()
        custom_url = str(cfg.get("computer_local_vlm_url") or "").strip().rstrip("/")
        cache_sig = f"{eng}|{custom_url}"
        now = time.time()
        if now - self._edge_ollama_probe_ts < 60.0 and getattr(self, "_edge_probe_sig", "") == cache_sig:
            return self._edge_local_url, self._edge_ollama_model, self._edge_local_vendor
        self._edge_ollama_probe_ts = now
        self._edge_probe_sig = cache_sig
        self._edge_local_url, self._edge_ollama_model, self._edge_local_vendor = "", "", ""

        def _pick_light_model(names: List[str]) -> str:
            valid = [
                m for m in names
                if m and not any(ek in m.lower() for ek in ("embed", "bge-", "nomic-", "rerank"))
            ]
            if not valid:
                return ""
            for pref in ("qwen2.5-3b", "qwen2.5:3b", "qwen3-4b", "qwen3:4b", "qwen2.5-1.5b", "qwen2.5:1.5b", "qwen3-1.7b", "llama-3.2-3b", "gemma-3-4b", "3b", "4b", "7b"):
                for m in valid:
                    if pref in m.lower():
                        return m
            return valid[0]

        def _try_openai(base_u: str, vendor: str) -> bool:
            u = base_u.strip().rstrip("/")
            if not u:
                return False
            if not u.endswith("/v1"):
                u = f"{u}/v1"
            try:
                r = requests.get(f"{u}/models", timeout=0.55)
                if r.status_code == 200:
                    names = [str(it.get("id") or "").strip() for it in (r.json().get("data") or [])]
                    picked = _pick_light_model(names)
                    if picked:
                        self._edge_local_url = u
                        self._edge_ollama_model = picked
                        self._edge_local_vendor = vendor
                        return True
            except Exception:
                pass
            return False

        def _try_ollama(base_u: str) -> bool:
            base = (base_u or "http://127.0.0.1:11434").strip().rstrip("/")
            if base.endswith("/v1"):
                base = base[:-3]
            try:
                resp = requests.get(f"{base}/api/tags", timeout=0.55)
                if resp.status_code == 200:
                    names = [str(m.get("name") or "").strip() for m in (resp.json().get("models") or [])]
                    picked = _pick_light_model(names)
                    if picked:
                        self._edge_local_url = f"{base}/v1"
                        self._edge_ollama_model = picked
                        self._edge_local_vendor = "Ollama"
                        return True
            except Exception:
                pass
            return False

        if eng == "lmstudio":
            _try_openai("http://127.0.0.1:1234/v1", "LM Studio")
        elif eng == "ollama":
            _try_ollama("http://127.0.0.1:11434")
        elif eng == "custom":
            if custom_url:
                if not _try_openai(custom_url, "自定义本地服务"):
                    _try_ollama(custom_url)
        else:
            if not _try_openai("http://127.0.0.1:1234/v1", "LM Studio"):
                if not _try_ollama("http://127.0.0.1:11434"):
                    if custom_url and "1234" not in custom_url and "11434" not in custom_url:
                        _try_openai(custom_url, "自定义本地服务")

        return self._edge_local_url, self._edge_ollama_model, self._edge_local_vendor

    def _detect_local_ollama_gate_model(self) -> str:
        """向下兼容旧测试调用名。"""
        _u, m, _v = self._detect_local_gate_endpoint()
        return m

    def _edge_gate_check(self, win: WindowInfo, proc: str, app_cn: str, pil_img) -> Tuple[bool, str, str]:
        """Stage 2.5 本地极速值班门卫（Edge Gate）：
        在把高清整窗截图上传云端 VLM 之前，先在本地低成本判断这一页是否值得上云：
        - 第 1 层（0ms）：跳过另存为/保存确认/登录界面/空标题等无价值系统临时窗；
        - 第 2 层（本地快扫文本 + 本机 Ollama 3B 门卫或零算力信号正则）：
          过滤纯闲聊、写古文/刷代码、文件列表等无日程无通知画面；
          纯图片无字画面保守放行（ESCALATE），宁可多放 1 条绝不漏真日程！
        返回 (should_escalate, gate_tag, reason)
        """
        t_low = (win.title or "").strip().lower()
        if t_low in _EDGE_SKIP_TITLES or any(k in t_low for k in ("另存为", "是否保存文档", "qq登录界面", "保存文件")):
            return False, "本地门卫·标题跳过", f"临时对话框/登录页「{win.title[:16]}」"
        if not t_low and proc not in ("weixin.exe", "wechat.exe", "feishu.exe", "lark.exe", "dingtalk.exe"):
            return False, "本地门卫·标题跳过", "无标题过渡窗口"
        if proc in ("wps.exe", "wpsoffice.exe") and t_low == "wps office":
            return False, "本地门卫·标题跳过", "WPS首页文件列表"

        raw_txt = self.screen_guard._extract_uia_text(win.hwnd, max_nodes=80, max_chars=1400)
        lines = _clean_text_lines(raw_txt)
        if (proc in OCR_REQUIRED_PROCESSES or sum(len(x) for x in lines) < 40) and pil_img is not None:
            cfg = self.get_cfg()
            prefer_gpu = bool(cfg.get("computer_gpu_ocr", False))
            ocr_lines = self._run_local_ocr(pil_img, prefer_gpu=prefer_gpu, proc=proc)
            if ocr_lines:
                lines = _clean_text_lines("\n".join(ocr_lines))

        joined = "\n".join(lines[:60])
        clean_len = len(re.sub(r"\s+", "", joined))
        if clean_len < 12:
            if proc in ("weixin.exe", "wechat.exe", "qq.exe", "feishu.exe", "lark.exe", "dingtalk.exe"):
                return True, "本地门卫·放行", "聊天区含图片/短内容，交云端看图"
            return False, "本地门卫·空页跳过", "页面几乎无文字内容"

        has_signal = bool(_EDGE_SIGNAL_RE.search(joined))
        if not has_signal:
            local_url, local_m, local_vendor = self._detect_local_gate_endpoint()
            if local_url and local_m:
                try:
                    r = requests.post(
                        f"{local_url}/chat/completions",
                        headers={"Content-Type": "application/json", "Authorization": "Bearer lm-studio"},
                        json={
                            "model": local_m,
                            "temperature": 0.0,
                            "max_tokens": 12,
                            "messages": [
                                {
                                    "role": "system",
                                    "content": (
                                        "你是极速门卫。判断屏幕文字里是否有需要记入日程/提醒/重要人际事实/通知待办的内容。"
                                        "纯闲聊、写文章、古文、代码、菜单列表输出 SKIP；有明确待办/会议/通知/重要信息输出 ESCALATE。"
                                        "只输出 SKIP 或 ESCALATE。"
                                    ),
                                },
                                {"role": "user", "content": f"软件:{app_cn} 标题:{win.title[:30]}\n文字:\n{joined[:800]}"},
                            ],
                        },
                        timeout=2.2,
                    )
                    if r.status_code == 200:
                        ans = (((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip().upper()
                        if "ESCALATE" in ans:
                            return True, f"本地{local_vendor}({local_m[:18]})·放行", "本地小模型判定有重要信息"
                        return False, f"本地{local_vendor}({local_m[:18]})·跳过", "本地小模型判定无需上云"
                except Exception:
                    pass
            return False, "本地门卫·信号过滤", "无日程/时间/通知信号"

        return True, "本地门卫·放行", "命中日程/通知信号，升云端精算"

    def _resolve_extract_llm_cfg(self) -> Tuple[str, str, str, bool]:
        """解析环境读屏后台分析模型：
        - 选了本地 Ollama -> 无需 Key，直接离线走本地 Ollama（解耦）
        - 填了独立 API Key -> 按所选独立供应商与模型解耦调用（例如免费 glm-4.6-flash / glm-4-flash）
        - 未填独立 Key 或清空 -> 自动无感回退使用主聊天模型！
        返回 (base_url, api_key, model, is_decoupled)
        """
        cfg = self.get_cfg()
        amb_preset = str(cfg.get("ambient_ai_preset") or "").strip()
        amb_model = str(cfg.get("ambient_ai_model") or "").strip()
        amb_key = str(cfg.get("ambient_ai_api_key") or "").strip()

        is_ollama = ("ollama" in amb_preset.lower())
        if amb_preset and (is_ollama or amb_key):
            p = AI_PRESETS.get(amb_preset) or {}
            b_url = str(p.get("base_url") or ("http://127.0.0.1:11434/v1" if is_ollama else cfg.get("ai_base_url") or "")).strip().rstrip("/")
            if is_ollama:
                mdl = amb_model or "qwen2.5:3b"
                return b_url, (amb_key or "ollama"), mdl, True
            default_m = "glm-4.6-flash" if "智谱" in amb_preset else str(p.get("model") or cfg.get("ai_model") or "")
            mdl = amb_model or default_m
            if b_url and mdl:
                return b_url, amb_key, mdl, True

        # 默认回退主聊天模型
        return (
            str(cfg.get("ai_base_url") or "").strip().rstrip("/"),
            str(cfg.get("ai_api_key") or "").strip(),
            str(cfg.get("ai_model") or "").strip(),
            False,
        )

    def _call_extract_llm(self, app_cn: str, title: str, diff_text: str) -> Optional[Dict[str, Any]]:
        base_url, api_key, model, is_decoupled = self._resolve_extract_llm_cfg()
        if not base_url or not model:
            return None
        with self._lock:
            self._stats["active_model"] = f"{'独立解耦' if is_decoupled else '跟随主模型'} ({model})"

        now = datetime.datetime.now()
        now_str = f"{now.strftime('%Y-%m-%d %H:%M')} ({_WEEKDAY_CN[now.weekday()]})"
        sys_prompt = (
            "你是 Lumo（咯莫）的后台环境读屏记忆引擎。你将收到用户授权窗口中最新出现的文字（已脱敏）。\n"
            "请判断其中是否包含**真正值得长期记住的事实/文档要点**，或**明确带有时间点的日程/会议/截止日期(DDL)/待办任务**。\n"
            "严格原则：\n"
            "1. 闲聊、表情包、界面菜单词、代码语法碎片、无明确价值的普通浏览 -> 返回 {\"worth\": false}。\n"
            "2. 只提取高价值信息，语言凝练（每条 <= 35 字），不要编造任何未出现的时间或人名。\n"
            "3. **严禁重复**：已经放进 `reminders` 的明确会议/日程，**不要**再重复写进 `memories`；`memories` 只存没有闹钟时间的长期事实、偏好、人际或文档核心结论。\n"
            "4. 若文本或聊天记录中出现消息发送日期与相对时间（例如昨天发的“后天开会”），请同时填入 `msg_sent_anchor`（如“昨天”/“12月15日”/“今天”）与 `relative_time_expr`（如“后天早上9点”），并以消息发送日为基准换算精确 `YYYY-MM-DD HH:MM` 写入 `due_iso`。\n"
            "5. 必须只输出合法 JSON，禁止任何额外解释或 markdown 之外的废话：\n"
            "{\"worth\": true/false, \"summary\": \"<=24字摘要\", "
            "\"memories\": [{\"content\": \"要点\", \"category\": \"project|fact|preference|person|note\", \"importance\": 3}], "
            "\"reminders\": [{\"content\": \"任务/会议内容\", \"msg_sent_anchor\": \"今天/昨天/MM月DD日\", \"relative_time_expr\": \"原文时间词如后天早上9点\", \"due_iso\": \"YYYY-MM-DD HH:MM\", \"repeat_rule\": \"once|daily|weekly\", \"confidence\": 0.9}]}"
        )
        user_prompt = (
            f"当前时间：{now_str}\n"
            f"来源软件：{app_cn}\n"
            f"窗口标题：{title[:80]}\n"
            f"新增屏幕文字：\n{diff_text}"
        )
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload = {
            "model": model,
            "temperature": 0.1,
            "max_tokens": 450,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if "deepseek" in base_url.lower() or model.lower().startswith("deepseek"):
            payload["thinking"] = {"type": "disabled"}
        try:
            url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
            resp = requests.post(url, headers=headers, json=payload, timeout=20)
            if resp.status_code != 200:
                self.log(f"[环境读屏] LLM 抽取返回 HTTP {resp.status_code}")
                return None
            data = resp.json()
            txt = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
            return _extract_json_object(txt)
        except Exception as e:
            self.log(f"[环境读屏] LLM 抽取调用失败: {e}")
            return None

    def _call_extract_vlm(self, app_cn: str, title: str, pil_img) -> Tuple[Optional[Dict[str, Any]], str]:
        """多模态整窗视觉分析：直接将变化后的授权窗口清晰截图发给视觉大模型，
        全局理解聊天双方气泡（左=对方 / 右=自己）、顶部群名/联系人、文档排版与准确时间，彻底摆脱本地 OCR 错字与排版丢失。
        返回 (parsed_json_or_None, err_kind)
        """
        base_url, api_key, model, is_decoupled = self._resolve_extract_llm_cfg()
        if not base_url or not model:
            return None, "no_cfg"
        with self._lock:
            self._stats["active_model"] = f"{'独立解耦' if is_decoupled else '跟随主模型'} ({model})"

        # 保留 1680px 高清 JPEG (quality=88, ~120-200KB)，确保 2K 屏下 10pt 中文（如“后天/明天”“蒋/高”）清晰锐利
        try:
            img = pil_img.convert("RGB")
            w, h = img.size
            if w > 1680:
                nh = max(1, int(h * (1680.0 / w)))
                img = img.resize((1680, nh))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=88, optimize=True)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception as e:
            self.log(f"[环境读屏] 截图编码失败: {e}")
            return None, "encode_err"

        now = datetime.datetime.now()
        now_str = f"{now.strftime('%Y-%m-%d %H:%M')} ({_WEEKDAY_CN[now.weekday()]})"
        d_tom = (now + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        d_day2 = (now + datetime.timedelta(days=2)).strftime("%Y-%m-%d")
        # 收集已存在的待确认日程与提醒，喂给 VLM 做上下文感知去重
        existing_lines: List[str] = []
        try:
            with self._lock:
                for p in self._proposals[:6]:
                    existing_lines.append(f"- [待确认] {p.due_str} · {p.content} (来源:{p.source_title or p.source_app})")
            if self.memory_store is not None:
                for r in self.memory_store.list_reminders(status="pending", limit=6):
                    existing_lines.append(f"- [已设提醒] {r.due_str()} · {r.content}")
        except Exception:
            pass
        existing_block = (
            "\n【以下日程已在用户列表里】\n"
            "- 如果截图里的日程与下列某条是同一件事、且日期/时间一致 -> 请直接忽略不要重复输出；\n"
            "- **重要（改期/正式通知更新）**：如果当前截图（尤其是正式通知文档/群公告/新消息）对下列某件事给出了**更准确的截止日期、具体时间范围或改期时间**（例如原提醒是 12-25，而正式通知明确评教时间为 12.16 至 1.8，截止 2027-01-08），**必须正常输出更新后的 reminder**（保持核心事项名一致如“按时完成学生评教”，写入新的精确 `due_iso`），系统会自动将其改期覆盖！\n"
            + "\n".join(existing_lines)
        ) if existing_lines else ""

        sys_prompt = (
            "你是 Lumo（咯莫）的多模态视觉环境读屏引擎。你将看到一张用户授权窗口的完整截图。\n"
            "请结合**完整页面排版与上下文**精准判断是否有值得沉淀的长期记忆，或明确带时间点的日程/会议/DDL/待办：\n"
            "【核心视觉判断准则】\n"
            "1. **聊天软件（微信/QQ/飞书/钉钉）**：\n"
            "   - 只看**右侧当前正在打开的主聊天窗口**！顶部栏文字是当前聊天对象/群名（写入 `source_peer`），**严禁**把左侧未读会话列表里的其他群聊错当成当前消息来源！\n"
            "   - 分清左右气泡：左侧白色气泡=对方发来的消息，右侧绿色/蓝色气泡=用户自己发出的消息。\n"
            "   - **测试消息也要如实提取**：即使用户正在和朋友测试功能（例如出现“测试待办”“发一句…给我”等字样），只要画面中确实出现了明确的未来会议/日程/时间安排（如“后天早上9点记得开会”），也必须正常提取出来，绝不能因怀疑是测试而返回 worth=false！\n"
            "2. **文档/网页（WPS/Word/浏览器/笔记）**：聚焦正文内容与标题，忽略顶部菜单工具栏。\n"
            "3. **严禁重复与编造**：\n"
            "   - 同一件事只输出 **1 条** reminder，绝不要把“后天早上9点开会”再拆出第二条“今天早上9点开会”！\n"
            "   - 已经放进 `reminders` 的明确会议/日程，**不要**再重复写进 `memories`。\n"
            "   - 纯表情包、无时间无要点的随口闲聊（如“哈哈/对哦/棒棒”） -> 返回 {\"worth\": false, \"source_peer\": \"当前聊天对象\", \"summary\": \"纯闲聊无待办\"}。\n"
            f"4. **消息小日期锚定 + 精确换算日期（极其重要！）**：\n"
            f"   - 当前看屏幕的时间是 {now_str}（明天={d_tom}，后天={d_day2}）。\n"
            f"   - 在微信/QQ/飞书聊天中，务必先查看目标气泡**上方最近的灰色时间分隔条**（例如「昨天 23:35」「前天 14:20」「星期一 16:07」「12月15日」「00:47」），把它原样写入 `msg_sent_anchor`（若无上方日期或仅显示时分则填「今天」），并把消息原文里的相对时间词写入 `relative_time_expr`（如「后天早上9点」）。\n"
            f"   - **相对时间必须以 `msg_sent_anchor`（发消息那天）为基准推算**！例如今天是12月17日，如果消息上方写着「昨天」，消息里说「后天开会」，那么后天 = 12月16日 + 2天 = 12月18日（明天），绝不能错算成12月19日！\n"
            "5. 只输出合法 JSON（禁止额外解释）：\n"
            "{\"worth\": true/false, \"source_peer\": \"当前聊天联系人/群名或文档标题\", \"summary\": \"<=24字摘要\", "
            "\"memories\": [{\"content\": \"要点\", \"category\": \"project|fact|preference|person|note\", \"importance\": 3}], "
            "\"reminders\": [{\"content\": \"清晰具体的事项名称\", \"msg_sent_anchor\": \"气泡上方小日期如昨天 23:35或今天\", \"relative_time_expr\": \"原文时间词如后天早上9点\", \"due_iso\": \"YYYY-MM-DD HH:MM\", \"repeat_rule\": \"once|daily|weekly\", \"confidence\": 0.92}]}"
            + existing_block
        )
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": model,
            "temperature": 0.1,
            "max_tokens": 520,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": f"当前时间：{now_str}\n来源软件：{app_cn}\n窗口标题：{title[:80]}\n请基于下方完整窗口截图做全局理解并提取 JSON：",
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                        },
                    ],
                },
            ],
        }
        if "deepseek" in base_url.lower() or model.lower().startswith("deepseek"):
            payload["thinking"] = {"type": "disabled"}

        try:
            url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
            resp = requests.post(url, headers=headers, json=payload, timeout=30)
            if resp.status_code in (400, 404, 415, 422):
                err_txt = (resp.text or "")[:200].lower()
                if any(k in err_txt for k in ("image", "vision", "multimodal", "unsupported", "invalid_request", "content")):
                    return None, "unsupported_vision"
                self.log(f"[环境读屏][VLM] 返回 HTTP {resp.status_code}: {err_txt[:100]}")
                return None, "http_err"
            if resp.status_code != 200:
                self.log(f"[环境读屏][VLM] 返回 HTTP {resp.status_code}")
                return None, "http_err"
            data = resp.json()
            txt = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
            obj = _extract_json_object(txt)
            if obj is None:
                self.log(f"[环境读屏][VLM] 未解析到有效 JSON: {txt[:100]}")
                return None, "parse_err"
            return obj, ""
        except Exception as e:
            self.log(f"[环境读屏][VLM] 视觉调用失败: {e}")
            return None, "net_err"
