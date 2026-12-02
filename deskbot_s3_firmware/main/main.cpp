#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_system.h"
#include "esp_heap_caps.h"
#include "nvs_flash.h"
#include "nvs.h"
#include "driver/gpio.h"
#include "esp_camera.h"
#include "img_converters.h"
#include "human_face_detect.hpp"

extern "C" void cam_set_psram_mode(bool enable);

#include "board_pins.h"
#include "display_ui.hpp"
#include "link_manager.hpp"
#include "voice_audio.hpp"
#include "freertos/semphr.h"

static const char *TAG = "DESKBOT";

static DisplayUI g_ui;
static LinkManager g_link;
static VoiceAudio g_voice;
static SemaphoreHandle_t g_cam_mutex = nullptr;
static PcTelemetry g_pc;
static volatile bool g_usb_mode = false;
static volatile bool g_pending_reboot_mode = false;
static volatile bool g_target_usb_mode = false;
static volatile bool g_pending_calib_bg = false;
static bool g_cam_ok = false;
static esp_err_t g_cam_err = ESP_OK;

// ============================================================
// 轻量化占座检测 (40x30 零均值归一化灰度前景对比 + 帧间微动)
//   - 在座维持 (PRESENT): 识别到人脸 OR 占座轮廓 OR 轻微人体活动 -> 绝不开始倒计时
//   - 唤醒亮屏 (DIM/OFF): 严格仅识别到正脸才唤醒，防止空椅/光线/路人误点亮
// ============================================================
static constexpr int GRID_W = 40;
static constexpr int GRID_H = 30;
static constexpr int GRID_N = GRID_W * GRID_H;

struct SeatOccupancy {
    int8_t prev_norm[GRID_N] = {0};
    int8_t bg_norm[GRID_N] = {0};
    bool has_prev = false;
    bool has_bg = false;
    bool bg_dirty = false; // 背景被自适应更新，需异步写回 NVS

    // 空座位背景持久化：重启后直接从 NVS 恢复，无需每次手动采集
    bool load_bg_from_nvs() {
        nvs_handle_t h;
        if (nvs_open("deskbot", NVS_READONLY, &h) != ESP_OK) return false;
        uint8_t ver = 0;
        size_t len = GRID_N;
        bool ok = (nvs_get_u8(h, "bgver", &ver) == ESP_OK && ver == 1 &&
                   nvs_get_blob(h, "seatbg", bg_norm, &len) == ESP_OK && len == GRID_N);
        nvs_close(h);
        has_bg = ok;
        bg_dirty = false;
        return ok;
    }

    void save_bg_to_nvs() {
        if (!has_bg) return;
        nvs_handle_t h;
        if (nvs_open("deskbot", NVS_READWRITE, &h) == ESP_OK) {
            nvs_set_blob(h, "seatbg", bg_norm, GRID_N);
            nvs_set_u8(h, "bgver", 1);
            nvs_commit(h);
            nvs_close(h);
        }
        bg_dirty = false;
    }

    void extract_norm(const uint16_t *rgb565_be, int w, int h, int8_t *out) {
        int sum = 0;
        uint8_t raw[GRID_N];
        int sx = w / GRID_W;
        int sy = h / GRID_H;
        for (int gy = 0; gy < GRID_H; ++gy) {
            const uint16_t *row = rgb565_be + (gy * sy + sy / 2) * w;
            for (int gx = 0; gx < GRID_W; ++gx) {
                uint16_t p = row[gx * sx + sx / 2];
                // Big-endian RGB565 -> host RGB565
                uint16_t v = (uint16_t)((p >> 8) | (p << 8));
                int r = ((v >> 11) & 0x1F) << 3;
                int g = ((v >> 5) & 0x3F) << 2;
                int b = (v & 0x1F) << 3;
                uint8_t y = (uint8_t)((r * 3 + g * 6 + b) / 10);
                raw[gy * GRID_W + gx] = y;
                sum += y;
            }
        }
        int mean = sum / GRID_N;
        for (int i = 0; i < GRID_N; ++i) {
            int d = (int)raw[i] - mean;
            if (d > 127) d = 127;
            if (d < -127) d = -127;
            out[i] = (int8_t)d;
        }
    }

    // 返回 occ_score (0..100, 与空座背景的前景结构差异占比) 和 motion_score (0..100)
    void analyze(const uint16_t *rgb565_be, int w, int h, int &occ_score, int &motion_score, bool capture_bg_now) {
        int8_t cur[GRID_N];
        extract_norm(rgb565_be, w, h, cur);

        if (capture_bg_now) {
            memcpy(bg_norm, cur, GRID_N);
            has_bg = true;
            bg_dirty = true;
        }

        int mot_cnt = 0;
        int occ_cnt = 0;
        int roi_total = 0;

        for (int gy = 3; gy < GRID_H - 1; ++gy) {
            for (int gx = 4; gx < GRID_W - 4; ++gx) {
                int idx = gy * GRID_W + gx;
                roi_total++;
                if (has_prev && abs((int)cur[idx] - (int)prev_norm[idx]) > 16) {
                    mot_cnt++;
                }
                if (has_bg && abs((int)cur[idx] - (int)bg_norm[idx]) > 15) {
                    occ_cnt++;
                }
            }
        }

        memcpy(prev_norm, cur, GRID_N);
        has_prev = true;

        motion_score = roi_total > 0 ? (mot_cnt * 100) / roi_total : 0;
        occ_score = (has_bg && roi_total > 0) ? (occ_cnt * 100) / roi_total : 0;
    }

    // 确认无人且画面静止时缓慢适应环境光渐变
    void adapt_empty_bg() {
        if (!has_prev) return;
        if (!has_bg) {
            memcpy(bg_norm, prev_norm, GRID_N);
            has_bg = true;
            bg_dirty = true;
            return;
        }
        for (int i = 0; i < GRID_N; ++i) {
            bg_norm[i] = (int8_t)(((int)bg_norm[i] * 7 + (int)prev_norm[i]) / 8);
        }
        bg_dirty = true;
    }
};

static SeatOccupancy g_seat;

static bool load_usb_mode() {
    uint8_t v = 0;
    nvs_handle_t h;
    if (nvs_open("deskbot", NVS_READONLY, &h) == ESP_OK) {
        nvs_get_u8(h, "usb_mode", &v);
        nvs_close(h);
    }
    return v != 0;
}

static void save_usb_mode(bool usb) {
    nvs_handle_t h;
    if (nvs_open("deskbot", NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_u8(h, "usb_mode", usb ? 1 : 0);
        nvs_commit(h);
        nvs_close(h);
    }
}

static void on_cmd_mode(bool usb_mode) {
    g_target_usb_mode = usb_mode;
    g_pending_reboot_mode = true;
}

static void on_cmd_wifi(const char *ssid, const char *pass) {
    g_link.apply_wifi_credentials(ssid, pass);
}

static void on_pc_telemetry(const PcTelemetry &pc) {
    g_pc = pc;
}

static void on_cmd_calib_bg() {
    g_pending_calib_bg = true;
}

static void on_link_stage(const char *msg) {
    if (!g_usb_mode) {
        char title[24];
        snprintf(title, sizeof(title), "DESKBOT RST:%d", (int)esp_reset_reason());
        g_ui.render_banner(title, msg, rgb565_be(56, 217, 255));
    }
}

static bool init_camera(pixformat_t fmt = PIXFORMAT_RGB565, framesize_t fsize = FRAMESIZE_QVGA, int fb_cnt = 2) {
    camera_config_t cfg = {};
    cfg.pin_pwdn = PIN_CAM_PWDN;
    cfg.pin_reset = PIN_CAM_RESET;
    cfg.pin_xclk = PIN_CAM_XCLK;
    cfg.pin_sccb_sda = PIN_CAM_SIOD;
    cfg.pin_sccb_scl = PIN_CAM_SIOC;
    cfg.pin_d7 = PIN_CAM_D7;
    cfg.pin_d6 = PIN_CAM_D6;
    cfg.pin_d5 = PIN_CAM_D5;
    cfg.pin_d4 = PIN_CAM_D4;
    cfg.pin_d3 = PIN_CAM_D3;
    cfg.pin_d2 = PIN_CAM_D2;
    cfg.pin_d1 = PIN_CAM_D1;
    cfg.pin_d0 = PIN_CAM_D0;
    cfg.pin_vsync = PIN_CAM_VSYNC;
    cfg.pin_href = PIN_CAM_HREF;
    cfg.pin_pclk = PIN_CAM_PCLK;

    cfg.xclk_freq_hz = 16000000;
    cfg.ledc_timer = LEDC_TIMER_1;
    cfg.ledc_channel = LEDC_CHANNEL_1;
    cfg.pixel_format = fmt;
    cfg.frame_size = fsize;
    cfg.jpeg_quality = 10;
    cfg.fb_count = fb_cnt;
    cfg.fb_location = CAMERA_FB_IN_PSRAM;
    cfg.grab_mode = CAMERA_GRAB_LATEST;

    // 启用 ESP32-S3 硬件 PSRAM EDMA 直传模式：0 KB 内部大块 DMA 占用，BLE+Wi-Fi 后 100% 稳过且支持随时切 800x600 JPEG!
    cam_set_psram_mode(true);

    esp_err_t err = esp_camera_init(&cfg);
    if (err != ESP_OK) {
        vTaskDelay(pdMS_TO_TICKS(100));
        cfg.fb_count = 1;
        cfg.xclk_freq_hz = 12000000;
        err = esp_camera_init(&cfg);
    }
    g_cam_err = err;
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Camera init failed: 0x%x", err);
        return false;
    }

    sensor_t *s = esp_camera_sensor_get();
    if (s) {
        s->set_vflip(s, 1);
        s->set_hmirror(s, 0);
        s->set_brightness(s, 1);
        s->set_contrast(s, 1);
        s->set_saturation(s, 0);
        s->set_sharpness(s, 2);
        s->set_whitebal(s, 1);
        s->set_awb_gain(s, 1);
        s->set_bpc(s, 1);
        s->set_wpc(s, 1);
        s->set_lenc(s, 1);
    }
    return true;
}

// 在 Core 1 上初始化摄像头，确保 DVP/DMA 中断完全落到 Core 1，绝不与 Core 0 的 BLE/Wi-Fi 抢中断触发 INT_WDT!
struct CamInitReq {
    pixformat_t fmt;
    framesize_t fsize;
    int fb_cnt;
    bool result;
    SemaphoreHandle_t done;
};

static void cam_init_core1_task(void *arg) {
    auto *req = (CamInitReq *)arg;
    req->result = init_camera(req->fmt, req->fsize, req->fb_cnt);
    xSemaphoreGive(req->done);
    vTaskDelete(nullptr);
}

static bool init_camera_core1(pixformat_t fmt = PIXFORMAT_RGB565, framesize_t fsize = FRAMESIZE_QVGA, int fb_cnt = 2) {
    // 堆上分配：超时时任务可能还在引用它，绝不能让它指向已销毁的栈变量
    auto *req = new CamInitReq{ fmt, fsize, fb_cnt, false, xSemaphoreCreateBinary() };
    if (xTaskCreatePinnedToCore(cam_init_core1_task, "cam_init1", 4096, req, 5, nullptr, 1) != pdPASS) {
        ESP_LOGE(TAG, "cam_init1 task create failed");
        vSemaphoreDelete(req->done);
        delete req;
        return false;
    }
    // 有限等待：原来 portMAX_DELAY 一旦相机初始化卡住，会把调用它的语音线程永久锁死
    bool waited = (xSemaphoreTake(req->done, pdMS_TO_TICKS(15000)) == pdTRUE);
    bool result = waited && req->result;
    if (waited) {
        vSemaphoreDelete(req->done);
        delete req;
    } else {
        ESP_LOGE(TAG, "camera init timeout (15s), abandoning");
    }
    return result;
}

// 无线/音频初始化完成后再开启暗光均衡曝光参数，提升夜间/背光室内场景的人脸与注视检出率
static void apply_camera_antiblur() {
    sensor_t *s = esp_camera_sensor_get();
    if (s) {
        s->set_exposure_ctrl(s, 1);
        s->set_aec2(s, 1);                         // 开启 DSP 暗光自动曝光补偿，避免夜间背光画面过暗丢人脸
        s->set_ae_level(s, 1);                     // 曝光补偿 +1 档，提升五官对比度
        s->set_gain_ctrl(s, 1);
        s->set_gainceiling(s, GAINCEILING_32X);    // 提高暗光增益上限，兼顾亮度与快门速度
    }
}

// 给视觉大模型抓一张 JPEG。**不再走"deinit 相机 -> 重初始化成 SVGA -> 拍 -> 切回 QVGA"**：
// 实测这个重初始化在 PSRAM EDMA 模式下会卡 15 秒以上（正好耗光 init_camera_core1 的超时），
// 而且它同步阻塞在语音线程里，导致 TTS 完全下不来（用户看到的就是"说'请让我看看'之后没反应"）。
// 现在直接拿当前 QVGA 画面软编码 JPEG，50~150ms 完成，稳定可靠；
// 320x240 对 GLM-4V 识别桌面物品已经够用。
static size_t capture_hd_svga_jpeg(uint8_t **out_buf) {
    *out_buf = nullptr;
    if (!g_cam_mutex || xSemaphoreTake(g_cam_mutex, pdMS_TO_TICKS(2500)) != pdTRUE) {
        return 0;
    }
    size_t out_len = 0;
    if (g_cam_ok) {
        camera_fb_t *f = esp_camera_fb_get();
        if (f) {
            uint8_t *jbuf = nullptr;
            size_t jlen = 0;
            if (frame2jpg(f, 85, &jbuf, &jlen) && jbuf && jlen > 0) {
                *out_buf = jbuf;
                out_len = jlen;
            }
            esp_camera_fb_return(f);
        }
    }
    xSemaphoreGive(g_cam_mutex);
    return out_len;
}

static void init_boot_button() {
    gpio_config_t io = {};
    io.pin_bit_mask = (1ULL << PIN_BTN_BOOT);
    io.mode = GPIO_MODE_INPUT;
    io.pull_up_en = GPIO_PULLUP_ENABLE;
    io.pull_down_en = GPIO_PULLDOWN_DISABLE;
    io.intr_type = GPIO_INTR_DISABLE;
    gpio_config(&io);
}

static void mute_speaker_pins() {
    gpio_config_t io = {};
    io.pin_bit_mask = (1ULL << PIN_SPK_BCLK) | (1ULL << PIN_SPK_WS) | (1ULL << PIN_SPK_DOUT);
    io.mode = GPIO_MODE_OUTPUT;
    gpio_config(&io);
    gpio_set_level(PIN_SPK_BCLK, 0);
    gpio_set_level(PIN_SPK_WS, 0);
    gpio_set_level(PIN_SPK_DOUT, 0);
}

// 基于 ESP-DL MNP 输出的 5 个面部关键点（几何排序：上2=双眼、中1=鼻尖、下2=双嘴角）
// 实时估算用户正对机器人的“注视度” (0..100)，用于捕捉“瞥一眼就说话”的自然交互意图。
static int compute_look_score(const dl::detect::result_t &r, int img_w, int img_h, int &out_area_pct) {
    int bw = r.box[2] - r.box[0];
    int bh = r.box[3] - r.box[1];
    if (bw < 1) bw = 1;
    if (bh < 1) bh = 1;
    int total_px = (img_w > 0 && img_h > 0) ? (img_w * img_h) : (320 * 240);
    int area_pct = (bw * bh * 100) / total_px;
    if (area_pct > 100) area_pct = 100;
    out_area_pct = area_pct;

    auto clamp01 = [](float v) -> float {
        if (v < 0.0f) return 0.0f;
        if (v > 1.0f) return 1.0f;
        return v;
    };

    if (r.keypoint.size() < 10) {
        float base = clamp01((r.score - 0.40f) / 0.50f);
        return (int)(20.0f + base * 65.0f);
    }

    struct Pt { int x; int y; };
    Pt pts[5];
    for (int i = 0; i < 5; ++i) {
        pts[i] = { r.keypoint[2 * i], r.keypoint[2 * i + 1] };
    }
    // 按 y 升序排列：0,1=双眼，2=鼻尖，3,4=双嘴角（与模型具体关键点编号顺序无关）
    for (int i = 0; i < 5; ++i) {
        for (int j = i + 1; j < 5; ++j) {
            if (pts[j].y < pts[i].y) {
                Pt tmp = pts[i];
                pts[i] = pts[j];
                pts[j] = tmp;
            }
        }
    }
    Pt eye_l = (pts[0].x <= pts[1].x) ? pts[0] : pts[1];
    Pt eye_r = (pts[0].x <= pts[1].x) ? pts[1] : pts[0];
    Pt nose  = pts[2];
    Pt mou_l = (pts[3].x <= pts[4].x) ? pts[3] : pts[4];
    Pt mou_r = (pts[3].x <= pts[4].x) ? pts[4] : pts[3];

    float eye_w = (float)(eye_r.x - eye_l.x);
    if (eye_w < 6.0f) eye_w = 6.0f;
    float eye_mx = 0.5f * (float)(eye_l.x + eye_r.x);
    float eye_my = 0.5f * (float)(eye_l.y + eye_r.y);
    float mou_mx = 0.5f * (float)(mou_l.x + mou_r.x);
    float mou_my = 0.5f * (float)(mou_l.y + mou_r.y);

    // 1. 水平偏航（Yaw）：转头看显示器或跟旁边人说话时，鼻尖/嘴中心会明显偏离双眼中心
    float yaw_nose = fabsf((float)nose.x - eye_mx) / (0.5f * eye_w);
    float yaw_mou  = fabsf(mou_mx - eye_mx) / (0.5f * eye_w);
    float yaw_err  = 0.72f * yaw_nose + 0.28f * yaw_mou;
    float yaw_score = clamp01(1.0f - yaw_err * 0.85f);

    // 2. 俯仰（Pitch）：低头看键盘/手机时鼻尖相对眼-嘴比例偏大
    float face_h = mou_my - eye_my;
    if (face_h < 8.0f) face_h = 8.0f;
    float pitch_ratio = ((float)nose.y - eye_my) / face_h;
    float pitch_err = fabsf(pitch_ratio - 0.50f);
    float pitch_score = clamp01(1.0f - ((pitch_err > 0.14f) ? (pitch_err - 0.14f) * 2.2f : 0.0f));

    // 3. 检测置信度 + 人脸靠前程度加成
    float det_score = clamp01((r.score - 0.38f) / 0.48f);
    float score = (0.62f * yaw_score + 0.23f * pitch_score + 0.15f * det_score) * 100.0f;
    if (score < 0.0f) score = 0.0f;
    if (score > 100.0f) score = 100.0f;
    return (int)(score + 0.5f);
}

extern "C" void app_main(void) {
    g_cam_mutex = xSemaphoreCreateMutex();
    mute_speaker_pins();

    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ESP_ERROR_CHECK(nvs_flash_init());
    }

    init_boot_button();
    g_usb_mode = load_usb_mode();
    g_link.mem_snap('n');   // NVS 之后内部 RAM 快照

    // 空座位背景开机即从 NVS 恢复；缺失时进入"静止无人自动采集"流程，倒计时暂停
    bool bg_loaded = g_seat.load_bg_from_nvs();
    g_link.set_bg_ready(bg_loaded);
    ESP_LOGI(TAG, "Empty-seat background: %s", bg_loaded ? "loaded from NVS" : "missing (auto calibrate)");

    char title[24];
    snprintf(title, sizeof(title), "DESKBOT RST:%d", (int)esp_reset_reason());

    if (!g_usb_mode) {
        g_ui.init();
        g_link.mem_snap('u');   // LCD/SPI 起来后内部 RAM 快照
        g_ui.render_banner(title, "1/4 BLE+WIFI...", rgb565_be(56, 217, 255));
    }

    // 先在零摄像头总线干扰下安全启动 BLE + Wi-Fi；摄像头采用硬件 PSRAM EDMA，不再依赖内部 32KB 连续 DMA！
    vTaskDelay(pdMS_TO_TICKS(80));
    g_link.init(g_usb_mode, on_cmd_mode, on_cmd_wifi, on_pc_telemetry, on_link_stage, on_cmd_calib_bg);

    if (!g_usb_mode) {
        g_ui.render_banner(title, "2/4 CAMERA...", rgb565_be(56, 217, 255));
    }
    vTaskDelay(pdMS_TO_TICKS(80));
    g_cam_ok = init_camera_core1();
    if (g_cam_ok) {
        apply_camera_antiblur();
    }
    if (!g_usb_mode) {
        if (g_cam_ok) {
            g_ui.render_banner(title, "CAM OV3660 OK!", rgb565_be(64, 235, 155));
            vTaskDelay(pdMS_TO_TICKS(250));
        } else {
            char ebuf[32];
            snprintf(ebuf, sizeof(ebuf), "ERR:0x%X D:%uK", (unsigned)g_cam_err,
                     (unsigned)(heap_caps_get_largest_free_block(MALLOC_CAP_DMA) / 1024));
            g_ui.render_banner("CAMERA ERROR", ebuf, rgb565_be(255, 80, 80));
            vTaskDelay(pdMS_TO_TICKS(2000));
        }
    }

    if (!g_usb_mode) {
        g_ui.render_banner(title, "3/4 I2S VOICE...", rgb565_be(56, 217, 255));
        g_voice.init(capture_hd_svga_jpeg);
        g_voice.set_enabled(true);
    }

    if (!g_usb_mode) {
        g_ui.render_banner(title, "4/4 FACE AI...", rgb565_be(64, 235, 155));
    }
    vTaskDelay(pdMS_TO_TICKS(100));
    HumanFaceDetect *detector = new HumanFaceDetect(HumanFaceDetect::MSRMNP_S8_V1, false);
    detector->set_score_thr(0.35f, 0);
    detector->set_score_thr(0.40f, 1);

    PresenceState state = STATE_PRESENT;
    UiPage page = UI_PAGE_ROBOT;

    int64_t now_ms = esp_timer_get_time() / 1000;
    int64_t last_present_ms = now_ms;
    int64_t last_hb_ms = 0;
    int64_t welcome_until_ms = 0;
    int consec_face_hits = 0;
    int still_off_frames = 0;
    int auto_bg_frames = 0;          // 无背景时连续"静止+无人脸"计数，满足后自动采集
    int64_t last_bg_save_ms = -30000; // 自适应背景写 NVS 节流（30s 一次）
    int face_cx_norm = 0;
    int face_cy_norm = 0;
    int last_look_now = 0;
    int last_face_area = 0;
    int last_faces_found = 0;
    FaceBox last_best_box = {};
    struct GlanceEntry { int64_t ts_ms; int score; };
    GlanceEntry glance_ring[24] = {};
    int glance_head = 0;
    uint32_t loop_cnt = 0;

    bool btn_prev = false;
    int64_t btn_down_ms = 0;

    while (true) {
        loop_cnt++;
        now_ms = esp_timer_get_time() / 1000;

        // Wi-Fi 连接状态机由主循环驱动（扫描/连接/超时/退避），全程写诊断字段
        g_link.wifi_poll();
        // 语音链路状态上报（麦克风/喇叭是否就绪、当前 RMS、VAD 是否触发）
        g_link.set_voice_status(g_voice.mic_ok(), g_voice.spk_ok(),
                                g_voice.last_mic_rms(), g_voice.in_speech_now() ? 1 : 0);

        if (g_pending_reboot_mode) {
            save_usb_mode(g_target_usb_mode);
            if (!g_usb_mode) {
                g_ui.render_banner("SWITCH MODE", g_target_usb_mode ? "USB WIRED..." : "WIFI + BLE...", rgb565_be(64, 235, 155));
            }
            vTaskDelay(pdMS_TO_TICKS(700));
            esp_restart();
        }

        // BOOT 按键：短按切换屏幕页面，长按 3 秒切换 USB有线 / 亮屏无线模式
        bool btn_now = (gpio_get_level(PIN_BTN_BOOT) == 0);
        if (btn_now && !btn_prev) {
            btn_down_ms = now_ms;
        } else if (btn_now && btn_prev) {
            if (now_ms - btn_down_ms >= 3000) {
                bool next_usb = !g_usb_mode;
                save_usb_mode(next_usb);
                if (!g_usb_mode) {
                    g_ui.render_banner("MODE SWITCHED", next_usb ? "USB WIRED" : "WIFI + BLE", rgb565_be(255, 190, 60));
                }
                vTaskDelay(pdMS_TO_TICKS(800));
                esp_restart();
            }
        } else if (!btn_now && btn_prev) {
            int64_t held = now_ms - btn_down_ms;
            if (held >= 40 && held < 2500 && !g_usb_mode) {
                page = (UiPage)((page + 1) % UI_PAGE_COUNT);
            }
        }
        btn_prev = btn_now;

        int faces_found = 0;
        int occ_score = 0;
        int motion_score = 0;
        bool body_present = false;
        FaceBox best_box = {};
        camera_fb_t *fb = nullptr;
        bool locked_cam = false;
        if (g_cam_ok && g_cam_mutex && xSemaphoreTake(g_cam_mutex, pdMS_TO_TICKS(30)) == pdTRUE) {
            locked_cam = true;
            fb = esp_camera_fb_get();
        }

        if (fb) {
            bool do_calib = g_pending_calib_bg;
            if (do_calib) {
                g_pending_calib_bg = false;
                if (!g_usb_mode) {
                    g_ui.render_banner("EMPTY SEAT", "BG SAVED!", rgb565_be(64, 235, 155));
                    vTaskDelay(pdMS_TO_TICKS(450));
                }
            }

            // 1. 极速占座轮廓 + 微动检测 (<2ms)
            g_seat.analyze((const uint16_t *)fb->buf, fb->width, fb->height, occ_score, motion_score, do_calib);
            if (do_calib) {
                g_seat.save_bg_to_nvs(); // 手动标定结果立即持久化，重启不再丢失
                g_link.set_bg_ready(true);
                ESP_LOGI(TAG, "Empty-seat background saved to NVS");
            }

            // 判定“人(物体)仍在座位上”：有空座参照图时看前景占座占比 >= 15%，或画面有明显活动 >= 6%
            bool seated_by_bg = g_seat.has_bg && (occ_score >= 15);
            bool active_motion = (motion_score >= 6);
            body_present = seated_by_bg || active_motion;

            // 2. 人脸检测与 5 关键点注视度估计：
            //    - 在 DIMMED / OFF 状态：每帧都跑，用于「看一眼立刻亮屏」
            //    - 在说话期间（in_speech_now）：每帧都跑，精准捕捉“瞥一眼说话”
            //    - 在 PRESENT 状态：取景页每 3 帧、表情页每 2 帧跑一次，兼顾流畅与捕捉 0.4s 瞥视
            bool speaking_now = g_voice.in_speech_now();
            bool run_face = (state != STATE_PRESENT) || speaking_now ||
                            (page == UI_PAGE_CAMERA && (loop_cnt % 3 == 0)) ||
                            (page != UI_PAGE_CAMERA && (loop_cnt % 2 == 0));
            if (run_face) {
                dl::image::img_t img = {
                    .data = fb->buf,
                    .width = (uint16_t)fb->width,
                    .height = (uint16_t)fb->height,
                    .pix_type = dl::image::DL_IMAGE_PIX_TYPE_RGB565,
                };
                auto &results = detector->run(img);
                faces_found = (int)results.size();
                last_faces_found = faces_found;
                if (faces_found > 0) {
                    const dl::detect::result_t *best = nullptr;
                    for (const auto &r : results) {
                        if (!best || r.score > best->score) best = &r;
                    }
                    if (best) {
                        best_box.x1 = best->box[0];
                        best_box.y1 = best->box[1];
                        best_box.x2 = best->box[2];
                        best_box.y2 = best->box[3];
                        best_box.score = best->score;
                        if (best->keypoint.size() >= 10) {
                            for (int k = 0; k < 10; ++k) best_box.kp[k] = best->keypoint[k];
                            best_box.has_kp = true;
                        }
                        int area_pct = 0;
                        int look_sc = compute_look_score(*best, fb->width, fb->height, area_pct);
                        best_box.look_score = look_sc;
                        last_look_now = look_sc;
                        last_face_area = area_pct;

                        int cx = (best_box.x1 + best_box.x2) / 2;
                        int cy = (best_box.y1 + best_box.y2) / 2;
                        face_cx_norm = ((cx - (int)fb->width / 2) * 100) / ((int)fb->width / 2);
                        face_cy_norm = ((cy - (int)fb->height / 2) * 100) / ((int)fb->height / 2);
                        last_best_box = best_box;
                    }
                } else {
                    last_look_now = 0;
                    last_face_area = 0;
                    last_best_box = {};
                }
                glance_ring[glance_head] = { now_ms, last_look_now };
                glance_head = (glance_head + 1) % 24;
            } else {
                faces_found = last_faces_found;
                best_box = last_best_box;
            }

            // 计算过去 6 秒内的最高注视度（即便用户在开口前几秒短暂瞥了一眼也能记住）
            int look_recent_peak = last_look_now;
            for (int i = 0; i < 24; ++i) {
                if (glance_ring[i].ts_ms > 0 && (now_ms - glance_ring[i].ts_ms) <= 6000) {
                    if (glance_ring[i].score > look_recent_peak) {
                        look_recent_peak = glance_ring[i].score;
                    }
                }
            }
            g_voice.update_gaze(last_look_now, look_recent_peak, last_faces_found, last_face_area);
            g_link.set_attention_status(last_look_now, look_recent_peak, last_face_area);
        }

        // ============================================================
        // 核心状态机：
        //   - PRESENT（使用中）：人脸 OR 占座轮廓 OR 微动 任意满足即不倒计时！
        //   - DIMMED / OFF（已暗/息屏）：严格仅「连续 2 帧检测到人脸」才唤醒亮屏！
        // ============================================================
        int dim_sec = g_pc.dim_sec > 0 ? g_pc.dim_sec : 30;
        int off_sec = g_pc.off_sec > dim_sec ? g_pc.off_sec : 120;
        int away_sec = (int)((now_ms - last_present_ms) / 1000);

        if (state == STATE_PRESENT) {
            if (!g_seat.has_bg) {
                // 尚无空座参照：暂停倒计时（防止"没采集就计秒"误暗屏）；
                // 画面连续静止且无人脸时自动采集背景并写 NVS，人坐在座位上则不会误采
                last_present_ms = now_ms;
                away_sec = 0;
                if (faces_found == 0 && motion_score <= 3 && loop_cnt > 30) {
                    if (++auto_bg_frames >= 12) {
                        g_seat.adapt_empty_bg();
                        g_seat.save_bg_to_nvs();
                        g_link.set_bg_ready(true);
                        auto_bg_frames = 0;
                        if (!g_usb_mode) {
                            g_ui.render_banner("EMPTY SEAT", "AUTO BG SAVED!", rgb565_be(64, 235, 155));
                            vTaskDelay(pdMS_TO_TICKS(300));
                        }
                        ESP_LOGI(TAG, "Empty-seat background auto-calibrated and saved to NVS");
                    }
                } else {
                    auto_bg_frames = 0;
                }
            } else if (faces_found > 0 || body_present) {
                last_present_ms = now_ms;
                away_sec = 0;
            } else if (away_sec >= off_sec) {
                state = STATE_OFF;
                still_off_frames = 0;
                g_link.send_event("off", 0, away_sec, false, occ_score);
                last_hb_ms = now_ms;
            } else if (away_sec >= dim_sec) {
                state = STATE_DIMMED;
                g_link.send_event("dim", 0, away_sec, false, occ_score);
                last_hb_ms = now_ms;
            }
        } else {
            // DIMMED 或 OFF：只认正脸唤醒！
            if (faces_found > 0) {
                consec_face_hits++;
                if (consec_face_hits >= 2) {
                    state = STATE_PRESENT;
                    last_present_ms = now_ms;
                    away_sec = 0;
                    consec_face_hits = 0;
                    still_off_frames = 0;
                    welcome_until_ms = now_ms + 2400;
                    g_link.send_event("wake", faces_found, 0, true, occ_score);
                    last_hb_ms = now_ms;
                }
            } else {
                consec_face_hits = 0;
                if (state == STATE_DIMMED && away_sec >= off_sec) {
                    state = STATE_OFF;
                    still_off_frames = 0;
                    g_link.send_event("off", 0, away_sec, false, occ_score);
                    last_hb_ms = now_ms;
                } else if (state == STATE_OFF) {
                    // 息屏后若画面完全静止，自动缓慢学习/刷新空座位背景以适应环境光变化
                    if (motion_score <= 2) {
                        still_off_frames++;
                        if (still_off_frames >= 8) {
                            g_seat.adapt_empty_bg();
                            still_off_frames = 0;
                        }
                    } else {
                        still_off_frames = 0;
                    }
                }
            }
        }

        // 自适应更新的空座背景每 30s 最多写一次 NVS（避免频繁擦写）
        if (g_seat.bg_dirty && now_ms - last_bg_save_ms > 30000) {
            g_seat.save_bg_to_nvs();
            g_link.set_bg_ready(true);
            last_bg_save_ms = now_ms;
        }

        // 每 1.5s 发心跳同步状态
        if (now_ms - last_hb_ms >= 1500) {
            const char *ev = (state == STATE_PRESENT) ? "present" :
                             (state == STATE_DIMMED)  ? "dim" : "off";
            g_link.send_event(ev, faces_found, away_sec, body_present || (faces_found > 0), occ_score);
            last_hb_ms = now_ms;
        }

        if (!g_usb_mode && g_link.setup_ap_active() && g_link.wifi_state() != 2) {
            g_ui.render_setup(g_link.device_name(), g_link.setup_ble_name(),
                              g_link.wifi_state() == 0 ? 0 : 1, g_link.wifi_ssid());
        } else if (!g_usb_mode && g_link.wifi_state() == 1) {
            g_ui.render_banner("JOINING", g_link.wifi_ssid()[0] ? g_link.wifi_ssid() : "...", rgb565_be(255, 190, 60));
        } else if (!g_usb_mode) {
            if (page == UI_PAGE_CAMERA) {
                if (fb) {
                    g_ui.render_camera_preview((const uint16_t *)fb->buf, fb->width, fb->height,
                                               &best_box, faces_found > 0, body_present, occ_score,
                                               state, away_sec);
                } else {
                    char ebuf[28];
                    snprintf(ebuf, sizeof(ebuf), "ERR: 0x%X", (unsigned)g_cam_err);
                    g_ui.render_banner("NO CAMERA", ebuf, rgb565_be(255, 120, 60));
                }
            } else if (page == UI_PAGE_PC) {
                g_ui.render_pc_monitor(state, away_sec, g_link.conn_badge(), g_link.ip_string(), g_pc);
            } else {
                bool welcome = (now_ms < welcome_until_ms);
                const char *ui_badge = g_voice.client_connected() ? "PC OK" :
                                       g_link.ble_connected()     ? "BLE"   :
                                       g_link.wifi_connected()    ? "NO PC" : "WAIT";
                g_ui.render_robot(state, away_sec, off_sec, welcome,
                                  face_cx_norm, face_cy_norm, ui_badge, g_pc,
                                  (int)g_voice.ai_state(), last_look_now);
            }
        }

        if (fb) {
            esp_camera_fb_return(fb);
        }
        if (locked_cam && g_cam_mutex) {
            xSemaphoreGive(g_cam_mutex);
        }

        int delay_ms = (page == UI_PAGE_CAMERA) ? 5 : (state == STATE_OFF ? 320 : 140);
        vTaskDelay(pdMS_TO_TICKS(delay_ms));
    }
}
