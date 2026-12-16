# Lumo Dock (PhoneBody) — 通用安卓手机 App (`android_app`)

> 产品定位：**通用 Android 9+ (arm64-v8a) 伴侣 App** —— 用户购买底座后，在任意闲置或主力安卓手机上安装本 App，即可通过 USB-C（AOA/CDC）或 BLE/Wi-Fi 一键配对底座。开发期以 **小米 6 (`sagit`, IPS LCD)** 作为低成本参考测试机，同时完整适配任意分辨率屏幕与 OLED 防烧屏保护。

## 模块分层（遵循规格书 §6.1）
- `protocol/FrameV1Codec.kt`：与 Python / C99 100% 字节级一致的 `0xA5 0x5A` + `CRC-16/CCITT-FALSE` 流式编解码器（已完成）
- `ui/FaceState.kt`：7 种拟人表情状态机 + 60fps 眨眼节律 + **OLED/LCD 通用缓慢微位移防烧屏保护**（已完成）
- 后续迭代：
  - `P0`：自适应分辨率 Compose/Canvas 60fps 全屏表情渲染 + 前台常亮服务 (`WakeLock`) + 首次启动硬件能力自适应检测页（不再死绑单一机型）
  - `P1`：USB AOA/CDC 自动识别 + BLE 扫码/一键配对底座 + CameraX 前置人脸注视度
  - `P2`：集成 `sherpa-onnx` Android AAR（按手机内存自适应开关端侧 Silero VAD + CAM++ 声纹 + 流式 ASR）
