#pragma once
#include "driver/gpio.h"

// ============================================================
// 广州华商学院 ESP32S3-CAM (bread-compact-wifi-s3cam) 实测精确引脚
// ============================================================

// 1. 1.54" ST7789 240x240 SPI LCD
//    注意: SCLK=IO19, MOSI=IO20 与 ESP32-S3 原生 USB 物理复用!
#define PIN_LCD_SCLK        GPIO_NUM_19
#define PIN_LCD_MOSI        GPIO_NUM_20
#define PIN_LCD_MISO        GPIO_NUM_NC
#define PIN_LCD_CS          GPIO_NUM_45
#define PIN_LCD_DC          GPIO_NUM_47
#define PIN_LCD_RST         GPIO_NUM_21
#define PIN_LCD_BL          GPIO_NUM_38
#define LCD_WIDTH           240
#define LCD_HEIGHT          240
#define LCD_OFFSET_Y        80

// 2. OV3660 24-Pin DVP Camera
#define PIN_CAM_PWDN        -1
#define PIN_CAM_RESET       -1
#define PIN_CAM_XCLK        GPIO_NUM_15
#define PIN_CAM_SIOD        GPIO_NUM_4
#define PIN_CAM_SIOC        GPIO_NUM_5
#define PIN_CAM_VSYNC       GPIO_NUM_6
#define PIN_CAM_HREF        GPIO_NUM_7
#define PIN_CAM_PCLK        GPIO_NUM_13
#define PIN_CAM_D0          GPIO_NUM_11
#define PIN_CAM_D1          GPIO_NUM_9
#define PIN_CAM_D2          GPIO_NUM_8
#define PIN_CAM_D3          GPIO_NUM_10
#define PIN_CAM_D4          GPIO_NUM_12
#define PIN_CAM_D5          GPIO_NUM_18
#define PIN_CAM_D6          GPIO_NUM_17
#define PIN_CAM_D7          GPIO_NUM_16

// 3. I2S 音频 (预留给阶段 2 AI 语音对话)
#define PIN_SPK_BCLK        GPIO_NUM_40
#define PIN_SPK_WS          GPIO_NUM_41
#define PIN_SPK_DOUT        GPIO_NUM_39
#define PIN_MIC_SCK         GPIO_NUM_2
#define PIN_MIC_WS          GPIO_NUM_1
#define PIN_MIC_SD          GPIO_NUM_42

// 4. 按键
#define PIN_BTN_BOOT        GPIO_NUM_0
