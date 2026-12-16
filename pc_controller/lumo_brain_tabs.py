# -*- coding: utf-8 -*-
"""
Lumo (哦莫) v2.0 公共大脑 UI 标签页模块：
  1. MemoryStarTab    — 「记忆星图与定时提醒」交互式星图画布 + 提醒管理器
  2. ScreenControlTab — 「授权读屏与双轨控电脑」白名单守卫 + UIA控件扫描 + 双轨指令台 + 安全弹窗
"""

from __future__ import annotations

import math
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox
from typing import Callable, Dict, List, Optional, Tuple

from memory_graph import (
    MEMORY_CATEGORIES,
    MemoryGraphStore,
    MemoryNode,
    parse_chinese_reminder,
)
from screen_guard import DEFAULT_SCREEN_WHITELIST, WhitelistScreenGuard
from computer_use import (
    ControlAction,
    DualTrackComputerController,
    detect_gpu_accel_status,
    parse_natural_computer_command,
)


class MemoryStarTab:
    """Tab 4: 本地记忆星图 + 定时提醒。"""

    def __init__(
        self,
        parent: ttk.Frame,
        store: MemoryGraphStore,
        on_log: Callable[[str], None],
        on_test_speak: Optional[Callable[[str], None]] = None,
    ):
        self.parent = parent
        self.store = store
        self.log = on_log
        self.on_test_speak = on_test_speak
        self._node_map: Dict[int, MemoryNode] = {}
        self._node_pos: Dict[int, Tuple[float, float]] = {}
        self._selected_id: Optional[int] = None
        self._highlight_ids: set = set()
        self._build()
        self.refresh_all()

    def _build(self):
        pad = {"padx": 8, "pady": 5}

        # 顶部快速操作栏
        top = ttk.LabelFrame(self.parent, text="🧠 Lumo (哦莫) 本地记忆星图与语义召回（100% 离线 SQLite，隐私绝不出机）", padding=8)
        top.pack(fill="x", **pad)

        r1 = ttk.Frame(top)
        r1.pack(fill="x", pady=(0, 4))
        ttk.Label(r1, text="语义检索:").pack(side="left")
        self.search_var = tk.StringVar()
        ent_s = ttk.Entry(r1, textvariable=self.search_var, width=28)
        ent_s.pack(side="left", padx=4)
        ent_s.bind("<Return>", lambda _e: self._do_search())
        ttk.Button(r1, text="🔍 点亮相关星辰", command=self._do_search).pack(side="left", padx=2)
        ttk.Button(r1, text="刷新星图", command=self.refresh_all).pack(side="left", padx=2)

        ttk.Separator(r1, orient="vertical").pack(side="left", fill="y", padx=8)

        ttk.Label(r1, text="新增记忆:").pack(side="left")
        self.new_mem_var = tk.StringVar()
        ent_m = ttk.Entry(r1, textvariable=self.new_mem_var, width=32)
        ent_m.pack(side="left", padx=4, fill="x", expand=True)
        ent_m.bind("<Return>", lambda _e: self._add_memory())
        self.cat_var = tk.StringVar(value="自动分类")
        cat_choices = ["自动分类"] + [f"{v[0]} ({k})" for k, v in MEMORY_CATEGORIES.items()]
        ttk.Combobox(r1, textvariable=self.cat_var, values=cat_choices, width=14, state="readonly").pack(side="left", padx=2)
        ttk.Button(r1, text="+ 写入星图", command=self._add_memory).pack(side="left", padx=2)

        # 图例
        r_leg = ttk.Frame(top)
        r_leg.pack(fill="x")
        ttk.Label(r_leg, text="星座色标：", font=("微软雅黑", 8), foreground="#64748b").pack(side="left")
        for _k, (lbl, color) in MEMORY_CATEGORIES.items():
            tk.Label(r_leg, text=f"● {lbl}", fg=color, bg="#0f172a", font=("微软雅黑", 8, "bold"), padx=5, pady=1).pack(side="left", padx=3)
        self.lbl_stats = ttk.Label(r_leg, text="", font=("微软雅黑", 8), foreground="#475569")
        self.lbl_stats.pack(side="right")

        # 主体左右分栏：左星图画布 + 右侧详情与定时提醒
        body = ttk.PanedWindow(self.parent, orient="horizontal")
        body.pack(fill="both", expand=True, **pad)

        # 左侧：交互式星空 Canvas
        frm_left = ttk.LabelFrame(body, text="交互式记忆星图（点击任意星辰查看/删除，语义相近的记忆会自动连线）", padding=4)
        body.add(frm_left, weight=3)

        self.canvas = tk.Canvas(frm_left, bg="#0b1120", highlightthickness=0, cursor="hand2")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Button-1>", self._on_canvas_click)
        self.canvas.bind("<Configure>", lambda _e: self._redraw_canvas())

        # 底部节点详情条
        detail_bar = ttk.Frame(frm_left)
        detail_bar.pack(fill="x", pady=(4, 0))
        self.lbl_node_detail = ttk.Label(
            detail_bar,
            text="提示：对着机器人说“记住我喜欢喝冰美式”或点击上方“+ 写入星图”，节点会自动归类并连线。",
            font=("微软雅黑", 9),
            foreground="#334155",
            wraplength=520,
        )
        self.lbl_node_detail.pack(side="left", fill="x", expand=True)
        self.btn_del_node = ttk.Button(detail_bar, text="🗑 删除选中记忆", command=self._delete_selected, state="disabled")
        self.btn_del_node.pack(side="right", padx=4)

        # 右侧：定时提醒中心
        frm_right = ttk.LabelFrame(body, text="⏰ 定时提醒引擎（支持自然中文解析 + 到点机器人语音播报）", padding=6)
        body.add(frm_right, weight=2)

        rem_add = ttk.Frame(frm_right)
        rem_add.pack(fill="x", pady=(0, 6))
        self.rem_input_var = tk.StringVar()
        ent_r = ttk.Entry(rem_add, textvariable=self.rem_input_var)
        ent_r.pack(side="left", fill="x", expand=True, padx=(0, 4))
        ent_r.bind("<Return>", lambda _e: self._add_reminder_from_nl())
        ttk.Button(rem_add, text="+ 设提醒", command=self._add_reminder_from_nl).pack(side="left")

        ttk.Label(
            frm_right,
            text="示例：10分钟后提醒我喝水 · 明天早上8点半提醒我带充电器 · 每天23:00提醒我睡觉",
            font=("微软雅黑", 8),
            foreground="#64748b",
            wraplength=320,
        ).pack(anchor="w", pady=(0, 6))

        cols = ("due", "content", "repeat", "status")
        self.tree_rem = ttk.Treeview(frm_right, columns=cols, show="headings", height=12)
        for col, title, w in (
            ("due", "触发时间", 92),
            ("content", "提醒事项", 145),
            ("repeat", "周期", 48),
            ("status", "状态", 56),
        ):
            self.tree_rem.heading(col, text=title)
            self.tree_rem.column(col, width=w, anchor="w")
        self.tree_rem.pack(fill="both", expand=True)

        rem_btns = ttk.Frame(frm_right)
        rem_btns.pack(fill="x", pady=(6, 0))
        ttk.Button(rem_btns, text="测试 10 秒后提醒", command=self._quick_test_reminder).pack(side="left", padx=(0, 4))
        ttk.Button(rem_btns, text="删除选中", command=self._delete_selected_reminder).pack(side="right")

    def refresh_all(self):
        self._highlight_ids.clear()
        self._redraw_canvas()
        self._refresh_reminders()

    def _add_memory(self):
        txt = self.new_mem_var.get().strip()
        if not txt:
            return
        cat_sel = self.cat_var.get()
        cat = ""
        if "(" in cat_sel and cat_sel.endswith(")"):
            cat = cat_sel[cat_sel.rfind("(") + 1:-1]
        self.store.add_memory(txt, category=cat)
        self.new_mem_var.set("")
        self.refresh_all()

    def _do_search(self):
        q = self.search_var.get().strip()
        if not q:
            self._highlight_ids.clear()
            self._redraw_canvas()
            return
        hits = self.store.recall(q, top_k=6, min_score=0.18)
        self._highlight_ids = {n.id for n in hits}
        self._redraw_canvas()
        if hits:
            top = hits[0]
            self.lbl_node_detail.config(
                text=f"🔍 召回 {len(hits)} 条相关记忆，最匹配 #{top.id} (相关度 {top.score:.2f})：{top.content}",
                foreground="#0369a1",
            )
        else:
            self.lbl_node_detail.config(text=f"未召回与「{q}」相关的记忆节点", foreground="#b45309")

    def _redraw_canvas(self):
        c = self.canvas
        c.delete("all")
        w = max(420, c.winfo_width())
        h = max(300, c.winfo_height())

        # 背景微弱星点装饰（确定性伪随机，不闪烁）
        for i in range(42):
            sx = (i * 197 + 43) % w
            sy = (i * 113 + 29) % h
            r = 1 if i % 3 else 1.5
            c.create_oval(sx - r, sy - r, sx + r, sy + r, fill="#1e293b", outline="")

        nodes, edges, pos = self.store.compute_star_layout(w, h)
        self._node_map = {n.id: n for n in nodes}
        self._node_pos = pos
        self.lbl_stats.config(text=f"共 {len(nodes)} 颗记忆星辰 · {len(edges)} 条语义连线")

        if not nodes:
            c.create_text(
                w // 2, h // 2,
                text="✨ 记忆星图还是空的\n\n对哦莫说“记住我喜欢喝冰美式”或“10分钟后提醒我喝水”\n点亮你的第一颗记忆星辰！",
                fill="#94a3b8", font=("微软雅黑", 11), justify="center",
            )
            return

        # 1) 画连线
        for e in edges:
            if e.src_id not in pos or e.dst_id not in pos:
                continue
            x1, y1 = pos[e.src_id]
            x2, y2 = pos[e.dst_id]
            hi = (e.src_id in self._highlight_ids or e.dst_id in self._highlight_ids)
            col = "#38bdf8" if hi else "#334155"
            c.create_line(x1, y1, x2, y2, fill=col, width=2 if hi else 1, dash=() if hi else (3, 3))

        # 2) 画星辰节点
        for n in nodes:
            x, y = pos[n.id]
            color = MEMORY_CATEGORIES.get(n.category, ("备忘", "#94a3b8"))[1]
            is_sel = (n.id == self._selected_id)
            is_hi = (n.id in self._highlight_ids)
            base_r = 9 + min(6, n.importance)
            if is_sel or is_hi:
                c.create_oval(
                    x - base_r - 7, y - base_r - 7, x + base_r + 7, y + base_r + 7,
                    outline="#fde047" if is_sel else "#38bdf8", width=2,
                )
            c.create_oval(
                x - base_r, y - base_r, x + base_r, y + base_r,
                fill=color, outline="#f8fafc" if is_sel else "#0f172a", width=2 if is_sel else 1,
            )
            short = n.title[:10] + ("…" if len(n.title) > 10 else "")
            c.create_text(x, y + base_r + 11, text=short, fill="#e2e8f0", font=("微软雅黑", 8))

    def _on_canvas_click(self, evt):
        hit_id = None
        best_d = 24.0
        for nid, (x, y) in self._node_pos.items():
            d = math.hypot(evt.x - x, evt.y - y)
            if d < best_d:
                best_d = d
                hit_id = nid
        self._selected_id = hit_id
        self._redraw_canvas()
        if hit_id and hit_id in self._node_map:
            n = self._node_map[hit_id]
            cat_cn = MEMORY_CATEGORIES.get(n.category, ("备忘",))[0]
            tags_s = "、".join(n.tags) if n.tags else "无"
            self.lbl_node_detail.config(
                text=f"#{n.id} [{cat_cn}] {n.content}  （标签: {tags_s} · 召回 {n.recall_count} 次）",
                foreground="#0f172a",
            )
            self.btn_del_node.config(state="normal")
        else:
            self.btn_del_node.config(state="disabled")

    def _delete_selected(self):
        if self._selected_id is None:
            return
        if self.store.delete_memory(self._selected_id):
            self._selected_id = None
            self.btn_del_node.config(state="disabled")
            self.lbl_node_detail.config(text="已删除选中记忆节点。", foreground="#64748b")
            self.refresh_all()

    def _add_reminder_from_nl(self):
        txt = self.rem_input_var.get().strip()
        if not txt:
            return
        parsed = parse_chinese_reminder(txt)
        if not parsed:
            messagebox.showinfo(
                "未识别到时间",
                "请包含明确时间，例如：\n• 10分钟后提醒我喝水\n• 今天下午3点半提醒我开会\n• 每天23:00提醒我睡觉",
            )
            return
        self.store.add_reminder(parsed.content, parsed.due_at, repeat_rule=parsed.repeat_rule)
        self.rem_input_var.set("")
        self.refresh_all()

    def _quick_test_reminder(self):
        self.store.add_reminder("该喝口水休息一下眼睛啦", time.time() + 10.0, repeat_rule="once")
        self.refresh_all()

    def _refresh_reminders(self):
        for item in self.tree_rem.get_children():
            self.tree_rem.delete(item)
        rep_map = {"once": "单次", "daily": "每天", "weekly": "每周"}
        st_map = {"pending": "⏳ 待触发", "fired": "✅ 已播报", "done": "✔ 完成", "cancelled": "已取消"}
        for r in self.store.list_reminders(limit=40):
            self.tree_rem.insert(
                "", "end", iid=str(r.id),
                values=(r.due_str(), r.content, rep_map.get(r.repeat_rule, r.repeat_rule), st_map.get(r.status, r.status)),
            )

    def _delete_selected_reminder(self):
        sel = self.tree_rem.selection()
        if not sel:
            return
        for iid in sel:
            self.store.delete_reminder(int(iid))
        self._refresh_reminders()


class ScreenControlTab:
    """Tab 5: 白名单授权读屏 + UIA/视觉双轨高速控电脑 + 安全分级确认。"""

    def __init__(
        self,
        parent: ttk.Frame,
        guard: WhitelistScreenGuard,
        controller: DualTrackComputerController,
        screen_enabled_var: tk.BooleanVar,
        allow_all_var: tk.BooleanVar,
        ctrl_enabled_var: tk.BooleanVar,
        l2_auto_var: tk.BooleanVar,
        on_policy_change: Callable[[], None],
        on_log: Callable[[str], None],
        prewarm_var: Optional[tk.BooleanVar] = None,
        gpu_ocr_var: Optional[tk.BooleanVar] = None,
        local_vlm_var: Optional[tk.BooleanVar] = None,
        local_vlm_model_var: Optional[tk.StringVar] = None,
        max_steps_var: Optional[tk.IntVar] = None,
    ):
        self.parent = parent
        self.guard = guard
        self.controller = controller
        self.screen_enabled_var = screen_enabled_var
        self.allow_all_var = allow_all_var
        self.ctrl_enabled_var = ctrl_enabled_var
        self.l2_auto_var = l2_auto_var
        self.prewarm_var = prewarm_var or tk.BooleanVar(value=True)
        self.gpu_ocr_var = gpu_ocr_var or tk.BooleanVar(value=False)
        self.local_vlm_var = local_vlm_var or tk.BooleanVar(value=False)
        self.local_vlm_model_var = local_vlm_model_var or tk.StringVar(value="")
        self.max_steps_var = max_steps_var or tk.IntVar(value=12)
        self._installing_cuda_ocr = False
        self.on_policy_change = on_policy_change
        self.log = on_log
        self._build()
        self.refresh_windows()
        self._probe_accel_async()

    def _build(self):
        pad = {"padx": 8, "pady": 5}

        # 顶部安全开关总控
        top = ttk.LabelFrame(self.parent, text="🛡 隐私授权与三级无按键安全策略（无硬件按钮，电脑端强制兜底高风险操作）", padding=8)
        top.pack(fill="x", **pad)

        r1 = ttk.Frame(top)
        r1.pack(fill="x")
        ttk.Checkbutton(
            r1, text="启用语音读屏问答（让 Lumo 可以读取当前屏幕文字帮我总结/解答）",
            variable=self.screen_enabled_var, command=self._apply_policy,
        ).pack(side="left", padx=(0, 12))

        r_mode = ttk.Frame(top)
        r_mode.pack(fill="x", pady=(4, 0))
        ttk.Label(r_mode, text="授权范围模式：", font=("微软雅黑", 9, "bold")).pack(side="left")
        ttk.Radiobutton(
            r_mode,
            text="🔒 仅白名单软件（隐私保守）",
            variable=self.allow_all_var,
            value=False,
            command=self._apply_policy,
        ).pack(side="left", padx=(4, 14))
        ttk.Radiobutton(
            r_mode,
            text="🔓 完全放行模式（类似 Skydive，可自由跨任意软件与系统搜索栏；仍永久硬拦截密码/支付/无痕窗口）",
            variable=self.allow_all_var,
            value=True,
            command=self._apply_policy,
        ).pack(side="left")

        r2 = ttk.Frame(top)
        r2.pack(fill="x", pady=(4, 0))
        ttk.Checkbutton(
            r2, text="启用 UIA/视觉双轨控电脑（L1 低风险自动执行）",
            variable=self.ctrl_enabled_var, command=self._apply_policy,
        ).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(
            r2, text="放行 L2 中风险操作（点击按钮/输入文字/关闭普通软件）；L3 发送/删除/支付/关机永远强制确认",
            variable=self.l2_auto_var, command=self._apply_policy,
        ).pack(side="left")

        # ⚡ 极速加速与分层算力条（轻薄本无独显与高端独显主机全兼容）
        acc = ttk.LabelFrame(self.parent, text="⚡ 极速加速与分层算力（无独显走 CPU+预热；有独显可开 CUDA OCR / 本地 Ollama 视觉）", padding=6)
        acc.pack(fill="x", padx=8, pady=(0, 5))

        a1 = ttk.Frame(acc)
        a1.pack(fill="x")
        ttk.Checkbutton(
            a1,
            text="说话瞬间预截屏+预热 OCR（推荐）",
            variable=self.prewarm_var,
            command=self._apply_policy,
        ).pack(side="left", padx=(0, 14))
        ttk.Checkbutton(
            a1,
            text="启用 GPU 加速 OCR（自动 CUDA/DirectML，无卡回退 CPU）",
            variable=self.gpu_ocr_var,
            command=self._apply_policy,
        ).pack(side="left", padx=(0, 14))
        ttk.Label(a1, text="长程最大步数:").pack(side="left")
        sp_steps = ttk.Spinbox(
            a1, from_=4, to=25, width=4, textvariable=self.max_steps_var, command=self._apply_policy
        )
        sp_steps.pack(side="left", padx=(3, 0))
        sp_steps.bind("<Return>", lambda _e: self._apply_policy())
        sp_steps.bind("<FocusOut>", lambda _e: self._apply_policy())

        a2 = ttk.Frame(acc)
        a2.pack(fill="x", pady=(4, 0))
        ttk.Checkbutton(
            a2,
            text="视觉控屏优先走本地模型(Ollama):",
            variable=self.local_vlm_var,
            command=self._apply_policy,
        ).pack(side="left")
        self.cmb_local_vlm = ttk.Combobox(
            a2,
            textvariable=self.local_vlm_model_var,
            width=18,
            values=["qwen2.5vl:7b", "qwen2.5vl:3b", "minicpm-v"],
        )
        self.cmb_local_vlm.pack(side="left", padx=(4, 6))
        self.cmb_local_vlm.bind("<<ComboboxSelected>>", lambda _e: self._apply_policy())
        ttk.Button(a2, text="🔍 检测", width=7, command=self._probe_accel_async).pack(side="left", padx=(0, 5))
        self.btn_install_cuda = ttk.Button(
            a2, text="⬇ 装 CUDA OCR", command=self._install_onnxruntime_gpu_async
        )
        self.btn_install_cuda.pack(side="left", padx=(0, 6))
        self.lbl_accel_status = ttk.Label(a2, text="正在检测本机算力…", font=("微软雅黑", 8), foreground="#0369a1")
        self.lbl_accel_status.pack(side="left", fill="x", expand=True)

        # 主体左右分栏
        body = ttk.PanedWindow(self.parent, orient="horizontal")
        body.pack(fill="both", expand=True, **pad)

        # 左栏：白名单 + 当前可见窗口扫描 + 读屏测试
        frm_l = ttk.LabelFrame(body, text="👁 白名单授权读屏守卫", padding=6)
        body.add(frm_l, weight=1)

        wl_row = ttk.Frame(frm_l)
        wl_row.pack(fill="x", pady=(0, 4))
        ttk.Label(wl_row, text="白名单进程(逗号分隔):").pack(side="left")
        self.wl_var = tk.StringVar(value=", ".join(self.guard.whitelist))
        ttk.Entry(wl_row, textvariable=self.wl_var).pack(side="left", fill="x", expand=True, padx=4)
        ttk.Button(wl_row, text="保存白名单", command=self._save_whitelist).pack(side="left")

        win_hdr = ttk.Frame(frm_l)
        win_hdr.pack(fill="x", pady=(4, 2))
        ttk.Label(win_hdr, text="当前桌面可见窗口状态：", font=("微软雅黑", 9, "bold")).pack(side="left")
        ttk.Button(win_hdr, text="刷新窗口", command=self.refresh_windows).pack(side="right", padx=2)
        ttk.Button(win_hdr, text="+ 将选中窗口加入白名单", command=self._add_selected_win_to_wl).pack(side="right", padx=2)
        ttk.Button(win_hdr, text="🔍 试读选中窗口", command=self._test_read_selected).pack(side="right", padx=2)

        cols = ("proc", "title", "policy")
        self.tree_win = ttk.Treeview(frm_l, columns=cols, show="headings", height=9)
        for col, title, w in (("proc", "进程名", 110), ("title", "窗口标题", 200), ("policy", "读屏策略", 125)):
            self.tree_win.heading(col, text=title)
            self.tree_win.column(col, width=w, anchor="w")
        self.tree_win.pack(fill="both", expand=True)

        self.txt_read_out = tk.Text(frm_l, height=6, font=("微软雅黑", 8), wrap="word", state="disabled")
        self.txt_read_out.pack(fill="x", pady=(6, 0))

        # 右栏：UIA/视觉双轨控电脑调试台
        frm_r = ttk.LabelFrame(body, text="⚡ UIA / 视觉双轨高速控电脑调试台（支持自然中文命令 + 技能缓存）", padding=6)
        body.add(frm_r, weight=1)

        cmd_row = ttk.Frame(frm_r)
        cmd_row.pack(fill="x", pady=(0, 4))
        ttk.Label(cmd_row, text="测试指令:").pack(side="left")
        self.cmd_var = tk.StringVar(value="打开记事本")
        ent_c = ttk.Entry(cmd_row, textvariable=self.cmd_var)
        ent_c.pack(side="left", fill="x", expand=True, padx=4)
        ent_c.bind("<Return>", lambda _e: self._run_cmd_test())
        ttk.Button(cmd_row, text="▶ 执行测试", command=self._run_cmd_test).pack(side="left")

        ttk.Label(
            frm_r,
            text="快捷试试：打开微信 · 把微信从副屏移动到主屏 · 把微信放主屏右半边 · 微信最大化 · 调大音量 · 打开B站搜香橙派",
            font=("微软雅黑", 8),
            foreground="#64748b",
            wraplength=420,
        ).pack(anchor="w", pady=(0, 6))

        uia_bar = ttk.Frame(frm_r)
        uia_bar.pack(fill="x", pady=(0, 4))
        ttk.Button(uia_bar, text="🌳 扫描当前窗口 UIA 控件树", command=self._scan_uia_now).pack(side="left", padx=(0, 6))
        self.lbl_cache = ttk.Label(uia_bar, text=f"技能缓存：{self.controller.cache_count()} 条", font=("微软雅黑", 8), foreground="#0369a1")
        self.lbl_cache.pack(side="left")
        ttk.Button(uia_bar, text="清空缓存", command=self._clear_cache).pack(side="right")

        self.txt_ctrl_out = tk.Text(frm_r, height=15, font=("Consolas", 9), wrap="word", state="disabled")
        self.txt_ctrl_out.pack(fill="both", expand=True)

    def _apply_policy(self):
        wl = [x.strip().lower() for x in self.wl_var.get().split(",") if x.strip()]
        allow_all = bool(self.allow_all_var.get())
        self.guard.set_policy(self.screen_enabled_var.get(), wl, allow_all=allow_all)
        self.controller.set_policy(self.ctrl_enabled_var.get(), self.l2_auto_var.get())
        try:
            ms = max(4, min(25, int(self.max_steps_var.get())))
        except Exception:
            ms = 12
            self.max_steps_var.set(12)
        self.controller.set_accel_policy(
            speculative_prewarm=bool(self.prewarm_var.get()),
            gpu_ocr_enabled=bool(self.gpu_ocr_var.get()),
            local_vlm_enabled=bool(self.local_vlm_var.get()),
            local_vlm_model=self.local_vlm_model_var.get().strip(),
            visual_max_steps=ms,
        )
        self.on_policy_change()
        self.refresh_windows()
        if allow_all:
            self._append_read_out("🔓 已切换为【完全放行模式】：可跨任意软件与系统搜索栏操作（密码管理器/网银支付/无痕窗口仍永久硬拦截）。")
        else:
            self._append_read_out(f"🔒 已切换为【仅白名单模式】（当前共 {len(self.guard.whitelist)} 个授权进程）。")

    def _probe_accel_async(self):
        def _bg():
            info = detect_gpu_accel_status(check_ollama=True)
            def _ui():
                vmodels = info.get("ollama_vision_models") or info.get("ollama_models") or []
                self.cmb_local_vlm["values"] = vmodels if vmodels else ["qwen2.5vl:7b", "qwen2.5vl:3b", "minicpm-v"]
                if vmodels and not self.local_vlm_model_var.get().strip():
                    self.local_vlm_model_var.set(vmodels[0])
                ol_txt = (
                    f"Ollama 视觉模型: {', '.join(info['ollama_vision_models'][:2])}"
                    if info.get("ollama_vision_models")
                    else ("Ollama 在线(未装视觉模型，可 ollama pull qwen2.5vl:7b)" if info.get("ollama_online") else "Ollama 未启动(走云端)")
                )
                self.lbl_accel_status.config(text=f"OCR: {info.get('ocr_hint', '-')}  |  {ol_txt}")
                # 智能控制一键安装 CUDA 按钮状态
                if info.get("has_ort_cuda"):
                    self.btn_install_cuda.config(text="✅ CUDA 已就绪", state="disabled")
                elif info.get("has_nvidia_hw"):
                    self.btn_install_cuda.config(text="⬇ 一键装 CUDA 加速", state="normal")
                else:
                    self.btn_install_cuda.config(text="仅 N 卡可用 CUDA", state="disabled")
            try:
                self.parent.after(0, _ui)
            except Exception:
                pass
        threading.Thread(target=_bg, daemon=True).start()

    def _install_onnxruntime_gpu_async(self):
        """一键在当前 Python 环境中将 CPU 版 onnxruntime 替换为 onnxruntime-gpu，开启 ~4x CUDA OCR 加速。"""
        if self._installing_cuda_ocr:
            return
        if getattr(sys, "frozen", False):
            messagebox.showinfo(
                "便携版提示",
                "当前为打包后的便携版 exe，无法在程序内在线替换运行库。\n"
                "源码运行环境下可一键安装 onnxruntime-gpu 开启 CUDA 加速。",
            )
            return
        if not messagebox.askyesno(
            "一键安装 NVIDIA CUDA OCR 加速",
            "将为你把 CPU 版 onnxruntime 替换为 onnxruntime-gpu（约 180MB，安装后 OCR 速度可提升 ~4 倍）。\n\n"
            "安装过程在后台运行，不会卡顿界面；安装完成后重启本软件即可生效。\n\n"
            "是否立即开始下载安装？",
        ):
            return

        self._installing_cuda_ocr = True
        self.btn_install_cuda.config(text="⏳ 正在下载安装…", state="disabled")
        self.lbl_accel_status.config(text="正在卸载 CPU 版 onnxruntime 并安装 onnxruntime-gpu，请稍候…")
        self._append_ctrl_out("⬇ 开始一键安装 onnxruntime-gpu（NVIDIA CUDA 加速）…")

        def _bg():
            py_exe = sys.executable
            # pythonw.exe 没有控制台，优先找同目录 python.exe 以便完整捕获 pip 输出
            if py_exe.lower().endswith("pythonw.exe"):
                cand = py_exe[:-11] + "python.exe"
                import os
                if os.path.isfile(cand):
                    py_exe = cand
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                # Step 1: 自动检测本机 CUDA DLL 版本（CUDA 12 配 onnxruntime-gpu==1.23.2 + 必备 cu12 运行库）
                import glob, os
                sp = os.path.join(os.path.dirname(py_exe), "Lib", "site-packages")
                has_cu13 = bool(glob.glob(os.path.join(sp, "nvidia", "*", "bin", "cublasLt64_13.dll")))
                pkg_list = (
                    ["onnxruntime-gpu"]
                    if has_cu13
                    else ["onnxruntime-gpu==1.23.2", "nvidia-cuda-runtime-cu12", "nvidia-cufft-cu12", "nvidia-curand-cu12"]
                )

                self.parent.after(0, lambda: self._append_ctrl_out("  [1/2] 卸载 CPU 版 onnxruntime…"))
                subprocess.run(
                    [py_exe, "-m", "pip", "uninstall", "-y", "onnxruntime"],
                    capture_output=True, text=True, timeout=120, creationflags=creationflags,
                )
                # Step 2: 安装匹配本机 CUDA 版本的 onnxruntime-gpu（先用清华源，失败自动回退 PyPI 官方源）
                self.parent.after(0, lambda p=" ".join(pkg_list): self._append_ctrl_out(f"  [2/2] 正在下载安装 {p}（请等待 1~2 分钟）…"))
                r = subprocess.run(
                    [
                        py_exe, "-m", "pip", "install", "-U", *pkg_list,
                        "-i", "https://pypi.tuna.tsinghua.edu.cn/simple",
                        "--trusted-host", "pypi.tuna.tsinghua.edu.cn",
                    ],
                    capture_output=True, text=True, timeout=420, creationflags=creationflags,
                )
                if r.returncode != 0:
                    self.parent.after(0, lambda: self._append_ctrl_out("  镜像源失败，自动回退官方 PyPI 源重试…"))
                    r = subprocess.run(
                        [py_exe, "-m", "pip", "install", "-U", *pkg_list],
                        capture_output=True, text=True, timeout=420, creationflags=creationflags,
                    )
                if r.returncode == 0:
                    def _ok_ui():
                        self._installing_cuda_ocr = False
                        self.gpu_ocr_var.set(True)
                        self._apply_policy()
                        self.btn_install_cuda.config(text="✅ 已安装(重启生效)", state="disabled")
                        self.lbl_accel_status.config(text="✅ onnxruntime-gpu 安装成功！请重启软件生效（已自动勾选 GPU OCR）")
                        self._append_ctrl_out("✅ onnxruntime-gpu 安装成功！请关闭并重启 Lumo 控制软件以激活 CUDA 加速。")
                        messagebox.showinfo(
                            "安装成功",
                            "✅ NVIDIA CUDA 加速库 (onnxruntime-gpu) 已安装完成，并已为你自动勾选「启用 GPU 加速 OCR」！\n\n"
                            "请右键右下角托盘彻底退出并重新启动软件即可生效。",
                        )
                    self.parent.after(0, _ok_ui)
                else:
                    err_tail = (r.stderr or r.stdout or "未知错误")[-240:].strip()
                    def _fail_ui():
                        self._installing_cuda_ocr = False
                        self.btn_install_cuda.config(text="⬇ 重试安装 CUDA", state="normal")
                        self.lbl_accel_status.config(text="❌ 安装失败，请查看右侧调试台日志")
                        self._append_ctrl_out(f"❌ onnxruntime-gpu 安装失败:\n{err_tail}")
                    self.parent.after(0, _fail_ui)
            except Exception as e:
                def _exc_ui():
                    self._installing_cuda_ocr = False
                    self.btn_install_cuda.config(text="⬇ 重试安装 CUDA", state="normal")
                    self.lbl_accel_status.config(text=f"❌ 安装异常: {e}")
                    self._append_ctrl_out(f"❌ 安装异常: {e}")
                self.parent.after(0, _exc_ui)

        threading.Thread(target=_bg, daemon=True, name="lumo_install_ort_gpu").start()

    def _save_whitelist(self):
        self._apply_policy()
        self._append_read_out(f"✅ 白名单已更新（共 {len(self.guard.whitelist)} 个授权进程）")

    def refresh_windows(self):
        for iid in self.tree_win.get_children():
            self.tree_win.delete(iid)
        wins = self.guard.list_visible_windows(limit=30)
        for w in wins:
            if w.allowed:
                pol = "🔓 完全放行" if self.guard.allow_all else "✅ 白名单已授权"
            else:
                pol = f"🛡 {w.deny_reason[:18]}"
            fg_mark = "★ " if w.is_foreground else ""
            self.tree_win.insert("", "end", values=(w.process_name or "-", fg_mark + w.title[:40], pol))

    def _add_selected_win_to_wl(self):
        sel = self.tree_win.selection()
        if not sel:
            return
        vals = self.tree_win.item(sel[0], "values")
        proc = (vals[0] or "").strip().lower()
        if not proc or proc == "-":
            return
        cur = [x.strip().lower() for x in self.wl_var.get().split(",") if x.strip()]
        if proc not in cur:
            cur.append(proc)
            self.wl_var.set(", ".join(sorted(set(cur))))
            self._save_whitelist()

    def _test_read_selected(self):
        sel = self.tree_win.selection()
        hint = ""
        if sel:
            vals = self.tree_win.item(sel[0], "values")
            hint = str(vals[0] or "")
        def _bg():
            res = self.guard.read_authorized_window(target_hint=hint, include_screenshot=False, force_allow_preview=True)
            txt = (
                f"[{res.mode} · {res.elapsed_ms}ms]\n{res.text_summary}"
                if res.ok else f"🛡 拦截：{res.error}"
            )
            self.parent.after(0, lambda: self._append_read_out(txt))
        threading.Thread(target=_bg, daemon=True).start()

    def _append_read_out(self, text: str):
        self.txt_read_out.config(state="normal")
        self.txt_read_out.delete("1.0", "end")
        self.txt_read_out.insert("end", text)
        self.txt_read_out.config(state="disabled")

    def _append_ctrl_out(self, line: str):
        at_bottom = (self.txt_ctrl_out.yview()[1] >= 0.985)
        self.txt_ctrl_out.config(state="normal")
        self.txt_ctrl_out.insert("end", f"[{time.strftime('%H:%M:%S')}] {line}\n")
        if at_bottom:
            self.txt_ctrl_out.see("end")
        self.txt_ctrl_out.config(state="disabled")
        self.lbl_cache.config(text=f"技能缓存：{self.controller.cache_count()} 条")

    def _run_cmd_test(self):
        cmd = self.cmd_var.get().strip()
        if not cmd:
            return
        self._append_ctrl_out(f"▶ 开始执行自然语言指令：{cmd}")

        def _bg():
            res = self.controller.handle_natural_instruction(cmd, allow_override_enable=True)
            if res is None:
                self.parent.after(0, lambda: self._append_ctrl_out(f"⚠ 未判定为电脑操作指令：{cmd}"))
                return
            tag = "✅" if res.ok else ("🛑" if res.denied else "❌")
            self.parent.after(
                0,
                lambda: self._append_ctrl_out(f"{tag} [{res.track} · {res.risk_level} · {res.elapsed_ms}ms] {res.message}"),
            )

        threading.Thread(target=_bg, daemon=True).start()

    def _scan_uia_now(self):
        def _bg():
            t0 = time.time()
            fg = self.guard.get_foreground_window()
            nodes = self.controller.inspect_uia_controls(hwnd=fg.hwnd if fg else None, max_items=30)
            dt = int((time.time() - t0) * 1000)
            lines = [f"🌳 UIA 控件树扫描完成 ({dt}ms) — 窗口: {fg.title if fg else '-'} ({len(nodes)} 个可交互控件)"]
            for n in nodes[:20]:
                lines.append(f"  #{n.idx:02d} [{n.control_type}] {n.name}  @ {n.center}")
            self.parent.after(0, lambda: self._append_ctrl_out("\n".join(lines)))
        threading.Thread(target=_bg, daemon=True).start()

    def _clear_cache(self):
        self.controller.clear_cache()
        self._append_ctrl_out("已清空本地技能缓存。")


def ask_action_confirm_on_ui(post_ui_fn, action: ControlAction, timeout_sec: float = 25.0) -> bool:
    """线程安全地在 Tkinter 主线程弹出 L2/L3 安全确认弹窗，超时默认拒绝。"""
    evt = threading.Event()
    result = {"ok": False}

    def _show():
        try:
            lvl_txt = "🚨 L3 高风险操作（强制确认）" if action.risk_level == "L3" else "⚠ L2 中风险操作确认"
            ok = messagebox.askyesno(
                f"Lumo (哦莫) 安全确认 — {action.risk_level}",
                f"{lvl_txt}\n\n"
                f"哦莫请求在电脑上执行：\n  ▶ {action.summary}\n\n"
                f"确认允许执行此操作吗？\n（点“否”或关闭窗口将立即拦截）",
            )
            result["ok"] = bool(ok)
        except Exception:
            result["ok"] = False
        finally:
            evt.set()

    post_ui_fn(_show)
    evt.wait(timeout=timeout_sec)
    return bool(result["ok"])
