# -*- coding: utf-8 -*-
"""
DeskBot-S3 Phase 2 — PC AI Voice & HD Vision Gateway
通过 Wi-Fi TCP 19528 与 ESP32-S3 双向通信：
  - 接收小板 I2S 麦克风 16kHz PCM 语音流
  - 本地 faster-whisper 语音识别 + 自定义唤醒词 + 18秒免唤醒连续追问
  - 智能视觉意图识别 -> 按需向小板请求 800x600 (SVGA) 高清硬件 JPEG 照片
  - 支持多后端：本地 Ollama (RTX 5070 Ti 飞速) / 智谱 GLM-4V / 通义 Qwen-VL / 豆包 / Gemini / 自定义 OpenAI API
  - edge-tts 免费高质量中文语音合成 + miniaudio 内存解码 -> 流式下发到小板 I2S 扬声器播放
"""

import asyncio
import base64
import io
import os
import sys
import queue
import re
import socket
import struct
import threading
import time
import wave

import requests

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

try:
    import edge_tts
    import miniaudio
    HAS_TTS = True
except ImportError:
    HAS_TTS = False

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

AI_ST_IDLE = 0
AI_ST_LISTENING = 1
AI_ST_THINKING = 2
AI_ST_SPEAKING = 3

AI_PRESETS = {
    "本地 Ollama (免Key/推荐5070Ti)": {
        "base_url": "http://localhost:11434/v1",
        "model": "qwen2.5vl:7b",
        "api_key": "ollama",
    },
    "智谱 GLM-4V-Flash (免费视觉额度)": {
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4v-flash",
        "api_key": "",
    },
    "通义千问 Qwen-VL (阿里云)": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-vl-plus",
        "api_key": "",
    },
    "豆包视觉 (火山方舟)": {
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-1-5-vision-pro-32k-250115",
        "api_key": "",
    },
    "Gemini 2.5 Flash (OpenAI兼容)": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
        "api_key": "",
    },
    "DeepSeek (纯文本聊天)": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "api_key": "",
    },
    "自定义 OpenAI 兼容 API": {
        "base_url": "",
        "model": "",
        "api_key": "",
    },
}

TTS_VOICES = [
    ("zh-CN-XiaoxiaoNeural", "晓晓 (温柔自然女声)"),
    ("zh-CN-YunxiNeural", "云希 (阳光青年男声)"),
    ("zh-CN-XiaoyiNeural", "晓伊 (活泼少女)"),
    ("zh-CN-YunjianNeural", "云健 (磁性播音男声)"),
    ("zh-CN-liaoning-XiaobeiNeural", "晓北 (东北幽默女声)"),
]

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
    "谢谢观看", "感谢观看", "请不吝点赞", "字幕由", "字幕提供", "订阅频道",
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
        self.snap_event = threading.Event()
        self.snap_bytes = b""
        self.mic_bytes = 0
        self.mic_log_t = time.time()

    def close(self):
        s = self.sock
        self.sock = None
        self.connected = False
        if s:
            try:
                s.close()
            except Exception:
                pass

    def send_packet(self, pkt_type: int, payload: bytes = b"") -> bool:
        with self.tx_lock:
            s = self.sock
            if not s or not self.connected:
                return False
            try:
                hdr = struct.pack("<BI", pkt_type, len(payload))
                s.sendall(hdr)
                if payload:
                    s.sendall(payload)
                return True
            except Exception:
                return False


class AiVoiceGateway:
    def __init__(self, get_cfg_fn, on_log, on_status, on_chat, on_snapshot):
        """
        支持单机与多机同时连接（多台机器人共享同一个本地 faster-whisper 模型，零额外显存占用）。
        get_cfg_fn: () -> dict (ai_enabled, ai_base_url, ai_api_key, ai_model,
                                wake_words, free_talk, tts_voice, tts_volume, asr_model)
        on_log: (str) -> None
        on_status: (str, str) -> None  (text, color)
        on_chat: (role, text) -> None  (role: 'user' | 'ai' | 'sys')
        on_snapshot: (bytes) -> None   (JPEG bytes)
        """
        self.get_cfg = get_cfg_fn
        self.log = on_log
        self.on_status = on_status
        self.on_chat = on_chat
        self.on_snapshot = on_snapshot

        self.running = True
        self._conns_lock = threading.Lock()
        self._conns = {}        # ip -> _RobotVoiceConn
        self.device_ip = ""     # 当前主目标 IP（兼容旧接口与手动提问默认目标）

        self._audio_q = queue.Queue(maxsize=6)  # items: (ip, name, pcm_bytes)
        self._tts_q = queue.Queue(maxsize=4)    # items: (ip, text, voice, vol)
        self._asr_model = None
        self._asr_model_name = ""
        self._asr_lock = threading.Lock()
        self._asr_cool_until = 0.0

        self._history = []      # 共享对话上下文
        self._followup_until = {}  # ip -> timestamp
        self._busy = False

        self.last_jpg_path = os.path.join(APP_DIR, "latest_snap.jpg")

    @property
    def connected(self) -> bool:
        with self._conns_lock:
            return any(c.connected for c in self._conns.values())

    def connected_ips(self):
        with self._conns_lock:
            return {ip for ip, c in self._conns.items() if c.connected}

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
            self.on_status("等待机器人连入同一 Wi-Fi（语音视觉需 Wi-Fi 通道）...", "gray")
        elif len(live) == 1:
            c = live[0]
            self.on_status(f"语音+视觉通道已就绪 ({c.name} · {c.ip}:{VOICE_TCP_PORT})", "green")
        elif len(live) > 1:
            names = "、".join(c.name for c in live)
            self.on_status(f"多机语音通道已就绪（共 {len(live)} 台：{names}）", "green")
        elif first:
            self.on_status(f"正在连接 {first.name} ({first.ip}:{VOICE_TCP_PORT}) ...", "#d97706")

    def start(self):
        threading.Thread(target=self._worker_loop, daemon=True, name="ai_worker").start()
        threading.Thread(target=self._ping_loop, daemon=True, name="ai_ping").start()
        threading.Thread(target=self._preload_asr, daemon=True, name="ai_preload").start()
        threading.Thread(target=self._tts_worker, daemon=True, name="ai_tts").start()
        self._refresh_status()

    def _tts_worker(self):
        """独立线程播报，避免'播完才能处理下一句'。"""
        while self.running:
            try:
                ip, text, voice, vol = self._tts_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._speak_to_board(ip, text, voice=voice, volume=vol)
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
        except Exception as e:
            self.log(f"[ASR] 预加载失败: {str(e)[:120]}")

    def stop(self):
        self.running = False
        with self._conns_lock:
            for c in self._conns.values():
                c.stop_flag = True
                c.close()
            self._conns.clear()

    def set_targets(self, ip_to_name: dict, primary_ip: str = ""):
        """设置当前需要维持 TCP 19528 语音通道的机器人集合 {ip: name}。"""
        clean = {}
        for ip, name in (ip_to_name or {}).items():
            ip = (ip or "").strip()
            if ip and ip != "0.0.0.0":
                clean[ip] = (name or ip).strip()

        to_start = []
        with self._conns_lock:
            for ip in list(self._conns.keys()):
                if ip not in clean:
                    c = self._conns.pop(ip)
                    c.stop_flag = True
                    c.close()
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
                s.settimeout(5.0)
                s.connect((c.ip, VOICE_TCP_PORT))
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                s.settimeout(1.5)
                if c.stop_flag or not self.running:
                    s.close()
                    break
                c.sock = s
                c.connected = True
                self.log(f"[AI语音] 已直连 {c.name} 语音视觉通道 {c.ip}:{VOICE_TCP_PORT}!")
                self._refresh_status()

                mic_buf = bytearray()
                while self.running and not c.stop_flag and c.connected:
                    if not self.get_cfg().get("ai_enabled", True):
                        break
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

                    if pkt_type == PKT_MIC_PCM:
                        if len(mic_buf) < 16000 * 2 * 12:
                            mic_buf.extend(payload)
                        c.mic_bytes += len(payload)
                        nowt = time.time()
                        if nowt - c.mic_log_t >= 1.5:
                            kbs = c.mic_bytes / 1024.0 / max(0.001, nowt - c.mic_log_t)
                            self.log(f"[语音][{c.name}] 上行音频 {kbs:.1f} KB/s，本段已累积 {len(mic_buf) / 32000.0:.1f}s")
                            c.mic_bytes = 0
                            c.mic_log_t = nowt
                    elif pkt_type == PKT_MIC_END:
                        dur = len(mic_buf) / 32000.0
                        if len(mic_buf) >= 16000 * 2 * 0.45:
                            pcm_copy = bytes(mic_buf)
                            _save_debug_wav(pcm_copy)
                            try:
                                self._audio_q.put_nowait((c.ip, c.name, pcm_copy))
                                self.log(f"[语音][{c.name}] 语音段结束（{dur:.1f}s），送去识别…")
                            except queue.Full:
                                self.log(f"[语音][{c.name}] 识别队列满，丢弃这一段")
                        else:
                            self.log(f"[语音][{c.name}] 语音段过短（{dur:.2f}s < 0.45s），已丢弃")
                        mic_buf.clear()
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

    # ---------------- 抓拍 ----------------
    def request_hd_snapshot(self, timeout=6.0, target_ip: str = "") -> bytes:
        c = self._get_conn(target_ip)
        if not c or not c.connected:
            return b""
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

    def _transcribe_pcm(self, pcm_bytes: bytes, model_size: str) -> str:
        model = self._ensure_asr(model_size)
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
    def _call_llm(self, user_text: str, jpg_bytes: bytes, cfg: dict) -> str:
        base_url = cfg.get("ai_base_url", "").strip().rstrip("/")
        model = cfg.get("ai_model", "").strip()
        api_key = cfg.get("ai_api_key", "").strip() or "ollama"

        if not base_url or not model:
            return "请先在电脑端 AI 设置页填写模型地址和模型名称。"

        sys_prompt = (
            "你是运行在 ESP32-S3 桌面小机器人上的中文语音助手“小智”。"
            "请用自然、亲切、简短的口语回复，**不超过40个字**（板子是半双工，说太久用户没法插话），"
            "不要使用任何 Markdown 符号、编号列表或星号。"
            "如果附带了摄像头照片，直接用一句话说出你看到的主要物体并回答用户问题，不要罗列细节。"
            "如果用户的话听不清或无意义，就轻松地问一句“没听清，你再说一遍？”，"
            "绝对不要道歉，不要说“我之前的回答有误”这类话，也不要把语音识别的错字当成用户真的说了那个词。"
        )
        messages = [{"role": "system", "content": sys_prompt}]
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
            "max_tokens": 150,
            "temperature": 0.6,
        }

        resp = requests.post(url, headers=headers, json=body, timeout=45)
        if resp.status_code != 200:
            err_msg = resp.text[:180].replace("\n", " ")
            raise RuntimeError(f"API HTTP {resp.status_code}: {err_msg}")
        data = resp.json()
        reply = data["choices"][0]["message"]["content"].strip()

        # 保存纯文本对话历史（不存 base64 防止 token 膨胀）
        self._history.append({"role": "user", "content": user_text})
        self._history.append({"role": "assistant", "content": reply})
        if len(self._history) > 12:
            self._history = self._history[-12:]
        return reply

    # ---------------- edge-tts + miniaudio -> 下发小板扬声器 ----------------
    def _speak_to_board(self, ip: str, text: str, voice: str, volume: float = 0.85):
        if not HAS_TTS:
            self.log("[TTS] 未安装 edge-tts 或 miniaudio，跳过语音播报")
            return
        c = self._get_conn(ip)
        if not c or not c.connected:
            return
        spoken = clean_for_tts(text)
        if not spoken:
            return

        async def _synth_mp3():
            comm = edge_tts.Communicate(spoken, voice=voice)
            chunks = []
            async for item in comm.stream():
                if item["type"] == "audio":
                    chunks.append(item["data"])
            return b"".join(chunks)

        t_syn = time.time()
        mp3_bytes = asyncio.run(_synth_mp3())
        if not mp3_bytes:
            self.log("[TTS] edge-tts 返回空音频，未下发")
            return
        self.log(f"[TTS][{c.name}] 合成完成 {len(mp3_bytes) / 1024:.1f}KB / {time.time() - t_syn:.1f}s")

        decoded = miniaudio.decode(
            mp3_bytes,
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1,
            sample_rate=16000,
        )
        samples = decoded.samples  # array('h')
        vol = max(0.1, min(1.5, float(volume)))
        if abs(vol - 1.0) > 0.02:
            for i in range(len(samples)):
                v = int(samples[i] * vol)
                samples[i] = 32767 if v > 32767 else (-32768 if v < -32768 else v)

        pcm = samples.tobytes()
        c.send_packet(PKT_AI_STATE, bytes([AI_ST_SPEAKING]))
        chunk_size = 3200  # 100ms @ 16kHz 16-bit mono
        sent_bytes = 0
        broken = False
        t_start = time.time()
        for offset in range(0, len(pcm), chunk_size):
            if not c.connected or c.stop_flag:
                broken = True
                break
            block = pcm[offset:offset + chunk_size]
            if not c.send_packet(PKT_SPK_PCM, block):
                broken = True
                break
            sent_bytes += len(block)
            ahead = sent_bytes / 32000.0 - (time.time() - t_start)
            if ahead > 0.15:
                time.sleep(ahead - 0.15)
        self.log(f"[TTS][{c.name}] 已下发 {sent_bytes / 32000:.1f}s 语音到扬声器")
        if broken:
            self.log(f"[TTS][{c.name}] 下发中断，主动断开重连以复位播放状态")
            c.close()
            return
        c.send_packet(PKT_SPK_END, b"")
        c.send_packet(PKT_AI_STATE, bytes([AI_ST_IDLE]))

    # ---------------- 语音与手动提问统一处理流水线 ----------------
    def _worker_loop(self):
        while self.running:
            try:
                ip, name, pcm_bytes = self._audio_q.get(timeout=0.5)
            except queue.Empty:
                continue

            cfg = self.get_cfg()
            if not cfg.get("ai_enabled", True):
                continue

            try:
                self._busy = True
                t0 = time.time()
                text = self._transcribe_pcm(pcm_bytes, cfg.get("asr_model", "base"))
                dt = time.time() - t0
                if not text:
                    self.log(f"[ASR][{name}] ({dt:.1f}s) 没识别出文字（说话太轻/噪音/模型未就绪），已忽略")
                    continue
                self.log(f"[ASR][{name}] ({dt:.1f}s) 听到: {text}")

                triggered, query = self._match_wake_word(
                    text,
                    cfg.get("wake_words", "小智,你好小智,机器人"),
                    bool(cfg.get("free_talk", False)),
                    ip=ip,
                )
                if not triggered:
                    self.log(f"[ASR][{name}] 忽略（未命中唤醒词/疑似幻觉）: {text}")
                    continue

                need_cam = self._needs_vision(query)
                self._process_query(query, with_photo=need_cam, speak=True, target_ip=ip, target_name=name)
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

    def _process_query(self, query: str, with_photo: bool, speak: bool, target_ip: str = "", target_name: str = ""):
        cfg = self.get_cfg()
        c = self._get_conn(target_ip)
        ip = c.ip if c else target_ip
        name = c.name if c else target_name
        prefix = f"[{name}] " if (name and len(self._conns) > 1) else ""

        self._send_packet_to(ip, PKT_AI_STATE, bytes([AI_ST_THINKING]))

        jpg_bytes = b""
        if with_photo:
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

        tag = " [附照片]" if jpg_bytes else ""
        self.on_chat("user", f"{prefix}{query}{tag}")

        t0 = time.time()
        reply = self._call_llm(query, jpg_bytes, cfg)
        dt = time.time() - t0
        self.log(f"[AI]{prefix}({dt:.1f}s) 回复: {reply}")
        self.on_chat("ai", f"{prefix}{reply}")

        if speak and c and c.connected:
            try:
                self._tts_q.put_nowait((ip, reply,
                                        cfg.get("tts_voice", "zh-CN-XiaoxiaoNeural"),
                                        float(cfg.get("tts_volume", 0.85))))
            except queue.Full:
                self._send_packet_to(ip, PKT_AI_STATE, bytes([AI_ST_IDLE]))
        else:
            self._send_packet_to(ip, PKT_AI_STATE, bytes([AI_ST_IDLE]))

        self._followup_until[ip] = time.time() + 18.0
