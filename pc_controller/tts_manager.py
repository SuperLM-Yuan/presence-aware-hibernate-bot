# -*- coding: utf-8 -*-
"""
Lumo (咯莫) / DeskBot — 统一多供应商 TTS 引擎管理器（BYOK + 官方云首位预留 + Kokoro 离线保底）

下拉框顺序：
  0. [官方首位预留] Lumo (咯莫) 官方语音云（敬请期待 · 架构已预留，上线后一行配置激活）
  1. 阿里云通义 Qwen-TTS（推荐 · 百炼 qwen3-tts-flash，超拟人中文音色）
  2. 火山引擎豆包语音 TTS（Doubao OpenSpeech HTTP v1，情感自然）
  3. OpenAI 兼容 TTS（通吃硅基流动 CosyVoice2 / Fish-Speech / OpenAI / 本地部署语音大模型）
  4. 本地离线保底 · Kokoro v1.1-zh (sherpa-onnx, Apache 2.0，免 Key 断网可用)

所有供应商统一输出 16kHz 16-bit 单声道 PCM 字节流，无缝灌入板端 384KB PSRAM 抗抖动播放缓冲；
云端失败或未填写 Key 时自动平滑降级回退到本地 Kokoro，确保机器人永不变哑巴。
"""

import base64
import io
import json
import os
import time
import uuid
import wave
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import requests

from kokoro_tts import (
    HAS_KOKORO,
    KOKORO_VOICES,
    KokoroTTSEngine,
    _resample_f32_to_pcm16,
    normalize_voice_id as normalize_kokoro_voice,
)

try:
    import miniaudio
    _HAS_MINIAUDIO = True
except ImportError:
    miniaudio = None
    _HAS_MINIAUDIO = False


# ============================================================
# 未来官方云语音配置入口（上线时只需将 enabled 改为 True 并填入官方网关 URL）
# ============================================================
OFFICIAL_CLOUD_CONFIG = {
    "enabled": False,
    "base_url": "",
    "model": "lumo-voice-v1",
}


# ============================================================
# 供应商注册表（严格按 UI 下拉框展示顺序排列）
# ============================================================
TTS_PROVIDERS: List[Tuple[str, str]] = [
    ("lumo_official", "Lumo (咯莫) 官方语音云 [敬请期待 · 预留首位]"),
    ("qwen_tts", "阿里云通义 Qwen-TTS (推荐 · 超拟人)"),
    ("doubao_tts", "火山引擎豆包语音 TTS (情感自然)"),
    ("openai_compat", "OpenAI 兼容 TTS (硅基流动 / 本地 CosyVoice2)"),
    ("kokoro_local", "本地离线免费 · Kokoro v1.1-zh (免Key保底)"),
]

TTS_PROVIDER_DEFAULTS: Dict[str, dict] = {
    "lumo_official": {
        "base_url": OFFICIAL_CLOUD_CONFIG["base_url"],
        "model": OFFICIAL_CLOUD_CONFIG["model"],
        "key_hint": "官方云服务上线后支持账号一键免配；当前将自动使用本地 Kokoro 保底",
        "voices": [
            ("lumo_sweet", "咯莫官方 · 灵动元气音 (即将上线)"),
            ("lumo_warm", "咯莫官方 · 温柔治愈音 (即将上线)"),
        ],
    },
    "qwen_tts": {
        "base_url": "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        "model": "qwen3-tts-flash",
        "key_hint": "填阿里云百炼 DashScope API Key (sk-xxx)；若上方大模型已用通义千问可留空自动复用",
        "voices": [
            ("Cherry", "芊悦 Cherry · 阳光亲切女声 (推荐)"),
            ("Serena", "苏瑶 Serena · 温柔知性女声"),
            ("Chelsie", "千雪 Chelsie · 活泼少女女声"),
            ("Momo", "茉兔 Momo · 俏皮灵动女声"),
            ("Vivian", "十三 Vivian · 拽萌少女声"),
            ("Ethan", "晨煦 Ethan · 阳光温暖男声"),
            ("Moon", "月白 Moon · 率性青年男声"),
        ],
    },
    "doubao_tts": {
        "base_url": "https://voice.cn-beijing.volces.com/api/v3/text-to-speech",
        "model": "doubao-seed-tts-3.0",
        "key_hint": "直接填豆包语音 API Key，按所选音色自动路由 3.0 / 2.0 / 1.0（旧版填 AppID:Token）",
        "voices": [
            ("multi_female_tuanzi_v3_uranus_bigtts", "团子 3.0 · 豆包3.0多情感女声 (推荐)"),
            ("multi_female_xiaohe_taiwan_v3_uranus_bigtts", "小何 3.0 · 豆包3.0温柔台湾女声"),
            ("multi_male_m191_v3_uranus_bigtts", "云舟 3.0 · 豆包3.0自然男声"),
            ("multi_male_taocheng_v3_uranus_bigtts", "小天 3.0 · 豆包3.0阳光男声"),
            ("zh_female_vv_uranus_bigtts", "Vivi 2.0 · 豆包2.0超拟人女声"),
            ("zh_female_xiaohe_uranus_bigtts", "小何 2.0 · 豆包2.0温柔女声"),
            ("zh_male_m191_uranus_bigtts", "云舟 2.0 · 豆包2.0自然男声"),
        ],
    },
    "openai_compat": {
        "base_url": "https://api.siliconflow.cn/v1/audio/speech",
        "model": "FunAudioLLM/CosyVoice2-0.5B",
        "key_hint": "填对应平台 API Key（本地部署的 CosyVoice2 / IndexTTS / Fish-Speech 可填 local）",
        "voices": [
            ("FunAudioLLM/CosyVoice2-0.5B:anna", "Anna · 温暖自然女声 (硅基流动)"),
            ("FunAudioLLM/CosyVoice2-0.5B:claire", "Claire · 清甜温柔女声 (硅基流动)"),
            ("FunAudioLLM/CosyVoice2-0.5B:alex", "Alex · 阳光自然男声 (硅基流动)"),
            ("FunAudioLLM/CosyVoice2-0.5B:benjamin", "Benjamin · 沉稳磁性男声 (硅基流动)"),
            ("alloy", "Alloy · 通用标准音色 (OpenAI/本地兼容)"),
        ],
    },
    "kokoro_local": {
        "base_url": "",
        "model": "kokoro-multi-lang-v1_1",
        "key_hint": "无需任何 API Key，100% 本地离线可商用（Apache 2.0）",
        "voices": list(KOKORO_VOICES),
    },
}

# 兼容旧代码导入
DEFAULT_TTS_PROVIDER = "kokoro_local"
TTS_VOICES = list(KOKORO_VOICES)
HAS_TTS = True  # 云端 HTTP 始终可用，本地保底有 Kokoro


def provider_id_to_label(pid: str) -> str:
    pid = (pid or "").strip()
    for k, lbl in TTS_PROVIDERS:
        if k == pid:
            return lbl
    return provider_id_to_label(DEFAULT_TTS_PROVIDER)


def provider_label_to_id(label: str) -> str:
    label = (label or "").strip()
    for k, lbl in TTS_PROVIDERS:
        if label == k or label == lbl or (k in label):
            return k
    return DEFAULT_TTS_PROVIDER


def get_provider_voices(pid: str) -> List[Tuple[str, str]]:
    info = TTS_PROVIDER_DEFAULTS.get(pid) or TTS_PROVIDER_DEFAULTS[DEFAULT_TTS_PROVIDER]
    return list(info["voices"])


def get_provider_defaults(pid: str) -> dict:
    return dict(TTS_PROVIDER_DEFAULTS.get(pid) or TTS_PROVIDER_DEFAULTS[DEFAULT_TTS_PROVIDER])


def decode_audio_bytes_to_pcm16(raw: bytes, volume: float = 0.85, target_sr: int = 16000) -> Tuple[bytes, float]:
    """将 WAV / MP3 / OGG / FLAC 音频字节流解码并重采样为 16kHz 16-bit 单声道 PCM。"""
    if not raw:
        return b"", 0.0

    # 1) 标准 WAV（优先用 Python 内置 wave 模块，零额外依赖、零解码伪影）
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        with wave.open(io.BytesIO(raw), "rb") as wf:
            nch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
        if sw == 2:
            arr = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
        elif sw == 4:
            arr = np.frombuffer(frames, dtype=np.int32).astype(np.float32) / 2147483648.0
        elif sw == 1:
            arr = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        else:
            raise RuntimeError(f"不支持的 WAV 位深: {sw * 8}bit")
        if nch > 1:
            arr = arr.reshape(-1, nch).mean(axis=1)
        pcm = _resample_f32_to_pcm16(arr, sr, target_sr, volume)
        return pcm, len(pcm) / float(target_sr * 2)

    # 2) MP3 / OGG / FLAC 等压缩音频（通过 miniaudio 内存解码）
    if _HAS_MINIAUDIO:
        decoded = miniaudio.decode(
            raw,
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1,
            sample_rate=target_sr,
        )
        arr = np.asarray(decoded.samples, dtype=np.float32) / 32768.0
        pcm = _resample_f32_to_pcm16(arr, target_sr, target_sr, volume)
        return pcm, len(pcm) / float(target_sr * 2)

    raise RuntimeError("收到非 WAV 压缩音频且未安装 miniaudio 解码器（请 pip install miniaudio 或将响应格式设为 wav）")


class UnifiedTTSManager:
    """多供应商统一 TTS 调度器：支持官方预留 / 通义 Qwen-TTS / 豆包 / OpenAI 兼容 / Kokoro 本地保底。"""

    def __init__(self, log_cb: Optional[Callable[[str], None]] = None):
        self.log = log_cb or (lambda _m: None)
        self.kokoro = KokoroTTSEngine(log_cb=self.log)
        self.last_error = ""

    def prewarm_local_async(self):
        if HAS_KOKORO:
            self.kokoro.prewarm_async()

    def synthesize_pcm16(
        self,
        text: str,
        cfg: dict,
        voice_override: str = "",
        volume_override: Optional[float] = None,
    ) -> Tuple[bytes, float, float, str]:
        """按当前配置合成 16kHz 16-bit mono PCM。

        返回: (pcm_bytes, synth_sec, audio_dur_sec, used_provider_label)
        """
        pid = (cfg.get("tts_provider") or DEFAULT_TTS_PROVIDER).strip()
        if pid not in TTS_PROVIDER_DEFAULTS:
            pid = DEFAULT_TTS_PROVIDER
        voice = (voice_override or cfg.get("tts_voice") or "").strip()
        vol = float(volume_override if volume_override is not None else cfg.get("tts_volume", 0.85))
        t0 = time.time()
        self.last_error = ""

        # 0) 未来官方云语音入口（暂未上线时自动回退到本地 Kokoro 保底）
        if pid == "lumo_official":
            if OFFICIAL_CLOUD_CONFIG.get("enabled") and OFFICIAL_CLOUD_CONFIG.get("base_url"):
                try:
                    pcm, dur = self._synth_openai_compat(
                        text=text,
                        base_url=OFFICIAL_CLOUD_CONFIG["base_url"],
                        api_key=(cfg.get("tts_api_key") or "").strip(),
                        model=OFFICIAL_CLOUD_CONFIG["model"],
                        voice=voice or "lumo_sweet",
                        volume=vol,
                    )
                    return pcm, time.time() - t0, dur, "Lumo官方云"
                except Exception as e:
                    self.log(f"[TTS] Lumo 官方云调用失败({e})，自动降级为本地 Kokoro 保底")
            else:
                self.log("[TTS] Lumo (咯莫) 官方语音云尚未正式开放，已自动回退至本地 Kokoro 离线保底")
            return self._synth_kokoro_fallback(text, voice, vol)

        # 1) 本地离线 Kokoro
        if pid == "kokoro_local":
            return self._synth_kokoro_fallback(text, voice, vol)

        # 2) 云端 / 自定义 OpenAI 兼容供应商（失败时平滑回退本地 Kokoro，永不变哑巴）
        try:
            if pid == "qwen_tts":
                pcm, dur = self._synth_qwen_tts(text, cfg, voice, vol)
                return pcm, time.time() - t0, dur, "通义Qwen-TTS"
            if pid == "doubao_tts":
                pcm, dur = self._synth_doubao_tts(text, cfg, voice, vol)
                return pcm, time.time() - t0, dur, "豆包TTS"
            if pid == "openai_compat":
                base_url = (cfg.get("tts_base_url") or TTS_PROVIDER_DEFAULTS["openai_compat"]["base_url"]).strip()
                model = (cfg.get("tts_model") or TTS_PROVIDER_DEFAULTS["openai_compat"]["model"]).strip()
                api_key = (cfg.get("tts_api_key") or "").strip()
                # 若未单独填 TTS Key 且与上方 LLM 同域，自动复用
                if not api_key and base_url and (cfg.get("ai_base_url") or "").strip():
                    ai_host = (cfg.get("ai_base_url") or "").split("/")[2:3]
                    tts_host = base_url.split("/")[2:3]
                    if ai_host and ai_host == tts_host:
                        api_key = (cfg.get("ai_api_key") or "").strip()
                pcm, dur = self._synth_openai_compat(
                    text=text,
                    base_url=base_url,
                    api_key=api_key,
                    model=model,
                    voice=voice or TTS_PROVIDER_DEFAULTS["openai_compat"]["voices"][0][0],
                    volume=vol,
                )
                return pcm, time.time() - t0, dur, "OpenAI兼容TTS"
        except Exception as e:
            self.last_error = str(e)
            self.log(f"[TTS] {provider_id_to_label(pid)} 合成失败({e})，自动降级为本地 Kokoro 离线保底")
            if HAS_KOKORO:
                return self._synth_kokoro_fallback(text, "", vol)
            raise

        return self._synth_kokoro_fallback(text, voice, vol)

    def _synth_kokoro_fallback(self, text: str, voice: str, vol: float) -> Tuple[bytes, float, float, str]:
        kv = normalize_kokoro_voice(voice)
        pcm, dt, dur = self.kokoro.synthesize_pcm16(text, voice_id=kv, volume=vol)
        return pcm, dt, dur, "Kokoro本地离线"

    def _synth_qwen_tts(self, text: str, cfg: dict, voice: str, vol: float) -> Tuple[bytes, float]:
        defaults = TTS_PROVIDER_DEFAULTS["qwen_tts"]
        url = (cfg.get("tts_base_url") or defaults["base_url"]).strip()
        model = (cfg.get("tts_model") or defaults["model"]).strip()
        api_key = (cfg.get("tts_api_key") or "").strip()
        if not api_key and "dashscope.aliyuncs.com" in (cfg.get("ai_base_url") or ""):
            api_key = (cfg.get("ai_api_key") or "").strip()
        if not api_key:
            raise RuntimeError("请先填写阿里云百炼 DashScope API Key")

        use_voice = voice or defaults["voices"][0][0]
        # 若保留着旧 kokoro/edge ID，自动切到默认 Cherry
        if use_voice.startswith("kokoro_") or use_voice.startswith("zh-CN-"):
            use_voice = defaults["voices"][0][0]

        payload = {
            "model": model,
            "input": {
                "text": text,
                "voice": use_voice,
                "language_type": "Auto",
            },
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=25)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:160]}")
        data = resp.json()
        audio_info = (data.get("output") or {}).get("audio") or {}
        audio_url = audio_info.get("url") or ""
        audio_b64 = audio_info.get("data") or ""
        if audio_b64:
            raw = base64.b64decode(audio_b64)
        elif audio_url:
            ar = requests.get(audio_url, timeout=25)
            ar.raise_for_status()
            raw = ar.content
        else:
            raise RuntimeError(f"返回中无音频数据: {str(data)[:160]}")
        return decode_audio_bytes_to_pcm16(raw, volume=vol, target_sr=16000)

    def _synth_doubao_tts(self, text: str, cfg: dict, voice: str, vol: float) -> Tuple[bytes, float]:
        defaults = TTS_PROVIDER_DEFAULTS["doubao_tts"]
        raw_key = (cfg.get("tts_api_key") or "").strip()
        if not raw_key:
            raise RuntimeError("请先填写火山引擎豆包语音 API Key（或旧版 AppID:AccessToken）")

        use_voice = voice or defaults["voices"][0][0]
        if use_voice.startswith("kokoro_") or use_voice.startswith("zh-CN-"):
            use_voice = defaults["voices"][0][0]

        # ---- 新版单 API Key 模式（不带冒号：自动按音色区分 3.0 与 2.0/1.0）----
        if ":" not in raw_key:
            res_cfg = (cfg.get("tts_model") or "").strip()
            is_v3_seed = ("_v3_" in use_voice) or (
                res_cfg == "doubao-seed-tts-3.0" and not use_voice.startswith("zh_")
            )

            # A) 豆包语音合成 3.0 (Doubao-Seed-TTS-3.0: voice.cn-beijing.volces.com)
            if is_v3_seed:
                base3 = (cfg.get("tts_base_url") or defaults["base_url"]).strip().rstrip("/")
                if "openspeech.bytedance.com" in base3 or not base3:
                    base3 = defaults["base_url"]
                if base3.endswith("/streaming"):
                    url3 = base3
                elif "{voice_id}" in base3:
                    url3 = base3.format(voice_id=use_voice)
                else:
                    url3 = f"{base3}/{use_voice}/streaming"

                headers3 = {
                    "X-Api-Key": raw_key,
                    "Content-Type": "application/json",
                    "X-Request-Id": str(uuid.uuid4()),
                }
                payload3 = {
                    "model_id": "doubao-seed-tts-3.0",
                    "text": text,
                }
                with requests.post(url3, headers=headers3, json=payload3, stream=True, timeout=25) as resp:
                    if resp.status_code != 200:
                        raise RuntimeError(f"豆包 3.0 HTTP {resp.status_code}: {resp.text[:200]}")
                    audio_chunks = bytearray()
                    for line in resp.iter_lines():
                        if not line:
                            continue
                        obj = json.loads(line.decode("utf-8"))
                        ev = obj.get("event")
                        if ev == "audio" and obj.get("audio"):
                            audio_chunks.extend(base64.b64decode(obj["audio"]))
                        elif ev == "error":
                            err_msg = (obj.get("error") or {}).get("message") or str(obj)[:160]
                            raise RuntimeError(f"豆包 3.0 返回错误: {err_msg}")
                        elif ev == "final" or obj.get("is_final"):
                            break
                if not audio_chunks:
                    raise RuntimeError("豆包 3.0 返回空音频流")
                return decode_audio_bytes_to_pcm16(bytes(audio_chunks), volume=vol, target_sr=16000)

            # B) 豆包语音合成 2.0 / 1.0 (openspeech.bytedance.com/api/v3/tts/unidirectional)
            url = (cfg.get("tts_base_url") or "").strip()
            if (not url) or ("/api/v1/tts" in url) or ("voice.cn-beijing.volces.com" in url):
                url = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"

            # 根据所选音色智能匹配豆包 2.0 / 1.0 资源 ID
            if res_cfg in ("", "volcano_tts", "seed-tts-1.0", "seed-tts-2.0", "doubao-seed-tts-3.0"):
                if "uranus" in use_voice:
                    res_id = "seed-tts-2.0"
                elif ("moon_bigtts" in use_voice) or ("mars_bigtts" in use_voice):
                    res_id = "seed-tts-1.0"
                else:
                    res_id = res_cfg if res_cfg.startswith("seed-") else "seed-tts-2.0"
            else:
                res_id = res_cfg

            headers = {
                "Content-Type": "application/json",
                "x-api-key": raw_key,
                "X-Api-Resource-Id": res_id,
                "X-Api-Request-Id": str(uuid.uuid4()),
            }
            payload = {
                "user": {"uid": "lumo_deskbot"},
                "req_params": {
                    "text": text,
                    "speaker": use_voice,
                    "audio_params": {
                        "format": "pcm",
                        "sample_rate": 16000,
                        "speech_rate": 0,
                    },
                },
            }
            with requests.post(url, headers=headers, json=payload, stream=True, timeout=25) as resp:
                if resp.status_code != 200:
                    body = resp.text[:220]
                    if "45000030" in body or "not granted" in body:
                        raise RuntimeError(
                            f"豆包 v3 鉴权通过但未开通资源 {res_id} (code 45000030)："
                            f"请在火山引擎豆包语音控制台开通「豆包语音合成模型 {'2.0' if '2.0' in res_id else '1.0'}」"
                            f"（或为该 API Key 勾选授权该服务）"
                        )
                    raise RuntimeError(f"豆包 v3 HTTP {resp.status_code}: {body}")

                raw_pcm = bytearray()
                for line in resp.iter_lines():
                    if not line:
                        continue
                    obj = json.loads(line.decode("utf-8"))
                    code = obj.get("code")
                    if obj.get("data"):
                        raw_pcm.extend(base64.b64decode(obj["data"]))
                    if code == 20000000:
                        break
                    if code and code not in (0, 20000000):
                        raise RuntimeError(f"豆包 v3 返回错误 code={code}: {obj.get('message', '')[:140]}")

            if not raw_pcm:
                raise RuntimeError("豆包 v3 返回空音频流")
            arr = np.frombuffer(bytes(raw_pcm), dtype=np.int16).astype(np.float32) / 32768.0
            pcm = _resample_f32_to_pcm16(arr, 16000, 16000, vol)
            return pcm, len(pcm) / 32000.0

        # ---- 旧版 V1 AppID:AccessToken 兼容模式（走 /api/v1/tts）----
        url = (cfg.get("tts_base_url") or "https://openspeech.bytedance.com/api/v1/tts").strip()
        if "/api/v3/" in url:
            url = "https://openspeech.bytedance.com/api/v1/tts"
        cluster_cfg = (cfg.get("tts_model") or "volcano_tts").strip()
        parts = [p.strip() for p in raw_key.split(":")]
        appid = parts[0]
        token = parts[1]
        cluster = parts[2] if len(parts) >= 3 and parts[2] else (cluster_cfg if cluster_cfg and not cluster_cfg.startswith("seed-") else "volcano_tts")

        payload = {
            "app": {
                "appid": appid,
                "token": token,
                "cluster": cluster,
            },
            "user": {"uid": "lumo_deskbot"},
            "audio": {
                "voice_type": use_voice,
                "encoding": "wav",
                "rate": 16000,
                "speed_ratio": 1.0,
                "volume_ratio": 1.0,
                "pitch_ratio": 1.0,
            },
            "request": {
                "reqid": str(uuid.uuid4()),
                "text": text,
                "text_type": "plain",
                "operation": "query",
            },
        }
        headers = {
            "Authorization": f"Bearer;{token}",
            "Content-Type": "application/json",
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=25)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:160]}")
        res = resp.json()
        if res.get("code") != 3000 or not res.get("data"):
            raise RuntimeError(f"豆包 v1 返回异常 code={res.get('code')}: {res.get('message', '')[:120]}")
        raw = base64.b64decode(res["data"])
        return decode_audio_bytes_to_pcm16(raw, volume=vol, target_sr=16000)

    def _synth_openai_compat(
        self,
        text: str,
        base_url: str,
        api_key: str,
        model: str,
        voice: str,
        volume: float,
    ) -> Tuple[bytes, float]:
        if not base_url:
            raise RuntimeError("请填写 OpenAI 兼容 TTS 的接口地址 (Base URL)")
        url = base_url.rstrip("/")
        if not url.endswith("/audio/speech"):
            url = f"{url}/audio/speech"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": model or "tts-1",
            "input": text,
            "voice": voice or "alloy",
            "response_format": "wav",
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=25)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:160]}")
        return decode_audio_bytes_to_pcm16(resp.content, volume=volume, target_sr=16000)
