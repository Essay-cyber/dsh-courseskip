# -*- coding: utf-8 -*-
"""
dsh-courseskip 桌面调试悬浮窗。

设计目标：
- 启动刷课后自动置顶显示在桌面右下/右上角，支持拖动与迷你折叠模式；
- 实时展示运行状态、当前视频标题、已记录时长与剩余倒计时、统计数据；
- 提供交互式调试控件：暂停/恢复、强制切下一集、检查模式实时开关、
  视频结束后延迟秒数微调（1~2s）、截屏测试、警示音效测试、实时调试日志；
- 优先使用 PySide6 渲染；若当前 Python 未安装 PySide6，自动回退至 Python 内置
  tkinter 深色主题悬浮窗，确保零额外依赖即可开箱即用。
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

    def request(self, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["X-CourseSkip-Token"] = self.token
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="GET" if data is None else "POST")
        with urllib.request.urlopen(req, timeout=4.0) as resp:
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
    from PySide6.QtCore import Qt, QTimer, QPoint
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QDoubleSpinBox,
        QHBoxLayout,
        QLabel,
        QPlainTextEdit,
        QProgressBar,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )

    class FloatingWindow(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle("dsh-courseskip 调试悬浮窗")
            self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool)
            self.setWindowOpacity(0.94)
            self.setFixedWidth(340)
            self._drag_pos: Optional[QPoint] = None
            self._collapsed = False
            self._last_state = "IDLE"
            self._syncing = False
            self._offline_count = 0

            self.setStyleSheet(
                """
                QWidget { background-color: #161922; color: #E6EAF2; font-family: "Microsoft YaHei UI", sans-serif; font-size: 12px; }
                QLabel#Title { font-size: 13px; font-weight: bold; color: #7CC4FA; }
                QLabel#Badge { background-color: #253047; border-radius: 4px; padding: 2px 6px; color: #9AE6B4; }
                QPushButton { background-color: #262C3D; border: 1px solid #384159; border-radius: 5px; padding: 4px 8px; }
                QPushButton:hover { background-color: #343D54; }
                QPushButton#Danger { background-color: #5C2329; border-color: #8A333C; }
                QProgressBar { background-color: #242A38; border: none; border-radius: 3px; height: 8px; text-align: center; }
                QProgressBar::chunk { background-color: #4EA8DE; border-radius: 3px; }
                QPlainTextEdit { background-color: #0F1118; border: 1px solid #2A3142; border-radius: 4px; font-family: Consolas, monospace; font-size: 11px; color: #B7C0D1; }
                """
            )

            root = QVBoxLayout(self)
            root.setContentsMargins(10, 8, 10, 10)
            root.setSpacing(6)

            # 顶部栏
            top = QHBoxLayout()
            self.title_lbl = QLabel("dsh-courseskip 调试窗")
            self.title_lbl.setObjectName("Title")
            self.badge_lbl = QLabel("IDLE")
            self.badge_lbl.setObjectName("Badge")
            self.btn_fold = QPushButton("折叠")
            self.btn_fold.setFixedWidth(44)
            self.btn_fold.clicked.connect(self.toggle_fold)
            self.btn_close = QPushButton("×")
            self.btn_close.setFixedWidth(26)
            self.btn_close.clicked.connect(self.close)
            top.addWidget(self.title_lbl)
            top.addStretch(1)
            top.addWidget(self.badge_lbl)
            top.addWidget(self.btn_fold)
            top.addWidget(self.btn_close)
            root.addLayout(top)

            # 折叠内容容器
            self.body = QWidget()
            body_lay = QVBoxLayout(self.body)
            body_lay.setContentsMargins(0, 0, 0, 0)
            body_lay.setSpacing(6)

            self.video_lbl = QLabel("当前视频：等待绑定...")
            self.video_lbl.setWordWrap(True)
            self.timer_lbl = QLabel("记录时长：--:-- | 剩余：--:--")
            self.progress = QProgressBar()
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            self.stats_lbl = QLabel("已看：0 节 | 已答：0 题 | 纠错：0 次")

            body_lay.addWidget(self.video_lbl)
            body_lay.addWidget(self.timer_lbl)
            body_lay.addWidget(self.progress)
            body_lay.addWidget(self.stats_lbl)

            # 检查模式与延迟设置
            cfg_row = QHBoxLayout()
            self.chk_check = QCheckBox("检查模式(答题复核)")
            self.chk_check.stateChanged.connect(self.on_toggle_check)
            cfg_row.addWidget(self.chk_check)
            cfg_row.addStretch(1)
            cfg_row.addWidget(QLabel("切集延迟(s):"))
            self.spin_delay = QDoubleSpinBox()
            self.spin_delay.setRange(0.5, 5.0)
            self.spin_delay.setSingleStep(0.5)
            self.spin_delay.setValue(1.5)
            self.spin_delay.valueChanged.connect(self.on_change_delay)
            cfg_row.addWidget(self.spin_delay)
            body_lay.addLayout(cfg_row)

            # 控制按钮行 1
            row1 = QHBoxLayout()
            self.btn_pause = QPushButton("暂停")
            self.btn_pause.clicked.connect(self.on_pause_resume)
            self.btn_next = QPushButton("切下一集")
            self.btn_next.clicked.connect(lambda: self._call_control("next_video"))
            self.btn_shot = QPushButton("截屏测试")
            self.btn_shot.clicked.connect(self.on_capture)
            row1.addWidget(self.btn_pause)
            row1.addWidget(self.btn_next)
            row1.addWidget(self.btn_shot)
            body_lay.addLayout(row1)

            # 控制按钮行 2
            row2 = QHBoxLayout()
            self.btn_alert = QPushButton("测试警示音")
            self.btn_alert.clicked.connect(lambda: self._call_control("test_alert", {"alert_kind": "error"}))
            self.btn_stop = QPushButton("停止刷课")
            self.btn_stop.setObjectName("Danger")
            self.btn_stop.clicked.connect(lambda: self._call_control("stop"))
            row2.addWidget(self.btn_alert)
            row2.addWidget(self.btn_stop)
            body_lay.addLayout(row2)

            self.log_box = QPlainTextEdit()
            self.log_box.setReadOnly(True)
            self.log_box.setFixedHeight(110)
            body_lay.addWidget(self.log_box)

            root.addWidget(self.body)

            screen = QApplication.primaryScreen().availableGeometry()
            self.move(screen.right() - 360, screen.top() + 60)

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
            act = "resume" if self._last_state in ("PAUSED", "PAUSED_NEED_USER", "WAITING_QUIZ") else "pause"
            self._call_control(act)

        def on_toggle_check(self) -> None:
            if self._syncing:
                return
            self._call_control("set_check_mode", {"value": self.chk_check.isChecked()})

        def on_change_delay(self, val: float) -> None:
            if self._syncing:
                return
            self._call_control("set_delay", {"delay_sec": float(val)})

        def on_capture(self) -> None:
            def _worker() -> None:
                try:
                    client.request("/api/capture", {"reason": "overlay_debug"})
                except Exception:
                    pass

            threading.Thread(target=_worker, daemon=True).start()

        def refresh(self) -> None:
            try:
                res = client.request("/api/status", {"log_limit": 12})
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
                f"已看：{st.get('videos_completed', 0)} 节 | 已答：{st.get('quizzes_answered', 0)} 题 | 纠错：{st.get('quizzes_corrected', 0)} 次"
            )
            self.btn_pause.setText("恢复" if self._last_state in ("PAUSED", "PAUSED_NEED_USER", "WAITING_QUIZ") else "暂停")
            self._syncing = True
            self.chk_check.setChecked(bool(st.get("check_mode", True)))
            if not self.spin_delay.hasFocus():
                self.spin_delay.setValue(float(st.get("post_video_delay_sec", 1.5)))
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
        root.attributes("-alpha", 0.94)
    except Exception:
        pass

    bg = "#161922"
    fg = "#E6EAF2"
    accent = "#7CC4FA"
    btn_bg = "#262C3D"
    root.configure(bg=bg)

    screen_w = root.winfo_screenwidth()
    win_w = 345
    root.geometry(f"{win_w}x345+{screen_w - win_w - 24}+60")

    drag = {"x": 0, "y": 0}
    state_holder = {"state": "IDLE", "collapsed": False, "syncing": False, "offline_count": 0}

    def start_move(event) -> None:
        drag["x"] = event.x
        drag["y"] = event.y

    def do_move(event) -> None:
        x = root.winfo_x() + (event.x - drag["x"])
        y = root.winfo_y() + (event.y - drag["y"])
        root.geometry(f"+{x}+{y}")

    # 顶栏
    header = tk.Frame(root, bg="#1F2433", padx=8, pady=6)
    header.pack(fill="x")
    header.bind("<ButtonPress-1>", start_move)
    header.bind("<B1-Motion>", do_move)

    title_lbl = tk.Label(header, text="dsh-courseskip 调试窗", bg="#1F2433", fg=accent, font=("Microsoft YaHei UI", 10, "bold"))
    title_lbl.pack(side="left")
    title_lbl.bind("<ButtonPress-1>", start_move)
    title_lbl.bind("<B1-Motion>", do_move)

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
            root.geometry(f"{win_w}x345")

    fold_btn = tk.Button(header, text="折叠", bg=btn_bg, fg=fg, bd=0, padx=6, command=toggle_fold)
    fold_btn.pack(side="right", padx=(4, 0))

    badge_var = tk.StringVar(value="IDLE")
    badge_lbl = tk.Label(header, textvariable=badge_var, bg="#253047", fg="#9AE6B4", padx=6, pady=1, font=("Consolas", 9, "bold"))
    badge_lbl.pack(side="right", padx=(4, 0))

    video_var = tk.StringVar(value="当前视频：等待绑定...")
    timer_var = tk.StringVar(value="记录时长：--:-- | 剩余：--:--")
    stats_var = tk.StringVar(value="已看：0 节 | 已答：0 题 | 纠错：0 次")

    tk.Label(body, textvariable=video_var, bg=bg, fg=fg, anchor="w", justify="left", wraplength=320).pack(fill="x", pady=(0, 3))
    tk.Label(body, textvariable=timer_var, bg=bg, fg="#A3D5FF", anchor="w").pack(fill="x", pady=(0, 4))

    style = ttk.Style()
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure("Course.Horizontal.TProgressbar", troughcolor="#242A38", background="#4EA8DE", thickness=8)
    progress = ttk.Progressbar(body, style="Course.Horizontal.TProgressbar", maximum=100, value=0)
    progress.pack(fill="x", pady=(0, 5))

    tk.Label(body, textvariable=stats_var, bg=bg, fg="#C4CCDC", anchor="w").pack(fill="x", pady=(0, 6))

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

    # 检查模式 + 延迟配置行
    cfg_frame = tk.Frame(body, bg=bg)
    cfg_frame.pack(fill="x", pady=(0, 6))
    check_var = tk.BooleanVar(value=True)

    def on_check_toggle() -> None:
        if state_holder["syncing"]:
            return
        call_ctrl("set_check_mode", {"value": bool(check_var.get())})

    tk.Checkbutton(
        cfg_frame,
        text="检查模式(复核)",
        variable=check_var,
        command=on_check_toggle,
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
        cfg_frame,
        from_=0.5,
        to=5.0,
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
    tk.Label(cfg_frame, text="切集延迟(s):", bg=bg, fg="#A0AABF").pack(side="right", padx=(0, 4))

    # 按钮行 1
    row1 = tk.Frame(body, bg=bg)
    row1.pack(fill="x", pady=(0, 5))

    def on_pause_resume() -> None:
        act = "resume" if state_holder["state"] in ("PAUSED", "PAUSED_NEED_USER", "WAITING_QUIZ") else "pause"
        call_ctrl(act)

    pause_btn = tk.Button(row1, text="暂停", bg=btn_bg, fg=fg, bd=0, pady=4, command=on_pause_resume)
    pause_btn.pack(side="left", fill="x", expand=True, padx=(0, 4))
    tk.Button(row1, text="切下一集", bg=btn_bg, fg=fg, bd=0, pady=4, command=lambda: call_ctrl("next_video")).pack(
        side="left", fill="x", expand=True, padx=(0, 4)
    )
    def on_capture_click() -> None:
        def _worker() -> None:
            try:
                client.request("/api/capture", {"reason": "overlay_debug"})
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    tk.Button(
        row1,
        text="截屏测试",
        bg=btn_bg,
        fg=fg,
        bd=0,
        pady=4,
        command=on_capture_click,
    ).pack(side="left", fill="x", expand=True)

    # 按钮行 2
    row2 = tk.Frame(body, bg=bg)
    row2.pack(fill="x", pady=(0, 6))
    tk.Button(
        row2,
        text="测试警示音",
        bg=btn_bg,
        fg=fg,
        bd=0,
        pady=4,
        command=lambda: call_ctrl("test_alert", {"alert_kind": "error"}),
    ).pack(side="left", fill="x", expand=True, padx=(0, 4))
    tk.Button(
        row2,
        text="停止刷课",
        bg="#5C2329",
        fg="#FFFFFF",
        bd=0,
        pady=4,
        command=lambda: call_ctrl("stop"),
    ).pack(side="left", fill="x", expand=True)

    # 调试日志区
    log_text = tk.Text(body, height=7, bg="#0F1118", fg="#B7C0D1", bd=0, font=("Consolas", 9), state="disabled")
    log_text.pack(fill="both", expand=True)

    def refresh() -> None:
        try:
            res = client.request("/api/status", {"log_limit": 10})
            st = res.get("status") or {}
            dur = st.get("duration_tracker") or {}
            cur_state = st.get("state", "IDLE")
            state_holder["state"] = cur_state
            badge_var.set(cur_state)
            video_var.set(f"当前视频：{st.get('current_video_title') or '未识别'}")
            rec = dur.get("recorded_duration_sec")
            rem = dur.get("remaining_sec")
            timer_var.set(f"记录时长：{_fmt_sec(rec)} | 剩余：{_fmt_sec(rem)}")
            if rec and rem is not None and float(rec) > 0:
                progress["value"] = max(0, min(100, (1.0 - float(rem) / float(rec)) * 100))
            else:
                progress["value"] = 0
            stats_var.set(
                f"已看：{st.get('videos_completed', 0)} 节 | 已答：{st.get('quizzes_answered', 0)} 题 | 纠错：{st.get('quizzes_corrected', 0)} 次"
            )
            pause_btn.config(text="恢复" if cur_state in ("PAUSED", "PAUSED_NEED_USER", "WAITING_QUIZ") else "暂停")
            state_holder["syncing"] = True
            check_var.set(bool(st.get("check_mode", True)))
            if root.focus_get() != delay_spin:
                delay_var.set(str(st.get("post_video_delay_sec", 1.5)))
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
