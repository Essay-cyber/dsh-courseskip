# -*- coding: utf-8 -*-
"""
dsh-courseskip 核心刷课状态机与时长计时器。

严格实现全部核心策略：
1. DurationTracker：记录当前视频时长 -> 实时倒计时 -> 计时结束后延迟 1~2 秒 ->
   显式删除上一个记录的时长 -> 切换下一个视频 -> 重复直到任务结束；
2. 习题检测与画面直映：发现题目立即暂停计时并截取画面，通过事件队列推送给 DSH 宿主；
3. 检查模式（Check Mode）：开启后强制 DeepSeek 经过 draft（初答）-> 二次复核 ->
   verified（最终提交）两阶段闭环；
4. 异常/无法答题与刷课完成自动触发置顶弹窗 + 提示音效。
"""
from __future__ import annotations

import json
import os
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple

from notifier import Notifier, PowerGuard
from profiles import (
    ProfileStore,
    QuizCacheStore,
    ReportWriter,
    build_diagnostic_report,
    check_latest_github_version_async,
    normalize_profile_key,
    read_plugin_version,
)
from web_backend import WebCDPBackend
from win32_backend import Win32DesktopBackend


@dataclass
class DurationTracker:
    """视频时长记录器：记录当前视频时长，倒计时结束后清除上一条记录。"""

    active: bool = False
    video_title: str = ""
    recorded_duration_sec: Optional[float] = None
    started_monotonic: Optional[float] = None
    paused_remaining_sec: Optional[float] = None
    cleared_count: int = 0
    last_cleared_duration_sec: Optional[float] = None

    def record(self, duration_sec: float, video_title: str = "") -> None:
        self.active = True
        self.video_title = video_title
        self.recorded_duration_sec = max(1.0, float(duration_sec))
        self.started_monotonic = time.monotonic()
        self.paused_remaining_sec = None

    def pause(self) -> None:
        if not self.active or self.paused_remaining_sec is not None:
            return
        self.paused_remaining_sec = self.remaining_sec()

    def resume(self) -> None:
        if not self.active or self.paused_remaining_sec is None:
            return
        rem = max(0.0, self.paused_remaining_sec)
        self.recorded_duration_sec = rem
        self.started_monotonic = time.monotonic()
        self.paused_remaining_sec = None

    def remaining_sec(self) -> float:
        if not self.active or self.recorded_duration_sec is None:
            return 0.0
        if self.paused_remaining_sec is not None:
            return max(0.0, self.paused_remaining_sec)
        elapsed = time.monotonic() - (self.started_monotonic or time.monotonic())
        return max(0.0, self.recorded_duration_sec - elapsed)

    def is_finished(self) -> bool:
        return self.active and self.paused_remaining_sec is None and self.remaining_sec() <= 0.05

    def clear_previous(self) -> Optional[float]:
        """计时结束并延迟后，显式删除上一个记录的时长。"""
        prev = self.recorded_duration_sec
        self.active = False
        self.recorded_duration_sec = None
        self.started_monotonic = None
        self.paused_remaining_sec = None
        if prev is not None:
            self.last_cleared_duration_sec = prev
            self.cleared_count += 1
        return prev

    def to_dict(self) -> Dict[str, Any]:
        return {
            "active": self.active,
            "video_title": self.video_title,
            "recorded_duration_sec": round(self.recorded_duration_sec, 2) if self.recorded_duration_sec is not None else None,
            "remaining_sec": round(self.remaining_sec(), 2) if self.active else None,
            "paused": self.paused_remaining_sec is not None,
            "cleared_count": self.cleared_count,
            "last_cleared_duration_sec": round(self.last_cleared_duration_sec, 2)
            if self.last_cleared_duration_sec is not None
            else None,
        }


class CourseSkipEngine:
    """支持网页端与原生桌面端的自主刷课核心引擎。"""

    def __init__(self, state_dir: str, default_config: Optional[Dict[str, Any]] = None) -> None:
        self.state_dir = state_dir
        self.shot_dir = os.path.join(state_dir, "frames")
        os.makedirs(self.shot_dir, exist_ok=True)

        cfg = default_config or {}
        self.check_mode: bool = bool(cfg.get("checkMode", True))
        self.post_video_delay_sec: float = float(cfg.get("postVideoDelaySec", 1.5))
        self.enable_alerts: bool = bool(cfg.get("enableAlerts", True))
        self.auto_mute: bool = bool(cfg.get("autoMute", False))
        self.quiet_mode: bool = bool(cfg.get("quietMode", False))
        self.skip_speech_tasks: bool = bool(cfg.get("skipSpeechTasks", True))
        self.skip_completed_units: bool = bool(cfg.get("skipCompletedUnits", True))
        self.retry_with_correct_answer: bool = bool(cfg.get("retryWithCorrectAnswer", False))
        self.text_first_quiz: bool = bool(cfg.get("textFirstQuiz", True))
        self.playback_rate: float = max(0.5, min(2.0, float(cfg.get("playbackRate", 1.0))))
        self.prevent_sleep: bool = bool(cfg.get("preventSleep", True))
        self.after_finish_action: str = str(cfg.get("afterFinishAction", "none")).lower()
        self.cdp_port: int = int(cfg.get("cdpPort", 9222))
        # 拟人节奏：随机化提交间隔、冷却时间与鼠标轨迹，降低高频自动化提交触发平台安全核验的概率
        self.humanize: bool = bool(cfg.get("humanize", True))
        self.submit_cooldown_min: float = max(0.0, float(cfg.get("submitCooldownMin", 15.0)))
        self.submit_cooldown_max: float = max(self.submit_cooldown_min, float(cfg.get("submitCooldownMax", 40.0)))
        self.submit_lead_min: float = max(0.0, float(cfg.get("submitLeadMin", 2.0)))
        self.submit_lead_max: float = max(self.submit_lead_min, float(cfg.get("submitLeadMax", 5.5)))

        self.plugin_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.current_version: str = read_plugin_version(self.plugin_root)
        self.latest_version: str = ""

        self.notifier = Notifier(state_dir=state_dir)
        self.notifier.quiet_mode = self.quiet_mode
        self.power_guard = PowerGuard()
        self.profile_store = ProfileStore(state_dir=state_dir)
        self.quiz_cache = QuizCacheStore(state_dir=state_dir)
        self.report_writer = ReportWriter(state_dir=state_dir)
        self.web_backend = WebCDPBackend(cdp_port=self.cdp_port)
        self.web_backend.humanize = self.humanize
        self.desktop_backend = Win32DesktopBackend()

        self._lock = threading.RLock()
        self._event_cond = threading.Condition(self._lock)
        self._pending_events: Deque[Dict[str, Any]] = deque(maxlen=32)
        self._logs: Deque[str] = deque(maxlen=200)

        self.state: str = "IDLE"  # IDLE | RUNNING | PAUSED | WAITING_QUIZ | PAUSED_NEED_USER | COMPLETED | STOPPED
        self.mode: str = ""  # "web" | "desktop"
        self.profile_key: str = ""
        self.target_label: str = ""
        self.current_video_title: str = ""
        self.max_videos: int = 0
        self.next_button_selector: str = ""
        self.next_button_point: Optional[Tuple[int, int]] = None
        self.next_shortcut: str = "PageDown"
        self.last_report_path: str = ""

        self.tracker = DurationTracker()
        self.videos_completed: int = 0
        self.quizzes_answered: int = 0
        self.quizzes_corrected: int = 0
        self.speech_skipped_count: int = 0
        self.cache_hits: int = 0
        self.last_error: str = ""
        self.pending_quiz: Optional[Dict[str, Any]] = None
        self._last_answered_sig: str = ""
        self._last_answered_at: float = 0.0
        self._last_submit_at: float = 0.0
        self._last_quiz_pushed_at: float = 0.0
        self._waiting_security_clear: bool = False

        self._stop_flag = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._shot_seq: int = 0

        # 后台静默检查 GitHub 新版本
        check_latest_github_version_async(self.current_version, self._on_latest_version_found)

    def _on_latest_version_found(self, ver: str) -> None:
        with self._lock:
            self.latest_version = ver
            self.log(f"检测到 GitHub 新版本 v{ver}（当前 v{self.current_version}），可双击 一键更新插件.bat 升级。")

    def _save_current_profile(self) -> None:
        if not self.profile_key:
            return
        self.profile_store.update(
            self.profile_key,
            {
                "check_mode": self.check_mode,
                "post_video_delay_sec": self.post_video_delay_sec,
                "auto_mute": self.auto_mute,
                "quiet_mode": self.quiet_mode,
                "text_first_quiz": self.text_first_quiz,
                "prevent_sleep": self.prevent_sleep,
                "next_button_selector": self.next_button_selector,
                "next_button_point": list(self.next_button_point) if self.next_button_point else None,
                "next_shortcut": self.next_shortcut,
            },
        )

    def log(self, message: str) -> None:
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {message}"
        with self._lock:
            self._logs.append(line)

    def get_logs(self, limit: int = 20) -> List[str]:
        with self._lock:
            return list(self._logs)[-max(1, int(limit)) :]

    def _next_shot_path(self, prefix: str = "frame") -> str:
        self._shot_seq += 1
        self._prune_old_shots(keep=30)
        return os.path.join(self.shot_dir, f"{prefix}-{int(time.time())}-{self._shot_seq}.jpg")

    def _prune_old_shots(self, keep: int = 30) -> None:
        try:
            files = [
                os.path.join(self.shot_dir, f)
                for f in os.listdir(self.shot_dir)
                if f.endswith((".png", ".jpg", ".jpeg"))
            ]
            if len(files) <= keep:
                return
            files.sort(key=lambda p: os.path.getmtime(p))
            for old in files[: len(files) - keep]:
                try:
                    os.remove(old)
                except OSError:
                    pass
        except Exception:
            pass

    def _push_event(self, event_type: str, payload: Optional[Dict[str, Any]] = None) -> None:
        item = {"event": event_type, "timestamp": time.time()}
        if payload:
            item.update(payload)
        with self._event_cond:
            self._pending_events.append(item)
            self._event_cond.notify_all()

    def status_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "state": self.state,
                "mode": self.mode,
                "profile_key": self.profile_key,
                "target_label": self.target_label,
                "current_video_title": self.current_video_title,
                "check_mode": self.check_mode,
                "post_video_delay_sec": self.post_video_delay_sec,
                "enable_alerts": self.enable_alerts,
                "auto_mute": self.auto_mute,
                "quiet_mode": self.quiet_mode,
                "current_version": self.current_version,
                "latest_version": self.latest_version,
                "last_report_path": self.last_report_path,
                "needs_manual_action": self.state == "PAUSED_NEED_USER",
                "next_button_point": list(self.next_button_point) if self.next_button_point else None,
                "videos_completed": self.videos_completed,
                "quizzes_answered": self.quizzes_answered,
                "quizzes_corrected": self.quizzes_corrected,
                "speech_skipped_count": self.speech_skipped_count,
                "cache_hits": self.cache_hits,
                "cache_size": self.quiz_cache.count(),
                "skip_speech_tasks": self.skip_speech_tasks,
                "retry_with_correct_answer": self.retry_with_correct_answer,
                "text_first_quiz": self.text_first_quiz,
                "playback_rate": self.playback_rate,
                "prevent_sleep": self.prevent_sleep,
                "max_videos": self.max_videos,
                "after_finish_action": self.after_finish_action,
                "reports_dir": self.report_writer.report_dir,
                "last_error": self.last_error,
                "duration_tracker": self.tracker.to_dict(),
                "pending_quiz": self.pending_quiz,
            }

    def list_targets(self, cdp_port: Optional[int] = None, keyword: str = "") -> Dict[str, Any]:
        port = int(cdp_port or self.cdp_port)
        web_tabs = WebCDPBackend.list_tabs(port, keyword=keyword)
        desktop_wins = Win32DesktopBackend.list_windows(keyword=keyword)
        return {
            "ok": True,
            "cdp_port": port,
            "web_targets": web_tabs,
            "desktop_targets": desktop_wins,
        }

    def start(self, opts: Dict[str, Any]) -> Dict[str, Any]:
        # 必须在获取 self._lock 之前停止旧工作线程，避免 worker.join() 与 _loop() 互锁
        self.stop(silent=True)
        with self._lock:
            mode = str(opts.get("mode") or "web").strip().lower()
            if mode not in ("web", "desktop"):
                return {"ok": False, "error": f"不支持的模式: {mode}，请传 'web' 或 'desktop'"}

            self.mode = mode
            if "check_mode" in opts:
                self.check_mode = bool(opts["check_mode"])
            if "post_video_delay_sec" in opts and opts["post_video_delay_sec"] is not None:
                self.post_video_delay_sec = max(0.2, min(10.0, float(opts["post_video_delay_sec"])))
            if "enable_alerts" in opts:
                self.enable_alerts = bool(opts["enable_alerts"])
            if "cdp_port" in opts and opts["cdp_port"] is not None:
                self.cdp_port = int(opts["cdp_port"])
                self.web_backend.cdp_port = self.cdp_port

            self.max_videos = max(0, int(opts.get("max_videos") or 0))
            self.next_button_selector = str(opts.get("next_button_selector") or "")
            pt = opts.get("next_button_point")
            self.next_button_point = (int(pt[0]), int(pt[1])) if isinstance(pt, list) and len(pt) == 2 else None
            self.next_shortcut = str(opts.get("next_shortcut") or "PageDown")

            self.videos_completed = 0
            self.quizzes_answered = 0
            self.quizzes_corrected = 0
            self.speech_skipped_count = 0
            self.cache_hits = 0
            self.last_error = ""
            self.last_report_path = ""
            self.pending_quiz = None
            self._last_answered_sig = ""
            self._last_answered_at = 0.0
            self._last_submit_at = 0.0
            self._last_quiz_pushed_at = 0.0
            self._waiting_security_clear = False
            if "humanize" in opts:
                self.humanize = bool(opts["humanize"])
            self.web_backend.humanize = self.humanize
            self.tracker = DurationTracker()
            self._pending_events.clear()

            # 绑定目标并自动加载该平台的历史记忆配置
            try:
                if mode == "web":
                    tab = self.web_backend.connect(
                        tab_id=str(opts.get("target_tab_id") or ""),
                        title_keyword=str(opts.get("target_title") or ""),
                    )
                    self.target_label = f"{tab.get('title') or tab.get('url')} (CDP:{self.cdp_port})"
                    self.current_video_title = tab.get("title") or ""
                    tab_url_lower = str(tab.get("url") or "").lower()
                    self.profile_key = normalize_profile_key("web", str(tab.get("url") or tab.get("title") or ""))
                    # 检测到 U 校园域名时自动启用“试做后按系统正确答案修改”与“跳过语音输入”
                    if "unipus.cn" in tab_url_lower:
                        if "retry_with_correct_answer" not in opts:
                            self.retry_with_correct_answer = True
                        if "skip_speech_tasks" not in opts:
                            self.skip_speech_tasks = True
                        self.log("检测到 U 校园（unipus.cn），已自动启用：语音输入跳过 + 试题试做按系统正确答案修正。")
                else:
                    win = self.desktop_backend.attach(
                        hwnd=int(opts.get("target_hwnd") or 0),
                        title_keyword=str(opts.get("target_title") or ""),
                    )
                    self.target_label = f"{win['title']} (HWND:{win['hwnd']})"
                    self.current_video_title = win["title"]
                    self.profile_key = normalize_profile_key("desktop", str(win["title"]))
            except Exception as e:
                self.state = "IDLE"
                self.last_error = str(e)
                return {"ok": False, "error": str(e)}

            saved = self.profile_store.get(self.profile_key)
            if saved:
                if "check_mode" not in opts and "check_mode" in saved:
                    self.check_mode = bool(saved["check_mode"])
                if "post_video_delay_sec" not in opts and "post_video_delay_sec" in saved:
                    self.post_video_delay_sec = float(saved["post_video_delay_sec"])
                if "auto_mute" not in opts and "auto_mute" in saved:
                    self.auto_mute = bool(saved["auto_mute"])
                if "quiet_mode" not in opts and "quiet_mode" in saved:
                    self.quiet_mode = bool(saved["quiet_mode"])
                    self.notifier.quiet_mode = self.quiet_mode
                if "text_first_quiz" not in opts and "text_first_quiz" in saved:
                    self.text_first_quiz = bool(saved["text_first_quiz"])
                if "prevent_sleep" not in opts and "prevent_sleep" in saved:
                    self.prevent_sleep = bool(saved["prevent_sleep"])
                if not self.next_button_selector and saved.get("next_button_selector"):
                    self.next_button_selector = str(saved["next_button_selector"])
                if self.next_button_point is None and isinstance(saved.get("next_button_point"), list) and len(saved["next_button_point"]) == 2:
                    self.next_button_point = (int(saved["next_button_point"][0]), int(saved["next_button_point"][1]))
                if "next_shortcut" not in opts and saved.get("next_shortcut"):
                    self.next_shortcut = str(saved["next_shortcut"])
                self.log(f"已自动加载平台记忆配置 [{self.profile_key}]")
            if "auto_mute" in opts:
                self.auto_mute = bool(opts["auto_mute"])
            if "quiet_mode" in opts:
                self.quiet_mode = bool(opts["quiet_mode"])
                self.notifier.quiet_mode = self.quiet_mode
            if "skip_speech_tasks" in opts:
                self.skip_speech_tasks = bool(opts["skip_speech_tasks"])
            if "retry_with_correct_answer" in opts:
                self.retry_with_correct_answer = bool(opts["retry_with_correct_answer"])
            if "text_first_quiz" in opts:
                self.text_first_quiz = bool(opts["text_first_quiz"])
            if "playback_rate" in opts and opts["playback_rate"] is not None:
                self.playback_rate = max(0.5, min(2.0, float(opts["playback_rate"])))
            if "prevent_sleep" in opts:
                self.prevent_sleep = bool(opts["prevent_sleep"])
            if "after_finish_action" in opts:
                act_after = str(opts["after_finish_action"] or "none").strip().lower()
                self.after_finish_action = act_after if act_after in ("none", "lock", "sleep") else "none"
            if self.prevent_sleep:
                self.power_guard.enable_prevent_sleep()
            if self.mode == "web" and hasattr(self.web_backend, "set_playback_rate") and abs(self.playback_rate - 1.0) > 0.02:
                try:
                    self.web_backend.set_playback_rate(self.playback_rate)
                except Exception:
                    pass
            if self.mode == "web" and hasattr(self.web_backend, "set_force_mute"):
                try:
                    self.web_backend.set_force_mute(self.auto_mute)
                except Exception:
                    pass
            self._save_current_profile()
            self.report_writer.reset(mode=self.mode, target_label=self.target_label)

            init_dur = opts.get("initial_duration_sec")
            if init_dur is not None and float(init_dur) > 0:
                self.tracker.record(float(init_dur), self.current_video_title)
                self.log(f"已记录初始视频时长：{float(init_dur):.1f}s")

            self.state = "RUNNING"
            self._stop_flag.clear()
            self.log(f"启动刷课 [{self.mode}] -> {self.target_label} | 检查模式={'开' if self.check_mode else '关'}")

            # 仅在桌面端且未传初始时长时捕获首帧（网页端 DOM 自动读时长，不浪费首帧视觉 Token）
            shot_path = None
            if self.mode == "desktop" and not (init_dur is not None and float(init_dur) > 0):
                try:
                    shot = self.capture_frame(reason="start")
                    shot_path = shot.get("screenshot_path")
                except Exception as e:
                    self.log(f"首帧捕获跳过：{e}")

            self._worker = threading.Thread(target=self._loop, name="courseskip-loop", daemon=True)
            self._worker.start()

            return {
                "ok": True,
                "status": self.status_snapshot(),
                "screenshot_path": shot_path,
            }

    def stop(self, silent: bool = False) -> Dict[str, Any]:
        self._stop_flag.set()
        with self._event_cond:
            self._event_cond.notify_all()
        worker = self._worker
        if worker and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=3.0)
        self._worker = None
        with self._lock:
            self.tracker.clear_previous()
            self.pending_quiz = None
            self._waiting_security_clear = False
            if not silent:
                self.state = "STOPPED"
                if (self.videos_completed > 0 or self.quizzes_answered > 0 or self.speech_skipped_count > 0) and not self.last_report_path:
                    rp = self.report_writer.write_markdown(status_label="手动停止")
                    if rp:
                        self.last_report_path = rp
                        self.log(f"已自动导出刷课复盘报告：{rp}")
                self.log("刷课任务已手动停止。")
            try:
                self.power_guard.disable_prevent_sleep()
                if hasattr(self.web_backend, "set_keepalive_active"):
                    self.web_backend.set_keepalive_active(False)
                self.web_backend.disconnect()
            except Exception:
                pass
        with self._event_cond:
            self._event_cond.notify_all()
        return {"ok": True, "status": self.status_snapshot()}

    def capture_frame(self, reason: str = "") -> Dict[str, Any]:
        with self._lock:
            mode = self.mode
        out_path = self._next_shot_path("shot")
        quiz_context = None
        if mode == "web":
            shot = self.web_backend.capture_screenshot(out_path)
            try:
                probed = self.web_backend.probe_state()
                if probed.get("quiz", {}).get("detected"):
                    quiz_context = probed["quiz"]
            except Exception:
                pass
        elif mode == "desktop":
            shot = self.desktop_backend.capture_screenshot(out_path)
        else:
            return {"ok": False, "error": "尚未绑定任何刷课目标，请先调用 courseskip_start"}

        self.log(f"捕获画面成功（{reason or 'manual'}，{shot.get('width')}x{shot.get('height')}）")
        return {
            "ok": True,
            "mode": mode,
            "screenshot_path": shot["path"],
            "width": shot.get("width", 0),
            "height": shot.get("height", 0),
            "was_minimized": shot.get("was_minimized", False),
            "quiz_context": quiz_context,
        }

    def set_duration(self, duration_sec: float, video_title: str = "") -> Dict[str, Any]:
        dur = float(duration_sec)
        if dur <= 0:
            return {"ok": False, "error": "视频时长必须大于 0 秒"}
        with self._lock:
            if video_title:
                self.current_video_title = video_title
            self.tracker.record(dur, self.current_video_title)
            if self.state == "PAUSED_NEED_USER":
                self.state = "RUNNING"
                self._waiting_security_clear = False
                self.last_error = ""
                if self.prevent_sleep:
                    self.power_guard.enable_prevent_sleep()
            self.log(f"已记录当前视频时长：{dur:.1f}s（标题：{self.current_video_title or '未命名'}）")
            return {"ok": True, "duration_sec": dur, "status": self.status_snapshot()}

    def wait_event(self, timeout_sec: float = 120.0) -> Dict[str, Any]:
        deadline = time.monotonic() + max(1.0, min(600.0, float(timeout_sec)))
        with self._event_cond:
            while not self._pending_events:
                # 防丢事件自愈：若引擎正停在 WAITING_QUIZ 且队列为空（例如上次连接中断导致 DSH 没收到截图），
                # 超过 8 秒未被作答时立即补发待答习题事件，避免在 300s 长等待中白等超时
                if (
                    self.state == "WAITING_QUIZ"
                    and self.pending_quiz
                    and not self.pending_quiz.get("draft_answer")
                    and (time.monotonic() - self._last_quiz_pushed_at) >= 8.0
                ):
                    pq = dict(self.pending_quiz)
                    self._last_quiz_pushed_at = time.monotonic()
                    event_name = "paper_detected" if pq.get("kind") == "paper" else "quiz_detected"
                    return {
                        "ok": True,
                        "event": event_name,
                        "timestamp": time.time(),
                        "screenshot_path": pq.get("screenshot_path") or "",
                        "quiz_context": pq.get("quiz_context"),
                        "paper_context": pq.get("paper_context"),
                        "quiz_entry": pq.get("quiz_entry"),
                        "status": self.status_snapshot(),
                    }
                if self._stop_flag.is_set():
                    return {"ok": True, "event": "stopped", "status": self.status_snapshot()}
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return {"ok": True, "event": "tick", "status": self.status_snapshot()}
                self._event_cond.wait(timeout=min(1.0, rem))
            ev = self._pending_events.popleft()
            ev["ok"] = True
            ev["status"] = self.status_snapshot()
            return ev

    # ---------- 拟人节奏：随机延迟 / 提交冷却 ----------
    def _pace(self, lo: float, hi: float) -> float:
        """按 humanize 开关休眠一段随机时长（可被 stop 中断），返回实际休眠秒数。"""
        if not self.humanize or self._stop_flag.is_set():
            return 0.0
        lo = max(0.0, float(lo))
        hi = max(lo, float(hi))
        delay = random.uniform(lo, hi)
        if delay > 0:
            self._stop_flag.wait(timeout=delay)
        return delay

    def _wait_submit_cooldown(self) -> float:
        """让相邻两次提交之间至少间隔一段随机冷却（可被 stop 立即中断）。"""
        if not self.humanize or self._last_submit_at <= 0.0 or self._stop_flag.is_set():
            return 0.0
        target = random.uniform(self.submit_cooldown_min, self.submit_cooldown_max)
        elapsed = time.monotonic() - self._last_submit_at
        wait = target - elapsed
        if wait <= 0:
            return 0.0
        self.log(f"[拟人节奏] 距上次提交 {elapsed:.1f} 秒，随机冷却 {wait:.1f} 秒后再提交...")
        self._stop_flag.wait(timeout=wait)
        return wait

    def answer_quiz(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        处理 DeepSeek 提交的题目答案，完整执行检查模式（Check Mode）二阶段复核逻辑。
        """
        with self._lock:
            if args.get("unanswerable"):
                reason = str(args.get("unanswerable_reason") or "DeepSeek 判定该题目无法回答，需要人工处理")
                self.state = "PAUSED_NEED_USER"
                self.last_error = reason
                self.tracker.pause()
                self.log(f"遇到无法回答的题目，已触发弹窗与音效提醒：{reason}")
                if self.enable_alerts:
                    self.notifier.notify_error("dsh-courseskip 需要人工协助", f"遇到无法回答的问题：\n{reason}")
                return {"ok": True, "unanswerable": True, "reason": reason, "status": self.status_snapshot()}

            stage = str(args.get("stage") or "draft").strip().lower()
            selected = list(args.get("selected_options") or [])
            text_answer = str(args.get("text_answer") or "")
            click_points = args.get("click_points") or []
            submit_point = args.get("submit_point")
            reasoning = str(args.get("reasoning") or "")
            self_check_notes = str(args.get("self_check_notes") or "")
            corrected = bool(args.get("corrected", False))

            # 检查模式：首轮 draft 不提交，返回题目截图并要求 DeepSeek 自主二次复核
            if self.check_mode and stage != "verified":
                draft = {
                    "selected_options": selected,
                    "text_answer": text_answer,
                    "click_points": click_points,
                    "submit_point": submit_point,
                    "reasoning": reasoning,
                }
                if self.pending_quiz is None:
                    self.pending_quiz = {}
                self.pending_quiz["draft_answer"] = draft
                self.log(f"【检查模式】已暂存初答 {selected or text_answer}，等待 DeepSeek 自主复核...")
                # 原题目截图已在上一轮对话上下文中，不再重复传图以节省视觉 Token
                return {
                    "ok": True,
                    "needs_check": True,
                    "draft_answer": draft,
                    "status": self.status_snapshot(),
                }

            # 快照必要字段后释放锁，再执行耗时的浏览器/桌面端点击与试做纠错等待，避免阻塞悬浮窗轮询
            cur_mode = self.mode
            retry_enabled = self.retry_with_correct_answer
            pq = dict(self.pending_quiz or {})
            already_retried = bool(pq.get("already_retried"))

        # 正式执行作答与提交（锁外执行）
        try:
            if cur_mode == "web":
                # 拟人节奏：先等冷却期，再停顿一小段随机时间才真正提交（若期间任务已停止则中止提交）
                self._wait_submit_cooldown()
                self._pace(self.submit_lead_min, self.submit_lead_max)
                if self._stop_flag.is_set():
                    return {"ok": False, "error": "刷课任务已停止，已取消本次答题提交", "status": self.status_snapshot()}
                submit_res = self.web_backend.submit_quiz_answer(selected_options=selected, text_answer=text_answer)
                if not submit_res.get("ok"):
                    raise RuntimeError("网页端未匹配到可点击的选项或提交按钮")

                # U 校园等平台支持：试做一次 -> 读取系统给出的正确答案 -> 自动点重做并按正确答案修改提交（每题最多触发 1 次防死循环）
                if retry_enabled and not already_retried and hasattr(self.web_backend, "probe_feedback_and_correct_answers"):
                    if self._stop_flag.wait(timeout=1.8):
                        return {"ok": True, "submitted_options": selected, "corrected": corrected, "status": self.status_snapshot()}
                    fb = self.web_backend.probe_feedback_and_correct_answers() or {}
                    if fb.get("all_correct"):
                        self.log("[试做核对] 本题首次提交已全对，无需修改。")
                    elif fb.get("has_redo_button"):
                        sys_opts = list(fb.get("correct_options") or [])
                        sys_texts = list(fb.get("correct_texts") or [])
                        if sys_opts or sys_texts:
                            self.log(
                                f"[试做纠错] 检测到系统正确答案（选项={sys_opts}，填空={sys_texts}），正在点击重做并按正确答案修改提交..."
                            )
                            redo_res = self.web_backend.click_redo_quiz() or {}
                            if redo_res.get("clicked"):
                                final_text_to_fill = " || ".join(sys_texts) if sys_texts else text_answer
                                res2 = self.web_backend.submit_quiz_answer(
                                    selected_options=sys_opts or selected,
                                    text_answer=final_text_to_fill,
                                )
                                if res2.get("ok"):
                                    selected = sys_opts or selected
                                    text_answer = final_text_to_fill
                                    corrected = True
                                    self_check_notes = (
                                        f"{self_check_notes} | " if self_check_notes else ""
                                    ) + "已按系统批改给出的正确答案自动重做并修改提交"
                                    self.log("[试做纠错] 已按系统正确答案修改并重新提交完成！")
                                    self.notifier.notify_toast("dsh-courseskip 试做纠错成功", "已按系统给出的正确答案自动重做并提交。")
                                else:
                                    self.log("[试做纠错] 重做后自动填入系统答案未完全命中，保留当前状态。")
                        else:
                            # 系统支持重做但答案样式复杂未能正则提取：截一张带系统正确答案的图交由 DeepSeek 照抄
                            shot_path = self._next_shot_path("quiz-system-answer")
                            shot = self.web_backend.capture_screenshot(shot_path)
                            self.web_backend.click_redo_quiz()
                            with self._lock:
                                self.pending_quiz = {
                                    "summary": "系统已给出正确答案并已点击重做，请直接照抄截图中系统显示的正确答案提交。",
                                    "screenshot_path": shot["path"],
                                    "already_retried": True,
                                }
                                self._last_quiz_pushed_at = time.monotonic()
                            self.log("[试做纠错] 系统已展示正确答案但格式较复杂，已截图并点击重做，推送给 DeepSeek 照抄修改...")
                            return {
                                "ok": True,
                                "needs_retry_from_screenshot": True,
                                "screenshot_path": shot["path"],
                                "status": self.status_snapshot(),
                            }
            elif cur_mode == "desktop":
                valid_points = [
                    (int(pt[0]), int(pt[1]))
                    for pt in click_points
                    if isinstance(pt, (list, tuple)) and len(pt) == 2
                ]
                valid_submit = (
                    (int(submit_point[0]), int(submit_point[1]))
                    if isinstance(submit_point, (list, tuple)) and len(submit_point) == 2
                    else None
                )
                if not valid_points and not text_answer and valid_submit is None:
                    return {
                        "ok": False,
                        "error": "桌面端答题必须提供至少一项有效操作（click_points 选项坐标、text_answer 文本或 submit_point 提交按钮坐标），请根据截图坐标重新提交。",
                    }
                for cx, cy in valid_points:
                    self.desktop_backend.click_client_point(cx, cy)
                    time.sleep(0.15)
                if text_answer and hasattr(self.desktop_backend, "send_text"):
                    self.desktop_backend.send_text(text_answer)
                    time.sleep(0.1)
                if valid_submit is not None:
                    self.desktop_backend.click_client_point(valid_submit[0], valid_submit[1])
            else:
                raise RuntimeError("当前未绑定刷课目标")
        except Exception as e:
            self._trigger_exception(f"自动答题提交失败：{e}")
            return {"ok": False, "error": str(e)}

        if cur_mode == "web":
            self._last_submit_at = time.monotonic()
            self.log("[拟人节奏] 已记录本次提交时间，用于下一次提交的随机冷却。")

        with self._lock:
            self.quizzes_answered += 1
            if corrected:
                self.quizzes_corrected += 1
            self.report_writer.record_quiz(
                summary=str(pq.get("summary") or ""),
                draft=pq.get("draft_answer"),
                final_options=selected,
                final_text=text_answer,
                corrected=corrected,
                self_check_notes=self_check_notes,
                screenshot_path=pq.get("screenshot_path"),
            )
            self.log(
                f"已完成答题并提交：{selected or text_answer}"
                + (f"（检查模式已纠错：{self_check_notes}）" if corrected else (f"（复核通过：{self_check_notes}）" if self_check_notes else ""))
            )
            self._last_answered_sig = str(pq.get("quiz_sig") or pq.get("summary") or "")
            self._last_answered_at = time.monotonic()
            # 写入本地题库缓存（下次遇到同题 0 Token 秒答）
            raw_q_text = str((pq.get("quiz_context") or {}).get("text_preview") or pq.get("summary") or "")
            if raw_q_text and (selected or text_answer):
                self.quiz_cache.save(
                    question_text=raw_q_text,
                    selected_options=selected,
                    text_answer=text_answer,
                    source="unipus_corrected" if corrected else "deepseek",
                )
            self.pending_quiz = None

        # 给页面留出 1.2 秒动画/关闭弹窗时间（锁外等待，可被 stop 中断），避免刚提交完又把同一题检测一遍
        if self._stop_flag.wait(timeout=1.2):
            return {
                "ok": True,
                "submitted_options": selected,
                "corrected": corrected,
                "status": self.status_snapshot(),
            }
        # 交卷后立刻检查是否触发了安全核验弹窗（如雨课堂提交后弹出的轨迹核验）
        if cur_mode == "web":
            try:
                post_probe = self.web_backend.probe_state(auto_mute=self.auto_mute) or {}
                post_sec = post_probe.get("security_check") or {}
                if post_sec.get("detected"):
                    self._trigger_security_check(str(post_sec.get("reason") or "提交答案后弹出安全核验"))
                    return {
                        "ok": True,
                        "submitted_options": selected,
                        "corrected": corrected,
                        "security_check": True,
                        "status": self.status_snapshot(),
                    }
            except Exception:
                pass
        with self._lock:
            if not self._stop_flag.is_set() and self.state not in ("STOPPED", "PAUSED", "PAUSED_NEED_USER", "COMPLETED"):
                self.state = "RUNNING"
                self.tracker.resume()
                if self.mode == "web" and hasattr(self.web_backend, "set_keepalive_active"):
                    self.web_backend.set_keepalive_active(True)
            return {
                "ok": True,
                "submitted_options": selected,
                "corrected": corrected,
                "status": self.status_snapshot(),
            }

    def answer_paper(self, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """整卷（同页多题）作答：一次提交全部题目，检查模式 draft→verified，校验通过后自动交卷。"""
        args = args or {}
        with self._lock:
            cur_mode = self.mode
            pq = dict(self.pending_quiz or {})
            paper_ctx = pq.get("paper_context") or (pq.get("quiz_context") or {}).get("paper") or {}
            questions = list(paper_ctx.get("questions") or [])
            quiz_sig = str(pq.get("quiz_sig") or "")
            summary = str(pq.get("summary") or "整卷自动答题")
            if args.get("unanswerable"):
                reason = str(args.get("unanswerable_reason") or "DeepSeek 判定整卷无法作答，需要人工处理")
                self.state = "PAUSED_NEED_USER"
                self.last_error = reason
                self.tracker.pause()
                self.log(f"整卷无法自动作答，已触发弹窗与音效提醒：{reason}")
                if self.enable_alerts:
                    self.notifier.notify_error("dsh-courseskip 需要人工协助", f"整卷无法作答：\n{reason}")
                return {"ok": True, "unanswerable": True, "reason": reason, "status": self.status_snapshot()}
            if cur_mode != "web":
                return {"ok": False, "error": "整卷自动答题目前仅支持网页端（web）模式。"}
            if not questions:
                return {"ok": False, "error": "当前没有待作答的整卷上下文；请等待 paper_detected 事件后再调用。"}
            if not hasattr(self.web_backend, "submit_whole_paper"):
                return {"ok": False, "error": "当前网页后端不支持整卷填写/交卷。"}

            stage = str(args.get("stage") or "verified").strip().lower()
            raw_answers = args.get("answers")
            items: List[Any] = []
            if isinstance(raw_answers, list):
                items = raw_answers
            elif isinstance(raw_answers, dict):
                for key, value in raw_answers.items():
                    if isinstance(value, dict):
                        item = dict(value)
                        item.setdefault("index", key)
                    elif isinstance(value, list):
                        item = {"index": key, "selected_options": value}
                    else:
                        item = {"index": key, "text_answer": value}
                    items.append(item)
            by_index = {int(q.get("index")): q for q in questions if q.get("index") is not None}
            normalized: List[Dict[str, Any]] = []
            errors: List[str] = []
            for item in items:
                if not isinstance(item, dict):
                    errors.append("answers 中有非对象项")
                    continue
                raw_idx = item.get("index", item.get("question_index", item.get("question_number")))
                try:
                    idx = int(raw_idx)
                except Exception:
                    errors.append(f"答案缺少有效题号 index：{str(item)[:60]}")
                    continue
                q = by_index.get(idx)
                if q is None:
                    errors.append(f"第{idx}题不在本卷中（本卷题号 {min(by_index) if by_index else '-'}~{max(by_index) if by_index else '-'}）")
                    continue
                if any(x["index"] == idx for x in normalized):
                    errors.append(f"第{idx}题重复作答")
                    continue
                raw_sel = item.get("selected_options")
                if raw_sel is None:
                    sel: List[str] = []
                elif isinstance(raw_sel, list):
                    sel = [str(x).strip() for x in raw_sel if str(x).strip()]
                else:
                    sel = [str(raw_sel).strip()] if str(raw_sel).strip() else []
                txt = str(item.get("text_answer") or "").strip()
                qtype = str(q.get("type") or "")
                if len(q.get("options") or []) >= 2:
                    if not sel:
                        errors.append(f"第{idx}题（{qtype}）是选择题，缺少 selected_options")
                    if qtype in ("single", "judge") and len(sel) > 1:
                        errors.append(f"第{idx}题是{qtype}，只能选 1 项，收到 {len(sel)} 项")
                else:
                    if not txt:
                        errors.append(f"第{idx}题是填空/文本题，缺少 text_answer")
                    blanks = int(q.get("blanks") or 0)
                    parts = [p.strip() for p in txt.split("||")] if txt else []
                    if blanks > 0 and len(parts) > blanks:
                        errors.append(f"第{idx}题页面只有 {blanks} 个空，答案给了 {len(parts)} 个（多空请用 || 分隔）")
                normalized.append({
                    "index": idx,
                    "selected_options": sel,
                    "text_answer": txt,
                    "reasoning": str(item.get("reasoning") or ""),
                })
            missing = [idx for idx in sorted(by_index) if not any(x["index"] == idx for x in normalized)]
            if missing:
                errors.append("以下题目还没有答案：" + "、".join(str(x) for x in missing) + "（整卷必须逐题给出，不能只交一部分）")
            if errors:
                return {
                    "ok": False,
                    "needs_answers": True,
                    "error": "整卷答案不完整或不合法：" + "；".join(errors)[:1600],
                    "missing_indices": missing,
                    "question_count": len(questions),
                    "status": self.status_snapshot(),
                }
            normalized.sort(key=lambda x: x["index"])
            reasoning = str(args.get("reasoning") or "")
            self_check_notes = str(args.get("self_check_notes") or "")
            draft_record = {
                "answers": normalized,
                "reasoning": reasoning,
                "self_check_notes": self_check_notes,
            }
            if self.check_mode and stage != "verified":
                if self.pending_quiz is None:
                    self.pending_quiz = {}
                self.pending_quiz["draft_answer"] = draft_record
                self.log(f"【检查模式·整卷】已暂存 {len(normalized)} 题初答，等待 DeepSeek 复核后以 stage=verified 一次性提交...")
                return {
                    "ok": True,
                    "needs_check": True,
                    "draft_answer": draft_record,
                    "question_count": len(normalized),
                    "status": self.status_snapshot(),
                }

            old_answers = list((pq.get("draft_answer") or {}).get("answers") or [])
            changed_indices: List[int] = []
            if old_answers:
                for item in normalized:
                    old = next((x for x in old_answers if x.get("index") == item["index"]), None)
                    if old is None or old.get("selected_options") != item["selected_options"] or old.get("text_answer") != item["text_answer"]:
                        changed_indices.append(item["index"])
            corrected = bool(args.get("corrected", False)) or bool(changed_indices)
            notes = self_check_notes or ("整卷复核完成" if self.check_mode else "")
            if changed_indices:
                notes = (notes + " | " if notes else "") + "复核修正题号：" + "、".join(str(x) for x in changed_indices)
            payload = [
                {"index": x["index"], "selected_options": x["selected_options"], "text_answer": x["text_answer"]}
                for x in normalized
            ]
            backend = self.web_backend

        # 锁外执行：填写、回读校验、点交卷、确认交卷
        self._wait_submit_cooldown()
        if self._stop_flag.is_set():
            return {"ok": False, "error": "刷课任务已停止，已取消整卷提交", "status": self.status_snapshot()}
        try:
            submit_res = backend.submit_whole_paper(payload, submit=True) or {}
        except Exception as e:
            self.log(f"整卷自动填写/交卷异常：{e}")
            return {"ok": False, "error": f"整卷自动填写/交卷异常：{e}", "status": self.status_snapshot()}
        if not submit_res.get("ok"):
            if submit_res.get("security_check"):
                self._trigger_security_check(str(submit_res.get("security_reason") or "整卷交卷后弹出安全核验"))
                return {
                    "ok": False,
                    "security_check": True,
                    "stage": "security_check",
                    "error": submit_res.get("error") or "交卷后弹出安全核验",
                    "applied": submit_res.get("applied") or [],
                    "confirm_clicks": submit_res.get("confirm_clicks") or [],
                    "status": self.status_snapshot(),
                }
            tip = str(submit_res.get("error") or "未知原因")
            applied = submit_res.get("applied") or []
            self.log(f"整卷未能完成交卷（{submit_res.get('stage') or '-'}）：{tip}")
            return {
                "ok": False,
                "error": tip,
                "stage": submit_res.get("stage"),
                "applied": applied,
                "confirm_clicks": submit_res.get("confirm_clicks") or [],
                "status": self.status_snapshot(),
            }

        self._last_submit_at = time.monotonic()
        self.log("[拟人节奏] 整卷已交，记录提交时间，下一次提交将随机冷却。")
        with self._lock:
            n = len(normalized)
            self.quizzes_answered += n
            if corrected:
                self.quizzes_corrected += max(1, len(changed_indices)) if changed_indices else 1
            final_opts = [
                f"第{x['index']}题:" + ("".join(x["selected_options"]) if x["selected_options"] else "")
                for x in normalized
            ]
            final_text = json.dumps(payload, ensure_ascii=False)
            self.report_writer.record_quiz(
                summary=summary,
                draft=pq.get("draft_answer"),
                final_options=final_opts,
                final_text=final_text,
                corrected=corrected,
                self_check_notes=notes,
                screenshot_path=pq.get("screenshot_path"),
            )
            self.log(
                f"整卷已自动填写并交卷：共 {n} 题，已确认【{submit_res.get('clicked_label') or '交卷'}】"
                f"{'（含确认框：' + '/'.join(submit_res.get('confirm_clicks') or []) + '）' if submit_res.get('confirm_clicks') else ''}"
                + (f"，复核修正 {len(changed_indices)} 题" if changed_indices else "")
                + "。"
            )
            self._last_answered_sig = quiz_sig or summary
            self._last_answered_at = time.monotonic()
            self.pending_quiz = None
            self.last_error = ""

        self._stop_flag.wait(timeout=0.8)
        with self._lock:
            if not self._stop_flag.is_set() and self.state not in ("STOPPED", "PAUSED", "PAUSED_NEED_USER", "COMPLETED"):
                self.state = "RUNNING"
                self.tracker.resume()
                if self.mode == "web" and hasattr(self.web_backend, "set_keepalive_active"):
                    self.web_backend.set_keepalive_active(True)
            return {
                "ok": True,
                "submitted": True,
                "paper": True,
                "question_count": len(normalized),
                "corrected": corrected,
                "corrected_indices": changed_indices,
                "applied": submit_res.get("applied") or [],
                "clicked_label": submit_res.get("clicked_label"),
                "confirm_clicks": submit_res.get("confirm_clicks") or [],
                "url_after": submit_res.get("url_after"),
                "self_check_notes": notes,
                "status": self.status_snapshot(),
            }

    def enter_quiz(self, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """替 DeepSeek 点击答题入口页的【开始答题】按钮，进入后再由刷课循环按检查模式推题。"""
        args = args or {}
        with self._lock:
            cur_mode = self.mode
            state_before = self.state
            btn = str(args.get("button_text") or "").strip()
            pq = dict(self.pending_quiz or {})
            if not btn:
                btn = str((pq.get("quiz_entry") or {}).get("button_text") or pq.get("button_text") or "")
            auto_mute = self.auto_mute
            playback_rate = self.playback_rate
        if cur_mode != "web":
            return {"ok": False, "error": "当前仅网页端支持自动点击答题入口按钮，桌面端请根据截图坐标人工/调用控制指令处理。"}
        if not hasattr(self.web_backend, "click_quiz_entry"):
            return {"ok": False, "error": "当前网页后端不支持点击答题入口按钮。"}
        try:
            def list_page_ids() -> set:
                return {str(t.get("id") or "") for t in WebCDPBackend.list_tabs(self.cdp_port)}

            def find_new_tabs(before_ids: set) -> List[Dict[str, Any]]:
                fresh: List[Dict[str, Any]] = []
                for t in WebCDPBackend.list_tabs(self.cdp_port):
                    tid = str(t.get("id") or "")
                    url = str(t.get("url") or "")
                    if not tid or tid in before_ids or url.startswith(("edge://", "chrome://", "about:", "devtools://")):
                        continue
                    fresh.append(t)
                # 优先考试/测验相关页，其次按浏览器返回顺序
                fresh.sort(key=lambda t: 0 if any(k in (str(t.get("url") or "") + " " + str(t.get("title") or "")).lower() for k in ("exam", "quiz", "paper", "test", "考试", "测验")) else 1)
                return fresh

            def adopt_new_tab(tab: Dict[str, Any]) -> Dict[str, Any]:
                tid = str(tab.get("id") or "")
                connected = self.web_backend.connect(tab_id=tid) or tab
                new_title = str(connected.get("title") or connected.get("url") or tid)
                with self._lock:
                    self.target_label = f"{new_title} (CDP:{self.cdp_port})"
                    self.current_video_title = new_title
                self.log(f"入口点击打开了新标签页「{new_title}」，已自动切换绑定并继续进入答题（{str(connected.get('url') or '')[:120]}）。")
                return {
                    "id": tid,
                    "title": str(connected.get("title") or ""),
                    "url": str(connected.get("url") or ""),
                }

            before_ids = list_page_ids()
            res = self.web_backend.click_quiz_entry(button_text=btn) or {}
            if not res.get("clicked"):
                return {"ok": False, "error": str(res.get("reason") or "未找到可点击的答题入口按钮"), "click_result": res, "status": self.status_snapshot()}
            first_label = str(res.get("label") or btn)
            self.log(f"已自行点击答题入口按钮【{first_label}】进入作答（{res.get('click_method') or 'mouse'}）。")
            clicked_labels: List[str] = [first_label]
            gate_clicked: List[str] = []
            adopted_tabs: List[Dict[str, Any]] = []
            quiz_now: Dict[str, Any] = {}
            entry_now: Dict[str, Any] = {}

            # 雨课堂等平台点击入口后会 window.open 一个考试系统新标签，原标签永远停在封面；
            # 新标签还可能先弹“考试限时…开始计时”的确认层，需要自动跟随并点【开始】。
            fresh = find_new_tabs(before_ids)
            if fresh:
                adopted_tabs.append(adopt_new_tab(fresh[0]))
            opened_new_tab = bool(adopted_tabs)
            for step in range(9):
                if self._stop_flag.wait(timeout=0.75 if step else 0.35):
                    break
                probed: Dict[str, Any] = {}
                try:
                    probed = self.web_backend.probe_state(auto_mute=auto_mute, playback_rate=playback_rate) or {}
                except Exception as probe_err:
                    self.log(f"点击入口后探测题目状态失败（第 {step + 1} 次，将在刷课循环中继续重试）：{probe_err}")
                    if opened_new_tab or gate_clicked:
                        continue
                    break
                quiz_now = probed.get("quiz") or {}
                entry_now = probed.get("quiz_entry") or {}
                if quiz_now.get("detected"):
                    break
                if entry_now.get("detected"):
                    gate_btn = str(entry_now.get("button_text") or "").strip()
                    can_confirm = bool(entry_now.get("is_confirm_gate") or opened_new_tab)
                    if gate_btn and can_confirm and gate_btn not in clicked_labels:
                        gate_before = list_page_ids()
                        gate_res = self.web_backend.click_quiz_entry(button_text=gate_btn) or {}
                        clicked_labels.append(gate_btn)
                        if not gate_res.get("clicked"):
                            self.log(f"自动点击确认按钮【{gate_btn}】失败：{gate_res.get('reason') or '未找到按钮'}")
                            break
                        gate_clicked.append(str(gate_res.get("label") or gate_btn))
                        self.log(f"已自动点击新标签页的考试确认按钮【{gate_clicked[-1]}】，等待试卷加载...")
                        gate_fresh = find_new_tabs(gate_before)
                        if gate_fresh:
                            adopted_tabs.append(adopt_new_tab(gate_fresh[0]))
                            opened_new_tab = True
                        continue
                    break
                if opened_new_tab or gate_clicked:
                    continue
                break
            with self._lock:
                self.pending_quiz = None
                self._last_quiz_pushed_at = 0.0
                if not self._stop_flag.is_set() and self.state not in ("STOPPED", "PAUSED", "PAUSED_NEED_USER", "COMPLETED"):
                    self.state = "RUNNING"
                    self.tracker.resume()
                    if hasattr(self.web_backend, "set_keepalive_active"):
                        try:
                            self.web_backend.set_keepalive_active(True)
                        except Exception:
                            pass
            self.log(
                "入口点击后已进入题目页，等待刷课循环推送题目..."
                if quiz_now.get("detected")
                else ("入口点击后页面仍显示入口按钮，可能还有确认对话框或页面加载较慢。" if entry_now.get("detected") else "已点击入口按钮，等待刷课循环继续探测页面...")
            )
            return {
                "ok": True,
                "clicked": True,
                "label": res.get("label") or btn,
                "gate_clicked": gate_clicked,
                "new_tab": adopted_tabs[0] if adopted_tabs else None,
                "quiz_detected": bool(quiz_now.get("detected")),
                "quiz_context": quiz_now if quiz_now.get("detected") else None,
                "still_entry": bool(entry_now.get("detected")),
                "rect": res.get("rect"),
                "status": self.status_snapshot(),
            }
        except Exception as e:
            return {"ok": False, "error": f"点击答题入口失败：{e}", "status": self.status_snapshot()}

    def control(self, action: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = payload or {}
        act = str(action or "").strip().lower()
        # stop、next_video 与 switch_web_tab 涉及线程 join、网络重连或页面切集等待，必须在锁外执行避免阻塞悬浮窗轮询或互锁
        if act == "stop":
            self.stop(silent=False)
            return {"ok": True, "message": "已停止刷课", "status": self.status_snapshot()}

        if act == "switch_web_tab":
            tab_id = str(payload.get("tab_id") or "").strip()
            title_kw = str(payload.get("title_keyword") or "").strip()
            try:
                tab = self.web_backend.connect(tab_id=tab_id, title_keyword=title_kw)
            except Exception as e:
                return {"ok": False, "error": f"切换标签页失败：{e}"}
            with self._lock:
                auto_mute = self.auto_mute
                playback_rate = self.playback_rate
                tab_url = str(tab.get("url") or "")
                self.mode = "web"
                self.target_label = f"{tab.get('title') or tab_url} (CDP:{self.cdp_port})"
                self.current_video_title = tab.get("title") or ""
                self.profile_key = normalize_profile_key("web", tab_url or self.current_video_title)
                self.tracker.clear_previous()
                self.pending_quiz = None
                self.last_error = ""
                self._waiting_security_clear = False
                self._last_answered_sig = ""
                self._last_quiz_pushed_at = 0.0
                self.retry_with_correct_answer = "unipus.cn" in tab_url.lower()
                if self.state in ("IDLE", "STOPPED", "COMPLETED", "PAUSED_NEED_USER", "WAITING_QUIZ"):
                    self.state = "RUNNING"
                    self._stop_flag.clear()
                    if self._worker is None or not self._worker.is_alive():
                        self._worker = threading.Thread(target=self._loop, name="courseskip-loop", daemon=True)
                        self._worker.start()
                if self.prevent_sleep:
                    self.power_guard.enable_prevent_sleep()
                new_title = self.current_video_title
            try:
                if hasattr(self.web_backend, "set_force_mute"):
                    self.web_backend.set_force_mute(auto_mute)
                if hasattr(self.web_backend, "set_playback_rate") and abs(playback_rate - 1.0) > 0.02:
                    self.web_backend.set_playback_rate(playback_rate)
            except Exception:
                pass
            self.log(f"[热切页] 已无缝切换至标签页：{new_title}（0 Token）")
            return {"ok": True, "message": f"已切换到 {new_title}", "status": self.status_snapshot()}

        if act == "next_video":
            with self._lock:
                prev = self.tracker.clear_previous()
                mode = self.mode
                st = self.state
            self.log(f"手动切换下一节（已删除上一个时长记录：{prev}s）")
            if mode == "web":
                before_id = self._current_web_identity()
                tried: List[str] = []
                ok_next = False
                for attempt in range(4):
                    res = self._switch_next_video_detail(skip_strategies=tried)
                    if not res.get("clicked"):
                        break
                    via = str(res.get("via") or f"strategy_{attempt}")
                    if via in tried:
                        break
                    self.log(f"手动切集尝试（策略={via}，目标={res.get('text') or '图标按钮'}）")
                    if self._wait_web_switched(before_id, wait_steps=3):
                        ok_next = True
                        break
                    rect = res.get("rect")
                    if isinstance(rect, dict) and hasattr(self.web_backend, "dispatch_mouse_click"):
                        cx, cy = rect.get("x", 0), rect.get("y", 0)
                        if cx and cy:
                            self.web_backend.dispatch_mouse_click(cx, cy)
                            if self._wait_web_switched(before_id, wait_steps=3):
                                ok_next = True
                                break
                    tried.append(via)
                if ok_next and hasattr(self.web_backend, "ensure_playing"):
                    try:
                        self.web_backend.ensure_playing()
                    except Exception:
                        pass
            else:
                ok_next = self._switch_next_video()
            if ok_next and st in ("WAITING_QUIZ", "PAUSED_NEED_USER"):
                with self._lock:
                    self.state = "RUNNING"
                    self.pending_quiz = None
                    self.last_error = ""
                    self._waiting_security_clear = False
                    self._last_answered_sig = ""
                    self._last_quiz_pushed_at = 0.0
                    self.tracker.resume()
                    if self.prevent_sleep:
                        self.power_guard.enable_prevent_sleep()
                    if self.mode == "web" and hasattr(self.web_backend, "set_keepalive_active"):
                        try:
                            self.web_backend.set_keepalive_active(True)
                        except Exception:
                            pass
                self.log("切集成功，已自动解除等待状态并恢复扫描下一节。")
            elif ok_next and st in ("STOPPED", "PAUSED", "COMPLETED"):
                self.log("提示：当前处于停止/暂停状态，仅执行了单次切集。")
            return {
                "ok": ok_next,
                "message": "已切换到下一个视频" if ok_next else "未找到下一个视频或点击后页面未切换",
                "status": self.status_snapshot(),
            }

        with self._lock:
            if act == "pause":
                if self.state == "RUNNING":
                    self.state = "PAUSED"
                    self.tracker.pause()
                    self.power_guard.disable_prevent_sleep()
                    if self.mode == "web" and hasattr(self.web_backend, "set_keepalive_active"):
                        self.web_backend.set_keepalive_active(False)
                    self.log("已暂停刷课与视频计时。")
                return {"ok": True, "message": "已暂停", "status": self.status_snapshot()}

            if act == "resume":
                if self.state in ("PAUSED", "PAUSED_NEED_USER", "WAITING_QUIZ"):
                    self.state = "RUNNING"
                    self.last_error = ""
                    self.pending_quiz = None
                    self._waiting_security_clear = False
                    self.tracker.resume()
                    if not self._stop_flag.is_set() and (self._worker is None or not self._worker.is_alive()):
                        self._worker = threading.Thread(target=self._loop, name="courseskip-loop", daemon=True)
                        self._worker.start()
                    if self.prevent_sleep:
                        self.power_guard.enable_prevent_sleep()
                    if self.mode == "web" and hasattr(self.web_backend, "set_keepalive_active"):
                        self.web_backend.set_keepalive_active(True)
                    self.log("已恢复刷课与视频计时。")
                return {"ok": True, "message": "已恢复", "status": self.status_snapshot()}

            if act == "set_check_mode":
                self.check_mode = bool(payload.get("value", not self.check_mode))
                self._save_current_profile()
                self.log(f"检查模式已{'开启' if self.check_mode else '关闭'}")
                return {"ok": True, "message": f"检查模式={'开' if self.check_mode else '关'}", "status": self.status_snapshot()}

            if act == "set_delay":
                raw_delay = payload.get("delay_sec")
                try:
                    val = float(1.5 if raw_delay is None or str(raw_delay).strip() == "" else raw_delay)
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"无效的切集延迟数值: {raw_delay}"}
                self.post_video_delay_sec = max(0.2, min(10.0, val))
                self._save_current_profile()
                self.log(f"视频结束后切集延迟已调整为 {self.post_video_delay_sec:.1f} 秒")
                return {"ok": True, "message": f"延迟已设为 {self.post_video_delay_sec:.1f}s", "status": self.status_snapshot()}

            if act == "set_auto_mute":
                self.auto_mute = bool(payload.get("value", not self.auto_mute))
                self._save_current_profile()
                if self.mode == "web" and hasattr(self.web_backend, "set_force_mute"):
                    try:
                        self.web_backend.set_force_mute(self.auto_mute)
                    except Exception:
                        pass
                self.log(f"网页强制静音（彻底切断音频）已{'开启' if self.auto_mute else '关闭'}")
                return {"ok": True, "message": f"自动静音={'开' if self.auto_mute else '关'}", "status": self.status_snapshot()}

            if act == "set_quiet_mode":
                self.quiet_mode = bool(payload.get("value", not self.quiet_mode))
                self.notifier.quiet_mode = self.quiet_mode
                self._save_current_profile()
                self.log(f"免打扰模式（仅弹窗不响铃）已{'开启' if self.quiet_mode else '关闭'}")
                return {"ok": True, "message": f"免打扰={'开' if self.quiet_mode else '关'}", "status": self.status_snapshot()}

            if act == "export_report":
                report_path = self.report_writer.write_markdown(status_label="手动导出")
                if report_path:
                    self.last_report_path = report_path
                    self.log(f"已导出复盘报告：{report_path}")
                    return {"ok": True, "message": f"报告已导出：{report_path}", "report_path": report_path, "status": self.status_snapshot()}
                return {"ok": False, "error": "当前任务尚无视频或答题记录可导出"}

            if act == "resume_after_manual":
                if self.state not in ("PAUSED_NEED_USER", "PAUSED", "WAITING_QUIZ") or self._stop_flag.is_set():
                    return {"ok": False, "error": f"当前状态为 {self.state}，请先启动刷课任务后再恢复", "status": self.status_snapshot()}
                self.last_error = ""
                self.pending_quiz = None
                self._waiting_security_clear = False
                self.state = "RUNNING"
                self.tracker.resume()
                if self._worker is None or not self._worker.is_alive():
                    self._worker = threading.Thread(target=self._loop, name="courseskip-loop", daemon=True)
                    self._worker.start()
                if self.prevent_sleep:
                    self.power_guard.enable_prevent_sleep()
                if self.mode == "web" and hasattr(self.web_backend, "set_keepalive_active"):
                    self.web_backend.set_keepalive_active(True)
                self.log("用户已确认人工处理完成，继续自动刷课。")
                return {"ok": True, "message": "已继续刷课", "status": self.status_snapshot()}

            if act == "set_playback_rate":
                raw_rate = payload.get("rate")
                try:
                    rate = max(0.5, min(2.0, float(1.0 if raw_rate is None or str(raw_rate).strip() == "" else raw_rate)))
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"无效的倍速数值: {raw_rate}"}
                self.playback_rate = round(rate, 2)
                if self.mode == "web" and hasattr(self.web_backend, "set_playback_rate"):
                    try:
                        self.web_backend.set_playback_rate(self.playback_rate)
                    except Exception:
                        pass
                self.log(f"网页播放倍速已设为 {self.playback_rate:.2f}x")
                return {"ok": True, "message": f"倍速={self.playback_rate:.2f}x", "status": self.status_snapshot()}

            if act == "set_text_first_quiz":
                self.text_first_quiz = bool(payload.get("value", not self.text_first_quiz))
                self._save_current_profile()
                self.log(f"纯文本优先省流答题已{'开启' if self.text_first_quiz else '关闭'}")
                return {"ok": True, "message": f"纯文本省流={'开' if self.text_first_quiz else '关'}", "status": self.status_snapshot()}

            if act == "set_prevent_sleep":
                self.prevent_sleep = bool(payload.get("value", not self.prevent_sleep))
                self._save_current_profile()
                if self.prevent_sleep and self.state == "RUNNING":
                    self.power_guard.enable_prevent_sleep()
                else:
                    self.power_guard.disable_prevent_sleep()
                self.log(f"防电脑自动睡眠锁已{'开启' if self.prevent_sleep else '关闭'}")
                return {"ok": True, "message": f"防睡眠={'开' if self.prevent_sleep else '关'}", "status": self.status_snapshot()}

            if act == "set_max_videos":
                raw_max = payload.get("max_videos")
                try:
                    self.max_videos = max(0, int(0 if raw_max is None or str(raw_max).strip() == "" else raw_max))
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"无效的刷课上限数值: {raw_max}"}
                self.log(f"刷课上限已设为：{self.max_videos} 节（0 表示不限）")
                return {"ok": True, "message": f"上限={self.max_videos}", "status": self.status_snapshot()}

            if act == "set_after_finish":
                af = str(payload.get("after_finish") or "none").strip().lower()
                if af not in ("none", "lock", "sleep"):
                    return {"ok": False, "error": f"不支持的刷完动作: {af}"}
                self.after_finish_action = af
                label_map = {"none": "无动作", "lock": "自动锁屏", "sleep": "自动睡眠"}
                self.log(f"刷完后动作已设为：{label_map[af]}")
                return {"ok": True, "message": f"刷完动作={label_map[af]}", "status": self.status_snapshot()}

            if act == "open_reports_dir":
                # 先自动静默导出最新复盘（如有记录），消除并发竞态
                rp = self.report_writer.write_markdown(status_label="实时查看")
                if rp:
                    self.last_report_path = rp
                target_open = self.last_report_path if (self.last_report_path and os.path.exists(self.last_report_path)) else self.report_writer.report_dir
                try:
                    if os.name == "nt" and os.environ.get("DSH_COURSESKIP_HEADLESS_ALERTS") != "1":
                        os.startfile(target_open)  # type: ignore[attr-defined]
                    return {"ok": True, "message": f"已打开：{target_open}", "path": target_open, "status": self.status_snapshot()}
                except Exception as e:
                    return {"ok": False, "error": f"打开复盘目录失败：{e}"}

            if act == "test_alert":
                kind = str(payload.get("alert_kind") or "error")
                if kind == "completed":
                    self.notifier.notify_completed("dsh-courseskip 测试通知", "这是刷课完成弹窗与音效测试。")
                else:
                    self.notifier.notify_error("dsh-courseskip 测试警示", "这是异常/无法答题弹窗与警示音效测试。")
                return {"ok": True, "message": f"已触发 {kind} 提醒测试", "status": self.status_snapshot()}

            return {"ok": False, "error": f"未知控制指令: {act}"}

    def _trigger_exception(self, message: str) -> None:
        with self._lock:
            self.state = "PAUSED_NEED_USER"
            self.last_error = message
            self.tracker.pause()
            if self.mode == "web" and hasattr(self.web_backend, "set_keepalive_active"):
                self.web_backend.set_keepalive_active(False)
            self.log(f"异常暂停：{message}")
        if self.enable_alerts:
            self.notifier.notify_error("dsh-courseskip 刷课异常", message)
        self._push_event("exception", {"message": message})

    def _trigger_security_check(self, reason: str) -> None:
        """检测到安全核验/人机验证弹窗：立刻暂停并强制播放有声警报 + 置顶弹窗提醒用户手动完成。"""
        msg = f"检测到页面弹出安全核验/人机验证（{reason}），已自动暂停！请亲自完成安全核验后，在悬浮窗点击「人工处理完毕，继续」。"
        with self._lock:
            self.state = "PAUSED_NEED_USER"
            self.last_error = msg
            self.pending_quiz = None
            self._last_answered_sig = ""
            self._last_answered_at = 0.0
            self._waiting_security_clear = True
            self.tracker.pause()
            self.power_guard.disable_prevent_sleep()
            if self.mode == "web" and hasattr(self.web_backend, "set_keepalive_active"):
                try:
                    self.web_backend.set_keepalive_active(False)
                except Exception:
                    pass
            self.log(f"[安全核验拦截] {msg}")
        # 安全核验强制发声提醒（即使开启免打扰模式也必须响铃 + 弹窗）
        self.notifier.notify_security_check("dsh-courseskip 请完成安全核验！", msg)
        self._push_event("exception", {"message": msg, "security_check": True, "reason": reason})

    def pick_next_button_point(self, delay_sec: float = 3.0) -> Dict[str, Any]:
        """桌面端 3 秒拾取“下一集”按钮相对窗口物理坐标，并自动保存到平台记忆配置。"""
        if self.mode != "desktop" or not self.desktop_backend.hwnd:
            return {"ok": False, "error": "请先以桌面端模式启动并绑定目标窗口，再拾取下一集按钮坐标。"}
        self.log(f"请在 {delay_sec:.0f} 秒内将鼠标移到“下一集”按钮上...")
        try:
            x, y = self.desktop_backend.pick_cursor_relative_point(delay_sec=delay_sec)
        except Exception as e:
            return {"ok": False, "error": str(e)}
        with self._lock:
            self.next_button_point = (x, y)
            self._save_current_profile()
            self.log(f"已拾取并保存下一集按钮坐标：({x}, {y})")
            return {"ok": True, "point": [x, y], "status": self.status_snapshot()}

    def get_diagnostics(self) -> Dict[str, Any]:
        report = build_diagnostic_report(self, self.plugin_root)
        return {"ok": True, "report": report, "status": self.status_snapshot()}

    def _trigger_completed(self) -> None:
        with self._lock:
            self.state = "COMPLETED"
            self.tracker.clear_previous()
            self.power_guard.disable_prevent_sleep()
            after_act = self.after_finish_action
            report_path = self.report_writer.write_markdown(status_label="全部完成")
            if report_path:
                self.last_report_path = report_path
            summary = (
                f"全部课程视频已刷完！\n"
                f"共观看视频：{self.videos_completed} 个\n"
                f"共自动答题：{self.quizzes_answered} 题（纠错 {self.quizzes_corrected} 次｜本地缓存秒答 {self.cache_hits} 题）"
                + (f"\n跳过语音/口语：{self.speech_skipped_count} 节" if self.speech_skipped_count else "")
                + (f"\n复盘报告：{report_path}" if report_path else "")
            )
            self.log(summary.replace("\n", " | "))
        if self.enable_alerts:
            self.notifier.notify_completed("dsh-courseskip 刷课完成", summary)
        self._push_event("completed", {"message": summary, "report_path": self.last_report_path})
        if after_act in ("lock", "sleep"):
            self.log(f"已配置刷完后执行 [{after_act}]，将在 3 秒后执行...")
            def _delayed_power() -> None:
                time.sleep(3.0)
                PowerGuard.execute_after_finish(after_act)
            threading.Thread(target=_delayed_power, name="courseskip-after-finish", daemon=True).start()

    def _switch_next_video_detail(self, skip_strategies: Optional[List[str]] = None) -> Dict[str, Any]:
        try:
            if self.mode == "web":
                try:
                    return self.web_backend.click_next_video(self.next_button_selector, skip_strategies=skip_strategies) or {}
                except TypeError:
                    return self.web_backend.click_next_video(self.next_button_selector) or {}
            if self.mode == "desktop":
                return self.desktop_backend.next_video(self.next_button_point, self.next_shortcut) or {}
            return {"clicked": False}
        except Exception as e:
            self.log(f"切换下一个视频失败：{e}")
            return {"clicked": False, "error": str(e)}

    def _switch_next_video(self) -> bool:
        return bool(self._switch_next_video_detail().get("clicked"))

    def _current_web_identity(self) -> Tuple[str, str, str]:
        try:
            probed = self.web_backend.probe_state() or {}
            video = probed.get("video") or {}
            return (
                str(probed.get("url") or ""),
                str(video.get("src") or ""),
                str(probed.get("title") or ""),
            )
        except Exception:
            return ("", "", "")

    def _wait_web_switched(self, before_id: Tuple[str, str, str], wait_steps: int = 6) -> bool:
        for _ in range(wait_steps):
            if self._stop_flag.wait(timeout=0.5):
                return False
            try:
                probed = self.web_backend.probe_state(auto_mute=self.auto_mute) or {}
            except Exception:
                probed = {}
            video = probed.get("video") or {}
            after_id = (
                str(probed.get("url") or ""),
                str(video.get("src") or ""),
                str(probed.get("title") or ""),
            )
            if after_id != before_id:
                return True
            # 兼容同 URL/同 blob src 内部切换流：视频从结尾回落到开头且未结束
            cur_t = float(video.get("currentTime") or 0.0)
            dur = float(video.get("duration") or 0.0)
            if video.get("found") and dur > 5.0 and not video.get("ended") and cur_t < 4.0:
                return True
        return False

    def _switch_web_next_multi(
        self,
        before_id: Tuple[str, str, str],
        max_attempts: int = 4,
    ) -> Tuple[bool, bool, List[str]]:
        """网页端统一多策略切集（含 CDP 真实鼠标点击兜底），返回 (switched_ok, any_clicked, tried_strategies)。"""
        tried: List[str] = []
        any_clicked = False
        for attempt in range(max_attempts):
            if self._stop_flag.is_set():
                return False, any_clicked, tried
            res = self._switch_next_video_detail(skip_strategies=tried)
            if not res.get("clicked"):
                break
            any_clicked = True
            via = str(res.get("via") or f"strategy_{attempt}")
            if via in tried:
                break
            if self._wait_web_switched(before_id, wait_steps=4):
                return True, any_clicked, tried
            rect = res.get("rect")
            if isinstance(rect, dict) and hasattr(self.web_backend, "dispatch_mouse_click"):
                cx, cy = rect.get("x", 0), rect.get("y", 0)
                if cx and cy:
                    self.web_backend.dispatch_mouse_click(cx, cy)
                    if self._wait_web_switched(before_id, wait_steps=3):
                        return True, any_clicked, tried
            tried.append(via)
        return False, any_clicked, tried

    def _handle_video_finished(self) -> None:
        """
        核心策略 1：计时结束后延迟 1~2 秒 -> 删除上一个记录的时长 -> 切换下一个视频。
        带多策略渐进切换、CDP 硬件级点击兜底与页面切换结果校验，防止切集点空或重复计数。
        """
        delay = self.post_video_delay_sec
        self.log(f"当前视频计时结束，等待 {delay:.1f} 秒后清除时长记录并切换下一集...")
        if self._stop_flag.wait(timeout=delay):
            return

        before_id = self._current_web_identity() if self.mode == "web" else ("", "", "")

        with self._lock:
            prev_dur = self.tracker.clear_previous()
            self.videos_completed += 1
            self.report_writer.record_video(self.current_video_title, prev_dur)
            self.log(f"已删除上一个视频时长记录（{prev_dur}s），累计完成 {self.videos_completed} 个视频。")
            if self.videos_completed > 0 and self.videos_completed % 5 == 0:
                self.notifier.notify_toast(
                    "dsh-courseskip 进度里程碑",
                    f"已完成 {self.videos_completed} 节视频，自动答题 {self.quizzes_answered} 题（缓存秒答 {self.cache_hits} 题）。",
                )
            if self.max_videos > 0 and self.videos_completed >= self.max_videos:
                self._trigger_completed()
                return

        if self.mode == "web":
            tried_strategies: List[str] = []
            any_clicked = False
            switched_ok = False

            for attempt in range(4):
                if self._stop_flag.is_set():
                    return
                res = self._switch_next_video_detail(skip_strategies=tried_strategies)
                if not res.get("clicked"):
                    if attempt == 0 and not tried_strategies:
                        self.log("未立即找到下一集按钮，等待 2 秒后重试...")
                        if self._stop_flag.wait(timeout=2.0):
                            return
                        continue
                    break

                via = str(res.get("via") or f"strategy_{attempt}")
                if via in tried_strategies:
                    break
                any_clicked = True
                txt = str(res.get("text") or "")
                self.log(f"已触发切集尝试（策略={via}，目标={txt or '图标按钮'}），校验页面切换...")

                if self._wait_web_switched(before_id, wait_steps=4):
                    switched_ok = True
                    break

                # DOM .click() 未触发切换时，若拿到元素坐标则补发一次 CDP 真实硬件鼠标点击
                rect = res.get("rect")
                if isinstance(rect, dict) and hasattr(self.web_backend, "dispatch_mouse_click"):
                    cx, cy = rect.get("x", 0), rect.get("y", 0)
                    if cx and cy:
                        self.log(f"DOM 点击未引发切换，补发 CDP 真实坐标点击 ({cx}, {cy})...")
                        self.web_backend.dispatch_mouse_click(cx, cy)
                        if self._wait_web_switched(before_id, wait_steps=3):
                            switched_ok = True
                            break

                # 该策略未能切换，记录并顺位尝试下一种切集策略
                tried_strategies.append(via)
                self.log(f"策略 {via} 点击后页面未变化，自动尝试下一种切集策略...")

            if switched_ok:
                self.log("已确认切换到下一集，主动确保新视频起播与最小化保活...")
                try:
                    if hasattr(self.web_backend, "enable_background_keepalive"):
                        self.web_backend.enable_background_keepalive(active=True)
                    if hasattr(self.web_backend, "set_force_mute"):
                        self.web_backend.set_force_mute(self.auto_mute)
                    if hasattr(self.web_backend, "set_playback_rate") and abs(self.playback_rate - 1.0) > 0.02:
                        self.web_backend.set_playback_rate(self.playback_rate)
                    if hasattr(self.web_backend, "ensure_playing"):
                        self.web_backend.ensure_playing()
                except Exception:
                    pass
                return

            if not any_clicked:
                has_unfinished = False
                try:
                    probed_end = self.web_backend.probe_state() or {}
                    has_unfinished = bool(probed_end.get("has_unfinished_hint"))
                except Exception:
                    pass
                if has_unfinished:
                    self._trigger_exception(
                        "页面显示课程尚未 100% 完成，但未找到下一集按钮（可能下一章节被折叠或需手动切换），已暂停并提醒。"
                    )
                else:
                    self._trigger_completed()
                return

            # 所有候选策略点击后页面均未变化：回滚本次虚增计数并提醒用户
            with self._lock:
                self.videos_completed = max(0, self.videos_completed - 1)
            self._trigger_exception(
                f"已依次尝试 {len(tried_strategies)} 种切集策略（{', '.join(tried_strategies)}），但页面均未切换，已暂停以防重复计数。"
            )
            return

        # 桌面端切集逻辑
        switched = False
        for attempt in range(3):
            if self._stop_flag.is_set():
                return
            switched = self._switch_next_video()
            if switched:
                break
            if attempt < 2:
                self.log(f"未立即找到下一集按钮，等待 2 秒后重试（第 {attempt + 1}/3 次）...")
                if self._stop_flag.wait(timeout=2.0):
                    return

        if not switched:
            self._trigger_completed()
            return

        self.log("已触发切换下一个视频，等待新视频加载...")
        if self._stop_flag.wait(timeout=2.0):
            return

    def _loop(self) -> None:
        need_duration_notified = False
        last_video_time: Optional[float] = None
        last_video_url: str = ""
        stagnant_ticks = 0
        no_video_ticks = 0
        last_speech_url: str = ""
        last_readonly_url: str = ""
        last_done_quiz_sig: str = ""
        done_quiz_tried: List[str] = []
        done_quiz_rounds: int = 0
        done_quiz_retry_at: float = 0.0
        ans_switch_fails: int = 0
        last_completed_unit_url: str = ""
        consecutive_completed_skips: int = 0
        initial_web_url: str = ""
        desktop_probe_ticks = 0
        desktop_last_thumb: Optional[bytes] = None
        consecutive_errors = 0
        security_recheck_ticks = 0

        while not self._stop_flag.is_set():
            if self._stop_flag.wait(timeout=1.0):
                break
            with self._lock:
                st = self.state
                mode = self.mode
                waiting_sec = self._waiting_security_clear

            if st == "PAUSED_NEED_USER" and waiting_sec and mode == "web":
                # 用户手动完成安全核验后，自动每 2 秒静默检测弹窗是否已消失，消失则自动无缝恢复刷课
                security_recheck_ticks += 1
                if security_recheck_ticks >= 2:
                    security_recheck_ticks = 0
                    try:
                        re_probed = self.web_backend.probe_state(auto_mute=self.auto_mute) or {}
                        re_sec = re_probed.get("security_check") or {}
                        if not re_sec.get("detected"):
                            with self._lock:
                                if self.state == "PAUSED_NEED_USER" and self._waiting_security_clear:
                                    self._waiting_security_clear = False
                                    self.last_error = ""
                                    self.state = "RUNNING"
                                    self.tracker.resume()
                                    if self.prevent_sleep:
                                        self.power_guard.enable_prevent_sleep()
                                    if hasattr(self.web_backend, "set_keepalive_active"):
                                        try:
                                            self.web_backend.set_keepalive_active(True)
                                        except Exception:
                                            pass
                            self.log("[安全核验已通过] 检测到安全核验弹窗已消失，已自动恢复刷课！")
                            self.notifier.notify_toast("dsh-courseskip 已自动恢复", "检测到安全核验已通过，继续自动刷课。")
                    except Exception:
                        pass
                continue

            if st == "WAITING_QUIZ" and mode == "web":
                # 即使在等待答题期间，也每 2 秒巡检是否突然弹出安全核验弹窗，防止漏报不响铃
                security_recheck_ticks += 1
                if security_recheck_ticks >= 2:
                    security_recheck_ticks = 0
                    try:
                        wq_probed = self.web_backend.probe_state(auto_mute=self.auto_mute) or {}
                        wq_sec = wq_probed.get("security_check") or {}
                        if wq_sec.get("detected"):
                            self._trigger_security_check(str(wq_sec.get("reason") or "等待答题期间弹出安全核验"))
                    except Exception:
                        pass
                continue

            if st != "RUNNING":
                stagnant_ticks = 0
                no_video_ticks = 0
                security_recheck_ticks = 0
                continue

            try:
                if mode == "web":
                    try:
                        probed = self.web_backend.probe_state(auto_mute=self.auto_mute, playback_rate=self.playback_rate)
                    except TypeError:
                        probed = self.web_backend.probe_state(auto_mute=self.auto_mute)
                    consecutive_errors = 0
                    title = probed.get("title") or self.current_video_title
                    page_url = str(probed.get("url") or "")
                    quiz = probed.get("quiz") or {}
                    video = probed.get("video") or {}

                    # 0. 如果切到了新页面/新 URL，重置防卡死计数与旧视频记录
                    if page_url and not initial_web_url:
                        initial_web_url = page_url
                    if page_url and last_video_url and page_url != last_video_url:
                        last_video_time = None
                        stagnant_ticks = 0
                        ans_switch_fails = 0
                        with self._lock:
                            if self.tracker.active:
                                self.tracker.clear_previous()
                    if page_url:
                        last_video_url = page_url

                    # 0.1 最高优先级：检测安全核验/人机验证弹窗，立即暂停并强制响铃+弹窗通知用户手动完成
                    sec_check = probed.get("security_check") or {}
                    if sec_check.get("detected"):
                        stagnant_ticks = 0
                        no_video_ticks = 0
                        self._trigger_security_check(str(sec_check.get("reason") or "请完成安全核验"))
                        continue

                    # 0.3 自动跳过切集后落到的“已完成”旧视频（不跳过用户刚启动所在的起始页，最多连跳 15 节防循环）
                    if (
                        self.skip_completed_units
                        and probed.get("unit_completed")
                        and video.get("found")
                        and page_url
                        and page_url != initial_web_url
                        and page_url != last_completed_unit_url
                        and consecutive_completed_skips < 15
                    ):
                        last_completed_unit_url = page_url
                        consecutive_completed_skips += 1
                        self.log(f"[已完成跳过] 检测到「{title}」已标记为「已完成」，0 Token 自动跳向下一未完成节（连续第 {consecutive_completed_skips} 节）...")
                        before_id = (page_url, str(video.get("src") or ""), title)
                        done_ok, any_done_clicked, _ = self._switch_web_next_multi(before_id, max_attempts=4)
                        if done_ok:
                            continue
                        if not any_done_clicked and not probed.get("has_unfinished_hint"):
                            self._trigger_completed()
                            continue
                    elif video.get("found") and not probed.get("unit_completed"):
                        consecutive_completed_skips = 0

                    # 0.5 优先检测需要语音输入/口语录音的任务页（如 U 校园口语题）：直接记录日志并自动跳过
                    speech_task = probed.get("speech_task") or {}
                    if self.skip_speech_tasks and speech_task.get("detected"):
                        speech_key = f"{page_url}|{title}"
                        if speech_key != last_speech_url:
                            last_speech_url = speech_key
                            reason = str(speech_task.get("reason") or "需要语音输入/录音")
                            with self._lock:
                                self.speech_skipped_count += 1
                                self.report_writer.record_skipped_speech(title=title, url=page_url, reason=reason)
                            self.log(f"[语音输入跳过] 检测到需要语音输入/录音的页面「{title}」（{reason}），已记录日志并自动跳过至下一节...")
                            before_id = (page_url, str(video.get("src") or ""), title)
                            skipped_ok, _, _ = self._switch_web_next_multi(before_id, max_attempts=4)
                            if skipped_ok:
                                self.log("[语音输入跳过] 已成功跳过语音任务并进入下一节。")
                                self.notifier.notify_toast("dsh-courseskip 跳过语音任务", f"已自动跳过「{title[:30]}」并记入复盘报告。")
                            else:
                                self._trigger_exception(
                                    f"检测到语音输入任务「{title}」，已记录跳过日志，但未能自动切到下一节，请手动点击下一节后继续。"
                                )
                            continue

                    # 0.8 检测考试/测验/作业入口页（如“考生须知 / 考试限时 / 开始答题”封面页）：绝不误判为视频或卡死
                    quiz_entry = probed.get("quiz_entry") or {}
                    if quiz_entry.get("detected"):
                        stagnant_ticks = 0
                        no_video_ticks = 0
                        btn_txt = str(quiz_entry.get("button_text") or "开始答题")
                        is_timed = bool(quiz_entry.get("is_timed_exam"))
                        entry_sig = f"{page_url}|{btn_txt}"
                        # 同一个入口页正在等待模型点击时不要每个 tick 重复推送
                        if (
                            self.state == "WAITING_QUIZ"
                            and self.pending_quiz
                            and self.pending_quiz.get("kind") == "quiz_entry"
                            and self.pending_quiz.get("entry_sig") == entry_sig
                        ):
                            continue
                        shot_path = self._next_shot_path("quiz-entry")
                        captured_path = ""
                        try:
                            shot = self.web_backend.capture_screenshot(shot_path)
                            captured_path = str(shot.get("path") or "")
                        except Exception:
                            pass
                        entry_payload = {
                            "detected": True,
                            "is_timed_exam": is_timed,
                            "is_confirm_gate": bool(quiz_entry.get("is_confirm_gate")),
                            "button_text": btn_txt,
                            "title": title,
                        }
                        if hasattr(self.web_backend, "set_keepalive_active"):
                            try:
                                self.web_backend.set_keepalive_active(False)
                            except Exception:
                                pass
                        with self._lock:
                            self.state = "WAITING_QUIZ"
                            self.tracker.pause()
                            self.pending_quiz = {
                                "kind": "quiz_entry",
                                "entry_sig": entry_sig,
                                "summary": (
                                    f"检测到{'限时' if is_timed else ''}答题入口页「{title}」（含【{btn_txt}】按钮）。"
                                    f"请直接调用 courseskip_enter_quiz(button_text=\"{btn_txt}\") 自行点击进入答题，不要停下等用户确认；"
                                    "进入后插件会自动推送题目并按检查模式 draft→verified 作答复核。"
                                ),
                                "screenshot_path": captured_path,
                                "button_text": btn_txt,
                                "quiz_entry": entry_payload,
                            }
                            self._last_quiz_pushed_at = time.monotonic()
                        self.log(
                            f"检测到{'限时考试/测验' if is_timed else '测验/作业'}入口页「{title}」（按钮：{btn_txt}），"
                            "已暂停并推送提示词给 DeepSeek 自行点击进入。"
                        )
                        self._push_event("quiz_detected", {"screenshot_path": captured_path, "quiz_entry": entry_payload})
                        continue

                    # 0.9 检测已完成/已交卷的只读习题回顾页：0 Token 自动跳过至下一节，绝不误判为新题死循环
                    completed_readonly = probed.get("completed_readonly") or {}
                    if completed_readonly.get("detected"):
                        ro_key = f"{page_url}|{title}"
                        if ro_key != last_readonly_url:
                            last_readonly_url = ro_key
                            self.log(f"[已完成题页跳过] 「{title}」为已交卷只读回顾页，0 Token 自动切换下一节...")
                            before_id = (page_url, str(video.get("src") or ""), title)
                            ro_ok, any_ro_clicked, _ = self._switch_web_next_multi(before_id, max_attempts=4)
                            if not ro_ok:
                                if not any_ro_clicked and not probed.get("has_unfinished_hint"):
                                    self._trigger_completed()
                                else:
                                    self._trigger_exception(
                                        f"当前页「{title}」为已完成只读习题页，但未能自动切到下一节，请手动点击下一节后继续。"
                                    )
                            continue

                    # 1. 优先检查是否弹出习题
                    if quiz.get("detected"):
                        # 1.0a 已提交并显示批改结果的习题页：平台作业常保留可点击的选项与“已提交/本题得分”回显，
                        # 仅凭 disabled 状态无法识别。此处按回显文本判定为已完成，自动切到下一节，避免重复作答。
                        qstate_text = str(quiz.get("text_preview") or "")
                        quiz_already_submitted = (
                            ("已提交" in qstate_text or "提交成功" in qstate_text)
                            and ("本题得分" in qstate_text or "我的答案" in qstate_text or "正确答案" in qstate_text)
                        )
                        if quiz_already_submitted and not video.get("found"):
                            done_sig = f"{page_url}|{title}"
                            if done_sig != last_done_quiz_sig:
                                last_done_quiz_sig = done_sig
                                done_quiz_tried = []
                                done_quiz_rounds = 0
                                done_quiz_retry_at = 0.0
                            if time.monotonic() >= done_quiz_retry_at:
                                if len(done_quiz_tried) >= 6:
                                    done_quiz_rounds += 1
                                    if done_quiz_rounds >= 2:
                                        done_quiz_tried = []
                                        done_quiz_rounds = 0
                                        if not probed.get("has_unfinished_hint"):
                                            self._trigger_completed()
                                        else:
                                            self._trigger_exception(
                                                f"当前已提交习题页「{title}」多轮尝试切集均未跳转，请手动切换下一节后继续。"
                                            )
                                        continue
                                    done_quiz_tried = []
                                    done_quiz_retry_at = time.monotonic() + 2.0
                                    self.log("[已提交习题跳过] 本轮切集策略暂未生效，稍后自动重试...")
                                else:
                                    if not done_quiz_tried:
                                        self.log(f"[已提交习题跳过] 「{title}」已显示提交成功/得分批改，自动切换到下一节...")
                                    before_done_id = (page_url, str(video.get("src") or ""), title)
                                    switched = self._switch_next_video_detail(skip_strategies=done_quiz_tried)
                                    via_done = str(switched.get("via") or f"strategy_{len(done_quiz_tried)}")
                                    if switched.get("clicked") and via_done not in done_quiz_tried:
                                        done_quiz_tried.append(via_done)
                                        switched_ok = self._wait_web_switched(before_done_id, wait_steps=4)
                                        if not switched_ok:
                                            rect = switched.get("rect")
                                            if isinstance(rect, dict) and hasattr(self.web_backend, "dispatch_mouse_click"):
                                                cx, cy = rect.get("x", 0), rect.get("y", 0)
                                                if cx and cy:
                                                    self.web_backend.dispatch_mouse_click(cx, cy)
                                                    switched_ok = self._wait_web_switched(before_done_id, wait_steps=3)
                                        if switched_ok:
                                            self.log(f"[已提交习题跳过] 已通过 {via_done} 自动切到下一节。")
                                            last_done_quiz_sig = ""
                                            done_quiz_tried = []
                                            done_quiz_rounds = 0
                                        else:
                                            done_quiz_retry_at = time.monotonic() + 0.8
                                            self.log(f"[已提交习题跳过] {via_done} 点击后页面未切换，将自动尝试下一种切集方式...")
                                    else:
                                        if not done_quiz_tried and not probed.get("has_unfinished_hint"):
                                            self._trigger_completed()
                                            continue
                                        done_quiz_rounds += 1
                                        if done_quiz_rounds >= 2:
                                            self._trigger_exception(
                                                f"当前已提交习题页「{title}」未找到下一节按钮，请手动切换后继续。"
                                            )
                                            continue
                                        done_quiz_retry_at = time.monotonic() + 1.5
                            continue
                        paper_ctx = quiz.get("paper") or {}
                        is_whole_paper = bool(paper_ctx.get("is_paper") and len(paper_ctx.get("questions") or []) >= 2)
                        if is_whole_paper:
                            fp = str(paper_ctx.get("fingerprint") or "")
                            if not fp:
                                fp = "|".join(
                                    f"{q.get('index')}:{str(q.get('stem') or '').replace(chr(10), ' ')[:28]}"
                                    for q in paper_ctx.get("questions") or []
                                )[:1200]
                            quiz_sig = f"{page_url}|paper|{paper_ctx.get('question_count') or len(paper_ctx.get('questions') or [])}|{fp[:260]}"
                        else:
                            quiz_sig = f"{page_url}|{str(quiz.get('text_preview') or '')[:60]}"
                        # 防止独立习题页（如 U 校园）提交批改后仍停留在同页导致反复弹出同一道题：多策略切向下一节并校验切换结果
                        if (
                            self._last_answered_sig
                            and quiz_sig == self._last_answered_sig
                            and (time.monotonic() - self._last_answered_at) < 30.0
                        ):
                            if not video.get("found"):
                                self.log("当前独立习题页已提交完成，自动切换至下一节...")
                                before_ans_id = (page_url, str(video.get("src") or ""), title)
                                ans_switched, any_ans_clicked, _ = self._switch_web_next_multi(before_ans_id, max_attempts=4)
                                if ans_switched:
                                    self._last_answered_sig = ""
                                    ans_switch_fails = 0
                                elif not any_ans_clicked and not probed.get("has_unfinished_hint"):
                                    self._last_answered_sig = ""
                                    ans_switch_fails = 0
                                    self._trigger_completed()
                                else:
                                    ans_switch_fails += 1
                                    if ans_switch_fails >= 2:
                                        self._last_answered_sig = ""
                                        ans_switch_fails = 0
                                        self._trigger_exception(
                                            f"独立习题页「{title}」已提交，但连续多轮切集未跳转，已暂停以防重复提交，请手动切到下一节后继续。"
                                        )
                                    else:
                                        self._stop_flag.wait(timeout=1.5)
                            continue

                        # 1.0 整卷（同页多题）：一次推送结构化全卷，等待 courseskip_answer_paper 整卷作答并自动交卷
                        if is_whole_paper:
                            if hasattr(self.web_backend, "set_keepalive_active"):
                                try:
                                    self.web_backend.set_keepalive_active(False)
                                except Exception:
                                    pass
                            qs = list(paper_ctx.get("questions") or [])
                            type_names = {"single": "单选", "multiple": "多选", "judge": "判断", "fill": "填空", "text": "文本"}
                            counts: Dict[str, int] = {}
                            for q in qs:
                                label = type_names.get(str(q.get("type") or ""), str(q.get("type") or "其他"))
                                counts[label] = counts.get(label, 0) + 1
                            composition = "、".join(f"{k}{v}题" for k, v in counts.items())
                            expected = int(paper_ctx.get("expected_count") or 0)
                            incomplete_note = ""
                            if expected > 0 and len(qs) < expected:
                                incomplete_note = f"（注意：页面题号显示共{expected}题，仅提取到{len(qs)}题，可能不完整）"
                            paper_summary = (
                                f"检测到整卷「{title or '考试'}」共{len(qs)}题（{composition}）{incomplete_note}"
                                f"{'，含图片/公式题' if quiz.get('has_visual_media') else ''}。"
                                "请调用 courseskip_answer_paper 一次性提交全部题目：先 stage=\"draft\" 暂存初答，复核后再以 stage=\"verified\" 提交；"
                                "插件会自动按题填写、回读校验、点【交卷】并确认。"
                            )
                            can_text_only_paper = self.text_first_quiz and not bool(quiz.get("has_visual_media"))
                            captured_paper_path = ""
                            if not can_text_only_paper:
                                shot_path = self._next_shot_path("paper")
                                try:
                                    shot = self.web_backend.capture_screenshot(shot_path)
                                    captured_paper_path = str(shot.get("path") or "")
                                except Exception as cap_err:
                                    self.log(f"整卷截屏超时/失败（仍会推送完整题目文本）：{cap_err}")
                            with self._lock:
                                self.state = "WAITING_QUIZ"
                                self.tracker.pause()
                                self.pending_quiz = {
                                    "kind": "paper",
                                    "summary": paper_summary,
                                    "quiz_sig": quiz_sig,
                                    "screenshot_path": captured_paper_path,
                                    "quiz_context": quiz,
                                    "paper_context": paper_ctx,
                                }
                                self._last_quiz_pushed_at = time.monotonic()
                            self.log(
                                f"检测到整卷 {len(qs)} 题（{composition}）{incomplete_note}，已推送结构化整卷给 DeepSeek 等待整卷作答与复核..."
                            )
                            self._push_event(
                                "paper_detected",
                                {
                                    "screenshot_path": captured_paper_path,
                                    "quiz_context": quiz,
                                    "paper_context": paper_ctx,
                                },
                            )
                            continue

                        # 1a. 本地题库缓存优先命中：遇到过的题直接 0 Token 秒答提交！
                        quiz_text = str(quiz.get("text_preview") or "")
                        cached = self.quiz_cache.lookup(quiz_text)
                        if cached:
                            c_opts = list(cached.get("selected_options") or [])
                            c_txt = str(cached.get("text_answer") or "")
                            self.log(f"[本地题库命中｜0 Token] 匹配到历史答案（选项={c_opts}，填空={c_txt[:30]}），直接自动填写提交...")
                            self._wait_submit_cooldown()
                            self._pace(self.submit_lead_min, self.submit_lead_max)
                            if self._stop_flag.is_set():
                                break
                            try:
                                c_res = self.web_backend.submit_quiz_answer(selected_options=c_opts, text_answer=c_txt)
                                if c_res.get("ok") and c_res.get("submitted", True):
                                    self._last_submit_at = time.monotonic()
                                    with self._lock:
                                        self.quizzes_answered += 1
                                        self.cache_hits += 1
                                        self._last_answered_sig = quiz_sig
                                        self._last_answered_at = time.monotonic()
                                        self.report_writer.record_quiz(
                                            summary=quiz_text[:160],
                                            draft=None,
                                            final_options=c_opts,
                                            final_text=c_txt,
                                            corrected=False,
                                            self_check_notes="本地题库缓存 0 Token 秒答命中",
                                        )
                                    self.notifier.notify_toast("dsh-courseskip 题库秒答 (0 Token)", f"已自动填写历史缓存答案：{c_opts or c_txt[:20]}")
                                    if self._stop_flag.wait(timeout=1.2):
                                        continue
                                    try:
                                        post_c = self.web_backend.probe_state(auto_mute=self.auto_mute) or {}
                                        post_c_sec = post_c.get("security_check") or {}
                                        if post_c_sec.get("detected"):
                                            self._trigger_security_check(str(post_c_sec.get("reason") or "题库秒答提交后弹出安全核验"))
                                    except Exception:
                                        pass
                                    continue
                            except Exception as ce:
                                self.log(f"[本地题库命中] 自动提交失败，降级交由 DeepSeek 处理：{ce}")

                        stagnant_ticks = 0
                        if hasattr(self.web_backend, "set_keepalive_active"):
                            try:
                                self.web_backend.set_keepalive_active(False)
                            except Exception:
                                pass
                        # 1b. 纯文本优先省流模式：若题目不含图片/公式且提取的题干与选项完整，跳过截屏直接发纯文本（单题省 ~85% Token）
                        can_text_only = (
                            self.text_first_quiz
                            and not bool(quiz.get("has_visual_media"))
                            and len(quiz_text.strip()) >= 24
                            and len(quiz.get("options") or []) >= 2
                        )
                        captured_path = ""
                        if not can_text_only:
                            shot_path = self._next_shot_path("quiz")
                            try:
                                shot = self.web_backend.capture_screenshot(shot_path)
                                captured_path = str(shot.get("path") or "")
                            except Exception as cap_err:
                                self.log(f"后台截屏超时/失败（已自动降级为纯文本题干推送给 DeepSeek）：{cap_err}")
                        with self._lock:
                            self.state = "WAITING_QUIZ"
                            self.tracker.pause()
                            self.pending_quiz = {
                                "summary": quiz_text[:160],
                                "quiz_sig": quiz_sig,
                                "screenshot_path": captured_path,
                                "quiz_context": quiz,
                            }
                            self._last_quiz_pushed_at = time.monotonic()
                        self.log(
                            "检测到网页习题，已截取画面映射给 DeepSeek 等待作答..."
                            if captured_path
                            else "检测到纯文本网页习题（省流模式跳过截屏，直传题干与选项给 DeepSeek）..."
                        )
                        self._push_event(
                            "quiz_detected",
                            {"screenshot_path": captured_path, "quiz_context": quiz},
                        )
                        continue

                    # 2. 防卡死看门狗：检测播放进度是否停滞，以及非视频页（如图文/作业入口页）防空转
                    if video.get("found") and not video.get("ended"):
                        no_video_ticks = 0
                        cur_t = float(video.get("currentTime") or 0.0)
                        if last_video_time is not None and abs(cur_t - last_video_time) < 0.05:
                            stagnant_ticks += 1
                            if stagnant_ticks in (3, 9, 16):
                                self.log(f"检测到视频播放停滞（{stagnant_ticks}s），自动尝试唤醒播放...")
                                if hasattr(self.web_backend, "ensure_playing"):
                                    self.web_backend.ensure_playing()
                            elif stagnant_ticks >= 30:
                                stagnant_ticks = 0
                                self._trigger_exception("视频连续 30 秒停滞未推进，可能遇到暂停弹窗或网络缓冲卡死，请检查页面。")
                                continue
                        else:
                            stagnant_ticks = 0
                        last_video_time = cur_t
                    elif not video.get("found"):
                        stagnant_ticks = 0
                        no_video_ticks += 1
                        if no_video_ticks >= 12 and not self.tracker.active:
                            no_video_ticks = 0
                            shot_path = self._next_shot_path("non-video")
                            captured_path = ""
                            try:
                                shot = self.web_backend.capture_screenshot(shot_path)
                                captured_path = str(shot.get("path") or "")
                            except Exception as cap_err:
                                self.log(f"非视频页后台截屏失败（仍推送给 DeepSeek 处理）：{cap_err}")
                            with self._lock:
                                self.state = "WAITING_QUIZ"
                                self.pending_quiz = {
                                    "summary": f"当前页面未检测到视频（{title}），请看图判断页面类型：若是带【开始答题/继续答题/进入测验】按钮的答题入口页，请直接调用 courseskip_enter_quiz 自行点击进入，不要停下等用户确认；若确为无法自动处理的页面再告知用户。",
                                    "screenshot_path": captured_path,
                                }
                                self._last_quiz_pushed_at = time.monotonic()
                            self.log("连续 12 秒未检测到视频元素，已推送给 DeepSeek 查看是否为作业/图文页...")
                            self._push_event("quiz_detected", {"screenshot_path": captured_path})
                            continue
                    else:
                        stagnant_ticks = 0
                        no_video_ticks = 0

                    # 3. 若未记录当前视频时长，且页面检测到了视频时长，则记录并开始计时；
                    #    若已开始计时，实时用网页真实 <video> 剩余时长校准，防止网络缓冲卡顿导致挂钟提前归零误切集
                    with self._lock:
                        self.current_video_title = title
                        if video.get("found") and float(video.get("duration") or 0) > 0:
                            rem = float(video.get("remaining") or 0)
                            if not self.tracker.active:
                                if rem <= 1.2 or video.get("ended"):
                                    self.tracker.record(0.1, title)
                                    self.log(f"检测到当前视频已播放完成（{title}），准备切下一集...")
                                else:
                                    self.tracker.record(max(1.0, rem), title)
                                    self.log(f"已自动记录网页视频时长：{rem:.1f}s（总长 {float(video['duration']):.1f}s）")
                            elif not video.get("ended") and rem > 1.2 and (
                                (rem > 2.5 and self.tracker.remaining_sec() <= 1.0)
                                or abs(self.tracker.remaining_sec() - rem) > 5.0
                            ):
                                # 缓冲/掉帧、切换倍速或手动拖拽进度导致本地倒计时与网页真实进度偏差 >5s：双向实时校准
                                self.tracker.record(max(1.0, rem), title)
                                self.log(f"已按网页真实播放进度校准剩余倒计时：{rem:.1f}s。")
                        if video.get("found") and float(video.get("duration") or 0) > 0:
                            finished = bool(video.get("ended")) or float(video.get("remaining") or 0) <= 1.2
                        else:
                            finished = self.tracker.is_finished()

                    if finished:
                        last_video_time = None
                        stagnant_ticks = 0
                        self._handle_video_finished()

                elif mode == "desktop":
                    consecutive_errors = 0
                    with self._lock:
                        has_timer = self.tracker.active
                        finished = self.tracker.is_finished()

                    if not has_timer:
                        desktop_probe_ticks = 0
                        desktop_last_thumb = None
                        if not need_duration_notified:
                            need_duration_notified = True
                            shot_path = self._next_shot_path("desktop-duration")
                            shot = self.desktop_backend.capture_screenshot(shot_path)
                            self.log("桌面端等待确认当前视频时长，已发送后台截图给 DeepSeek...")
                            self._push_event("need_duration", {"screenshot_path": shot["path"]})
                        continue

                    need_duration_notified = False
                    if finished:
                        desktop_probe_ticks = 0
                        desktop_last_thumb = None
                        self._handle_video_finished()
                        continue

                    # 桌面端播放中每 25 秒后台巡检一次画面突变（检测随堂弹窗题）
                    desktop_probe_ticks += 1
                    if desktop_probe_ticks >= 25:
                        desktop_probe_ticks = 0
                        try:
                            from PIL import Image

                            probe_path = self._next_shot_path("desktop-probe")
                            shot = self.desktop_backend.capture_screenshot(probe_path)
                            with Image.open(shot["path"]) as im:
                                thumb = im.convert("L").resize((32, 18)).tobytes()
                            if desktop_last_thumb is not None and len(thumb) == len(desktop_last_thumb):
                                diff = sum(abs(a - b) for a, b in zip(thumb, desktop_last_thumb)) / (len(thumb) * 255.0)
                                # 画面整体亮度/结构发生显著突变（> 28%），大概率弹出随堂测验或遮罩弹窗
                                if diff > 0.28:
                                    desktop_last_thumb = thumb
                                    with self._lock:
                                        self.state = "WAITING_QUIZ"
                                        self.tracker.pause()
                                        self.pending_quiz = {
                                            "summary": f"桌面端画面发生显著突变（变化率 {diff * 100:.0f}%），疑似弹出随堂习题，请看图确认作答或调用 resume 继续。",
                                            "screenshot_path": shot["path"],
                                        }
                                        self._last_quiz_pushed_at = time.monotonic()
                                    self.log(f"桌面端巡检检测到画面突变（{diff * 100:.0f}%），已暂停计时并截屏推送给 DeepSeek...")
                                    self._push_event("quiz_detected", {"screenshot_path": shot["path"]})
                                    continue
                            desktop_last_thumb = thumb
                        except Exception:
                            pass

            except Exception as e:
                consecutive_errors += 1
                if consecutive_errors < 3:
                    self.log(f"刷课轮询短暂异常（第 {consecutive_errors}/3 次，自动重试）：{e}")
                    if self._stop_flag.wait(timeout=1.5):
                        break
                    continue
                consecutive_errors = 0
                self._trigger_exception(f"刷课循环连续异常：{e}")
