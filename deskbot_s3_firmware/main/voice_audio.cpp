#include "voice_audio.hpp"
#include "board_pins.h"
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "driver/i2s_std.h"
#include "lwip/sockets.h"

static const char *TAG = "VOICE_AUDIO";
static constexpr int VOICE_TCP_PORT = 19528;
static constexpr uint32_t AUDIO_SAMPLE_RATE = 16000;

static constexpr uint8_t PKT_MIC_PCM  = 0x01;
static constexpr uint8_t PKT_MIC_END  = 0x02;
static constexpr uint8_t PKT_SPK_PCM  = 0x03;
static constexpr uint8_t PKT_SPK_END  = 0x04;
static constexpr uint8_t PKT_SNAP_REQ = 0x05;
static constexpr uint8_t PKT_SNAP_JPG = 0x06;
static constexpr uint8_t PKT_AI_STATE = 0x07;

static SemaphoreHandle_t g_tx_mutex = nullptr;

static void voice_server_task(void *arg) {
    ((VoiceAudio *)arg)->server_loop();
}

static void voice_mic_task(void *arg) {
    ((VoiceAudio *)arg)->mic_loop();
}

bool VoiceAudio::init(SnapJpegCallback on_snap) {
    on_snap_ = on_snap;
    g_tx_mutex = xSemaphoreCreateMutex();

    // 1. I2S0 TX: Speaker (MAX98357A / NS4168 on IO40/41/39, 16kHz 16-bit mono)
    i2s_chan_handle_t tx_h = nullptr;
    i2s_chan_config_t tx_chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    tx_chan_cfg.dma_desc_num = 8;    // 喇叭 TX 8*240=240ms 缓冲，吸收网络抖动，避免 i2s write 超时丢块（丢块=断字/电音）
    tx_chan_cfg.dma_frame_num = 240;
    tx_chan_cfg.auto_clear = true;
    if (i2s_new_channel(&tx_chan_cfg, &tx_h, nullptr) == ESP_OK) {
        i2s_std_config_t tx_std = {
            .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_SAMPLE_RATE),
            .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO),
            .gpio_cfg = {
                .mclk = I2S_GPIO_UNUSED,
                .bclk = PIN_SPK_BCLK,
                .ws   = PIN_SPK_WS,
                .dout = PIN_SPK_DOUT,
                .din  = I2S_GPIO_UNUSED,
                .invert_flags = { .mclk_inv = false, .bclk_inv = false, .ws_inv = false },
            },
        };
        esp_err_t e1 = i2s_channel_init_std_mode(tx_h, &tx_std);
        esp_err_t e2 = (e1 == ESP_OK) ? i2s_channel_enable(tx_h) : e1;
        if (e2 == ESP_OK) {
            tx_chan_ = tx_h;
            ESP_LOGI(TAG, "Speaker I2S0 ready (16kHz 16-bit)");
        } else {
            ESP_LOGE(TAG, "Speaker I2S0 FAIL init=0x%x", e2);
        }
    } else {
        ESP_LOGE(TAG, "Speaker I2S0 channel alloc FAIL");
    }

    // 2. I2S1 RX: MEMS Mic (CU21/INMP441 on IO2/1/42, 16kHz 32-bit stereo -> mix L+R so L/R pin polarity auto-works!)
    i2s_chan_handle_t rx_h = nullptr;
    i2s_chan_config_t rx_chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
    rx_chan_cfg.dma_desc_num = 4;    // 6*240*8=11.5KB -> 4*160*8=5.1KB 内部 DMA，避免内部 RAM 不足时初始化静默失败
    rx_chan_cfg.dma_frame_num = 160;
    if (i2s_new_channel(&rx_chan_cfg, nullptr, &rx_h) == ESP_OK) {
        i2s_std_config_t rx_std = {
            .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_SAMPLE_RATE),
            .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_STEREO),
            .gpio_cfg = {
                .mclk = I2S_GPIO_UNUSED,
                .bclk = PIN_MIC_SCK,
                .ws   = PIN_MIC_WS,
                .dout = I2S_GPIO_UNUSED,
                .din  = PIN_MIC_SD,
                .invert_flags = { .mclk_inv = false, .bclk_inv = false, .ws_inv = false },
            },
        };
        esp_err_t e1 = i2s_channel_init_std_mode(rx_h, &rx_std);
        esp_err_t e2 = (e1 == ESP_OK) ? i2s_channel_enable(rx_h) : e1;
        if (e2 == ESP_OK) {
            rx_chan_ = rx_h;
            ESP_LOGI(TAG, "Mic I2S1 ready (16kHz 32-bit->16-bit)");
        } else {
            ESP_LOGE(TAG, "Mic I2S1 FAIL init=0x%x", e2);
        }
    } else {
        ESP_LOGE(TAG, "Mic I2S1 channel alloc FAIL (internal DMA RAM?)");
    }

    xTaskCreatePinnedToCore(voice_server_task, "voice_srv", 6144, this, 4, nullptr, 0);
    xTaskCreatePinnedToCore(voice_mic_task, "voice_mic", 6144, this, 4, nullptr, 1);
    return (tx_chan_ != nullptr && rx_chan_ != nullptr);
}

void VoiceAudio::set_enabled(bool en) {
    enabled_ = en;
}

bool VoiceAudio::send_frame(uint8_t type, const void *data, uint32_t len) {
    int fd = client_fd_;
    if (fd < 0) return false;
    if (g_tx_mutex && xSemaphoreTake(g_tx_mutex, pdMS_TO_TICKS(500)) != pdTRUE) return false;

    uint8_t hdr[5];
    hdr[0] = type;
    hdr[1] = (uint8_t)(len & 0xFF);
    hdr[2] = (uint8_t)((len >> 8) & 0xFF);
    hdr[3] = (uint8_t)((len >> 16) & 0xFF);
    hdr[4] = (uint8_t)((len >> 24) & 0xFF);

    bool ok = (send(fd, hdr, 5, 0) == 5);
    if (ok && len > 0 && data) {
        size_t sent = 0;
        const uint8_t *p = (const uint8_t *)data;
        while (sent < len) {
            int n = send(fd, p + sent, len - sent, 0);
            if (n <= 0) { ok = false; break; }
            sent += (size_t)n;
        }
    }
    if (g_tx_mutex) xSemaphoreGive(g_tx_mutex);
    return ok;
}

bool VoiceAudio::recv_exact(int fd, void *buf, size_t len) {
    uint8_t *p = (uint8_t *)buf;
    size_t got = 0;
    while (got < len) {
        int n = recv(fd, p + got, len - got, 0);
        if (n <= 0) return false;
        got += (size_t)n;
    }
    return true;
}

void VoiceAudio::server_loop() {
    while (!enabled_) vTaskDelay(pdMS_TO_TICKS(300));

    int srv = socket(AF_INET, SOCK_STREAM, IPPROTO_IP);
    if (srv < 0) { vTaskDelete(nullptr); return; }
    int opt = 1;
    setsockopt(srv, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));

    struct sockaddr_in addr = {};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(VOICE_TCP_PORT);
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(srv, (struct sockaddr *)&addr, sizeof(addr)) != 0 || listen(srv, 1) != 0) {
        close(srv);
        vTaskDelete(nullptr);
        return;
    }
    ESP_LOGI(TAG, "Voice/Vision TCP server listening on %d", VOICE_TCP_PORT);

    uint8_t *rx_buf = (uint8_t *)heap_caps_malloc(4096, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!rx_buf) rx_buf = (uint8_t *)malloc(4096);

    while (true) {
        struct sockaddr_in cli_addr = {};
        socklen_t clen = sizeof(cli_addr);
        int cfd = accept(srv, (struct sockaddr *)&cli_addr, &clen);
        if (cfd < 0) { vTaskDelay(pdMS_TO_TICKS(200)); continue; }

        int nodelay = 1;
        setsockopt(cfd, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof(nodelay));
        struct timeval tv = { .tv_sec = 5, .tv_usec = 0 };
        setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

        client_fd_ = cfd;
        speaking_ = false;
        ai_state_ = AI_ST_IDLE;
        int64_t spk_last_ms = 0;
        ESP_LOGI(TAG, "PC AI gateway connected");

        while (true) {
            // 播放看门狗：PKT_SPK_PCM 会置 speaking_=true，正常靠 PKT_SPK_END 复位。
            // 一旦 PC 发送中断/丢包导致 END 永远不来，板子会永久卡在 SPEAKING
            // （麦克风停止上行、屏幕一直显示 SPEAKING、无法再对话）。25 秒兜底强制复位。
            if (speaking_ && spk_last_ms > 0 &&
                (esp_timer_get_time() / 1000 - spk_last_ms) > 25000) {
                speaking_ = false;
                ai_state_ = AI_ST_IDLE;
                ESP_LOGW(TAG, "SPK watchdog: no PKT_SPK_END for 25s, force reset");
            }

            // 用 select 等可读，这样空闲时也能定期跑上面的看门狗
            fd_set rfds;
            FD_ZERO(&rfds);
            FD_SET(cfd, &rfds);
            struct timeval stv = { .tv_sec = 0, .tv_usec = 200000 };
            int sel = select(cfd + 1, &rfds, nullptr, nullptr, &stv);
            if (sel <= 0) continue;

            uint8_t hdr[5];
            if (!recv_exact(cfd, hdr, 5)) break;
            uint8_t type = hdr[0];
            uint32_t len = (uint32_t)hdr[1] | ((uint32_t)hdr[2] << 8) | ((uint32_t)hdr[3] << 16) | ((uint32_t)hdr[4] << 24);

            if (type == PKT_SPK_PCM && len > 0) {
                speaking_ = true;
                ai_state_ = AI_ST_SPEAKING;
                spk_last_ms = esp_timer_get_time() / 1000;
                size_t rem = len;
                while (rem > 0) {
                    size_t chunk = rem > 4096 ? 4096 : rem;
                    if (!recv_exact(cfd, rx_buf, chunk)) { rem = 1; break; }
                    if (tx_chan_) {
                        size_t written = 0;
                        // 不能无视返回值：超时时这块就丢了，但必须继续往下走，否则整条链路卡死
                        esp_err_t werr = i2s_channel_write((i2s_chan_handle_t)tx_chan_, rx_buf, chunk,
                                                           &written, pdMS_TO_TICKS(300));
                        if (werr != ESP_OK) {
                            ESP_LOGW(TAG, "i2s write timeout/drop %u bytes", (unsigned)chunk);
                        }
                    }
                    rem -= chunk;
                }
                if (rem != 0) break;
            } else if (type == PKT_SPK_END) {
                // Flush silence tail so speaker stops cleanly without pop
                if (tx_chan_) {
                    memset(rx_buf, 0, 1024);
                    size_t written = 0;
                    i2s_channel_write((i2s_chan_handle_t)tx_chan_, rx_buf, 1024, &written, pdMS_TO_TICKS(200));
                }
                vTaskDelay(pdMS_TO_TICKS(260));   // 等 DMA 里剩余音频放完，避免切回麦克风后录到自己的尾音
                speaking_ = false;
                ai_state_ = AI_ST_IDLE;
                spk_last_ms = 0;
            } else if (type == PKT_SNAP_REQ) {
                uint8_t *jpg = nullptr;
                size_t jlen = on_snap_ ? on_snap_(&jpg) : 0;
                send_frame(PKT_SNAP_JPG, jpg, (uint32_t)jlen);
                if (jpg) free(jpg);
            } else if (type == PKT_AI_STATE && len >= 1) {
                uint8_t st = 0;
                if (!recv_exact(cfd, &st, 1)) break;
                if (len > 1) {
                    size_t skip = len - 1;
                    while (skip > 0) {
                        size_t c = skip > 4096 ? 4096 : skip;
                        if (!recv_exact(cfd, rx_buf, c)) break;
                        skip -= c;
                    }
                }
                if (st <= AI_ST_SPEAKING) ai_state_ = (AiVisualState)st;
            } else {
                // Unknown or keepalive: drain payload safely
                size_t rem = len;
                while (rem > 0) {
                    size_t c = rem > 4096 ? 4096 : rem;
                    if (!recv_exact(cfd, rx_buf, c)) { rem = 1; break; }
                    rem -= c;
                }
                if (rem != 0) break;
            }
        }

        client_fd_ = -1;
        speaking_ = false;
        ai_state_ = AI_ST_IDLE;
        close(cfd);
        ESP_LOGI(TAG, "PC AI gateway disconnected");
    }
}

void VoiceAudio::mic_loop() {
    // 320 samples = 20ms at 16kHz; stereo 32-bit = 320 * 2 * 4 = 2560 bytes
    constexpr int SAMPLES = 320;
    int32_t *raw32 = (int32_t *)heap_caps_malloc(SAMPLES * 2 * sizeof(int32_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    int16_t *pcm16 = (int16_t *)heap_caps_malloc(SAMPLES * sizeof(int16_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    // Pre-roll ring buffer (300ms = 15 frames) so wake word start is never clipped!
    constexpr int PREROLL_FRAMES = 15;
    int16_t *preroll = (int16_t *)heap_caps_malloc(PREROLL_FRAMES * SAMPLES * sizeof(int16_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!raw32) raw32 = (int32_t *)malloc(SAMPLES * 2 * sizeof(int32_t));
    if (!pcm16) pcm16 = (int16_t *)malloc(SAMPLES * sizeof(int16_t));
    if (!preroll) preroll = (int16_t *)malloc(PREROLL_FRAMES * SAMPLES * sizeof(int16_t));
    int pr_head = 0;
    int pr_count = 0;

    bool in_speech = false;
    int silence_frames = 0;
    int speech_frames = 0;
    float noise_floor = 180.0f;
    float speech_peak = 200.0f;   // 本句语音峰值（缓慢衰减），用于判断说完
    float dc_prev_x = 0.0f;
    float dc_prev_y = 0.0f;

    while (true) {
        if (!rx_chan_ || client_fd_ < 0 || speaking_) {
            in_speech = false;
            in_speech_ = false;
            silence_frames = 0;
            speech_frames = 0;
            pr_count = 0;
            vTaskDelay(pdMS_TO_TICKS(60));
            continue;
        }

        size_t bytes_read = 0;
        if (i2s_channel_read((i2s_chan_handle_t)rx_chan_, raw32, SAMPLES * 2 * sizeof(int32_t), &bytes_read, pdMS_TO_TICKS(100)) != ESP_OK || bytes_read == 0) {
            continue;
        }

        int n_frames = (int)(bytes_read / (2 * sizeof(int32_t)));
        int64_t sum_sq = 0;
        for (int i = 0; i < n_frames; ++i) {
            // Mix L and R (one channel is active MEMS mic, the other is 0) + 1st-order DC blocker
            float x = (float)((raw32[2 * i] >> 13) + (raw32[2 * i + 1] >> 13));
            float y = x - dc_prev_x + 0.992f * dc_prev_y;
            dc_prev_x = x;
            dc_prev_y = y;
            int32_t v = (int32_t)y;
            if (v > 32767) v = 32767;
            if (v < -32768) v = -32768;
            pcm16[i] = (int16_t)v;
            sum_sq += (int64_t)v * v;
        }
        int rms = (int)sqrtf((float)sum_sq / (n_frames > 0 ? n_frames : 1));
        last_rms_ = rms;

        // Adaptive noise floor when idle
        if (!in_speech) {
            noise_floor = noise_floor * 0.98f + (float)rms * 0.02f;
            if (noise_floor < 120.0f) noise_floor = 120.0f;
            if (noise_floor > 1500.0f) noise_floor = 1500.0f;
        }
        float thr = noise_floor * 2.4f + 220.0f;

        if (!in_speech) {
            // Store into preroll
            memcpy(preroll + pr_head * SAMPLES, pcm16, SAMPLES * sizeof(int16_t));
            pr_head = (pr_head + 1) % PREROLL_FRAMES;
            if (pr_count < PREROLL_FRAMES) pr_count++;

            if ((float)rms > thr) {
                speech_frames++;
                if (speech_frames >= 3) {
                    in_speech = true;
                    in_speech_ = true;
                    silence_frames = 0;
                    speech_peak = (float)rms;   // 本句峰值起点，用于判断"说完了"
                    ai_state_ = AI_ST_LISTENING;
                    // Flush preroll so first syllable ("小...") is preserved!
                    int start = (pr_head - pr_count + PREROLL_FRAMES) % PREROLL_FRAMES;
                    for (int k = 0; k < pr_count; ++k) {
                        int idx = (start + k) % PREROLL_FRAMES;
                        send_frame(PKT_MIC_PCM, preroll + idx * SAMPLES, SAMPLES * sizeof(int16_t));
                    }
                    pr_count = 0;
                }
            } else {
                speech_frames = 0;
            }
        } else {
            send_frame(PKT_MIC_PCM, pcm16, n_frames * sizeof(int16_t));
            speech_frames++;

            // 峰值跟踪（缓慢衰减）：用来判断"这句话是不是说完了"。
            if ((float)rms > speech_peak) {
                speech_peak = (float)rms;
            } else {
                speech_peak *= 0.995f;
                if (speech_peak < 200.0f) speech_peak = 200.0f;
            }

            // 结束判定必须【双条件】：
            //   1) 低于本句峰值的 35% —— 说话结束后能量一定明显掉下来
            //   2) 同时低于固定阈值 —— 兜住"一直有环境底噪"的房间
            float end_thr = thr * 0.55f;
            float peak_thr = speech_peak * 0.35f;
            if (peak_thr > end_thr) end_thr = peak_thr;
            if ((float)rms < end_thr) {
                silence_frames++;
            } else {
                silence_frames = 0;
            }
            // 静音 0.9s（45 帧）才断句：0.5s 太急，会把"呃…"这种思考停顿当成说完了
            if (silence_frames >= 45 || speech_frames >= 350) {
                send_frame(PKT_MIC_END, nullptr, 0);
                in_speech = false;
                in_speech_ = false;
                silence_frames = 0;
                speech_frames = 0;
                speech_peak = 200.0f;
                ai_state_ = AI_ST_IDLE;
            }
        }
    }
}
