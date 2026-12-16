# -*- coding: utf-8 -*-
"""
Lumo (咯莫) v2.0 — 统一身体通信协议 (Protocol v1) 与 BodyBackend 抽象层

设计目标：
  让 `pc_controller` 公共大脑无需关心底层硬件形态，通过同一套语义接口驱动三种“身体”：
    1. deskbot_s3_firmware (v1.x ESP32-S3 小板 — Wi-Fi TCP 19528 / UDP 19527)
    2. lumo_one            (路线一：Orange Pi 5 Plus 双轮一体机 — USB-C / Wi-Fi)
    3. lumo_dock           (路线二：PhoneBody 小米6 + ESP32-S3 360°云台底座 — AOA/CDC/Wi-Fi)

帧格式 (严格遵循 PhoneBody 技术规格书 §5.2，与 C / Kotlin 编解码器 100% 字节级一致)：
  +-------+-----+------+-------+-------+-------+---------+--------+
  | SOF   | VER | TYPE | FLAGS |  SEQ  |  LEN  | PAYLOAD | CRC16  |
  | 2B    | 1B  | 1B   | 1B    |  2B   |  2B   |  0..1024|  2B    |
  | A5 5A | 01  | u8   | u8    | u16LE | u16LE | bytes   | u16LE  |
  +-------+-----+------+-------+-------+-------+---------+--------+
  CRC-16/CCITT-FALSE (poly=0x1021, init=0xFFFF) 覆盖 VER..PAYLOAD 全部字节。
"""

from __future__ import annotations

import json
import struct
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Dict, List, Optional, Tuple


PROTO_SOF = b"\xA5\x5A"
PROTO_VER_V1 = 0x01
PROTO_MAX_PAYLOAD = 1024
PROTO_HEADER_FMT = "<2sBBBHH"  # SOF(2) VER(1) TYPE(1) FLAGS(1) SEQ(2) LEN(2) = 9 bytes
PROTO_HEADER_LEN = struct.calcsize(PROTO_HEADER_FMT)


class BodyFlag(IntEnum):
    NONE = 0x00
    ACK_REQ = 0x01
    RETX = 0x02
    FRAG = 0x04


class BodyType(IntEnum):
    # 链路与会话 (0x01..0x0F)
    HELLO = 0x01
    HELLO_ACK = 0x02
    PING_PONG = 0x03
    BYE = 0x04

    # 运动控制 (0x10..0x1F)
    SERVO_SET = 0x10
    MOTOR_SET = 0x11
    GESTURE = 0x12
    MOTION_STOP = 0x13
    MOTION_STATE = 0x14

    # 传感与环境 (0x20..0x2F)
    SENSOR_EVT = 0x20
    SENSOR_REQ = 0x21
    EVENT = 0x22

    # 交互与状态 (0x30..0x3F)
    EXPR = 0x30
    LED = 0x31
    CHARGE = 0x32
    VOLUME = 0x33
    ATTENTION = 0x34

    # 音频流 (0x40..0x4F)
    AUDIO_UP = 0x40
    AUDIO_DOWN = 0x41
    AUDIO_CTRL = 0x42


class BodyErr(IntEnum):
    OK = 0x00
    BAD_PARAM = 0x01
    BUSY = 0x02
    OUT_OF_RANGE = 0x03
    NOT_READY = 0x04
    POWER_LOW = 0x05
    OVERHEAT = 0x06
    CRC_ERROR = 0x07
    LIMIT_HIT = 0x08


def crc16_ccitt_false(data: bytes) -> int:
    """标准 CRC-16/CCITT-FALSE (poly=0x1021, init=0xFFFF, xorout=0x0000)."""
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


@dataclass
class BodyFrame:
    pkt_type: int
    payload: bytes = b""
    seq: int = 0
    flags: int = 0
    ver: int = PROTO_VER_V1

    def payload_json(self) -> Dict[str, Any]:
        if not self.payload:
            return {}
        return json.loads(self.payload.decode("utf-8"))


def encode_frame(
    pkt_type: int,
    payload: bytes | Dict[str, Any] = b"",
    seq: int = 0,
    flags: int = 0,
    ver: int = PROTO_VER_V1,
) -> bytes:
    """将控制 JSON 或裸 PCM 载荷编码为 Protocol v1 二进制帧。"""
    if isinstance(payload, dict):
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    else:
        raw = bytes(payload)
    if len(raw) > PROTO_MAX_PAYLOAD:
        raise ValueError(f"Payload too large: {len(raw)} > {PROTO_MAX_PAYLOAD}")
    header = struct.pack(
        PROTO_HEADER_FMT,
        PROTO_SOF,
        ver & 0xFF,
        int(pkt_type) & 0xFF,
        int(flags) & 0xFF,
        seq & 0xFFFF,
        len(raw),
    )
    crc = crc16_ccitt_false(header[2:] + raw)
    return header + raw + struct.pack("<H", crc)


class FrameParser:
    """流式字节解析器：自动在串口/TCP 粘包与丢字节场景下重新同步 0xA5 0x5A 并校验 CRC16。"""

    def __init__(self):
        self._buf = bytearray()
        self.crc_errors = 0
        self.frames_ok = 0

    def feed(self, chunk: bytes) -> List[BodyFrame]:
        if chunk:
            self._buf.extend(chunk)
        out: List[BodyFrame] = []
        while True:
            idx = self._buf.find(PROTO_SOF)
            if idx < 0:
                # 保留末尾可能是 0xA5 的 1 个字节
                if len(self._buf) > 1:
                    del self._buf[:-1]
                break
            if idx > 0:
                del self._buf[:idx]
            if len(self._buf) < PROTO_HEADER_LEN + 2:
                break
            _sof, ver, pkt_type, flags, seq, length = struct.unpack_from(PROTO_HEADER_FMT, self._buf, 0)
            if length > PROTO_MAX_PAYLOAD:
                # 伪帧头，跳过 2 字节重新搜索
                del self._buf[:2]
                self.crc_errors += 1
                continue
            total_len = PROTO_HEADER_LEN + length + 2
            if len(self._buf) < total_len:
                break
            body = bytes(self._buf[2:PROTO_HEADER_LEN + length])
            rx_crc = struct.unpack_from("<H", self._buf, PROTO_HEADER_LEN + length)[0]
            calc_crc = crc16_ccitt_false(body)
            if rx_crc != calc_crc:
                del self._buf[:2]
                self.crc_errors += 1
                continue
            payload = bytes(self._buf[PROTO_HEADER_LEN:PROTO_HEADER_LEN + length])
            del self._buf[:total_len]
            self.frames_ok += 1
            out.append(BodyFrame(pkt_type=pkt_type, payload=payload, seq=seq, flags=flags, ver=ver))
        return out


@dataclass
class BodyCapabilities:
    route: str  # "deskbot_s3" | "lumo_one" | "lumo_dock" | "simulator"
    has_camera: bool = True
    has_wheels: bool = False
    has_pan_tilt: bool = False
    has_hid_gadget: bool = False
    has_cliff_sensors: bool = False
    max_pan_deg: float = 0.0
    max_pitch_deg: float = 0.0


@dataclass
class BodyTelemetry:
    connected: bool = False
    route: str = "unknown"
    mode: str = "wireless"  # "wired_station" | "wireless_free" | "docked"
    pan_deg: float = 0.0
    pitch_deg: float = 0.0
    expression: str = "calm"
    battery_pct: Optional[int] = None
    presence: bool = True
    cliff_alert: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)
    updated_at: float = field(default_factory=time.time)


class BodyBackend(ABC):
    """统一身体抽象基类（对齐 Stack-chan MCP 工具语义：see / say / face / sense / move）。"""

    @abstractmethod
    def capabilities(self) -> BodyCapabilities:
        ...

    @abstractmethod
    def telemetry(self) -> BodyTelemetry:
        ...

    @abstractmethod
    def face(self, expr: str, duration_ms: int = 2500) -> bool:
        """设置表情：calm / thinking / happy / sleepy / shy / smug / pouty / alert。"""
        ...

    @abstractmethod
    def gesture(self, name: str, angle_deg: float = 0.0) -> bool:
        """执行身体手势：nod / shake / tilt / look_at / home。"""
        ...

    @abstractmethod
    def move_wheels(self, linear_mps: float, angular_dps: float, duration_ms: int = 400) -> bool:
        """移动底盘（仅 Lumo One 无线模式支持；有线模式自动限制平动仅允许原地轻转）。"""
        ...

    @abstractmethod
    def stop_motion(self) -> bool:
        """紧急停止全部电机/舵机。"""
        ...

    def nod(self) -> bool:
        return self.gesture("nod")

    def shake(self) -> bool:
        return self.gesture("shake")

    def look_at(self, angle_deg: float) -> bool:
        return self.gesture("look_at", angle_deg=angle_deg)


class SimulatedBodyBackend(BodyBackend):
    """零硬件仿真身体：用于在无新硬件时端到端调试 Lumo One / Lumo Dock 指令与动作。"""

    def __init__(self, route: str = "lumo_one", log_cb=None):
        self._route = route
        self._log = log_cb or (lambda _m: None)
        self._seq = 0
        self._caps = BodyCapabilities(
            route=route,
            has_camera=True,
            has_wheels=(route == "lumo_one"),
            has_pan_tilt=(route == "lumo_dock"),
            has_hid_gadget=(route == "lumo_one"),
            has_cliff_sensors=True,
            max_pan_deg=120.0 if route == "lumo_dock" else 25.0,
            max_pitch_deg=45.0 if route == "lumo_dock" else 0.0,
        )
        self._state = BodyTelemetry(
            connected=True,
            route=route,
            mode="wired_station" if route == "lumo_one" else "docked",
            battery_pct=92,
        )
        self.tx_history: List[Tuple[int, Dict[str, Any]]] = []

    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) & 0xFFFF
        return self._seq

    def capabilities(self) -> BodyCapabilities:
        return self._caps

    def telemetry(self) -> BodyTelemetry:
        self._state.updated_at = time.time()
        return self._state

    def face(self, expr: str, duration_ms: int = 2500) -> bool:
        payload = {"expr": expr, "ms": int(duration_ms)}
        _ = encode_frame(BodyType.EXPR, payload, seq=self._next_seq())
        self._state.expression = expr
        self.tx_history.append((int(BodyType.EXPR), payload))
        self._log(f"[SimBody:{self._route}] 表情 -> {expr} ({duration_ms}ms)")
        return True

    def gesture(self, name: str, angle_deg: float = 0.0) -> bool:
        payload = {"gesture": name, "angle": round(float(angle_deg), 1)}
        _ = encode_frame(BodyType.GESTURE, payload, seq=self._next_seq())
        if name == "look_at":
            lim = self._caps.max_pan_deg
            self._state.pan_deg = max(-lim, min(lim, float(angle_deg)))
        elif name == "home":
            self._state.pan_deg = 0.0
            self._state.pitch_deg = 0.0
        self.tx_history.append((int(BodyType.GESTURE), payload))
        self._log(f"[SimBody:{self._route}] 动作 -> {name} (angle={angle_deg:.1f}°)")
        return True

    def move_wheels(self, linear_mps: float, angular_dps: float, duration_ms: int = 400) -> bool:
        if not self._caps.has_wheels:
            return False
        if self._state.mode == "wired_station" and abs(linear_mps) > 1e-4:
            self._log(f"[SimBody:{self._route}] 有线模式锁定前后行走，已自动清零线速度，仅保留转向")
            linear_mps = 0.0
        payload = {
            "v": round(float(linear_mps), 3),
            "w": round(float(angular_dps), 1),
            "ms": int(duration_ms),
        }
        _ = encode_frame(BodyType.MOTOR_SET, payload, seq=self._next_seq())
        self.tx_history.append((int(BodyType.MOTOR_SET), payload))
        self._log(f"[SimBody:{self._route}] 底盘 -> v={payload['v']}m/s w={payload['w']}°/s ({duration_ms}ms)")
        return True

    def stop_motion(self) -> bool:
        _ = encode_frame(BodyType.MOTION_STOP, {"reason": "user_stop"}, seq=self._next_seq())
        self.tx_history.append((int(BodyType.MOTION_STOP), {"reason": "user_stop"}))
        self._log(f"[SimBody:{self._route}] 急停 MOTION_STOP 已下发")
        return True
