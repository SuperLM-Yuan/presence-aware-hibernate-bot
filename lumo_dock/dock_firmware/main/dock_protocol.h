#pragma once
/*
 * Lumo Dock (PhoneBody) — Protocol v1 C99 Header
 * 与 pc_controller/body_protocol.py & android_app/.../FrameV1Codec.kt 100% 字节级一致。
 *
 * Frame layout:
 *   [0..1]   SOF     : 0xA5 0x5A
 *   [2]      VER     : 0x01
 *   [3]      TYPE    : uint8 (body_type_t)
 *   [4]      FLAGS   : uint8
 *   [5..6]   SEQ     : uint16 little-endian
 *   [7..8]   LEN     : uint16 little-endian (<= 1024)
 *   [9..9+N] PAYLOAD : N bytes
 *   [9+N.. ] CRC16   : uint16 little-endian, CRC-16/CCITT-FALSE over VER..PAYLOAD
 */

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include <string.h>

#define LUMO_PROTO_SOF0        0xA5U
#define LUMO_PROTO_SOF1        0x5AU
#define LUMO_PROTO_VER_V1      0x01U
#define LUMO_PROTO_HDR_LEN     9U
#define LUMO_PROTO_MAX_PAYLOAD 1024U

typedef enum {
    BODY_HELLO        = 0x01,
    BODY_HELLO_ACK    = 0x02,
    BODY_PING_PONG    = 0x03,
    BODY_BYE          = 0x04,

    BODY_SERVO_SET    = 0x10,
    BODY_MOTOR_SET    = 0x11,
    BODY_GESTURE      = 0x12,
    BODY_MOTION_STOP  = 0x13,
    BODY_MOTION_STATE = 0x14,

    BODY_SENSOR_EVT   = 0x20,
    BODY_SENSOR_REQ   = 0x21,
    BODY_EVENT        = 0x22,

    BODY_EXPR         = 0x30,
    BODY_LED          = 0x31,
    BODY_CHARGE       = 0x32,
    BODY_VOLUME       = 0x33,
    BODY_ATTENTION    = 0x34,
} body_type_t;

typedef enum {
    BODY_ERR_OK           = 0x00,
    BODY_ERR_BAD_PARAM    = 0x01,
    BODY_ERR_BUSY         = 0x02,
    BODY_ERR_OUT_OF_RANGE = 0x03,
    BODY_ERR_NOT_READY    = 0x04,
    BODY_ERR_POWER_LOW    = 0x05,
    BODY_ERR_OVERHEAT     = 0x06,
    BODY_ERR_CRC_ERROR    = 0x07,
    BODY_ERR_LIMIT_HIT    = 0x08,
} body_err_t;

static inline uint16_t lumo_crc16_ccitt_false(const uint8_t *data, size_t len) {
    uint16_t crc = 0xFFFFU;
    for (size_t i = 0; i < len; ++i) {
        crc ^= (uint16_t)data[i] << 8;
        for (int b = 0; b < 8; ++b) {
            if (crc & 0x8000U) {
                crc = (uint16_t)((crc << 1) ^ 0x1021U);
            } else {
                crc = (uint16_t)(crc << 1);
            }
        }
    }
    return crc;
}

static inline size_t lumo_encode_frame(
    uint8_t *out_buf,
    size_t out_cap,
    uint8_t pkt_type,
    uint8_t flags,
    uint16_t seq,
    const uint8_t *payload,
    uint16_t payload_len
) {
    if (!out_buf || payload_len > LUMO_PROTO_MAX_PAYLOAD) {
        return 0;
    }
    size_t total = LUMO_PROTO_HDR_LEN + (size_t)payload_len + 2U;
    if (out_cap < total) {
        return 0;
    }
    out_buf[0] = LUMO_PROTO_SOF0;
    out_buf[1] = LUMO_PROTO_SOF1;
    out_buf[2] = LUMO_PROTO_VER_V1;
    out_buf[3] = pkt_type;
    out_buf[4] = flags;
    out_buf[5] = (uint8_t)(seq & 0xFFU);
    out_buf[6] = (uint8_t)((seq >> 8) & 0xFFU);
    out_buf[7] = (uint8_t)(payload_len & 0xFFU);
    out_buf[8] = (uint8_t)((payload_len >> 8) & 0xFFU);
    if (payload && payload_len > 0) {
        memcpy(out_buf + LUMO_PROTO_HDR_LEN, payload, payload_len);
    }
    uint16_t crc = lumo_crc16_ccitt_false(out_buf + 2, (LUMO_PROTO_HDR_LEN - 2U) + payload_len);
    out_buf[LUMO_PROTO_HDR_LEN + payload_len]     = (uint8_t)(crc & 0xFFU);
    out_buf[LUMO_PROTO_HDR_LEN + payload_len + 1] = (uint8_t)((crc >> 8) & 0xFFU);
    return total;
}
