# -*- coding: utf-8 -*-
"""
构建 Lumo (咯莫) v2.0 原生 Windows 桌面应用 (.exe) — 对标叮卡 DingDeck 打包架构
--------------------------------------------------------------------------------
Usage:
    python pc_controller/build_lumo_exe.py
Output:
    pc_controller/dist/Lumo/Lumo.exe  (独立原生 WebView2 桌面程序 + 专属品牌图标)
"""

from __future__ import annotations

import pathlib
import subprocess
import sys


PC_DIR = pathlib.Path(__file__).resolve().parent
DIST_DIR = PC_DIR / "dist"
BUILD_DIR = PC_DIR / "build" / "lumo_exe"


def build_exe() -> pathlib.Path:
    app_name = "Lumo"
    target = DIST_DIR / app_name / f"{app_name}.exe"
    if target.exists():
        try:
            with open(target, "r+b"):
                pass
        except PermissionError:
            raise SystemExit(f"ERROR: {target.name} 正在运行中，请先右键托盘退出后再重新编译。")

    sep = ";" if sys.platform.startswith("win") else ":"
    icon_ico = PC_DIR / "assets" / "lumo_icon.ico"

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name", app_name,
        "--icon", str(icon_ico),
        "--paths", str(PC_DIR),
        # WebView2 / pywebview 原生桌面容器
        "--collect-all", "webview",
        "--collect-all", "clr_loader",
        "--collect-all", "pythonnet",
        # 硬件连接 / 语音 / 视觉 / 控电脑核心依赖
        "--collect-all", "serial",
        "--collect-all", "bleak",
        "--collect-all", "pystray",
        "--collect-all", "uiautomation",
        "--collect-all", "rapidocr_onnxruntime",
        "--collect-all", "onnxruntime",
        "--collect-all", "sherpa_onnx",
        "--collect-all", "faster_whisper",
        "--collect-all", "ctranslate2",
        "--collect-all", "miniaudio",
        "--collect-all", "huggingface_hub",
        "--collect-all", "tokenizers",
        "--collect-all", "av",
        "--collect-all", "certifi",
        "--hidden-import", "deskbot_pc",
        "--hidden-import", "lumo_service",
        "--hidden-import", "lumo_brain_tabs",
        "--hidden-import", "ai_gateway",
        "--hidden-import", "kokoro_tts",
        "--hidden-import", "tts_manager",
        "--hidden-import", "voiceprint",
        "--hidden-import", "natural_attention",
        "--hidden-import", "body_protocol",
        "--hidden-import", "memory_graph",
        "--hidden-import", "screen_guard",
        "--hidden-import", "ambient_observer",
        "--hidden-import", "computer_use",
        "--hidden-import", "uia_harness",
        "--hidden-import", "edge_tts",
        # 打包现代前端资源与专属品牌图标
        "--add-data", f"{PC_DIR / 'web'}{sep}web",
        "--add-data", f"{PC_DIR / 'assets'}{sep}assets",
        "--add-data", f"{PC_DIR / 'config.example.json'}{sep}.",
        "--distpath", str(DIST_DIR),
        "--workpath", str(BUILD_DIR),
        "--specpath", str(BUILD_DIR),
        str(PC_DIR / "lumo_desktop.py"),
    ]

    print(f"[Build] 正在编译原生 Windows 桌面应用 -> {target} ...")
    p = subprocess.run(cmd, cwd=str(PC_DIR), capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        sys.stderr.write(p.stdout[-1800:] + "\n" + p.stderr[-1800:] + "\n")
        raise SystemExit(p.returncode)

    size_mb = target.stat().st_size / (1024 * 1024)
    print(f"[OK] 编译成功 -> {target} (主程序 {size_mb:.2f} MB)")
    return target


if __name__ == "__main__":
    build_exe()
