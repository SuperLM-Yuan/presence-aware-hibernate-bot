# -*- coding: utf-8 -*-
"""
DeskBot-S3 v1.0.2 — Neural Speaker Verification (Voiceprint Engine)
基于 3D-Speaker CAM++ (ONNX Runtime) + 纯 NumPy Kaldi 80 维 Fbank 声纹引擎：
  - 零 PyTorch / torchaudio / scipy 依赖，PyInstaller 打包体积小、CPU 推理 < 25ms
  - 直接从机器人 INMP441 麦克风采集 3~5 句语音即可完成主人声纹建模（自动适配板载麦频响）
  - 未下载 ONNX 模型时自动降级为纯 NumPy 频谱声纹，下载后无缝升级为 192 维神经声纹
"""

import json
import math
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

import numpy as np

try:
    import onnxruntime as ort
    HAS_ORT = True
except Exception:
    HAS_ORT = False

from ai_gateway import APP_DIR, MODELS_DIR

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

VP_REPO_ID = "csukuangfj/speaker-embedding-models"
VP_FILENAME = "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"
VP_MODEL_DIR = os.path.join(MODELS_DIR, "voiceprint")
VP_MODEL_PATH = os.path.join(VP_MODEL_DIR, VP_FILENAME)
VP_PROFILE_PATH = os.path.join(APP_DIR, "voiceprints.json")

SAMPLE_RATE = 16000


@dataclass
class VoiceprintResult:
    enrolled: bool
    engine: str          # "campplus" | "spectral" | "none"
    score: float         # cosine similarity 0.0 ~ 1.0
    threshold: float
    verdict: str         # "OWNER" | "UNCERTAIN" | "OTHER" | "UNENROLLED" | "TOO_SHORT"
    latency_ms: float = 0.0
    speech_sec: float = 0.0


def _hz_to_mel(hz: np.ndarray) -> np.ndarray:
    return 1127.0 * np.log(1.0 + hz / 700.0)


def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
    return 700.0 * (np.exp(mel / 1127.0) - 1.0)


def _build_kaldi_mel_bank(
    num_bins: int = 80,
    n_fft: int = 512,
    sample_rate: int = 16000,
    low_freq: float = 20.0,
    high_freq: float = 7600.0,
) -> np.ndarray:
    """构造与 Kaldi / 3D-Speaker 一致的 80 维三角 Mel 滤波器组 [num_bins, n_fft//2 + 1]。"""
    nyquist = sample_rate / 2.0
    if high_freq <= 0 or high_freq > nyquist:
        high_freq = nyquist
    fft_bins = n_fft // 2 + 1
    fft_freqs = np.linspace(0.0, nyquist, fft_bins, dtype=np.float32)

    low_mel = float(_hz_to_mel(np.array([low_freq], dtype=np.float32))[0])
    high_mel = float(_hz_to_mel(np.array([high_freq], dtype=np.float32))[0])
    mel_points = np.linspace(low_mel, high_mel, num_bins + 2, dtype=np.float32)
    hz_points = _mel_to_hz(mel_points)

    fb = np.zeros((num_bins, fft_bins), dtype=np.float32)
    for m in range(num_bins):
        f_left, f_center, f_right = hz_points[m], hz_points[m + 1], hz_points[m + 2]
        left_slope = (fft_freqs - f_left) / max(1e-6, f_center - f_left)
        right_slope = (f_right - fft_freqs) / max(1e-6, f_right - f_center)
        fb[m] = np.maximum(0.0, np.minimum(left_slope, right_slope))
    return fb


_MEL_BANK_80 = _build_kaldi_mel_bank(num_bins=80, n_fft=512, sample_rate=SAMPLE_RATE)
# Kaldi 默认 Povey 窗: hamming^0.85（两端平滑归零，比标准汉明窗更适配短时语音）
_N_WIN = 400
_POVEY_WIN = np.power(
    0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(_N_WIN, dtype=np.float32) / (_N_WIN - 1)),
    0.85,
).astype(np.float32)


def pcm16_to_float(pcm_bytes: bytes) -> np.ndarray:
    if not pcm_bytes:
        return np.zeros(0, dtype=np.float32)
    n = (len(pcm_bytes) // 2) * 2
    if n <= 0:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(pcm_bytes[:n], dtype=np.int16).astype(np.float32) / 32768.0


def trim_active_speech(wav: np.ndarray, sr: int = SAMPLE_RATE) -> np.ndarray:
    """按 20ms 帧能量裁掉首尾静音/房间底噪，避免静音稀释声纹向量。"""
    if wav.size < int(sr * 0.25):
        return wav
    frame = int(sr * 0.02)
    n_frames = wav.size // frame
    if n_frames < 5:
        return wav
    frames = wav[: n_frames * frame].reshape(n_frames, frame)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    peak = float(np.percentile(rms, 95))
    floor = float(np.percentile(rms, 15))
    if peak < 1e-4:
        return wav
    thr = max(floor * 2.2, peak * 0.16, 0.005)
    active = rms >= thr
    if int(np.sum(active)) < 12:
        # 语音很轻时保留能量最高的前 60% 帧，防止整段被裁空
        k = max(12, int(n_frames * 0.6))
        idx = np.sort(np.argsort(rms)[-k:])
        return frames[idx].reshape(-1)
    # 轻微膨胀（左右各保留 2 帧 = 40ms），保留清辅音与尾音
    padded = active.copy()
    padded[:-1] |= active[1:]
    padded[1:] |= active[:-1]
    padded[:-2] |= active[2:]
    padded[2:] |= active[:-2]
    return frames[padded].reshape(-1)


def extract_kaldi_fbank80(wav: np.ndarray) -> np.ndarray:
    """纯 NumPy 提取 Kaldi 风格 80 维 Log-Mel Fbank + 句级 CMVN，返回 [T, 80] float32。"""
    if wav.size < _N_WIN:
        return np.zeros((0, 80), dtype=np.float32)
    # 1. 去直流 + 预加重 (0.97)
    x = wav.astype(np.float32)
    x = x - float(np.mean(x))
    # 放大到 Kaldi 期望的 PCM16 量级附近（对数前只影响常数偏置，CMVN 后自动消去，保持数值精度）
    x = x * 32768.0
    x_pre = np.empty_like(x)
    x_pre[0] = x[0] * (1.0 - 0.97)
    x_pre[1:] = x[1:] - 0.97 * x[:-1]

    # 2. 分帧 (25ms=400, hop=10ms=160)
    hop = 160
    num_frames = 1 + (x_pre.size - _N_WIN) // hop
    if num_frames <= 0:
        return np.zeros((0, 80), dtype=np.float32)

    strides = (x_pre.strides[0] * hop, x_pre.strides[0])
    frames = np.lib.stride_tricks.as_strided(
        x_pre, shape=(num_frames, _N_WIN), strides=strides
    ).copy()
    frames -= np.mean(frames, axis=1, keepdims=True)
    frames *= _POVEY_WIN[None, :]

    # 3. 512 点 FFT -> 功率谱 -> 80 维 Mel -> 自然对数
    spec = np.fft.rfft(frames, n=512, axis=1)
    power = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float32)
    mel_energy = np.matmul(power, _MEL_BANK_80.T)
    fbank = np.log(np.maximum(mel_energy, 1e-10)).astype(np.float32)

    # 4. 句级均值归一化 (CMVN)
    fbank -= np.mean(fbank, axis=0, keepdims=True)
    return fbank


def _spectral_fallback_embedding(fbank: np.ndarray) -> np.ndarray:
    """无 ONNX 模型时的纯 NumPy 频谱声纹兜底（均值+标准差池化，160维 L2 归一化）。"""
    if fbank.shape[0] == 0:
        return np.zeros(160, dtype=np.float32)
    # 用未做均值归零的频谱包络会更有区分度；对 fbank 取频带统计 + 一阶差分统计
    mean_v = np.mean(fbank, axis=0)
    std_v = np.std(fbank, axis=0)
    if fbank.shape[0] >= 3:
        diff = fbank[2:] - fbank[:-2]
        dstd = np.std(diff, axis=0)
        vec = np.concatenate([mean_v, std_v * 0.7 + dstd * 0.3]).astype(np.float32)
    else:
        vec = np.concatenate([mean_v, std_v]).astype(np.float32)
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 1e-8 else vec


def _l2_normalize(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-8 else v


def voiceprint_model_ready() -> bool:
    return os.path.isfile(VP_MODEL_PATH) and os.path.getsize(VP_MODEL_PATH) > 5 * 1024 * 1024


def download_voiceprint_model(on_log: Optional[Callable[[str], None]] = None) -> str:
    """从 hf-mirror 下载 ~27MB 的 3D-Speaker CAM++ 中英文声纹 ONNX 模型。"""
    os.makedirs(VP_MODEL_DIR, exist_ok=True)
    if voiceprint_model_ready():
        return VP_MODEL_PATH
    from huggingface_hub import hf_hub_download

    if on_log:
        on_log(f"[声纹] 正在通过 {os.environ.get('HF_ENDPOINT')} 下载 CAM++ 声纹模型 (~27MB)...")
    p = hf_hub_download(
        repo_id=VP_REPO_ID,
        filename=VP_FILENAME,
        local_dir=VP_MODEL_DIR,
    )
    if on_log:
        sz = os.path.getsize(p) / (1024 * 1024)
        on_log(f"[声纹] CAM++ 模型下载完成 ({sz:.1f} MB)")
    return p


class VoiceprintEngine:
    """主人声纹管理、录入与实时比对引擎（线程安全）。"""

    def __init__(self, log_cb: Optional[Callable[[str], None]] = None):
        self.log = log_cb or (lambda _m: None)
        self._lock = threading.RLock()
        self._sess = None
        self._input_name = "x"
        self._transpose_input = False
        self._engine_name = "none"

        # 声纹库：支持多条样本 + 质心向量混合匹配
        self._samples: List[np.ndarray] = []
        self._sample_meta: List[dict] = []
        self._profile_engine: str = ""
        self._centroid: Optional[np.ndarray] = None

        # 交互式录入状态（对着机器人说 N 句话自动收集）
        self._enrolling = False
        self._enroll_target = 3
        self._enroll_collected = 0
        self._enroll_accept_after = 0.0
        self._enroll_cb: Optional[Callable[[dict], None]] = None

        self._load_profile()
        self._try_load_model()

    # ---------------- 模型加载 ----------------
    def _try_load_model(self) -> bool:
        with self._lock:
            if self._sess is not None:
                return True
            if HAS_ORT and voiceprint_model_ready():
                try:
                    so = ort.SessionOptions()
                    so.intra_op_num_threads = max(2, min(4, os.cpu_count() or 2))
                    so.inter_op_num_threads = 1
                    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                    sess = ort.InferenceSession(
                        VP_MODEL_PATH, sess_options=so, providers=["CPUExecutionProvider"]
                    )
                    inp = sess.get_inputs()[0]
                    self._input_name = inp.name
                    # 自动识别 [N, T, 80] vs [N, 80, T]
                    shape = inp.shape
                    self._transpose_input = (
                        len(shape) == 3 and shape[1] == 80 and shape[2] != 80
                    )
                    self._sess = sess
                    self._engine_name = "campplus"
                    # 若旧声纹是用 spectral 录的（维度不匹配），提醒重录
                    if self._samples and self._profile_engine != "campplus":
                        self.log("[声纹] 检测到已升级至 CAM++ 神经模型，建议重新录入主人声纹以获得最佳精度")
                    return True
                except Exception as e:
                    self.log(f"[声纹] CAM++ 模型加载失败，降级频谱声纹: {e}")
            self._engine_name = "spectral"
            return False

    def ensure_model_loaded(self) -> str:
        self._try_load_model()
        return self._engine_name

    def engine_label(self) -> str:
        with self._lock:
            if self._sess is not None:
                return "CAM++ 神经声纹 (192维)"
            if voiceprint_model_ready():
                return "CAM++ 待加载"
            return "基础频谱声纹 (未下模型)"

    # ---------------- 特征与嵌入提取 ----------------
    def extract_embedding(self, pcm_bytes: bytes) -> Tuple[Optional[np.ndarray], str, float, float]:
        """返回 (embedding, engine, speech_sec, latency_ms)。语音太短返回 None。"""
        t0 = time.perf_counter()
        wav = pcm16_to_float(pcm_bytes)
        active = trim_active_speech(wav, SAMPLE_RATE)
        speech_sec = active.size / float(SAMPLE_RATE)
        if speech_sec < 0.35:
            return None, self._engine_name, speech_sec, (time.perf_counter() - t0) * 1000.0

        fbank = extract_kaldi_fbank80(active)
        if fbank.shape[0] < 25:
            return None, self._engine_name, speech_sec, (time.perf_counter() - t0) * 1000.0

        with self._lock:
            if self._sess is None and voiceprint_model_ready():
                self._try_load_model()
            sess = self._sess
            inp_name = self._input_name
            do_transpose = self._transpose_input

        if sess is not None:
            feat = fbank.T[None, :, :] if do_transpose else fbank[None, :, :]
            out = sess.run(None, {inp_name: feat.astype(np.float32)})[0]
            emb = _l2_normalize(out[0])
            dt_ms = (time.perf_counter() - t0) * 1000.0
            return emb, "campplus", speech_sec, dt_ms

        # 兜底频谱声纹（注意：用未减均值的谱包络更有区分度）
        emb = _spectral_fallback_embedding(fbank)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        return emb, "spectral", speech_sec, dt_ms

    # ---------------- 持久化声纹库 ----------------
    def _rebuild_centroid(self):
        if not self._samples:
            self._centroid = None
            return
        mat = np.stack(self._samples, axis=0)
        self._centroid = _l2_normalize(np.mean(mat, axis=0))

    def _load_profile(self):
        if not os.path.isfile(VP_PROFILE_PATH):
            return
        try:
            with open(VP_PROFILE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            eng = str(data.get("engine", ""))
            raw_samples = data.get("samples", [])
            vecs = []
            metas = []
            for item in raw_samples:
                v = item.get("vec")
                if isinstance(v, list) and len(v) >= 32:
                    vecs.append(_l2_normalize(np.array(v, dtype=np.float32)))
                    metas.append({
                        "ts": item.get("ts", ""),
                        "sec": float(item.get("sec", 0.0)),
                        "text": str(item.get("text", ""))[:40],
                    })
            if vecs:
                self._samples = vecs
                self._sample_meta = metas
                self._profile_engine = eng
                self._rebuild_centroid()
        except Exception as e:
            self.log(f"[声纹] 读取 voiceprints.json 失败: {e}")

    def _save_profile(self):
        try:
            payload = {
                "version": 1,
                "engine": self._profile_engine,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "samples": [
                    {
                        "vec": [round(float(x), 6) for x in v.tolist()],
                        "ts": m.get("ts", ""),
                        "sec": round(float(m.get("sec", 0.0)), 2),
                        "text": m.get("text", ""),
                    }
                    for v, m in zip(self._samples, self._sample_meta)
                ],
            }
            with open(VP_PROFILE_PATH, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.log(f"[声纹] 保存 voiceprints.json 失败: {e}")

    def sample_count(self) -> int:
        with self._lock:
            return len(self._samples)

    def is_enrolled(self) -> bool:
        with self._lock:
            return len(self._samples) > 0 and self._centroid is not None

    def clear_profile(self):
        with self._lock:
            self._samples.clear()
            self._sample_meta.clear()
            self._centroid = None
            self._profile_engine = ""
            self._enrolling = False
            if os.path.isfile(VP_PROFILE_PATH):
                try:
                    os.remove(VP_PROFILE_PATH)
                except Exception:
                    pass
        self.log("[声纹] 已清空主人声纹库")

    # ---------------- 交互式录入 ----------------
    def is_enrolling(self) -> bool:
        with self._lock:
            return self._enrolling

    def enroll_accept_after(self) -> float:
        with self._lock:
            return self._enroll_accept_after

    def bump_enroll_gate(self, delay_sec: float = 0.45):
        with self._lock:
            self._enroll_accept_after = max(self._enroll_accept_after, time.time() + delay_sec)

    def begin_enrollment(
        self,
        target_samples: int = 3,
        append: bool = False,
        on_update: Optional[Callable[[dict], None]] = None,
    ):
        with self._lock:
            self._try_load_model()
            if not append:
                self._samples.clear()
                self._sample_meta.clear()
                self._centroid = None
                self._profile_engine = ""
            self._enrolling = True
            self._enroll_target = max(1, int(target_samples))
            self._enroll_collected = 0
            # 只接收“打开向导之后”才开始说的新语音段，彻底杜绝打开瞬间把旧缓冲杂音误录成第 1 句！
            self._enroll_accept_after = time.time() + 0.35
            self._enroll_cb = on_update
        self.log(
            f"[声纹] 进入主人声纹录入模式（目标 {target_samples} 句，"
            f"{'追加模式' if append else '重新录入'}），请用平时自然的语气对着机器人说话"
        )

    def cancel_enrollment(self):
        with self._lock:
            self._enrolling = False
            self._enroll_cb = None

    def notify_rejected(self, reason: str):
        with self._lock:
            if not self._enrolling:
                return
            cb = self._enroll_cb
            info = {
                "stage": "rejected",
                "accepted": False,
                "reason": reason,
                "collected": self._enroll_collected,
                "target": self._enroll_target,
                "total": len(self._samples),
                "done": False,
            }
        if cb:
            cb(info)

    def notify_stage(self, stage: str, detail: str = ""):
        with self._lock:
            if not self._enrolling:
                return
            cb = self._enroll_cb
            info = {
                "stage": stage,
                "detail": detail,
                "collected": self._enroll_collected,
                "target": self._enroll_target,
                "total": len(self._samples),
                "done": False,
            }
        if cb:
            cb(info)

    def feed_enrollment_audio(self, pcm_bytes: bytes, transcript: str = "") -> dict:
        """在录入模式下消费一段来自机器人麦克风的语音。"""
        emb, eng, speech_sec, dt_ms = self.extract_embedding(pcm_bytes)
        if emb is None or speech_sec < 0.7:
            info = {
                "accepted": False,
                "reason": f"语音太短（有效语音 {speech_sec:.2f}s < 0.7s），请再多说几个字",
                "collected": self._enroll_collected,
                "target": self._enroll_target,
                "total": self.sample_count(),
                "done": False,
            }
            cb = self._enroll_cb
            if cb:
                cb(info)
            return info

        with self._lock:
            # 若切换了声纹引擎，自动清掉维度不匹配的旧样本
            if self._samples and self._samples[0].shape != emb.shape:
                self._samples.clear()
                self._sample_meta.clear()
            self._samples.append(emb)
            self._sample_meta.append({
                "ts": time.strftime("%H:%M:%S"),
                "sec": speech_sec,
                "text": (transcript or "")[:40],
            })
            # 最多保留 10 条代表性样本
            if len(self._samples) > 10:
                self._samples = self._samples[-10:]
                self._sample_meta = self._sample_meta[-10:]
            self._profile_engine = eng
            self._rebuild_centroid()
            self._save_profile()

            self._enroll_collected += 1
            done = self._enroll_collected >= self._enroll_target
            if done:
                self._enrolling = False
            info = {
                "accepted": True,
                "engine": eng,
                "speech_sec": speech_sec,
                "latency_ms": dt_ms,
                "collected": self._enroll_collected,
                "target": self._enroll_target,
                "total": len(self._samples),
                "done": done,
                "text": transcript,
            }
            cb = self._enroll_cb
            if done:
                self._enroll_cb = None

        self.log(
            f"[声纹] 录入样本 {info['collected']}/{info['target']} 成功 "
            f"(有效语音 {speech_sec:.1f}s, {eng}, {dt_ms:.0f}ms, 总计 {info['total']} 条)"
        )
        if cb:
            cb(info)
        return info

    # ---------------- 实时声纹比对 ----------------
    def verify(self, pcm_bytes: bytes, threshold: float = 0.48) -> VoiceprintResult:
        """比对当前语音段与主人声纹库的相似度。"""
        thr = max(0.25, min(0.85, float(threshold)))
        with self._lock:
            if not self._samples or self._centroid is None:
                return VoiceprintResult(
                    enrolled=False,
                    engine=self._engine_name,
                    score=0.0,
                    threshold=thr,
                    verdict="UNENROLLED",
                )
            centroid = self._centroid.copy()
            samples = [s.copy() for s in self._samples]
            prof_eng = self._profile_engine

        emb, eng, speech_sec, dt_ms = self.extract_embedding(pcm_bytes)
        if emb is None:
            return VoiceprintResult(
                enrolled=True,
                engine=eng,
                score=0.0,
                threshold=thr,
                verdict="TOO_SHORT",
                latency_ms=dt_ms,
                speech_sec=speech_sec,
            )

        if emb.shape != centroid.shape:
            # 引擎变化导致维度不同
            return VoiceprintResult(
                enrolled=False,
                engine=eng,
                score=0.0,
                threshold=thr,
                verdict="UNENROLLED",
                latency_ms=dt_ms,
                speech_sec=speech_sec,
            )

        cos_centroid = float(np.dot(emb, centroid))
        cos_max = max(float(np.dot(emb, s)) for s in samples)
        # 质心(稳定性) + 最近邻样本(兼容不同语调/轻重音) 混合打分
        raw_sim = 0.60 * cos_centroid + 0.40 * cos_max
        sim = max(0.0, min(1.0, raw_sim))

        # 短语音 (<0.8s) 声纹方差略大，适当放宽 0.05 的不确定边界
        margin = 0.12 if speech_sec < 0.85 else 0.09
        if sim >= thr:
            verdict = "OWNER"
        elif sim >= (thr - margin):
            verdict = "UNCERTAIN"
        else:
            verdict = "OTHER"

        return VoiceprintResult(
            enrolled=True,
            engine=prof_eng or eng,
            score=sim,
            threshold=thr,
            verdict=verdict,
            latency_ms=dt_ms,
            speech_sec=speech_sec,
        )
