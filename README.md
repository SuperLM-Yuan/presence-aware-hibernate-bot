# DeskBot-S3

> **English summary** — A desktop companion robot built on ESP32-S3.
>
> - **Presence detection** — dims or turns off the PC screen (DDC/CI) when you leave the desk
> - **Voice chat** — local faster-whisper ASR → LLM → edge-tts, audio streamed to the board over Wi-Fi
> - **Object recognition** — say "what is this?" and a camera frame is sent to a vision model
> - **Hardware** — ESP32-S3-N16R8 (16MB flash + 8MB PSRAM) · OV3660 · INMP441 · MAX98357A · SPI LCD
> - **PC side** — Python 3.11+ · tkinter · faster-whisper · edge-tts · bleak
> - **Quick start** — flash the firmware → `pip install -r pc_controller/requirements.txt` → run `启动桌面控屏助手.bat`
> - **Prebuilt Windows app** — see [Releases](../../releases)
>
> *Detailed documentation below is written in Chinese.*

---

一个跑在 **ESP32-S3** 上的桌面小机器人：能看（人脸/在座检测 + 拍照识物）、能听、能说，
并联动 PC 端做屏幕亮度/息屏控制。

- 板子负责：摄像头、麦克风、喇叭、LCD、Wi-Fi/BLE
- PC 负责：语音识别（faster-whisper）、大模型对话、TTS（edge-tts）、屏幕控制（DDC/CI）

---

## 功能

| 功能 | 说明 |
|---|---|
| 在座感知 | 摄像头 + ESP-DL 人脸检测，判断是否有人、占座比例，自动调暗/息屏 |
| 语音对话 | 板子麦克风 → PC 识别 → 大模型 → TTS → 板子喇叭 |
| 拍照识物 | 说「看看这是什么」，板子抓图交给视觉大模型描述 |
| 双通道通信 | Wi-Fi（UDP 心跳 + TCP 音频）+ BLE（配网与冗余指令） |
| 断网容错 | 模型离线加载、播放看门狗、断链自动重连 |

## 硬件

| 部件 | 型号 | 备注 |
|---|---|---|
| 主控 | ESP32-S3-WROOM-1 **N16R8**（16MB Flash + 8MB PSRAM） | 必须带 PSRAM，否则跑不动人脸检测 |
| 摄像头 | OV3660 / OV2640（DVP） | OV3660 需应用 `patches/sccb-ng.c` |
| 麦克风 | INMP441 / CU041（I2S，32bit 立体声） | 代码混合 L+R，L/R 脚接法不影响 |
| 功放 | MAX98357A / NS4168（I2S，16bit 单声道） | 模块 SD/EN 脚需接高电平，否则静音 |
| 显示屏 | SPI LCD（320×240） | 亮屏模式下占用 USB 引脚，故 USB 串口不可用 |

引脚定义见 [`deskbot_s3_firmware/main/board_pins.h`](deskbot_s3_firmware/main/board_pins.h)。

## 快速开始

### 1. 编译烧录固件

需要 **ESP-IDF 5.5.x**：

```bash
cd deskbot_s3_firmware
idf.py set-target esp32s3
idf.py build
idf.py -p COM3 flash
```

> 若 `idf.py` 报 `cryptography<45` 版本冲突（新版 venv 常见），可直接用 ninja：
> ```bash
> ninja -C build
> ```
> 烧录（BOOT+RESET 进下载模式后）：
> ```bash
> esptool --chip esp32s3 -p COM3 -b 921600 write_flash \
>   0x0 build/bootloader/bootloader.bin \
>   0x8000 build/partition_table/partition-table.bin \
>   0x10000 build/deskbot_s3.bin
> ```

### 2. 运行 PC 端

**方式 A：源码运行（推荐，可改）**

```bash
cd pc_controller
pip install -r requirements.txt
启动桌面控屏助手.bat
```

**方式 B：直接跑 exe**

到 [Releases](../../releases) 下载 `DeskBot-S3-win64.zip`，解压后双击 `DeskBot-S3.exe`。
首次启动会提示下载语音模型（约 460MB，走 hf-mirror 国内镜像）。

### 3. 给板子配网

没配过网时，板子会同时做两件事：蓝牙广播 `DeskBot-S3-Setup-XXXX`，并打开一个没有密码的热点 `DeskBot-S3-XXXX`（XXXX 是这块板 MAC 的末四位，屏幕上也能看到）。

1. 手机连接这个热点。系统弹出登录页，或浏览器打开 `192.168.4.1`
2. 填写机器人要加入的 **2.4GHz** 网络（家里的 Wi-Fi，或电脑开的移动热点）
3. 连上后热点会关掉。打开电脑上的控制软件，列表里出现这台机器人，选中后点「连接」
4. 以后要再加一台，重复上面的配网，它会自己出现在列表里。也可以「手动添加」填 IP

电脑旁没有手机时，仍可以在控制软件里填写 Wi-Fi，点「推送 Wi-Fi 给设备」。软件会临时连一次蓝牙把网络写进去。

### 4. 配置大模型

「AI 语音对话」页选择预设（默认智谱 GLM-4V-Flash 有免费额度），填自己的 API Key → 保存。

## 目录结构

```
deskbot_s3_firmware/          ESP32-S3 固件
  main/
    main.cpp                  主循环：摄像头+人脸检测+控屏逻辑
    voice_audio.cpp           I2S 麦克风/喇叭 + VAD + TCP 音频协议
    link_manager.cpp          Wi-Fi/BLE/UDP 通信与状态上报
    display_ui.cpp            LCD 界面
    board_pins.h              引脚定义
  patches/sccb-ng.c           相机 SCCB 修复补丁（重要，见下）
  sdkconfig / sdkconfig.defaults / partitions.csv / dependencies.lock

pc_controller/                PC 端（Python + tkinter）
  deskbot_pc.py               UI、DDC 控屏、BLE/UDP/TCP 链路
  ai_gateway.py               语音识别、大模型、TTS
  requirements.txt
  启动桌面控屏助手.bat         运行入口
```

## 常见问题

**Wi-Fi 一直连不上 / 报 `ESP_ERR_NO_MEM (0x101)`**
板子内部 RAM 不够 `esp_wifi_init` 分配。本项目已把 Wi-Fi 缓冲压到最小值、数据缓存降到 32KB。
若你改了 `sdkconfig`，注意 `STATIC_RX_BUFFER_NUM` 合法范围是 2..25，写 0 会被静默丢弃。

**相机报 `0xFFFFFFFF` / 画面全黑**
OV3660 在新版 IDF 的 I2C 驱动下 repeated-start 读寄存器会失败。
应用补丁：
```bash
cp deskbot_s3_firmware/patches/sccb-ng.c \
   deskbot_s3_firmware/managed_components/espressif__esp32-camera/driver/sccb-ng.c
```
详见 [`patches/README.md`](deskbot_s3_firmware/patches/README.md)。

**说话没反应**
看 PC 端日志：`[语音] 麦克风电平 峰值=` 长期 0~50 说明麦克风没信号（查接线）；
有电平但没 `[ASR] 听到` 说明模型没下载好（首次需联网）。

**exe 版识别很慢**
exe 打包版默认用 CPU。想用 GPU，把 `nvidia-cublas-cu12` / `nvidia-cudnn-cu12` 的
`bin` 目录内容拷到 exe 同级的 `cuda\` 文件夹即可（速度可快 20 倍以上）。

## 已知限制

- **半双工**：喇叭播放时麦克风停止采集（没有回声消除），播放期间说话会丢失
- VAD 断句灵敏度是手感参数，在 `voice_audio.cpp` 的 `mic_loop()` 里调（默认静音 0.9s 断句）
- 高清抓拍（800×600）已改为直接使用 320×240 帧软编码，避免相机重初始化卡死

## License

MIT（如需其他协议请自行修改）
