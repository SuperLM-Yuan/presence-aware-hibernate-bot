# Lumo Dock — ESP32-S3 云台底座固件 (`dock_firmware`)

> 严格遵循 `PhoneBody 技术规格书 v1.0` §4.3 与 §5：底座 MCU **只做身体**（50 Hz 运动控制环、硬/软限位、传感器采集、供电/充电开关），绝不碰大模型和用户隐私数据。

## 规划引脚（ESP32-S3 双 USB 口开发板 / `ESP32-S3-MINI-1` 认证模组）
| 功能 | GPIO | 接口 | 说明 |
| --- | --- | --- | --- |
| 下盘 360° 步进 STEP / DIR / EN | IO4 / IO5 / IO6 | GPIO | 配合 DRV8825/A4988，v1 有线软限位 ±120° |
| 上盘俯仰舵机 (MG996R / DS3218) | IO7 | LEDC 50 Hz | 软限位 -20° ~ +45° |
| 环境/桌沿/IMU/电流 I2C 总线 | IO8 (SDA) / IO9 (SCL) | I2C | SHT31(0x44), BMP280(0x76), MPU6050(0x68), INA219(0x40), VL53L0X×2 |
| 毫米波人体存在雷达 LD2410C | IO10 / IO11 | UART1 | 精准判断人走/在座 |
| 手机充电支路开关（发售版） | IO14 | GPIO | 控制电池充电 40%~80%，不切断 AOA VBUS |
| USB OTG（连手机） | IO19 / IO20 | USB-OTG | 原型走 CDC，正式版走 AOA Host |
| 调试串口 | IO43 / IO44 | UART0 | 烧录与日志保底 |

## 已完成基础骨架
- [dock_protocol.h](file:///E:/AiManyWorkSpaces/Esp32BanSmallDevelopment/SchoolGaveSmallBan/lumo_dock/dock_firmware/main/dock_protocol.h)：C99 版 `0xA5 0x5A` 帧编解码与 `CRC-16/CCITT-FALSE`（与 Python/Kotlin 100% 字节级一致）
- [dock_main.c](file:///E:/AiManyWorkSpaces/Esp32BanSmallDevelopment/SchoolGaveSmallBan/lumo_dock/dock_firmware/main/dock_main.c)：50 Hz 限位控制环与基础指令分发器骨架
