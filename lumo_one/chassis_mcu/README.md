# Lumo One — 底盘安全协处理器固件说明 (ESP32-C3 / ESP32-S3)

> 硬件规范：必须选用乐鑫原厂已过 **SRRC / FCC / CE** 认证的金属屏蔽罩模组（`ESP32-C3-MINI-1` 或 `ESP32-S3-WROOM-1`）。

## 职责边界
- 与 Orange Pi 5 Plus 主脑通过 UART（115200/460800 bps）走统一 **`Protocol v1 (0xA5 0x5A + CRC16)`**；
- 独立以 **100 Hz** 轮询底盘四角 4 颗 `VL53L0X` 悬崖 ToF 传感器，一旦任一角读数 `> 65 mm`，**硬件层 10 ms 内直接刹停 TB6612FNG 电机**（不依赖 Linux 主脑反应，防死机跌落！）；
- 驱动 2 颗 N20 静音减速电机做差速微动与情绪摇头/点头动作；
- 上报 UPS 电池电量、充电状态与异常急停事件 (`BodyType.EVENT = 0x22`)。

## 规划引脚（ESP32-C3 参考）
| 外设 | GPIO | 说明 |
| --- | --- | --- |
| TB6612FNG 左电机 AIN1/AIN2/PWMA | IO2 / IO3 / IO4 | 20 kHz 静音 PWM（避开人耳可闻啸叫） |
| TB6612FNG 右电机 BIN1/BIN2/PWMB | IO5 / IO6 / IO7 | 20 kHz 静音 PWM |
| I2C SDA / SCL (4×VL53L0X + INA219) | IO8 / IO9 | XSHUT 分时分配独立 I2C 地址 |
| UART1 TX / RX（连 Orange Pi 5 Plus） | IO20 / IO21 | Protocol v1 `0xA5 0x5A` 帧通信 |
