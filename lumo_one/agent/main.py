# -*- coding: utf-8 -*-
"""
Lumo One 端侧守护进程入口（支持 --sim 在普通 PC 上零硬件完整仿真验证）。

用法：
  python lumo_one/agent/main.py --sim
"""

from __future__ import annotations

import argparse
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from mode_arbiter import ModeArbiter, LumoOneMode
from chassis_safety import ChassisSafetyController


def run_simulation() -> int:
    print("=== Lumo One (一体双模桌面机器人) 零硬件端到端仿真 ===")

    def _on_mode(mode: LumoOneMode, lim):
        print(
            f"[ModeArbiter] 模式切换 -> {mode.value} | "
            f"允许行走={lim.allow_linear} | 最大偏航=±{lim.max_yaw_deg}° | "
            f"HDMI-IN={lim.hdmi_in_active} | USB-HID={lim.usb_hid_active}"
        )

    arbiter = ModeArbiter(initial_wired=True, on_mode_change=_on_mode)
    chassis = ChassisSafetyController(arbiter=arbiter)

    # 1) 有线桌面工作站模式：尝试前进 0.15m/s + 左转 20°/s -> 前进必须被硬锁为 0
    f1 = chassis.build_drive_frame(linear_mps=0.15, angular_dps=20.0)
    parsed1 = chassis.parser.feed(f1)
    assert len(parsed1) == 1 and parsed1[0].payload_json()["v"] == 0.0

    # 2) 拔掉 Type-C 线 -> 自动切入无线自由模式
    arbiter.set_cable_attached(False)
    f2 = chassis.build_drive_frame(linear_mps=0.12, angular_dps=-15.0)
    parsed2 = chassis.parser.feed(f2)
    assert len(parsed2) == 1 and parsed2[0].payload_json()["v"] == 0.12

    # 3) 模拟左前轮接近桌沿（140mm > 65mm）-> 立即急停且拒绝后续移动
    stop_frame = chassis.update_cliff_sensors(fl=140, fr=25, bl=24, br=24)
    assert stop_frame is not None
    parsed_stop = chassis.parser.feed(stop_frame)
    assert len(parsed_stop) == 1 and parsed_stop[0].payload_json()["reason"] == "cliff_detected"

    f3 = chassis.build_drive_frame(linear_mps=0.10, angular_dps=0.0)
    parsed3 = chassis.parser.feed(f3)
    assert len(parsed3) == 1 and parsed3[0].payload_json()["reason"] == "cliff_lock"

    print(f"✅ Lumo One 仿真通过！成功编解码校验 {chassis.parser.frames_ok} 帧，CRC 错误 {chassis.parser.crc_errors}。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Lumo One 端侧代理")
    ap.add_argument("--sim", action="store_true", help="运行零硬件仿真自检")
    args = ap.parse_args()
    if args.sim:
        return run_simulation()
    arbiter = ModeArbiter(initial_wired=True)
    linux_state = arbiter.probe_linux_usb_c_attached()
    print(f"Lumo One Agent ready. mode={arbiter.mode.value}, linux_udc={linux_state}")
    print("提示：在无 Orange Pi 5 Plus 硬件的 Windows 电脑上可运行 --sim 进行完整仿真。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
