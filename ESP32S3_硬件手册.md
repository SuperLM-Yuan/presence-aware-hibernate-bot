# ESP32S3-CAM（华小爱）开发板硬件手册

> 本文档通过对本机原厂固件（`00_Factory_Backup/factory_0x0_7MB.bin`）进行反汇编与板级电路核验生成，所有 GPIO 引脚均为 **100% 实测精确值**。

---

## 一、基本信息与原厂备份

| 项目 | 参数 |
| --- | --- |
| 模组型号 | `ESP32-S3-N16R8`（QFN56, rev v0.2） |
| Flash / PSRAM | **16 MB Quad Flash** / **8 MB Octal PSRAM**（注意 `IO35/36/37` 被 PSRAM 占用不可用） |
| 无线能力 | Wi-Fi 2.4GHz 802.11 b/g/n + Bluetooth 5 (LE) |
| MAC 地址（本板） | `e8:f6:0a:8a:86:90` |
| 原厂固件身份 | `xiaozhi-esp32` v1.8.5（ESP-IDF v5.5.1，编译于 2025-10-26） |
| 对应开源板型 | `bread-compact-wifi-s3cam` (`CompactWifiBoardS3Cam`) |
| 原厂完整备份 | [factory_0x0_7MB.bin](file:///e:/AiManyWorkSpaces/Esp32BanSmallDevelopment/SchoolGaveSmallBan/00_Factory_Backup/factory_0x0_7MB.bin)（含 Bootloader + 分区表 + 唤醒词模型 + 完整原厂 APP） |

### 恢复原厂固件命令（随时可刷回“华小爱”出厂状态）
进入下载模式（按住 `BOOT` 键再按 `RESET` 键，或关开关 → 按住 `BOOT` → 开开关），确认 COM 口后运行：
```powershell
& "D:\Espidf555\Espressif\python_env\idf5.5_py3.11_env\Scripts\python.exe" -m esptool --chip esp32s3 -p COM6 -b 921600 write_flash 0x0 "E:\AiManyWorkSpaces\Esp32BanSmallDevelopment\SchoolGaveSmallBan\00_Factory_Backup\factory_0x0_7MB.bin"
```

---

## 二、原厂分区表（16MB Flash）

| 分区名 | 类型 | 子类型 | 偏移地址 | 大小 | 用途 |
| --- | --- | --- | --- | --- | --- |
| `nvs` | data | nvs | `0x9000` | 16 KB | 配置与 Wi-Fi 存储 |
| `otadata` | data | ota | `0xd000` | 8 KB | OTA 启动槽切换 |
| `phy_init` | data | phy | `0xf000` | 4 KB | 射频校准参数 |
| `model` | data | spiffs | `0x10000` | 960 KB | ESP-SR 离线语音唤醒词模型 |
| `ota_0` | app | ota_0 | `0x100000` | 6 MB | 主程序槽 0（原厂固件所在） |
| `ota_1` | app | ota_1 | `0x700000` | 6 MB | 主程序槽 1（OTA 备份） |

---

## 三、完整外设与精确 GPIO 引脚映射表

### 3.1 显示屏（1.54 寸方形 ST7789 SPI 彩屏，240×240）

> ⚠️ **极度重要的硬件冲突提示**：
> 本板为了省引脚，将屏幕的 **`SCLK` 和 `MOSI` 物理连接到了 `GPIO 19` 和 `GPIO 20`**（即 ESP32-S3 原生 USB 的 `D-` / `D+` 引脚）！
> * **现象**：只要固件初始化了屏幕，原生 USB 串口就会断开（Windows 提示“无法识别的 USB 设备”），这**不是板子坏了**，而是硬件复用机制。
> * **烧录方法**：每次需要 USB 烧录时，先按住 **`BOOT`** 再按一下 **`RESET`**（屏幕保持黑屏），进入 ROM 下载模式即可恢复 `COM6` 正常烧录。
> * **同时亮屏 + 连电脑通信的推荐方式**：**BLE 蓝牙低功耗直连台式机**（0 线缆冲突、0 校园网名额）或 **Windows 电脑开移动热点 / 家庭局域网 Wi-Fi**！

| 信号名 | GPIO | 说明 |
| --- | --- | --- |
| `LCD_SCLK` | **IO19** | `SPI3_HOST` 时钟（与 USB D- 物理复用！） |
| `LCD_MOSI` | **IO20** | `SPI3_HOST` 数据（与 USB D+ 物理复用！） |
| `LCD_CS` | **IO45** | 片选 |
| `LCD_DC` | **IO47** | 数据/命令切换 |
| `LCD_RST` | **IO21** | 复位 |
| `LCD_BL` | **IO38** | PWM 背光（高电平亮，25 kHz，非反相） |
| 屏幕参数 | — | `ST7789`，`240×240`，RGB565，SPI Mode 3，40 MHz，`offset_y = 80`，`invert_color = true`，`mirror_y = true` |

### 3.2 摄像头（OV3660，24-Pin DVP）

| 信号名 | GPIO | 说明 |
| --- | --- | --- |
| `CAM_XCLK` | **IO15** | 20 MHz 时钟输出 |
| `CAM_SIOD (SDA)` | **IO4** | SCCB I2C 数据 |
| `CAM_SIOC (SCL)` | **IO5** | SCCB I2C 时钟 |
| `CAM_VSYNC` | **IO6** | 场同步 |
| `CAM_HREF` | **IO7** | 行同步 |
| `CAM_PCLK` | **IO13** | 像素时钟 |
| `CAM_D0 (Y2)` ~ `CAM_D7 (Y9)` | **IO11, IO9, IO8, IO10, IO12, IO18, IO17, IO16** | 8 位并行数据线 |
| `CAM_PWDN` / `CAM_RESET` | `-1` / `-1` | 硬件默认使能，软件不控 |
| 镜像配置 | — | `vflip = 1`, `hmirror = 0` |

### 3.3 音频系统（无编解码器 Simplex 双 I2S 方案）

| 模块 | 信号名 | GPIO | 说明 |
| --- | --- | --- | --- |
| **喇叭功放（U6, MAX98357A 类）** | `I2S_SPK_BCLK` | **IO40** | 输出采样率 24 kHz |
| | `I2S_SPK_WS (LRC)` | **IO41** | |
| | `I2S_SPK_DOUT` | **IO39** | |
| **数字麦克风（U8, CU21 4730）** | `I2S_MIC_SCK` | **IO2** | 输入采样率 16 kHz |
| | `I2S_MIC_WS` | **IO1** | |
| | `I2S_MIC_DIN (SD)` | **IO42** | |

### 3.4 按键、灯珠与供电

| 外设 | GPIO / 说明 |
| --- | --- |
| `BOOT` 按键 | **IO0**（低电平按下；下载模式键 / 用户唤醒交互键） |
| `RESET` 按键 | 硬件 `EN` 复位 |
| `SW1` / `SW2` / `RGB1` | 板载侧键与 WS2812 彩灯（预留，可在测试固件中按需启用） |
| 供电与电池 | 内置锂电池（`JP1`）+ 底部物理电源开关 + Type-C 5V 充电 |
| 不可用引脚 | `IO35 / IO36 / IO37`（八线 PSRAM 占用） |

---

## 四、电脑端双屏控屏验证记录

* 已验证两块外接显示器（`H27T22` + `Sculptor`）均可通过 Windows 原生 `dxva2.dll`（DDC/CI）直接读写 `0~100%` 硬件亮度，无需额外驱动。
* Windows 控屏守护程序位置：[deskbot_pc.py](file:///e:/AiManyWorkSpaces/Esp32BanSmallDevelopment/SchoolGaveSmallBan/pc_controller/deskbot_pc.py)
