# -*- coding: utf-8 -*-
"""
dsh-courseskip 桌面调试悬浮窗（v1.1.0）。

功能：
- 置顶半透明可拖动 / 迷你折叠；
- 顶部新版本提示角标（自动静默检测 GitHub 新 Tag）；
- 需人工介入时弹出高亮警示条 + 「已处理，继续刷课」一键恢复按钮；
- 快捷开关：检查模式(复核)、网页自动静音、免打扰(仅弹窗不响铃)、切集延迟微调；
- 调试操作：暂停/恢复、切下一集、截屏测试、3 秒拾取下一集按钮坐标、导出复盘本、复制脱敏诊断、停止刷课；
- 优先使用 PySide6 渲染，未安装时无缝回退 Python 内置 tkinter 深色主题。
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import urllib.request
from typing import Any, Dict, Optional


class OverlayApiClient:
    def __init__(self, base_url: str, token: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token

    def request(self, path: str, body: Optional[Dict[str, Any]] = None, timeout: float = 5.0) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["X-CourseSkip-Token"] = self.token
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="GET" if data is None else "POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))


def _fmt_sec(sec: Any) -> str:
    if sec is None:
        return "--:--"
    try:
        total = max(0, int(round(float(sec))))
    except Exception:
        return "--:--"
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def run_pyside6_overlay(client: OverlayApiClient) -> None:
    from PySide6.QtCore import Qt, QTimer, QPoint, Signal
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QDoubleSpinBox,
        QHBoxLayout,
        QLabel,
        QMenu,
        QPlainTextEdit,
        QProgressBar,
        QPushButton,
        QSpinBox,
        QVBoxLayout,
        QWidget,
    )

    class FloatingWindow(QWidget):
        toast_sig = Signal(str)
        clip_sig = Signal(str)
        tabs_sig = Signal(list)

        def __init__(self) -> None:
            super().__init__()
            self.toast_sig.connect(self._show_toast)
            self.clip_sig.connect(self._on_clip_ready)
            self.tabs_sig.connect(self._on_tabs_ready)
            self.setWindowTitle("dsh-courseskip 调试悬浮窗")
            self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool)
            self.setWindowOpacity(0.95)
            self.setFixedWidth(365)
            self._drag_pos: Optional[QPoint] = None
            self._collapsed = False
            self._last_state = "IDLE"
            self._last_need_manual = False
            self._syncing = False
            self._offline_count = 0

            self.setStyleSheet(
                """
                QWidget { background-color: #161922; color: #E6EAF2; font-family: "Microsoft YaHei UI", sans-serif; font-size: 12px; }
                QLabel#Title { font-size: 13px; font-weight: bold; color: #7CC4FA; }
                QLabel#Badge { background-color: #253047; border-radius: 4px; padding: 2px 6px; color: #9AE6B4; }
                QLabel#UpdateTag { background-color: #2B3E2B; border-radius: 4px; padding: 1px 5px; color: #9AE6B4; font-size: 11px; }
                QLabel#WarnBanner { background-color: #5C2C16; border: 1px solid #C05621; border-radius: 4px; padding: 4px 6px; color: #FEEBC8; }
                QPushButton { background-color: #262C3D; border: 1px solid #384159; border-radius: 5px; padding: 4px 6px; }
                QPushButton:hover { background-color: #343D54; }
                QPushButton#ResumeHot { background-color: #276749; border-color: #48BB78; font-weight: bold; }
                QPushButton#Danger { background-color: #5C2329; border-color: #8A333C; }
                QComboBox, QSpinBox, QDoubleSpinBox { background-color: #242A38; color: #E6EAF2; border: 1px solid #384159; border-radius: 4px; padding: 2px 4px; }
                QComboBox QAbstractItemView, QMenu { background-color: #1F2433; color: #E6EAF2; selection-background-color: #34405A; border: 1px solid #384159; }
                QProgressBar { background-color: #242A38; border: none; border-radius: 3px; height: 8px; text-align: center; }
                QProgressBar::chunk { background-color: #4EA8DE; border-radius: 3px; }
                QPlainTextEdit { background-color: #0F1118; border: 1px solid #2A3142; border-radius: 4px; font-family: Consolas, monospace; font-size: 11px; color: #B7C0D1; }
                """
            )

            root = QVBoxLayout(self)
            root.setContentsMargins(10, 8, 10, 10)
            root.setSpacing(6)

            top = QHBoxLayout()
            self.title_lbl = QLabel("dsh-courseskip")
            self.title_lbl.setObjectName("Title")
            self.update_lbl = QLabel("")
            self.update_lbl.setObjectName("UpdateTag")
            self.update_lbl.setVisible(False)
            self.badge_lbl = QLabel("IDLE")
            self.badge_lbl.setObjectName("Badge")
            self.btn_fold = QPushButton("折叠")
            self.btn_fold.setFixedWidth(42)
            self.btn_fold.clicked.connect(self.toggle_fold)
            self.btn_close = QPushButton("×")
            self.btn_close.setFixedWidth(26)
            self.btn_close.clicked.connect(self.close)
            top.addWidget(self.title_lbl)
            top.addWidget(self.update_lbl)
            top.addStretch(1)
            top.addWidget(self.badge_lbl)
            top.addWidget(self.btn_fold)
            top.addWidget(self.btn_close)
            root.addLayout(top)

            self.body = QWidget()
            body_lay = QVBoxLayout(self.body)
            body_lay.setContentsMargins(0, 0, 0, 0)
            body_lay.setSpacing(6)

            # 人工介入高亮警示栏
            self.warn_lbl = QLabel("")
            self.warn_lbl.setObjectName("WarnBanner")
            self.warn_lbl.setWordWrap(True)
            self.warn_lbl.setVisible(False)
            self.btn_manual_ok = QPushButton("已处理，继续刷课")
            self.btn_manual_ok.setObjectName("ResumeHot")
            self.btn_manual_ok.setVisible(False)
            self.btn_manual_ok.clicked.connect(lambda: self._call_control("resume_after_manual"))
            body_lay.addWidget(self.warn_lbl)
            body_lay.addWidget(self.btn_manual_ok)

            self.video_lbl = QLabel("当前视频：等待绑定...")
            self.video_lbl.setWordWrap(True)
            self.timer_lbl = QLabel("记录时长：--:-- | 剩余：--:--")
            self.progress = QProgressBar()
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            self.stats_lbl = QLabel("已看：0 节 | 已答：0 题 | 纠错：0 次")
            self.toast_lbl = QLabel("")
            self.toast_lbl.setStyleSheet("color: #9AE6B4; font-size: 11px;")
            self.toast_lbl.setVisible(False)

            body_lay.addWidget(self.video_lbl)
            body_lay.addWidget(self.timer_lbl)
            body_lay.addWidget(self.progress)
            body_lay.addWidget(self.stats_lbl)
            body_lay.addWidget(self.toast_lbl)

            # 开关行 1：检查模式 + 切集延迟
            cfg1 = QHBoxLayout()
            self.chk_check = QCheckBox("检查模式(复核)")
            self.chk_check.stateChanged.connect(self.on_toggle_check)
            cfg1.addWidget(self.chk_check)
            cfg1.addStretch(1)
            cfg1.addWidget(QLabel("延迟(s):"))
            self.spin_delay = QDoubleSpinBox()
            self.spin_delay.setRange(0.2, 10.0)
            self.spin_delay.setSingleStep(0.5)
            self.spin_delay.setValue(1.5)
            self.spin_delay.valueChanged.connect(self.on_change_delay)
            cfg1.addWidget(self.spin_delay)
            body_lay.addLayout(cfg1)

            # 开关行 2：网页静音 + 免打扰 + 纯文本省流 + 防睡眠
            cfg2 = QHBoxLayout()
            self.chk_mute = QCheckBox("网页静音")
            self.chk_mute.stateChanged.connect(self.on_toggle_mute)
            self.chk_quiet = QCheckBox("免打扰")
            self.chk_quiet.stateChanged.connect(self.on_toggle_quiet)
            self.chk_text_first = QCheckBox("纯文本省流")
            self.chk_text_first.setChecked(True)
            self.chk_text_first.stateChanged.connect(self.on_toggle_text_first)
            self.chk_nosleep = QCheckBox("防睡眠")
            self.chk_nosleep.setChecked(True)
            self.chk_nosleep.stateChanged.connect(self.on_toggle_nosleep)
            cfg2.addWidget(self.chk_mute)
            cfg2.addWidget(self.chk_quiet)
            cfg2.addWidget(self.chk_text_first)
            cfg2.addWidget(self.chk_nosleep)
            body_lay.addLayout(cfg2)

            # 开关行 3：倍速 + 刷课上限 + 刷完动作
            cfg3 = QHBoxLayout()
            cfg3.addWidget(QLabel("倍速:"))
            self.cmb_rate = QComboBox()
            self.cmb_rate.addItems(["1.0x", "1.25x", "1.5x", "2.0x"])
            self.cmb_rate.currentTextChanged.connect(self.on_change_rate)
            cfg3.addWidget(self.cmb_rate)
            cfg3.addWidget(QLabel("上限:"))
            self.spin_max = QSpinBox()
            self.spin_max.setRange(0, 200)
            self.spin_max.setSpecialValueText("不限")
            self.spin_max.valueChanged.connect(self.on_change_max)
            cfg3.addWidget(self.spin_max)
            cfg3.addWidget(QLabel("刷完:"))
            self.cmb_after = QComboBox()
            self.cmb_after.addItems(["无", "锁屏", "睡眠"])
            self.cmb_after.currentIndexChanged.connect(self.on_change_after)
            cfg3.addWidget(self.cmb_after)
            body_lay.addLayout(cfg3)

            # 按钮行 1
            row1 = QHBoxLayout()
            self.btn_pause = QPushButton("暂停")
            self.btn_pause.clicked.connect(self.on_pause_resume)
            self.btn_next = QPushButton("切下一集")
            self.btn_next.clicked.connect(lambda: self._call_control("next_video"))
            self.btn_switch_tab = QPushButton("热切页(0Token)")
            self.btn_switch_tab.clicked.connect(self.on_switch_tab_menu)
            row1.addWidget(self.btn_pause)
            row1.addWidget(self.btn_next)
            row1.addWidget(self.btn_switch_tab)
            body_lay.addLayout(row1)

            # 按钮行 2
            row2 = QHBoxLayout()
            self.btn_pick = QPushButton("拾取坐标")
            self.btn_pick.clicked.connect(self.on_pick_next)
            self.btn_report = QPushButton("打开复盘")
            self.btn_report.clicked.connect(self.on_open_reports)
            self.btn_diag = QPushButton("复制诊断")
            self.btn_diag.clicked.connect(self.on_copy_diag)
            self.btn_stop = QPushButton("停止")
            self.btn_stop.setObjectName("Danger")
            self.btn_stop.clicked.connect(lambda: self._call_control("stop"))
            row2.addWidget(self.btn_pick)
            row2.addWidget(self.btn_report)
            row2.addWidget(self.btn_diag)
            row2.addWidget(self.btn_stop)
            body_lay.addLayout(row2)

            self.log_box = QPlainTextEdit()
            self.log_box.setReadOnly(True)
            self.log_box.setFixedHeight(105)
            body_lay.addWidget(self.log_box)

            root.addWidget(self.body)

            screen = QApplication.primaryScreen().availableGeometry()
            self.move(screen.right() - 385, screen.top() + 60)

            self.timer = QTimer(self)
            self.timer.timeout.connect(self.refresh)
            self.timer.start(1000)
            self.refresh()

        def mousePressEvent(self, event) -> None:
            if event.button() == Qt.LeftButton:
                self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

        def mouseMoveEvent(self, event) -> None:
            if self._drag_pos is not None and event.buttons() & Qt.LeftButton:
                self.move(event.globalPosition().toPoint() - self._drag_pos)

        def mouseReleaseEvent(self, _event) -> None:
            self._drag_pos = None

        def toggle_fold(self) -> None:
            self._collapsed = not self._collapsed
            self.body.setVisible(not self._collapsed)
            self.btn_fold.setText("展开" if self._collapsed else "折叠")
            self.adjustSize()

        def _show_toast(self, text: str) -> None:
            self.toast_lbl.setText(text)
            self.toast_lbl.setVisible(True)
            QTimer.singleShot(3500, lambda: self.toast_lbl.setVisible(False))

        def _call_control(self, action: str, extra: Optional[Dict[str, Any]] = None) -> None:
            body = {"action": action}
            if extra:
                body.update(extra)

            def _worker() -> None:
                try:
                    client.request("/api/control", body)
                except Exception:
                    pass

            threading.Thread(target=_worker, daemon=True).start()

        def on_pause_resume(self) -> None:
            if self._last_state == "PAUSED_NEED_USER":
                act = "resume_after_manual"
            elif self._last_state in ("PAUSED", "WAITING_QUIZ"):
                act = "resume"
            else:
                act = "pause"
            self._call_control(act)

        def on_toggle_check(self) -> None:
            if not self._syncing:
                self._call_control("set_check_mode", {"value": self.chk_check.isChecked()})

        def on_toggle_mute(self) -> None:
            if not self._syncing:
                self._call_control("set_auto_mute", {"value": self.chk_mute.isChecked()})

        def on_toggle_quiet(self) -> None:
            if not self._syncing:
                self._call_control("set_quiet_mode", {"value": self.chk_quiet.isChecked()})

        def on_toggle_text_first(self) -> None:
            if not self._syncing:
                self._call_control("set_text_first_quiz", {"value": self.chk_text_first.isChecked()})

        def on_toggle_nosleep(self) -> None:
            if not self._syncing:
                self._call_control("set_prevent_sleep", {"value": self.chk_nosleep.isChecked()})

        def on_change_rate(self, txt: str) -> None:
            if not self._syncing:
                try:
                    self._call_control("set_playback_rate", {"rate": float(txt.replace("x", ""))})
                except Exception:
                    pass

        def on_change_max(self, val: int) -> None:
            if not self._syncing:
                self._call_control("set_max_videos", {"max_videos": int(val)})

        def on_change_after(self, idx: int) -> None:
            if not self._syncing:
                mapping = ["none", "lock", "sleep"]
                self._call_control("set_after_finish", {"after_finish": mapping[idx] if 0 <= idx < 3 else "none"})

        def _on_tabs_ready(self, tabs: list) -> None:
            if not tabs:
                self._show_toast("未在 9222 端口发现可切换的网页标签页")
                return
            menu = QMenu(self)
            for t in tabs[:12]:
                label = (t.get("title") or t.get("url") or "未命名")[:38]
                tid = t.get("id") or ""
                act = menu.addAction(label)
                act.triggered.connect(lambda _c=False, tab_id=tid: self._call_control("switch_web_tab", {"tab_id": tab_id}))
            menu.exec(self.btn_switch_tab.mapToGlobal(self.btn_switch_tab.rect().bottomLeft()))

        def _on_clip_ready(self, report_text: str) -> None:
            QApplication.clipboard().setText(report_text)
            self._show_toast("已复制脱敏诊断报告到剪贴板，可直接粘贴到 GitHub Issue！")

        def on_switch_tab_menu(self) -> None:
            def _worker() -> None:
                try:
                    res = client.request("/api/targets", {})
                    tabs = res.get("web_targets") or []
                except Exception:
                    tabs = []
                self.tabs_sig.emit(tabs)

            threading.Thread(target=_worker, daemon=True).start()

        def on_open_reports(self) -> None:
            self._call_control("open_reports_dir")
            self._show_toast("已打开最新复盘报告 / 复盘目录")

        def on_change_delay(self, val: float) -> None:
            if not self._syncing:
                self._call_control("set_delay", {"delay_sec": float(val)})

        def on_capture(self) -> None:
            def _worker() -> None:
                try:
                    client.request("/api/capture", {"reason": "overlay_debug"})
                except Exception:
                    pass

            threading.Thread(target=_worker, daemon=True).start()

        def on_pick_next(self) -> None:
            self._show_toast("3 秒内将鼠标移到桌面端“下一集”按钮上...")

            def _worker() -> None:
                try:
                    res = client.request("/api/pick_next_point", {"delay_sec": 3.0}, timeout=8.0)
                    if res.get("ok") and res.get("point"):
                        self.toast_sig.emit(f"已保存下一集坐标：{res['point']}")
                    else:
                        self.toast_sig.emit(str(res.get("error") or "拾取失败")[:45])
                except Exception as exc:
                    self.toast_sig.emit(f"拾取失败：{str(exc)[:40]}")

            threading.Thread(target=_worker, daemon=True).start()

        def on_copy_diag(self) -> None:
            def _worker() -> None:
                try:
                    res = client.request("/api/diagnostics", {})
                    if res.get("ok") and res.get("report"):
                        self.clip_sig.emit(res["report"])
                    else:
                        self.toast_sig.emit("生成诊断报告失败")
                except Exception:
                    self.toast_sig.emit("获取诊断报告失败")

            threading.Thread(target=_worker, daemon=True).start()

        def refresh(self) -> None:
            try:
                res = client.request("/api/status", {"log_limit": 12}, timeout=2.0)
                self._offline_count = 0
            except Exception:
                self._offline_count += 1
                self.badge_lbl.setText("离线")
                if self._offline_count >= 8:
                    self.close()
                return
            st = res.get("status") or {}
            dur = st.get("duration_tracker") or {}
            self._last_state = st.get("state", "IDLE")
            self.badge_lbl.setText(self._last_state)

            latest = st.get("latest_version") or ""
            if latest:
                self.update_lbl.setText(f"有新版 v{latest}")
                self.update_lbl.setVisible(True)

            need_manual = bool(st.get("needs_manual_action"))
            self.warn_lbl.setVisible(need_manual)
            self.btn_manual_ok.setVisible(need_manual)
            if need_manual:
                self.warn_lbl.setText(f"需要人工处理：{st.get('last_error') or '请处理后点击下方继续'}")
            if need_manual != self._last_need_manual:
                self._last_need_manual = need_manual
                if not self._collapsed:
                    self.adjustSize()

            self.video_lbl.setText(f"当前视频：{st.get('current_video_title') or '未识别'}")
            rec = dur.get("recorded_duration_sec")
            rem = dur.get("remaining_sec")
            self.timer_lbl.setText(f"记录时长：{_fmt_sec(rec)} | 剩余：{_fmt_sec(rem)}")
            if rec and rem is not None and float(rec) > 0:
                pct = int(max(0, min(100, (1.0 - float(rem) / float(rec)) * 100)))
                self.progress.setValue(pct)
            else:
                self.progress.setValue(0)
            self.stats_lbl.setText(
                f"已看:{st.get('videos_completed', 0)} | 答题:{st.get('quizzes_answered', 0)}(缓存{st.get('cache_hits', 0)}) | 跳过语音:{st.get('speech_skipped_count', 0)}"
            )
            self.btn_pause.setText("恢复" if self._last_state in ("PAUSED", "PAUSED_NEED_USER", "WAITING_QUIZ") else "暂停")
            self._syncing = True
            self.chk_check.setChecked(bool(st.get("check_mode", True)))
            self.chk_mute.setChecked(bool(st.get("auto_mute", False)))
            self.chk_quiet.setChecked(bool(st.get("quiet_mode", False)))
            self.chk_text_first.setChecked(bool(st.get("text_first_quiz", True)))
            self.chk_nosleep.setChecked(bool(st.get("prevent_sleep", True)))
            if not self.spin_delay.hasFocus():
                self.spin_delay.setValue(float(st.get("post_video_delay_sec", 1.5)))
            if not self.spin_max.hasFocus():
                self.spin_max.setValue(int(st.get("max_videos", 0)))
            rate_str = f"{float(st.get('playback_rate', 1.0)):g}x"
            if "." not in rate_str:
                rate_str = rate_str.replace("x", ".0x")
            idx_r = self.cmb_rate.findText(rate_str)
            if idx_r >= 0:
                self.cmb_rate.setCurrentIndex(idx_r)
            after_map = {"none": 0, "lock": 1, "sleep": 2}
            self.cmb_after.setCurrentIndex(after_map.get(str(st.get("after_finish_action", "none")), 0))
            self._syncing = False
            logs = res.get("logs") or []
            self.log_box.setPlainText("\n".join(logs))
            self.log_box.verticalScrollBar().setValue(self.log_box.verticalScrollBar().maximum())

    app = QApplication(sys.argv)
    win = FloatingWindow()
    win.show()
    sys.exit(app.exec())


def run_tkinter_overlay(client: OverlayApiClient) -> None:
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("dsh-courseskip 调试悬浮窗")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    try:
        root.attributes("-alpha", 0.95)
    except Exception:
        pass

    bg = "#161922"
    fg = "#E6EAF2"
    accent = "#7CC4FA"
    btn_bg = "#262C3D"
    root.configure(bg=bg)

    screen_w = root.winfo_screenwidth()
    win_w = 380
    expanded_h = 465
    root.geometry(f"{win_w}x{expanded_h}+{screen_w - win_w - 24}+60")

    drag = {"x": 0, "y": 0}
    state_holder = {"state": "IDLE", "collapsed": False, "syncing": False, "offline_count": 0}

    def start_move(event) -> None:
        drag["x"] = event.x
        drag["y"] = event.y

    def do_move(event) -> None:
        x = root.winfo_x() + (event.x - drag["x"])
        y = root.winfo_y() + (event.y - drag["y"])
        root.geometry(f"+{x}+{y}")

    header = tk.Frame(root, bg="#1F2433", padx=8, pady=6)
    header.pack(fill="x")
    header.bind("<ButtonPress-1>", start_move)
    header.bind("<B1-Motion>", do_move)

    title_lbl = tk.Label(header, text="dsh-courseskip", bg="#1F2433", fg=accent, font=("Microsoft YaHei UI", 10, "bold"))
    title_lbl.pack(side="left")
    title_lbl.bind("<ButtonPress-1>", start_move)
    title_lbl.bind("<B1-Motion>", do_move)

    update_var = tk.StringVar(value="")
    update_lbl = tk.Label(header, textvariable=update_var, bg="#2B3E2B", fg="#9AE6B4", padx=4, font=("Microsoft YaHei UI", 8))

    close_btn = tk.Button(header, text="×", bg="#3B232B", fg="#FFFFFF", bd=0, padx=6, command=root.destroy)
    close_btn.pack(side="right", padx=(4, 0))

    body = tk.Frame(root, bg=bg, padx=10, pady=8)
    body.pack(fill="both", expand=True)

    def toggle_fold() -> None:
        state_holder["collapsed"] = not state_holder["collapsed"]
        if state_holder["collapsed"]:
            body.pack_forget()
            fold_btn.config(text="展开")
            root.geometry(f"{win_w}x38")
        else:
            body.pack(fill="both", expand=True)
            fold_btn.config(text="折叠")
            target_h = expanded_h + 70 if manual_frame.winfo_ismapped() else expanded_h
            root.geometry(f"{win_w}x{target_h}")

    fold_btn = tk.Button(header, text="折叠", bg=btn_bg, fg=fg, bd=0, padx=6, command=toggle_fold)
    fold_btn.pack(side="right", padx=(4, 0))

    badge_var = tk.StringVar(value="IDLE")
    badge_lbl = tk.Label(header, textvariable=badge_var, bg="#253047", fg="#9AE6B4", padx=6, pady=1, font=("Consolas", 9, "bold"))
    badge_lbl.pack(side="right", padx=(4, 0))

    def call_ctrl(action: str, extra: Optional[Dict[str, Any]] = None) -> None:
        payload = {"action": action}
        if extra:
            payload.update(extra)

        def _worker() -> None:
            try:
                client.request("/api/control", payload)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    # 人工介入高亮警示区（按需显示）
    manual_frame = tk.Frame(body, bg="#5C2C16", padx=6, pady=5)
    warn_var = tk.StringVar(value="")
    tk.Label(manual_frame, textvariable=warn_var, bg="#5C2C16", fg="#FEEBC8", anchor="w", justify="left", wraplength=330).pack(fill="x")
    tk.Button(
        manual_frame,
        text="已处理，继续刷课",
        bg="#276749",
        fg="#FFFFFF",
        bd=0,
        pady=4,
        command=lambda: call_ctrl("resume_after_manual"),
    ).pack(fill="x", pady=(4, 0))

    video_var = tk.StringVar(value="当前视频：等待绑定...")
    timer_var = tk.StringVar(value="记录时长：--:-- | 剩余：--:--")
    stats_var = tk.StringVar(value="已看：0 节 | 已答：0 题 | 纠错：0 次")
    toast_var = tk.StringVar(value="")

    video_lbl = tk.Label(body, textvariable=video_var, bg=bg, fg=fg, anchor="w", justify="left", wraplength=340)
    video_lbl.pack(fill="x", pady=(0, 3))
    tk.Label(body, textvariable=timer_var, bg=bg, fg="#A3D5FF", anchor="w").pack(fill="x", pady=(0, 4))

    style = ttk.Style()
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure("Course.Horizontal.TProgressbar", troughcolor="#242A38", background="#4EA8DE", thickness=8)
    progress = ttk.Progressbar(body, style="Course.Horizontal.TProgressbar", maximum=100, value=0)
    progress.pack(fill="x", pady=(0, 4))

    tk.Label(body, textvariable=stats_var, bg=bg, fg="#C4CCDC", anchor="w").pack(fill="x", pady=(0, 2))
    toast_lbl = tk.Label(body, textvariable=toast_var, bg=bg, fg="#9AE6B4", anchor="w", font=("Microsoft YaHei UI", 8))
    toast_lbl.pack(fill="x", pady=(0, 4))

    def show_toast(msg: str) -> None:
        toast_var.set(msg)
        root.after(3500, lambda: toast_var.set(""))

    # 开关行 1：检查模式 + 切集延迟
    cfg1 = tk.Frame(body, bg=bg)
    cfg1.pack(fill="x", pady=(0, 2))
    check_var = tk.BooleanVar(value=True)
    tk.Checkbutton(
        cfg1,
        text="检查模式(复核)",
        variable=check_var,
        command=lambda: (None if state_holder["syncing"] else call_ctrl("set_check_mode", {"value": bool(check_var.get())})),
        bg=bg,
        fg=fg,
        selectcolor="#253047",
        activebackground=bg,
        activeforeground=fg,
    ).pack(side="left")

    delay_var = tk.StringVar(value="1.5")

    def on_delay_apply(_event=None) -> None:
        if state_holder["syncing"]:
            return
        try:
            call_ctrl("set_delay", {"delay_sec": float(delay_var.get())})
        except Exception:
            pass

    delay_spin = tk.Spinbox(
        cfg1,
        from_=0.2,
        to=10.0,
        increment=0.5,
        width=5,
        textvariable=delay_var,
        command=on_delay_apply,
        bg="#242A38",
        fg=fg,
        bd=0,
    )
    delay_spin.bind("<Return>", on_delay_apply)
    delay_spin.bind("<FocusOut>", on_delay_apply)
    delay_spin.pack(side="right")
    tk.Label(cfg1, text="延迟(s):", bg=bg, fg="#A0AABF").pack(side="right", padx=(0, 4))

    # 开关行 2：网页静音 + 免打扰 + 纯文本省流 + 防睡眠
    cfg2 = tk.Frame(body, bg=bg)
    cfg2.pack(fill="x", pady=(0, 4))
    mute_var = tk.BooleanVar(value=False)
    quiet_var = tk.BooleanVar(value=False)
    text_first_var = tk.BooleanVar(value=True)
    nosleep_var = tk.BooleanVar(value=True)
    for txt_lbl, bvar, act_name in [
        ("静音", mute_var, "set_auto_mute"),
        ("免打扰", quiet_var, "set_quiet_mode"),
        ("纯文本省流", text_first_var, "set_text_first_quiz"),
        ("防睡眠", nosleep_var, "set_prevent_sleep"),
    ]:
        tk.Checkbutton(
            cfg2,
            text=txt_lbl,
            variable=bvar,
            command=lambda v=bvar, a=act_name: (None if state_holder["syncing"] else call_ctrl(a, {"value": bool(v.get())})),
            bg=bg,
            fg=fg,
            selectcolor="#253047",
            activebackground=bg,
            activeforeground=fg,
        ).pack(side="left", padx=(0, 4))

    # 开关行 3：倍速 + 刷完动作 + 刷课上限
    cfg3 = tk.Frame(body, bg=bg)
    cfg3.pack(fill="x", pady=(0, 5))
    tk.Label(cfg3, text="倍速:", bg=bg, fg="#A0AABF").pack(side="left")
    rate_var = tk.StringVar(value="1.0x")
    rate_cb = ttk.Combobox(cfg3, textvariable=rate_var, values=["1.0x", "1.25x", "1.5x", "2.0x"], width=5, state="readonly")
    rate_cb.bind("<<ComboboxSelected>>", lambda _e: (None if state_holder["syncing"] else call_ctrl("set_playback_rate", {"rate": float(rate_var.get().replace("x", ""))})))
    rate_cb.pack(side="left", padx=(2, 8))

    tk.Label(cfg3, text="上限:", bg=bg, fg="#A0AABF").pack(side="left")
    max_var = tk.StringVar(value="0")

    def on_max_apply(_e=None) -> None:
        if state_holder["syncing"]:
            return
        try:
            call_ctrl("set_max_videos", {"max_videos": int(max_var.get())})
        except Exception:
            pass

    max_spin = tk.Spinbox(cfg3, from_=0, to=200, width=4, textvariable=max_var, command=on_max_apply, bg="#242A38", fg=fg, bd=0)
    max_spin.bind("<Return>", on_max_apply)
    max_spin.bind("<FocusOut>", on_max_apply)
    max_spin.pack(side="left", padx=(2, 8))

    tk.Label(cfg3, text="刷完:", bg=bg, fg="#A0AABF").pack(side="left")
    after_var = tk.StringVar(value="无")
    after_cb = ttk.Combobox(cfg3, textvariable=after_var, values=["无", "锁屏", "睡眠"], width=4, state="readonly")

    def on_after_sel(_e=None) -> None:
        if state_holder["syncing"]:
            return
        mp = {"无": "none", "锁屏": "lock", "睡眠": "sleep"}
        call_ctrl("set_after_finish", {"after_finish": mp.get(after_var.get(), "none")})

    after_cb.bind("<<ComboboxSelected>>", on_after_sel)
    after_cb.pack(side="left", padx=(2, 0))

    # 按钮行 1
    row1 = tk.Frame(body, bg=bg)
    row1.pack(fill="x", pady=(0, 4))

    def on_pause_resume() -> None:
        if state_holder["state"] == "PAUSED_NEED_USER":
            act = "resume_after_manual"
        elif state_holder["state"] in ("PAUSED", "WAITING_QUIZ"):
            act = "resume"
        else:
            act = "pause"
        call_ctrl(act)

    pause_btn = tk.Button(row1, text="暂停", bg=btn_bg, fg=fg, bd=0, pady=4, command=on_pause_resume)
    pause_btn.pack(side="left", fill="x", expand=True, padx=(0, 4))
    tk.Button(row1, text="切下一集", bg=btn_bg, fg=fg, bd=0, pady=4, command=lambda: call_ctrl("next_video")).pack(
        side="left", fill="x", expand=True, padx=(0, 4)
    )

    def on_switch_tab_click() -> None:
        def _fetch_tabs() -> None:
            try:
                res = client.request("/api/targets", {})
                tabs = res.get("web_targets") or []
            except Exception:
                tabs = []

            def _show_menu() -> None:
                if not tabs:
                    show_toast("未在 9222 端口发现可切换的网页标签页")
                    return
                menu = tk.Menu(root, tearoff=0, bg="#242A38", fg=fg)
                for t in tabs[:12]:
                    lbl = (t.get("title") or t.get("url") or "未命名")[:38]
                    tid = t.get("id") or ""
                    menu.add_command(label=lbl, command=lambda tab_id=tid: call_ctrl("switch_web_tab", {"tab_id": tab_id}))
                menu.tk_popup(root.winfo_rootx() + 180, root.winfo_rooty() + 210)

            root.after(0, _show_menu)

        threading.Thread(target=_fetch_tabs, daemon=True).start()

    tk.Button(row1, text="热切页(0Token)", bg=btn_bg, fg=fg, bd=0, pady=4, command=on_switch_tab_click).pack(
        side="left", fill="x", expand=True
    )

    # 按钮行 2
    row2 = tk.Frame(body, bg=bg)
    row2.pack(fill="x", pady=(0, 5))

    def on_pick_click() -> None:
        show_toast("3 秒内将鼠标移到桌面端“下一集”按钮上...")

        def _worker() -> None:
            try:
                res = client.request("/api/pick_next_point", {"delay_sec": 3.0}, timeout=8.0)
                if res.get("ok") and res.get("point"):
                    root.after(0, lambda: show_toast(f"已保存下一集坐标：{res['point']}"))
                else:
                    msg = res.get("error") or "拾取失败"
                    root.after(0, lambda: show_toast(msg[:45]))
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def on_diag_click() -> None:
        def _worker() -> None:
            try:
                res = client.request("/api/diagnostics", {})
                if res.get("ok") and res.get("report"):
                    report_text = res["report"]

                    def _copy() -> None:
                        root.clipboard_clear()
                        root.clipboard_append(report_text)
                        show_toast("已复制脱敏诊断报告，可粘贴到 GitHub Issue！")

                    root.after(0, _copy)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def on_open_reports_click() -> None:
        call_ctrl("open_reports_dir")
        show_toast("已打开最新复盘报告 / 复盘目录")

    tk.Button(row2, text="拾取坐标", bg=btn_bg, fg=fg, bd=0, pady=4, command=on_pick_click).pack(
        side="left", fill="x", expand=True, padx=(0, 3)
    )
    tk.Button(row2, text="打开复盘", bg=btn_bg, fg=fg, bd=0, pady=4, command=on_open_reports_click).pack(
        side="left", fill="x", expand=True, padx=(0, 3)
    )
    tk.Button(row2, text="复制诊断", bg=btn_bg, fg=fg, bd=0, pady=4, command=on_diag_click).pack(
        side="left", fill="x", expand=True, padx=(0, 3)
    )
    tk.Button(row2, text="停止", bg="#5C2329", fg="#FFFFFF", bd=0, pady=4, command=lambda: call_ctrl("stop")).pack(
        side="left", fill="x", expand=True
    )

    log_text = tk.Text(body, height=6, bg="#0F1118", fg="#B7C0D1", bd=0, font=("Consolas", 9), state="disabled")
    log_text.pack(fill="both", expand=True)

    def refresh() -> None:
        try:
            res = client.request("/api/status", {"log_limit": 10}, timeout=2.0)
            st = res.get("status") or {}
            dur = st.get("duration_tracker") or {}
            cur_state = st.get("state", "IDLE")
            state_holder["state"] = cur_state
            badge_var.set(cur_state)

            latest = st.get("latest_version") or ""
            if latest and not update_lbl.winfo_ismapped():
                update_var.set(f"有新版 v{latest}")
                update_lbl.pack(side="left", padx=(6, 0))

            if st.get("needs_manual_action"):
                warn_var.set(f"需要人工处理：{st.get('last_error') or '请处理后点击继续'}")
                if not manual_frame.winfo_ismapped():
                    manual_frame.pack(fill="x", pady=(0, 6), before=video_lbl)
                    if not state_holder["collapsed"]:
                        root.geometry(f"{win_w}x{expanded_h + 70}")
            elif manual_frame.winfo_ismapped():
                manual_frame.pack_forget()
                if not state_holder["collapsed"]:
                    root.geometry(f"{win_w}x{expanded_h}")

            video_var.set(f"当前视频：{st.get('current_video_title') or '未识别'}")
            rec = dur.get("recorded_duration_sec")
            rem = dur.get("remaining_sec")
            timer_var.set(f"记录时长：{_fmt_sec(rec)} | 剩余：{_fmt_sec(rem)}")
            if rec and rem is not None and float(rec) > 0:
                progress["value"] = max(0, min(100, (1.0 - float(rem) / float(rec)) * 100))
            else:
                progress["value"] = 0
            stats_var.set(
                f"已看:{st.get('videos_completed', 0)} | 答题:{st.get('quizzes_answered', 0)}(缓存{st.get('cache_hits', 0)}) | 跳过语音:{st.get('speech_skipped_count', 0)}"
            )
            pause_btn.config(text="恢复" if cur_state in ("PAUSED", "PAUSED_NEED_USER", "WAITING_QUIZ") else "暂停")
            state_holder["syncing"] = True
            check_var.set(bool(st.get("check_mode", True)))
            mute_var.set(bool(st.get("auto_mute", False)))
            quiet_var.set(bool(st.get("quiet_mode", False)))
            text_first_var.set(bool(st.get("text_first_quiz", True)))
            nosleep_var.set(bool(st.get("prevent_sleep", True)))
            if root.focus_get() != delay_spin:
                delay_var.set(str(st.get("post_video_delay_sec", 1.5)))
            if root.focus_get() != max_spin:
                max_var.set(str(st.get("max_videos", 0)))
            r_str = f"{float(st.get('playback_rate', 1.0)):g}x"
            if "." not in r_str:
                r_str = r_str.replace("x", ".0x")
            rate_var.set(r_str)
            after_rev = {"none": "无", "lock": "锁屏", "sleep": "睡眠"}
            after_var.set(after_rev.get(str(st.get("after_finish_action", "none")), "无"))
            state_holder["syncing"] = False
            state_holder["offline_count"] = 0

            logs = res.get("logs") or []
            log_text.config(state="normal")
            log_text.delete("1.0", "end")
            log_text.insert("end", "\n".join(logs))
            log_text.see("end")
            log_text.config(state="disabled")
        except Exception:
            state_holder["offline_count"] += 1
            badge_var.set("离线")
            if state_holder["offline_count"] >= 8:
                root.destroy()
                return
        root.after(1000, refresh)

    refresh()
    root.mainloop()


def main() -> None:
    parser = argparse.ArgumentParser(description="dsh-courseskip 桌面调试悬浮窗")
    parser.add_argument("--api", required=True, help="守护进程本地 HTTP 地址")
    parser.add_argument("--token", default="", help="鉴权令牌")
    args = parser.parse_args()

    client = OverlayApiClient(args.api, args.token)
    try:
        import PySide6  # noqa: F401
        run_pyside6_overlay(client)
    except Exception:
        run_tkinter_overlay(client)


if __name__ == "__main__":
    main()
