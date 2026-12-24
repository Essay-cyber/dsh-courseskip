# -*- coding: utf-8 -*-
"""dsh-courseskip Python 核心引擎、时长记录器、检查模式与提醒器单元测试。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
import wave

os.environ["DSH_COURSESKIP_HEADLESS_ALERTS"] = "1"
os.environ["DSH_COURSESKIP_NO_OVERLAY"] = "1"
os.environ["DSH_COURSESKIP_NO_UPDATE_CHECK"] = "1"

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON_DIR = os.path.join(PLUGIN_ROOT, "python")
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

from engine import CourseSkipEngine, DurationTracker
from notifier import Notifier


class FakeWebBackend:
    """用于无浏览器环境下测试刷课状态机与自动答题的模拟后端。"""

    def __init__(self) -> None:
        self.cdp_port = 9222
        self.videos = [
            {"title": "第1讲 绪论", "duration": 1.2, "ended": False},
            {"title": "第2讲 核心原理", "duration": 1.2, "ended": False},
        ]
        self.index = 0
        self.submitted_answers = []

    def connect(self, tab_id: str = "", title_keyword: str = ""):
        return {"id": "tab-1", "title": self.videos[self.index]["title"], "url": "https://course.example/1"}

    def disconnect(self):
        pass

    def probe_state(self, auto_mute: bool = False):
        v = self.videos[self.index]
        return {
            "title": v["title"],
            "url": f"https://course.example/{self.index + 1}",
            "video": {"found": True, "duration": v["duration"], "currentTime": 0.0, "remaining": v["duration"], "ended": v["ended"]},
            "quiz": {"detected": False},
        }

    def capture_screenshot(self, out_path: str):
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n")
        return {"path": out_path, "width": 640, "height": 360, "was_minimized": False}

    def click_next_video(self, custom_selector: str = ""):
        if self.index + 1 < len(self.videos):
            self.index += 1
            return {"clicked": True, "via": "mock"}
        return {"clicked": False, "reason": "no more videos"}

    def submit_quiz_answer(self, selected_options=None, text_answer=""):
        self.submitted_answers.append({"selected": list(selected_options or []), "text": text_answer})
        return {"ok": True, "clicked_options": list(selected_options or []), "submitted": True}


class TestCourseSkipEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = CourseSkipEngine(state_dir=self.tmp.name, default_config={"checkMode": True, "postVideoDelaySec": 0.3})
        self.fake_web = FakeWebBackend()
        self.engine.web_backend = self.fake_web

    def tearDown(self) -> None:
        self.engine.stop(silent=True)
        self.tmp.cleanup()

    def test_duration_tracker_record_pause_resume_and_clear(self) -> None:
        tracker = DurationTracker()
        tracker.record(10.0, "测试视频")
        self.assertTrue(tracker.active)
        self.assertEqual(tracker.recorded_duration_sec, 10.0)

        tracker.pause()
        rem1 = tracker.remaining_sec()
        time.sleep(0.15)
        rem2 = tracker.remaining_sec()
        self.assertAlmostEqual(rem1, rem2, places=2)

        tracker.resume()
        prev = tracker.clear_previous()
        self.assertIsNotNone(prev)
        self.assertFalse(tracker.active)
        self.assertIsNone(tracker.recorded_duration_sec)
        self.assertEqual(tracker.cleared_count, 1)

    def test_notifier_generates_valid_wav_files(self) -> None:
        notifier = Notifier(self.tmp.name)
        for wav_path in (notifier.error_wav, notifier.completed_wav):
            self.assertTrue(os.path.exists(wav_path))
            with wave.open(wav_path, "rb") as wf:
                self.assertGreater(wf.getnframes(), 1000)

        notifier.notify_error("异常测试", "发生错误")
        notifier.notify_completed("完成测试", "刷课结束")
        self.assertEqual(len(notifier.history), 2)
        self.assertEqual(notifier.history[0]["kind"], "error")
        self.assertEqual(notifier.history[1]["kind"], "completed")

    def test_check_mode_two_stage_and_unanswerable(self) -> None:
        self.engine.mode = "web"
        self.engine.state = "WAITING_QUIZ"
        self.engine.check_mode = True
        self.engine.pending_quiz = {"screenshot_path": os.path.join(self.tmp.name, "q.png")}

        # 阶段 1：初答被检查模式拦截，不提交
        res1 = self.engine.answer_quiz({"stage": "draft", "selected_options": ["A"], "reasoning": "初步选择 A"})
        self.assertTrue(res1["ok"])
        self.assertTrue(res1.get("needs_check"))
        self.assertEqual(len(self.fake_web.submitted_answers), 0)

        # 阶段 2：复核后发现错误，修正为 B 并正式提交
        res2 = self.engine.answer_quiz(
            {
                "stage": "verified",
                "selected_options": ["B"],
                "self_check_notes": "重看题干发现问的是'不正确'的选项，应改选 B",
                "corrected": True,
            }
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(len(self.fake_web.submitted_answers), 1)
        self.assertEqual(self.fake_web.submitted_answers[0]["selected"], ["B"])
        self.assertEqual(self.engine.quizzes_answered, 1)
        self.assertEqual(self.engine.quizzes_corrected, 1)

        # 无法回答 -> 触发弹窗与警示音效并暂停
        res3 = self.engine.answer_quiz({"unanswerable": True, "unanswerable_reason": "图片模糊无法辨认公式"})
        self.assertTrue(res3["ok"])
        self.assertTrue(res3.get("unanswerable"))
        self.assertEqual(self.engine.state, "PAUSED_NEED_USER")
        self.assertEqual(self.engine.notifier.history[-1]["kind"], "error")

    def test_video_timer_clear_switch_and_complete(self) -> None:
        res = self.engine.start({"mode": "web", "post_video_delay_sec": 0.3, "show_overlay": False})
        self.assertTrue(res["ok"])

        # 等待 2 个短视频自动计时结束 -> 删除上一个时长记录 -> 切下一集 -> 全部完成
        ev = self.engine.wait_event(timeout_sec=12.0)
        self.assertEqual(ev["event"], "completed")
        self.assertEqual(self.engine.state, "COMPLETED")
        self.assertEqual(self.engine.videos_completed, 2)
        self.assertGreaterEqual(self.engine.tracker.cleared_count, 2)
        self.assertEqual(self.engine.notifier.history[-1]["kind"], "completed")

    def test_noop_next_click_prevents_fake_count(self) -> None:
        # 模拟“点下一集返回 clicked=True 但页面实际未跳转”的场景
        self.fake_web.videos = [{"title": "6.1 数据存储", "duration": 0.5, "ended": True}]
        self.fake_web.click_next_video = lambda custom_selector="": {"clicked": True, "via": "noop"}
        res = self.engine.start({"mode": "web", "post_video_delay_sec": 0.2, "show_overlay": False})
        self.assertTrue(res["ok"])

        ev = self.engine.wait_event(timeout_sec=10.0)
        self.assertEqual(ev["event"], "exception")
        self.assertEqual(self.engine.state, "PAUSED_NEED_USER")
        self.assertEqual(self.engine.videos_completed, 0)

    def test_restart_does_not_deadlock(self) -> None:
        t0 = time.monotonic()
        self.assertTrue(self.engine.start({"mode": "web", "post_video_delay_sec": 0.5, "show_overlay": False})["ok"])
        time.sleep(0.2)
        self.assertTrue(self.engine.start({"mode": "web", "post_video_delay_sec": 0.5, "show_overlay": False})["ok"])
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.5)

    def test_desktop_answer_quiz_rejects_missing_coordinates(self) -> None:
        self.engine.mode = "desktop"
        self.engine.state = "WAITING_QUIZ"
        self.engine.check_mode = False
        res = self.engine.answer_quiz({"stage": "verified", "selected_options": ["A"]})
        self.assertFalse(res["ok"])
        self.assertIn("click_points", res["error"])
        self.assertEqual(self.engine.quizzes_answered, 0)
        self.assertEqual(self.engine.state, "WAITING_QUIZ")

    def test_profile_memory_report_and_redacted_diagnostics(self) -> None:
        # 1. 启动并修改自动静音与免打扰，验证平台记忆持久化
        self.assertTrue(self.engine.start({"mode": "web", "post_video_delay_sec": 0.3, "show_overlay": False})["ok"])
        self.assertTrue(self.engine.control("set_auto_mute", {"value": True})["ok"])
        self.assertTrue(self.engine.control("set_quiet_mode", {"value": True})["ok"])
        self.assertTrue(self.engine.notifier.quiet_mode)
        saved = self.engine.profile_store.get(self.engine.profile_key)
        self.assertEqual(saved.get("auto_mute"), True)
        self.assertEqual(saved.get("quiet_mode"), True)

        # 2. 记录视频并导出 Markdown 复盘报告
        self.engine.report_writer.record_video("测试课时1", 120.0)
        exp = self.engine.control("export_report")
        self.assertTrue(exp["ok"])
        self.assertTrue(os.path.exists(exp["report_path"]))

        # 3. 脱敏诊断报告隐藏本机用户名与邮箱
        self.engine.log(r"测试敏感日志 C:\Users\AliceSecret\Desktop user@example.com token=secret123")
        diag = self.engine.get_diagnostics()
        self.assertTrue(diag["ok"])
        self.assertNotIn("AliceSecret", diag["report"])
        self.assertNotIn("user@example.com", diag["report"])
        self.assertNotIn("secret123", diag["report"])
        self.assertIn("<USER>", diag["report"])
        self.assertIn("<EMAIL>", diag["report"])

    def test_unipus_speech_skip_and_retry_with_correct_answer(self):
        class FakeUnipusBackend:
            def __init__(self):
                self.page = "speech"
                self.submitted_history = []
                self.redo_called = 0

            def connect(self, tab_id="", title_keyword=""):
                return {"id": "u1", "title": "U校园口语练习", "url": "https://ucontent.unipus.cn/course/1"}

            def disconnect(self):
                pass

            def set_keepalive_active(self, active):
                pass

            def set_force_mute(self, enabled):
                pass

            def probe_state(self, auto_mute=False):
                if self.page == "speech":
                    return {
                        "title": "Unit 1 Speaking",
                        "url": "https://ucontent.unipus.cn/course/1/speaking",
                        "video": {"found": False, "duration": 0, "currentTime": 0, "remaining": 0, "paused": False, "ended": False, "src": ""},
                        "quiz": {"detected": False},
                        "speech_task": {"detected": True, "reason": "开始录音"},
                    }
                return {
                    "title": "Unit 1 Quiz",
                    "url": "https://ucontent.unipus.cn/course/1/quiz",
                    "video": {"found": True, "duration": 100, "currentTime": 10, "remaining": 90, "paused": False, "ended": False, "src": "u.mp4"},
                    "quiz": {"detected": False},
                    "speech_task": {"detected": False, "reason": ""},
                }

            def click_next_video(self, custom_selector="", skip_strategies=None):
                self.page = "quiz"
                return {"clicked": True, "via": "keyword_match", "text": "下一页"}

            def submit_quiz_answer(self, selected_options=None, text_answer=""):
                self.submitted_history.append((list(selected_options or []), text_answer))
                return {"ok": True, "submitted": True}

            def probe_feedback_and_correct_answers(self):
                return {
                    "has_feedback": True,
                    "all_correct": False,
                    "has_redo_button": True,
                    "correct_options": ["C"],
                    "correct_texts": [],
                }

            def click_redo_quiz(self):
                self.redo_called += 1
                return {"clicked": True, "label": "再做一次"}

        fake = FakeUnipusBackend()
        self.engine.web_backend = fake
        res = self.engine.start({"mode": "web", "check_mode": False, "enable_alerts": False})
        self.assertTrue(res["ok"])
        self.assertTrue(self.engine.retry_with_correct_answer)
        self.assertTrue(self.engine.skip_speech_tasks)

        # 等待 _loop 自动跳过语音输入页并记录日志/复盘
        for _ in range(30):
            if self.engine.speech_skipped_count >= 1 and fake.page == "quiz":
                break
            time.sleep(0.2)
        self.assertEqual(self.engine.speech_skipped_count, 1)
        self.assertEqual(fake.page, "quiz")
        self.assertTrue(any("语音输入跳过" in line for line in self.engine.get_logs(20)))

        # 试做提交 ["A"] -> 自动读取系统正确答案 ["C"] -> 点重做 -> 自动修正提交 ["C"]
        self.engine.pending_quiz = {"summary": "U校园测试题"}
        ans = self.engine.answer_quiz({"stage": "verified", "selected_options": ["A"]})
        self.assertTrue(ans["ok"])
        self.assertTrue(ans["corrected"])
        self.assertEqual(fake.redo_called, 1)
        self.assertEqual(fake.submitted_history, [(["A"], ""), (["C"], "")])
        self.assertEqual(ans["submitted_options"], ["C"])

        # 导出的 Markdown 报告包含跳过的语音任务章节
        exp = self.engine.control("export_report")
        self.assertTrue(exp["ok"])
        with open(exp["report_path"], "r", encoding="utf-8") as f:
            md = f.read()
        self.assertIn("跳过的语音/口语任务", md)
        self.assertIn("Unit 1 Speaking", md)

    def test_quiz_cache_text_first_playback_rate_and_tab_switch(self):
        class FakeSmartWebBackend:
            def __init__(self):
                self.tab = {"id": "t1", "title": "课程A", "url": "https://example.edu/courseA"}
                self.capture_calls = 0
                self.submitted = []
                self.rate = 1.0
                self.quiz_active = True
                self.quiz_text = "下列哪一项是 Python 中用于定义函数的关键字？ A. func B. def C. lambda D. class"

            def connect(self, tab_id="", title_keyword=""):
                if tab_id == "t2":
                    self.tab = {"id": "t2", "title": "课程B", "url": "https://example.edu/courseB"}
                return dict(self.tab)

            def disconnect(self):
                pass

            def set_keepalive_active(self, active):
                pass

            def set_force_mute(self, enabled):
                pass

            def set_playback_rate(self, rate):
                self.rate = rate
                return True

            def capture_screenshot(self, out_path):
                self.capture_calls += 1
                return {"path": out_path, "width": 800, "height": 600}

            def probe_state(self, auto_mute=False, playback_rate=1.0):
                if self.quiz_active:
                    return {
                        "title": self.tab["title"],
                        "url": self.tab["url"],
                        "video": {"found": False, "duration": 0, "currentTime": 0, "remaining": 0, "paused": False, "ended": False, "src": ""},
                        "quiz": {
                            "detected": True,
                            "text_preview": self.quiz_text,
                            "option_count": 4,
                            "options": ["A. func", "B. def", "C. lambda", "D. class"],
                            "has_visual_media": False,
                        },
                        "speech_task": {"detected": False},
                    }
                return {
                    "title": self.tab["title"],
                    "url": self.tab["url"],
                    "video": {"found": True, "duration": 60, "currentTime": 10, "remaining": 50 / max(0.5, playback_rate), "paused": False, "ended": False, "src": "v.mp4"},
                    "quiz": {"detected": False},
                    "speech_task": {"detected": False},
                }

            def submit_quiz_answer(self, selected_options=None, text_answer=""):
                self.submitted.append(list(selected_options or []))
                self.quiz_active = False
                return {"ok": True, "submitted": True}

        fake = FakeSmartWebBackend()
        self.engine.web_backend = fake
        res = self.engine.start({"mode": "web", "check_mode": False, "enable_alerts": False, "text_first_quiz": True})
        self.assertTrue(res["ok"])

        # 1. 纯文本题（无图片/公式）应跳过截屏直接推送 quiz_detected（省 ~85% Token）
        ev = self.engine.wait_event(timeout_sec=5.0)
        self.assertEqual(ev["event"], "quiz_detected")
        self.assertEqual(ev.get("screenshot_path"), "")
        self.assertEqual(fake.capture_calls, 0)

        # 2. 首次作答并自动写入本地题库缓存
        ans = self.engine.answer_quiz({"stage": "verified", "selected_options": ["B"]})
        self.assertTrue(ans["ok"])
        self.assertEqual(self.engine.quiz_cache.count(), 1)

        # 3. 再次遇到同一道题（换了 URL）：本地题库 0 Token 秒答命中，无需唤醒 DeepSeek
        fake.tab["url"] = "https://example.edu/courseA/review"
        fake.quiz_active = True
        for _ in range(25):
            if self.engine.cache_hits >= 1:
                break
            time.sleep(0.2)
        self.assertEqual(self.engine.cache_hits, 1)
        self.assertEqual(fake.submitted, [["B"], ["B"]])
        self.assertEqual(fake.capture_calls, 0)

        # 4. 倍速、刷完动作、热切标签页、打开复盘目录
        self.assertTrue(self.engine.control("set_playback_rate", {"rate": 1.5})["ok"])
        self.assertAlmostEqual(fake.rate, 1.5)
        self.assertTrue(self.engine.control("set_after_finish", {"after_finish": "lock"})["ok"])
        sw = self.engine.control("switch_web_tab", {"tab_id": "t2"})
        self.assertTrue(sw["ok"])
        self.assertIn("课程B", sw["status"]["current_video_title"])
        op = self.engine.control("open_reports_dir")
        self.assertTrue(op["ok"])


if __name__ == "__main__":
    unittest.main()
