# -*- coding: utf-8 -*-
"""
Lumo One — 有线桌面工作站模式 ↔ 无线灵动模式 状态仲裁器 (ModeArbiter)

铁律：
  - 插入 Type-C 线 (WIRED_STATION)：
      * 硬锁前后平动 (max_linear_mps = 0.0)，防止拽断/拉扯桌面线缆；
      * 仅允许 ±25° 原地轻柔转动，配合语音表达情绪；
      * 激活 HDMI-IN 直采 + Linux USB Gadget HID 键鼠通道。
  - 拔出 Type-C 线 (WIRELESS_FREE)：
      * 释放安全微动速度 (max_linear_mps = 0.18 m/s)，受 4 路悬崖传感器硬守护；
      * 切换为 Wi-Fi 同网对接 PC 公共大脑。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional


class LumoOneMode(str, Enum):
    WIRED_STATION = "wired_station"
    WIRELESS_FREE = "wireless_free"


@dataclass
class MotionLimit:
    allow_linear: bool
    max_linear_mps: float
    max_yaw_deg: float
    max_angular_dps: float
    hdmi_in_active: bool
    usb_hid_active: bool


MODE_LIMITS = {
    LumoOneMode.WIRED_STATION: MotionLimit(
        allow_linear=False,
        max_linear_mps=0.0,
        max_yaw_deg=25.0,
        max_angular_dps=45.0,
        hdmi_in_active=True,
        usb_hid_active=True,
    ),
    LumoOneMode.WIRELESS_FREE: MotionLimit(
        allow_linear=True,
        max_linear_mps=0.18,
        max_yaw_deg=180.0,
        max_angular_dps=90.0,
        hdmi_in_active=False,
        usb_hid_active=False,
    ),
}


class ModeArbiter:
    """监听 USB-C 物理接入状态并自动切换运动与外设权限。"""

    def __init__(
        self,
        initial_wired: bool = True,
        on_mode_change: Optional[Callable[[LumoOneMode, MotionLimit], None]] = None,
    ):
        self._mode = LumoOneMode.WIRED_STATION if initial_wired else LumoOneMode.WIRELESS_FREE
        self._on_mode_change = on_mode_change
        self.last_switch_at = time.time()

    @property
    def mode(self) -> LumoOneMode:
        return self._mode

    @property
    def limits(self) -> MotionLimit:
        return MODE_LIMITS[self._mode]

    def probe_linux_usb_c_attached(self) -> Optional[bool]:
        """在 Orange Pi 5 Plus (Linux) 上读取 Type-C / UDC 连接状态；非 Linux 返回 None。"""
        udc_root = "/sys/class/udc"
        if not os.path.isdir(udc_root):
            return None
        try:
            for name in os.listdir(udc_root):
                st_path = os.path.join(udc_root, name, "state")
                if os.path.isfile(st_path):
                    with open(st_path, "r", encoding="utf-8") as f:
                        val = f.read().strip().lower()
                        if val == "configured":
                            return True
            return False
        except Exception:
            return None

    def set_cable_attached(self, attached: bool) -> bool:
        target = LumoOneMode.WIRED_STATION if attached else LumoOneMode.WIRELESS_FREE
        if target == self._mode:
            return False
        self._mode = target
        self.last_switch_at = time.time()
        if self._on_mode_change:
            self._on_mode_change(self._mode, self.limits)
        return True

    def clamp_motion(self, linear_mps: float, angular_dps: float) -> tuple[float, float, str]:
        """根据当前模式对线速度与角速度做硬安全钳位，返回 (v, w, note)。"""
        lim = self.limits
        note = ""
        v = float(linear_mps)
        w = float(angular_dps)
        if not lim.allow_linear and abs(v) > 1e-4:
            v = 0.0
            note = "有线模式已硬锁前后行走，仅保留原地微转"
        else:
            v = max(-lim.max_linear_mps, min(lim.max_linear_mps, v))
        w = max(-lim.max_angular_dps, min(lim.max_angular_dps, w))
        return round(v, 3), round(w, 1), note
