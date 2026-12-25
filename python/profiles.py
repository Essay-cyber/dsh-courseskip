# -*- coding: utf-8 -*-
"""
dsh-courseskip 用户体验增强模块：
1. ProfileStore：按网页域名 / 桌面窗口关键字自动持久化记忆平台配置；
2. ReportWriter：自动生成刷课记录与习题/错题复盘 Markdown 报告；
3. build_diagnostic_report：生成自动脱敏的环境诊断报告（用于一键反馈 GitHub Issue）；
4. check_latest_github_version：后台静默检查 GitHub 最新 Tag，发现新版本时提示用户。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple


def normalize_profile_key(mode: str, target_hint: str) -> str:
    """根据运行模式与目标 URL/窗口标题生成稳定的平台配置键名。"""
    hint = (target_hint or "").strip()
    if mode == "web":
        if "://" in hint:
            try:
                host = urllib.parse.urlparse(hint).hostname or ""
                if host:
                    return f"web:{host.lower()}"
            except Exception:
                pass
        m = re.search(r"([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})", hint)
        if m:
            return f"web:{m.group(1).lower()}"
    cleaned = re.sub(r"\s+", " ", hint).strip()[:48].lower()
    return f"{mode}:{cleaned}" if cleaned else f"{mode}:default"


class ProfileStore:
    """持久化记住每个网站或桌面客户端的常用配置（切集选择器、坐标、延迟、检查模式等）。"""

    def __init__(self, state_dir: str) -> None:
        self.path = os.path.join(state_dir, "site-profiles.json")
        self._lock = threading.Lock()
        self._data: Dict[str, Dict[str, Any]] = self._load()

    def _load(self) -> Dict[str, Dict[str, Any]]:
        try:
            if os.path.exists(self.path):
                with open(self.path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    return raw
        except Exception:
            pass
        return {}

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            tmp_path = f"{self.path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self.path)
        except Exception:
            pass

    def get(self, key: str) -> Dict[str, Any]:
        with self._lock:
            return dict(self._data.get(key) or {})

    def update(self, key: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        if not key:
            return {}
        with self._lock:
            cur = dict(self._data.get(key) or {})
            for k, v in patch.items():
                if v is not None:
                    cur[k] = v
            cur["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self._data[key] = cur
            self._save()
            return dict(cur)


class QuizCacheStore:
    """本地题库缓存（quiz-cache.json）：重复遇见的题目 0 Token 秒答。"""

    def __init__(self, state_dir: str, max_entries: int = 500) -> None:
        self.path = os.path.join(state_dir, "quiz-cache.json")
        self.max_entries = max_entries
        self._lock = threading.RLock()
        self._data: Dict[str, Dict[str, Any]] = self._load()

    @staticmethod
    def fingerprint(question_text: str) -> str:
        norm = re.sub(r"\s+", " ", str(question_text or "").strip())
        # 去除纯数字题号前缀（如 "1." / "第1题"）以提升跨试卷命中率
        norm = re.sub(r"^(?:第\s*\d+\s*题|\d+\s*[.、:：\)）])\s*", "", norm)
        norm = norm[:400].strip().lower()
        if len(norm) < 12:
            return ""
        return hashlib.sha256(norm.encode("utf-8", errors="ignore")).hexdigest()[:24]

    def _load(self) -> Dict[str, Dict[str, Any]]:
        try:
            if os.path.exists(self.path):
                with open(self.path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    return raw
        except Exception:
            pass
        return {}

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            tmp_path = f"{self.path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self.path)
        except Exception:
            pass

    def lookup(self, question_text: str) -> Optional[Dict[str, Any]]:
        fp = self.fingerprint(question_text)
        if not fp:
            return None
        with self._lock:
            hit = self._data.get(fp)
            return dict(hit) if isinstance(hit, dict) else None

    def save(
        self,
        question_text: str,
        selected_options: List[str],
        text_answer: str = "",
        source: str = "deepseek",
    ) -> bool:
        fp = self.fingerprint(question_text)
        if not fp or (not selected_options and not text_answer):
            return False
        with self._lock:
            self._data[fp] = {
                "preview": re.sub(r"\s+", " ", str(question_text or "").strip())[:100],
                "selected_options": list(selected_options or []),
                "text_answer": str(text_answer or ""),
                "source": source,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            if len(self._data) > self.max_entries:
                # 清理最早写入的条目
                oldest_key = next(iter(self._data))
                self._data.pop(oldest_key, None)
            self._save()
            return True

    def count(self) -> int:
        with self._lock:
            return len(self._data)


class ReportWriter:
    """自动记录本次刷课视频清单与答题/复核明细，结束时导出 Markdown 复盘报告。"""

    def __init__(self, state_dir: str) -> None:
        self.report_dir = os.path.join(state_dir, "reports")
        os.makedirs(self.report_dir, exist_ok=True)
        self._lock = threading.RLock()
        self.reset()

    def reset(self, mode: str = "", target_label: str = "") -> None:
        with self._lock:
            self.started_at = time.strftime("%Y-%m-%d %H:%M:%S")
            self.mode = mode
            self.target_label = target_label
            self.videos: List[Dict[str, Any]] = []
            self.quizzes: List[Dict[str, Any]] = []
            self.skipped_speech: List[Dict[str, Any]] = []

    def record_skipped_speech(self, title: str, url: str = "", reason: str = "") -> None:
        with self._lock:
            self.skipped_speech.append(
                {
                    "time": time.strftime("%H:%M:%S"),
                    "title": title or "未命名语音/口语任务",
                    "url": url or "",
                    "reason": reason or "需要语音输入/录音",
                }
            )

    def record_video(self, title: str, duration_sec: Optional[float]) -> None:
        with self._lock:
            self.videos.append(
                {
                    "time": time.strftime("%H:%M:%S"),
                    "title": title or "未命名视频",
                    "duration_sec": round(float(duration_sec), 1) if duration_sec else 0.0,
                }
            )

    def record_quiz(
        self,
        summary: str,
        draft: Optional[Dict[str, Any]],
        final_options: List[str],
        final_text: str,
        corrected: bool,
        self_check_notes: str,
        screenshot_path: Optional[str] = None,
    ) -> None:
        with self._lock:
            self.quizzes.append(
                {
                    "time": time.strftime("%H:%M:%S"),
                    "summary": (summary or "习题").replace("\n", " ")[:180],
                    "draft": draft,
                    "final_options": list(final_options or []),
                    "final_text": final_text or "",
                    "corrected": bool(corrected),
                    "self_check_notes": self_check_notes or "",
                    "screenshot_path": screenshot_path or "",
                }
            )

    def write_markdown(self, status_label: str = "已完成") -> Optional[str]:
        with self._lock:
            videos = list(self.videos)
            quizzes = list(self.quizzes)
            skipped_speech = list(self.skipped_speech)
            started_at = self.started_at
            mode = self.mode
            target_label = self.target_label
        if not videos and not quizzes and not skipped_speech:
            return None
        base_name = f"report-{time.strftime('%Y%m%d-%H%M%S')}"
        out_path = os.path.join(self.report_dir, f"{base_name}.md")
        seq = 1
        while os.path.exists(out_path):
            out_path = os.path.join(self.report_dir, f"{base_name}-{seq}.md")
            seq += 1

        total_sec = sum(float(v.get("duration_sec") or 0) for v in videos)
        corrected_cnt = sum(1 for q in quizzes if q.get("corrected"))

        lines = [
            f"# dsh-courseskip 刷课与习题复盘报告",
            "",
            f"- **开始时间**：{started_at}",
            f"- **结束时间**：{time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"- **结束状态**：{status_label}",
            f"- **运行模式**：{mode or '-'} | **目标**：{target_label or '-'}",
            f"- **总计观看视频**：{len(videos)} 节（约 {total_sec / 60:.1f} 分钟）",
            f"- **总计自动答题**：{len(quizzes)} 题（检查/试做纠错 {corrected_cnt} 次）",
            f"- **跳过语音/口语任务**：{len(skipped_speech)} 节",
            "",
            "## 已观看视频清单",
            "",
        ]
        if videos:
            lines.append("| 序号 | 完成时间 | 视频标题 | 记录时长(秒) |")
            lines.append("| :--- | :--- | :--- | :--- |")
            for idx, v in enumerate(videos, 1):
                safe_title = str(v["title"]).replace("|", "\\|")
                lines.append(f"| {idx} | {v['time']} | {safe_title} | {v['duration_sec']} |")
        else:
            lines.append("（本次任务暂无已完成视频记录）")

        lines.extend(["", "## 自动答题与检查模式复盘", ""])
        if quizzes:
            for idx, q in enumerate(quizzes, 1):
                tag = "【检查模式已纠错】" if q["corrected"] else "【复核通过/直接提交】"
                lines.append(f"### 第 {idx} 题 {tag}（{q['time']}）")
                lines.append(f"- **题目摘要**：{q['summary']}")
                if q["draft"]:
                    if q["draft"].get("answers"):
                        lines.append(f"- **初答记录（整卷）**：`{json.dumps(q['draft'].get('answers'), ensure_ascii=False)}`")
                    else:
                        lines.append(
                            f"- **初答记录**：选项 `{q['draft'].get('selected_options') or []}` / 文本 `{q['draft'].get('text_answer') or ''}`"
                        )
                lines.append(f"- **最终提交**：选项 `{q['final_options']}` / 文本 `{q['final_text']}`")
                if q["self_check_notes"]:
                    lines.append(f"- **检查复核结论**：{q['self_check_notes']}")
                if q["screenshot_path"]:
                    lines.append(f"- **题目截图**：`{q['screenshot_path']}`")
                lines.append("")
        else:
            lines.append("（本次任务未遇到需要作答的习题）")

        if skipped_speech:
            lines.extend(["", "## 跳过的语音/口语任务（可后续手动补做）", ""])
            lines.append("| 序号 | 时间 | 任务标题 | 跳过原因 | 页面链接 |")
            lines.append("| :--- | :--- | :--- | :--- | :--- |")
            for idx, sp in enumerate(skipped_speech, 1):
                stitle = str(sp["title"]).replace("|", "\\|")
                sreason = str(sp["reason"]).replace("|", "\\|")
                surl = str(sp["url"]).replace("|", "\\|")
                lines.append(f"| {idx} | {sp['time']} | {stitle} | {sreason} | {surl} |")

        with open(out_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines).strip() + "\n")
        return out_path


def redact_sensitive_text(text: str) -> str:
    """对诊断日志自动脱敏：隐藏本机用户名、邮箱及疑似 Token。"""
    out = str(text or "")
    out = re.sub(r"([A-Za-z]:\\Users\\)[^\\/\s]+", r"\1<USER>", out)
    out = re.sub(r"(/Users/|/home/)[^/\s]+", r"\1<USER>", out)
    out = re.sub(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", "<EMAIL>", out)
    out = re.sub(r"(token|cookie|authorization)\s*[:=]\s*[^\s,;\"']+", r"\1=<REDACTED>", out, flags=re.IGNORECASE)
    return out


def read_plugin_version(plugin_root: str) -> str:
    try:
        with open(os.path.join(plugin_root, "package.json"), "r", encoding="utf-8") as f:
            return str(json.load(f).get("version") or "0.0.0")
    except Exception:
        return "0.0.0"


def build_diagnostic_report(engine: Any, plugin_root: str) -> str:
    """生成可直接粘贴到 GitHub Issues 的脱敏诊断摘要。"""
    st = engine.status_snapshot()
    ver = read_plugin_version(plugin_root)
    logs = engine.get_logs(30)
    lines = [
        "### dsh-courseskip 诊断信息（已自动脱敏）",
        f"- 插件版本: `v{ver}`（远程最新: `{st.get('latest_version') or '未知'}`）",
        f"- 操作系统: `{platform.platform()}` | Python: `{sys.version.split()[0]}`",
        f"- 当前状态: `{st.get('state')}` | 模式: `{st.get('mode') or '-'}`",
        f"- 目标: `{st.get('target_label') or '-'}`",
        f"- 配置: `check_mode={st.get('check_mode')}`, `delay={st.get('post_video_delay_sec')}s`, `auto_mute={st.get('auto_mute')}`, `quiet_mode={st.get('quiet_mode')}`",
        f"- 统计: 已看 `{st.get('videos_completed')}` 节 | 已答 `{st.get('quizzes_answered')}` 题 | 纠错 `{st.get('quizzes_corrected')}` 次",
        f"- 最近异常: `{st.get('last_error') or '无'}`",
        "",
        "#### 最近调试日志",
        "```text",
        *(logs if logs else ["(暂无日志)"]),
        "```",
        "",
        "反馈地址：https://github.com/Essay-cyber/dsh-courseskip/issues/new",
    ]
    return redact_sensitive_text("\n".join(lines))


def _parse_semver_tuple(ver: str) -> Tuple[int, int, int]:
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", str(ver or "").strip())
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def check_latest_github_version_async(
    current_version: str,
    on_found: Callable[[str], None],
    repo: str = "Essay-cyber/dsh-courseskip",
) -> None:
    """后台静默检查 GitHub 最新 Tag，超时 2.5 秒，失败完全静默不打扰用户。"""
    if os.environ.get("DSH_COURSESKIP_NO_UPDATE_CHECK") == "1":
        return

    def _worker() -> None:
        try:
            url = f"https://api.github.com/repos/{repo}/tags?per_page=30"
            req = urllib.request.Request(url, headers={"User-Agent": "dsh-courseskip-updater"})
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                tags = json.loads(resp.read().decode("utf-8", errors="replace"))
            if not isinstance(tags, list) or not tags:
                return
            cur_t = _parse_semver_tuple(current_version)
            best_t = cur_t
            best_ver = ""
            for item in tags:
                name = str(item.get("name") or "").strip()
                t = _parse_semver_tuple(name)
                if t > best_t:
                    best_t = t
                    best_ver = name.lstrip("vV")
            if best_ver:
                on_found(best_ver)
        except Exception:
            pass

    threading.Thread(target=_worker, name="courseskip-version-check", daemon=True).start()
