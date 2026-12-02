#include "display_ui.hpp"
#include "board_pins.h"
#include <stdio.h>
#include <string.h>
#include <math.h>
#include "esp_log.h"
#include "esp_heap_caps.h"
#include "driver/spi_master.h"
#include "driver/ledc.h"
#include "esp_lcd_panel_io.h"
#include "esp_lcd_panel_vendor.h"
#include "esp_lcd_panel_ops.h"

static const char *TAG = "DISPLAY_UI";

// Minimal 5x7 uppercase/ASCII bitmap font (covers 0x20..0x7E)
static const uint8_t FONT5X7[95][5] = {
    {0x00,0x00,0x00,0x00,0x00}, // ' '
    {0x00,0x00,0x5F,0x00,0x00}, // '!'
    {0x00,0x07,0x00,0x07,0x00}, // '"'
    {0x14,0x7F,0x14,0x7F,0x14}, // '#'
    {0x24,0x2A,0x7F,0x2A,0x12}, // '$'
    {0x23,0x13,0x08,0x64,0x62}, // '%'
    {0x36,0x49,0x55,0x22,0x50}, // '&'
    {0x00,0x05,0x03,0x00,0x00}, // '''
    {0x00,0x1C,0x22,0x41,0x00}, // '('
    {0x00,0x41,0x22,0x1C,0x00}, // ')'
    {0x14,0x08,0x3E,0x08,0x14}, // '*'
    {0x08,0x08,0x3E,0x08,0x08}, // '+'
    {0x00,0x50,0x30,0x00,0x00}, // ','
    {0x08,0x08,0x08,0x08,0x08}, // '-'
    {0x00,0x60,0x60,0x00,0x00}, // '.'
    {0x20,0x10,0x08,0x04,0x02}, // '/'
    {0x3E,0x51,0x49,0x45,0x3E}, // '0'
    {0x00,0x42,0x7F,0x40,0x00}, // '1'
    {0x42,0x61,0x51,0x49,0x46}, // '2'
    {0x21,0x41,0x45,0x4B,0x31}, // '3'
    {0x18,0x14,0x12,0x7F,0x10}, // '4'
    {0x27,0x45,0x45,0x45,0x39}, // '5'
    {0x3C,0x4A,0x49,0x49,0x30}, // '6'
    {0x01,0x71,0x09,0x05,0x03}, // '7'
    {0x36,0x49,0x49,0x49,0x36}, // '8'
    {0x06,0x49,0x49,0x29,0x1E}, // '9'
    {0x00,0x36,0x36,0x00,0x00}, // ':'
    {0x00,0x56,0x36,0x00,0x00}, // ';'
    {0x08,0x14,0x22,0x41,0x00}, // '<'
    {0x14,0x14,0x14,0x14,0x14}, // '='
    {0x00,0x41,0x22,0x14,0x08}, // '>'
    {0x02,0x01,0x51,0x09,0x06}, // '?'
    {0x32,0x49,0x79,0x41,0x3E}, // '@'
    {0x7E,0x11,0x11,0x11,0x7E}, // 'A'
    {0x7F,0x49,0x49,0x49,0x36}, // 'B'
    {0x3E,0x41,0x41,0x41,0x22}, // 'C'
    {0x7F,0x41,0x41,0x22,0x1C}, // 'D'
    {0x7F,0x49,0x49,0x49,0x41}, // 'E'
    {0x7F,0x09,0x09,0x09,0x01}, // 'F'
    {0x3E,0x41,0x49,0x49,0x7A}, // 'G'
    {0x7F,0x08,0x08,0x08,0x7F}, // 'H'
    {0x00,0x41,0x7F,0x41,0x00}, // 'I'
    {0x20,0x40,0x41,0x3F,0x01}, // 'J'
    {0x7F,0x08,0x14,0x22,0x41}, // 'K'
    {0x7F,0x40,0x40,0x40,0x40}, // 'L'
    {0x7F,0x02,0x0C,0x02,0x7F}, // 'M'
    {0x7F,0x04,0x08,0x10,0x7F}, // 'N'
    {0x3E,0x41,0x41,0x41,0x3E}, // 'O'
    {0x7F,0x09,0x09,0x09,0x06}, // 'P'
    {0x3E,0x41,0x51,0x21,0x5E}, // 'Q'
    {0x7F,0x09,0x19,0x29,0x46}, // 'R'
    {0x46,0x49,0x49,0x49,0x31}, // 'S'
    {0x01,0x01,0x7F,0x01,0x01}, // 'T'
    {0x3F,0x40,0x40,0x40,0x3F}, // 'U'
    {0x1F,0x20,0x40,0x20,0x1F}, // 'V'
    {0x3F,0x40,0x38,0x40,0x3F}, // 'W'
    {0x63,0x14,0x08,0x14,0x63}, // 'X'
    {0x07,0x08,0x70,0x08,0x07}, // 'Y'
    {0x61,0x51,0x49,0x45,0x43}, // 'Z'
    {0x00,0x7F,0x41,0x41,0x00}, // '['
    {0x02,0x04,0x08,0x10,0x20}, // '\'
    {0x00,0x41,0x41,0x7F,0x00}, // ']'
    {0x04,0x02,0x01,0x02,0x04}, // '^'
    {0x40,0x40,0x40,0x40,0x40}, // '_'
    {0x00,0x01,0x02,0x04,0x00}, // '`'
    {0x20,0x54,0x54,0x54,0x78}, // 'a'
    {0x7F,0x48,0x44,0x44,0x38}, // 'b'
    {0x38,0x44,0x44,0x44,0x20}, // 'c'
    {0x38,0x44,0x44,0x48,0x7F}, // 'd'
    {0x38,0x54,0x54,0x54,0x18}, // 'e'
    {0x08,0x7E,0x09,0x01,0x02}, // 'f'
    {0x0C,0x52,0x52,0x52,0x3E}, // 'g'
    {0x7F,0x08,0x04,0x04,0x78}, // 'h'
    {0x00,0x44,0x7D,0x40,0x00}, // 'i'
    {0x20,0x40,0x44,0x3D,0x00}, // 'j'
    {0x7F,0x10,0x28,0x44,0x00}, // 'k'
    {0x00,0x41,0x7F,0x40,0x00}, // 'l'
    {0x7C,0x04,0x18,0x04,0x78}, // 'm'
    {0x7C,0x08,0x04,0x04,0x78}, // 'n'
    {0x38,0x44,0x44,0x44,0x38}, // 'o'
    {0x7C,0x14,0x14,0x14,0x08}, // 'p'
    {0x08,0x14,0x14,0x18,0x7C}, // 'q'
    {0x7C,0x08,0x04,0x04,0x08}, // 'r'
    {0x48,0x54,0x54,0x54,0x20}, // 's'
    {0x04,0x3F,0x44,0x40,0x20}, // 't'
    {0x3C,0x40,0x40,0x20,0x7C}, // 'u'
    {0x1C,0x20,0x40,0x20,0x1C}, // 'v'
    {0x3C,0x40,0x30,0x40,0x3C}, // 'w'
    {0x44,0x28,0x10,0x28,0x44}, // 'x'
    {0x0C,0x50,0x50,0x50,0x3C}, // 'y'
    {0x44,0x64,0x54,0x4C,0x44}, // 'z'
    {0x00,0x08,0x36,0x41,0x00}, // '{'
    {0x00,0x00,0x7F,0x00,0x00}, // '|'
    {0x00,0x41,0x36,0x08,0x00}, // '}'
    {0x08,0x04,0x08,0x10,0x08}, // '~'
};

bool DisplayUI::init() {
    fb_ = (uint16_t *)heap_caps_malloc(LCD_WIDTH * LCD_HEIGHT * sizeof(uint16_t), MALLOC_CAP_SPIRAM);
    if (!fb_) {
        ESP_LOGE(TAG, "Failed to alloc framebuffer");
        return false;
    }

    // PWM Backlight on IO38
    ledc_timer_config_t bl_timer = {};
    bl_timer.speed_mode = LEDC_LOW_SPEED_MODE;
    bl_timer.duty_resolution = LEDC_TIMER_8_BIT;
    bl_timer.timer_num = LEDC_TIMER_0;
    bl_timer.freq_hz = 25000;
    bl_timer.clk_cfg = LEDC_AUTO_CLK;
    ledc_timer_config(&bl_timer);

    ledc_channel_config_t bl_ch = {};
    bl_ch.gpio_num = PIN_LCD_BL;
    bl_ch.speed_mode = LEDC_LOW_SPEED_MODE;
    bl_ch.channel = LEDC_CHANNEL_0;
    bl_ch.timer_sel = LEDC_TIMER_0;
    bl_ch.duty = 200;
    bl_ch.hpoint = 0;
    ledc_channel_config(&bl_ch);

    spi_bus_config_t buscfg = {};
    buscfg.mosi_io_num = PIN_LCD_MOSI;
    buscfg.miso_io_num = PIN_LCD_MISO;
    buscfg.sclk_io_num = PIN_LCD_SCLK;
    buscfg.quadwp_io_num = -1;
    buscfg.quadhd_io_num = -1;
    // 分条带刷新（每次 40 行 = 19.2KB），避免整屏 115KB PSRAM->SPI DMA 拷贝在内部 RAM 紧张时截断底部 36 行！
    buscfg.max_transfer_sz = LCD_WIDTH * 40 * sizeof(uint16_t);
    ESP_ERROR_CHECK(spi_bus_initialize(SPI3_HOST, &buscfg, SPI_DMA_CH_AUTO));

    esp_lcd_panel_io_handle_t io_handle = nullptr;
    esp_lcd_panel_io_spi_config_t io_cfg = {};
    io_cfg.cs_gpio_num = PIN_LCD_CS;
    io_cfg.dc_gpio_num = PIN_LCD_DC;
    io_cfg.spi_mode = 3;
    io_cfg.pclk_hz = 40 * 1000 * 1000;
    io_cfg.trans_queue_depth = 10;
    io_cfg.lcd_cmd_bits = 8;
    io_cfg.lcd_param_bits = 8;
    ESP_ERROR_CHECK(esp_lcd_new_panel_io_spi(SPI3_HOST, &io_cfg, &io_handle));

    esp_lcd_panel_handle_t panel_handle = nullptr;
    esp_lcd_panel_dev_config_t panel_cfg = {};
    panel_cfg.reset_gpio_num = PIN_LCD_RST;
    panel_cfg.rgb_ele_order = LCD_RGB_ELEMENT_ORDER_RGB;
    panel_cfg.bits_per_pixel = 16;
    ESP_ERROR_CHECK(esp_lcd_new_panel_st7789(io_handle, &panel_cfg, &panel_handle));

    ESP_ERROR_CHECK(esp_lcd_panel_reset(panel_handle));
    ESP_ERROR_CHECK(esp_lcd_panel_init(panel_handle));
    ESP_ERROR_CHECK(esp_lcd_panel_invert_color(panel_handle, true));
    // 100% 对齐原厂 CompactWifiBoardS3Cam：横向正向（喇叭在右、黄排线在左）
    ESP_ERROR_CHECK(esp_lcd_panel_swap_xy(panel_handle, true));
    ESP_ERROR_CHECK(esp_lcd_panel_mirror(panel_handle, false, true));
    ESP_ERROR_CHECK(esp_lcd_panel_set_gap(panel_handle, 80, 0));
    ESP_ERROR_CHECK(esp_lcd_panel_disp_on_off(panel_handle, true));

    panel_ = panel_handle;
    ready_ = true;
    set_backlight(55);
    return true;
}

void DisplayUI::set_backlight(uint8_t percent) {
    if (percent > 100) percent = 100;
    uint32_t duty = (percent * 255) / 100;
    ledc_set_duty(LEDC_LOW_SPEED_MODE, LEDC_CHANNEL_0, duty);
    ledc_update_duty(LEDC_LOW_SPEED_MODE, LEDC_CHANNEL_0);
}

void DisplayUI::flush() {
    if (!ready_) return;
    // 分 6 个 40 行条带（每条仅 19.2KB）刷屏，彻底消除整屏 115KB 单次 SPI DMA 内部缓冲不足导致的底部残影条！
    constexpr int STRIP_H = 40;
    for (int y = 0; y < LCD_HEIGHT; y += STRIP_H) {
        int h = (y + STRIP_H <= LCD_HEIGHT) ? STRIP_H : (LCD_HEIGHT - y);
        esp_lcd_panel_draw_bitmap((esp_lcd_panel_handle_t)panel_, 0, y, LCD_WIDTH, y + h,
                                  fb_ + y * LCD_WIDTH);
    }
}

void DisplayUI::clear(uint16_t color) {
    for (int i = 0; i < LCD_WIDTH * LCD_HEIGHT; ++i) fb_[i] = color;
}

void DisplayUI::put_pixel(int x, int y, uint16_t color) {
    if (x < 0 || x >= LCD_WIDTH || y < 0 || y >= LCD_HEIGHT) return;
    fb_[y * LCD_WIDTH + x] = color;
}

void DisplayUI::fill_rect(int x, int y, int w, int h, uint16_t color) {
    int x2 = x + w, y2 = y + h;
    if (x < 0) x = 0;
    if (y < 0) y = 0;
    if (x2 > LCD_WIDTH) x2 = LCD_WIDTH;
    if (y2 > LCD_HEIGHT) y2 = LCD_HEIGHT;
    for (int py = y; py < y2; ++py) {
        uint16_t *row = fb_ + py * LCD_WIDTH;
        for (int px = x; px < x2; ++px) row[px] = color;
    }
}

void DisplayUI::draw_rect(int x, int y, int w, int h, int thick, uint16_t color) {
    fill_rect(x, y, w, thick, color);
    fill_rect(x, y + h - thick, w, thick, color);
    fill_rect(x, y, thick, h, color);
    fill_rect(x + w - thick, y, thick, h, color);
}

void DisplayUI::fill_circle(int cx, int cy, int r, uint16_t color) {
    int r2 = r * r;
    for (int dy = -r; dy <= r; ++dy) {
        for (int dx = -r; dx <= r; ++dx) {
            if (dx * dx + dy * dy <= r2) put_pixel(cx + dx, cy + dy, color);
        }
    }
}

void DisplayUI::fill_round_rect(int x, int y, int w, int h, int r, uint16_t color) {
    if (r > w / 2) r = w / 2;
    if (r > h / 2) r = h / 2;
    fill_rect(x + r, y, w - 2 * r, h, color);
    fill_rect(x, y + r, r, h - 2 * r, color);
    fill_rect(x + w - r, y + r, r, h - 2 * r, color);
    fill_circle(x + r, y + r, r, color);
    fill_circle(x + w - r - 1, y + r, r, color);
    fill_circle(x + r, y + h - r - 1, r, color);
    fill_circle(x + w - r - 1, y + h - r - 1, r, color);
}

void DisplayUI::draw_char(int x, int y, char c, uint16_t fg, int scale) {
    if (c < 32 || c > 126) c = '?';
    const uint8_t *glyph = FONT5X7[c - 32];
    for (int col = 0; col < 5; ++col) {
        uint8_t bits = glyph[col];
        for (int row = 0; row < 7; ++row) {
            if (bits & (1 << row)) {
                fill_rect(x + col * scale, y + row * scale, scale, scale, fg);
            }
        }
    }
}

void DisplayUI::draw_text(int x, int y, const char *s, uint16_t fg, int scale) {
    int cx = x;
    while (*s) {
        draw_char(cx, y, *s++, fg, scale);
        cx += 6 * scale;
    }
}

void DisplayUI::draw_text_center(int y, const char *s, uint16_t fg, int scale) {
    int len = (int)strlen(s);
    int w = len * 6 * scale - scale;
    draw_text((LCD_WIDTH - w) / 2, y, s, fg, scale);
}

void DisplayUI::render_banner(const char *line1, const char *line2, uint16_t accent_color) {
    if (!ready_) return;
    clear(rgb565_be(12, 16, 26));
    draw_rect(8, 8, LCD_WIDTH - 16, LCD_HEIGHT - 16, 2, accent_color);
    draw_text_center(86, line1, rgb565_be(240, 248, 255), 2);
    draw_text_center(126, line2, accent_color, 2);
    flush();
}

void DisplayUI::render_setup(const char *ap_name, const char *ble_name, int phase, const char *ssid) {
    if (!ready_) return;
    (void)phase;
    uint16_t accent = rgb565_be(56, 217, 255);
    uint16_t white = rgb565_be(240, 248, 255);
    clear(rgb565_be(12, 16, 26));
    draw_rect(6, 6, LCD_WIDTH - 12, LCD_HEIGHT - 12, 2, accent);
    draw_text_center(22, "SETUP", white, 2);
    draw_text_center(58, "PHONE WIFI", accent, 1);
    draw_text_center(76, ap_name ? ap_name : "", white, 1);
    draw_text_center(100, "OPEN 192.168.4.1", accent, 1);
    if (ssid && ssid[0]) {
        char cut[23];
        snprintf(cut, sizeof(cut), "%.21s", ssid);
        draw_text_center(132, "OLD WIFI IS OFF", accent, 1);
        draw_text_center(150, cut, white, 1);
    } else if (ble_name && ble_name[0]) {
        draw_text_center(132, "BLUETOOTH", accent, 1);
        draw_text_center(150, ble_name, white, 1);
    }
    flush();
}

void DisplayUI::render_robot(PresenceState state,
                             int away_sec,
                             int off_sec,
                             bool welcome_flash,
                             int face_cx_norm,
                             int face_cy_norm,
                             const char *conn_badge,
                             const PcTelemetry &pc,
                             int ai_state,
                             int look_score) {
    if (!ready_) return;
    frame_cnt_++;

    uint16_t bg     = rgb565_be(10, 14, 22);
    uint16_t cyan   = rgb565_be(56, 217, 255);
    uint16_t green  = rgb565_be(64, 235, 155);
    uint16_t purple = rgb565_be(190, 110, 255);
    uint16_t amber  = rgb565_be(255, 190, 60);
    uint16_t slate  = rgb565_be(100, 120, 150);
    uint16_t dark   = rgb565_be(24, 32, 48);
    uint16_t white  = rgb565_be(235, 245, 255);

    clear(bg);

    // Top bar: link badge + clock
    fill_rect(0, 0, LCD_WIDTH, 28, dark);
    draw_text(10, 7, conn_badge, cyan, 2);
    draw_text(165, 7, pc.time_str, white, 2);

    // Subtle gaze shift (-14..14 px) following detected face
    int gx = (face_cx_norm * 14) / 100;
    int gy = (face_cy_norm * 10) / 100;

    int lx = 64 + gx;
    int rx = 176 + gx;
    int ey = 110 + gy;

    if (ai_state == 4) {
        // AI CURIOUS ("嗯？是在问我吗？"): asymmetric tilted curious eyes + pulsing '?'
        set_backlight(95);
        int bob = (frame_cnt_ % 6 < 3) ? -3 : 3;
        fill_round_rect(lx - 26, ey - 32 + bob, 52, 62, 16, amber);
        fill_round_rect(rx - 24, ey - 20 - bob, 48, 44, 14, amber);
        fill_circle(lx - 8, ey - 14 + bob, 6, white);
        fill_circle(rx - 8, ey - 8 - bob, 5, white);
        draw_text(196, 40 + bob, "?", amber, 3);
        fill_circle(120, 158, 7, amber);
        draw_text_center(178, "FOR ME?", amber, 2);
    } else if (ai_state == 3) {
        // AI SPEAKING: bright cyan eyes + animated talking mouth bars
        set_backlight(95);
        fill_round_rect(64 - 26, 76, 52, 56, 16, cyan);
        fill_round_rect(176 - 26, 76, 52, 56, 16, cyan);
        fill_circle(54, 92, 6, white);
        fill_circle(166, 92, 6, white);
        int mh = 8 + (int)((frame_cnt_ * 7) % 18);
        fill_round_rect(96, 156 - mh / 2, 48, mh, 6, green);
        draw_text_center(182, "SPEAKING...", green, 2);
    } else if (ai_state == 2) {
        // AI THINKING: purple eyes + moving thinking dots
        set_backlight(90);
        fill_round_rect(64 - 26, 80, 52, 44, 14, purple);
        fill_round_rect(176 - 26, 80, 52, 44, 14, purple);
        int dot = (int)(frame_cnt_ % 3);
        for (int i = 0; i < 3; ++i) {
            fill_circle(96 + i * 24, 158, (i == dot) ? 7 : 4, (i == dot) ? white : purple);
        }
        draw_text_center(180, "THINKING...", purple, 2);
    } else if (ai_state == 1) {
        // AI LISTENING: bright green eyes + listening pulse
        set_backlight(95);
        fill_round_rect(lx - 26, ey - 30, 52, 60, 16, green);
        fill_round_rect(rx - 26, ey - 30, 52, 60, 16, green);
        fill_circle(lx - 10, ey - 12, 6, white);
        fill_circle(rx - 10, ey - 12, 6, white);
        draw_text_center(176, "LISTENING...", green, 2);
    } else if (welcome_flash) {
        // Happy smiling eyes ^ ^
        set_backlight(95);
        for (int s = -1; s <= 1; s += 2) {
            int cx = (s < 0) ? 68 : 172;
            fill_circle(cx, 118, 28, green);
            fill_circle(cx, 130, 26, bg);
            fill_rect(cx - 30, 124, 60, 32, bg);
        }
        draw_text_center(166, "WELCOME BACK!", green, 2);
    } else if (state == STATE_PRESENT) {
        bool eye_contact = (look_score >= 65);
        set_backlight(eye_contact ? 92 : 85);
        bool blink = (frame_cnt_ % 28 == 0);
        if (blink) {
            fill_round_rect(lx - 28, ey - 5, 56, 10, 4, cyan);
            fill_round_rect(rx - 28, ey - 5, 56, 10, 4, cyan);
        } else {
            int eh = eye_contact ? 70 : 64;
            int ey_top = ey - eh / 2;
            uint16_t eye_col = eye_contact ? rgb565_be(72, 238, 255) : cyan;
            fill_round_rect(lx - 26, ey_top, 52, eh, 16, eye_col);
            fill_round_rect(rx - 26, ey_top, 52, eh, 16, eye_col);
            // Cute eye shine dots (extra sparkle when making eye contact!)
            fill_circle(lx - 10, ey - 14, eye_contact ? 7 : 6, white);
            fill_circle(rx - 10, ey - 14, eye_contact ? 7 : 6, white);
            if (eye_contact) {
                fill_circle(lx + 10, ey + 10, 3, white);
                fill_circle(rx + 10, ey + 10, 3, white);
            }
        }
        // Small cute mouth (gentle attentive smile on eye contact)
        fill_round_rect(108, 166, 24, eye_contact ? 8 : 6, 3, eye_contact ? green : rgb565_be(70, 170, 210));
    } else if (state == STATE_DIMMED) {
        set_backlight(45);
        // Sleepy half-closed amber eyes
        fill_round_rect(64 - 28, 104, 56, 24, 10, amber);
        fill_round_rect(176 - 28, 104, 56, 24, 10, amber);
        fill_rect(30, 96, 180, 16, bg); // eyelids

        char buf[32];
        snprintf(buf, sizeof(buf), "DIM  %ds/%ds", away_sec, off_sec);
        draw_text_center(152, buf, amber, 2);

        // Progress bar to screen off
        int bar_w = 180;
        int pct = off_sec > 0 ? (away_sec * bar_w) / off_sec : bar_w;
        if (pct > bar_w) pct = bar_w;
        draw_rect(30, 178, bar_w, 12, 1, slate);
        fill_rect(32, 180, pct > 4 ? pct - 4 : 0, 8, amber);
    } else {
        // STATE_OFF: sleeping Zzz
        set_backlight(15);
        fill_round_rect(42, 118, 52, 7, 3, slate);
        fill_round_rect(146, 118, 52, 7, 3, slate);
        int zoff = (frame_cnt_ % 6) * 3;
        draw_text(170, 74 - zoff, "Z", slate, 2);
        draw_text(186, 56 - zoff, "z", slate, 2);
        draw_text_center(162, "SLEEPING...", slate, 2);
    }

    // Bottom PC mini bar
    fill_rect(0, 208, LCD_WIDTH, 32, dark);
    char foot[40];
    if (pc.valid) {
        snprintf(foot, sizeof(foot), "CPU %2d%%  MEM %2d%%", pc.cpu, pc.mem);
    } else {
        snprintf(foot, sizeof(foot), "BOOT:PAGE  3s:USB");
    }
    draw_text_center(217, foot, white, 2);

    flush();
}

void DisplayUI::render_pc_monitor(PresenceState state,
                                  int away_sec,
                                  const char *conn_badge,
                                  const char *ip_str,
                                  const PcTelemetry &pc) {
    if (!ready_) return;
    set_backlight(state == STATE_OFF ? 15 : 85);

    uint16_t bg    = rgb565_be(12, 16, 26);
    uint16_t panel = rgb565_be(24, 32, 48);
    uint16_t cyan  = rgb565_be(56, 217, 255);
    uint16_t green = rgb565_be(64, 235, 155);
    uint16_t amber = rgb565_be(255, 190, 60);
    uint16_t white = rgb565_be(240, 246, 255);
    uint16_t gray  = rgb565_be(130, 145, 170);

    clear(bg);
    fill_rect(0, 0, LCD_WIDTH, 28, panel);
    draw_text(10, 7, "PC MONITOR", cyan, 2);
    draw_text(158, 7, conn_badge, green, 2);

    // 屏幕下沿会被外壳挡住一截，内容停在 y=200 以上，和机器人页的底栏同一高度。
    draw_text_center(34, pc.time_str, white, 3);
    draw_text_center(64, pc.date_str, gray, 2);

    char buf[40];
    snprintf(buf, sizeof(buf), "CPU %3d%%", pc.cpu);
    draw_text(14, 90, buf, white, 2);
    draw_rect(124, 90, 102, 14, 1, gray);
    fill_rect(126, 92, (pc.cpu * 98) / 100, 10, pc.cpu > 80 ? amber : cyan);

    snprintf(buf, sizeof(buf), "MEM %3d%%", pc.mem);
    draw_text(14, 114, buf, white, 2);
    draw_rect(124, 114, 102, 14, 1, gray);
    fill_rect(126, 116, (pc.mem * 98) / 100, 10, green);

    snprintf(buf, sizeof(buf), "DN:%dK  UP:%dK", pc.dn_kb, pc.up_kb);
    draw_text(14, 140, buf, gray, 2);

    fill_rect(0, 168, LCD_WIDTH, 40, panel);
    const char *st_s = (state == STATE_PRESENT) ? "FACE: HERE" :
                       (state == STATE_DIMMED)  ? "FACE: DIM"  : "FACE: OFF";
    snprintf(buf, sizeof(buf), "%s (%ds)", st_s, away_sec);
    draw_text(12, 174, buf, (state == STATE_PRESENT) ? green : amber, 2);
    draw_text(12, 194, (ip_str && ip_str[0]) ? ip_str : "NO IP", cyan, 1);

    flush();
}

void DisplayUI::render_camera_preview(const uint16_t *rgb565, int w, int h,
                                      const FaceBox *box, bool has_face,
                                      bool body_present, int occ_score,
                                      PresenceState state, int away_sec) {
    if (!ready_ || !rgb565) return;
    set_backlight(85);

    int x_off = (w > LCD_WIDTH) ? (w - LCD_WIDTH) / 2 : 0;
    int y_off = (h > LCD_HEIGHT) ? (h - LCD_HEIGHT) / 2 : 0;
    int copy_w = (w < LCD_WIDTH) ? w : LCD_WIDTH;
    int copy_h = (h < LCD_HEIGHT) ? h : LCD_HEIGHT;

    clear(0);
    for (int y = 0; y < copy_h; ++y) {
        const uint16_t *src = rgb565 + (y + y_off) * w + x_off;
        uint16_t *dst = fb_ + y * LCD_WIDTH;
        memcpy(dst, src, copy_w * sizeof(uint16_t));
    }

    if (has_face && box) {
        int bx1 = box->x1 - x_off;
        int by1 = box->y1 - y_off;
        int bx2 = box->x2 - x_off;
        int by2 = box->y2 - y_off;
        uint16_t box_col = (box->look_score >= 65) ? rgb565_be(56, 240, 255) : rgb565_be(40, 255, 120);
        draw_rect(bx1, by1, bx2 - bx1, by2 - by1, 3, box_col);
        if (box->has_kp) {
            for (int k = 0; k < 5; ++k) {
                int kx = box->kp[2 * k] - x_off;
                int ky = box->kp[2 * k + 1] - y_off;
                fill_circle(kx, ky, 3, rgb565_be(255, 220, 60));
            }
        }
    }

    // Top HUD (scale=1/2 fit cleanly inside 240px)
    fill_rect(0, 0, LCD_WIDTH, 24, rgb565_be(12, 16, 26));
    char hud[40];
    if (has_face && box) {
        snprintf(hud, sizeof(hud), "LOOK:%2d%% O:%2d", box->look_score, occ_score);
    } else {
        const char *tag = body_present ? "SEAT" : "AWAY";
        snprintf(hud, sizeof(hud), "%s O:%2d %ds", tag, occ_score, away_sec);
    }
    uint16_t col = has_face ? rgb565_be(64, 235, 155) :
                   (body_present ? rgb565_be(56, 217, 255) : rgb565_be(255, 190, 60));
    draw_text_center(5, hud, col, 2);
    flush();
}
