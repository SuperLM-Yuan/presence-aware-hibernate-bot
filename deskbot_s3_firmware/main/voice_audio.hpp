#pragma once
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

enum AiVisualState {
    AI_ST_IDLE      = 0,
    AI_ST_LISTENING = 1,
    AI_ST_THINKING  = 2,
    AI_ST_SPEAKING  = 3,
    AI_ST_CURIOUS   = 4,
};

// Callback invoked when PC requests a JPEG snapshot.
// Must allocate *out_buf (caller frees via free()) and return byte length, or 0 on failure.
typedef size_t (*SnapJpegCallback)(uint8_t **out_buf);

class VoiceAudio {
public:
    bool init(SnapJpegCallback on_snap);
    void set_enabled(bool en);
    AiVisualState ai_state() const { return ai_state_; }
    bool client_connected() const { return client_fd_ >= 0; }
    int last_mic_rms() const { return last_rms_; }
    // 0=I2S未初始化 1=I2S与采集任务均正常 2=I2S成功但采集任务创建失败(内存不足)
    int mic_ok() const {
        if (!rx_chan_) return 0;
        return mic_task_ok_ ? 1 : 2;
    }
    int spk_ok() const { return tx_chan_ ? 1 : 0; }
    bool in_speech_now() const { return in_speech_; }
    void update_gaze(int look_now, int look_recent_peak, int face_cnt, int face_area_pct) {
        gaze_look_now_ = look_now;
        gaze_recent_peak_ = look_recent_peak;
        gaze_face_cnt_ = face_cnt;
        gaze_face_area_ = face_area_pct;
        gaze_valid_ = true;
    }

    // Internal task loops
    void server_loop();
    void mic_loop();
    void tx_loop();
    void spk_loop();

private:
    void *tx_chan_ = nullptr; // i2s_chan_handle_t speaker
    void *rx_chan_ = nullptr; // i2s_chan_handle_t mic
    SnapJpegCallback on_snap_ = nullptr;

    volatile int client_fd_ = -1;
    volatile bool enabled_ = false;
    volatile bool speaking_ = false;
    volatile bool mic_task_ok_ = false;
    volatile AiVisualState ai_state_ = AI_ST_IDLE;
    volatile int last_rms_ = 0;
    volatile bool in_speech_ = false;
    volatile int gaze_look_now_ = 0;
    volatile int gaze_recent_peak_ = 0;
    volatile int gaze_face_cnt_ = 0;
    volatile int gaze_face_area_ = 0;
    volatile bool gaze_valid_ = false;

    bool send_frame(uint8_t type, const void *data, uint32_t len);
    bool recv_exact(int fd, void *buf, size_t len);
};
