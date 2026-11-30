#pragma once
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

enum AiVisualState {
    AI_ST_IDLE      = 0,
    AI_ST_LISTENING = 1,
    AI_ST_THINKING  = 2,
    AI_ST_SPEAKING  = 3,
};

// Callback invoked when PC requests an 800x600 HD JPEG snapshot.
// Must allocate *out_buf (caller frees via free()) and return byte length, or 0 on failure.
typedef size_t (*SnapJpegCallback)(uint8_t **out_buf);

class VoiceAudio {
public:
    bool init(SnapJpegCallback on_snap);
    void set_enabled(bool en);
    AiVisualState ai_state() const { return ai_state_; }
    bool client_connected() const { return client_fd_ >= 0; }
    int last_mic_rms() const { return last_rms_; }
    // 0=麦克风I2S未初始化 1=已就绪（内部DMA内存不足时会静默失败，必须能上报）
    int mic_ok() const { return rx_chan_ ? 1 : 0; }
    int spk_ok() const { return tx_chan_ ? 1 : 0; }
    bool in_speech_now() const { return in_speech_; }

    // Internal task loops
    void server_loop();
    void mic_loop();

private:
    void *tx_chan_ = nullptr; // i2s_chan_handle_t speaker
    void *rx_chan_ = nullptr; // i2s_chan_handle_t mic
    SnapJpegCallback on_snap_ = nullptr;

    volatile int client_fd_ = -1;
    volatile bool enabled_ = false;
    volatile bool speaking_ = false;
    volatile AiVisualState ai_state_ = AI_ST_IDLE;
    volatile int last_rms_ = 0;
    volatile bool in_speech_ = false;

    bool send_frame(uint8_t type, const void *data, uint32_t len);
    bool recv_exact(int fd, void *buf, size_t len);
};
