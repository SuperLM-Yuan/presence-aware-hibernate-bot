# -*- coding: utf-8 -*-
"""
Lumo One — 底盘安全守卫 (4路 VL53L0X 悬崖急停) 与 Protocol v1 协议桥

与 pc_controller/body_protocol.py 使用 100% 相同的 0xA5 0x5A + CRC16 帧格式。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Callable, List, Optional

# 复用公共协议层，避免协议分叉
_PC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "pc_controller"))
if _PC_DIR not in sys.path:
    sys.path.insert(0, _PC_DIR)

from body_protocol import BodyType, FrameParser, encode_frame  # noqa: E402
from mode_arbiter import ModeArbiter  # noqa: E402


CLIFF_THRESHOLD_MM = 65  # 底盘距桌面正常约 15~35mm，超过 65mm 立即判为桌沿悬空！


@dataclass
class CliffReading:
    fl_mm: int = 24  # 左前
    fr_mm: int = 24  # 右前
    bl_mm: int = 24  # 左后
    br_mm: int = 24  # 右后

    def triggered_corners(self, threshold_mm: int = CLIFF_THRESHOLD_MM) -> List[str]:
        bad = []
        if self.fl_mm > threshold_mm:
            bad.append(f"FL({self.fl_mm}mm)")
        if self.fr_mm > threshold_mm:
            bad.append(f"FR({self.fr_mm}mm)")
        if self.bl_mm > threshold_mm:
            bad.append(f"BL({self.bl_mm}mm)")
        if self.br_mm > threshold_mm:
            bad.append(f"BR({self.br_mm}mm)")
        return bad


class ChassisSafetyController:
    """结合 ModeArbiter + 4 路悬崖传感器生成安全的 Protocol v1 底盘指令帧。"""

    def __init__(self, arbiter: ModeArbiter, on_log: Optional[Callable[[str], None]] = None):
        self.arbiter = arbiter
        self.log = on_log or print
        self._seq = 0
        self.cliff = CliffReading()
        self.emergency_stopped = False
        self.parser = FrameParser()

    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) & 0xFFFF
        return self._seq

    def update_cliff_sensors(self, fl: int, fr: int, bl: int, br: int) -> Optional[bytes]:
        self.cliff = CliffReading(fl, fr, bl, br)
        bad = self.cliff.triggered_corners()
        if bad:
            self.emergency_stopped = True
            frame = encode_frame(
                BodyType.MOTION_STOP,
                {"reason": "cliff_detected", "corners": bad},
                seq=self._next_seq(),
            )
            self.log(f"[LumoOne][悬崖保护] 🚨 检测到桌沿悬空 {', '.join(bad)} -> 立即下发 MOTION_STOP ({len(frame)}B)")
            return frame
        self.emergency_stopped = False
        return None

    def build_drive_frame(self, linear_mps: float, angular_dps: float, duration_ms: int = 350) -> bytes:
        bad = self.cliff.triggered_corners()
        if bad or self.emergency_stopped:
            self.log(f"[LumoOne][悬崖保护] 🛑 拒绝移动指令（当前悬崖触发: {bad}），改发急停帧")
            return encode_frame(BodyType.MOTION_STOP, {"reason": "cliff_lock"}, seq=self._next_seq())

        v, w, note = self.arbiter.clamp_motion(linear_mps, angular_dps)
        if note:
            self.log(f"[LumoOne][模式守护] {note}")
        payload = {"v": v, "w": w, "ms": int(duration_ms), "mode": self.arbiter.mode.value}
        frame = encode_frame(BodyType.MOTOR_SET, payload, seq=self._next_seq())
        self.log(f"[LumoOne][TX] MOTOR_SET v={v}m/s w={w}°/s mode={self.arbiter.mode.value} ({len(frame)}B)")
        return frame
