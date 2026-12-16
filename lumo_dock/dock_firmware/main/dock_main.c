/*
 * Lumo Dock (PhoneBody) — ESP32-S3 云台底座固件骨架 (P0/P1)
 *
 * 核心职责：
 *   1. 50 Hz 运动插值与软限位保护（v1 有线服务环模式：下盘偏航 ±120°，上盘俯仰 -20°~+45°）
 *   2. 接收并响应 Protocol v1 (0xA5 0x5A) 指令（HELLO / PING / GESTURE / SERVO_SET / MOTION_STOP）
 *   3. 后续接入 LEDC 舵机 PWM、NEMA17 步进脉冲与 I2C/LD2410C 传感器采集
 */

#include <stdio.h>
#include <math.h>
#include "dock_protocol.h"

#define DOCK_PAN_MIN_DEG    (-120.0f)
#define DOCK_PAN_MAX_DEG    ( 120.0f)
#define DOCK_PITCH_MIN_DEG  ( -20.0f)
#define DOCK_PITCH_MAX_DEG  (  45.0f)
#define DOCK_CTRL_HZ        (  50.0f)

typedef struct {
    float pan_cur_deg;
    float pan_tgt_deg;
    float pitch_cur_deg;
    float pitch_tgt_deg;
    bool  estop;
    uint16_t tx_seq;
} dock_state_t;

static dock_state_t g_dock = {0};

static float clampf(float v, float lo, float hi) {
    if (v < lo) return lo;
    if (v > hi) return hi;
    return v;
}

/* 设置目标俯仰/偏航角并执行硬件级软限位钳位 */
body_err_t dock_set_target_angles(float pan_deg, float pitch_deg) {
    if (g_dock.estop) {
        return BODY_ERR_BUSY;
    }
    bool clamped = false;
    float p = clampf(pan_deg, DOCK_PAN_MIN_DEG, DOCK_PAN_MAX_DEG);
    float t = clampf(pitch_deg, DOCK_PITCH_MIN_DEG, DOCK_PITCH_MAX_DEG);
    if (fabsf(p - pan_deg) > 0.01f || fabsf(t - pitch_deg) > 0.01f) {
        clamped = true;
    }
    g_dock.pan_tgt_deg   = p;
    g_dock.pitch_tgt_deg = t;
    return clamped ? BODY_ERR_OUT_OF_RANGE : BODY_ERR_OK;
}

/* 50 Hz (每 20ms) 运动平滑插值控制步 */
void dock_control_step_50hz(void) {
    if (g_dock.estop) {
        return;
    }
    const float max_pan_step   = 180.0f / DOCK_CTRL_HZ;  /* 最大 180°/s */
    const float max_pitch_step = 120.0f / DOCK_CTRL_HZ;  /* 最大 120°/s */

    float dp = g_dock.pan_tgt_deg - g_dock.pan_cur_deg;
    if (fabsf(dp) <= max_pan_step) g_dock.pan_cur_deg = g_dock.pan_tgt_deg;
    else g_dock.pan_cur_deg += (dp > 0 ? max_pan_step : -max_pan_step);

    float dt = g_dock.pitch_tgt_deg - g_dock.pitch_cur_deg;
    if (fabsf(dt) <= max_pitch_step) g_dock.pitch_cur_deg = g_dock.pitch_tgt_deg;
    else g_dock.pitch_cur_deg += (dt > 0 ? max_pitch_step : -max_pitch_step);

    /* TODO(P1): 输出步进 STEP/DIR 脉冲与 LEDC 50Hz 舵机占空比 */
}

void dock_emergency_stop(void) {
    g_dock.estop = true;
    g_dock.pan_tgt_deg   = g_dock.pan_cur_deg;
    g_dock.pitch_tgt_deg = g_dock.pitch_cur_deg;
}

/* 组装一帧 HELLO 握手帧供 USB CDC / AOA / Wi-Fi 发送 */
size_t dock_build_hello_frame(uint8_t *buf, size_t cap) {
    const char *json = "{\"id\":\"lumo-dock-s3\",\"ver\":\"0.1.0\",\"pan\":[-120,120],\"pitch\":[-20,45]}";
    return lumo_encode_frame(
        buf, cap, BODY_HELLO, 0x00, ++g_dock.tx_seq,
        (const uint8_t *)json, (uint16_t)strlen(json)
    );
}
