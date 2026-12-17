# -*- coding: utf-8 -*-
"""
DeskBot-S3 Phase 2 — PC AI Voice & HD Vision Gateway
通过 Wi-Fi TCP 19528 与 ESP32-S3 双向通信：
  - 接收小板 I2S 麦克风 16kHz PCM 语音流
  - 本地 faster-whisper 语音识别 + 自定义唤醒词 + 18秒免唤醒连续追问
  - 智能视觉意图识别 -> 按需向小板请求 800x600 (SVGA) 高清硬件 JPEG 照片
  - 支持多后端：本地 Ollama (RTX 5070 Ti 飞速) / 智谱 GLM-4V / 通义 Qwen-VL / 豆包 / Gemini / 自定义 OpenAI API
  - 多供应商可插拔 TTS（预留 Lumo 官方语音云 / 通义 Qwen-TTS / 豆包 TTS / OpenAI 兼容 / 本地离线 Kokoro v1.1-zh 保底）-> 16kHz PCM 流式下发到小板 I2S 扬声器播放
"""

import asyncio
import base64
import io
import ipaddress
import os
import sys
import queue
import re
import socket
import struct
import threading
import time
import wave

from typing import Optional
import requests
try:
    from uia_harness import EarlyTranscriber
    HAS_EARLY_ASR = True
except Exception:
    EarlyTranscriber = None
    HAS_EARLY_ASR = False
try:
    import psutil
    _HAS_PSUTIL = True
except Exception:
    _HAS_PSUTIL = False

# 国内直连 huggingface.co 基本都会 ConnectTimeout（WinError 10060），
# faster-whisper 首次下载模型会卡死在这里。默认走国内镜像；
# 想换回官方或自建镜像，设环境变量 HF_ENDPOINT 即可覆盖。
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "30")
os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "120")

def _app_dir() -> str:
    """程序数据目录：打包成 exe 后用 exe 所在目录，源码运行用脚本目录。

    不能直接用 __file__：PyInstaller 打包后 __file__ 指向 _MEIPASS 临时解压目录，
    models/ 和 config.json 会落到临时目录里，重启（或 onefile 每次启动）就丢。
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


APP_DIR = _app_dir()

# ctranslate2 用 GPU 时要动态加载 cublas64_12.dll / cudnn64_9.dll。
# 这些 DLL 由 pip 包 nvidia-cublas-cu12 / nvidia-cudnn-cu12 提供，
# 但不加进 DLL 搜索路径的话，ctranslate2 只会静默退回 CPU。
_CUDA_DLL_HANDLES = []


def _prepare_cuda_dlls():
    added = []
    cands = []
    try:
        import site
        for sp in list(site.getsitepackages()) + [site.getusersitepackages()]:
            p = os.path.join(sp, "nvidia")
            if not os.path.isdir(p):
                continue
            for sub in ("cublas", "cudnn", "cuda_runtime", "cufft"):
                cands.append(os.path.join(p, sub, "bin"))
    except Exception:
        pass

    # 打包成 exe 后，site-packages 里没有用户的 nvidia 包，需要额外找：
    # 1) exe 同目录下的 cuda\ 文件夹（用户可自行拷贝 DLL 进去）
    cands.append(os.path.join(APP_DIR, "cuda"))
    # 2) 系统安装的 CUDA Toolkit
    tk = r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA"
    if os.path.isdir(tk):
        try:
            for v in os.listdir(tk):
                cands.append(os.path.join(tk, v, "bin"))
        except Exception:
            pass

    for b in cands:
        if not os.path.isdir(b):
            continue
        try:
            _CUDA_DLL_HANDLES.append(os.add_dll_directory(b))
        except Exception:
            pass
        os.environ["PATH"] = b + os.pathsep + os.environ.get("PATH", "")
        if b not in added:
            added.append(b)
    return added


_CUDA_DLL_DIRS = _prepare_cuda_dlls()

from tts_manager import (
    DEFAULT_TTS_PROVIDER,
    HAS_TTS,
    TTS_PROVIDERS,
    TTS_PROVIDER_DEFAULTS,
    TTS_VOICES,
    UnifiedTTSManager,
    get_provider_defaults,
    get_provider_voices,
    provider_id_to_label,
    provider_label_to_id,
)

try:
    from faster_whisper import WhisperModel
    HAS_ASR = True
except ImportError:
    HAS_ASR = False


VOICE_TCP_PORT = 19528

# 项目自带模型目录（随仓库一起分发，装好即可离线运行，不受网络/代理影响）
MODELS_DIR = os.path.join(APP_DIR, "models")
# 调试用：把板子上行的语音段存成 wav，便于排查"麦克风到底录到了什么"
DEBUG_AUDIO_DIR = os.path.join(APP_DIR, "debug_audio")

# 可选语音识别模型（体积为近似下载量，单位 MB）
ASR_MODEL_CHOICES = ["tiny", "base", "small", "medium"]
ASR_MODEL_SIZE_MB = {"tiny": 75, "base": 145, "small": 464, "medium": 1530}


def asr_model_dir(model_size: str) -> str:
    return os.path.join(MODELS_DIR, f"faster-whisper-{model_size}")


def asr_model_ready(model_size: str) -> bool:
    return os.path.isfile(os.path.join(asr_model_dir(model_size), "model.bin"))


def _dir_size_mb(path: str) -> float:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total / (1024 * 1024)


def download_asr_model(model_size: str, on_progress=None, should_stop=None, retries: int = 4) -> str:
    """把指定模型下载到项目 models 目录，返回目录路径。

    模型不随仓库分发（体积太大），用户首次使用时按需下载。
    on_progress(downloaded_mb) 会被周期调用；should_stop() 返回 True 则中止。
    镜像站偶尔会 429 限流，这里带指数退避重试。
    """
    target = asr_model_dir(model_size)
    os.makedirs(target, exist_ok=True)
    from huggingface_hub import snapshot_download

    done = {"flag": False, "err": None}

    def _worker():
        import time as _t
        last_err = None
        for attempt in range(retries):
            try:
                snapshot_download(
                    repo_id=f"Systran/faster-whisper-{model_size}",
                    local_dir=target,
                    allow_patterns=["config.json", "model.bin", "tokenizer.json",
                                    "vocabulary.txt", "preprocessor_config.json"],
                    max_workers=4,
                )
                last_err = None
                break
            except Exception as e:
                last_err = e
                msg = str(e)
                rate_limited = ("429" in msg) or ("Too Many" in msg) or ("rate limit" in msg.lower())
                if attempt >= retries - 1:
                    break
                wait = (20 if rate_limited else 6) * (attempt + 1)
                for _ in range(wait):
                    if should_stop and should_stop():
                        break
                    _t.sleep(1)
        done["err"] = last_err
        done["flag"] = True

    threading.Thread(target=_worker, daemon=True, name=f"dl_{model_size}").start()
    import time as _t
    while not done["flag"]:
        _t.sleep(1.0)
        if should_stop and should_stop():
            return ""
        if on_progress:
            try:
                on_progress(_dir_size_mb(target))
            except Exception:
                pass
    if done["err"]:
        raise done["err"]
    # 清掉 hf 的下载临时缓存，避免仓库/体积翻倍
    import shutil
    shutil.rmtree(os.path.join(target, ".cache"), ignore_errors=True)
    return target

PKT_MIC_PCM = 0x01
PKT_MIC_END = 0x02
PKT_SPK_PCM = 0x03
PKT_SPK_END = 0x04
PKT_SNAP_REQ = 0x05
PKT_SNAP_JPG = 0x06
PKT_AI_STATE = 0x07
PKT_PING = 0x08
PKT_PONG = 0x09


def _is_tun_ip(ip_str: str) -> bool:
    """检测 Clash / Mihomo / v2rayN 等虚拟 TUN 网卡网段 (RFC 2544: 198.18.0.0/15)。"""
    return bool(ip_str and (ip_str.startswith("198.18.") or ip_str.startswith("198.19.")))


_IFACE_CACHE = []
_IFACE_LOCK = threading.Lock()
_IFACE_THREAD_STARTED = False


def _scan_real_ipv4_interfaces_now():
    """真正查询本机物理/热点 IPv4 网卡（仅在后台线程调用，绝不阻塞 Tkinter 主线程！）。"""
    out = []
    if not _HAS_PSUTIL:
        return out
    try:
        stats = psutil.net_if_stats()
        for ifname, addrs in psutil.net_if_addrs().items():
            st = stats.get(ifname)
            if st and not st.isup:
                continue
            low = ifname.lower()
            if any(k in low for k in ("meta", "clash", "mihomo", "wintun", "tun", "tap", "tailscale", "zerotier")):
                continue
            for a in addrs:
                if a.family != socket.AF_INET:
                    continue
                ip = a.address or ""
                if not ip or ip.startswith("127.") or ip.startswith("169.254.") or _is_tun_ip(ip):
                    continue
                mask = a.netmask or "255.255.255.0"
                try:
                    iface = ipaddress.IPv4Interface(f"{ip}/{mask}")
                    bcast = str(iface.network.broadcast_address)
                except Exception:
                    bcast = "255.255.255.255"
                out.append((ip, mask, bcast, ifname))
    except Exception:
        pass
    return out


def _ensure_iface_bg_refresher():
    global _IFACE_THREAD_STARTED, _IFACE_CACHE
    if _IFACE_THREAD_STARTED:
        return
    with _IFACE_LOCK:
        if _IFACE_THREAD_STARTED:
            return
        _IFACE_THREAD_STARTED = True
        _IFACE_CACHE = _scan_real_ipv4_interfaces_now()

        def _bg():
            global _IFACE_CACHE
            while True:
                time.sleep(2.5)
                try:
                    fresh = _scan_real_ipv4_interfaces_now()
                    with _IFACE_LOCK:
                        _IFACE_CACHE = fresh
                except Exception:
                    pass

        threading.Thread(target=_bg, daemon=True, name="iface_cache").start()


def list_real_ipv4_interfaces():
    """无阻塞读取缓存的真实物理/热点 IPv4 网卡列表（绝不在开/关移动热点时卡死界面）。"""
    _ensure_iface_bg_refresher()
    with _IFACE_LOCK:
        return list(_IFACE_CACHE)


def find_same_subnet_local_ip(target_ip: str) -> str:
    """若本机有真实网卡与 target_ip 在同一子网，返回该网卡 IP 以绕过 TUN 代理直连。"""
    try:
        t_addr = ipaddress.IPv4Address(target_ip)
    except Exception:
        return ""
    for ip, mask, _bcast, _ifname in list_real_ipv4_interfaces():
        try:
            net = ipaddress.IPv4Network(f"{ip}/{mask}", strict=False)
            if t_addr in net:
                return ip
        except Exception:
            continue
    return ""

AI_ST_IDLE = 0
AI_ST_LISTENING = 1
AI_ST_THINKING = 2
AI_ST_SPEAKING = 3
AI_ST_CURIOUS = 4

AI_PRESETS = {
    "DeepSeek (多模态视觉 · 极速推荐)": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "models": ["deepseek-flash", "deepseek-v4-pro"],
        "api_key": "",
    },
    "智谱 GLM (免费视觉额度)": {
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4v-flash",
        "models": ["glm-4v-flash", "glm-4.5v", "glm-4-flash"],
        "api_key": "",
    },
    "通义千问 (阿里云)": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-vl-plus",
        "models": ["qwen-vl-plus", "qwen-vl-max", "qwen-turbo", "qwen-plus"],
        "api_key": "",
    },
    "火山豆包 (方舟)": {
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-1-5-vision-pro-32k-250115",
        "models": ["doubao-1-5-vision-pro-32k-250115", "doubao-1-5-ui-tars-250428"],
        "api_key": "",
    },
    "Google Gemini": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro"],
        "api_key": "",
    },
    "本地 Ollama (免Key/GPU加速)": {
        "base_url": "http://localhost:11434/v1",
        "model": "qwen2.5vl:7b",
        "models": ["qwen2.5vl:7b", "qwen2.5:7b", "gemma3:12b"],
        "api_key": "ollama",
    },
    "自定义 OpenAI 兼容接口": {
        "base_url": "",
        "model": "",
        "models": [],
        "api_key": "",
    },
}

_LEGACY_PRESET_MAP = {
    "DeepSeek (纯文本聊天)": "DeepSeek (多模态视觉 · 极速推荐)",
    "智谱 GLM-4V-Flash (免费视觉额度)": "智谱 GLM (免费视觉额度)",
    "通义千问 Qwen-VL (阿里云)": "通义千问 (阿里云)",
    "豆包视觉 (火山方舟)": "火山豆包 (方舟)",
    "Gemini 2.5 Flash (OpenAI兼容)": "Google Gemini",
    "本地 Ollama (免Key/推荐5070Ti)": "本地 Ollama (免Key/GPU加速)",
    "自定义 OpenAI 兼容 API": "自定义 OpenAI 兼容接口",
}


def normalize_ai_preset_name(name: str) -> str:
    n = (name or "").strip()
    if n in AI_PRESETS:
        return n
    if n in _LEGACY_PRESET_MAP:
        return _LEGACY_PRESET_MAP[n]
    return "DeepSeek (多模态视觉 · 极速推荐)"

# TTS 音色列表由 kokoro_tts.KOKORO_VOICES（Apache 2.0 本地离线可商用）提供并重导出为 TTS_VOICES

# 视觉意图关键词：只用"明确表达要看"的短语。
# 之前为了召回率写得太宽泛（"这个""什么""看""东西"），
# 导致"我想这个"、"吃晚饭"这种被识别错的半句话也会触发抓拍。
VISION_KEYWORDS = (
    "看看这", "看一下", "帮我看看", "瞅一眼", "瞧一眼",
    "拍张", "拍照", "拍个", "照片", "拍一下",
    "识别", "识图", "识物",
    "这是什么", "这是啥", "啥东西", "什么东西", "什么颜色",
    "读一下", "念一下", "长什么样", "几只", "什么牌子",
    "手里", "桌上", "屏幕", "镜头前", "我手里",
)

ASR_HALLUCINATIONS = (
    "谢谢观看", "感谢观看", "谢谢收看", "谢谢经理", "请不吝点赞", "字幕由", "字幕提供", "订阅频道",
    "优优独播", "Amara.org", "by索兰娅", "点赞订阅", "谢谢大家",
    # whisper 在噪声段最爱吐的几句（含之前 initial_prompt 的残留）
    "请帮我看看这个是什么东西", "请帮我看看这是什么东西",
    "你好小智请帮我看看", "字幕由Amara", "明镜与点点栏目",
)


def _save_debug_wav(pcm_bytes: bytes, tag: str = ""):
    """保存语音段用于离线排查，只保留最近 8 个，失败静默。"""
    try:
        os.makedirs(DEBUG_AUDIO_DIR, exist_ok=True)
        fn = os.path.join(DEBUG_AUDIO_DIR, time.strftime(f"mic_{tag}%H%M%S.wav"))
        with wave.open(fn, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(pcm_bytes)
        import glob as _glob
        files = sorted(_glob.glob(os.path.join(DEBUG_AUDIO_DIR, "mic_*.wav")))
        for f in files[:-8]:
            try:
                os.remove(f)
            except Exception:
                pass
    except Exception:
        pass


def list_ollama_models(base_url="http://localhost:11434"):
    """检测本机 Ollama 已安装的模型列表"""
    try:
        root = base_url.rstrip("/")
        if root.endswith("/v1"):
            root = root[:-3]
        r = requests.get(f"{root}/api/tags", timeout=2.0)
        if r.status_code == 200:
            models = r.json().get("models", [])
            return [m.get("name", "") for m in models if m.get("name")]
    except Exception:
        pass
    return []


def clean_for_tts(text: str) -> str:
    """移除 Markdown 符号，让语音播报更自然口语化"""
    text = re.sub(r"```[\s\S]*?```", " 代码已省略 ", text)
    text = re.sub(r"[#*`>_~|\[\]]+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000) -> io.BytesIO:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    buf.seek(0)
    return buf


class _RobotVoiceConn:
    """单台机器人的 TCP 19528 语音与视觉连接。"""
    def __init__(self, ip: str, name: str):
        self.ip = ip
        self.name = name or ip
        self.sock = None
        self.connected = False
        self.stop_flag = False
        self.tx_lock = threading.Lock()
        self.snap_lock = threading.Lock()
        self.snap_event = threading.Event()
        self.snap_bytes = b""
        self.mic_bytes = 0
        self.mic_log_t = time.time()
        self.last_diag = ""
        self.last_diag_t = 0.0
        self.has_pong = False
        self.last_rx_t = 0.0
        self.in_speech = False
        self.last_mic_rx_t = 0.0
        self.is_sending_tts = False
        self.tts_busy_until = 0.0

    def close(self):
        s = self.sock
        self.sock = None
        self.connected = False
        if s:
            try:
                s.close()
            except Exception:
                pass

    def send_packet(self, pkt_type: int, payload: bytes = b"", send_timeout: float = 0.0) -> bool:
        with self.tx_lock:
            s = self.sock
            if not s or not self.connected:
                return False
            prev_to = None
            try:
                if send_timeout > 0:
                    prev_to = s.gettimeout()
                    s.settimeout(send_timeout)
                hdr = struct.pack("<BI", pkt_type, len(payload))
                s.sendall(hdr)
                if payload:
                    s.sendall(payload)
                return True
            except Exception:
                return False
            finally:
                if prev_to is not None:
                    try:
                        s.settimeout(prev_to)
                    except Exception:
                        pass


class AiVoiceGateway:
    def __init__(self, get_cfg_fn, on_log, on_status, on_chat, on_snapshot, on_attention=None, on_voice_ready=None):
        """
        支持单机与多机同时连接（多台机器人共享同一个本地 faster-whisper 模型，零额外显存占用）。
        get_cfg_fn: () -> dict (ai_enabled, ai_base_url, ai_api_key, ai_model,
                                wake_words, free_talk, dialog_mode, vp_threshold,
                                vp_strict_owner, allow_clarify, gaze_boost,
                                tts_voice, tts_volume, asr_model)
        on_log: (str) -> None
        on_status: (str, str) -> None  (text, color)
        on_chat: (role, text) -> None  (role: 'user' | 'ai' | 'sys')
        on_snapshot: (bytes) -> None   (JPEG bytes)
        on_attention: (dict) -> None   (实时声纹/注视/决策遥测)
        on_voice_ready: (ip, connected) -> None  (真实 TCP 握手成功/断开通知)
        """
        self.get_cfg = get_cfg_fn
        self.log = on_log
        self.on_status = on_status
        self.on_chat = on_chat
        self.on_snapshot = on_snapshot
        self.on_attention = on_attention or (lambda _d: None)
        self.on_voice_ready = on_voice_ready or (lambda _ip, _ok: None)
        self._idle_hint = ""

        self.running = True
        self._conns_lock = threading.Lock()
        self._conns = {}        # ip -> _RobotVoiceConn
        self.device_ip = ""     # 当前主目标 IP（兼容旧接口与手动提问默认目标）

        self._audio_q = queue.Queue(maxsize=6)  # items: (ip, name, pcm_bytes, gaze_snap, seg_start_t)
        self._tts_q = queue.Queue(maxsize=4)    # items: (ip, text, voice, vol, post_state, gen)
        self._turn_gen = 0                      # 对话轮次号：淘汰积压的过期回复，杜绝“慢两拍答非所问”
        self._asr_model = None
        self._asr_model_name = ""
        self._asr_lock = threading.Lock()
        self._asr_infer_lock = threading.Lock()
        self._early_asr_lock = threading.Lock()
        self._early_asr_handles = {}  # (ip, round(seg_start_t, 3)) -> EarlyTranscriptHandle
        self._asr_cool_until = 0.0

        self._history = []      # 共享对话上下文
        self._last_chat_t = 0.0
        self._recent_proactive_ctx = ""   # 最近一次主动轻声提示的隐式完整详情（防旁人听到，供用户追问“几点/哪个群”时展开）
        self._recent_proactive_ts = 0.0
        self._tts_cache = {}    # (voice, text) -> (pcm_bytes, audio_dur)（声纹引导等固定短语 0ms 零等待播报）
        self._followup_until = {}  # ip -> timestamp
        self._busy = False

        self.last_jpg_path = os.path.join(APP_DIR, "latest_snap.jpg")

        # v1.0.2+: 声纹引擎 + 多模态自然对话感知引擎 + 多供应商统一 TTS 引擎（官方预留/Qwen/豆包/OpenAI/Kokoro保底）
        from voiceprint import VoiceprintEngine
        from natural_attention import NaturalAttentionEngine
        self.voiceprint = VoiceprintEngine(log_cb=self.log)
        self.attention = NaturalAttentionEngine()
        self.tts_mgr = UnifiedTTSManager(log_cb=self.log)

        # v2.0 公共大脑扩展钩子（由 DeskBotApp 注入，不注入时向下完全兼容）
        self.memory_store = None
        self.screen_guard = None
        self.computer_ctrl = None
        self.ambient_observer = None
        self.on_memory_changed = lambda: None
        self._bg_pc_lock = threading.Lock()
        self._bg_pc_thread: Optional[threading.Thread] = None
        self._bg_pc_running: bool = False

    def attach_v2_brain(self, memory_store=None, screen_guard=None, computer_ctrl=None, on_memory_changed=None, ambient_observer=None):
        self.memory_store = memory_store
        self.screen_guard = screen_guard
        self.computer_ctrl = computer_ctrl
        if ambient_observer is not None:
            self.ambient_observer = ambient_observer
        if self.computer_ctrl is not None:
            def _keepalive_board():
                # 后台异步控电脑期间不抢占前台聊天/倾听状态灯；仅同步阻塞执行时保活 THINKING
                if self._bg_pc_running:
                    return
                with self._conns_lock:
                    conns = list(self._conns.values())
                for c in conns:
                    if c.connected and not c.stop_flag:
                        c.send_packet(PKT_AI_STATE, bytes([AI_ST_THINKING]), send_timeout=1.5)
            self.computer_ctrl.on_keepalive = _keepalive_board
        if on_memory_changed:
            self.on_memory_changed = on_memory_changed

    def announce_reminder(self, reminder_content: str):
        """定时提醒到点主动播报：推送至当前在线机器人扬声器并在对话区展示。"""
        text = f"主人，时间到啦，提醒你：{reminder_content}"
        self.on_chat("ai", f"⏰ {text}")
        cfg = self.get_cfg()
        c = self._get_conn("")
        if c and c.connected:
            self._enqueue_tts(c.ip, text, cfg, post_state=AI_ST_IDLE)
        else:
            self.log(f"[定时提醒] 机器人暂未同网在线，已在电脑端提示：{text}")

    def speak_proactive(
        self,
        text: str,
        *,
        context_note: str = "",
        icon: str = "✨",
        open_followup_sec: float = 30.0,
        target_ip: str = "",
    ):
        """主动隐私轻声提示（环境读屏发现新日程 / 回座简报等）：
        - 不加“时间到啦”前缀，只说出保护隐私的温和引子；
        - 将完整细节写入隐式上下文 _recent_proactive_ctx，并开启连续追问窗口，
          方便用户立刻自然追问“哦？几点呀？哪个群发的消息？”。
        """
        spoken = (text or "").strip()
        if not spoken:
            return
        self.on_chat("ai", f"{icon} {spoken}")
        now = time.time()
        self._last_chat_t = now
        self._history.append({"role": "assistant", "content": spoken})
        if len(self._history) > 12:
            self._history = self._history[-12:]
        if context_note and context_note.strip():
            self._recent_proactive_ctx = context_note.strip()
            self._recent_proactive_ts = now

        cfg = self.get_cfg()
        c = self._get_conn(target_ip or "")
        if c and c.connected:
            self._enqueue_tts(c.ip, spoken, cfg, post_state=AI_ST_IDLE)
            if open_followup_sec > 0:
                self.attention.mark_replied(c.ip)
                self._followup_until[c.ip] = now + float(open_followup_sec)
        else:
            self.log(f"[主动提示] 机器人暂未同网在线，已在电脑端提示：{spoken}")

    @staticmethod
    def _is_verbal_stop_command(text: str) -> bool:
        """判断用户是否在口头叫停正在后台执行的控电脑任务（短句精确匹配，不误伤普通长对话）。"""
        raw = (text or "").strip()
        if not raw or len(raw) > 16:
            return False
        clean = re.sub(r"[\s，,。！!？?、~…呀啊啦了呢吧哦嗯哈]+", "", raw)
        if not clean or len(clean) > 12:
            return False
        exact_stops = {
            "停", "停下", "停止", "停一下", "先停", "先停下", "暂停",
            "别写", "别打", "别弄", "别动", "别操作", "不用写", "不写",
            "取消", "取消任务", "取消操作", "停止任务", "停止操作",
        }
        if clean in exact_stops:
            return True
        sub_stops = (
            "停下", "停一下", "停止操作", "停止任务", "别写", "别打",
            "别弄", "别动", "别操作", "不用写", "取消操作", "取消任务", "快停",
        )
        return any(k in clean for k in sub_stops)

    def _is_pc_task_running(self) -> bool:
        return bool(self._bg_pc_running or (self.computer_ctrl is not None and self.computer_ctrl.is_busy))

    def _build_natural_bg_ack(self, cmd_text: str) -> str:
        """根据具体操作场景生成简短自然的真人感口语应答，告别千篇一律的固定话术。"""
        s = (cmd_text or "").strip()
        idx = int(time.time() * 10) % 2
        if any(k in s for k in ("写一", "写首", "写篇", "写个", "新建", "出师表", "起草", "作文", "报告")):
            if "出师表" in s or "抽诗表" in s or "初诗表" in s:
                return ["好嘞，我这就去开文档给你写出师表，边写也能边聊！", "收到，马上去建文档写出师表，中途随时找我聊！"][idx]
            return ["好嘞，我这就去开文档帮你写，过程中随时聊！", "收到，马上建好文档动笔写，有事随时叫我！"][idx]
        if any(k in s for k in ("翻到", "翻一下", "搜索", "搜一下", "找一下", "查找", "会议消息", "聊天记录")):
            if "微信" in s:
                return ["好嘞，我去微信里帮你翻找一下！", "收到，马上帮你去微信里搜一下！"][idx]
            return ["好嘞，我这就帮你找找看！", "收到，马上帮你搜一下！"][idx]
        if any(k in s for k in ("告诉我", "有什么", "哪些", "多少", "总结", "汇总", "念一下", "读一下", "看看")):
            return ["好嘞，我这就帮你看看！", "收到，我看一眼马上告诉你！"][idx]
        if any(k in s for k in ("放歌", "放首", "放一首", "播放", "音乐", "网易云")):
            return ["好嘞，我这就去给你点首歌放上！", "收到，马上去帮你把音乐播起来！"][idx]
        if any(k in s for k in ("首页", "主页", "返回", "回到")):
            return ["好嘞，我帮你切回首页！", "收到，马上带你回首页！"][idx]
        if any(k in s for k in ("登录", "登陆")):
            return ["好嘞，我去帮你点一下登录！", "收到，马上帮你登录上去！"][idx]
        if any(k in s for k in ("关闭", "关掉", "退出", "不保存", "取消")):
            return ["好嘞，我这就帮你关掉！", "收到，马上帮你处理掉！"][idx]
        if any(k in s for k in ("打开", "点开", "点一下", "点击")):
            return ["好嘞，我这就帮你点开！", "收到，马上帮你弄开！"][idx]
        return ["好嘞，我这就帮你去弄，过程中随时聊！", "收到，交给我去办，随时可以跟我说话！"][idx]

    @staticmethod
    def _trim_spoken_naturally(text: str, max_chars: int = 160) -> str:
        """按自然句号/分号/逗号边界温和收尾，绝不在数字（如会议号 210848048）或词组中间硬截断！"""
        s = (text or "").strip()
        if len(s) <= max_chars:
            return s
        window = s[:max_chars]
        # 优先在句末标点切分，保证语义完整
        for sep in ("。", "！", "？", "；", "\n", "，", "、"):
            pos = window.rfind(sep)
            if pos >= max(28, int(max_chars * 0.45)):
                return window[: pos + 1]
        # 若恰巧切在连续数字/英文中间，往前退到非数字字母处
        cut = max_chars
        while cut > 24 and s[cut - 1].isalnum() and cut < len(s) and s[cut].isalnum():
            cut -= 1
        return s[:cut].rstrip("（([：:,，") + "。"

    def _launch_bg_computer_task(
        self,
        cmd_text: str,
        target_ip: str,
        target_name: str,
        speak: bool,
        cfg: dict,
        force_agent: bool = False,
    ):
        """将耗时控电脑任务委派至独立后台线程执行，立即释放前台语音对话通道。
        返回 (started: bool, ack_reply: str)
        """
        if self.computer_ctrl is None:
            return False, "控电脑模块未就绪"
        with self._bg_pc_lock:
            if self._bg_pc_running or self.computer_ctrl.is_busy:
                live = self.computer_ctrl.get_live_task_summary()
                return False, f"我还在后台忙着呢，{live}要我先停下来吗？"
            self._bg_pc_running = True

        is_info_ask = any(k in (cmd_text or "") for k in ("告诉我", "有什么", "哪些", "多少", "总结", "汇总", "念一下", "读一下", "翻到", "搜索", "找一下", "查一下", "会议"))
        ack_msg = self._build_natural_bg_ack(cmd_text)
        prefix = f"[{target_name}] " if (target_name and len(self._conns) > 1) else ""

        def _bg_runner():
            res = None
            try:
                self.log(f"[Lumo大脑]{prefix}[后台任务启动] {cmd_text}")
                res = self.computer_ctrl.handle_natural_instruction(cmd_text, force_agent=force_agent)
            except Exception as _e:
                self.log(f"[Lumo大脑]{prefix}[后台任务异常] {_e}")
                res = None
            finally:
                with self._bg_pc_lock:
                    self._bg_pc_running = False

            if res is None:
                return
            ok_pc = bool(res.ok)
            msg = (res.message or "").strip() or ("任务完成啦！" if ok_pc else "刚刚没能完成这个操作")
            self.log(f"[Lumo大脑]{prefix}[后台任务完成](ok={ok_pc}): {msg}")
            if res.denied and res.track == "口头急停":
                self.on_chat("sys", f"🛑 {prefix}{msg}")
                return

            if ok_pc:
                spoken = self._trim_spoken_naturally(msg, max_chars=220 if is_info_ask else 140)
            else:
                spoken = self._trim_spoken_naturally(msg, max_chars=110)

            icon = "✅" if ok_pc else "⚠️"
            if speak:
                self.speak_proactive(
                    spoken,
                    context_note=f"刚完成的后台电脑任务「{cmd_text[:50]}」结果：{msg}",
                    icon=icon,
                    open_followup_sec=22.0,
                    target_ip=target_ip,
                )
            else:
                self.on_chat("ai", f"{icon} {prefix}{msg}")

        th = threading.Thread(target=_bg_runner, daemon=True, name="Lumo-BgPC")
        self._bg_pc_thread = th
        th.start()
        return True, ack_msg

    def update_gaze_from_heartbeat(self, ip: str, look_now: int, look_peak: int, face_cnt: int, face_area: int):
        self.attention.update_heartbeat_gaze(ip, look_now, look_peak, face_cnt, face_area)

    @property
    def connected(self) -> bool:
        with self._conns_lock:
            return any(c.connected for c in self._conns.values())

    def connected_ips(self):
        with self._conns_lock:
            return {ip for ip, c in self._conns.items() if c.connected}

    def is_tcp_alive(self, ip: str, max_age: float = 8.0) -> bool:
        """只要 TCP 19528 通道在最近 max_age 秒内有真实收包（音频/PONG/拍照），说明 Wi-Fi 绝对畅通，避免 UDP 抖动引发假断线！"""
        with self._conns_lock:
            c = self._conns.get(ip)
        return bool(c and c.connected and c.last_rx_t > 0 and (time.time() - c.last_rx_t) <= max_age)

    def abort_pending_dialog(self):
        """进入声纹录入或用户主动打断时，立刻作废并清空旧对话/播报队列，防止录入前延迟的旧回复抢话。"""
        self._turn_gen += 1
        for q in (self._audio_q, self._tts_q):
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

    def prewarm_enroll_tts(self):
        """打开声纹向导时后台预合成 3 条极简语音提示，让第 1→2→3 句切换 0 秒等待。"""
        if not HAS_TTS:
            return
        cfg = self.get_cfg()
        pid = cfg.get("tts_provider", DEFAULT_TTS_PROVIDER)
        voice = cfg.get("tts_voice", TTS_VOICES[0][0])
        vol = float(cfg.get("tts_volume", 0.85))
        phrases = ("很好，请说下一句。", "很好，最后一句。", "太棒了，主人声纹录入完成！")

        def _warm():
            for p in phrases:
                key = (pid, voice, round(vol, 2), p)
                if key in self._tts_cache:
                    continue
                try:
                    pcm, _dt, dur, _used = self.tts_mgr.synthesize_pcm16(p, cfg, voice_override=voice, volume_override=vol)
                    if pcm:
                        self._tts_cache[key] = (pcm, dur, _used)
                except Exception:
                    pass

        threading.Thread(target=_warm, daemon=True, name="tts_prewarm").start()

    def test_tts_async(self, sample_text: str = "你好呀，我是咯莫，很高兴认识你！", target_ip: str = ""):
        """测试当前选中的 TTS 供应商与音色：把实际命中的供应商/报错原因直接显示在对话记录里。"""
        def _run():
            cfg = self.get_cfg()
            c = self._get_conn(target_ip)
            try:
                pcm, dt, dur, used = self.tts_mgr.synthesize_pcm16(sample_text, cfg)
                if self.tts_mgr.last_error:
                    msg = f"TTS 试听降级为 {used}（原供应商报错：{self.tts_mgr.last_error}）"
                    self.log(f"[TTS测试] {msg}")
                    self.on_chat("sys", msg)
                else:
                    msg = f"TTS 试听成功：{used}（{dur:.1f}s，耗时 {dt:.2f}s）"
                    self.log(f"[TTS测试] {msg}")
                    self.on_chat("sys", msg)
                if c and c.connected and pcm:
                    # 放入短缓存后直接播报，避免重复合成一次
                    pid = cfg.get("tts_provider", DEFAULT_TTS_PROVIDER)
                    voice = cfg.get("tts_voice", TTS_VOICES[0][0])
                    vol = float(cfg.get("tts_volume", 0.85))
                    self._tts_cache[(pid, voice, round(vol, 2), sample_text)] = (pcm, dur, used)
                    self._enqueue_tts(c.ip, sample_text, cfg, post_state=AI_ST_IDLE)
            except Exception as e:
                self.log(f"[TTS测试] 合成失败: {e}")
                self.on_chat("sys", f"TTS 试听失败: {e}")

        threading.Thread(target=_run, daemon=True, name="tts_test").start()

    def _get_conn(self, ip: str = ""):
        with self._conns_lock:
            if ip and ip in self._conns:
                return self._conns[ip]
            if self.device_ip and self.device_ip in self._conns and self._conns[self.device_ip].connected:
                return self._conns[self.device_ip]
            for c in self._conns.values():
                if c.connected:
                    return c
            return None

    def _refresh_status(self):
        cfg = self.get_cfg()
        if not cfg.get("ai_enabled", True):
            self.on_status("AI 语音网关已暂停", "gray")
            return
        with self._conns_lock:
            total = len(self._conns)
            live = [c for c in self._conns.values() if c.connected]
            first = next(iter(self._conns.values()), None)
        if not total:
            if self._idle_hint:
                self.on_status(self._idle_hint, "#d97706")
            else:
                self.on_status("等待机器人连入同一 Wi-Fi（语音视觉需同网 Wi-Fi 通道）...", "gray")
        elif len(live) == 1:
            c = live[0]
            self.on_status(f"语音+视觉通道已就绪 ({c.name} · {c.ip}:{VOICE_TCP_PORT})", "green")
        elif len(live) > 1:
            names = "、".join(c.name for c in live)
            self.on_status(f"多机语音通道已就绪（共 {len(live)} 台：{names}）", "green")
        elif first:
            if first.last_diag:
                self.on_status(f"⚠ {first.name} 语音未连通：{first.last_diag}", "#dc2626")
            else:
                self.on_status(f"正在连接 {first.name} ({first.ip}:{VOICE_TCP_PORT}) ...", "#d97706")

    def start(self):
        threading.Thread(target=self._worker_loop, daemon=True, name="ai_worker").start()
        threading.Thread(target=self._ping_loop, daemon=True, name="ai_ping").start()
        threading.Thread(target=self._preload_asr, daemon=True, name="ai_preload").start()
        threading.Thread(target=self._tts_worker, daemon=True, name="ai_tts").start()
        threading.Thread(target=self._prewarm_quick_acks, daemon=True, name="tts_ack_warm").start()
        self._refresh_status()

    def _prewarm_quick_acks(self):
        """启动后台静默预合成“好啦！”，让第一次控电脑回应就 0.0s 秒播！"""
        time.sleep(2.0)
        if not HAS_TTS:
            return
        try:
            cfg = self.get_cfg()
            pid = cfg.get("tts_provider", DEFAULT_TTS_PROVIDER)
            voice = cfg.get("tts_voice", TTS_VOICES[0][0])
            vol = float(cfg.get("tts_volume", 0.85))
            p = "好啦！"
            key = (pid, voice, round(vol, 2), p)
            if key not in self._tts_cache:
                pcm, _dt, dur, used = self.tts_mgr.synthesize_pcm16(p, cfg, voice_override=voice, volume_override=vol)
                if pcm:
                    self._tts_cache[key] = (pcm, dur, used)
        except Exception:
            pass

    def _tts_worker(self):
        """独立线程播报，配合 _turn_gen 最新优先淘汰，绝不堆叠过期回复导致慢两拍。"""
        while self.running:
            try:
                item = self._tts_q.get(timeout=0.5)
            except queue.Empty:
                continue
            # 若队列里还有更新的待播回复，直接跳到最新一条
            while True:
                try:
                    newer = self._tts_q.get_nowait()
                    self.log("[TTS] 跳过已过期的排队旧回复，切到最新回答")
                    item = newer
                except queue.Empty:
                    break
            if len(item) == 6:
                ip, text, voice, vol, post_state, gen = item
            elif len(item) == 5:
                ip, text, voice, vol, post_state = item
                gen = self._turn_gen
            else:
                ip, text, voice, vol = item
                post_state = AI_ST_IDLE
                gen = self._turn_gen
            if gen < self._turn_gen:
                self.log(f"[TTS] 丢弃过期旧回复（gen={gen} < {self._turn_gen}）: {text[:18]}")
                continue
            try:
                self._speak_to_board(ip, text, voice=voice, volume=vol, post_state=post_state, gen=gen)
            except Exception as e:
                self.log(f"[TTS] 语音合成/播放失败: {str(e)[:120]}")
                self._send_packet_to(ip, PKT_AI_STATE, bytes([AI_ST_IDLE]))

    def reload_asr(self, model_size: str = ""):
        """切换模型后调用：清掉已加载的模型，后台重新加载新的。"""
        with self._asr_lock:
            self._asr_model = None
            self._asr_model_name = ""
            self._asr_cool_until = 0.0
        if not model_size:
            return

        def _load():
            try:
                t0 = time.time()
                self._ensure_asr(model_size)
                self.log(f"[ASR] 已切换到 {model_size} 模型（{time.time() - t0:.1f}s）")
            except Exception as e:
                self.log(f"[ASR] 切换模型失败: {str(e)[:140]}")

        threading.Thread(target=_load, daemon=True, name="asr_reload").start()

    def _preload_asr(self):
        """开机就在后台把语音模型读进内存。"""
        time.sleep(0.6)
        try:
            cfg = self.get_cfg()
            if not cfg.get("ai_enabled", True):
                return
            t0 = time.time()
            size = cfg.get("asr_model", "base")
            self._ensure_asr(size)
            self.log(f"[ASR] 预加载完成（{size}，{time.time() - t0:.1f}s），现在可以直接说话")
            self._refresh_status()
            if HAS_TTS and cfg.get("tts_provider", DEFAULT_TTS_PROVIDER) in ("kokoro_local", "lumo_official"):
                self.tts_mgr.prewarm_local_async()
        except Exception as e:
            self.log(f"[ASR] 预加载失败: {str(e)[:120]}")

    def stop(self):
        self.running = False
        with self._conns_lock:
            for c in self._conns.values():
                c.stop_flag = True
                c.close()
            self._conns.clear()

    def set_idle_hint(self, hint: str):
        self._idle_hint = hint or ""
        self._refresh_status()

    def set_targets(self, ip_to_name: dict, primary_ip: str = ""):
        """设置当前需要维持 TCP 19528 语音通道的机器人集合 {ip: name}（异步关旧连接，绝不卡主界面）。"""
        clean = {}
        for ip, name in (ip_to_name or {}).items():
            ip = (ip or "").strip()
            if ip and ip != "0.0.0.0":
                clean[ip] = (name or ip).strip()

        to_start = []
        to_close = []
        with self._conns_lock:
            for ip in list(self._conns.keys()):
                if ip not in clean:
                    c = self._conns.pop(ip)
                    c.stop_flag = True
                    to_close.append(c)
                    self.log(f"[AI语音] 已断开 {c.name} ({ip}) 语音通道")
            for ip, name in clean.items():
                if ip in self._conns:
                    self._conns[ip].name = name
                else:
                    c = _RobotVoiceConn(ip, name)
                    self._conns[ip] = c
                    to_start.append(c)
            if primary_ip and primary_ip in self._conns:
                self.device_ip = primary_ip
            elif self.device_ip not in self._conns:
                self.device_ip = next(iter(self._conns.keys()), "")

        if to_close:
            def _close_bg(items):
                for c in items:
                    c.close()
            threading.Thread(target=_close_bg, args=(to_close,), daemon=True).start()
        for c in to_start:
            self.log(f"[AI语音] 正在建立 {c.name} ({c.ip}:{VOICE_TCP_PORT}) 语音视觉通道...")
            threading.Thread(target=self._conn_tcp_loop, args=(c,), daemon=True, name=f"ai_tcp_{c.ip}").start()
        self._refresh_status()

    def set_device_ip(self, ip: str, name: str = ""):
        ip = (ip or "").strip()
        if not ip or ip == "0.0.0.0":
            self.set_targets({})
        else:
            self.set_targets({ip: name or ip}, primary_ip=ip)

    def clear_history(self):
        self._history.clear()
        self.on_chat("sys", "已清空上下文记忆")

    # ---------------- TCP 协议收发 ----------------
    def _send_packet_to(self, ip: str, pkt_type: int, payload: bytes = b"") -> bool:
        c = self._get_conn(ip)
        return c.send_packet(pkt_type, payload) if c else False

    def _recv_exact(self, c: _RobotVoiceConn, s: socket.socket, n: int):
        buf = bytearray()
        while len(buf) < n:
            if not self.running or c.stop_flag:
                return None
            try:
                chunk = s.recv(n - len(buf))
            except socket.timeout:
                continue
            except Exception:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def notify_wifi_lost(self, ip: str):
        """UDP 心跳超时(>5s)时立即关闭可能半开的 TCP 套接字，几秒内快速反馈断线。"""
        with self._conns_lock:
            c = self._conns.get(ip)
        if c and c.connected:
            self.log(f"[AI语音][{c.name}] Wi-Fi 心跳超时，语音通道已断开")
            c.close()
            self._refresh_status()

    def _ping_loop(self):
        while self.running:
            time.sleep(4.0)
            with self._conns_lock:
                conns = list(self._conns.values())
            for c in conns:
                if c.connected and not c.stop_flag:
                    if not c.send_packet(PKT_PING, b""):
                        c.close()
                        self._refresh_status()

    def _conn_tcp_loop(self, c: _RobotVoiceConn):
        while self.running and not c.stop_flag:
            cfg = self.get_cfg()
            if not cfg.get("ai_enabled", True):
                if c.connected:
                    c.close()
                    self._refresh_status()
                time.sleep(1.5)
                continue

            try:
                self._refresh_status()
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                # 优先绑定到与机器人同子网的真实物理/热点网卡，直接绕过 Clash/Meta TUN (198.18.x.x)！
                bind_ip = find_same_subnet_local_ip(c.ip)
                if bind_ip:
                    try:
                        s.bind((bind_ip, 0))
                    except Exception:
                        pass
                s.settimeout(4.0)
                s.connect((c.ip, VOICE_TCP_PORT))
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if c.stop_flag or not self.running:
                    s.close()
                    break

                local_ip = ""
                try:
                    local_ip = s.getsockname()[0]
                except Exception:
                    pass
                via_tun = _is_tun_ip(local_ip)

                # 主动发 PKT_PING 做真实握手校验，彻底识破 Clash/Meta TUN 虚拟网卡的“假连接”！
                s.sendall(struct.pack("<BI", PKT_PING, 0))
                s.settimeout(2.2 if via_tun else 0.9)
                got_real_pkt = False
                pending_frames = []
                try:
                    hdr0 = self._recv_exact(c, s, 5)
                    if hdr0:
                        t0, l0 = struct.unpack("<BI", hdr0)
                        p0 = b""
                        if l0 > 0 and l0 <= 2 * 1024 * 1024:
                            p0 = self._recv_exact(c, s, l0)
                        if p0 is not None:
                            got_real_pkt = True
                            if t0 == PKT_PONG:
                                c.has_pong = True
                            else:
                                pending_frames.append((t0, p0))
                except Exception:
                    pass

                if via_tun and not got_real_pkt:
                    s.close()
                    my_ips = ", ".join(ip for ip, *_ in list_real_ipv4_interfaces()) or "无局域网IP"
                    c.last_diag = f"电脑({my_ips})与机器人({c.ip})不在同一Wi-Fi，或被代理TUN({local_ip})拦截"
                    nowt = time.time()
                    if nowt - c.last_diag_t >= 12.0:
                        c.last_diag_t = nowt
                        self.log(f"[AI语音][{c.name}] ⚠ 检测到假连接({local_ip} 代理TUN)且无板端响应！请让电脑和机器人连同一个 Wi-Fi，或在代理软件中关闭 TUN/放行局域网。")
                    self._refresh_status()
                    time.sleep(3.5)
                    continue

                s.settimeout(1.5)
                c.sock = s
                c.connected = True
                c.last_rx_t = time.time()
                c.last_diag = ""
                self.log(f"[AI语音] 已直连 {c.name} 语音视觉通道 {c.ip}:{VOICE_TCP_PORT}" + (f" (本机 {local_ip})" if local_ip else "") + "!")
                self._refresh_status()
                try:
                    self.on_voice_ready(c.ip, True)
                except Exception:
                    pass

                mic_buf = bytearray()
                mic_start_t = 0.0
                while self.running and not c.stop_flag and c.connected:
                    if not self.get_cfg().get("ai_enabled", True):
                        break
                    if pending_frames:
                        pkt_type, payload = pending_frames.pop(0)
                    else:
                        hdr = self._recv_exact(c, s, 5)
                        if not hdr:
                            break
                        pkt_type, length = struct.unpack("<BI", hdr)
                        payload = b""
                        if length > 0:
                            if length > 2 * 1024 * 1024:
                                break
                            payload = self._recv_exact(c, s, length)
                            if payload is None:
                                break

                    c.last_rx_t = time.time()
                    if pkt_type == PKT_PONG:
                        c.has_pong = True
                        continue
                    elif pkt_type == PKT_MIC_PCM:
                        if len(mic_buf) == 0:
                            mic_start_t = time.time()
                            c._prewarmed_this_seg = False
                            if HAS_EARLY_ASR and not self.voiceprint.is_enrolling():
                                _msz = self.get_cfg().get('asr_model', 'base')
                                c._early_asr = EarlyTranscriber(
                                    transcribe_fn=lambda b, _m=_msz: self._transcribe_pcm_early(b, _m),
                                    sample_rate=16000,
                                    pause_ms=280,
                                )
                            else:
                                c._early_asr = None
                        if len(mic_buf) < 16000 * 2 * 12:
                            mic_buf.extend(payload)
                        c.mic_bytes += len(payload)
                        _ea = getattr(c, '_early_asr', None)
                        if _ea is not None:
                            _can_early = (self._asr_model is not None) and (not self.voiceprint.is_enrolling()) and (not self._busy)
                            try:
                                _ea.feed(payload, lambda: bytes(mic_buf), allow_start=_can_early)
                            except Exception:
                                pass
                        nowt = time.time()
                        c.in_speech = True
                        c.last_mic_rx_t = nowt
                        # ⚡ 仅在处于连续对话窗口内且语音满 0.65s 时才后台预热 OCR，避免环境杂音反复空转吃 CPU！
                        in_followup_now = time.time() < self._followup_until.get(c.ip, 0.0)
                        if (
                            not getattr(c, "_prewarmed_this_seg", False)
                            and in_followup_now
                            and len(mic_buf) >= int(16000 * 2 * 0.65)
                            and self.computer_ctrl is not None
                            and not self.voiceprint.is_enrolling()
                        ):
                            c._prewarmed_this_seg = True
                            try:
                                self.computer_ctrl.prewarm_screen_cache("speech_start")
                            except Exception:
                                pass
                        if self.voiceprint.is_enrolling() and mic_start_t >= self.voiceprint.enroll_accept_after() and (nowt - getattr(c, "_vp_ui_t", 0.0) >= 0.25):
                            c._vp_ui_t = nowt
                            self.voiceprint.notify_stage("recording", f"{len(mic_buf) / 32000.0:.1f}s")
                        if nowt - c.mic_log_t >= 1.5:
                            kbs = c.mic_bytes / 1024.0 / max(0.001, nowt - c.mic_log_t)
                            self.log(f"[语音][{c.name}] 上行音频 {kbs:.1f} KB/s，本段已累积 {len(mic_buf) / 32000.0:.1f}s")
                            c.mic_bytes = 0
                            c.mic_log_t = nowt
                    elif pkt_type == PKT_MIC_END:
                        c.in_speech = False
                        dur = len(mic_buf) / 32000.0
                        seg_start_t = mic_start_t or (time.time() - dur)
                        gaze_snap = None
                        if len(payload) >= 8 and payload[0] == 1:
                            from natural_attention import GazeSnapshot
                            gaze_snap = GazeSnapshot(
                                look_now=int(payload[1]),
                                look_recent_peak=int(payload[2]),
                                look_speech_peak=int(payload[3]),
                                face_cnt=int(payload[4]),
                                max_faces_speech=int(payload[5]),
                                face_area_pct=int(payload[6]),
                                valid=bool(payload[7] & 1),
                            )
                        if len(mic_buf) >= 16000 * 2 * 0.45:
                            pcm_copy = bytes(mic_buf)
                            _save_debug_wav(pcm_copy)
                            # 仅当用户注视机器人（>=40%）或处于连续追问窗口内时才预热 OCR，彻底屏蔽未看机器人的环境杂音！
                            g_look_ok = bool(gaze_snap and gaze_snap.valid and gaze_snap.best_look >= 40)
                            if (
                                self.computer_ctrl is not None
                                and not self.voiceprint.is_enrolling()
                                and (g_look_ok or time.time() < self._followup_until.get(c.ip, 0.0))
                            ):
                                try:
                                    self.computer_ctrl.prewarm_screen_cache("speech_end")
                                except Exception:
                                    pass
                            if self.voiceprint.is_enrolling() and seg_start_t >= self.voiceprint.enroll_accept_after():
                                self.voiceprint.notify_stage("analyzing", f"{dur:.1f}s")
                            _ea_obj = getattr(c, '_early_asr', None)
                            _ea_handle = _ea_obj.finish() if _ea_obj is not None else None
                            c._early_asr = None
                            if _ea_handle is not None:
                                with self._early_asr_lock:
                                    if len(self._early_asr_handles) > 12:
                                        self._early_asr_handles.clear()
                                    self._early_asr_handles[(c.ip, round(float(seg_start_t), 3))] = _ea_handle
                            try:
                                self._audio_q.put_nowait((c.ip, c.name, pcm_copy, gaze_snap, seg_start_t))
                                gtxt = f"，注视峰值 {gaze_snap.best_look}%" if (gaze_snap and gaze_snap.valid) else ""
                                self.log(f"[语音][{c.name}] 语音段结束（{dur:.1f}s{gtxt}），送去识别…")
                            except queue.Full:
                                self.log(f"[语音][{c.name}] 识别队列满，丢弃这一段")
                        else:
                            _ea_obj = getattr(c, '_early_asr', None)
                            if _ea_obj is not None:
                                _ea_obj.reset()
                                c._early_asr = None
                            if self.voiceprint.is_enrolling() and seg_start_t >= self.voiceprint.enroll_accept_after() and dur >= 0.12:
                                self.voiceprint.notify_rejected(f"这段太短了（{dur:.2f}s），请说一句完整的话")
                            self.log(f"[语音][{c.name}] 语音段过短（{dur:.2f}s < 0.45s），已丢弃")
                        mic_buf.clear()
                        mic_start_t = 0.0
                        c.mic_bytes = 0
                        c.mic_log_t = time.time()
                    elif pkt_type == PKT_SNAP_JPG:
                        c.snap_bytes = payload
                        c.snap_event.set()
            except Exception as e:
                if not c.stop_flag and self.running:
                    if c.connected:
                        self.log(f"[AI语音][{c.name}] 连接断开: {e}")
                    else:
                        self.log(f"[AI语音][{c.name}] 连不上语音通道 {c.ip}:{VOICE_TCP_PORT}：{e}")
            finally:
                c.close()
                self._refresh_status()
                if not c.stop_flag and self.running:
                    time.sleep(2.5)

    # ---------------- 抓拍与实时画面拉流 ----------------
    def request_hd_snapshot(self, timeout=6.0, target_ip: str = "") -> bytes:
        c = self._get_conn(target_ip)
        if not c or not c.connected:
            return b""
        with c.snap_lock:
            c.snap_bytes = b""
            c.snap_event.clear()
            if not c.send_packet(PKT_SNAP_REQ, b""):
                return b""
            if c.snap_event.wait(timeout=timeout) and len(c.snap_bytes) > 100:
                jpg = c.snap_bytes
                try:
                    with open(self.last_jpg_path, "wb") as f:
                        f.write(jpg)
                except Exception:
                    pass
                self.on_snapshot(jpg)
                return jpg
        return b""

    def is_live_frame_yielding(self, target_ip: str = "") -> str:
        """判断当前是否应让路给语音/TTS/抓拍，避免在说话或播报时向 ESP32-S3 Core0 并发发送 PKT_SNAP_REQ。"""
        c = self._get_conn(target_ip)
        if not c or not c.connected:
            return "disconnected"
        now = time.time()
        # 兜底清理超过 1.8s 未收到 PCM 的残留 in_speech 状态
        if c.in_speech and (now - c.last_mic_rx_t) > 1.8:
            c.in_speech = False
        if c.in_speech or (now - c.last_mic_rx_t) < 0.85:
            return "speaking"
        if c.is_sending_tts or now < c.tts_busy_until:
            return "tts"
        return ""

    def request_live_frame(self, timeout=2.0, target_ip: str = "") -> bytes:
        """供“摄像头实时画面”页低开销拉流使用：说话/TTS 时自动避让，非阻塞抢锁，绝不干扰语音通道。"""
        if self.is_live_frame_yielding(target_ip):
            return b""
        c = self._get_conn(target_ip)
        if not c or not c.connected:
            return b""
        if not c.snap_lock.acquire(blocking=False):
            return b""
        try:
            c.snap_bytes = b""
            c.snap_event.clear()
            if not c.send_packet(PKT_SNAP_REQ, b"", send_timeout=1.5):
                return b""
            if c.snap_event.wait(timeout=timeout) and len(c.snap_bytes) > 100:
                return bytes(c.snap_bytes)
            return b""
        finally:
            c.snap_lock.release()

    # ---------------- 本地 faster-whisper ASR ----------------
    def _asr_local_dir(self, model_size: str):
        """返回可用的本地模型目录；找不到则返回 None。

        查找顺序：
          1) 项目内 models/faster-whisper-<size>/ —— 随仓库分发，完全离线，最先使用
          2) HuggingFace 本地缓存（local_files_only，不联网校验）
        关键：即使模型已在本地，直接 WhisperModel("base") 仍会向 HF 发请求校验，
        在代理/热点环境下会被拦成 502 或 ConnectTimeout，导致每句话都识别失败。
        所以必须先定位到本地目录，再传给 WhisperModel 做完全离线加载。"""
        for cand in (f"faster-whisper-{model_size}", str(model_size)):
            p = os.path.join(MODELS_DIR, cand)
            if os.path.isfile(os.path.join(p, "model.bin")):
                return p
        try:
            from faster_whisper.utils import download_model
            return download_model(model_size, local_files_only=True)
        except Exception:
            return None

    def _asr_warmup(self, model):
        """真跑一次推理。faster-whisper 的 transcribe 是惰性生成器，
        只构造模型不会加载 cuBLAS/cuDNN，必须消费生成器才能暴露
        "Library cublas64_12.dll is not found" 这类问题。"""
        import numpy as np
        silence = np.zeros(16000, dtype=np.float32)  # 1 秒静音
        segs, _ = model.transcribe(silence, language="zh", beam_size=1, vad_filter=False)
        list(segs)

    def _ensure_asr(self, model_size: str):
        if not HAS_ASR:
            raise RuntimeError("未安装 faster-whisper，请执行 pip install faster-whisper")
        with self._asr_lock:
            if self._asr_model is not None and self._asr_model_name == model_size:
                return self._asr_model
            # 模型没下载成功时不要每句话都重试下载（会一直卡在联网超时上）
            if time.time() < self._asr_cool_until:
                raise RuntimeError(f"语音模型不可用，{self._asr_cool_until - time.time():.0f}s 后重试")

            local_dir = self._asr_local_dir(model_size)
            target = local_dir if local_dir else model_size
            if local_dir:
                self.log(f"[ASR] 命中本地模型缓存，离线加载（不联网）: {local_dir}")
                self.on_status(f"正在加载本地语音模型 ({model_size})...", "#2563eb")
            else:
                self.log(f"[ASR] 本地没有 ({model_size}) 模型，通过镜像 "
                         f"{os.environ.get('HF_ENDPOINT')} 下载，首次约 140MB...")
                self.on_status(f"正在下载语音识别模型 ({model_size})...", "#2563eb")

            # 优先尝试 RTX GPU CUDA 加速；用一次真实推理验证（缺 cuBLAS/cuDNN 会在这里暴露）
            try:
                m = WhisperModel(target, device="cuda", compute_type="float16")
                self._asr_warmup(m)
                self._asr_model = m
                self._asr_model_name = model_size
                self.log(f"[ASR] 本地模型 ({model_size}) 已在 NVIDIA CUDA 上就绪!")
                self.on_status(f"语音识别已就绪 (CUDA / {model_size})", "green")
                return m
            except Exception as e_cuda:
                self.log(f"[ASR] CUDA 不可用({str(e_cuda)[:80]})，切换 CPU int8 模式...")
                try:
                    # 多线程 CPU 推理：small 模型单句能从 ~2s 压到 ~1s
                    threads = max(4, (os.cpu_count() or 4) - 1)
                    m = WhisperModel(target, device="cpu", compute_type="int8", cpu_threads=threads)
                except Exception as e_cpu:
                    self._asr_cool_until = time.time() + 60
                    hint = str(e_cpu)[:160].replace("\n", " ")
                    self.log(f"[ASR] 模型加载失败: {hint}")
                    if any(k in hint for k in ("Hub", "ConnectTimeout", "10060", "locate", "snapshot", "502")):
                        self.log("[ASR] 提示：模型未下载成功且连不上模型站。"
                                 "程序已默认使用镜像 hf-mirror.com；若仍失败请检查网络/代理设置。")
                    self.on_status("语音识别模型未就绪（见日志）", "#dc2626")
                    raise
                self._asr_model = m
                self._asr_model_name = model_size
                self.log(f"[ASR] 本地模型 ({model_size}) 已在 CPU int8 上就绪!")
                self.on_status(f"语音识别已就绪 (CPU / {model_size})", "green")
                return m

    def _transcribe_pcm_early(self, pcm_bytes: bytes, model_size: str) -> Optional[str]:
        """非阻塞抢跑转录：仅当本地模型已就绪且推理锁空闲时运行，绝不阻塞主 ASR 队列。"""
        if self._asr_model is None:
            return None
        if not self._asr_infer_lock.acquire(blocking=False):
            return None
        try:
            return self._transcribe_pcm_unlocked(pcm_bytes, self._asr_model)
        except Exception:
            return None
        finally:
            self._asr_infer_lock.release()

    def _transcribe_pcm(self, pcm_bytes: bytes, model_size: str) -> str:
        model = self._ensure_asr(model_size)
        with self._asr_infer_lock:
            return self._transcribe_pcm_unlocked(pcm_bytes, model)

    def _transcribe_pcm_unlocked(self, pcm_bytes: bytes, model) -> str:
        # 直接把 16kHz/16bit/单声道 PCM 转成 float32 numpy 数组喂给模型。
        # 不走 pcm->wav->av 解码这条路：av 13.x 去掉了 metadata_errors 参数，
        # faster-whisper 仍在传它，会抛 "open() got an unexpected keyword argument 'metadata_errors'"。
        import numpy as np
        pcm = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        # 注意：这里【绝不传 initial_prompt】。之前传了
        # "你好小智，请帮我看看这个是什么东西。"，导致 whisper 在纯噪声段
        # 直接把这句话"补全"出来（经典幻觉），配上免唤醒模式就变成自言自语。
        # condition_on_previous_text=False：避免上一句的幻觉污染下一句。
        segments, info = model.transcribe(
            pcm,
            language="zh",
            beam_size=1,
            vad_filter=False,               # 设备端已 VAD 切句
            condition_on_previous_text=False,
            no_speech_threshold=0.6,        # 判定为"没说话"的段自动跳过
            log_prob_threshold=-1.0,
            compression_ratio_threshold=2.4,
            # 关闭温度回退：否则噪声段会在多个温度上反复重跑，一段 1.5s 噪声要 7~11 秒才返回，
            # 直接把识别队列堵死（日志里"识别队列满，丢弃这一段"就是这么来的）。
            temperature=0.0,
            without_timestamps=True,
            # 只给一个极短的简体引导（不加会让 whisper 输出繁体）；
            # 不能用长句，长句会被模型在噪声段整句"补全"出来造成幻觉。
            initial_prompt="以下是普通话。",
        )
        parts = []
        for seg in segments:
            if getattr(seg, "no_speech_prob", 0.0) > 0.6:
                continue                    # 非语音段，丢弃
            if getattr(seg, "avg_logprob", 0.0) < -1.0:
                continue                    # 置信度过低，丢弃
            parts.append(seg.text)
        text = "".join(parts).strip()
        return text

    # ---------------- 唤醒词 & 视觉意图判断 ----------------
    def _match_wake_word(self, text: str, wake_words_csv: str, free_talk: bool, ip: str = ""):
        norm = re.sub(r"[\s，。！？,.!?、]+", "", text)
        if not norm:
            return False, ""
        for h in ASR_HALLUCINATIONS:
            if h in norm:
                return False, ""

        # 免唤醒直聊 或 处于该机器人的 18 秒连续追问窗口内
        if free_talk or time.time() < self._followup_until.get(ip, 0.0):
            return True, text

        words = [w.strip() for w in re.split(r"[,，;；\s]+", wake_words_csv) if w.strip()]
        if not words:
            words = ["小智"]
        expanded = list(words)
        if any("小智" in w for w in words):
            expanded.extend(["小志", "小治", "小知", "小只", "小纸", "肖智"])

        for w in expanded:
            if w in norm:
                cleaned = re.sub(re.escape(w), "", text, count=1).lstrip("，,。！!？?、 ")
                return True, cleaned if cleaned else "你好"
        return False, ""

    def _needs_vision(self, text: str) -> bool:
        return any(k in text for k in VISION_KEYWORDS)

    # ---------------- 大模型调用 (OpenAI 兼容: Ollama / 云端通吃) ----------------
    def _call_llm(self, user_text: str, jpg_bytes: bytes, cfg: dict,
                  extra_system: str = "", save_history: bool = True) -> str:
        base_url = cfg.get("ai_base_url", "").strip().rstrip("/")
        model = cfg.get("ai_model", "").strip()
        api_key = cfg.get("ai_api_key", "").strip() or "ollama"

        if not base_url or not model:
            return "请先在电脑端 AI 设置页填写模型地址和模型名称。"

        week_cn = ("一", "二", "三", "四", "五", "六", "日")[time.localtime().tm_wday]
        now_str = time.strftime(f"%Y年%m月%d日 %H:%M 星期{week_cn}")
        sys_prompt = (
            f"你是运行在桌面智能小机器人 Lumo（中文昵称“咯莫”，也兼容旧称“小智”）上的语音伴侣助手（当前真实时间：{now_str}）。"
            "请用自然、亲切、极简的口语回复，**严格不超过35个字**（板子是半双工，说太久用户没法插话），"
            "不要使用任何 Markdown 符号、编号列表或星号。"
            "如果附带了摄像头照片，直接用一句话说出你看到的主要物体并回答用户问题，不要罗列细节。"
            "如果用户的话听不清或无意义，就轻松地问一句“没听清，你再说一遍？”，"
            "【诚实铁律】你本身不能直接操作电脑；如果系统工具没有替你执行，绝不允许撒谎说“好的我已经帮你打开/移动/关闭了”，应诚实告知还没做到或提醒在控制中心开启控电脑开关。"
            "绝对不要道歉，不要说“我之前的回答有误”这类话，也不要把语音识别的错字当成用户真的说了那个词。"
        )
        if self.memory_store is not None:
            try:
                mem_ctx = self.memory_store.build_prompt_context(user_text, top_k=3)
                if mem_ctx:
                    sys_prompt = sys_prompt + "\n\n" + mem_ctx
            except Exception:
                pass
        if self._recent_proactive_ctx and (time.time() - self._recent_proactive_ts) <= 300.0:
            sys_prompt = (
                sys_prompt
                + "\n\n【你刚才主动轻声提示用户的隐藏详情（为保护隐私防止旁人听到，刚才没直接念细节；"
                "如果用户现在追问“几点/哪个群/谁发的/什么事/具体内容/帮我确认”，请直接用下面事实自然简短地回答；如果用户在聊别的话题请忽略）】\n"
                + self._recent_proactive_ctx
            )
        if extra_system:
            sys_prompt = sys_prompt + "\n\n" + extra_system
        messages = [{"role": "system", "content": sys_prompt}]
        # 超过 2 分钟没对话自动清空旧上下文，避免几分钟前的“拍照”上下文误导现在的“现在几点”
        if self._history and (time.time() - self._last_chat_t) > 120.0:
            self._history.clear()
        messages.extend(self._history[-6:])

        if jpg_bytes:
            b64 = base64.b64encode(jpg_bytes).decode("ascii")
            user_content = [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ]
        else:
            user_content = user_text

        messages.append({"role": "user", "content": user_content})

        url = f"{base_url}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        body = {
            "model": model,
            "messages": messages,
            "max_tokens": 145 if ("多句统一回复" in extra_system) else 95,
            "temperature": 0.45 if extra_system else 0.6,
        }
        # DeepSeek V4 / deepseek-flash 默认开启深度思考模式，语音对话场景需关闭以实现低延迟秒答
        if "deepseek" in base_url.lower() or model.lower().startswith("deepseek"):
            body["thinking"] = {"type": "disabled"}

        last_err = None
        resp = None
        for attempt in range(2):
            try:
                hdrs = dict(headers)
                if attempt > 0:
                    hdrs["Connection"] = "close"
                resp = requests.post(url, headers=hdrs, json=body, timeout=25)
                last_err = None
                break
            except (requests.exceptions.SSLError, requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                last_err = e
                if attempt == 0:
                    self.log(f"[AI] 网络/SSL 波动，正在自动重试一次… ({str(e)[:80]})")
                    time.sleep(0.6)
        if last_err is not None or resp is None:
            raise last_err or RuntimeError("API 请求无响应")
        if resp.status_code != 200:
            err_msg = resp.text[:180].replace("\n", " ")
            raise RuntimeError(f"API HTTP {resp.status_code}: {err_msg}")
        data = resp.json()
        reply = data["choices"][0]["message"]["content"].strip()

        if save_history:
            # 保存纯文本对话历史（不存 base64 防止 token 膨胀）
            self._last_chat_t = time.time()
            self._history.append({"role": "user", "content": user_text})
            self._history.append({"role": "assistant", "content": reply})
            if len(self._history) > 12:
                self._history = self._history[-12:]
        return reply

    # ---------------- 多供应商统一 TTS -> 下发小板扬声器 ----------------
    def _speak_to_board(self, ip: str, text: str, voice: str, volume: float = 0.85,
                        post_state: int = AI_ST_IDLE, gen: int = 0):
        if not HAS_TTS:
            self.log("[TTS] 语音合成模块未就绪，跳过语音播报")
            return
        c = self._get_conn(ip)
        if not c:
            return
        # 长程任务结束后若通道刚断或长时间未收到回包，先验活/等待重连（最多 4.5s），绝不把“好啦！”扔进死掉的半开 socket！
        if not c.connected:
            dl_re = time.time() + 4.5
            while time.time() < dl_re and not c.stop_flag and self.running:
                if c.connected:
                    break
                time.sleep(0.15)
        elif (time.time() - getattr(c, "last_rx_t", 0.0)) > 9.0:
            rx_before = getattr(c, "last_rx_t", 0.0)
            ok_ping = c.send_packet(PKT_PING, b"", send_timeout=2.0)
            if ok_ping:
                dl_p = time.time() + 1.0
                while time.time() < dl_p and c.connected:
                    if getattr(c, "last_rx_t", 0.0) > rx_before:
                        break
                    time.sleep(0.05)
            if (not ok_ping) or (getattr(c, "last_rx_t", 0.0) <= rx_before):
                self.log(f"[TTS][{c.name}] 检测到长任务后通道半开，自动刷新重连后再播报…")
                c.close()
                dl_re = time.time() + 5.0
                while time.time() < dl_re and not c.stop_flag and self.running:
                    if c.connected:
                        break
                    time.sleep(0.15)
        if not c.connected:
            return
        spoken = clean_for_tts(text)
        if not spoken:
            return

        cfg = self.get_cfg()
        pid = cfg.get("tts_provider", DEFAULT_TTS_PROVIDER)
        vol = max(0.1, min(1.5, float(volume)))
        cache_key = (pid, voice, round(vol, 2), spoken)
        cached = self._tts_cache.get(cache_key)
        if cached:
            pcm, audio_dur, used_lbl = cached
            self.log(f"[TTS][{c.name}] 命中预合成缓存({used_lbl}) {len(pcm) / 1024:.1f}KB (0.0s)")
        else:
            pcm, synth_dt, audio_dur, used_lbl = self.tts_mgr.synthesize_pcm16(
                spoken, cfg, voice_override=voice, volume_override=vol
            )
            if not pcm:
                self.log("[TTS] 语音合成返回空音频，未下发")
                return
            rtf = synth_dt / max(0.05, audio_dur)
            self.log(f"[TTS][{c.name}] {used_lbl} 合成完成 {audio_dur:.1f}s / 耗时 {synth_dt:.2f}s (RTF={rtf:.2f})")
            if len(spoken) <= 18 and len(self._tts_cache) < 24:
                self._tts_cache[cache_key] = (pcm, audio_dur, used_lbl)

        # 云端合成期间用户如果已经说了更新的话，或刚切入声纹录入向导作废了旧轮次，直接丢弃旧音频！
        if gen and gen < self._turn_gen:
            self.log(f"[TTS][{c.name}] 合成期间已有更新对话或已进入声纹录入（gen={gen} < {self._turn_gen}），跳过过时播报")
            return

        audio_dur = len(pcm) / 32000.0
        c.is_sending_tts = True
        c.tts_busy_until = time.time() + audio_dur + 0.5
        try:
            c.send_packet(PKT_AI_STATE, bytes([AI_ST_SPEAKING]), send_timeout=4.0)
            chunk_size = 4096  # 128ms @ 16kHz 16-bit mono，全速灌入板端 384KB(12秒) PSRAM 播放缓冲，彻底杜绝 Wi-Fi 抖动跳音/电音！
            sent_bytes = 0
            broken = False
            t_start = time.time()
            for offset in range(0, len(pcm), chunk_size):
                if not c.connected or c.stop_flag:
                    broken = True
                    break
                block = pcm[offset:offset + chunk_size]
                if not c.send_packet(PKT_SPK_PCM, block, send_timeout=6.0):
                    broken = True
                    break
                sent_bytes += len(block)
                # 板端有 12 秒 PSRAM 抗抖动缓冲：10 秒以内的常规回复 0 限速瞬间传完，仅超长播报(>8s)轻度节流防满环
                ahead = sent_bytes / 32000.0 - (time.time() - t_start)
                if ahead > 8.0:
                    time.sleep(ahead - 8.0)
            tx_dt = time.time() - t_start
            self.log(f"[TTS][{c.name}] 已无损灌入 {sent_bytes / 32000:.1f}s 语音到板端 PSRAM 缓冲 (耗时 {tx_dt:.2f}s)")
            if broken:
                self.log(f"[TTS][{c.name}] 下发中断，主动断开重连以复位播放状态")
                c.close()
                return
            c.send_packet(PKT_SPK_END, b"", send_timeout=4.0)
            c.send_packet(PKT_AI_STATE, bytes([post_state]), send_timeout=3.0)
        finally:
            c.is_sending_tts = False
        # 等待板端从 PSRAM 播完实际时长再释放 TTS 队列（声纹向导期严格等完；日常对话若有更新轮次则提前释放）
        rem_play = audio_dur + 0.25 - (time.time() - t_start)
        if rem_play > 0:
            end_wait = time.time() + rem_play
            while time.time() < end_wait and c.connected and not c.stop_flag:
                if gen and gen < self._turn_gen and not self.voiceprint.is_enrolling():
                    break
                time.sleep(min(0.08, end_wait - time.time()))
        if self.voiceprint.is_enrolling():
            self.voiceprint.bump_enroll_gate(0.15)
            self.voiceprint.notify_stage("ready", "")

    def _schedule_curious_timeout(self, ip: str, wait_sec: float = 13.5):
        def _clear():
            time.sleep(wait_sec)
            if not self.attention.in_clarify(ip):
                self._send_packet_to(ip, PKT_AI_STATE, bytes([AI_ST_IDLE]))
        threading.Thread(target=_clear, daemon=True).start()

    def _enqueue_tts(self, ip: str, text: str, cfg: dict, post_state: int = AI_ST_IDLE):
        c = self._get_conn(ip)
        if not c:
            return
        self._turn_gen += 1
        gen = self._turn_gen
        # 清空尚未开始播报的旧回复，确保永远只说最新这一句（不再慢两拍！）
        dropped = 0
        while True:
            try:
                self._tts_q.get_nowait()
                dropped += 1
            except queue.Empty:
                break
        if dropped:
            self.log(f"[TTS] 已覆盖丢弃 {dropped} 条积压旧回复")
        try:
            self._tts_q.put_nowait((
                ip,
                text,
                cfg.get("tts_voice", TTS_VOICES[0][0]),
                float(cfg.get("tts_volume", 0.85)),
                post_state,
                gen,
            ))
        except queue.Full:
            self._send_packet_to(ip, PKT_AI_STATE, bytes([AI_ST_IDLE]))

    def _is_conn_speaking(self, ip: str) -> bool:
        c = self._get_conn(ip)
        return bool(c and c.connected and c.in_speech and (time.time() - c.last_mic_rx_t) < 1.5)

    @staticmethod
    def _unpack_audio_item(item):
        if len(item) == 5:
            return item[0], item[1], item[2], item[3], item[4]
        if len(item) == 4:
            return item[0], item[1], item[2], item[3], time.time()
        return item[0], item[1], item[2], None, time.time()

    @staticmethod
    def _merge_gaze(g1, g2):
        if g1 is None or not getattr(g1, "valid", False):
            return g2
        if g2 is None or not getattr(g2, "valid", False):
            return g1
        return g2 if g2.best_look >= g1.best_look else g1

    def _coalesce_utterance(self, first_text: str, ip: str, name: str,
                            first_pcm: bytes, first_gaze, cfg: dict,
                            vp_strict: bool = False, vp_thr: float = 0.48):
        """话痨多句聚合（Turn-End Debounce）：
        用户连续说多句话时，不急着抢话、也不丢弃前几句；等用户自然停顿后，
        将所有有效分句按顺序拼接为一轮完整发言，统一总结回复！
        若开启了主人声纹识别，会对每一段续听实时做 ~15ms 声纹校验，彻底剔除旁边手机视频/旁人插话，
        绝不让背景视频无限拖住停顿计时导致不回复！
        """
        texts = [first_text.strip()]
        pcm_chunks = [first_pcm]
        best_gaze = first_gaze
        asr_model = cfg.get("asr_model", "base")
        check_vp = bool(vp_strict and self.voiceprint.is_enrolled())

        # 快捷控电脑单句指令（如“打开微信”“打开第一个Word文档”“回到WPS首页”）且未以未说完连词结尾 -> 仅等 0.35s 快速响应！
        # 正常聊天/倾诉 -> 等待 1.35s 停顿窗，期间只要用户继续开口就自动延长合并！
        is_quick_cmd = False
        try:
            from computer_use import parse_natural_computer_command, looks_like_computer_intent
            ft_clean = first_text.strip(" ，,。！!？?")
            ends_unfinished = ft_clean.endswith(("然后", "并且", "再", "和", "跟", "把", "将", "再把", "还有"))
            if (
                len(ft_clean) <= 18
                and not ends_unfinished
                and (parse_natural_computer_command(ft_clean) is not None or looks_like_computer_intent(ft_clean))
            ):
                is_quick_cmd = True
        except Exception:
            pass

        quiet_window = 0.35 if is_quick_cmd else 1.35
        max_segs = 6
        turn_deadline = time.time() + 16.0
        last_activity = time.time()
        last_owner_activity = time.time()
        saw_non_owner_bg = False

        while self.running and len(texts) < max_segs and time.time() < turn_deadline:
            if self.voiceprint.is_enrolling():
                return "", b"", best_gaze, 0

            # 1) 优先消费队列里已经到达的同设备后续语音段
            try:
                nxt = self._audio_q.get_nowait()
            except queue.Empty:
                nxt = None

            if nxt is not None:
                n_ip, n_name, n_pcm, n_gaze, _n_st = self._unpack_audio_item(nxt)
                if n_ip != ip:
                    # 不同机器人放回队列末尾
                    try:
                        self._audio_q.put_nowait(nxt)
                    except queue.Full:
                        pass
                else:
                    # 开启主人声纹时：先跑 ~15ms CAM++ 校验！非主人视频/旁人声音直接踢掉，绝不合并、绝不重置倒计时！
                    if check_vp:
                        vp_sub = self.voiceprint.verify(n_pcm, threshold=vp_thr)
                        if vp_sub.enrolled and (vp_sub.verdict == "OTHER" or vp_sub.score < vp_thr):
                            saw_non_owner_bg = True
                            self.log(f"[声纹续听过滤][{n_name}] 忽略旁人/视频插话 (相似度 {vp_sub.score:.2f} < {vp_thr:.2f})")
                            continue

                    best_gaze = self._merge_gaze(best_gaze, n_gaze)
                    t0 = time.time()
                    t_sub = self._transcribe_pcm(n_pcm, asr_model)
                    dt_sub = time.time() - t0
                    norm_sub = re.sub(r"[\s，。！？,.!?、]+", "", t_sub or "")
                    if norm_sub and not any(h in norm_sub for h in ASR_HALLUCINATIONS):
                        self.log(f"[ASR][{n_name}] ({dt_sub:.1f}s) 续听合并: {t_sub}")
                        texts.append(t_sub.strip())
                        if sum(len(x) for x in pcm_chunks) < 16000 * 2 * 10:
                            pcm_chunks.append(n_pcm)
                        quiet_window = 1.35  # 确认主人在连说，切回完整停顿窗
                        last_activity = time.time()
                        last_owner_activity = last_activity
                        saw_non_owner_bg = False
                    else:
                        self.log(f"[ASR][{n_name}] ({dt_sub:.1f}s) 忽略续听杂音/幻觉")
                    continue

            # 2) 板端麦克风此刻正在持续收音：
            #    若旁边有手机视频一直在响，绝不能让它无限把 last_activity 续命导致主人说完还不回复！
            if self._is_conn_speaking(ip):
                max_hold = 1.2 if saw_non_owner_bg else (3.5 if check_vp else 8.0)
                if (time.time() - last_owner_activity) < max_hold:
                    last_activity = time.time()
                    time.sleep(0.06)
                    continue

            # 3) 安静时长达到停顿窗口（或背景非主人噪声持续超限）-> 立刻结束收集并回复主人！
            if (time.time() - last_activity) >= quiet_window:
                break
            time.sleep(0.06)

        if len(texts) == 1:
            return texts[0], pcm_chunks[0], best_gaze, 1

        cleaned = [t.rstrip("。！？!?.,，、 ") for t in texts if t.strip()]
        merged_text = "，".join(cleaned) + "。"
        merged_pcm = b"".join(pcm_chunks)
        self.log(f"[多句聚合][{name}] 已自动合并你连续说的 {len(cleaned)} 句话，准备统一总结回复: {merged_text}")
        return merged_text, merged_pcm, best_gaze, len(cleaned)

    # ---------------- 语音与手动提问统一处理流水线 ----------------
    def _worker_loop(self):
        from natural_attention import parse_multimodal_llm_output
        while self.running:
            try:
                item = self._audio_q.get(timeout=0.5)
            except queue.Empty:
                continue

            ip, name, pcm_bytes, gaze_snap, seg_start_t = self._unpack_audio_item(item)

            cfg = self.get_cfg()
            if not cfg.get("ai_enabled", True) and not self.voiceprint.is_enrolling():
                continue

            try:
                self._busy = True
                # ---- 主人声纹录入模式：丢弃向导打开前旧音频，但若用户略早开口则智能裁掉前半段保留后半段有效人声 ----
                if self.voiceprint.is_enrolling():
                    accept_after = self.voiceprint.enroll_accept_after()
                    if seg_start_t < accept_after:
                        seg_dur = len(pcm_bytes) / 32000.0
                        seg_end_t = seg_start_t + seg_dur
                        after_sec = seg_end_t - accept_after
                        if after_sec >= 0.9:
                            # 裁掉 accept_after 之前的回声/旧缓冲，保留用户真正说的话！
                            trim_bytes = int((accept_after - seg_start_t) * 32000) & ~1
                            pcm_bytes = pcm_bytes[trim_bytes:]
                        else:
                            self.log(f"[声纹][{name}] 忽略向导打开前/播报期残留的旧语音段，等待你重新开口…")
                            continue
                    t0 = time.time()
                    text = self._transcribe_pcm(pcm_bytes, cfg.get("asr_model", "base"))
                    clean_t = re.sub(r"[\s，。！？,.!?、]+", "", text or "")
                    if len(clean_t) < 2 or any(h in clean_t for h in ASR_HALLUCINATIONS):
                        self.log(f"[声纹][{name}] 忽略背景杂音/幻觉(“{text}”)，请对着机器人清晰说一句话")
                        self.voiceprint.notify_rejected("没听清有效说话，请靠近机器人清晰说一句完整的话")
                        continue
                    info = self.voiceprint.feed_enrollment_audio(pcm_bytes, transcript=text)
                    if info.get("accepted"):
                        if info.get("done"):
                            self.on_chat("sys", f"主人声纹录入完成（共 {info['total']} 条样本，引擎: {self.voiceprint.engine_label()}）")
                            self._enqueue_tts(ip, "太棒了，主人声纹录入完成！", cfg)
                        else:
                            col_n = info["collected"]
                            tgt_n = info["target"]
                            rem = tgt_n - col_n
                            # 缓存短提示约 1.2s，播报结束时 _speak_to_board 会立刻重置 gate 并点亮绿色“可以说话了”
                            self.voiceprint.bump_enroll_gate(1.8)
                            self.on_chat("sys", f"已录入主人声纹 {col_n}/{tgt_n}（听到“{text}”），请再说 {rem} 句")
                            if rem == 1:
                                self._enqueue_tts(ip, "很好，最后一句。", cfg)
                            else:
                                self._enqueue_tts(ip, "很好，请说下一句。", cfg)
                    else:
                        self.log(f"[声纹] 样本未采纳: {info.get('reason')}")
                    continue

                # 声纹前置门控 (~15ms)：若已开启“仅认主人声纹”且已录入，先校验首句是不是主人！
                # 旁人说话 / 旁边手机放视频直接秒丢，绝不浪费 Whisper 识别，更绝不进入多句续听卡住主人对话！
                vp_enabled = bool(cfg.get("vp_strict_owner", False))
                vp_thr = float(cfg.get("vp_threshold", 0.48))
                vp_pre = None
                if vp_enabled and self.voiceprint.is_enrolled():
                    vp_pre = self.voiceprint.verify(pcm_bytes, threshold=vp_thr)
                    if vp_pre.enrolled and (vp_pre.verdict == "OTHER" or vp_pre.score < vp_thr):
                        self.log(f"[声纹预拦截][{name}] 忽略旁人/视频声音 (相似度 {vp_pre.score:.2f} < {vp_thr:.2f}，跳过识别与续听)")
                        continue

                t0 = time.time()
                _ea_h = None
                with self._early_asr_lock:
                    _ea_h = self._early_asr_handles.pop((ip, round(float(seg_start_t), 3)), None)
                _hit_early = False
                text = ""
                if _ea_h is not None:
                    _et, _ew_ms = _ea_h.take(timeout_s=1.8)
                    if _et:
                        text = _et
                        _hit_early = True
                if not text:
                    text = self._transcribe_pcm(pcm_bytes, cfg.get("asr_model", "base"))
                dt = time.time() - t0

                if not text:
                    self.log(f"[ASR][{name}] ({dt:.1f}s) 没识别出文字（说话太轻/噪音/模型未就绪），已忽略")
                    continue
                _ea_tag = "⚡抢跑命中 " if _hit_early else ""
                self.log(f"[ASR][{name}] {_ea_tag}({dt:.1f}s) 听到: {text}")

                # 幻觉前置过滤
                norm = re.sub(r"[\s，。！？,.!?、]+", "", text)
                if not norm or any(h in norm for h in ASR_HALLUCINATIONS):
                    self.log(f"[ASR][{name}] 忽略疑似 Whisper 幻觉: {text}")
                    continue

                # 话痨多句聚合：等主人说完并自然停顿；续听期同步用主人声纹过滤旁人/视频插话
                text, pcm_bytes, gaze_snap, seg_cnt = self._coalesce_utterance(
                    text, ip, name, pcm_bytes, gaze_snap, cfg,
                    vp_strict=vp_enabled, vp_thr=vp_thr,
                )
                if not text or self.voiceprint.is_enrolling():
                    continue
                multi_hint = (
                    f"【多句统一回复提示】主人刚刚一口气连续说了 {seg_cnt} 句话，请你完整理解所有要点，"
                    "用自然亲切的一段话（不超过60字）做一次整体回应与总结，不要遗漏重点。"
                    if seg_cnt >= 2 else ""
                )

                dialog_mode = str(cfg.get("dialog_mode") or ("free_talk" if cfg.get("free_talk") else "wake_word"))
                strict_owner = vp_enabled
                allow_clarify = bool(cfg.get("allow_clarify", True))
                gaze_boost = bool(cfg.get("gaze_boost", True))

                # 声纹结果复用（首句单段已验过直接复用；多段合并仅含主人有效段，重验取更高分防静音稀释）
                if vp_enabled:
                    if vp_pre is not None and seg_cnt == 1:
                        vp_res = vp_pre
                    else:
                        vp_res = self.voiceprint.verify(pcm_bytes, threshold=vp_thr)
                        if vp_pre is not None and vp_pre.score > vp_res.score:
                            vp_res = vp_pre
                else:
                    from voiceprint import VoiceprintResult
                    vp_res = VoiceprintResult(
                        enrolled=False, verdict="DISABLED", score=0.0, threshold=vp_thr, engine="disabled"
                    )
                g_eff = gaze_snap if (gaze_snap and gaze_snap.valid) else self.attention.get_recent_gaze(ip)

                # 唤醒词检测（不含 free_talk/followup，便于三种模式共享）
                wake_hit, wake_query = self._match_wake_word(
                    text, cfg.get("wake_words", "小智,你好小智,机器人"), False, ip="__no_followup__"
                )

                att_payload = {
                    "ip": ip,
                    "name": name,
                    "text": text,
                    "vp_enrolled": vp_res.enrolled,
                    "vp_engine": vp_res.engine,
                    "vp_score": vp_res.score,
                    "vp_verdict": vp_res.verdict,
                    "vp_ms": vp_res.latency_ms,
                    "look_now": g_eff.look_now if g_eff.valid else -1,
                    "look_peak": g_eff.best_look if g_eff.valid else -1,
                    "mode": dialog_mode,
                    "decision": "",
                    "reason": "",
                }

                # ---- 模式 1：自然感知免唤醒（声纹 + 眼神 + 语境 + 拟人反问）----
                if dialog_mode == "natural":
                    dec = self.attention.evaluate(
                        ip=ip,
                        text=text,
                        vp=vp_res,
                        gaze=g_eff,
                        wake_hit=wake_hit,
                        wake_cleaned_query=wake_query,
                        strict_owner=strict_owner,
                        allow_clarify=allow_clarify,
                        gaze_boost=gaze_boost,
                    )
                    att_payload["decision"] = dec.action
                    att_payload["reason"] = dec.reason
                    self.on_attention(att_payload)

                    # 后台控电脑运行中，哪怕用户正盯着电脑屏幕没看机器人(注视=0%)，口头喊“停下/别写了”也必须毫秒级立刻急停！
                    if self._is_pc_task_running() and self._is_verbal_stop_command(text):
                        self.computer_ctrl.request_stop("用户口头叫停")
                        prefix = f"[{name}] " if (name and len(self._conns) > 1) else ""
                        self.log(f"[Lumo大脑]{prefix}[口头急停] 听到「{text}」，已立即停止后台控电脑任务")
                        self.on_chat("user", f"{prefix}{text}")
                        stop_reply = "好嘞，已经帮你停下来啦！"
                        self.on_chat("ai", f"{prefix}{stop_reply}")
                        self._enqueue_tts(ip, stop_reply, cfg, post_state=AI_ST_IDLE)
                        self.attention.mark_replied(ip)
                        self._followup_until[ip] = time.time() + 18.0
                        continue

                    if dec.action == "IGNORE":
                        self.log(f"[自然感知][{name}] 静默忽略: {dec.reason}")
                        continue
                    if dec.action == "DISMISS":
                        self.log(f"[自然感知][{name}] {dec.reason}")
                        self._send_packet_to(ip, PKT_AI_STATE, bytes([AI_ST_IDLE]))
                        if dec.dismiss_reply:
                            self.on_chat("ai", dec.dismiss_reply)
                            self._enqueue_tts(ip, dec.dismiss_reply, cfg, post_state=AI_ST_IDLE)
                        continue
                    if dec.action == "RESPOND":
                        self.log(f"[自然感知][{name}] 直接响应: {dec.reason}")
                        need_cam = self._needs_vision(dec.query)
                        self._process_query(dec.query, with_photo=need_cam, speak=True, target_ip=ip, target_name=name, extra_hint=multi_hint)
                        self.attention.mark_replied(ip)
                        continue
                    if dec.action == "JUDGE_AND_REPLY":
                        # 极速直通：若主人正在看机器人（注视>=45%）且命中了控电脑快轨或明确控电脑意图（且当前无后台任务占线），
                        # 直接跳过 3~4 秒云端语境裁判，避免“裁判一次 + Agent规划一次”双重云端延迟！
                        if (
                            self.computer_ctrl is not None
                            and self.computer_ctrl.enabled
                            and not self._is_pc_task_running()
                            and g_eff.valid
                            and g_eff.best_look >= 45
                        ):
                            try:
                                from computer_use import parse_multi_computer_commands, looks_like_computer_intent
                                _f_steps, _f_all = parse_multi_computer_commands(text)
                                if (_f_steps and _f_all) or looks_like_computer_intent(text):
                                    self.log(f"[自然感知][{name}] 注视({g_eff.best_look}%)+命中控电脑指令，跳过云端裁判直通执行！")
                                    self._process_query(text, with_photo=False, speak=True, target_ip=ip, target_name=name, extra_hint=multi_hint)
                                    self.attention.mark_replied(ip)
                                    self._followup_until[ip] = time.time() + 18.0
                                    continue
                            except Exception:
                                pass

                        # 单次融合 LLM 裁判 + 回复（不提前闪紫灯 THINKING，判 IGNORE 时屏幕保持安静！）
                        self.log(f"[自然感知][{name}] {dec.reason}")
                        t_llm = time.time()
                        judge_sys = dec.prompt_context + ("\n\n" + multi_hint if multi_hint else "")
                        if self._is_pc_task_running() and self.computer_ctrl is not None:
                            _live_sum = self.computer_ctrl.get_live_task_summary()
                            if _live_sum:
                                judge_sys += (
                                    f"\n\n【当前后台实时电脑任务】{_live_sum}\n"
                                    "重要：你正在后台帮主人干活；若主人随口问“写完啦？/好了没？/写到哪了？/在干嘛？”，"
                                    "大概率是在问你，请判 REPLY 并直接结合上述实时进度自然口语回复！"
                                )
                        raw_out = self._call_llm(
                            text, b"", cfg,
                            extra_system=judge_sys,
                            save_history=False,
                        )
                        if self.voiceprint.is_enrolling():
                            continue
                        verdict, body = parse_multimodal_llm_output(raw_out)
                        dt_llm = time.time() - t_llm
                        att_payload["decision"] = verdict
                        att_payload["reason"] = f"语境裁判({dt_llm:.1f}s) -> {verdict}"
                        self.on_attention(att_payload)

                        if verdict == "IGNORE":
                            self.log(f"[自然感知][{name}] 语境判定忽略 ({dt_llm:.1f}s): “{text}”")
                            continue
                        if verdict == "ASK":
                            ask_line = body or "嗯？是在问我吗？"
                            self.attention.mark_clarifying(ip, text, window_sec=13.0)
                            self.log(f"[自然感知][{name}] 拿不准，反问确认 ({dt_llm:.1f}s): {ask_line}")
                            self.on_chat("sys", f"[{name}] 听到“{text}”但不太确定，正在反问确认…")
                            self.on_chat("ai", ask_line)
                            self._enqueue_tts(ip, ask_line, cfg, post_state=AI_ST_CURIOUS)
                            self._schedule_curious_timeout(ip, 13.5)
                            continue

                        # verdict == "REPLY"
                        handled_v2, ok_v2, reply_v2, screen_sys_v2, _ = self._try_handle_v2_brain_skill(
                            text, cfg, target_ip=ip, target_name=name, speak=True
                        )
                        if handled_v2:
                            prefix = f"[{name}] " if (name and len(self._conns) > 1) else ""
                            self.log(f"[Lumo大脑]{prefix}自然感知直接执行(ok={ok_v2}): {reply_v2}")
                            self.on_chat("user", f"{prefix}{text}")
                            self.on_chat("ai", f"{prefix}{reply_v2}")
                            # 纯动作执行成功简报 0.0s“好啦！”；若为异步启动/口头停下/信息问答/提醒记忆，则完整读出自然口语！
                            _info_ask = any(k in text for k in ("告诉我", "有什么", "哪些", "多少", "总结", "汇总", "念一下", "读一下"))
                            _keep_full = self._is_pc_task_running() or any(k in reply_v2 for k in ("提醒", "记忆", "好嘞", "收到", "停下来", "后台"))
                            spoken_v2 = (
                                "好啦！"
                                if (ok_v2 and not _info_ask and not _keep_full and len(reply_v2) > 8)
                                else (reply_v2[:95] + "…" if (not ok_v2 and len(reply_v2) > 95) else reply_v2)
                            )
                            self._enqueue_tts(ip, spoken_v2, cfg, post_state=AI_ST_IDLE)
                        elif self._needs_vision(text) or screen_sys_v2:
                            # 需要拍照识物或授权读屏：走标准流程
                            self._process_query(text, with_photo=self._needs_vision(text), speak=True, target_ip=ip, target_name=name, extra_hint=multi_hint)
                        else:
                            reply = body or raw_out
                            self._history.append({"role": "user", "content": text})
                            self._history.append({"role": "assistant", "content": reply})
                            if len(self._history) > 12:
                                self._history = self._history[-12:]
                            prefix = f"[{name}] " if (name and len(self._conns) > 1) else ""
                            self.log(f"[AI]{prefix}({dt_llm:.1f}s) 自然回复: {reply}")
                            self.on_chat("user", f"{prefix}{text}")
                            self.on_chat("ai", f"{prefix}{reply}")
                            self._enqueue_tts(ip, reply, cfg, post_state=AI_ST_IDLE)
                        self.attention.mark_replied(ip)
                        self._followup_until[ip] = time.time() + 18.0
                        continue

                # ---- 模式 2 & 3：传统唤醒词模式 / 全免唤醒直聊 ----
                if strict_owner and vp_res.enrolled and vp_res.verdict == "OTHER":
                    att_payload["decision"] = "IGNORE"
                    att_payload["reason"] = f"严格主人声纹拦截 ({vp_res.score:.2f})"
                    self.on_attention(att_payload)
                    self.log(f"[声纹][{name}] 严格主人锁拦截非主人语音 ({vp_res.score:.2f}): {text}")
                    continue

                triggered, query = self._match_wake_word(
                    text,
                    cfg.get("wake_words", "小智,你好小智,机器人"),
                    dialog_mode == "free_talk",
                    ip=ip,
                )
                att_payload["decision"] = "RESPOND" if triggered else "IGNORE"
                att_payload["reason"] = "命中唤醒/直聊" if triggered else "未命中唤醒词"
                self.on_attention(att_payload)
                if not triggered:
                    self.log(f"[ASR][{name}] 忽略（未命中唤醒词/疑似幻觉）: {text}")
                    continue

                need_cam = self._needs_vision(query)
                self._process_query(query, with_photo=need_cam, speak=True, target_ip=ip, target_name=name, extra_hint=multi_hint)
                self.attention.mark_replied(ip)
            except Exception as e:
                self.log(f"[AI语音][{name}] 处理异常: {e}")
                self._send_packet_to(ip, PKT_AI_STATE, bytes([AI_ST_IDLE]))
            finally:
                self._busy = False

    def ask_manual(self, query: str, with_photo: bool = False, speak: bool = True, target_ip: str = "", target_name: str = ""):
        """从 PC 界面手动发消息或点击「拍照问一问」"""
        def _run():
            if self._busy:
                self.log("[AI语音] 正在回复上一条消息，请稍候...")
                return
            c = self._get_conn(target_ip)
            use_ip = c.ip if c else target_ip
            use_name = c.name if c else (target_name or use_ip)
            try:
                self._busy = True
                self._process_query(query, with_photo=with_photo, speak=speak, target_ip=use_ip, target_name=use_name)
            except Exception as e:
                self.log(f"[AI语音] 请求失败: {e}")
                self.on_chat("sys", f"请求失败: {e}")
                self._send_packet_to(use_ip, PKT_AI_STATE, bytes([AI_ST_IDLE]))
            finally:
                self._busy = False
        threading.Thread(target=_run, daemon=True).start()

    def _try_handle_v2_brain_skill(self, query: str, cfg: dict, target_ip: str = "", target_name: str = "", speak: bool = True):
        """尝试由 v2.0 公共大脑直接处理：定时提醒 / 记忆沉淀 / 白名单授权读屏 / 双轨控电脑。

        返回 (handled: bool, ok: bool, direct_reply: str, extra_sys: str, extra_jpg: bytes)
        """
        # 1) 定时提醒自然解析
        if self.memory_store is not None:
            try:
                from memory_graph import parse_chinese_reminder, parse_chinese_memory_save
                rem = parse_chinese_reminder(query)
                if rem is not None:
                    self.memory_store.add_reminder(rem.content, rem.due_at, repeat_rule=rem.repeat_rule)
                    try:
                        self.on_memory_changed()
                    except Exception:
                        pass
                    rep_cn = "每天" if rem.repeat_rule == "daily" else ("每周" if rem.repeat_rule == "weekly" else "")
                    return True, True, f"好的，已设好{rep_cn}{rem.human_time}提醒你{rem.content}。", "", b""

                mem_txt = parse_chinese_memory_save(query)
                if mem_txt:
                    self.memory_store.add_memory(mem_txt)
                    try:
                        self.on_memory_changed()
                    except Exception:
                        pass
                    return True, True, "记住啦，已经存进我的记忆星图里了。", "", b""
            except Exception as e:
                self.log(f"[记忆星图] 意图处理异常: {e}")

        # 2) UIA / 视觉闭环 ReAct 双轨控电脑（短令快轨同步秒完，长程任务后台异步委派 + 口头急停 + 前台随时聊）
        if self.computer_ctrl is not None and self.computer_ctrl.enabled:
            try:
                if self._is_pc_task_running():
                    if self._is_verbal_stop_command(query):
                        self.computer_ctrl.request_stop("用户口头叫停")
                        return True, True, "好嘞，已经帮你停下来啦！", "", b""
                    # 后台正在执行控电脑任务：不阻塞、不抢占，直接放行给前台主聊天大脑陪聊/汇报实时进度！
                elif self.computer_ctrl.should_delegate_async(query, force_agent=False):
                    started, ack_msg = self._launch_bg_computer_task(
                        query, target_ip, target_name, speak, cfg, force_agent=False
                    )
                    return True, started, ack_msg, "", b""
                else:
                    res = self.computer_ctrl.handle_natural_instruction(query)
                    if res is not None:
                        return True, bool(res.ok), res.message, "", b""
            except Exception as e:
                self.log(f"[控电脑] 执行异常: {e}")

        # 3) 环境读屏主动分析沉淀（“分析当前文档/提取日程/记下屏幕要点”）
        ambient_kw = (
            "分析屏幕", "分析这个文档", "分析当前文档", "分析一下文档", "分析一下消息",
            "提取日程", "提取待办", "记住屏幕上", "记到星图", "存到记忆", "扫一下屏幕",
        )
        if self.ambient_observer is not None and any(k in (query or "") for k in ambient_kw):
            r = self.ambient_observer.analyze_now()
            if not r.get("ok"):
                return True, False, str(r.get("error") or "当前窗口未授权或无内容"), "", b""
            if r.get("skipped") or not r.get("worth", True):
                return True, True, f"我看了下当前页面，暂时没发现需要专门记进星图的新要点或日程。", "", b""
            m_cnt = len(r.get("memories") or [])
            p_cnt = len(r.get("proposals") or [])
            a_cnt = len(r.get("auto_reminders") or [])
            parts = []
            if m_cnt:
                parts.append(f"已经把 {m_cnt} 条要点存进记忆星图")
            if p_cnt:
                parts.append(f"发现了 {p_cnt} 条新日程放到待确认箱里了")
            if a_cnt:
                parts.append(f"自动设好了 {a_cnt} 条定时提醒")
            summary = r.get("summary") or ""
            msg = f"看完了{r.get('app', '当前窗口')}，{summary + '。' if summary else ''}{'，'.join(parts) if parts else '暂时没有需要记录的新事项'}。"
            return True, True, msg, "", b""

        # 4) 授权读屏问答（用户明确问电脑屏幕/当前界面/文件夹内容或消息汇总，直接带截图看清页面！）
        screen_kw = (
            "看看我屏幕", "看我屏幕", "读一下屏幕", "屏幕上", "电脑屏幕", "总结一下消息", "汇总一下消息", "当前窗口",
            "这里面有什么", "里面有什么", "里面都有什么", "有哪些文件", "有什么文件", "画面上有", "页面上有", "界面上有",
        )
        if self.screen_guard is not None and any(k in (query or "") for k in screen_kw):
            res = self.screen_guard.read_authorized_window(include_screenshot=True)
            if not res.ok:
                return True, False, res.error, "", b""
            extra_sys = (
                "以下是经过主人授权的当前电脑窗口实时截图与文字摘要，请直接看图并用自然简洁的口语回答主人的问题：\n"
                + (res.text_summary or "（请直接查看附带的窗口截图）")
            )
            return False, True, "", extra_sys, res.jpeg_bytes

        return False, False, "", "", b""

    def _process_query(self, query: str, with_photo: bool, speak: bool, target_ip: str = "", target_name: str = "", extra_hint: str = ""):
        cfg = self.get_cfg()
        c = self._get_conn(target_ip)
        ip = c.ip if c else target_ip
        name = c.name if c else target_name
        prefix = f"[{name}] " if (name and len(self._conns) > 1) else ""

        self._send_packet_to(ip, PKT_AI_STATE, bytes([AI_ST_THINKING]))

        # v2.0 公共大脑技能优先路由（设提醒 / 记入星图 / 控电脑 / 授权读屏）
        handled, ok_v2, direct_reply, screen_sys, screen_jpg = self._try_handle_v2_brain_skill(
            query, cfg, target_ip=ip, target_name=name, speak=speak
        )
        if handled:
            self.on_chat("user", f"{prefix}{query}")
            self.log(f"[Lumo大脑]{prefix}直接执行(ok={ok_v2}): {direct_reply}")
            self.on_chat("ai", f"{prefix}{direct_reply}")
            # 纯动作执行成功简报 0.0s“好啦！”；异步启动/口头停下/信息问答/提醒记忆则完整播报自然口语！
            _info_ask = any(k in query for k in ("告诉我", "有什么", "哪些", "多少", "总结", "汇总", "念一下", "读一下"))
            _keep_full = self._is_pc_task_running() or any(k in direct_reply for k in ("提醒", "记忆", "好嘞", "收到", "停下来", "后台"))
            spoken_reply = (
                "好啦！"
                if (ok_v2 and not _info_ask and not _keep_full and len(direct_reply) > 8)
                else (direct_reply[:95] + "…" if (not ok_v2 and len(direct_reply) > 95) else direct_reply)
            )
            if speak and c and c.connected:
                self._enqueue_tts(ip, spoken_reply, cfg, post_state=AI_ST_IDLE)
            else:
                self._send_packet_to(ip, PKT_AI_STATE, bytes([AI_ST_IDLE]))
            self._followup_until[ip] = time.time() + 18.0
            return

        jpg_bytes = screen_jpg
        if with_photo and not jpg_bytes:
            if c and c.connected:
                self.log(f"[视觉]{prefix}正在请求抓拍照片...")
                self.on_chat("sys", f"{prefix}正在抓拍画面...")
                jpg_bytes = self.request_hd_snapshot(timeout=10.0, target_ip=ip)
                if jpg_bytes:
                    self.log(f"[视觉]{prefix}抓拍成功 ({len(jpg_bytes) / 1024:.1f} KB JPEG)")
                else:
                    self.log(f"[视觉]{prefix}抓拍超时，降级为纯文本对话")
            else:
                self.on_chat("sys", "设备未连 Wi-Fi 语音通道，无法抓拍照片，改为纯文本对话")

        tag = " [授权读屏]" if screen_sys else (" [附照片]" if jpg_bytes else "")
        self.on_chat("user", f"{prefix}{query}{tag}")

        pc_tool_sys = ""
        if self.computer_ctrl is not None and self.computer_ctrl.enabled:
            if self._is_pc_task_running():
                _live_sum = self.computer_ctrl.get_live_task_summary()
                pc_tool_sys = (
                    f"【当前后台实时电脑任务】{_live_sum}\n"
                    "你当前正在后台异步帮主人操控电脑，同时前台完全可以实时自然陪聊！\n"
                    "- 如果主人问进展（如“写完啦？/好了没？/写到哪了？/在干嘛？”），请直接根据上面的实时进度用自然活泼的口语如实汇报；\n"
                    "- 如果主人想聊别的，就正常自然聊天，不要敷衍；\n"
                    "- 当前后台任务结束前，严禁输出 [[PC_ACT: ...]]。"
                )
            else:
                _fg_now = self.screen_guard.get_foreground_window() if self.screen_guard is not None else None
                _fg_desc = f"「{_fg_now.title[:30]}」({_fg_now.process_name})" if _fg_now else "未知窗口"
                pc_tool_sys = (
                    f"【已开启控电脑能力】你当前拥有实时操控用户 Windows 电脑的完整权限（前台窗口：{_fg_desc}）。\n"
                    "- 若用户只是正常聊天、吐槽、感叹、开玩笑或提问（如“好你嘛/又好了/算了/哈哈”），必须直接用自然口语回复，严禁输出 [[PC_ACT: ...]]！\n"
                    "- 若用户在指挥你操作电脑（点页面按钮/弹窗如不保存/取消/确定、开关软件、登录、输入文本、切窗口等，"
                    "无论多口语、是否在纠错、或包含语音同音错字如“晚间=软件/卧的=Word/打个=打开”），"
                    "严禁说你不能操作电脑或让用户去开开关！请只输出唯一一行指令（不要加多余解释）：\n"
                    "[[PC_ACT: <整理清晰后的中文电脑操作指令>]]"
                )
        combined_sys = "\n\n".join(x for x in (screen_sys, pc_tool_sys, extra_hint) if x)
        t0 = time.time()
        reply = self._call_llm(query, jpg_bytes, cfg, extra_system=combined_sys)
        dt = time.time() - t0
        if self.voiceprint.is_enrolling():
            return
        m_pc_act = re.search(r"\[\[PC_ACT:\s*(.+?)\]\]", reply or "", flags=re.S) if (self.computer_ctrl is not None and self.computer_ctrl.enabled) else None
        _noop_pc_cmds = {"", "无", "无操作", "无需操作", "无需任何操作", "不操作", "不需要操作", "none", "null", "n/a", "noop"}
        if m_pc_act:
            pc_cmd = m_pc_act.group(1).strip().splitlines()[0].strip()
            if pc_cmd.lower().strip(' 。！!.,') in _noop_pc_cmds or len(pc_cmd) < 2:
                reply = re.sub(r"\[\[PC_ACT:.*?\]\]", "", reply or "", flags=re.S).strip() or "我在呢，刚才没做对的话直接告诉我怎么改就行！"
                m_pc_act = None
        if m_pc_act:
            pc_cmd = m_pc_act.group(1).strip().splitlines()[0].strip()
            self.log(f"[Lumo大脑]{prefix}({dt:.1f}s) 主模型语义转派控电脑 -> {pc_cmd}")
            if self.computer_ctrl.should_delegate_async(pc_cmd, force_agent=True):
                _started, ack_pc = self._launch_bg_computer_task(pc_cmd, ip, name, speak, cfg, force_agent=True)
                self.on_chat("ai", f"{prefix}{ack_pc}")
                if speak and c and c.connected:
                    self._enqueue_tts(ip, ack_pc, cfg, post_state=AI_ST_IDLE)
                else:
                    self._send_packet_to(ip, PKT_AI_STATE, bytes([AI_ST_IDLE]))
                self._followup_until[ip] = time.time() + 18.0
                return
            res_pc = None
            try:
                res_pc = self.computer_ctrl.handle_natural_instruction(pc_cmd, force_agent=True)
            except Exception as _ep:
                self.log(f"[控电脑] 语义转派执行异常: {_ep}")
            if res_pc is not None:
                ok_pc = bool(res_pc.ok)
                reply = res_pc.message or ("好啦！" if ok_pc else "刚刚没能完成这个操作")
                self.log(f"[Lumo大脑]{prefix}语义控电脑完成(ok={ok_pc}): {reply}")
                self.on_chat("ai", f"{prefix}{reply}")
                if speak and c and c.connected:
                    tts_say = "好啦！" if (ok_pc and len(reply) <= 42 and not any(k in pc_cmd for k in ("告诉我", "有什么", "哪些", "总结"))) else reply
                    self._enqueue_tts(ip, tts_say, cfg, post_state=AI_ST_IDLE)
                else:
                    self._send_packet_to(ip, PKT_AI_STATE, bytes([AI_ST_IDLE]))
                self._followup_until[ip] = time.time() + 18.0
                return
        self.log(f"[AI]{prefix}({dt:.1f}s) 回复: {reply}")
        self.on_chat("ai", f"{prefix}{reply}")

        if speak and c and c.connected:
            self._enqueue_tts(ip, reply, cfg, post_state=AI_ST_IDLE)
        else:
            self._send_packet_to(ip, PKT_AI_STATE, bytes([AI_ST_IDLE]))

        self._followup_until[ip] = time.time() + 18.0
