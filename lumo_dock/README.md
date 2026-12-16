# Lumo Dock (PhoneBody) — 通用手机本体 + 360° 云台底座（路线二）

> 所属仓库：Lumo（咯莫）Monorepo · 与公共大脑 `../pc_controller/` 及路线一 `../lumo_one/` 共享统一协议 `Protocol v1 (0xA5 0x5A)`。

## 核心愿景与产品定位
**面向普通消费者的通用“手机 + 底座”形态**：用户买回我们的通用云台底座，只要在**任意主流安卓手机（Android 9+，手头主力机或家里闲置旧手机均可）**上下载安装 Lumo 手机端 App，把手机放上可调宽度夹具（适配 62~82 mm 机身），插上 USB-C 或开启蓝牙即可自动与底座配对，立刻变身会转头、有表情、懂记忆的桌面 AI 伴侣！

> 注：开发阶段选用二手 **小米 6（`sagit`, IPS LCD 常亮不烧屏）** 仅作为低成本参考测试机，**App 与底座绝不绑定特定机型**；针对 OLED 手机内置深色背景 + 缓慢微位移防烧屏 + 亮度自适应保护。

1. **手机是主体，底座是配件**：即使脱离底座/脱离 PC，手机端 App 依然能独立表情交互与对话（定稿形象为 **「星眸小猫机 Astro-Cat + 柔桃微光腮红」**）；
2. **协议先行（三端字节级对齐）**：Python (`protocol/frame_v1.py`)、ESP32 C (`dock_firmware/main/dock_protocol.h`)、Android Kotlin (`android_app/.../FrameV1Codec.kt`) 三份编解码器严格共用同一套 `0xA5 0x5A` 帧头与 `CRC-16/CCITT-FALSE`；
3. **四链路自动仲裁**：按 `AOA (有线主) → CDC (串口原型) → Wi-Fi → BLE` 优先级自动切换与保底，手机插线即连，不插线也能蓝牙/Wi-Fi 无线配对；
4. **手机本体算力 + 无线纯图传（2026-12-17 架构增补）**：有线接电脑时可通过 UVC 视频采集/高速 USB 直看电脑画面；无线模式下 PC 端 `Lumo.exe` 仅作轻量增量无线图传发送器，由手机端本地 NPU 统一负责 OCR、记忆星图与日程提醒（支持主聊天模型与后台免费分析模型如 `glm-4.6-flash` 解耦），保证有线/无线拔插不断脑、不割裂记忆库；
5. **前置摄像头旁人感知 × 隐私渐进播报**：默认发现新日程或回座简报时仅发模糊隐私提示（如“明天有一场会议哦，想听详情可以问我”），将具体时间、群名与原文藏在追问上下文中等主人追问展开；手机端 App 后续调用前置镜头实时跑本地多人脸检测 + 主人识别，检测到身旁有他人时强制仅亮屏暗号不外放敏感细节，独处时按用户偏好自适应播报；
6. **环境读屏双模 & 知识星图 v2.1**：支持「本地 OCR 传字（省流）/ 多模态整窗识图（高准确）」自由切换，后续星图将升级实体级关系边、点星聚焦高亮与力导向星云聚团；
7. **安卓后台通知原生监听（杀手级优势）**：手机端 App 接入 Android 原生 **`NotificationListenerService`**（通知使用权），配合 PC 端 Windows `WinRT UserNotificationListener` 与 IMAP/CalDAV 邮件日历直连——**即使电脑未开、微信锁屏在后台**，也能 0 截屏、0 逆向封号风险地实时捕获微信/QQ/短信/12306/工作通知，自动沉淀记忆星图并在主人回座时隐私主动汇报。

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
