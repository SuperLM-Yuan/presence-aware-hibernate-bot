# -*- coding: utf-8 -*-
"""
Lumo (哦莫) v2.0 公共大脑 — 本地记忆星图 (Memory Graph) + 定时提醒引擎 (Reminder Scheduler)

核心特性：
  1. 100% 本地 SQLite 持久化（pc_controller/lumo_memory.db，已列入 .gitignore，隐私绝不出机）
  2. 轻量 CPU 语义向量检索（256 维归一化中文字符 1-gram/2-gram 哈希特征 + 关键词加权），
     零额外重量级依赖，普通无独显轻薄本 <2ms 毫秒级召回
  3. 自动构建记忆节点与关联边（同分类/共享标签/高语义相似度自动连线），支持前端星图可视化
  4. 自然中文定时提醒解析（支持“10分钟后”、“半小时后”、“今天下午3点半”、“明天早上8点”、“每天23:00”）
  5. 独立后台守护调度器：到点自动触发回调（播报到机器人扬声器 + 桌面弹窗提醒 + 重复日程自动滚期）
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np


MEMORY_CATEGORIES = {
    "preference": ("偏好习惯", "#38bdf8"),
    "fact": ("个人事实", "#34d399"),
    "schedule": ("日程提醒", "#fbbf24"),
    "project": ("项目学习", "#a78bfa"),
    "person": ("人际关系", "#f472b6"),
    "note": ("随手备忘", "#94a3b8"),
}

_EMBED_DIM = 256


def _normalize_text(text: str) -> str:
    return re.sub(r"[\s,，。！？!?;；、:：“”\"'（）()【】\[\]<>《》]+", "", (text or "").lower())


def compute_text_embedding(text: str) -> np.ndarray:
    """轻量纯 CPU 语义向量：融合中文单字、双字词组与英文单词哈希，L2 归一化。"""
    vec = np.zeros(_EMBED_DIM, dtype=np.float32)
    clean = _normalize_text(text)
    if not clean:
        return vec

    tokens: List[Tuple[str, float]] = []
    # 英文/数字词权重更高
    for w in re.findall(r"[a-z0-9_]{2,}", (text or "").lower()):
        tokens.append(("w:" + w, 1.8))
    # 中文字符 1-gram & 2-gram & 3-gram
    for i, ch in enumerate(clean):
        tokens.append(("c1:" + ch, 0.7))
        if i + 1 < len(clean):
            tokens.append(("c2:" + clean[i:i + 2], 1.5))
        if i + 2 < len(clean):
            tokens.append(("c3:" + clean[i:i + 3], 1.1))

    for tok, weight in tokens:
        h = hashlib.blake2b(tok.encode("utf-8"), digest_size=4).digest()
        val = int.from_bytes(h, "little")
        idx = val % _EMBED_DIM
        sign = 1.0 if ((val >> 8) & 1) == 0 else -1.0
        vec[idx] += sign * weight

    norm = float(np.linalg.norm(vec))
    if norm > 1e-8:
        vec /= norm
    return vec


def _vec_to_blob(vec: np.ndarray) -> bytes:
    return vec.astype(np.float32).tobytes()


def _blob_to_vec(blob: Optional[bytes]) -> np.ndarray:
    if not blob:
        return np.zeros(_EMBED_DIM, dtype=np.float32)
    return np.frombuffer(blob, dtype=np.float32)


def _auto_infer_category(text: str) -> str:
    t = text or ""
    if any(k in t for k in ("喜欢", "爱喝", "爱吃", "讨厌", "习惯", "偏好", "常用", "过敏")):
        return "preference"
    if any(k in t for k in ("提醒", "会议", "开会", "截止", "考试", "面试", "航班", "高铁", "ddl", "DDL")):
        return "schedule"
    if any(k in t for k in ("项目", "代码", "开发", "硬件", "机器人", "Lumo", "哦莫", "论文", "作业", "课程", "模型")):
        return "project"
    if any(k in t for k in ("朋友", "舍友", "同学", "老师", "爸", "妈", "同事", "老板", "女友", "男友")):
        return "person"
    if any(k in t for k in ("我叫", "我是", "生日", "住在", "专业", "手机", "电脑", "显卡", "密码")):
        return "fact"
    return "note"


def _extract_tags(text: str, category: str) -> List[str]:
    tags: List[str] = []
    # 英文/型号词
    for w in re.findall(r"[A-Za-z][A-Za-z0-9_\-]{1,18}", text or ""):
        lw = w.strip()
        if lw and lw not in tags:
            tags.append(lw)
    # 常见中文主题关键词
    kw_pool = (
        "咖啡", "冰美式", "奶茶", "喝水", "睡觉", "运动", "健身", "快递", "开会", "作业",
        "论文", "考试", "充电", "电脑", "机器人", "哦莫", "蓝牙", "声纹", "摄像头", "游戏",
        "电影", "音乐", "外卖", "午休", "提醒", "买菜", "打卡", "签到",
    )
    for kw in kw_pool:
        if kw in (text or "") and kw not in tags:
            tags.append(kw)
    if not tags:
        tags.append(MEMORY_CATEGORIES.get(category, ("备忘", ""))[0])
    return tags[:6]


def _cn_num_to_int(s: str) -> Optional[int]:
    if not s:
        return None
    s = s.strip()
    if s.isdigit():
        return int(s)
    cn_map = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if s == "十":
        return 10
    if "十" in s:
        parts = s.split("十", 1)
        tens = cn_map.get(parts[0], 1) if parts[0] else 1
        ones = cn_map.get(parts[1], 0) if parts[1] else 0
        return tens * 10 + ones
    if len(s) == 1 and s in cn_map:
        return cn_map[s]
    return None


@dataclass
class MemoryNode:
    id: int
    title: str
    content: str
    category: str
    tags: List[str]
    importance: int
    created_at: float
    updated_at: float
    recall_count: int = 0
    score: float = 0.0


@dataclass
class MemoryEdge:
    src_id: int
    dst_id: int
    relation: str
    weight: float


@dataclass
class ReminderItem:
    id: int
    content: str
    due_at: float
    repeat_rule: str  # "once" | "daily" | "weekly"
    status: str       # "pending" | "fired" | "done" | "cancelled"
    memory_id: Optional[int] = None
    created_at: float = 0.0
    fired_at: Optional[float] = None

    def due_str(self) -> str:
        dt = datetime.datetime.fromtimestamp(self.due_at)
        now = datetime.datetime.now()
        if dt.date() == now.date():
            prefix = "今天 "
        elif dt.date() == (now.date() + datetime.timedelta(days=1)):
            prefix = "明天 "
        else:
            prefix = dt.strftime("%m-%d ")
        return prefix + dt.strftime("%H:%M")


@dataclass
class ParsedReminder:
    content: str
    due_at: float
    repeat_rule: str = "once"
    human_time: str = ""


def parse_chinese_reminder(text: str, now_ts: Optional[float] = None) -> Optional[ParsedReminder]:
    """解析自然中文定时提醒指令。

    支持示例：
      - "10分钟后提醒我喝水" / "提醒我半小时后开会" / "2小时后提醒我提交作业"
      - "30秒后提醒我测试一下"
      - "今天下午3点半提醒我取快递" / "明天早上8点提醒我带充电器"
      - "每天晚上11点提醒我早点睡" / "每天09:30提醒我打卡"
    """
    raw = (text or "").strip()
    if not raw:
        return None
    if not any(k in raw for k in ("提醒", "闹钟", "叫我", "倒计时")):
        return None

    now = datetime.datetime.fromtimestamp(now_ts or time.time())
    repeat_rule = "once"
    if "每天" in raw or "每日" in raw:
        repeat_rule = "daily"
    elif "每周" in raw or "每星期" in raw:
        repeat_rule = "weekly"

    # 1) 相对时间：半小时后 / X分钟后 / X小时后 / X秒后
    rel_sec = 0
    matched_span = ""
    if re.search(r"半(?:个)?小时(?:以|之)?后", raw):
        m = re.search(r"半(?:个)?小时(?:以|之)?后", raw)
        rel_sec = 1800
        matched_span = m.group(0) if m else ""
    else:
        m = re.search(
            r"([0-9一二两三四五六七八九十]+)\s*(?:个)?\s*(秒钟?|分钟?|小时|钟头)(?:以|之)?后",
            raw,
        )
        if m:
            num = _cn_num_to_int(m.group(1))
            unit = m.group(2)
            if num and num > 0:
                if "秒" in unit:
                    rel_sec = num
                elif "分" in unit:
                    rel_sec = num * 60
                else:
                    rel_sec = num * 3600
                matched_span = m.group(0)

    target_dt: Optional[datetime.datetime] = None
    if rel_sec > 0:
        target_dt = now + datetime.timedelta(seconds=rel_sec)
    else:
        # 2) 绝对时间：[今天/明天/后天] [早上/上午/中午/下午/晚上] HH:MM 或 X点(半/Y分)
        day_offset = 0
        if "明天" in raw or "明早" in raw or "明晚" in raw:
            day_offset = 1
        elif "后天" in raw:
            day_offset = 2

        period = ""
        for p in ("凌晨", "早上", "早晨", "上午", "中午", "下午", "傍晚", "晚上", "今晚", "明早", "明晚"):
            if p in raw:
                period = p
                break

        hour: Optional[int] = None
        minute = 0
        m_colon = re.search(r"(\d{1,2})[:：](\d{1,2})", raw)
        if m_colon:
            hour = int(m_colon.group(1))
            minute = int(m_colon.group(2))
            matched_span = m_colon.group(0)
        else:
            m_dian = re.search(
                r"([0-9]{1,2}|[一二两三四五六七八九十]{1,3})点(?:(半)|([0-9]{1,2}|[一二两三四五六七八九十]{1,3})分?)?",
                raw,
            )
            if m_dian:
                hour = _cn_num_to_int(m_dian.group(1))
                if m_dian.group(2) == "半":
                    minute = 30
                elif m_dian.group(3):
                    minute = _cn_num_to_int(m_dian.group(3)) or 0
                matched_span = m_dian.group(0)

        if hour is not None and 0 <= hour <= 23 and 0 <= minute <= 59:
            if period in ("下午", "傍晚", "晚上", "今晚", "明晚") and 1 <= hour <= 11:
                hour += 12
            elif period == "中午" and 1 <= hour <= 5:
                hour += 12
            base_date = now.date() + datetime.timedelta(days=day_offset)
            cand = datetime.datetime(base_date.year, base_date.month, base_date.day, hour, minute, 0)
            if day_offset == 0 and cand <= now:
                # 没说“今天”且时间已过，自动滚到明天同一时刻
                if "今天" not in raw:
                    cand += datetime.timedelta(days=1)
                elif repeat_rule == "daily":
                    cand += datetime.timedelta(days=1)
                else:
                    # 明确说今天但时间已过：给 1 分钟后防止立刻过期
                    cand += datetime.timedelta(days=1)
            target_dt = cand

    if target_dt is None:
        return None

    # 提取事件正文
    content = raw
    for pat in (
        r"^(?:请|帮我|麻烦|能不能|记得|哦莫|小智|lumo)[，,\s]*",
        r"(?:每天|每日|每周|每星期|今天|明天|后天|今晚|明早|明晚|凌晨|早上|早晨|上午|中午|下午|傍晚|晚上)",
        r"(?:提醒我|定个闹钟|设个提醒|设一个提醒|叫我|倒计时)",
    ):
        content = re.sub(pat, "", content, flags=re.IGNORECASE)
    if matched_span:
        content = content.replace(matched_span, "")
    content = re.sub(r"^[，,。！!？?、\s去要]+", "", content).strip(" ，,。！!？?、")
    if not content:
        content = "到时间啦"

    due_ts = target_dt.timestamp()
    dt_str = target_dt.strftime("%H:%M") if target_dt.date() == now.date() else target_dt.strftime("%m月%d日 %H:%M")
    return ParsedReminder(content=content, due_at=due_ts, repeat_rule=repeat_rule, human_time=dt_str)


def parse_chinese_memory_save(text: str) -> Optional[str]:
    """检测用户是否明确要求“记住某件事”，返回提取后的核心记忆文本。"""
    raw = (text or "").strip()
    if not raw:
        return None
    # 避免和提醒混淆
    if parse_chinese_reminder(raw) is not None:
        return None
    patterns = (
        r"^(?:请|帮我|麻烦|哦莫|小智|lumo)?[，,\s]*(?:记住|记一下|帮我记一下|帮我记住|记录一下|备忘一下)[：:，,\s]*(.+)$",
    )
    for pat in patterns:
        m = re.match(pat, raw, flags=re.IGNORECASE)
        if m:
            body = m.group(1).strip(" 。！!？?，,")
            if len(body) >= 2:
                return body
    return None


class MemoryGraphStore:
    """本地 SQLite 记忆星图 + 定时提醒存储与调度器。"""

    def __init__(
        self,
        db_path: str,
        on_log: Optional[Callable[[str], None]] = None,
        on_reminder_due: Optional[Callable[[ReminderItem], None]] = None,
    ):
        self.db_path = db_path
        self.log = on_log or (lambda _m: None)
        self.on_reminder_due = on_reminder_due
        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._sched_thread: Optional[threading.Thread] = None
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'note',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    importance INTEGER NOT NULL DEFAULT 3,
                    embedding BLOB,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_recalled_at REAL DEFAULT 0,
                    recall_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS memory_edges (
                    src_id INTEGER NOT NULL,
                    dst_id INTEGER NOT NULL,
                    relation TEXT NOT NULL DEFAULT '相关',
                    weight REAL NOT NULL DEFAULT 0.5,
                    PRIMARY KEY (src_id, dst_id)
                );
                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content TEXT NOT NULL,
                    due_at REAL NOT NULL,
                    repeat_rule TEXT NOT NULL DEFAULT 'once',
                    status TEXT NOT NULL DEFAULT 'pending',
                    memory_id INTEGER,
                    created_at REAL NOT NULL,
                    fired_at REAL
                );
                """
            )

    # ---------------- 记忆节点 CRUD 与自动连边 ----------------
    def add_memory(
        self,
        content: str,
        title: str = "",
        category: str = "",
        tags: Optional[List[str]] = None,
        importance: int = 3,
    ) -> MemoryNode:
        content = (content or "").strip()
        if not content:
            raise ValueError("记忆内容不能为空")
        cat = category if category in MEMORY_CATEGORIES else _auto_infer_category(content)
        tag_list = [t.strip() for t in (tags or _extract_tags(content, cat)) if t.strip()]
        if not title:
            title = content[:18] + ("…" if len(content) > 18 else "")
        imp = max(1, min(5, int(importance)))
        vec = compute_text_embedding(f"{title} {content} {' '.join(tag_list)}")
        now = time.time()

        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO memories(title, content, category, tags_json, importance, embedding, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (title, content, cat, json.dumps(tag_list, ensure_ascii=False), imp, _vec_to_blob(vec), now, now),
            )
            mid = int(cur.lastrowid)
            self._auto_link_edges_locked(conn, mid, cat, set(tag_list), vec)
            conn.commit()

        node = MemoryNode(
            id=mid, title=title, content=content, category=cat, tags=tag_list,
            importance=imp, created_at=now, updated_at=now,
        )
        self.log(f"[记忆星图] 已沉淀新节点 #{mid} [{MEMORY_CATEGORIES[cat][0]}]: {title}")
        return node

    def _auto_link_edges_locked(
        self,
        conn: sqlite3.Connection,
        new_id: int,
        new_cat: str,
        new_tags: set,
        new_vec: np.ndarray,
    ):
        rows = conn.execute(
            "SELECT id, category, tags_json, embedding FROM memories WHERE id != ? ORDER BY updated_at DESC LIMIT 80",
            (new_id,),
        ).fetchall()
        links: List[Tuple[int, str, float]] = []
        for r in rows:
            oid = int(r["id"])
            ocat = str(r["category"])
            try:
                otags = set(json.loads(r["tags_json"] or "[]"))
            except Exception:
                otags = set()
            ovec = _blob_to_vec(r["embedding"])
            sim = float(np.dot(new_vec, ovec)) if ovec.size == _EMBED_DIM else 0.0
            shared_tags = new_tags & otags
            if shared_tags:
                rel = f"共同标签:{next(iter(shared_tags))}"
                w = min(1.0, 0.55 + 0.35 * max(0.0, sim))
                links.append((oid, rel, w))
            elif sim >= 0.30:
                links.append((oid, "语义相近", min(1.0, sim)))
            elif ocat == new_cat and sim >= 0.12:
                links.append((oid, "同类别", 0.35 + 0.3 * sim))

        links.sort(key=lambda x: x[2], reverse=True)
        for oid, rel, w in links[:4]:
            a, b = (new_id, oid) if new_id < oid else (oid, new_id)
            conn.execute(
                "INSERT OR REPLACE INTO memory_edges(src_id, dst_id, relation, weight) VALUES (?, ?, ?, ?)",
                (a, b, rel, round(float(w), 3)),
            )

    def delete_memory(self, mem_id: int) -> bool:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM memory_edges WHERE src_id = ? OR dst_id = ?", (mem_id, mem_id))
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (mem_id,))
            conn.commit()
            return cur.rowcount > 0

    def list_memories(self, category: str = "", limit: int = 100) -> List[MemoryNode]:
        with self._lock, self._connect() as conn:
            if category and category in MEMORY_CATEGORIES:
                rows = conn.execute(
                    "SELECT * FROM memories WHERE category = ? ORDER BY importance DESC, updated_at DESC LIMIT ?",
                    (category, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memories ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._row_to_node(r) for r in rows]

    def list_edges(self, limit: int = 240) -> List[MemoryEdge]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT src_id, dst_id, relation, weight FROM memory_edges ORDER BY weight DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [MemoryEdge(int(r["src_id"]), int(r["dst_id"]), str(r["relation"]), float(r["weight"])) for r in rows]

    def recall(self, query: str, top_k: int = 4, min_score: float = 0.22) -> List[MemoryNode]:
        """语义 + 关键词混合召回相关记忆节点（用于对话上下文注入）。"""
        q = (query or "").strip()
        if not q:
            return []
        q_vec = compute_text_embedding(q)
        q_norm = _normalize_text(q)
        now = time.time()

        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM memories ORDER BY updated_at DESC LIMIT 300").fetchall()
            scored: List[MemoryNode] = []
            for r in rows:
                node = self._row_to_node(r)
                ovec = _blob_to_vec(r["embedding"])
                cos = float(np.dot(q_vec, ovec)) if ovec.size == _EMBED_DIM else 0.0
                # 子串直接命中加分（例如用户问“咖啡”“密码”）
                bonus = 0.0
                for t in node.tags:
                    if t and t.lower() in q.lower():
                        bonus += 0.22
                if len(q_norm) >= 2 and q_norm in _normalize_text(node.content):
                    bonus += 0.35
                # 重要度轻微加权
                score = max(0.0, cos) + bonus + 0.02 * (node.importance - 3)
                if score >= min_score:
                    node.score = round(score, 3)
                    scored.append(node)
            scored.sort(key=lambda n: n.score, reverse=True)
            top = scored[:top_k]
            if top:
                for n in top:
                    conn.execute(
                        "UPDATE memories SET last_recalled_at = ?, recall_count = recall_count + 1 WHERE id = ?",
                        (now, n.id),
                    )
                conn.commit()
        return top

    def build_prompt_context(self, query: str, top_k: int = 3) -> str:
        """为 LLM 生成简短的记忆召回与即将到期提醒提示词片段。"""
        parts: List[str] = []
        recalled = self.recall(query, top_k=top_k, min_score=0.25)
        if recalled:
            lines = [f"- [{MEMORY_CATEGORIES.get(n.category, ('记忆',))[0]}] {n.content}" for n in recalled]
            parts.append("【主人的长期记忆参考（自然融入回答，不要生硬背诵）】\n" + "\n".join(lines))

        upcoming = self.list_reminders(status="pending", limit=3)
        if upcoming and any(k in (query or "") for k in ("提醒", "日程", "待办", "安排", "计划", "什么时候")):
            rlines = [f"- {r.due_str()}：{r.content}" for r in upcoming]
            parts.append("【当前待触发的定时提醒】\n" + "\n".join(rlines))
        return "\n\n".join(parts)

    def _row_to_node(self, r: sqlite3.Row) -> MemoryNode:
        try:
            tags = json.loads(r["tags_json"] or "[]")
        except Exception:
            tags = []
        return MemoryNode(
            id=int(r["id"]),
            title=str(r["title"]),
            content=str(r["content"]),
            category=str(r["category"]),
            tags=list(tags),
            importance=int(r["importance"]),
            created_at=float(r["created_at"]),
            updated_at=float(r["updated_at"]),
            recall_count=int(r["recall_count"] or 0),
        )

    # ---------------- 定时提醒 CRUD 与后台调度 ----------------
    def add_reminder(
        self,
        content: str,
        due_at: float,
        repeat_rule: str = "once",
        link_memory: bool = True,
    ) -> ReminderItem:
        content = (content or "").strip()
        if not content:
            raise ValueError("提醒内容不能为空")
        if repeat_rule not in ("once", "daily", "weekly"):
            repeat_rule = "once"
        mem_id = None
        if link_memory:
            dt_str = datetime.datetime.fromtimestamp(due_at).strftime("%m-%d %H:%M")
            node = self.add_memory(
                content=f"定时提醒（{dt_str}）：{content}",
                title=f"提醒:{content[:12]}",
                category="schedule",
                importance=4,
            )
            mem_id = node.id
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO reminders(content, due_at, repeat_rule, status, memory_id, created_at)
                VALUES (?, ?, ?, 'pending', ?, ?)
                """,
                (content, float(due_at), repeat_rule, mem_id, now),
            )
            rid = int(cur.lastrowid)
            conn.commit()
        item = ReminderItem(
            id=rid, content=content, due_at=float(due_at),
            repeat_rule=repeat_rule, status="pending", memory_id=mem_id, created_at=now,
        )
        self.log(f"[定时提醒] 已创建 #{rid}（{item.due_str()} / {repeat_rule}）: {content}")
        return item

    def list_reminders(self, status: str = "", limit: int = 50) -> List[ReminderItem]:
        with self._lock, self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM reminders WHERE status = ? ORDER BY due_at ASC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM reminders ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, due_at ASC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._row_to_reminder(r) for r in rows]

    def cancel_reminder(self, rem_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("UPDATE reminders SET status = 'cancelled' WHERE id = ?", (rem_id,))
            conn.commit()
            return cur.rowcount > 0

    def delete_reminder(self, rem_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM reminders WHERE id = ?", (rem_id,))
            conn.commit()
            return cur.rowcount > 0

    def update_reminder(
        self,
        rem_id: int,
        due_at: Optional[float] = None,
        content: Optional[str] = None,
        repeat_rule: Optional[str] = None,
    ) -> Optional[ReminderItem]:
        """更新已有待触发提醒（例如群消息通知会议改期时原地更新，避免重复冲突闹钟）。"""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM reminders WHERE id = ?", (int(rem_id),)).fetchone()
            if not row:
                return None
            new_due = float(due_at) if due_at is not None else float(row["due_at"])
            new_content = (content or "").strip() if content is not None else str(row["content"])
            new_rep = repeat_rule if repeat_rule in ("once", "daily", "weekly") else str(row["repeat_rule"])
            conn.execute(
                "UPDATE reminders SET content = ?, due_at = ?, repeat_rule = ?, status = 'pending' WHERE id = ?",
                (new_content, new_due, new_rep, int(rem_id)),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM reminders WHERE id = ?", (int(rem_id),)).fetchone()
        item = self._row_to_reminder(updated)
        self.log(f"[定时提醒] 已自动改期更新 #{item.id}（{item.due_str()} / {item.repeat_rule}）: {item.content}")
        return item

    def _row_to_reminder(self, r: sqlite3.Row) -> ReminderItem:
        return ReminderItem(
            id=int(r["id"]),
            content=str(r["content"]),
            due_at=float(r["due_at"]),
            repeat_rule=str(r["repeat_rule"]),
            status=str(r["status"]),
            memory_id=r["memory_id"],
            created_at=float(r["created_at"]),
            fired_at=r["fired_at"],
        )

    def poll_due_reminders(self, now_ts: Optional[float] = None) -> List[ReminderItem]:
        """检查并原子标记已到期的提醒；若是 daily/weekly 自动滚动到下一个周期。"""
        now = float(now_ts or time.time())
        due_items: List[ReminderItem] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM reminders WHERE status = 'pending' AND due_at <= ? ORDER BY due_at ASC",
                (now,),
            ).fetchall()
            for r in rows:
                item = self._row_to_reminder(r)
                due_items.append(item)
                if item.repeat_rule == "daily":
                    nxt = item.due_at + 86400
                    while nxt <= now:
                        nxt += 86400
                    conn.execute("UPDATE reminders SET due_at = ?, fired_at = ? WHERE id = ?", (nxt, now, item.id))
                elif item.repeat_rule == "weekly":
                    nxt = item.due_at + 7 * 86400
                    while nxt <= now:
                        nxt += 7 * 86400
                    conn.execute("UPDATE reminders SET due_at = ?, fired_at = ? WHERE id = ?", (nxt, now, item.id))
                else:
                    conn.execute("UPDATE reminders SET status = 'fired', fired_at = ? WHERE id = ?", (now, item.id))
            if due_items:
                conn.commit()
        return due_items

    def start_scheduler(self):
        if self._sched_thread and self._sched_thread.is_alive():
            return
        self._stop_evt.clear()
        self._sched_thread = threading.Thread(target=self._sched_loop, daemon=True, name="lumo_reminder_sched")
        self._sched_thread.start()

    def stop_scheduler(self):
        self._stop_evt.set()

    def _sched_loop(self):
        while not self._stop_evt.is_set():
            try:
                due_list = self.poll_due_reminders()
                for item in due_list:
                    self.log(f"[定时提醒] ⏰ 到点触发 #{item.id}: {item.content}")
                    if self.on_reminder_due:
                        try:
                            self.on_reminder_due(item)
                        except Exception as e:
                            self.log(f"[定时提醒] 触发回调异常: {e}")
            except Exception as e:
                self.log(f"[定时提醒] 轮询异常: {e}")
            self._stop_evt.wait(1.0)

    # ---------------- 星图 2D 坐标布局算法 ----------------
    def compute_star_layout(self, width: int, height: int) -> Tuple[List[MemoryNode], List[MemoryEdge], Dict[int, Tuple[float, float]]]:
        """按分类星群 + 轻量弹簧斥力排布，返回 (nodes, edges, {node_id: (x, y)})。"""
        nodes = self.list_memories(limit=60)
        edges = self.list_edges(limit=180)
        if not nodes:
            return nodes, edges, {}

        cats = list(MEMORY_CATEGORIES.keys())
        cx, cy = width * 0.5, height * 0.5
        rx, ry = max(80.0, width * 0.34), max(60.0, height * 0.32)

        # 每个分类一个“星座中心”
        cat_centers: Dict[str, Tuple[float, float]] = {}
        for idx, c in enumerate(cats):
            ang = -math.pi / 2 + 2 * math.pi * idx / max(1, len(cats))
            cat_centers[c] = (cx + rx * math.cos(ang), cy + ry * math.sin(ang))

        # 初始落在对应星座附近
        by_cat: Dict[str, List[MemoryNode]] = {}
        for n in nodes:
            by_cat.setdefault(n.category, []).append(n)

        pos: Dict[int, List[float]] = {}
        for cat, group in by_cat.items():
            gcx, gcy = cat_centers.get(cat, (cx, cy))
            cnt = len(group)
            for i, n in enumerate(group):
                if cnt == 1:
                    pos[n.id] = [gcx, gcy]
                else:
                    ang = 2 * math.pi * i / cnt + (n.id % 7) * 0.2
                    r = min(72.0, 26.0 + 10.0 * math.sqrt(cnt))
                    pos[n.id] = [gcx + r * math.cos(ang), gcy + r * math.sin(ang)]

        # 18 轮轻量节点斥力防重叠
        ids = [n.id for n in nodes]
        min_dist = 46.0
        for _ in range(18):
            for i in range(len(ids)):
                for j in range(i + 1, len(ids)):
                    a, b = ids[i], ids[j]
                    dx = pos[b][0] - pos[a][0]
                    dy = pos[b][1] - pos[a][1]
                    d = math.hypot(dx, dy) or 0.1
                    if d < min_dist:
                        push = (min_dist - d) * 0.35
                        ux, uy = dx / d, dy / d
                        pos[a][0] -= ux * push
                        pos[a][1] -= uy * push
                        pos[b][0] += ux * push
                        pos[b][1] += uy * push
            # 边界约束
            for nid in ids:
                pos[nid][0] = max(46.0, min(width - 46.0, pos[nid][0]))
                pos[nid][1] = max(36.0, min(height - 36.0, pos[nid][1]))

        return nodes, edges, {nid: (xy[0], xy[1]) for nid, xy in pos.items()}
