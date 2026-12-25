# -*- coding: utf-8 -*-
"""
dsh-courseskip 本地 HTTP 控制守护进程。

由 DSH 宿主端（lib/bridge.js）自动拉起，绑定 `127.0.0.1:0` 随机端口并通过 stdout 输出
JSON 就绪事件。同时负责管理独立的桌面调试悬浮窗子进程（overlay.py）。
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from engine import CourseSkipEngine


class OverlayManager:
    """管理桌面调试悬浮窗子进程的启停。"""

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()

    def show(self, base_url: str, token: str) -> bool:
        if os.environ.get("DSH_COURSESKIP_NO_OVERLAY") == "1":
            return False
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True
            overlay_script = os.path.join(SCRIPT_DIR, "overlay.py")
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                self._proc = subprocess.Popen(
                    [sys.executable, overlay_script, "--api", base_url, "--token", token],
                    cwd=SCRIPT_DIR,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                )
                return True
            except Exception:
                self._proc = None
                return False

    def hide(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
            self._proc = None


def build_handler(engine: CourseSkipEngine, overlay_mgr: OverlayManager, token: str, get_base_url):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _auth_ok(self) -> bool:
            if not token:
                return True
            return self.headers.get("X-CourseSkip-Token") == token

        def _read_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}

        def do_GET(self) -> None:
            if not self._auth_ok():
                self._send_json(403, {"ok": False, "error": "forbidden"})
                return
            if self.path == "/api/health":
                self._send_json(200, {"ok": True, "status": engine.status_snapshot()})
                return
            if self.path == "/api/status":
                self._send_json(200, {"ok": True, "status": engine.status_snapshot(), "logs": engine.get_logs(15)})
                return
            self._send_json(404, {"ok": False, "error": f"not found: {self.path}"})

        def do_POST(self) -> None:
            if not self._auth_ok():
                self._send_json(403, {"ok": False, "error": "forbidden"})
                return
            try:
                body = self._read_body()
            except Exception as e:
                self._send_json(400, {"ok": False, "error": f"invalid json: {e}"})
                return

            try:
                if self.path == "/api/targets":
                    res = engine.list_targets(cdp_port=body.get("cdp_port"), keyword=str(body.get("keyword") or ""))
                    self._send_json(200, res)
                    return

                if self.path == "/api/start":
                    res = engine.start(body)
                    if res.get("ok") and body.get("show_overlay", True):
                        overlay_mgr.show(get_base_url(), token)
                    self._send_json(200, res)
                    return

                if self.path == "/api/status":
                    limit = int(body.get("log_limit") or 15)
                    self._send_json(200, {"ok": True, "status": engine.status_snapshot(), "logs": engine.get_logs(limit)})
                    return

                if self.path == "/api/wait_event":
                    res = engine.wait_event(timeout_sec=float(body.get("timeout_sec") or 120.0))
                    self._send_json(200, res)
                    return

                if self.path == "/api/capture":
                    res = engine.capture_frame(reason=str(body.get("reason") or ""))
                    self._send_json(200, res)
                    return

                if self.path == "/api/set_duration":
                    res = engine.set_duration(
                        duration_sec=float(body.get("duration_sec") or 0),
                        video_title=str(body.get("video_title") or ""),
                    )
                    self._send_json(200, res)
                    return

                if self.path == "/api/answer_quiz":
                    res = engine.answer_quiz(body)
                    self._send_json(200, res)
                    return

                if self.path == "/api/answer_paper":
                    res = engine.answer_paper(body)
                    self._send_json(200, res)
                    return

                if self.path == "/api/enter_quiz":
                    res = engine.enter_quiz(body)
                    self._send_json(200, res)
                    return

                if self.path == "/api/pick_next_point":
                    res = engine.pick_next_button_point(delay_sec=float(body.get("delay_sec") or 3.0))
                    self._send_json(200, res)
                    return

                if self.path == "/api/diagnostics":
                    res = engine.get_diagnostics()
                    self._send_json(200, res)
                    return

                if self.path == "/api/control":
                    action = str(body.get("action") or "").strip().lower()
                    if action == "show_overlay":
                        shown = overlay_mgr.show(get_base_url(), token)
                        self._send_json(200, {"ok": True, "message": "已打开桌面调试悬浮窗" if shown else "悬浮窗未启动", "status": engine.status_snapshot()})
                        return
                    if action == "hide_overlay":
                        overlay_mgr.hide()
                        self._send_json(200, {"ok": True, "message": "已隐藏桌面调试悬浮窗", "status": engine.status_snapshot()})
                        return
                    res = engine.control(action, body)
                    self._send_json(200, res)
                    return

                if self.path == "/api/alert":
                    kind = str(body.get("kind") or "error").strip().lower()
                    title = str(body.get("title") or ("dsh-courseskip 刷课完成" if kind == "completed" else "dsh-courseskip 异常提醒"))
                    msg = str(body.get("message") or "")
                    if kind == "completed":
                        engine.notifier.notify_completed(title, msg)
                    else:
                        engine.notifier.notify_error(title, msg)
                    self._send_json(200, {"ok": True, "kind": kind, "message": msg})
                    return

                if self.path == "/api/shutdown":
                    overlay_mgr.hide()
                    engine.stop(silent=True)
                    self._send_json(200, {"ok": True})
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return

                self._send_json(404, {"ok": False, "error": f"unknown route: {self.path}"})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": str(e)})

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="dsh-courseskip daemon")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()

    state_dir = os.environ.get("DSH_COURSESKIP_STATE") or os.path.join(os.path.expanduser("~"), ".dsh", "dsh-courseskip")
    os.makedirs(state_dir, exist_ok=True)
    try:
        default_config = json.loads(os.environ.get("DSH_COURSESKIP_CONFIG") or "{}")
    except Exception:
        default_config = {}

    token = secrets.token_hex(16)
    engine = CourseSkipEngine(state_dir=state_dir, default_config=default_config)
    overlay_mgr = OverlayManager()

    server_box: Dict[str, Any] = {}
    handler_cls = build_handler(
        engine=engine,
        overlay_mgr=overlay_mgr,
        token=token,
        get_base_url=lambda: f"http://{args.host}:{server_box['port']}",
    )
    server = ThreadingHTTPServer((args.host, args.port), handler_cls)
    server.daemon_threads = True
    port = server.server_address[1]
    server_box["port"] = port

    # 向 Node.js 宿主输出就绪协议行
    sys.stdout.write(json.dumps({"event": "ready", "port": port, "token": token}) + "\n")
    sys.stdout.flush()

    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        pass
    finally:
        overlay_mgr.hide()
        engine.stop(silent=True)
        server.server_close()


if __name__ == "__main__":
    main()
