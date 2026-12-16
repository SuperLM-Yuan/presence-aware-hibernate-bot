# -*- coding: utf-8 -*-
"""
Lumo Dock (PhoneBody) — §5 通信协议 v1 桥接 + 四链路优先级仲裁器 (AOA > CDC > Wi-Fi > BLE)

运行自测：
  python lumo_dock/protocol/frame_v1.py --selftest
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Dict, List, Optional

_PC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "pc_controller"))
if _PC_DIR not in sys.path:
    sys.path.insert(0, _PC_DIR)

from body_protocol import (  # noqa: E402
    BodyErr,
    BodyFlag,
    BodyFrame,
    BodyType,
    FrameParser,
    crc16_ccitt_false,
    encode_frame,
)


class LinkKind(IntEnum):
    """按规格书 §5.1 定义的链路优先级（数字越小优先级越高）。"""
    AOA = 1   # 有线主链路：底座当 USB Host 供电 + 控制
    CDC = 2   # USB 串口原型/兜底
    WIFI = 3  # 同 LAN TCP/UDP 无线链路
    BLE = 4   # 配网与极低带宽兜底


@dataclass
class LinkHealth:
    kind: LinkKind
    handshake_ok: bool = False
    recent_rtts_ms: List[float] = field(default_factory=list)
    last_rx_ts: float = 0.0

    def is_ready(self, now_ts: Optional[float] = None) -> bool:
        """就绪判据（§5.1）：握手成功 + 心跳连续 3 次 < 500ms 且 3 秒内有响应。"""
        now = now_ts if now_ts is not None else time.time()
        if not self.handshake_ok:
            return False
        if self.last_rx_ts <= 0 or (now - self.last_rx_ts) > 3.0:
            return False
        if len(self.recent_rtts_ms) < 3:
            return False
        return all(r < 500.0 for r in self.recent_rtts_ms[-3:])


class LinkArbiter:
    """四链路优先级仲裁器：自动选择最高优先级就绪链路，断线 3s 无响应自动降级，全断进入孤儿模式。"""

    def __init__(self):
        self.links: Dict[LinkKind, LinkHealth] = {k: LinkHealth(k) for k in LinkKind}
        self.active: Optional[LinkKind] = None
        self.orphan_mode: bool = True
        self.mute_until: float = 0.0  # 切换链路时保留 200ms 静音窗口，防爆音

    def report_handshake(self, kind: LinkKind, ok: bool, now_ts: Optional[float] = None):
        h = self.links[kind]
        h.handshake_ok = ok
        if ok:
            h.last_rx_ts = now_ts if now_ts is not None else time.time()
        else:
            h.recent_rtts_ms.clear()

    def report_pong(self, kind: LinkKind, rtt_ms: float, now_ts: Optional[float] = None):
        h = self.links[kind]
        h.last_rx_ts = now_ts if now_ts is not None else time.time()
        h.recent_rtts_ms.append(float(rtt_ms))
        if len(h.recent_rtts_ms) > 6:
            h.recent_rtts_ms = h.recent_rtts_ms[-6:]

    def evaluate(self, now_ts: Optional[float] = None) -> Optional[LinkKind]:
        now = now_ts if now_ts is not None else time.time()
        chosen: Optional[LinkKind] = None
        for kind in sorted(LinkKind):
            if self.links[kind].is_ready(now):
                chosen = kind
                break
        if chosen != self.active:
            self.active = chosen
            self.mute_until = now + 0.20  # 200ms 静音防爆音窗口
        self.orphan_mode = (self.active is None)
        return self.active


def run_selftest() -> int:
    print("=== Lumo Dock (PhoneBody) §5 协议 v1 + 四链路仲裁自测 ===")

    # 1) 测试标准测试向量 CRC16-CCITT-FALSE ("123456789" -> 0x29B1)
    assert crc16_ccitt_false(b"123456789") == 0x29B1, "CRC16 标准向量失败"

    # 2) 测试多帧拼接 + 前置脏字节丢弃 + 流式解析
    f_hello = encode_frame(BodyType.HELLO, {"id": "dock-01", "ver": "0.1.0", "caps": ["pan", "pitch", "tof"]}, seq=1)
    f_gest = encode_frame(BodyType.GESTURE, {"gesture": "nod", "angle": 12.5}, seq=2, flags=BodyFlag.ACK_REQ)
    f_expr = encode_frame(BodyType.EXPR, {"expr": "happy", "ms": 2000}, seq=3)

    parser = FrameParser()
    stream = b"\x00\xFF\x12" + f_hello + f_gest[:7]  # 故意半包截断
    got1 = parser.feed(stream)
    got2 = parser.feed(f_gest[7:] + f_expr)
    frames = got1 + got2
    assert len(frames) == 3, f"期望 3 帧，实际 {len(frames)}"
    assert frames[0].pkt_type == BodyType.HELLO and frames[0].payload_json()["id"] == "dock-01"
    assert frames[1].pkt_type == BodyType.GESTURE and frames[1].payload_json()["gesture"] == "nod"
    assert frames[2].pkt_type == BodyType.EXPR and frames[2].payload_json()["expr"] == "happy"

    # 3) 测试链路仲裁 AOA > CDC > Wi-Fi > BLE 及 3s 掉线降级
    arb = LinkArbiter()
    t0 = 1000.0
    arb.report_handshake(LinkKind.WIFI, True, t0)
    for dt in (0.1, 0.2, 0.3):
        arb.report_pong(LinkKind.WIFI, 22.0, t0 + dt)
    assert arb.evaluate(t0 + 0.5) == LinkKind.WIFI

    # AOA 上线 -> 自动升格到最高优先级 AOA
    arb.report_handshake(LinkKind.AOA, True, t0 + 0.6)
    for dt in (0.7, 0.8, 0.9):
        arb.report_pong(LinkKind.AOA, 8.0, t0 + dt)
    assert arb.evaluate(t0 + 1.0) == LinkKind.AOA

    # 模拟 AOA 拔线超过 3s，Wi-Fi 仍心跳存活 -> 自动无感降级回 Wi-Fi
    arb.report_pong(LinkKind.WIFI, 25.0, t0 + 4.5)
    assert arb.evaluate(t0 + 4.6) == LinkKind.WIFI

    # 全部超时 -> 进入孤儿模式（手机仍可独立运行表情和本地 VAD）
    assert arb.evaluate(t0 + 10.0) is None and arb.orphan_mode is True

    print(
        f"✅ Lumo Dock 协议与链路仲裁自测全部通过！\n"
        f"   CRC16('123456789')=0x29B1 | 流式粘包/半包解析 {parser.frames_ok} 帧 | "
        f"AOA↔Wi-Fi↔孤儿模式仲裁验证 OK"
    )
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        raise SystemExit(run_selftest())
    print("提示：运行 `python lumo_dock/protocol/frame_v1.py --selftest` 执行协议与链路仲裁自测。")
