#pragma once
#include <stdint.h>
#include <stdbool.h>

enum PresenceState {
    STATE_PRESENT = 0,
    STATE_DIMMED  = 1,
    STATE_OFF     = 2,
};

enum UiPage {
    UI_PAGE_ROBOT   = 0,
    UI_PAGE_PC      = 1,
    UI_PAGE_CAMERA  = 2,
    UI_PAGE_COUNT   = 3,
};

struct PcTelemetry {
    int cpu = 0;
    int mem = 0;
    int up_kb = 0;
    int dn_kb = 0;
    char time_str[12] = "--:--";
    char date_str[12] = "--/--";
    int dim_sec = 30;
    int off_sec = 120;
    bool valid = false;
};

struct FaceBox {
    int x1 = 0, y1 = 0, x2 = 0, y2 = 0;
    float score = 0.0f;
    int kp[10] = {0};
    bool has_kp = false;
    int look_score = 0;
};

class DisplayUI {
public:
    bool init();
    void set_backlight(uint8_t percent);

    void render_robot(PresenceState state,
                      int away_sec,
                      int off_sec,
                      bool welcome_flash,
                      int face_cx_norm, // -100..100
                      int face_cy_norm, // -100..100
                      const char *conn_badge,
                      const PcTelemetry &pc,
                      int ai_state = 0,   // 0=IDLE, 1=LISTEN, 2=THINK, 3=SPEAK, 4=CURIOUS
                      int look_score = 0); // 0..100 frontal gaze score

    void render_pc_monitor(PresenceState state,
                           int away_sec,
                           const char *conn_badge,
                           const char *ip_str,
                           const PcTelemetry &pc);

    // Draws QVGA (320x240) or 240x240 RGB565 camera frame centered into 240x240 with face box overlay
    void render_camera_preview(const uint16_t *rgb565, int w, int h,
                               const FaceBox *box, bool has_face,
                               bool body_present, int occ_score,
                               PresenceState state, int away_sec);

    void render_banner(const char *line1, const char *line2, uint16_t accent_color);
    // phase 0 = 等用户配网，phase 1 = 正在连接用户填写的网络
    void render_setup(const char *ap_name, const char *ble_name, int phase, const char *ssid);

private:
    uint16_t *fb_ = nullptr;
    void *panel_ = nullptr;
    bool ready_ = false;
    uint32_t frame_cnt_ = 0;

    void flush();
    void clear(uint16_t color);
    void put_pixel(int x, int y, uint16_t color);
    void fill_rect(int x, int y, int w, int h, uint16_t color);
    void draw_rect(int x, int y, int w, int h, int thick, uint16_t color);
    void fill_round_rect(int x, int y, int w, int h, int r, uint16_t color);
    void fill_circle(int cx, int cy, int r, uint16_t color);
    void draw_char(int x, int y, char c, uint16_t fg, int scale);
    void draw_text(int x, int y, const char *s, uint16_t fg, int scale);
    void draw_text_center(int y, const char *s, uint16_t fg, int scale);
};

// RGB888 -> big-endian RGB565 (as expected by ST7789 over SPI)
static inline uint16_t rgb565_be(uint8_t r, uint8_t g, uint8_t b) {
    uint16_t c = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3);
    return (uint16_t)((c >> 8) | (c << 8));
}
