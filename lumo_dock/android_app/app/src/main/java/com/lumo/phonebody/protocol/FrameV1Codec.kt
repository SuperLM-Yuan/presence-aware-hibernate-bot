package com.lumo.phonebody.protocol

import java.io.ByteArrayOutputStream

/**
 * Lumo Dock (PhoneBody) — Protocol v1 Kotlin Codec
 * 与 pc_controller/body_protocol.py & dock_firmware/main/dock_protocol.h 100% 字节级一致。
 */
object BodyType {
    const val HELLO = 0x01
    const val HELLO_ACK = 0x02
    const val PING_PONG = 0x03
    const val BYE = 0x04

    const val SERVO_SET = 0x10
    const val MOTOR_SET = 0x11
    const val GESTURE = 0x12
    const val MOTION_STOP = 0x13
    const val MOTION_STATE = 0x14

    const val SENSOR_EVT = 0x20
    const val SENSOR_REQ = 0x21
    const val EVENT = 0x22

    const val EXPR = 0x30
    const val LED = 0x31
    const val CHARGE = 0x32
    const val VOLUME = 0x33
    const val ATTENTION = 0x34
}

data class BodyFrame(
    val type: Int,
    val payload: ByteArray,
    val seq: Int = 0,
    val flags: Int = 0,
    val ver: Int = FrameV1Codec.VER_V1,
)

object FrameV1Codec {
    const val SOF0: Byte = 0xA5.toByte()
    const val SOF1: Byte = 0x5A.toByte()
    const val VER_V1: Int = 0x01
    const val HEADER_LEN: Int = 9
    const val MAX_PAYLOAD: Int = 1024

    fun crc16CcittFalse(data: ByteArray, offset: Int = 0, length: Int = data.size - offset): Int {
        var crc = 0xFFFF
        for (i in offset until (offset + length)) {
            crc = crc xor ((data[i].toInt() and 0xFF) shl 8)
            repeat(8) {
                crc = if ((crc and 0x8000) != 0) {
                    ((crc shl 1) xor 0x1021) and 0xFFFF
                } else {
                    (crc shl 1) and 0xFFFF
                }
            }
        }
        return crc
    }

    fun encode(type: Int, payload: ByteArray, seq: Int = 0, flags: Int = 0): ByteArray {
        require(payload.size <= MAX_PAYLOAD) { "Payload too large: ${payload.size}" }
        val out = ByteArray(HEADER_LEN + payload.size + 2)
        out[0] = SOF0
        out[1] = SOF1
        out[2] = VER_V1.toByte()
        out[3] = (type and 0xFF).toByte()
        out[4] = (flags and 0xFF).toByte()
        out[5] = (seq and 0xFF).toByte()
        out[6] = ((seq ushr 8) and 0xFF).toByte()
        out[7] = (payload.size and 0xFF).toByte()
        out[8] = ((payload.size ushr 8) and 0xFF).toByte()
        System.arraycopy(payload, 0, out, HEADER_LEN, payload.size)
        val crc = crc16CcittFalse(out, 2, (HEADER_LEN - 2) + payload.size)
        out[HEADER_LEN + payload.size] = (crc and 0xFF).toByte()
        out[HEADER_LEN + payload.size + 1] = ((crc ushr 8) and 0xFF).toByte()
        return out
    }
}

class FrameV1StreamParser {
    private val buf = ByteArrayOutputStream()

    fun feed(chunk: ByteArray): List<BodyFrame> {
        buf.write(chunk)
        var data = buf.toByteArray()
        val frames = mutableListOf<BodyFrame>()
        var pos = 0

        while (pos + FrameV1Codec.HEADER_LEN + 2 <= data.size) {
            if (data[pos] != FrameV1Codec.SOF0 || data[pos + 1] != FrameV1Codec.SOF1) {
                pos++
                continue
            }
            val ver = data[pos + 2].toInt() and 0xFF
            val type = data[pos + 3].toInt() and 0xFF
            val flags = data[pos + 4].toInt() and 0xFF
            val seq = (data[pos + 5].toInt() and 0xFF) or ((data[pos + 6].toInt() and 0xFF) shl 8)
            val len = (data[pos + 7].toInt() and 0xFF) or ((data[pos + 8].toInt() and 0xFF) shl 8)
            if (len > FrameV1Codec.MAX_PAYLOAD) {
                pos += 2
                continue
            }
            val total = FrameV1Codec.HEADER_LEN + len + 2
            if (pos + total > data.size) {
                break
            }
            val rxCrc = (data[pos + FrameV1Codec.HEADER_LEN + len].toInt() and 0xFF) or
                ((data[pos + FrameV1Codec.HEADER_LEN + len + 1].toInt() and 0xFF) shl 8)
            val calcCrc = FrameV1Codec.crc16CcittFalse(data, pos + 2, (FrameV1Codec.HEADER_LEN - 2) + len)
            if (rxCrc != calcCrc) {
                pos += 2
                continue
            }
            val payload = data.copyOfRange(pos + FrameV1Codec.HEADER_LEN, pos + FrameV1Codec.HEADER_LEN + len)
            frames.add(BodyFrame(type = type, payload = payload, seq = seq, flags = flags, ver = ver))
            pos += total
        }

        buf.reset()
        if (pos < data.size) {
            buf.write(data, pos, data.size - pos)
        }
        return frames
    }
}
