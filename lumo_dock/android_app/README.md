# Lumo Dock (PhoneBody) — Android Kotlin App (`android_app`)

> 参考主力机：**小米 6 (`sagit`, 5.15" IPS LCD 常亮不烧屏, 骁龙 835, 6GB RAM, USB-C OTG, Android 11+)**。

## 模块分层（遵循规格书 §6.1）
- `protocol/FrameV1Codec.kt`：与 Python / C99 100% 字节级一致的 `0xA5 0x5A` + `CRC-16/CCITT-FALSE` 流式编解码器（已完成）
- `ui/FaceState.kt`：7 种拟人表情状态机 + 60fps 眨眼节律 + 防 LCD 残影微位移计算器（已完成）
- 后续迭代：
  - `P0`：Compose/Canvas 60fps 全屏表情渲染 + 前台常亮服务 (`WakeLock`) + 机型准入自检页
  - `P1`：USB CDC / AOA 链路连接底座 MCU + CameraX 前置人脸注视度
  - `P2`：集成 `sherpa-onnx` Android AAR（端侧 Silero VAD + CAM++ 声纹 + 流式 ASR）
