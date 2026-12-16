# Lumo Dock (PhoneBody) — 手机本体 + 360° 云台底座（路线二）

> 所属仓库：Lumo（哦莫）Monorepo · 与公共大脑 `../pc_controller/` 及路线一 `../lumo_one/` 共享统一协议 `Protocol v1 (0xA5 0x5A)`。

## 核心定位
让一台二手 **IPS LCD 安卓手机（参考主力机：小米 6 `sagit`，常亮不烧屏）** 充当机器人的脸、眼、耳与端侧感知大脑，搭配低成本 **ESP32-S3 360° 旋转 + 俯仰云台底座**：
1. **手机是主体，底座是配件**：即使脱离底座/脱离 PC，手机端依然能独立表情交互与对话；
2. **协议先行（三端字节级对齐）**：Python (`protocol/frame_v1.py`)、ESP32 C (`dock_firmware/main/dock_protocol.h`)、Android Kotlin (`android_app/.../FrameV1Codec.kt`) 三份编解码器严格共用同一套 `0xA5 0x5A` 帧头与 `CRC-16/CCITT-FALSE`；
3. **四链路自动仲裁**：按 `AOA (有线主) → CDC (串口原型) → Wi-Fi → BLE` 优先级自动切换与保底。

## 目录结构
```text
lumo_dock/
├── README.md
├── protocol/
│   └── frame_v1.py             # Python 版 §5 协议编解码 + 链路仲裁状态机 + 自测工具
├── dock_firmware/              # ESP32-S3 底座固件（双 USB 口 / 50Hz 云台控制环）
│   ├── README.md
│   └── main/
│       ├── dock_protocol.h     # C99 版 §5 帧格式与 CRC16 校验（字节级对齐）
│       └── dock_main.c         # 50Hz 运动限位环（偏航 ±120° / 俯仰 -20°~+45°）骨架
└── android_app/                # 小米 6 (Android 11+) Kotlin App 模块骨架
    ├── README.md
    └── app/src/main/java/com/lumo/phonebody/
        ├── protocol/FrameV1Codec.kt  # Kotlin 版 §5 帧编解码与流式解析
        └── ui/FaceState.kt           # 7 种拟人表情状态机 + 缓慢微位移保护
```

## 零硬件自测协议与链路仲裁（现在就能跑！）
```powershell
python lumo_dock/protocol/frame_v1.py --selftest
```
