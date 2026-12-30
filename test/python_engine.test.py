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
        self.engine = CourseSkipEngine(
            state_dir=self.tmp.name,
            default_config={"checkMode": True, "postVideoDelaySec": 0.3, "humanize": False},
        )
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

    def test_timed_exam_entry_page_pushes_enter_prompt_instead_of_hanging_as_video(self):
        class FakeExamEntryBackend:
            def connect(self, tab_id="", title_keyword=""):
                return {"id": "e1", "title": "自主学习效果测试1", "url": "https://www.yuketang.cn/ai-workspace/lms-graph/1/quiz/2"}

            def disconnect(self):
                pass

            def set_keepalive_active(self, active):
                pass

            def set_force_mute(self, enabled):
                pass

            def probe_state(self, auto_mute=False, playback_rate=1.0):
                return {
                    "title": "自主学习效果测试1",
                    "url": "https://www.yuketang.cn/ai-workspace/lms-graph/1/quiz/2",
                    "video": {"found": False, "duration": 0, "currentTime": 0, "remaining": 0, "paused": False, "ended": False, "src": ""},
                    "quiz": {"detected": False},
                    "quiz_entry": {"detected": True, "is_timed_exam": True, "button_text": "开始答题"},
                    "speech_task": {"detected": False},
                }

        self.engine.web_backend = FakeExamEntryBackend()
        res = self.engine.start({"mode": "web", "enable_alerts": False})
        self.assertTrue(res["ok"])
        ev = self.engine.wait_event(timeout_sec=5.0)
        self.assertEqual(ev["event"], "quiz_detected")
        self.assertEqual(self.engine.state, "WAITING_QUIZ")
        self.assertTrue(ev.get("quiz_entry", {}).get("detected"))
        self.assertTrue(ev.get("quiz_entry", {}).get("is_timed_exam"))
        self.assertIn("courseskip_enter_quiz", ev.get("status", {}).get("pending_quiz", {}).get("summary", ""))

    def test_enter_quiz_clicks_entry_and_resumes_check_flow(self):
        class FakeEnterBackend:
            def __init__(self):
                self.page = "entry"
                self.clicked_labels = []

            def connect(self, tab_id="", title_keyword=""):
                return {"id": "e1", "title": "自主学习效果测试1", "url": "https://www.yuketang.cn/ai-workspace/lms-graph/1/quiz/2"}

            def disconnect(self):
                pass

            def set_keepalive_active(self, active):
                pass

            def set_force_mute(self, enabled):
                pass

            def probe_state(self, auto_mute=False, playback_rate=1.0):
                if self.page == "entry":
                    return {
                        "title": "自主学习效果测试1",
                        "url": "https://www.yuketang.cn/ai-workspace/lms-graph/1/quiz/2",
                        "video": {"found": False, "duration": 0, "currentTime": 0, "remaining": 0, "paused": False, "ended": False, "src": ""},
                        "quiz": {"detected": False},
                        "quiz_entry": {"detected": True, "is_timed_exam": True, "button_text": "开始答题"},
                        "speech_task": {"detected": False},
                    }
                return {
                    "title": "自主学习效果测试1",
                    "url": "https://www.yuketang.cn/v2/web/iframe-quiz/1/2",
                    "video": {"found": False, "duration": 0, "currentTime": 0, "remaining": 0, "paused": False, "ended": False, "src": ""},
                    "quiz": {"detected": True, "text_preview": "1. 以下关于数据存储的说法正确的是？ A. ...", "options": ["A. 顺序存储", "B. 链式存储"], "has_visual_media": False},
                    "quiz_entry": {"detected": False, "is_timed_exam": False, "button_text": ""},
                    "speech_task": {"detected": False},
                }

            def click_quiz_entry(self, button_text="", dry_run=False):
                self.clicked_labels.append(button_text)
                self.page = "quiz"
                return {"found": True, "clicked": True, "label": "开始答题", "rect": {"x": 400, "y": 500}}

            def submit_quiz_answer(self, selected_options=None, text_answer=""):
                return {"ok": True, "submitted": True, "clicked_options": list(selected_options or [])}

        fake = FakeEnterBackend()
        self.engine.web_backend = fake
        res = self.engine.start({"mode": "web", "check_mode": True, "enable_alerts": False, "text_first_quiz": False})
        self.assertTrue(res["ok"])
        entry_ev = self.engine.wait_event(timeout_sec=5.0)
        self.assertEqual(entry_ev["event"], "quiz_detected")
        self.assertTrue(entry_ev.get("quiz_entry", {}).get("detected"))

        clicked = self.engine.enter_quiz({"button_text": "开始答题"})
        self.assertTrue(clicked["ok"])
        self.assertTrue(clicked["clicked"])
        self.assertEqual(fake.clicked_labels, ["开始答题"])
        self.assertEqual(clicked["status"]["state"], "RUNNING")
        self.assertIsNone(clicked["status"]["pending_quiz"])

        # 进入后刷课循环应推送真正的题目事件，可继续检查模式 draft -> verified
        quiz_ev = self.engine.wait_event(timeout_sec=5.0)
        self.assertEqual(quiz_ev["event"], "quiz_detected")
        self.assertFalse(quiz_ev.get("quiz_entry"))
        draft = self.engine.answer_quiz({"stage": "draft", "selected_options": ["A"], "reasoning": "初判"})
        self.assertTrue(draft.get("needs_check"))
        self.assertTrue(self.engine.answer_quiz({"stage": "verified", "selected_options": ["A"], "self_check_notes": "复核无误"}).get("ok"))
        self.assertEqual(self.engine.state, "RUNNING")

    def test_whole_paper_detection_draft_validation_verified_submit_and_report(self):
        questions = [
            {"index": 1, "type": "single", "stem": "内存空间的基本单位是？", "options": [{"label": "A", "text": "位", "checked": False}, {"label": "B", "text": "字节", "checked": False}], "blanks": 0},
            {"index": 2, "type": "multiple", "stem": "以下属于C++基本类型的有？", "options": [{"label": "A", "text": "int", "checked": True}, {"label": "B", "text": "float", "checked": False}, {"label": "C", "text": "class", "checked": False}], "blanks": 0},
            {"index": 3, "type": "fill", "stem": "int占____字节，double占____字节。", "options": [], "blanks": 2},
        ]

        class FakePaperBackend:
            def __init__(self):
                self.submit_calls = []
                self.fail = False
                self.shots = []

            def connect(self, tab_id="", title_keyword=""):
                return {"id": "p1", "title": "自主学习效果测试", "url": "https://exam.example/paper/1"}

            def disconnect(self):
                pass

            def set_keepalive_active(self, active):
                pass

            def set_force_mute(self, enabled):
                pass

            def capture_screenshot(self, out_path):
                self.shots.append(out_path)
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                with open(out_path, "wb") as f:
                    f.write(b"\x89PNG\r\n\x1a\n")
                return {"path": out_path, "width": 640, "height": 360}

            def probe_state(self, auto_mute=False, playback_rate=1.0):
                return {
                    "title": "自主学习效果测试",
                    "url": "https://exam.example/paper/1",
                    "video": {"found": False, "duration": 0, "currentTime": 0, "remaining": 0, "paused": False, "ended": False, "src": ""},
                    "quiz": {
                        "detected": True,
                        "text_preview": "内存空间的基本单位是？",
                        "options": ["A. 位", "B. 字节"],
                        "option_count": 5,
                        "has_visual_media": True,
                        "paper": {
                            "is_paper": True,
                            "question_count": 3,
                            "expected_count": 3,
                            "incomplete": False,
                            "questions": questions,
                            "submit_label": "交卷",
                            "fingerprint": "paper-fp-001",
                        },
                    },
                    "quiz_entry": {"detected": False, "is_timed_exam": False, "button_text": ""},
                    "speech_task": {"detected": False},
                }

            def submit_whole_paper(self, answers, submit=True):
                self.submit_calls.append({"answers": answers, "submit": submit})
                if self.fail:
                    return {"ok": False, "stage": "apply", "error": "第2题回读校验失败", "applied": []}
                return {
                    "ok": True,
                    "stage": "submit",
                    "submitted": True,
                    "applied": [{"index": a["index"], "selected_options": a["selected_options"]} for a in answers],
                    "clicked_label": "交卷",
                    "confirm_clicks": ["交卷"],
                    "url_after": "https://exam.example/finished",
                }

        fake = FakePaperBackend()
        self.engine.web_backend = fake
        res = self.engine.start({"mode": "web", "check_mode": True, "enable_alerts": False, "text_first_quiz": False})
        self.assertTrue(res["ok"])
        ev = self.engine.wait_event(timeout_sec=5.0)
        self.assertEqual(ev["event"], "paper_detected")
        self.assertEqual(ev["paper_context"]["question_count"], 3)
        self.assertEqual(len(ev["paper_context"]["questions"]), 3)
        self.assertTrue(ev.get("screenshot_path"))
        self.assertTrue(os.path.exists(ev["screenshot_path"]))
        self.assertEqual(self.engine.state, "WAITING_QUIZ")
        self.assertIn("courseskip_answer_paper", ev["status"]["pending_quiz"]["summary"])
        self.assertEqual(fake.submit_calls, [])

        # 缺题：必须补齐整卷，不能只交一部分
        missing = self.engine.answer_paper({"stage": "draft", "answers": [{"index": 1, "selected_options": ["B"]}]})
        self.assertFalse(missing["ok"])
        self.assertTrue(missing.get("needs_answers"))
        self.assertEqual(missing["missing_indices"], [2, 3])
        self.assertEqual(fake.submit_calls, [])

        draft_answers = [
            {"index": 1, "selected_options": ["B"]},
            {"index": 2, "selected_options": ["A", "B"]},
            {"index": 3, "text_answer": "4||8"},
        ]
        # 单选多选校验 & 填空空数校验
        bad_single = self.engine.answer_paper({"stage": "draft", "answers": [{"index": 1, "selected_options": ["A", "B"]}, draft_answers[1], draft_answers[2]]})
        self.assertFalse(bad_single["ok"])
        self.assertIn("只能选 1 项", bad_single["error"])
        bad_fill = self.engine.answer_paper({"stage": "draft", "answers": [draft_answers[0], draft_answers[1], {"index": 3, "text_answer": "4||8||16"}]})
        self.assertFalse(bad_fill["ok"])
        self.assertIn("只有 2 个空", bad_fill["error"])
        self.assertEqual(fake.submit_calls, [])

        # 初答暂存：不写页面、不交卷
        draft = self.engine.answer_paper({"stage": "draft", "answers": draft_answers, "reasoning": "初步判断"})
        self.assertTrue(draft["ok"])
        self.assertTrue(draft["needs_check"])
        self.assertEqual(draft["question_count"], 3)
        self.assertEqual(fake.submit_calls, [])
        self.assertEqual(self.engine.quizzes_answered, 0)
        self.assertIsNotNone(self.engine.pending_quiz.get("draft_answer"))

        # 复核修正第2题后正式提交（后端校验失败时不得计分/清状态）
        verified_answers = [
            {"index": 1, "selected_options": ["B"]},
            {"index": 2, "selected_options": ["A"]},
            {"index": 3, "text_answer": "4||8"},
        ]
        fake.fail = True
        failed = self.engine.answer_paper({"stage": "verified", "answers": verified_answers, "self_check_notes": "重新核对"})
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["stage"], "apply")
        self.assertEqual(self.engine.state, "WAITING_QUIZ")
        self.assertEqual(self.engine.quizzes_answered, 0)
        self.assertIsNotNone(self.engine.pending_quiz)

        fake.fail = False
        ok = self.engine.answer_paper({"stage": "verified", "answers": verified_answers, "self_check_notes": "多选已修正为只选A", "corrected": False})
        self.assertTrue(ok["ok"])
        self.assertTrue(ok["submitted"])
        self.assertTrue(ok["corrected"])
        self.assertEqual(ok["corrected_indices"], [2])
        self.assertEqual(ok["confirm_clicks"], ["交卷"])
        self.assertEqual(len(fake.submit_calls), 2)
        sent = fake.submit_calls[-1]["answers"]
        self.assertEqual(sent[1]["selected_options"], ["A"])
        self.assertEqual(sent[2]["text_answer"], "4||8")
        self.assertEqual(self.engine.quizzes_answered, 3)
        self.assertEqual(self.engine.quizzes_corrected, 1)
        self.assertIsNone(self.engine.pending_quiz)
        self.assertEqual(self.engine.state, "RUNNING")
        report_path = self.engine.report_writer.write_markdown("整卷测试")
        self.assertTrue(report_path and os.path.exists(report_path))
        with open(report_path, "r", encoding="utf-8") as f:
            report = f.read()
        self.assertIn("初答记录（整卷）", report)
        self.assertIn("第2题", report)
        self.assertIn("整卷", report)

    def test_security_check_forced_alert_auto_resume_and_next_video_recovery(self):
        class FakeSecurityBackend:
            def __init__(self):
                self.has_sec = True
                self.url = "https://www.yuketang.cn/ai-workspace/lms-graph/1/exercise/1"
                self.title = "作业 6.1"

            def connect(self, tab_id="", title_keyword=""):
                return {"id": "s1", "title": self.title, "url": self.url}

            def disconnect(self):
                pass

            def set_keepalive_active(self, active):
                pass

            def set_force_mute(self, enabled):
                pass

            def probe_state(self, auto_mute=False, playback_rate=1.0):
                if self.has_sec:
                    return {
                        "title": self.title,
                        "url": self.url,
                        "video": {"found": False, "duration": 0, "currentTime": 0, "remaining": 0, "paused": False, "ended": False, "src": ""},
                        "security_check": {"detected": True, "reason": "请完成安全核验：按住起点依次经过 1、2、3"},
                        "quiz": {"detected": False},
                    }
                return {
                    "title": self.title,
                    "url": self.url,
                    "video": {"found": True, "duration": 100, "currentTime": 5, "remaining": 95, "paused": False, "ended": False, "src": "v.mp4"},
                    "security_check": {"detected": False, "reason": ""},
                    "quiz": {"detected": False},
                }

            def click_next_video(self, custom_selector="", skip_strategies=None):
                self.url = "https://www.yuketang.cn/ai-workspace/lms-graph/1/exercise/2"
                self.title = "作业 6.2"
                return {"clicked": True, "via": "sidebar_flat_next", "text": "作业 6.2"}

        fake = FakeSecurityBackend()
        self.engine.web_backend = fake
        # 即使开启免打扰模式 + enable_alerts=False，遇到安全核验仍必须强制触发安全核验提醒（含音频文件生成）
        res = self.engine.start({"mode": "web", "enable_alerts": False, "quiet_mode": True})
        self.assertTrue(res["ok"])
        self.assertTrue(os.path.exists(self.engine.notifier.security_wav))

        ev = self.engine.wait_event(timeout_sec=5.0)
        self.assertEqual(ev["event"], "exception")
        self.assertTrue(ev.get("security_check"))
        self.assertEqual(self.engine.state, "PAUSED_NEED_USER")
        self.assertTrue(any(h.get("kind") == "security_check" for h in self.engine.notifier.history))

        # 模拟用户在浏览器中手动通过安全核验（弹窗消失）：引擎应在约 2~3 秒内自动恢复 RUNNING
        fake.has_sec = False
        for _ in range(25):
            if self.engine.state == "RUNNING":
                break
            time.sleep(0.2)
        self.assertEqual(self.engine.state, "RUNNING")

        # 处于 WAITING_QUIZ 时执行手动切下一集：应自动切回 RUNNING 并清空旧 pending_quiz
        with self.engine._lock:
            self.engine.state = "WAITING_QUIZ"
            self.engine.pending_quiz = {"summary": "旧题"}
        nxt = self.engine.control("next_video")
        self.assertTrue(nxt["ok"])
        self.assertEqual(self.engine.state, "RUNNING")
        self.assertIsNone(self.engine.pending_quiz)

    def test_stop_interrupts_cooldown_and_report_resets_across_sessions(self):
        # 1. stop() 必须立即打断答题冷却等待，不得在停止后继续提交或把 STOPPED 改回 RUNNING
        self.engine.humanize = True
        self.engine.submit_cooldown_min = 20.0
        self.engine.submit_cooldown_max = 20.0
        self.engine.mode = "web"
        self.engine.state = "WAITING_QUIZ"
        self.engine.check_mode = False
        self.engine._last_submit_at = time.monotonic()
        self.engine._stop_flag.clear()
        self.engine.pending_quiz = {"summary": "测试中断题"}

        import threading

        res_box = {}
        t = threading.Thread(
            target=lambda: res_box.update(self.engine.answer_quiz({"stage": "verified", "selected_options": ["A"]}))
        )
        t0 = time.monotonic()
        t.start()
        time.sleep(0.15)
        self.engine.stop(silent=False)
        t.join(timeout=3.0)
        elapsed = time.monotonic() - t0
        self.assertFalse(t.is_alive())
        self.assertLess(elapsed, 2.0)
        self.assertFalse(res_box.get("ok"))
        self.assertEqual(self.engine.state, "STOPPED")
        self.assertEqual(len(self.fake_web.submitted_answers), 0)

        # 2. 第二次 start() 重置 last_report_path，且仅跳过语音题时 stop() 也导出复盘报告
        self.engine.humanize = False
        self.assertTrue(self.engine.start({"mode": "web", "enable_alerts": False})["ok"])
        self.engine.videos_completed = 1
        self.engine.report_writer.record_video("第1次视频", 60.0)
        self.engine.stop(silent=False)
        first_report = self.engine.last_report_path
        self.assertTrue(first_report and os.path.exists(first_report))

        self.assertTrue(self.engine.start({"mode": "web", "enable_alerts": False})["ok"])
        self.assertEqual(self.engine.last_report_path, "")
        self.engine.speech_skipped_count = 1
        self.engine.report_writer.record_skipped_speech("口语练习1", "https://example/s1", "需要录音")
        self.engine.stop(silent=False)
        second_report = self.engine.last_report_path
        self.assertTrue(second_report and os.path.exists(second_report))
        self.assertNotEqual(first_report, second_report)

    def test_submitted_quiz_last_unit_completes_instead_of_infinite_loop(self):
        class FakeLastDoneQuizBackend:
            def connect(self, tab_id="", title_keyword=""):
                return {"id": "q1", "title": "作业 6.5", "url": "https://www.yuketang.cn/exercise/65"}

            def disconnect(self):
                pass

            def set_keepalive_active(self, active):
                pass

            def set_force_mute(self, enabled):
                pass

            def probe_state(self, auto_mute=False, playback_rate=1.0):
                return {
                    "title": "作业 6.5",
                    "url": "https://www.yuketang.cn/exercise/65",
                    "video": {"found": False, "duration": 0, "currentTime": 0, "remaining": 0, "paused": False, "ended": False, "src": ""},
                    "quiz": {
                        "detected": True,
                        "text_preview": "提交成功 本题得分：1分 我的答案：正确 正确答案：正确",
                        "options": ["正确", "错误"],
                    },
                    "has_unfinished_hint": False,
                }

            def click_next_video(self, custom_selector="", skip_strategies=None):
                return {"clicked": False, "reason": "no next unit"}

        self.engine.web_backend = FakeLastDoneQuizBackend()
        res = self.engine.start({"mode": "web", "enable_alerts": False})
        self.assertTrue(res["ok"])
        ev = self.engine.wait_event(timeout_sec=5.0)
        self.assertEqual(ev["event"], "completed")
        self.assertEqual(self.engine.state, "COMPLETED")

    def test_long_url_quiz_sig_not_truncated_and_auto_advances_after_answer(self):
        long_url = "https://www.yuketang.cn/ai-workspace/lms-graph/33450448/exercise/90080281?node_id=17107989&is_chapter=1"

        class FakeLongUrlQuizBackend:
            def __init__(self):
                self.url = long_url
                self.title = "6.1 作业"
                self.switched = False

            def connect(self, tab_id="", title_keyword=""):
                return {"id": "l1", "title": self.title, "url": self.url}

            def disconnect(self):
                pass

            def set_keepalive_active(self, active):
                pass

            def set_force_mute(self, enabled):
                pass

            def probe_state(self, auto_mute=False, playback_rate=1.0):
                if not self.switched:
                    return {
                        "title": self.title,
                        "url": self.url,
                        "video": {"found": False, "duration": 0, "currentTime": 0, "remaining": 0, "paused": False, "ended": False, "src": ""},
                        "quiz": {
                            "detected": True,
                            "text_preview": "下列关于 C++ 指针和内存地址的描述哪一项是完全正确的？ A. 选项一 B. 选项二",
                            "options": ["A. 选项一", "B. 选项二"],
                            "has_visual_media": False,
                        },
                    }
                return {
                    "title": "6.2 下一节视频",
                    "url": "https://www.yuketang.cn/ai-workspace/lms-graph/33450448/video/90080282",
                    "video": {"found": True, "duration": 120, "currentTime": 1, "remaining": 119, "paused": False, "ended": False, "src": "v2.mp4"},
                    "quiz": {"detected": False},
                }

            def submit_quiz_answer(self, selected_options=None, text_answer=""):
                return {"ok": True, "submitted": True}

            def click_next_video(self, custom_selector="", skip_strategies=None):
                self.switched = True
                return {"clicked": True, "via": "sidebar_flat_next"}

        fake = FakeLongUrlQuizBackend()
        self.engine.web_backend = fake
        self.assertTrue(self.engine.start({"mode": "web", "check_mode": False, "enable_alerts": False, "text_first_quiz": True})["ok"])
        ev = self.engine.wait_event(timeout_sec=5.0)
        self.assertEqual(ev["event"], "quiz_detected")
        ans = self.engine.answer_quiz({"stage": "verified", "selected_options": ["A"]})
        self.assertTrue(ans["ok"])
        # 签名不应被截断为 120 字符，下一轮循环应识别为刚答过的独立习题页并自动切向下一节，而不重复推题
        self.assertGreater(len(self.engine._last_answered_sig), 120)
        for _ in range(30):
            if fake.switched:
                break
            time.sleep(0.2)
        self.assertTrue(fake.switched)
        self.assertEqual(self.engine.state, "RUNNING")

    def test_answer_paper_security_check_does_not_report_success(self) -> None:
        class FakePaperSecBackend:
            def submit_whole_paper(self, answers, submit=True):
                return {
                    "ok": False,
                    "stage": "security_check",
                    "submitted": False,
                    "security_check": True,
                    "security_reason": "交卷后弹出轨迹安全核验",
                    "applied": [{"index": 1, "selected_options": ["A"]}],
                    "confirm_clicks": ["交卷"],
                    "error": "点击【交卷】后页面弹出安全核验，尚未完成交卷，请手动完成核验后继续。",
                }

        self.engine.mode = "web"
        self.engine.state = "WAITING_QUIZ"
        self.engine.check_mode = False
        self.engine.web_backend = FakePaperSecBackend()
        self.engine.pending_quiz = {
            "kind": "paper",
            "summary": "测试整卷安全核验",
            "quiz_sig": "paper-sec-sig",
            "paper_context": {
                "is_paper": True,
                "questions": [
                    {"index": 1, "type": "single", "stem": "Q1", "options": [{"label": "A", "text": "A"}, {"label": "B", "text": "B"}], "blanks": 0},
                    {"index": 2, "type": "single", "stem": "Q2", "options": [{"label": "A", "text": "A"}, {"label": "B", "text": "B"}], "blanks": 0},
                ],
            },
        }
        res = self.engine.answer_paper({
            "stage": "verified",
            "answers": [
                {"index": 1, "selected_options": ["A"]},
                {"index": 2, "selected_options": ["B"]},
            ],
        })
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("security_check"))
        self.assertEqual(res.get("stage"), "security_check")
        self.assertEqual(self.engine.state, "PAUSED_NEED_USER")
        self.assertEqual(self.engine.quizzes_answered, 0)
        self.assertEqual(self.engine._last_answered_sig, "")
        self.assertTrue(any(h.get("kind") == "security_check" for h in self.engine.notifier.history))

    def test_single_quiz_security_check_clears_last_answered_sig(self) -> None:
        class FakePostSecBackend:
            def submit_quiz_answer(self, selected_options=None, text_answer=""):
                return {"ok": True, "submitted": True}

            def probe_state(self, auto_mute=False, playback_rate=1.0):
                return {"security_check": {"detected": True, "reason": "提交后弹出安全核验"}}

        self.engine.mode = "web"
        self.engine.state = "WAITING_QUIZ"
        self.engine.check_mode = False
        self.engine.web_backend = FakePostSecBackend()
        self.engine.pending_quiz = {"summary": "安全核验单题", "quiz_sig": "url|sig-1"}
        res = self.engine.answer_quiz({"stage": "verified", "selected_options": ["A"]})
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("security_check"))
        self.assertEqual(self.engine.state, "PAUSED_NEED_USER")
        self.assertEqual(self.engine._last_answered_sig, "")
        self.assertEqual(self.engine._last_answered_at, 0.0)

    def test_standalone_quiz_last_unit_completes_and_no_infinite_cache_loop(self) -> None:
        class FakeLastQuizBackend:
            def connect(self, tab_id="", title_keyword=""):
                return {"id": "lq1", "title": "末节习题", "url": "https://example.edu/exercise/last"}

            def disconnect(self):
                pass

            def set_keepalive_active(self, active):
                pass

            def set_force_mute(self, enabled):
                pass

            def probe_state(self, auto_mute=False, playback_rate=1.0):
                return {
                    "title": "末节习题",
                    "url": "https://example.edu/exercise/last",
                    "video": {"found": False, "duration": 0, "currentTime": 0, "remaining": 0, "paused": False, "ended": False, "src": ""},
                    "quiz": {
                        "detected": True,
                        "text_preview": "这是一道独立末节习题测试题干内容？ A. 正确 B. 错误",
                        "options": ["A. 正确", "B. 错误"],
                        "has_visual_media": False,
                    },
                    "has_unfinished_hint": False,
                }

            def submit_quiz_answer(self, selected_options=None, text_answer=""):
                return {"ok": True, "submitted": True}

            def click_next_video(self, custom_selector="", skip_strategies=None):
                return {"clicked": False, "reason": "no next unit"}

        self.engine.web_backend = FakeLastQuizBackend()
        self.assertTrue(self.engine.start({"mode": "web", "check_mode": False, "enable_alerts": False, "text_first_quiz": True})["ok"])
        ev = self.engine.wait_event(timeout_sec=5.0)
        self.assertEqual(ev["event"], "quiz_detected")
        self.assertTrue(self.engine.answer_quiz({"stage": "verified", "selected_options": ["A"]})["ok"])
        ev_done = self.engine.wait_event(timeout_sec=6.0)
        self.assertEqual(ev_done["event"], "completed")
        self.assertEqual(self.engine.state, "COMPLETED")
        self.assertEqual(self.engine._last_answered_sig, "")

    def test_unipus_retry_screenshot_does_not_double_push_event(self) -> None:
        class FakeUnipusRetryShotBackend:
            def submit_quiz_answer(self, selected_options=None, text_answer=""):
                return {"ok": True, "submitted": True}

            def probe_feedback_and_correct_answers(self):
                return {"has_feedback": True, "all_correct": False, "has_redo_button": True, "correct_options": [], "correct_texts": []}

            def capture_screenshot(self, out_path):
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                with open(out_path, "wb") as f:
                    f.write(b"\x89PNG\r\n\x1a\n")
                return {"path": out_path, "width": 640, "height": 360}

            def click_redo_quiz(self):
                return {"clicked": True, "label": "重做"}

        self.engine.mode = "web"
        self.engine.state = "WAITING_QUIZ"
        self.engine.check_mode = False
        self.engine.retry_with_correct_answer = True
        self.engine.web_backend = FakeUnipusRetryShotBackend()
        self.engine.pending_quiz = {"summary": "U校园截图重试题"}
        with self.engine._event_cond:
            self.engine._pending_events.clear()
        res = self.engine.answer_quiz({"stage": "verified", "selected_options": ["A"]})
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("needs_retry_from_screenshot"))
        self.assertTrue(os.path.exists(res.get("screenshot_path", "")))
        with self.engine._event_cond:
            self.assertEqual(len(self.engine._pending_events), 0)

    def test_control_resume_clears_last_error(self) -> None:
        self.engine.mode = "web"
        self.engine.state = "PAUSED_NEED_USER"
        self.engine.last_error = "历史异常信息"
        self.engine._stop_flag.set()
        res = self.engine.control("resume")
        self.assertTrue(res["ok"])
        self.assertEqual(self.engine.state, "RUNNING")
        self.assertEqual(self.engine.last_error, "")


if __name__ == "__main__":
    unittest.main()
