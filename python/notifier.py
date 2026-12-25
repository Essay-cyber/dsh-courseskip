# -*- coding: utf-8 -*-
"""
Windows 置顶弹窗与自定义提示音效模块（零第三方依赖）。

- 使用标准库 wave + math 生成两段 WAV 提示音：
  1) alert_error.wav：异常/无法答题时的急促警示音；
  2) alert_completed.wav：刷课完成时的轻快上升和弦音。
- 通过 winsound 异步播放音效，并在独立后台线程弹出 Windows 置顶消息框，
  不会阻塞刷课引擎和 DSH 工具调用。
"""
from __future__ import annotations

import ctypes
import math
import os
import struct
import subprocess
import threading
import wave
from typing import List, Tuple

try:
    import winsound
except ImportError:
    winsound = None  # type: ignore

MB_OK = 0x00000000
MB_ICONWARNING = 0x00000030
MB_ICONINFORMATION = 0x00000040
MB_TOPMOST = 0x00040000
MB_SETFOREGROUND = 0x00010000


def _synthesize_wav(path: str, notes: List[Tuple[float, float]], sample_rate: int = 22050) -> str:
    """将 (频率Hz, 时长秒) 序列合成为单声道 16-bit PCM WAV 文件。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    frames = bytearray()
    for freq, duration in notes:
        n_samples = int(sample_rate * duration)
        fade = max(1, int(sample_rate * 0.015))
        for i in range(n_samples):
            if freq <= 0:
                val = 0
            else:
                amp = 0.42
                if i < fade:
                    amp *= i / fade
                elif i > n_samples - fade:
                    amp *= (n_samples - i) / fade
                sample = amp * math.sin(2.0 * math.pi * freq * (i / sample_rate))
                val = int(max(-32767, min(32767, sample * 32767)))
            frames.extend(struct.pack("<h", val))

    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


class Notifier:
    """支持异常警示与完成通知的弹窗+音效管理器。"""

    def __init__(self, state_dir: str) -> None:
        self.sound_dir = os.path.join(state_dir, "sounds")
        os.makedirs(self.sound_dir, exist_ok=True)
        self.error_wav = os.path.join(self.sound_dir, "alert_error.wav")
        self.completed_wav = os.path.join(self.sound_dir, "alert_completed.wav")
        self.security_wav = os.path.join(self.sound_dir, "alert_security.wav")
        self.quiet_mode: bool = False
        self.history: List[dict] = []
        self._ensure_sounds()

    def _ensure_sounds(self) -> None:
        if not os.path.exists(self.error_wav) or os.path.getsize(self.error_wav) < 100:
            # 急促警示双音（A5 -> E5 -> A5 -> E5）
            _synthesize_wav(
                self.error_wav,
                [(880.0, 0.14), (0.0, 0.05), (659.25, 0.14), (0.0, 0.06), (880.0, 0.18), (0.0, 0.05), (659.25, 0.22)],
            )
        if not os.path.exists(self.completed_wav) or os.path.getsize(self.completed_wav) < 100:
            # 轻快完成和弦（C5 -> E5 -> G5 -> C6）
            _synthesize_wav(
                self.completed_wav,
                [(523.25, 0.13), (659.25, 0.13), (783.99, 0.13), (1046.50, 0.32)],
            )
        if not os.path.exists(self.security_wav) or os.path.getsize(self.security_wav) < 100:
            # 安全核验专属强提示音：醒目三连高音警报循环两轮（C6 -> A5 -> C6），确保用户清晰听到
            _synthesize_wav(
                self.security_wav,
                [
                    (1046.50, 0.15), (0.0, 0.05), (880.0, 0.12), (0.0, 0.05), (1046.50, 0.20),
                    (0.0, 0.18),
                    (1046.50, 0.15), (0.0, 0.05), (880.0, 0.12), (0.0, 0.05), (1174.66, 0.28),
                ],
            )

    def _is_headless(self) -> bool:
        return os.environ.get("DSH_COURSESKIP_HEADLESS_ALERTS") == "1"

    def play_sound(self, kind: str, force: bool = False) -> None:
        if self._is_headless() or winsound is None:
            return
        if self.quiet_mode and not force:
            return
        if kind == "completed":
            wav_path = self.completed_wav
        elif kind == "security":
            wav_path = self.security_wav
        else:
            wav_path = self.error_wav

        if kind == "security":
            # 安全核验专属：独立线程稍延迟 180ms 后同步完整播放 WAV，彻底避免被同时弹出的 MessageBoxW 系统音掐断！
            def _security_audio_thread() -> None:
                import time as _t
                _t.sleep(0.18)
                played = False
                try:
                    if os.path.exists(wav_path):
                        winsound.PlaySound(wav_path, winsound.SND_FILENAME)
                        played = True
                except Exception:
                    played = False
                if not played:
                    try:
                        for freq in (1046, 880, 1046, 1175):
                            winsound.Beep(freq, 200)
                    except Exception:
                        try:
                            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                        except Exception:
                            pass

            threading.Thread(target=_security_audio_thread, name="courseskip-sec-sound", daemon=True).start()
            return

        try:
            if os.path.exists(wav_path):
                winsound.PlaySound(wav_path, winsound.SND_FILENAME | winsound.SND_ASYNC)
                return
        except Exception:
            pass
        try:
            winsound.MessageBeep(winsound.MB_ICONASTERISK if kind == "completed" else winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass

    def show_popup(self, title: str, message: str, kind: str = "error") -> None:
        if self._is_headless():
            return
        flags = MB_OK | MB_TOPMOST | MB_SETFOREGROUND | (MB_ICONINFORMATION if kind == "completed" else MB_ICONWARNING)

        def _popup_thread() -> None:
            try:
                ctypes.windll.user32.MessageBoxW(0, str(message), str(title), flags)
            except Exception:
                pass

        threading.Thread(target=_popup_thread, name="courseskip-popup", daemon=True).start()

    def notify_error(self, title: str, message: str) -> None:
        self.history.append({"kind": "error", "title": title, "message": message})
        self.play_sound("error")
        self.show_popup(title, message, kind="error")

    def notify_completed(self, title: str, message: str) -> None:
        self.history.append({"kind": "completed", "title": title, "message": message})
        self.play_sound("completed")
        self.show_popup(title, message, kind="completed")

    def notify_security_check(self, title: str, message: str) -> None:
        """安全核验/人机验证专属强提醒：强制播放警报音效（穿透免打扰）+ 置顶弹窗 + 系统气泡通知。"""
        self.history.append({"kind": "security_check", "title": title, "message": message})
        self.play_sound("security", force=True)
        self.show_popup(title, message, kind="error")
        self.notify_toast(title, message)

    def notify_toast(self, title: str, message: str) -> None:
        """发送不抢焦点的 Windows 右下角轻量系统气泡通知（0 第三方依赖）。"""
        self.history.append({"kind": "toast", "title": title, "message": message})
        if self._is_headless() or os.name != "nt":
            return

        def _toast_thread() -> None:
            try:
                safe_title = str(title or "dsh-courseskip").replace("\r", " ").replace("\n", " ")[:64].replace("'", "''")
                safe_msg = str(message or "").replace("\r", " ").replace("\n", " ")[:180].replace("'", "''")
                ps = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "Add-Type -AssemblyName System.Drawing; "
                    "$n = New-Object System.Windows.Forms.NotifyIcon; "
                    "$n.Icon = [System.Drawing.SystemIcons]::Information; "
                    "$n.Visible = $true; "
                    f"$n.ShowBalloonTip(3500, '{safe_title}', '{safe_msg}', [System.Windows.Forms.ToolTipIcon]::Info); "
                    "Start-Sleep -Milliseconds 4000; "
                    "$n.Dispose()"
                )
                creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.run(
                    ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                    timeout=10,
                    creationflags=creation,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass

        threading.Thread(target=_toast_thread, name="courseskip-toast", daemon=True).start()


ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class PowerGuard:
    """Windows 防自动睡眠锁与刷完自动锁屏/睡眠执行器。"""

    def __init__(self) -> None:
        self.active: bool = False

    def enable_prevent_sleep(self) -> bool:
        if os.name != "nt":
            return False
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            self.active = True
            return True
        except Exception:
            return False

    def disable_prevent_sleep(self) -> None:
        if not self.active or os.name != "nt":
            self.active = False
            return
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
        except Exception:
            pass
        self.active = False

    @staticmethod
    def execute_after_finish(action: str) -> str:
        act = str(action or "none").strip().lower()
        if act in ("", "none"):
            return "none"
        if os.environ.get("DSH_COURSESKIP_HEADLESS_ALERTS") == "1" or os.name != "nt":
            return f"simulated:{act}"
        try:
            if act == "lock":
                ctypes.windll.user32.LockWorkStation()
                return "lock"
            if act == "sleep":
                ctypes.windll.powrprof.SetSuspendState(0, 0, 0)
                return "sleep"
        except Exception:
            pass
        return f"failed:{act}"
