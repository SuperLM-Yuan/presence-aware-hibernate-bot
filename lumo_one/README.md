# Lumo One — 一体双模 AI 桌面机器人（路线一）

> 所属仓库：Lumo（哦莫）Monorepo · 与公共大脑 `../pc_controller/` 及路线二 `../lumo_dock/` 共享统一协议 `Protocol v1 (0xA5 0x5A)`。

## 核心定位
单机一体形态，基于 **Orange Pi 5 Plus (RK3588)** + 内置前脸 **MIPI-CSI 自动对焦镜头** + **Seeed reSpeaker Lite (XMOS XU316)** + **已过 SRRC/FCC/CE 认证无线模组 (Intel AX210/AP6275P & ESP32-C3/S3)** + **双轮静音微动底盘**：

| 工作模式 | 触发条件 | 运动策略 | 控电脑与读屏通道 |
| --- | --- | --- | --- |
| **桌面工作站模式 (`WIRED_STATION`)** | 插入超软硅胶 USB-C（DP Alt-Mode + USB 2.0 + PD） | **硬锁前后行走 (`v = 0`)**，允许原地 `±25°` 柔和转头防扯线 | 原生 HDMI-IN 低延迟读屏 + Linux ConfigFS USB Gadget 键鼠 |
| **无线灵动模式 (`WIRELESS_FREE`)** | 拔掉 Type-C 线，电池 UPS 供电 | 允许桌面小范围灵动走动，**4 路 VL53L0X 悬崖 ToF 硬件急停保护** | 同局域网 Wi-Fi 对接 `pc_controller` 公共大脑 |

## 目录结构
```text
lumo_one/
├── README.md
├── agent/
│   ├── mode_arbiter.py    # 有线桌面站 ↔ 无线自由走动 自动状态仲裁器
│   ├── chassis_safety.py  # 4 路悬崖急停守卫 + Protocol v1 (0xA5 0x5A) 底盘控制桥
│   └── main.py            # 端侧主进程入口（支持 --sim 零硬件电脑端仿真运行）
└── chassis_mcu/
    └── README.md          # ESP32-C3/S3 底盘安全协处理器引脚与对接说明
```

## 零硬件快速仿真运行（现在就能在 Windows 上跑！）
```powershell
python lumo_one/agent/main.py --sim
```
它将完整演练：
1. 有线插入时自动锁定前后行走、仅放行 `±25°` 原地转头；
2. 拔线切入无线自由模式后允许微动走动；
3. 模拟触发左前桌沿悬崖（`VL53L0X > 65mm`）瞬间硬件急停并下发 `MOTION_STOP (0x13)` 帧。
