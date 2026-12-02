#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "display_ui.hpp"

typedef void (*CmdModeCallback)(bool usb_mode);
typedef void (*CmdWifiCallback)(const char *ssid, const char *pass);
typedef void (*TelemetryCallback)(const PcTelemetry &pc);
typedef void (*StageCallback)(const char *stage_msg);
typedef void (*CmdCalibBgCallback)();

class LinkManager {
public:
    void init(bool usb_mode,
              CmdModeCallback on_mode,
              CmdWifiCallback on_wifi,
              TelemetryCallback on_telemetry,
              StageCallback on_stage = nullptr,
              CmdCalibBgCallback on_calib_bg = nullptr);

    void send_event(const char *event_name, int faces, int away_sec, bool seated = false, int occ = 0);
    const char *conn_badge() const;
    const char *ip_string() const;

    void apply_wifi_credentials(const char *ssid, const char *pass);

    // Wi-Fi 诊断（供后台连接任务和心跳上报使用）
    int wifi_state() const { return wifi_state_; }
    const char *wifi_ssid() const { return wifi_ssid_; }
    const char *wifi_pass() const { return wifi_pass_; }
    const char *wifi_diag() const { return wifi_diag_; }
    void set_wifi_diag(const char *diag);
    // 记录"当前内部 RAM 分布快照"（tag=阶段字母），esp_wifi_init 失败时一并上报，用于定位谁吃掉了内部 RAM
    void mem_snap(char tag);
    // 语音链路状态（MCU→PC 上报，用于无串口时定位"说话没反应"）
    void set_voice_status(int mic_ok, int spk_ok, int rms, int in_speech) {
        v_mic_ok_ = mic_ok; v_spk_ok_ = spk_ok; v_rms_ = rms; v_speech_ = in_speech;
    }
    void set_attention_status(int look_now, int look_peak, int face_area_pct) {
        att_look_now_ = look_now;
        att_look_peak_ = look_peak;
        att_face_area_ = face_area_pct;
    }
    void set_bg_ready(bool ready) { bg_ready_ = ready; }
    // 由 app_main 主循环周期调用，推进 Wi-Fi 扫描/连接（不依赖独立任务）
    void wifi_poll();
    void on_wifi_disconnected(int reason);
    void on_wifi_got_ip(const char *ip);

    // Internal callbacks
    void handle_rx_line(const char *line, uint32_t reply_ip_be = 0);
    const char *device_name() const { return device_name_; }
    const char *setup_ble_name() const { return setup_ble_name_; }
    const char *device_id() const { return device_id_; }
    bool setup_ap_active() const { return setup_ap_; }
    bool wifi_connected() const { return wifi_connected_; }
    bool ble_connected() const { return ble_connected_; }
    void set_wifi_ip(const char *ip);
    void set_ble_connected(bool connected, uint16_t conn_handle);
    // st: 0=未配置SSID 1=连接中/重试中 2=已连上 3=扫描不到目标热点; reason: 最近一次断开原因码(esp_wifi 原因码)
    void set_wifi_state(int st, int reason);

private:
    int wifi_state_ = 0;
    int wifi_reason_ = 0;
    char wifi_ssid_[33] = "";
    char wifi_pass_[65] = "";
    char wifi_diag_[128] = "";
    char mem_snap_[64] = "";          // 形如 "n:248/22/7 u:.. b:.." 内部RAM 已用/空闲/最大块(KB)
    volatile int v_mic_ok_ = 0;       // 麦克风 I2S 是否初始化成功
    volatile int v_spk_ok_ = 0;       // 喇叭 I2S 是否初始化成功
    volatile int v_rms_ = 0;          // 当前麦克风 RMS
    volatile int v_speech_ = 0;       // 是否正在讲话（VAD 已触发）
    volatile int att_look_now_ = 0;   // 当前正对注视度 0..100
    volatile int att_look_peak_ = 0;  // 过去 4s 最高注视度 0..100
    volatile int att_face_area_ = 0;  // 主人脸占比 0..100
    int64_t wifi_try_start_ms_ = 0;   // 本次连接开始时间（超时检测）
    bool wifi_trying_ = false;
    int64_t wifi_next_try_ms_ = 0;    // 退避到下次尝试时间
    int wifi_busy_fail_cnt_ = 0;      // 连续"状态忙"次数，达阈值硬重启 Wi-Fi
    bool bg_ready_ = false;
    bool usb_mode_ = false;
    bool wifi_connected_ = false;
    bool ble_connected_ = false;
    uint16_t ble_conn_handle_ = 0;
    char ip_str_[24] = "";

    int udp_sock_ = -1;
    uint32_t pc_ip_be_ = 0; // Learned from incoming PC UDP packets, else broadcast

    CmdModeCallback on_mode_ = nullptr;
    CmdWifiCallback on_wifi_ = nullptr;
    TelemetryCallback on_telemetry_ = nullptr;
    CmdCalibBgCallback on_calib_bg_ = nullptr;

    char device_id_[16] = "";
    char device_name_[24] = "";
    char setup_ble_name_[32] = "";
    bool setup_ap_ = false;
    bool ap_netif_ready_ = false;
    bool portal_holding_sta_ = false;
    bool quiet_disconnect_ = false;
    int sta_fail_streak_ = 0;
    int64_t setup_ap_stop_ms_ = 0;
    int64_t setup_reopen_after_ms_ = 0;

    volatile bool pending_wifi_flag_ = false;
    char pending_ssid_[33] = "";
    char pending_pass_[65] = "";

    void load_identity_and_wifi();
    void commit_pending_wifi();
    void cache_nearby_ssids();
    bool configure_setup_ap();
    void reopen_setup_ap();
    void stop_setup_ap();
    void push_portal_status();
    void send_announce_to(uint32_t ip_be);
    void start_usb_link();
    void start_wifi_link();
    void start_ble_link();
    void send_udp(const char *json_line);
    void send_ble(const char *json_line);
};
