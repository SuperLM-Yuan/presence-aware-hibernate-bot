# -*- coding: utf-8 -*-
"""
Lumo (咯莫) v2.0 — 原生 Windows 桌面应用主入口（WebView2 / pywebview）
-------------------------------------------------------------------------
架构完全对标叮卡 DingDeck：
  - 单个原生 Win32 WebView2 窗口（专属图标、无浏览器外壳、纸感冷骨/深墨双主题）
  - 内置本地 HTTP REST + SSE 实时推送服务（0 外部端口冲突，仅绑定 127.0.0.1）
  - 后台系统托盘常驻（点击关闭可选最小化到托盘继续控屏/语音值守，右键托盘彻底退出）
  - 支持 `--smoke-test` 自动化接口冒烟测试与 `--gui-smoke` WebView2 窗口启动冒烟测试
"""

from __future__ import annotations

import http.server
import json
import mimetypes
import os
import pathlib
import queue
import socket
import socketserver
import sys
import threading
import time
import urllib.parse
import webbrowser

# 确保打包前后模块搜索路径一致
def _get_bundle_dir() -> pathlib.Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return pathlib.Path(sys._MEIPASS)
    return pathlib.Path(__file__).resolve().parent


BUNDLE_DIR = _get_bundle_dir()
if str(BUNDLE_DIR) not in sys.path:
    sys.path.insert(0, str(BUNDLE_DIR))

from lumo_service import LumoBackendService

try:
    import pystray
    from PIL import Image
    HAS_TRAY = True
except Exception:
    HAS_TRAY = False


WEB_DIR = BUNDLE_DIR / "web"
ASSETS_DIR = BUNDLE_DIR / "assets"


def find_free_port(preferred: int = 19580) -> int:
    for p in range(preferred, preferred + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ReusableThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def make_handler(svc: LumoBackendService, win_holder: dict):
    class LumoHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return  # 静默 HTTP 访问日志

        def _send_json(self, obj: dict, code: int = 200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            raw = self.rfile.read(n)
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception:
                return {}

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/meta":
                return self._send_json(svc.get_metadata())
            if path == "/api/state":
                return self._send_json(svc.get_state())
            if path == "/api/devices":
                return self._send_json({"devices": svc.list_devices_snapshot()})
            if path == "/api/memory":
                q = (qs.get("q") or [""])[0]
                return self._send_json(svc.get_memory_graph(q))
            if path == "/api/screen/windows":
                return self._send_json({"windows": svc.list_desktop_windows()})
            if path == "/api/gpu/status":
                return self._send_json(svc.probe_gpu_accel())
            if path == "/api/ambient":
                return self._send_json(svc.get_ambient_state())
            if path == "/api/camera/frame":
                jpg = svc.get_latest_camera_jpeg()
                if not jpg:
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(jpg)
                return

            if path == "/api/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = svc.subscribe_sse()
                try:
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while svc._running:
                        try:
                            ev, payload = q.get(timeout=15.0)
                            chunk = f"event: {ev}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                except Exception:
                    pass
                finally:
                    svc.unsubscribe_sse(q)
                return

            # 静态前端文件服务
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            file_path = (WEB_DIR / rel).resolve()
            if not str(file_path).startswith(str(WEB_DIR.resolve())) or not file_path.is_file():
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            data = file_path.read_bytes()
            ctype, _ = mimetypes.guess_type(str(file_path))
            if not ctype:
                ctype = "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            body = self._read_json()

            if path == "/api/settings":
                return self._send_json(svc.update_settings(body))
            if path == "/api/device/connect":
                return self._send_json(svc.connect_device(str(body.get("id") or "")))
            if path == "/api/device/ble_toggle":
                return self._send_json(svc.toggle_ble(str(body.get("id") or "")))
            if path == "/api/device/disconnect":
                return self._send_json(svc.disconnect_device(str(body.get("id") or "")))
            if path == "/api/device/ble_scan":
                svc.link.trigger_ble_scan()
                return self._send_json({"ok": True})
            if path == "/api/device/add":
                return self._send_json(svc.add_manual_device(str(body.get("ip") or ""), str(body.get("name") or "")))
            if path == "/api/device/rename":
                return self._send_json(svc.rename_device(str(body.get("id") or ""), str(body.get("alias") or "")))
            if path == "/api/device/delete":
                return self._send_json(svc.delete_device(str(body.get("id") or "")))
            if path == "/api/device/push_wifi":
                return self._send_json(svc.push_wifi(str(body.get("id") or ""), str(body.get("ssid") or ""), str(body.get("password") or "")))
            if path == "/api/device/mode":
                return self._send_json(svc.set_device_mode(str(body.get("id") or ""), int(body.get("usb", 0))))
            if path == "/api/device/calibrate_bg":
                return self._send_json(svc.calibrate_empty_seat(str(body.get("id") or "")))
            if path == "/api/display":
                return self._send_json(svc.display_action(str(body.get("action") or "")))
            if path == "/api/ai/clear_history":
                svc.ai.clear_history()
                return self._send_json({"ok": True})
            if path == "/api/ai/test_tts":
                return self._send_json(svc.test_tts())
            if path == "/api/ai/models":
                return self._send_json(svc.fetch_ai_models(
                    preset=str(body.get("preset") or ""),
                    base_url=str(body.get("base_url") or ""),
                    api_key=str(body.get("api_key") or ""),
                ))
            if path == "/api/ai/test_conn":
                return self._send_json(svc.test_ai_connection(
                    preset=str(body.get("preset") or ""),
                    base_url=str(body.get("base_url") or ""),
                    api_key=str(body.get("api_key") or ""),
                    model=str(body.get("model") or ""),
                ))
            if path == "/api/ai/snapshot":
                return self._send_json(svc.trigger_snapshot())
            if path == "/api/ai/ask":
                return self._send_json(svc.ask_manual_text(str(body.get("text") or ""), bool(body.get("with_photo", False))))
            if path == "/api/vp/start":
                return self._send_json(svc.start_voiceprint_enroll(int(body.get("target", 3)), bool(body.get("append", False))))
            if path == "/api/vp/cancel":
                return self._send_json(svc.cancel_voiceprint_enroll())
            if path == "/api/vp/clear":
                return self._send_json(svc.clear_voiceprint())
            if path == "/api/camera/stream":
                return self._send_json(svc.set_camera_stream(bool(body.get("enabled", False))))
            if path == "/api/memory/add":
                return self._send_json(svc.add_memory(str(body.get("content") or ""), str(body.get("category") or "note")))
            if path == "/api/memory/delete":
                return self._send_json(svc.delete_memory(int(body.get("id", 0))))
            if path == "/api/reminder/add":
                return self._send_json(svc.add_reminder_nl(str(body.get("text") or "")))
            if path == "/api/reminder/test":
                return self._send_json(svc.add_test_reminder())
            if path == "/api/reminder/delete":
                return self._send_json(svc.delete_reminder(int(body.get("id", 0))))
            if path == "/api/screen/test_read":
                return self._send_json(svc.test_read_window(str(body.get("hint") or "")))
            if path == "/api/pc/run":
                return self._send_json(svc.run_pc_command_test(str(body.get("cmd") or "")))
            if path == "/api/pc/scan_uia":
                return self._send_json(svc.scan_uia_now())
            if path == "/api/pc/clear_cache":
                svc.computer_ctrl.clear_cache()
                return self._send_json({"ok": True})
            if path == "/api/pc/confirm":
                return self._send_json(svc.resolve_confirm(str(body.get("id") or ""), bool(body.get("approved", False))))
            if path == "/api/gpu/install_cuda":
                return self._send_json(svc.install_cuda_ocr_async())
            if path == "/api/ambient/analyze_now":
                return self._send_json(svc.ambient_analyze_now(str(body.get("hint") or "")))
            if path == "/api/ambient/approve":
                return self._send_json(svc.ambient_approve_proposal(str(body.get("id") or "")))
            if path == "/api/ambient/dismiss":
                return self._send_json(svc.ambient_dismiss_proposal(str(body.get("id") or "")))
            if path == "/api/logs/clear":
                with svc._logs_lock:
                    svc._logs.clear()
                return self._send_json({"ok": True})
            if path == "/api/window/hide":
                w = win_holder.get("win")
                if w is not None:
                    try:
                        w.hide()
                    except Exception:
                        pass
                return self._send_json({"ok": True})

            return self._send_json({"ok": False, "error": f"Unknown endpoint: {path}"}, code=404)

    return LumoHandler


def _start_tray(win_holder: dict, quit_cb):
    if not HAS_TRAY:
        return None
    icon_png = ASSETS_DIR / "lumo_icon.png"
    try:
        img = Image.open(icon_png).resize((64, 64)) if icon_png.exists() else Image.new("RGBA", (64, 64), (21, 22, 15, 255))
    except Exception:
        img = Image.new("RGBA", (64, 64), (21, 22, 15, 255))

    def _show(_icon, _item=None):
        w = win_holder.get("win")
        if w is not None:
            try:
                w.show()
                w.restore()
            except Exception:
                pass

    def _quit(_icon, _item=None):
        quit_cb()

    menu = pystray.Menu(
        pystray.MenuItem("打开 Lumo (咯莫) 工作台", _show, default=True),
        pystray.MenuItem("退出 Lumo", _quit),
    )
    tray = pystray.Icon("LumoDesktop", img, "Lumo (咯莫) 桌面伙伴", menu)
    threading.Thread(target=tray.run, daemon=True, name="lumo_tray").start()
    return tray


def main():
    port = find_free_port(19580)
    url = f"http://127.0.0.1:{port}/index.html"
    win_holder: dict = {"win": None, "quitting": False}

    svc = LumoBackendService()
    if "--smoke-test" not in sys.argv:
        svc.start()

    httpd = ReusableThreadingHTTPServer(("127.0.0.1", port), make_handler(svc, win_holder))
    threading.Thread(target=httpd.serve_forever, daemon=True, name="lumo_http").start()

    if "--smoke-test" in sys.argv:
        import urllib.request
        meta = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/meta", timeout=5).read().decode("utf-8"))
        st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5).read().decode("utf-8"))
        mem = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/memory", timeout=5).read().decode("utf-8"))
        html = urllib.request.urlopen(url, timeout=5).read().decode("utf-8")
        print(json.dumps({
            "smoke": "PASS",
            "ai_presets": len(meta["ai_presets"]),
            "tts_providers": len(meta["tts_providers"]),
            "has_state_cfg": "ai_model" in st["cfg"],
            "memory_nodes": len(mem["nodes"]),
            "html_bytes": len(html),
        }, ensure_ascii=False))
        svc.stop()
        httpd.shutdown()
        return

    tray = None

    def _quit_all():
        win_holder["quitting"] = True
        w = win_holder.get("win")
        if w is not None:
            try:
                w.destroy()
            except Exception:
                pass
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass

    if "--gui-smoke" not in sys.argv:
        tray = _start_tray(win_holder, _quit_all)

    try:
        import webview
        icon_ico = ASSETS_DIR / "lumo_icon.ico"
        start_minimized = "--minimized" in sys.argv
        win = webview.create_window(
            title="Lumo（咯莫）— 个人 AI 桌面伙伴",
            url=url,
            width=1240,
            height=820,
            min_size=(960, 660),
            background_color="#EEF3F9",
            text_select=True,
            hidden=start_minimized,
        )
        win_holder["win"] = win

        def _on_closing():
            if win_holder.get("quitting") or "--gui-smoke" in sys.argv or tray is None:
                return True
            try:
                win.hide()
                return False  # 点关闭时最小化到右下角托盘继续后台值守
            except Exception:
                return True

        win.events.closing += _on_closing

        if "--gui-smoke" in sys.argv:
            win.events.loaded += lambda: threading.Timer(1.6, win.destroy).start()

        start_kwargs = {"gui": "edgechromium", "debug": False}
        if icon_ico.exists():
            start_kwargs["icon"] = str(icon_ico)
        try:
            webview.start(**start_kwargs)
        except TypeError:
            start_kwargs.pop("icon", None)
            webview.start(**start_kwargs)
    except Exception as e:
        svc.log(f"[界面] WebView2 启动回退至浏览器: {e}")
        webbrowser.open(url)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
    finally:
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        svc.stop()
        httpd.shutdown()


if __name__ == "__main__":
    main()
