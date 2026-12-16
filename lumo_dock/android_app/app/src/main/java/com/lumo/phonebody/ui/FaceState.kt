package com.lumo.phonebody.ui

import kotlin.math.cos
import kotlin.math.sin

/**
 * Lumo Dock (PhoneBody) — 全屏表情状态机与常亮防残影微位移计算器
 * 严格对应规格书 §5.3.4 (EXPR) 与 §4.5 (常亮屏幕保护)。
 */
enum class LumoExpression(val wireName: String, val accentHex: Long) {
    CALM("calm", 0xFF38BDF8),
    THINKING("thinking", 0xFFA78BFA),
    HAPPY("happy", 0xFF34D399),
    SLEEPY("sleepy", 0xFF64748B),
    SHY("shy", 0xFFF472B6),
    SMUG("smug", 0xFFFBBF24),
    POUTY("pouty", 0xFFFB7185);

    companion object {
        fun fromWire(name: String): LumoExpression =
            values().firstOrNull { it.wireName.equals(name, ignoreCase = true) } ?: CALM
    }
}

data class FaceRenderFrame(
    val expression: LumoExpression,
    val eyeOpenRatio: Float,   // 0.0f (闭眼) .. 1.0f (睁眼)
    val driftOffsetX: Float,   // 防静态残影缓慢像素位移 X (-12..+12 px)
    val driftOffsetY: Float,   // 防静态残影缓慢像素位移 Y (-8..+8 px)
    val gazeX: Float = 0f,     // 视线追踪偏移 (-1..+1)
    val gazeY: Float = 0f,
)

class FaceStateMachine {
    var current: LumoExpression = LumoExpression.CALM
        private set
    private var expireAtMs: Long = 0L

    fun setExpression(expr: LumoExpression, durationMs: Long, nowMs: Long) {
        current = expr
        expireAtMs = if (durationMs > 0) nowMs + durationMs else 0L
    }

    fun step(nowMs: Long, gazeX: Float = 0f, gazeY: Float = 0f): FaceRenderFrame {
        if (expireAtMs in 1..nowMs) {
            current = LumoExpression.CALM
            expireAtMs = 0L
        }
        // 自然眨眼节律：约每 4.2 秒眨一次，持续 160ms
        val blinkPhase = (nowMs % 4200L)
        val eyeOpen = when {
            current == LumoExpression.SLEEPY -> 0.25f
            blinkPhase < 80L -> 1.0f - (blinkPhase / 80f)
            blinkPhase < 160L -> (blinkPhase - 80L) / 80f
            else -> 1.0f
        }
        // 极慢防残影微位移（约 60 秒一圈，肉眼几乎无感但避免固定像素长期点亮）
        val rad = (nowMs / 1000.0) * 0.105
        return FaceRenderFrame(
            expression = current,
            eyeOpenRatio = eyeOpen,
            driftOffsetX = (sin(rad) * 10.0).toFloat(),
            driftOffsetY = (cos(rad * 0.7) * 6.0).toFloat(),
            gazeX = gazeX.coerceIn(-1f, 1f),
            gazeY = gazeY.coerceIn(-1f, 1f),
        )
    }
}
